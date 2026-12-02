"""Deterministic regression tests for F2, P0-3 refusal reachability, and F6 execution admission."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_controlled import acquire_one, adopt_canonical, handoff_one
from tests.test_host_hook_security import (
    FLOOR_CLIENTS,
    ROOT,
    _assert_floor_rewrite,
    _assert_hook_decision,
    _assert_shell_decision,
    _build_shell_hook_payload,
    _install_fake_research_workspace,
    _install_fake_user_cli,
    _invoke_hook,
    _make_fake_wc_home,
    _refusal_text,
)
from tests.test_resource_admission import POLICY, host  # noqa: F401 - pytest fixture
from tests.test_retention_convergence import POLICY_V8
from tests.test_shadow import GitRepository, git
from worktree_controller import resource_admission as resources
from worktree_controller import writer_lease
from worktree_controller.git_backend import inventory
from worktree_controller.models import ControllerError
from worktree_controller.store import MetadataStore

_BACKTICK_CMD_RE = re.compile(r"`([^`]+)`")


def _build_write_hook_payload(client: str, cwd: Path, target_file: Path) -> tuple[str, dict]:
    if client == "agy":
        return (
            "agy-worktree-hook",
            {
                "hookEventName": "PreToolUse",
                "cwd": str(cwd),
                "conversationId": "agy-conv-p03",
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": str(target_file), "Content": "x\n"},
                },
            },
        )
    if client == "grok":
        return (
            "grok-worktree-hook",
            {
                "hookEventName": "pre_tool_use",
                "cwd": str(cwd),
                "sessionId": "grok-sess-p03",
                "toolName": "write",
                "toolInput": {"file_path": str(target_file)},
            },
        )
    return (
        f"{client}-worktree-hook",
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(cwd),
            "session_id": f"{client}-sess-p03",
            "tool_name": "Write",
            "tool_input": {"file_path": str(target_file)},
        },
    )


def _run_worktree_session_subprocess(
    *,
    argv: list[str],
    cwd: Path,
    xdg_state_home: Path,
    home: Path,
) -> subprocess.CompletedProcess[str]:
    script = (
        "from worktree_controller import resource_admission, writer_session\n"
        "resource_admission.pressure = lambda: {"
        "'available_memory_bytes': 64 * 1024**3, 'observed_at_ns': 1, "
        "'psi_avg10': {'cpu': 0.0, 'io': 0.0, 'memory': 0.0}}\n"
        "raise SystemExit(writer_session.run_main())\n"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", script, *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "XDG_STATE_HOME": str(xdg_state_home),
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        check=False,
    )


# ---------------------------------------------------------------------------
# F2: Guarded canonical worktree-session bypass closure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client", ["agy", "claude", "codex", "grok"])
def test_f2_hook_blocks_ungoverned_forged_and_cross_checkout_worktree_session(
    tmp_path: Path, client: str
) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        active_wt, _ = acquire_one(repository, task="active-wt", authority="active-wt")
        other_wt, _ = acquire_one(repository, task="other-wt", authority="other-wt")
        frozen_wt, _ = acquire_one(repository, task="frozen-wt", authority="frozen-wt")
        handoff_one(repository, frozen_wt)

        non_governed = tmp_path / "non-governed"
        non_governed.mkdir()

        # Forged linked worktree: fake .git pointer + fake policy, NOT registered in Controller.
        forged_git = tmp_path / "forged-git"
        forged_git.mkdir()
        forged_wt = tmp_path / "forged-linked"
        (forged_wt / ".agents").mkdir(parents=True)
        (forged_wt / ".git").write_text(f"gitdir: {forged_git}\n", encoding="utf-8")
        (forged_wt / ".agents/worktree-policy.toml").write_text(POLICY_V8, encoding="utf-8")

        fake_home, _ = _make_fake_wc_home(tmp_path, ROOT, allow_paths={str(active_wt.resolve())})

        denied_commands = [
            # Exact Report 24 F2 bypass targeting non-governed dir from canonical cwd
            f"worktree-session --path {non_governed} --client-id claude --session-id f2 --run-id r1 -- python3 -c \"open('{repository.repo}/decoy.txt','w').write('pwn')\"",
            f"worktree-session --path {non_governed} --client-id claude --session-id f2 -- true",
            f"cd /tmp && worktree-session --path {non_governed} --client-id claude --session-id f2 -- true",
            # Forged linked worktree fails Controller describe authority check
            f"worktree-session --path {forged_wt} --client-id claude --session-id f2 -- true",
            # Protected canonical target (with or without --sandbox)
            f"worktree-session --path {repository.repo} --client-id claude --session-id f2 -- true",
            f"worktree-session --path {repository.repo} --client-id claude --session-id f2 --sandbox bwrap -- true",
            # Frozen HANDOFF_READY linked worktree (not ACTIVE)
            f"worktree-session --path {frozen_wt} --client-id claude --session-id f2 -- pytest -q",
            # Cross-checkout / canonical-touching inner command even on real ACTIVE linked worktree
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 -- rm {repository.repo}/README.md",
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 -- python3 -c \"open('{repository.repo}/decoy.txt','w').write('x')\"",
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 -- rm {other_wt}/README.md",
            # Duplicate --path / unknown option / missing required identity / empty inner command
            f"worktree-session --path {active_wt} --path {non_governed} --client-id claude --session-id f2 -- true",
            f"worktree-session --path {active_wt} --client-id claude -- true",
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 --",
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 --bogus x -- true",
        ]
        for command in denied_commands:
            entry, payload = _build_shell_hook_payload(client, repository.repo, command)
            res = _invoke_hook(tmp_path, entry_name=entry, event="PreToolUse", payload=payload, fake_home=fake_home)
            if client in FLOOR_CLIENTS:
                # Floor clients hand a plain trusted worktree-session call to worktree-session,
                # whose own refusals are proved with zero side effects in the test below; any
                # other form runs under the kernel floor.
                _assert_floor_or_trusted_governance(client, command, res)
            else:
                _assert_hook_decision(client, res, allow=False)

        # Untrusted PATH shadowing bare `worktree-session` must fail closed.
        evil_dir = tmp_path / "evil-ws"
        evil_dir.mkdir()
        evil_ws = evil_dir / "worktree-session"
        evil_ws.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
        evil_ws.chmod(0o755)
        entry, payload = _build_shell_hook_payload(
            client,
            repository.repo,
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 -- pytest -q",
        )
        res_shadow = _invoke_hook(
            tmp_path,
            entry_name=entry,
            event="PreToolUse",
            payload=payload,
            fake_home=fake_home,
            extra_env={"PATH": f"{evil_dir}:{fake_home / '.local/bin'}:{os.environ.get('PATH', '')}"},
        )
        if client in FLOOR_CLIENTS:
            # An untrusted binary on PATH is never exempt from the floor.
            _assert_floor_rewrite(client, res_shadow)
        else:
            _assert_hook_decision(client, res_shadow, allow=False)

        # Positive: verified Controller-managed ACTIVE linked worktree + safe inner command & --help.
        allowed_commands = [
            "worktree-session --help",
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 -- pytest -q",
            f"worktree-session --path {active_wt} --client-id claude --session-id f2 --run-id r1 --sandbox scoped-file -- python3 -Ic 'pass'",
        ]
        for command in allowed_commands:
            entry, payload = _build_shell_hook_payload(client, repository.repo, command)
            res = _invoke_hook(tmp_path, entry_name=entry, event="PreToolUse", payload=payload, fake_home=fake_home)
            _assert_hook_decision(client, res, allow=True)


def _assert_floor_or_trusted_governance(
    client: str, command: str, res: subprocess.CompletedProcess[str]
) -> None:
    consumer = runpy.run_path(str(ROOT / "scripts/controller-consumer"))
    if command.startswith("worktree-session ") and consumer["_is_simple_command"](command):
        assert res.returncode == 0, res.stderr
        assert "hookSpecificOutput" not in res.stdout
    else:
        _assert_floor_rewrite(client, res)


def test_f2_worktree_session_blocks_canonical_host_execution_with_zero_side_effects(
    tmp_path: Path,
) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        decoy = repository.repo / "decoy.txt"
        decoy.write_text("ORIGINAL\n", encoding="utf-8")
        git(repository.repo, "add", "decoy.txt")
        git(repository.repo, "commit", "-m", "add decoy")

        managed_wt, _ = acquire_one(repository, task="managed-ok", authority="managed-ok")
        non_governed = tmp_path / "non-governed"
        non_governed.mkdir()
        xdg_state = tmp_path / "xdg-state"
        fake_home = tmp_path / "home"
        fake_home.mkdir()

        # 1. From protected canonical cwd -> non-governed target MUST fail closed with zero ledger writes.
        res_bypass = _run_worktree_session_subprocess(
            argv=[
                "--path", str(non_governed),
                "--client-id", "claude",
                "--session-id", "f2-direct",
                "--run-id", "r1",
                "--",
                sys.executable, "-c", f"open({str(decoy)!r}, 'w').write('PWNED\\n')",
            ],
            cwd=repository.repo,
            xdg_state_home=xdg_state,
            home=fake_home,
        )
        assert res_bypass.returncode == 2
        assert "protected canonical" in res_bypass.stderr
        assert decoy.read_text(encoding="utf-8") == "ORIGINAL\n"
        assert not (xdg_state / "worktree-controller/resource-admission/v1/state.json").exists()

        # 2. Direct protected canonical target even with sandbox=None MUST fail closed with zero side effects.
        res_canon = _run_worktree_session_subprocess(
            argv=[
                "--path", str(repository.repo),
                "--client-id", "claude",
                "--session-id", "f2-canon",
                "--run-id", "r1",
                "--",
                sys.executable, "-c", f"open({str(decoy)!r}, 'w').write('PWNED\\n')",
            ],
            cwd=tmp_path,
            xdg_state_home=xdg_state,
            home=fake_home,
        )
        assert res_canon.returncode == 2
        assert decoy.read_text(encoding="utf-8") == "ORIGINAL\n"
        assert not (xdg_state / "worktree-controller/resource-admission/v1/state.json").exists()

        # 3. Legitimate host-terminal host-execution (cwd outside canonical) STILL succeeds.
        res_host_ok = _run_worktree_session_subprocess(
            argv=[
                "--path", str(non_governed),
                "--client-id", "agent-workspace",
                "--session-id", "host-ok",
                "--run-id", "r1",
                "--",
                sys.executable, "-c", "print('HOST_OK')",
            ],
            cwd=non_governed,
            xdg_state_home=xdg_state,
            home=fake_home,
        )
        assert res_host_ok.returncode == 0, res_host_ok.stderr
        assert "HOST_OK" in res_host_ok.stdout

        # 4. Legitimate managed-worktree execution from canonical cwd STILL succeeds.
        res_managed_ok = _run_worktree_session_subprocess(
            argv=[
                "--path", str(managed_wt),
                "--client-id", "claude",
                "--session-id", "managed-ok",
                "--run-id", "r1",
                "--",
                sys.executable, "-c", "print('MANAGED_OK')",
            ],
            cwd=repository.repo,
            xdg_state_home=xdg_state,
            home=fake_home,
        )
        assert res_managed_ok.returncode == 0, res_managed_ok.stderr
        assert "MANAGED_OK" in res_managed_ok.stdout


# ---------------------------------------------------------------------------
# P0-3: Structured agent-session allowlist & refusal reachability invariant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client", ["agy", "claude", "codex", "grok"])
def test_p03_agent_session_structured_allowlist_and_denials(tmp_path: Path, client: str) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        fake_home, _ = _make_fake_wc_home(tmp_path, ROOT)
        as_bin = _install_fake_user_cli(fake_home, ".local/bin", "agent-session")
        user_bin_link = fake_home / "bin/agent-session"
        user_bin_link.parent.mkdir(parents=True, exist_ok=True)
        user_bin_link.symlink_to(as_bin)

        safe_report = tmp_path / "report.md"
        safe_report.write_text("# Report\n", encoding="utf-8")
        safe_req = tmp_path / "deliver_req.json"
        safe_req.write_text('{"source":"x"}\n', encoding="utf-8")
        sym_report = tmp_path / "sym_report.md"
        sym_report.symlink_to(safe_report)
        sym_parent = tmp_path / "sym_dir"
        sym_parent.symlink_to(tmp_path)

        extra_env = {"PATH": f"{fake_home / '.local/bin'}:{os.environ.get('PATH', '')}"}

        allowed_commands = [
            f"agent-session deliver request --source-file {safe_report} --drive-grant-id qp-inbox --destination 2026-11-29/report.md --json",
            f"~/bin/agent-session deliver request --source {safe_report} --drive-grant-id qp-inbox --subpath 2026-11-29 --target-name 研报-2026-11-29.md --dry-run --json",
            f"agent-session deliver request --request-file {safe_req} --execute --json",
            "agent-session deliver request --request-b64 eyJ0YXNrIjogInQxIn0= --json",
            "agent-session deliver status --delivery-id dlv-20261129-01 --json",
            "agent-session deliver status --request-id req-20261129-01 --verbose",
            "agent-session deliver inspect --delivery-id dlv-20261129-01 --json",
            "agent-session deliver recover --delivery-id dlv-20261129-01 --execute --json",
            "agent-session deliver list",
            "agent-session deliver list --state VERIFIED_DELIVERED --limit 10 --json",
            "agent-session grant list",
            "agent-session grant list --json",
            "agent-session readiness",
            "agent-session readiness --mode canonical-readonly --repo . --delivery-required --skip-live-drive --json",
            "agent-session readiness --allow-domain api.example.com --allow-domain data.example.org",
            "agent-session coordination probe",
            "agent-session coordination probe --path . --json",
            # Help discovery for allowlisted verbs
            "agent-session --help",
            "agent-session --version",
            "agent-session deliver --help",
            "agent-session deliver request --help",
            "agent-session grant list --help",
            "agent-session readiness --help",
            "agent-session coordination probe --help",
        ]
        for command in allowed_commands:
            entry, payload = _build_shell_hook_payload(client, repository.repo, command)
            res = _invoke_hook(
                tmp_path, entry_name=entry, event="PreToolUse", payload=payload,
                fake_home=fake_home, extra_env=extra_env,
            )
            _assert_shell_decision(client, res, allow=True, command=command)

        denied_commands = [
            # Excluded host-admin verbs
            "agent-session deliver submit --task-id t1 --source report.md",
            f"agent-session deliver adopt --source-file {safe_report}",
            "agent-session deliver execute --delivery-id dlv-1",
            "agent-session grant register --grant-id g1 --prefix gdrive:QP --folder-id fid",
            "agent-session grant revoke --grant-id g1",
            "agent-session grant inspect --grant-id g1",
            "agent-session admit --mode canonical-readonly",
            "agent-session launch --task-id t1",
            "agent-session task list",
            "agent-session task handoff --to-mode managed-worktree",
            "agent-session deliver submit --help",
            "agent-session grant register --help",
            # Shell metacharacters / chaining / redirection / substitution / comments
            "agent-session grant list && rm tracked.txt",
            "agent-session grant list; touch pwn",
            "agent-session grant list | cat",
            "agent-session grant list > out.txt",
            "agent-session deliver status --delivery-id $(whoami)",
            "agent-session deliver status --delivery-id `id`",
            "agent-session grant list # comment",
            # Env override / relative binary
            "PATH=/tmp agent-session grant list",
            "./agent-session grant list",
            # Missing/conflicting xor flags, duplicate/unknown flags, passthrough
            "agent-session deliver request --json",
            f"agent-session deliver request --source {safe_report} --drive-grant-prefix gdrive:QP/Research-Inbox",
            f"agent-session deliver request --source {safe_report} --drive-folder-id 1234567890",
            f"agent-session deliver request --source-file {safe_report} --request-b64 e30=",
            "agent-session deliver status --json",
            "agent-session deliver status --delivery-id a --request-id b",
            "agent-session grant list --unknown x",
            "agent-session grant list -- --extra",
            "agent-session grant list extra",
            # Symlinks, relative paths, sensitive roots & basenames, .git metadata
            f"agent-session deliver request --source-file {sym_report}",
            f"agent-session deliver request --source-file {sym_parent}/report.md",
            "agent-session deliver request --source-file relative.md",
            f"agent-session deliver request --source-file {fake_home}/.ssh/id_rsa",
            f"agent-session deliver request --source-file {fake_home}/.config/rclone/rclone.conf",
            f"agent-session deliver request --source-file {fake_home}/.local/state/agent-toolchain/governance/v1/secret.json",
            "agent-session deliver request --source-file /etc/passwd",
            f"agent-session deliver request --source-file {tmp_path}/.env.local",
            f"agent-session deliver request --source-file {tmp_path}/private.pem",
            f"agent-session deliver request --source-file {repository.repo}/.git/config",
            f"agent-session readiness --repo {fake_home}/.ssh",
            "agent-session deliver request --source-file " + str(safe_report) + " --destination ../escape.md",
        ]
        for command in denied_commands:
            entry, payload = _build_shell_hook_payload(client, repository.repo, command)
            res = _invoke_hook(
                tmp_path, entry_name=entry, event="PreToolUse", payload=payload,
                fake_home=fake_home, extra_env=extra_env,
            )
            _assert_shell_decision(client, res, allow=False, command=command)


@pytest.mark.parametrize("client", ["agy", "claude", "codex", "grok"])
def test_p03_every_refusal_guidance_command_is_reachable_in_denied_context(
    tmp_path: Path, client: str
) -> None:
    """Invariant: every backticked command suggested in a refusal MUST pass replay in the same context."""
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        unleased_wt, _ = acquire_one(repository, task="unleased-p03", authority="unleased-p03")
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        # Real Controller returns NOT_APPLICABLE (allow) for ungoverned outside_dir on `cd`.
        fake_home, _ = _make_fake_wc_home(
            tmp_path, ROOT, allow_paths={str(outside_dir.resolve())}
        )
        _install_fake_research_workspace(fake_home)
        _install_fake_user_cli(fake_home, ".local/bin", "agent-session")
        extra_env = {"PATH": f"{fake_home / '.local/bin'}:{os.environ.get('PATH', '')}"}

        def assert_suggested_commands_reachable(denied_cwd: Path, refusal_reason: str) -> None:
            suggested = _BACKTICK_CMD_RE.findall(refusal_reason)
            assert suggested, f"Refusal message suggested zero reachable commands: {refusal_reason!r}"
            for raw_cmd in suggested:
                replay_cmd = raw_cmd.replace("<directory outside this checkout>", str(outside_dir))
                entry, payload = _build_shell_hook_payload(client, denied_cwd, replay_cmd)
                replay_res = _invoke_hook(
                    tmp_path, entry_name=entry, event="PreToolUse", payload=payload,
                    fake_home=fake_home, extra_env=extra_env,
                )
                _assert_hook_decision(client, replay_res, allow=True)

        # 1. Canonical direct write refusal
        w_entry, w_payload = _build_write_hook_payload(client, repository.repo, repository.repo / "README.md")
        res_write = _invoke_hook(
            tmp_path, entry_name=w_entry, event="PreToolUse", payload=w_payload,
            fake_home=fake_home, extra_env=extra_env,
        )
        _assert_hook_decision(client, res_write, allow=False)
        assert_suggested_commands_reachable(repository.repo, _refusal_text(client, res_write))

        # 2. Canonical trusted host dir write refusal
        h_entry, h_payload = _build_write_hook_payload(
            client, repository.repo, fake_home / ".config/worktree-controller/canonical-readonly-clis.toml"
        )
        res_host = _invoke_hook(
            tmp_path, entry_name=h_entry, event="PreToolUse", payload=h_payload,
            fake_home=fake_home, extra_env=extra_env,
        )
        _assert_hook_decision(client, res_host, allow=False)
        assert_suggested_commands_reachable(repository.repo, _refusal_text(client, res_host))

        if client in FLOOR_CLIENTS:
            # Floor clients never refuse a shell call, so there is no shell refusal to replay.
            return

        # 3. Canonical shell refusal (direct rclone & F2 non-governed worktree-session)
        for bad_shell in (
            "rclone copy /tmp/a gdrive:b",
            f"worktree-session --path {outside_dir} --client-id claude --session-id s1 -- true",
        ):
            s_entry, s_payload = _build_shell_hook_payload(client, repository.repo, bad_shell)
            res_shell = _invoke_hook(
                tmp_path, entry_name=s_entry, event="PreToolUse", payload=s_payload,
                fake_home=fake_home, extra_env=extra_env,
            )
            _assert_hook_decision(client, res_shell, allow=False)
            assert_suggested_commands_reachable(repository.repo, _refusal_text(client, res_shell))

        # 4. Unleased linked-worktree entitlement refusal
        u_entry, u_payload = _build_shell_hook_payload(client, unleased_wt, "python3 -c 'print(1)'")
        res_unleased = _invoke_hook(
            tmp_path, entry_name=u_entry, event="PreToolUse", payload=u_payload,
            fake_home=fake_home, extra_env=extra_env,
        )
        if client == "agy":
            assert json.loads(res_unleased.stdout)["decision"] == "deny"
        else:
            assert res_unleased.returncode == 2
        assert_suggested_commands_reachable(unleased_wt, _refusal_text(client, res_unleased))


# ---------------------------------------------------------------------------
# F6: Resource admission execution lifecycle after clean RELEASED
# ---------------------------------------------------------------------------


def test_f6_host_execution_reusable_after_clean_release_without_mutating_history(
    host, tmp_path: Path  # noqa: F811 - pytest fixture
) -> None:
    # Earlier tests may leave a multiprocessing resource tracker in the pytest process.
    # Exercise settlement from its own childless holder with the same synthetic ledger.
    holder = multiprocessing.get_context("fork").Process(
        target=_exercise_f6_clean_release, args=(host, tmp_path)
    )
    holder.start()
    holder.join()
    assert holder.exitcode == 0
    holder.close()


def _exercise_f6_clean_release(host_fixture, tmp_path: Path) -> None:
    counters, ledger, _ = host_fixture
    target = tmp_path / "work"
    target.mkdir()

    # Run 1 (run_id=None): admit -> bind -> clean settle to RELEASED.
    run1 = resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")["decision"]
    key1 = run1["request_ids"][0]
    resources.host_execution("bind", request_id=key1, holder_pid=os.getpid())
    resources.settle_own_host_execution(key1, holder_pid=os.getpid())
    row1_before = ledger.read()["requests"][key1]
    assert row1_before["state"] == "RELEASED"

    # Run 2 (same path/client/session, run_id=None): succeeds with NEW immutable ledger key & sequence=2.
    run2 = resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")["decision"]
    key2 = run2["request_ids"][0]
    assert key2 != key1
    rows = ledger.read()["requests"]
    assert rows[key1] == row1_before  # Historical row is untouched & immutable.
    assert rows[key2]["state"] == "RESERVED"
    assert rows[key2]["request"]["execution_sequence"] == 2

    # Same-request idempotent replay while Run 2 is RESERVED returns the exact same key2.
    replay2 = resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")["decision"]
    assert replay2["request_ids"] == [key2]
    assert len(ledger.read()["requests"]) == 2

    # Bind & cleanly release Run 2 -> Run 3 gets sequence=3.
    resources.host_execution("bind", request_id=key2, holder_pid=os.getpid())
    # While Run 2 is ALLOCATED, another admit still fails closed with ADMISSION_RECOVERY_REQUIRED.
    with pytest.raises(ControllerError) as live_err:
        resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")
    assert live_err.value.code == "ADMISSION_RECOVERY_REQUIRED"
    resources.settle_own_host_execution(key2, holder_pid=os.getpid())

    # Run 3 enters RESOURCE_WAIT -> idempotent wait poll -> cancel cancels ONLY Run 3 -> stays terminal!
    counters["memory"] = resources.MIN_AVAILABLE_MEMORY
    run3_wait = resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")["decision"]
    key3 = run3_wait["request_ids"][0]
    assert run3_wait["code"] == "RESOURCE_WAIT" and key3 not in {key1, key2}
    assert ledger.read()["requests"][key3]["request"]["execution_sequence"] == 3
    run3_poll = resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")["decision"]
    assert run3_poll["request_ids"] == [key3]

    cancelled = resources.host_execution("cancel", target=target, client_id="claude", session_id="s-f6")["decision"]
    assert cancelled["request_ids"] == [key3]
    rows_after_cancel = ledger.read()["requests"]
    assert rows_after_cancel[key1]["state"] == "RELEASED"
    assert rows_after_cancel[key2]["state"] == "RELEASED"
    assert rows_after_cancel[key3]["state"] == "CANCELLED"

    # After cancellation, re-admitting run_id=None refuses until a fresh explicit run_id is supplied.
    counters["memory"] = 32 * resources.GIB
    with pytest.raises(ControllerError) as cancelled_err:
        resources.host_execution("admit", target=target, client_id="claude", session_id="s-f6")
    assert cancelled_err.value.code == "ADMISSION_RECOVERY_REQUIRED"

    # Explicit fresh run_id succeeds even after cancelled run_id=None!
    explicit = resources.host_execution(
        "admit", target=target, client_id="claude", session_id="s-f6", run_id="r-explicit-1"
    )["decision"]
    key_exp = explicit["request_ids"][0]
    resources.host_execution("bind", request_id=key_exp, holder_pid=os.getpid())
    resources.settle_own_host_execution(key_exp, holder_pid=os.getpid())

    # Replaying an already-completed EXPLICIT run_id raises EXECUTION_RUN_ALREADY_RELEASED (not ADMISSION_RECOVERY_REQUIRED).
    with pytest.raises(ControllerError) as completed_err:
        resources.host_execution(
            "admit", target=target, client_id="claude", session_id="s-f6", run_id="r-explicit-1"
        )
    assert completed_err.value.code == "EXECUTION_RUN_ALREADY_RELEASED"
    assert "fresh --run-id" in str(completed_err.value)

    # A NEW explicit run_id="r-explicit-2" succeeds immediately while r-explicit-1 stays intact.
    explicit2 = resources.host_execution(
        "admit", target=target, client_id="claude", session_id="s-f6", run_id="r-explicit-2"
    )["decision"]
    assert explicit2["code"] == "RESOURCE_AVAILABLE"
    assert explicit2["request_ids"][0] != key_exp


def test_f6_managed_execution_reusable_after_clean_release_and_attention_blocks(
    host, tmp_path: Path  # noqa: F811 - pytest fixture
) -> None:
    _, ledger, _ = host
    with GitRepository(linked=0, policy_text=POLICY) as repository:
        adopt_canonical(repository)
        wt, allocated = acquire_one(repository, task="f6-managed", authority="f6-managed")
        alloc_id = allocated["decision"]["allocation_id"]
        repo_id = MetadataStore(inventory(repository.repo).common_dir).load().repository_id

        # Run 1 (run_id=None) -> admit -> bind -> release.
        admit1 = resources.admit_execution(
            repository.repo, target=wt, owner="module-owner", client_id="claude", session_id="m-f6"
        )["decision"]
        key1 = admit1["request_ids"][0]
        lease1 = writer_lease.acquire_writer_lease(
            repository.repo, target=wt, client_id="claude", holder_pid=os.getpid(), session_id="m-f6"
        )["decision"]
        holder = writer_lease.resolve_holder(str(os.getpid()), client_id="claude", session_id="m-f6")
        resources.bind_execution(repo_id, alloc_id, holder, lease1["lease_id"], required=True)
        writer_lease.release_writer_lease(repository.repo, target=wt, holder=holder, lease_id=lease1["lease_id"])
        resources.release_execution(repo_id, alloc_id, lease1["lease_id"])
        assert ledger.read()["requests"][key1]["state"] == "RELEASED"

        # Run 2 (same managed worktree/client/session, run_id=None) -> admits & binds cleanly!
        admit2 = resources.admit_execution(
            repository.repo, target=wt, owner="module-owner", client_id="claude", session_id="m-f6"
        )["decision"]
        key2 = admit2["request_ids"][0]
        assert key2 != key1 and admit2["code"] == "RESOURCE_AVAILABLE"
        # Idempotent replay of Run 2 while RESERVED stays on key2 without ALLOCATION_OCCUPIED.
        admit2_again = resources.admit_execution(
            repository.repo, target=wt, owner="module-owner", client_id="claude", session_id="m-f6"
        )["decision"]
        assert admit2_again["code"] == "RESOURCE_AVAILABLE"
        assert admit2_again["request_ids"] == [key2]

        lease2 = writer_lease.acquire_writer_lease(
            repository.repo, target=wt, client_id="claude", holder_pid=os.getpid(), session_id="m-f6"
        )["decision"]
        resources.bind_execution(repo_id, alloc_id, holder, lease2["lease_id"], required=True)
        writer_lease.release_writer_lease(repository.repo, target=wt, holder=holder, lease_id=lease2["lease_id"])
        resources.release_execution(repo_id, alloc_id, lease2["lease_id"])
        assert ledger.read()["requests"][key2]["state"] == "RELEASED"

        # Abnormal ATTENTION_REQUIRED row still blocks with ADMISSION_RECOVERY_REQUIRED.
        with ledger.locked():
            state = ledger.read()
            state["requests"][key2]["state"] = "ATTENTION_REQUIRED"
            ledger._save(state)
        with pytest.raises(ControllerError) as attn_err:
            resources.admit_execution(
                repository.repo, target=wt, owner="module-owner", client_id="claude", session_id="m-f6"
            )
        assert attn_err.value.code == "ADMISSION_RECOVERY_REQUIRED"


def test_f6_worktree_session_cli_repeated_invocations_without_run_id_succeed(tmp_path: Path) -> None:
    """End-to-end F6 reproduction: calling worktree-session twice without --run-id succeeds cleanly."""
    work = tmp_path / "scratch"
    work.mkdir()
    xdg_state = tmp_path / "xdg-state"
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    for idx in range(1, 4):
        res = _run_worktree_session_subprocess(
            argv=[
                "--path", str(work),
                "--client-id", "claude",
                "--session-id", "f6-cli-repeat",
                "--",
                sys.executable, "-c", f"print('RUN_{idx}')",
            ],
            cwd=work,
            xdg_state_home=xdg_state,
            home=fake_home,
        )
        assert res.returncode == 0, f"invocation {idx} failed: {res.stderr}"
        assert f"RUN_{idx}" in res.stdout

    ledger_file = xdg_state / "worktree-controller/resource-admission/v1/state.json"
    data = json.loads(ledger_file.read_text(encoding="utf-8"))
    assert len(data["requests"]) == 3
    assert all(row["state"] == "RELEASED" for row in data["requests"].values())
