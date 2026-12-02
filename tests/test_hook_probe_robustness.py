"""Hook decisions must not crash on command text that is not a usable path."""

from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

from tests.test_controlled import acquire_one, adopt_canonical
from tests.test_host_hook_security import (
    CONSUMER_SCRIPT,
    ROOT,
    _assert_hook_decision,
    _build_shell_hook_payload,
    _invoke_hook,
    _make_fake_wc_home,
)
from tests.test_retention_convergence import POLICY_V8
from tests.test_shadow import GitRepository

# One shell word longer than NAME_MAX (255 bytes) that contains "/": a Markdown
# paragraph passed as an argument, as observed in real Codex sessions.
_LONG_TEXT = (
    "## 治理工具的宿主维护接续（v1）" + "本约定适用于任务受阻时如何接续原任务。" * 12 + "/`c"
)


@pytest.mark.parametrize(
    "command",
    [
        f"python3 -c 'import sys; print(sys.argv)' '{_LONG_TEXT}'",
        "python3 -c 'print(1)' /root/production/x",
        "python3 -c 'print(1)' " + "a/" + "b" * 5000,
    ],
)
@pytest.mark.parametrize("client", ["agy", "claude", "codex", "grok"])
def test_unprobeable_path_tokens_do_not_crash_the_hook(
    tmp_path: Path, client: str, command: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    fake_home, _ = _make_fake_wc_home(tmp_path, ROOT)
    entry, payload = _build_shell_hook_payload(client, outside, command)
    res = _invoke_hook(
        tmp_path, entry_name=entry, event="PreToolUse", payload=payload, fake_home=fake_home
    )
    _assert_hook_decision(client, res, allow=True)
    assert "Errno" not in res.stdout + res.stderr


def test_long_token_in_leased_worktree_checks_that_worktree(tmp_path: Path) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        leased_wt, _ = acquire_one(repository, task="probe", authority="probe")
        fake_home, log_file = _make_fake_wc_home(
            tmp_path, ROOT, allow_paths={str(leased_wt.resolve())}
        )
        entry, payload = _build_shell_hook_payload(
            "codex", leased_wt, f"python3 -c 'print(1)' '{_LONG_TEXT}'"
        )
        res = _invoke_hook(
            tmp_path, entry_name=entry, event="PreToolUse", payload=payload, fake_home=fake_home
        )
        assert res.returncode == 0, res.stderr
        # The shell call is no longer classified: the kernel floor decides its writes.
        updated = json.loads(res.stdout)["hookSpecificOutput"]["updatedInput"]
        assert "writer-session floor-exec" in updated["cmd"]


def test_codex_apply_patch_reads_command_field(tmp_path: Path) -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        adopt_canonical(repository)
        leased_wt, _ = acquire_one(repository, task="patch", authority="patch")
        other_wt, _ = acquire_one(repository, task="patch-other", authority="patch-other")
        fake_home, _ = _make_fake_wc_home(tmp_path, ROOT, allow_paths={str(leased_wt.resolve())})

        def run(cwd: Path, target: str):
            return _invoke_hook(
                tmp_path,
                entry_name="codex-worktree-hook",
                event="PreToolUse",
                payload={
                    "hook_event_name": "PreToolUse",
                    "cwd": str(cwd),
                    "session_id": "codex-s1",
                    "tool_name": "apply_patch",
                    "tool_input": {
                        "command": f"*** Begin Patch\n*** Add File: {target}\n+ok\n*** End Patch\n"
                    },
                },
                fake_home=fake_home,
            )

        ok = run(leased_wt, "notes.md")
        assert ok.returncode == 0, ok.stderr
        assert json.loads(ok.stdout) == {}

        refused = run(leased_wt, str(other_wt / "notes.md"))
        assert refused.returncode == 2
        assert "target is missing" not in refused.stderr
        assert "BLOCK_WRITER_LEASE_REQUIRED" in refused.stderr

        canonical = run(leased_wt, str(repository.repo / "notes.md"))
        assert canonical.returncode == 2
        assert "canonical" in canonical.stderr.lower()


def test_refusal_keeps_controller_stderr_when_stdout_is_not_a_decision() -> None:
    consumer = runpy.run_path(str(CONSUMER_SCRIPT))
    text = consumer["_format_refusal"]("not json", "Traceback ...\nRuntimeError: store locked\n")
    assert "store locked" in text
    assert consumer["_format_refusal"]("", "").endswith("trusted host terminal)")
