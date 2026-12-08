"""Kernel write floor for agent shell calls and the consumer rewrite that routes to it."""

from __future__ import annotations

import json
import os
import runpy
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_controlled import acquire_one, adopt_canonical
from tests.test_host_hook_security import (
    ROOT,
    _build_shell_hook_payload,
    _invoke_hook,
    _make_fake_wc_home,
)
from tests.test_retention_convergence import POLICY_V8
from tests.test_shadow import GitRepository, git
from worktree_controller import floor_exec, writer_session
from worktree_controller.controller import status
from worktree_controller.models import ControllerError
from worktree_controller.writer_lease import acquire_writer_lease, resolve_holder

needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap unavailable")


def _run_floor(argv_prefix: list[str], script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*argv_prefix, script], cwd=cwd, capture_output=True, text=True, check=False
    )


def _floor_prefix(
    repository: GitRepository, writable: set[Path], cwd: Path, home: Path
) -> list[str]:
    repositories = floor_exec.discover((repository.root,))
    return [
        str(shutil.which("bwrap")),
        "--bind", "/", "/",
        "--dev-bind", "/dev", "/dev",
        *floor_exec.mount_arguments(repositories, writable, cwd=cwd, home=home),
        "--chdir", str(cwd),
        "--", "/bin/bash", "-c",
    ]  # fmt: skip


def test_search_roots_require_explicit_host_config(tmp_path: Path) -> None:
    with pytest.raises(ControllerError) as missing:
        floor_exec.search_roots(tmp_path / "floor.toml")
    assert missing.value.code == "FLOOR_CONFIG_MISSING"
    config = tmp_path / "floor.toml"
    config.write_text('schema_version = 1\nsearch_roots = ["relative"]\n', encoding="utf-8")
    with pytest.raises(ControllerError) as invalid:
        floor_exec.search_roots(config)
    assert invalid.value.code == "FLOOR_CONFIG_INVALID"
    config.write_text(f'schema_version = 1\nsearch_roots = ["{tmp_path}"]\n', encoding="utf-8")
    assert floor_exec.search_roots(config) == (tmp_path.resolve(),)


def test_discover_lists_governed_canonical_and_linked_worktrees() -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        linked, _ = acquire_one(repository, task="floor-a", authority="floor-a")
        found = floor_exec.discover((repository.root,))
        assert [r.canonical for r in found] == [repository.repo.resolve()]
        assert found[0].protected is True
        assert linked.resolve() in found[0].linked


@pytest.fixture(params=["lock", "policy", "metadata"])
def marker_repository(request):
    with GitRepository(policy=False) as repository:
        root = repository.repo
        policy = root / ".agents/worktree-policy.toml"
        metadata = root / ".git/worktree-controller/v1/repo.json"
        if request.param == "lock":
            metadata.parent.mkdir(parents=True)
            metadata.with_name("repo.lock").touch(mode=0o600)
            assert status(root)["repository"]["policy_present"] is False
            assert not metadata.exists()
        else:
            policy.parent.mkdir()
            policy.write_text(POLICY_V8)
            if request.param == "metadata":
                adopt_canonical(repository)
                policy.unlink()
                assert metadata.is_file()
            else:
                assert not metadata.parent.exists()
        yield repository, request.param != "lock"


def test_governance_markers_across_checkouts(marker_repository) -> None:
    repository, governed = marker_repository
    root = repository.repo
    linked = repository.linked[0]
    inspect_root = runpy.run_path(str(ROOT / "scripts/controller-consumer"))["inspect_governed_root"]
    found = floor_exec.discover((repository.root,))
    assert [r.canonical for r in found] == ([root] if governed else [])
    for checkout, kind in ((root, "canonical"), (linked, "linked")):
        # Check the commondir hint independently of successful Git discovery.
        assert writer_session._governance_marker(checkout) is governed
        assert writer_session.governed_target(checkout, load_metadata=False) == (
            (root, checkout) if governed else None
        )
        expected_kind = kind if governed else "outside"
        assert inspect_root(checkout)[0] == expected_kind
        # A dependency repository with only a query lock still belongs to the enclosing floor.
        child = checkout / "dependency"
        git(checkout, "init", str(child))
        lock = child / ".git/worktree-controller/v1/repo.lock"
        lock.parent.mkdir(parents=True)
        lock.touch()
        assert inspect_root(child)[0] == expected_kind


