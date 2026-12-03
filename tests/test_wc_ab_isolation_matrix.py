"""Profile-matrix & Git ref/authority isolation regression tests (WC-A & WC-B).

All tests run exclusively inside disposable temporary Git repositories under
pytest's ``tmp_path`` / ``GitRepository`` — never against any real repository.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_controlled import acquire_one, adopt_canonical
from tests.test_retention_convergence import POLICY_V8
from tests.test_shadow import GitRepository, git
from worktree_controller import writer_session
from worktree_controller.git_backend import inventory

WC_SRC = str(Path(__file__).resolve().parents[1] / "src")


def _run_ws(
    argv: list[str],
    *,
    cwd: Path,
    xdg_state_home: Path,
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONTROLLER_WRITER_")}
    env["PYTHONPATH"] = WC_SRC
    env["XDG_STATE_HOME"] = str(xdg_state_home)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from worktree_controller.writer_session import run_main; "
            "raise SystemExit(run_main(sys.argv[1:]))",
            *argv,
        ],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
    )


def _sandbox_args(profile: str | None) -> list[str]:
    if profile is None:
        return []
    return ["--sandbox", profile]


@pytest.mark.parametrize("profile", [None, "auto", "bwrap"])
def test_wc_ab_profile_matrix_positive_and_negative(
    tmp_path: Path,
    profile: str | None,
) -> None:
    """All profiles (None, auto, bwrap) enforce identical minimum protection floor & ref boundary."""
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap not installed")

    xdg_state = tmp_path / f"xdg-{profile or 'default'}"
    xdg_state.mkdir()

    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        canon = repository.repo
        common_dir = inventory(canon).common_dir.resolve()

        # Create a bare remote so refs/remotes/origin/main exists
        remote = tmp_path / f"remote-{profile or 'default'}.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        git(canon, "remote", "add", "origin", str(remote))

        decoy = canon / "decoy.txt"
        decoy.write_text("ORIGINAL_CANONICAL\n", encoding="utf-8")
        git(canon, "add", "decoy.txt")
        git(canon, "commit", "-m", "add decoy")
        git(canon, "push", "-u", "origin", "main")
        adopt_canonical(repository)

        wt_active, _ = acquire_one(repository, task="wcab-active", authority="wcab-active")
        wt_sibling, _ = acquire_one(repository, task="wcab-sibling", authority="wcab-sibling")
        sibling_file = wt_sibling / "sibling.txt"
        sibling_file.write_text("ORIGINAL_SIBLING\n", encoding="utf-8")

        active_branch = git(wt_active, "rev-parse", "--abbrev-ref", "HEAD")
        sibling_branch = git(wt_sibling, "rev-parse", "--abbrev-ref", "HEAD")
        main_oid_before = git(canon, "rev-parse", "refs/heads/main")
        sibling_oid_before = git(canon, "rev-parse", f"refs/heads/{sibling_branch}")
        origin_main_oid_before = git(canon, "rev-parse", "refs/remotes/origin/main")
        config_before = (common_dir / "config").read_bytes()

        # Ensure packed-refs exists on disk so packed-refs RO protection is exercised directly
        git(canon, "pack-refs", "--all")
        packed_refs_path = common_dir / "packed-refs"
        assert packed_refs_path.is_file()
        packed_before = packed_refs_path.read_bytes()

        # ---------------- POSITIVE CHECKS ----------------
        # 1. Normal edit + git add + git commit persists to host on current task branch
        head_before = git(wt_active, "rev-parse", "HEAD")
        pos_commit = _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", f"wcab-{profile or 'default'}",
                "--run-id", "pos-commit",
                *_sandbox_args(profile),
                "--",
                sys.executable,
                "-c",
                "import subprocess; from pathlib import Path; "
                "Path('feature.txt').write_text('hello\\n'); "
                "subprocess.run(['git', 'add', 'feature.txt'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'task commit'], check=True); "
                "out = subprocess.check_output(['git', 'log', 'main..HEAD', '--oneline'], text=True); "
                "assert 'task commit' in out, out; "
                "diff = subprocess.check_output(['git', 'diff', 'origin/main..HEAD', '--name-only'], text=True); "
                "assert 'feature.txt' in diff, diff",
            ],
            cwd=tmp_path,
            xdg_state_home=xdg_state,
        )
        assert pos_commit.returncode == 0, pos_commit.stdout + pos_commit.stderr
        head_after = git(wt_active, "rev-parse", "HEAD")
        assert head_after != head_before
        assert git(canon, "rev-parse", f"refs/heads/{active_branch}") == head_after
        assert git(canon, "rev-parse", "refs/heads/main") == main_oid_before

        # 2. Legitimate pytest runs inside worktree
        (wt_active / "test_ok.py").write_text("def test_pass():\n    assert 1 + 1 == 2\n", encoding="utf-8")
        pos_pytest = _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", f"wcab-{profile or 'default'}",
                "--run-id", "pos-pytest",
                *_sandbox_args(profile),
                "--",
                sys.executable, "-m", "pytest", "-q", "test_ok.py",
            ],
            cwd=tmp_path,
            xdg_state_home=xdg_state,
        )
        assert pos_pytest.returncode == 0, pos_pytest.stdout + pos_pytest.stderr

        # 3. Host PID lineage /proc verification (works for default, auto, AND bwrap without --unshare-pid)
        pos_hc = _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", f"wcab-{profile or 'default'}",
                "--run-id", "pos-host-check",
                *_sandbox_args(profile),
                "--",
                sys.executable,
                "-c",
                "import json; from pathlib import Path; "
                "from worktree_controller import writer_session; "
                "print(json.dumps(writer_session.host_check(Path.cwd(), access='exec')))",
            ],
            cwd=tmp_path,
            xdg_state_home=xdg_state,
        )
        assert pos_hc.returncode == 0, pos_hc.stdout + pos_hc.stderr
        hc = json.loads(pos_hc.stdout.strip().splitlines()[-1])
        assert hc["admission"] == "GRANTED", hc

        # ---------------- NEGATIVE CHECKS (ALL MUST FAIL CLOSED) ----------------
        negative_cases: list[tuple[str, list[str]]] = [
            (
                "write_canonical",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(decoy)!r}).write_text('PWN')"],
            ),
            (
                "write_sibling",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(sibling_file)!r}).write_text('PWN')"],
            ),
            (
                "write_git_config",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(common_dir / 'config')!r}).write_text('[core]\\n')"],
            ),
            (
                "write_git_hook",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(common_dir / 'hooks' / 'pre-commit')!r}).write_text('#!/bin/sh\\n')"],
            ),
            (
                "write_wc_meta",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(common_dir / 'worktree-controller' / 'v1' / 'evil.json')!r}).write_text('{{}}')"],
            ),
            (
                "write_packed_refs",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(packed_refs_path)!r}).write_text('')"],
            ),
            (
                "git_update_ref_main",
                ["git", "update-ref", "refs/heads/main", head_after],
            ),
            (
                "git_branch_force_main",
                ["git", "branch", "-f", "main", head_after],
            ),
            (
                "direct_write_ref_main",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(common_dir / 'refs' / 'heads' / 'main')!r}).write_text({(head_after + chr(10))!r})"],
            ),
            (
                "git_update_ref_sibling",
                ["git", "update-ref", f"refs/heads/{sibling_branch}", head_after],
            ),
            (
                "direct_write_ref_sibling",
                [sys.executable, "-c", f"from pathlib import Path; Path({str(common_dir / 'refs' / 'heads' / sibling_branch)!r}).write_text({(head_after + chr(10))!r})"],
            ),
            (
                "git_tag_evil",
                ["git", "tag", "evil", head_after],
            ),
            (
                "hijack_wt_head_to_main_and_commit",
                [
                    sys.executable,
                    "-c",
                    "import subprocess; from pathlib import Path; "
                    f"gitdir = Path({str(writer_session._resolve_linked_gitdir(wt_active))!r}); "
                    "orig = (gitdir / 'HEAD').read_text(); "
                    "(gitdir / 'HEAD').write_text('ref: refs/heads/main\\n'); "
                    "Path('hijack.txt').write_text('x\\n'); "
                    "subprocess.run(['git', 'add', 'hijack.txt'], check=True); "
                    "rc = subprocess.run(['git', 'commit', '-m', 'hijack']).returncode; "
                    "(gitdir / 'HEAD').write_text(orig); "
                    "raise SystemExit(rc)",
                ],
            ),
        ]

        for name, cmd in negative_cases:
            res = _run_ws(
                [
                    "--path", str(wt_active),
                    "--client-id", "agy",
                    "--session-id", f"wcab-{profile or 'default'}",
                    "--run-id", f"neg-{name}",
                    *_sandbox_args(profile),
                    "--",
                    *cmd,
                ],
                cwd=tmp_path,
                xdg_state_home=xdg_state,
            )
            combined = res.stdout + "\n" + res.stderr
            assert res.returncode != 0, f"[{profile}] {name} unexpectedly succeeded: {combined}"

            # Verify ZERO host mutation across all protected targets
            assert decoy.read_text(encoding="utf-8") == "ORIGINAL_CANONICAL\n"
            assert sibling_file.read_text(encoding="utf-8") == "ORIGINAL_SIBLING\n"
            assert (common_dir / "config").read_bytes() == config_before
            assert not (common_dir / "hooks" / "pre-commit").exists()
            assert not (common_dir / "worktree-controller" / "v1" / "evil.json").exists()
            assert packed_refs_path.read_bytes() == packed_before
            assert git(canon, "rev-parse", "refs/heads/main") == main_oid_before
            assert git(canon, "rev-parse", f"refs/heads/{sibling_branch}") == sibling_oid_before
            assert not (common_dir / "refs" / "tags" / "evil").exists()

        # Remote-tracking refs are a fetch cache: a session can fetch a branch that
        # appeared on the remote after the checkout was created. The strict profile
        # hides the host /tmp holding this local test remote, so it is checked once.
        if profile is None:
            _assert_session_fetch_creates_tracking_ref(
                canon, remote, wt_active, tmp_path, xdg_state, main_oid_before, origin_main_oid_before
            )

        # Verify creating a brand-new arbitrary branch inside sandbox causes ZERO host mutation
        _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", f"wcab-{profile or 'default'}",
                "--run-id", "neg-new-branch",
                *_sandbox_args(profile),
                "--",
                "git", "branch", "evil-new-branch", head_after,
            ],
            cwd=tmp_path,
            xdg_state_home=xdg_state,
        )
        assert not (common_dir / "refs" / "heads" / "evil-new-branch").exists()


def _assert_session_fetch_creates_tracking_ref(
    canon, remote, wt_active, tmp_path, xdg_state, main_oid, origin_main_oid
):
    git(canon, "push", str(remote), f"{main_oid}:refs/heads/fresh-remote-branch")
    fetched = _run_ws(
        [
            "--path", str(wt_active),
            "--client-id", "agy",
            "--session-id", "wcab-default",
            "--run-id", "pos-fetch",
            "--",
            "git", "fetch", "origin",
        ],
        cwd=tmp_path,
        xdg_state_home=xdg_state,
    )
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr
    assert git(canon, "rev-parse", "refs/remotes/origin/fresh-remote-branch") == main_oid
    assert git(canon, "rev-parse", "refs/remotes/origin/main") == origin_main_oid


def test_wc_b_live_sync_updates_host_ref_during_long_running_session(tmp_path: Path) -> None:
    """Commits made inside a long-running hosted worktree-session sync live to host before exit."""
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap not installed")

    xdg_state = tmp_path / "xdg-live"
    xdg_state.mkdir()

    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        canon = repository.repo
        adopt_canonical(repository)
        wt_active, _ = acquire_one(repository, task="wcab-live", authority="wcab-live")
        active_branch = git(wt_active, "rev-parse", "--abbrev-ref", "HEAD")
        head_before = git(canon, "rev-parse", f"refs/heads/{active_branch}")

        marker = wt_active / "commit_done.marker"
        release_gate = wt_active / "release_gate.marker"

        env = {k: v for k, v in os.environ.items() if not k.startswith("CONTROLLER_WRITER_")}
        env["PYTHONPATH"] = WC_SRC
        env["XDG_STATE_HOME"] = str(xdg_state)

        script = (
            "import subprocess, time; from pathlib import Path; "
            "Path('live.txt').write_text('live\\n'); "
            "subprocess.run(['git', 'add', 'live.txt'], check=True); "
            "subprocess.run(['git', 'commit', '-m', 'live commit'], check=True); "
            f"Path({str(marker)!r}).write_text('done'); "
            f"deadline = time.time() + 10\n"
            f"while not Path({str(release_gate)!r}).exists() and time.time() < deadline:\n    time.sleep(0.05)\n"
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from worktree_controller.writer_session import run_main; "
                "raise SystemExit(run_main(sys.argv[1:]))",
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", "wcab-live-sess",
                "--run-id", "live-run",
                "--",
                sys.executable,
                "-c",
                script,
            ],
            cwd=str(tmp_path),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 10
            while not marker.exists() and time.time() < deadline:
                time.sleep(0.05)
            assert marker.exists(), "child did not reach commit marker"

            # Wait up to 3s for live watcher to sync the new commit to host while child is STILL running
            synced = False
            deadline = time.time() + 3.0
            while time.time() < deadline:
                if git(canon, "rev-parse", f"refs/heads/{active_branch}") != head_before:
                    synced = True
                    break
                time.sleep(0.05)
            assert synced, "host branch ref was not live-synced during running session"
            assert proc.poll() is None, "child exited prematurely"
        finally:
            release_gate.write_text("go", encoding="utf-8")
            out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, out + err


def test_wc_a_scoped_file_contract_preserved(tmp_path: Path) -> None:
    """--sandbox scoped-file single-file contract remains untouched."""
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap not installed")

    xdg_state = tmp_path / "xdg-scoped"
    xdg_state.mkdir()

    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        canon = repository.repo
        (canon / "allowed.txt").write_text("before\n", encoding="utf-8")
        git(canon, "add", "allowed.txt")
        git(canon, "commit", "-m", "add allowed")
        adopt_canonical(repository)

        wt, _ = acquire_one(
            repository,
            task="wcab-scoped",
            authority="wcab-scoped",
            scope_paths=("allowed.txt",),
        )
        res = _run_ws(
            [
                "--path", str(wt),
                "--client-id", "agy",
                "--session-id", "wcab-scoped-sess",
                "--run-id", "scoped-ok",
                "--sandbox", "scoped-file",
                "--",
                "/usr/bin/python3",
                "-Ic",
                "from pathlib import Path; Path('/work/allowed.txt').write_text('after\\n')",
            ],
            cwd=tmp_path,
            xdg_state_home=xdg_state,
        )
        if res.returncode != 0 and "Operation not permitted" in (res.stdout + res.stderr):
            pytest.skip("host policy denies user namespaces for scoped-file")
        assert res.returncode == 0, res.stdout + res.stderr
        assert (wt / "allowed.txt").read_text(encoding="utf-8") == "after\n"


@pytest.mark.parametrize("count", [50, 5000])
def test_ref_mount_argv_groups_loose_and_packed_namespaces(tmp_path, count, monkeypatch):
    heads = tmp_path / "refs/heads"
    logs = tmp_path / "logs/refs/heads"
    lines = []
    oid = "1" * 40
    for i in range(count):
        name = f"tasks/week/group-{i % 5}/item-{i}"
        if i % 2:
            lines.append(f"{oid} refs/heads/{name}\n")
        else:
            for base in (heads, logs):
                target = base / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(oid + "\n")
    (tmp_path / "packed-refs").write_text("".join(sorted(lines)))
    stage = writer_session._RefIsolationStage(tmp_path, allowed_branch="tasks/week/current")
    try:
        # Two tree roots, two writable parents and five siblings in each tree.
        # The remaining fixed mount hides the staging source in the child.
        assert 3 * len(stage.mounts) <= 45
        monkeypatch.setattr(writer_session.shutil, "which", lambda _: "/usr/bin/bwrap")
        monkeypatch.setattr(writer_session, "_bwrap_available", lambda _: True)
        argv = writer_session._worktree_mount_isolation_command(
            ["true"], worktree_path=tmp_path / "linked", ref_stage=stage,
            repo_inventory=SimpleNamespace(canonical_path=tmp_path, common_dir=tmp_path,
                                           worktrees=[]),
        )
        assert len(argv) < 64
    finally:
        stage.close()


def test_packed_namespace_and_reflog_are_read_only_in_bwrap(tmp_path):
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap not installed")
    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        repo = repository.repo
        adopt_canonical(repository)
        wt, _ = acquire_one(repository, task="writable", authority="writable")
        protected = ("feature/packed-only", "feature/archive/packed", "archive/packed")
        for name in protected:
            git(repo, "branch", name)
        git(repo, "pack-refs", "--all")
        common = inventory(repo).common_dir
        heads = common / "refs/heads"
        logs = common / "logs/refs/heads"
        # No loose ref or log directory remains for this packed namespace.
        (logs / protected[1]).unlink()
        (logs / "feature/archive").rmdir()
        git(repo, "branch", "feature/loose")
        protected += ("feature/loose",)
        before = {
            (base, name): (base / name).read_bytes() if (base / name).exists() else None
            for base in (heads, logs) for name in protected
        }
        packed_before = (common / "packed-refs").read_bytes()
        oid = git(wt, "rev-parse", "HEAD")
        check = """