@needs_bwrap
def test_floor_write_access_by_governance_marker(marker_repository, tmp_path: Path) -> None:
    repository, governed = marker_repository
    root = repository.repo
    prefix = _floor_prefix(repository, set(), root, tmp_path)
    probe = _run_floor(prefix, "LC_ALL=C git worktree add -b probe ../probe HEAD", root)
    if governed:
        assert probe.returncode != 0 and "Read-only file system" in probe.stderr
        for checkout in (root, *repository.linked):
            write = _run_floor(prefix, f"LC_ALL=C touch {shlex.quote(str(checkout / 'probe'))}", root)
            assert write.returncode != 0 and "Read-only file system" in write.stderr
    else:
        assert probe.returncode == 0, probe.stderr
        assert (root.parent / "probe/.git").is_file()


@needs_bwrap
def test_floor_blocks_unheld_governed_writes_and_keeps_reads(tmp_path: Path, monkeypatch) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        linked, _ = acquire_one(repository, task="floor-b", authority="floor-b")
        outside = tmp_path / "outside"
        outside.mkdir()
        git(repository.repo, "pack-refs", "--all")
        prefix = _floor_prefix(repository, set(), outside, tmp_path / "home")
        canonical_floor = _floor_prefix(repository, set(), repository.repo, tmp_path / "home")
        repositories = floor_exec.discover((repository.root,))
        command = "git tag -a v1.0.0 -m release HEAD"
        request = floor_exec._release_tag(command, repository.repo, repositories)
        assert request is not None
        assert floor_exec._release_tag(f"git -C {repository.repo} tag -a v1.0.0 HEAD", outside, repositories)
        assert floor_exec._release_tag("git tag -a v1.0.0\n-m release", repository.repo, repositories) is None
        assert floor_exec._release_tag("git tag -a -f v1.0.0 -m x", repository.repo, repositories) is None
        monkeypatch.setattr(floor_exec, "search_roots", lambda: (repository.root,))
        monkeypatch.chdir(outside)
        argv = ["--client-id", "codex", "--session-id", "release", "--"]
        assert floor_exec.main([*argv, f"git -C {shlex.quote(str(repository.repo))} tag -a v1.0.0 -m release HEAD"]) == 0
        original = git(repository.repo, "rev-parse", "v1.0.0")
        assert git(repository.repo, "cat-file", "-t", original) == "tag"
        assert _run_floor(canonical_floor, "test ! -w .git/refs/tags", repository.repo).returncode == 0
        assert floor_exec._create_release_tag(request, canonical_floor) != 0
        git(repository.repo, "pack-refs", "--all")
        assert floor_exec._create_release_tag(request, canonical_floor) != 0
        assert git(repository.repo, "rev-parse", "v1.0.0") == original

        editor = tmp_path / "tag-editor"
        editor.write_text('#!/bin/sh\necho "edited annotation" > "$1"\n')
        editor.chmod(0o755)
        monkeypatch.setenv("GIT_EDITOR", str(editor))
        assert floor_exec.main([*argv, f"git -C {shlex.quote(str(repository.repo))} tag -a v1.0.2 HEAD"]) == 0
        assert "edited annotation" in git(repository.repo, "cat-file", "-p", "v1.0.2")

        hook_log = tmp_path / "ref-hooks"
        hook = repository.repo / ".git/hooks/reference-transaction"
        hook.write_text(
            f'#!/bin/sh\necho "$1" >> {shlex.quote(str(hook_log))}\n'
            f'test ! -w .git/refs/tags || echo writable >> {shlex.quote(str(hook_log))}\n'
            'test "$1" != prepared || exit 17\n'
        )
        hook.chmod(0o755)
        refused = floor_exec._release_tag("git tag -a v1.0.1 -m next", repository.repo, repositories)
        assert refused and floor_exec._create_release_tag(refused, canonical_floor) != 0
        # Newer Git also notifies the hook before locking refs.
        assert hook_log.read_text().splitlines() in (
            ["prepared", "aborted"], ["preparing", "prepared", "aborted"],
        )
        assert git(repository.repo, "tag", "-l", "v1.0.1") == ""

        read = _run_floor(
            prefix, f"git -C {shlex.quote(str(repository.repo))} log -1 --oneline", outside
        )
        assert read.returncode == 0, read.stderr

        for target in (repository.repo / "new.txt", linked / "new.txt"):
            denied = _run_floor(prefix, f"touch {shlex.quote(str(target))}", outside)
            assert denied.returncode != 0
            assert not target.exists()

        branch = _run_floor(
            prefix, f"git -C {shlex.quote(str(repository.repo))} branch floor-probe", outside
        )
        assert branch.returncode != 0
        assert (outside / "free.txt").exists() is False
        free = _run_floor(prefix, "echo ok > free.txt", outside)
        assert free.returncode == 0 and (outside / "free.txt").read_text() == "ok\n"