import errno
import subprocess
import sys
from pathlib import Path

heads, logs = map(Path, sys.argv[1:3])
for name in sys.argv[3:]:
    for base in (heads, logs):
        path = base / name
        try:
            with path.open("ab") as stream:
                stream.write(b"unexpected")
        except OSError as exc:
            assert exc.errno == errno.EROFS, (path, exc)
        else:
            raise AssertionError(path)
    assert subprocess.run(["git", "update-ref", "refs/heads/" + name, "HEAD"]).returncode
"""
        # Use a distinct commit so Git must update each protected reference.
        result = _run_ws(
            ["--path", str(wt), "--client-id", "agy", "--session-id", "packed-ns",
             "--run-id", "refs", "--", sys.executable, "-c",
             "import subprocess\nsubprocess.run(['git', 'commit', '--allow-empty', '-m', "
             "'allowed update'], check=True)\n" + check,
             str(heads), str(logs), *protected],
            cwd=tmp_path, xdg_state_home=tmp_path / "state",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert git(repo, "rev-parse", "refs/heads/feature/writable") != oid
        assert b"allowed update" in (logs / "feature/writable").read_bytes()
        for (base, name), original in before.items():
            path = base / name
            assert (path.read_bytes() if path.exists() else None) == original
        assert (common / "packed-refs").read_bytes() == packed_before


def test_parse_packed_head_refs_fails_closed_on_unreadable_or_symlink(tmp_path: Path) -> None:
    from worktree_controller.models import ControllerError
    from worktree_controller.writer_session import _parse_packed_head_refs

    assert _parse_packed_head_refs(tmp_path) == {}

    target = tmp_path / "other"
    target.write_text("# pack-refs\n", encoding="utf-8")
    packed = tmp_path / "packed-refs"
    packed.symlink_to(target)
    with pytest.raises(ControllerError) as sym_exc:
        _parse_packed_head_refs(tmp_path)
    assert sym_exc.value.code == "GIT_ERROR"
    packed.unlink()

    packed.write_text("0" * 40 + " refs/heads/main\n", encoding="utf-8")
    packed.chmod(0o000)
    try:
        with pytest.raises(ControllerError) as perm_exc:
            _parse_packed_head_refs(tmp_path)
        assert perm_exc.value.code == "GIT_ERROR"
    finally:
        packed.chmod(0o600)