@needs_bwrap
def test_readonly_controller_queries_take_their_lock_under_the_floor(tmp_path: Path) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        outside = tmp_path / "outside"
        outside.mkdir()
        prefix = _floor_prefix(repository, set(), outside, tmp_path / "home")
        controller = shutil.which("worktree-controller", path=str(ROOT / ".venv/bin"))
        query = _run_floor(
            prefix,
            f"{controller} status --repo {shlex.quote(str(repository.repo))} --json | cat",
            outside,
        )
        assert query.returncode == 0, query.stderr
        report = json.loads(query.stdout)
        assert report["errors"] == [], report["decision"]


@needs_bwrap
def test_floor_lets_the_held_worktree_commit(tmp_path: Path) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        held, _ = acquire_one(repository, task="floor-c", authority="floor-c")
        other, _ = acquire_one(repository, task="floor-d", authority="floor-d")
        prefix = _floor_prefix(repository, {held.resolve()}, held, tmp_path / "home")
        commit = _run_floor(
            prefix,
            "echo x > held.txt && git add held.txt && git commit -q -m held && git rev-parse HEAD",
            held,
        )
        assert commit.returncode == 0, commit.stderr
        denied = _run_floor(prefix, f"touch {shlex.quote(str(other / 'x'))}", held)
        assert denied.returncode != 0


def test_held_worktrees_follow_the_real_writer_lease() -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        held, _ = acquire_one(repository, task="floor-e", authority="floor-e")
        other, _ = acquire_one(repository, task="floor-f", authority="floor-f")
        found = floor_exec.discover((repository.root,))[0]
        selector = str(os.getpid())
        holder = resolve_holder(selector, client_id="floorclient", session_id="floor-s")
        assert (
            floor_exec.held_worktrees(
                found, holder, client_id="floorclient", selector=selector, session_id="floor-s"
            )
            == []
        )
        acquire_writer_lease(
            repository.repo,
            target=held,
            client_id="floorclient",
            holder_pid=os.getpid(),
            session_id="floor-s",
        )
        assert floor_exec.held_worktrees(
            found, holder, client_id="floorclient", selector=selector, session_id="floor-s"
        ) == [held.resolve()]
        assert other.resolve() not in floor_exec.held_worktrees(
            found, holder, client_id="floorclient", selector=selector, session_id="floor-s"
        )


def test_canonical_cwd_protects_host_tool_dirs_and_keeps_rclone_visible(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for name in ("bin", ".local/bin", ".config/rclone"):
        (home / name).mkdir(parents=True)
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        found = floor_exec.discover((repository.root,))
        inside = floor_exec.mount_arguments(found, set(), cwd=repository.repo.resolve(), home=home)
        outside = floor_exec.mount_arguments(found, set(), cwd=tmp_path, home=home)
    assert ["--ro-bind", str(home / "bin"), str(home / "bin")] == inside[
        inside.index(str(home / "bin")) - 1 : inside.index(str(home / "bin")) + 2
    ]
    assert str(home / ".config/rclone") not in inside
    assert str(home / "bin") not in outside


def test_floor_exec_main_appends_the_cwd_report_to_the_floored_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    (home / ".config/worktree-controller").mkdir(parents=True)
    (home / ".config/worktree-controller/floor.toml").write_text(
        f'schema_version = 1\nsearch_roots = ["{tmp_path / "roots"}"]\n', encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(floor_exec.shutil, "which", lambda name: "/usr/bin/bwrap")
    # A marker in the caller's environment never switches the floor off.
    monkeypatch.setenv(floor_exec.FLOOR_ENV_MARKER, "1")
    monkeypatch.setenv("CONTROLLER_WRITER_MODE", "host-managed-v2")
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "cwd.txt"
    assert (
        floor_exec.main(
            ["--client-id", "claude", "--session-id", "s", "--report-cwd", str(report),
             "--explain", "cd /; true"]
        )
        == 0
    )  # fmt: skip
    launch = json.loads(capsys.readouterr().out)
    assert launch[0] == "/usr/bin/bwrap"
    assert launch[-3:-1] == ["/bin/bash", "-c"]
    # Run the floored script itself to check the report it carries.
    result = subprocess.run(["/bin/bash", "-c", launch[-1]], cwd=tmp_path, check=False)
    assert result.returncode == 0
    assert report.read_text().strip() == "/"


def test_floor_exec_refuses_without_host_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(floor_exec.shutil, "which", lambda name: "/usr/bin/bwrap")
    assert floor_exec.main(["--client-id", "claude", "--session-id", "s", "true"]) == 2
    assert "FLOOR_CONFIG_MISSING" in capsys.readouterr().err


# --- consumer rewrite ---------------------------------------------------------------


def _shell_payload(client: str, cwd: Path, command: str) -> dict:
    tool, key = ("Bash", "command") if client == "claude" else ("exec_command", "cmd")
    return {
        "hook_event_name": "PreToolUse",
        "cwd": str(cwd),
        "session_id": f"{client}-floor",
        "tool_name": tool,
        "tool_input": {key: command, "timeout": 5},
    }


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize(
    "command",
    [
        "python3 --version",
        "rm -rf tracked.txt",
        "echo '## 治理/接续" + "本约定适用于任务受阻时" * 20 + "' | wc -c",
        "qp-nexus brief --repo .",
    ],
)
def test_shell_calls_are_rewritten_to_floor_exec(tmp_path: Path, client: str, command: str) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        fake_home, log_file = _make_fake_wc_home(tmp_path, ROOT)
        res = _invoke_hook(
            tmp_path,
            entry_name=f"{client}-worktree-hook",
            event="PreToolUse",
            payload=_shell_payload(client, repository.repo, command),
            fake_home=fake_home,
        )
    assert res.returncode == 0, res.stderr
    output = json.loads(res.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "allow"
    updated = output["updatedInput"]
    assert updated["timeout"] == 5
    rewritten = updated["command"]
    assert "writer-session floor-exec" in rewritten
    assert f"--session-id {client}-floor" in rewritten
    assert shlex.quote(command) in rewritten
    if client == "codex":
        assert updated["cmd"] == rewritten
        assert "--report-cwd" not in rewritten
    else:
        assert "--report-cwd" in rewritten
    # No Controller round trip is needed to decide a shell call.
    assert not log_file.exists() or "writer-session" not in log_file.read_text()


def _install_trusted_cli(fake_home: Path, name: str) -> Path:
    exe = fake_home / ".local/bin" / name
    if not exe.exists():
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    for directory in (fake_home, fake_home / ".local", fake_home / ".local/bin"):
        os.chmod(directory, 0o755)
    return exe


@pytest.mark.parametrize("client", ["agy", "claude", "codex"])
@pytest.mark.parametrize(
    ("command", "exempt"),
    [
        ("worktree-controller status --json", True),
        ('git-finalize --mode commit-only -m "subject\n\nbody"', True),
        ("worktree-controller review --reason 'one\ntwo'", True),
        ("worktree-controller status\nworktree-controller status", False),
        ("git-finalize --summary --repo /x --mode verify-only", True),
        ("worktree-controller status --json | jq .", False),
        ("worktree-controller status --json; rm -rf x", False),
        ("worktree-controller status --repo $HOME", False),
        ("python3 -m worktree_controller status", False),
    ],
)
def test_only_plain_trusted_governance_calls_skip_the_floor(
    tmp_path: Path, client: str, command: str, exempt: bool
) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        fake_home, _ = _make_fake_wc_home(tmp_path, ROOT)
        _install_trusted_cli(fake_home, "worktree-controller")
        _install_trusted_cli(fake_home, "git-finalize")
        entry, payload = _build_shell_hook_payload(client, repository.repo, command)
        res = _invoke_hook(
            tmp_path,
            entry_name=entry,
            event="PreToolUse",
            payload=payload,
            fake_home=fake_home,
        )
    assert res.returncode == 0, res.stderr
    rewritten = "writer-session floor-exec" in res.stdout
    assert rewritten is (not exempt)


def test_rewritten_claude_command_restores_cwd_and_exit_status(tmp_path: Path) -> None:
    consumer = __import__("runpy").run_path(str(ROOT / "scripts/controller-consumer"))
    rewritten = consumer["_floor_command"]("claude", "cd /usr; exit 3", "s")
    # Replace the launcher with a stand-in that behaves like floor-exec inside a floor.
    stand_in = tmp_path / "launcher"
    stand_in.write_text(
        "#!/bin/bash\n"
        'while [ "$1" != "--" ]; do if [ "$1" = "--report-cwd" ]; then r=$2; fi; shift; done\n'
        "shift; exec bash -c \"$1\"$'\\n''__wc_rc=$?; pwd -P >'\"$r\"'; exit \"$__wc_rc\"'\n",
        encoding="utf-8",
    )
    stand_in.chmod(0o755)
    launcher = shlex.quote(str(Path.home() / ".local/bin/worktree-controller"))
    script = rewritten.replace(launcher, str(stand_in)) + '; echo "rc=$? cwd=$PWD"'
    result = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    # `exit` inside the floor skips the report, so the outer shell stays put.
    assert result.stdout.strip() == f"rc=3 cwd={tmp_path}"
    rewritten = consumer["_floor_command"]("claude", "cd /usr", "s")
    script = rewritten.replace(launcher, str(stand_in)) + '; echo "rc=$? cwd=$PWD"'
    result = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert result.stdout.strip() == "rc=0 cwd=/usr"


@needs_bwrap
def test_floor_survives_a_worktree_removed_after_discovery(tmp_path: Path) -> None:
    """Another session may release a checkout between discovery and bwrap's mount."""
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        vanishing, _ = acquire_one(repository, task="floor-v1", authority="floor-v1")
        kept, _ = acquire_one(repository, task="floor-v2", authority="floor-v2")
        outside = tmp_path / "outside"
        outside.mkdir()
        prefix = _floor_prefix(repository, set(), outside, tmp_path / "home")
        assert ["--ro-bind-try", str(vanishing.resolve()), str(vanishing.resolve())] == prefix[
            prefix.index(str(vanishing.resolve())) - 1 : prefix.index(str(vanishing.resolve())) + 2
        ]
        assert prefix[prefix.index(str(repository.repo.resolve())) - 1] == "--ro-bind"
        shutil.rmtree(vanishing)

        ran = _run_floor(prefix, "echo ok > free.txt", outside)
        assert ran.returncode == 0, ran.stderr
        denied = _run_floor(prefix, f"touch {shlex.quote(str(kept / 'new.txt'))}", outside)
        assert denied.returncode != 0
        assert not (kept / "new.txt").exists()


@needs_bwrap
def test_writer_session_survives_a_sibling_removed_after_inventory(tmp_path: Path) -> None:
    from worktree_controller import writer_session

    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        held, _ = acquire_one(repository, task="floor-w1", authority="floor-w1")
        sibling, _ = acquire_one(repository, task="floor-w2", authority="floor-w2")
        argv = writer_session._worktree_mount_isolation_command(
            ["/bin/sh", "-c", f"touch {shlex.quote(str(held / 'ok.txt'))}"],
            worktree_path=held,
        )
        position = argv.index(str(sibling.resolve()))
        assert argv[position - 1] == "--ro-bind-try"
        assert argv[argv.index(str(repository.repo.resolve())) - 1] == "--ro-bind"
        shutil.rmtree(sibling)

        ran = subprocess.run(argv, capture_output=True, text=True, check=False)
        assert ran.returncode == 0, ran.stderr
        assert (held / "ok.txt").exists()


def test_default_worktree_root_uses_optional_floor_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert floor_exec.default_worktree_root(tmp_path / "missing.toml") == tmp_path / "worktrees"

    config = tmp_path / "floor.toml"
    config.write_text(f'schema_version = 1\nsearch_roots = ["{tmp_path}"]\n', encoding="utf-8")
    assert floor_exec.default_worktree_root(config) == tmp_path / "worktrees"

    config.write_text(
        f'schema_version = 1\nsearch_roots = ["{tmp_path}"]\ndefault_worktree_root = "relative"\n',
        encoding="utf-8",
    )
    with pytest.raises(ControllerError) as invalid:
        floor_exec.default_worktree_root(config)
    assert invalid.value.code == "FLOOR_CONFIG_INVALID"

    custom_root = tmp_path / "workspace" / "worktrees"
    config.write_text(
        f'schema_version = 1\nsearch_roots = ["{tmp_path}"]\ndefault_worktree_root = "{custom_root}"\n',
        encoding="utf-8",
    )
    assert floor_exec.default_worktree_root(config) == custom_root.resolve(strict=False)


def test_acquire_respects_configured_default_worktree_root_and_keeps_legacy_paths(
    tmp_path: Path, monkeypatch
) -> None:
    from worktree_controller import lifecycle

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    custom_root = home / "workspace" / "worktrees"
    floor_cfg = home / ".config" / "worktree-controller" / "floor.toml"
    floor_cfg.parent.mkdir(parents=True)

    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        floor_cfg.write_text(
            f'schema_version = 1\nsearch_roots = ["{repository.root}"]\n',
            encoding="utf-8",
        )
        legacy_wt, _ = acquire_one(repository, task="legacy-wt", authority="legacy-wt")
        assert legacy_wt.parent == (home / "worktrees" / repository.repo.name).resolve(strict=False) or legacy_wt.is_relative_to(repository.root)

        floor_cfg.write_text(
            f'schema_version = 1\nsearch_roots = ["{repository.root}"]\ndefault_worktree_root = "{custom_root}"\n',
            encoding="utf-8",
        )
        res = lifecycle.acquire(
            repository.repo,
            task_key="new-root-wt",
            authority_key="new-root-wt",
            module="core",
            role="feature",
            owner="owner-new-root",
            branch="feat/new-root-wt",
            base_ref="main",
        )
        new_path = Path(res["decision"]["path"])
        assert new_path == custom_root.resolve(strict=False) / repository.repo.name / "new-root-wt"
        assert new_path.is_dir()

        st = status(repository.repo)
        observed_paths = {Path(row["path"]).resolve() for row in st["worktrees"]}
        assert legacy_wt.resolve() in observed_paths
        assert new_path.resolve() in observed_paths
