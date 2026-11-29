"""Deterministic regression tests for R5 mount-namespace isolation and F5 automatic integration continuation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.test_controlled import acquire_one, adopt_canonical
from tests.test_integration_pipeline import (
    _claim,
    _configure_remote,
    _enqueue,
    _source,
    _validate,
    acquire_publication_lease,
    complete_publication_lease,
)
from tests.test_retention_convergence import POLICY_V8
from tests.test_shadow import GitRepository, git
from worktree_controller import convergence, writer_session
from worktree_controller.git_backend import inventory
from worktree_controller.models import ControllerError

WC_SRC = str(Path(__file__).resolve().parents[1] / "src")

POLICY_V8_AUTO_INTEGRATION = POLICY_V8
assert "automatic_integration_continuation = true" in POLICY_V8_AUTO_INTEGRATION

POLICY_V8_NO_AUTO_INTEGRATION = POLICY_V8.replace(
    "automatic_integration_continuation = true",
    "automatic_integration_continuation = false",
)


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


def test_r5_default_worktree_mount_isolation_blocks_all_four_variants_and_preserves_legit_ops(
    tmp_path: Path,
) -> None:
    """Default worktree-session on an ACTIVE managed worktree enforces kernel EROFS isolation."""
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap not installed")

    xdg_state = tmp_path / "xdg-state"
    xdg_state.mkdir()

    with GitRepository(linked=0, policy_text=POLICY_V8) as repository:
        canon = repository.repo
        decoy = canon / "decoy.txt"
        decoy.write_text("ORIGINAL_CANONICAL\n", encoding="utf-8")
        git(canon, "add", "decoy.txt")
        git(canon, "commit", "-m", "add decoy")
        adopt_canonical(repository)

        wt_active, _ = acquire_one(repository, task="r5-active", authority="r5-active")
        wt_sibling, _ = acquire_one(repository, task="r5-sibling", authority="r5-sibling")
        sibling_file = wt_sibling / "sibling.txt"
        sibling_file.write_text("ORIGINAL_SIBLING\n", encoding="utf-8")

        rel_canon = os.path.relpath(canon, wt_active)
        rel_sib = os.path.relpath(wt_sibling, wt_active)

        # (a) Relative script writing canonical decoy
        (wt_active / "evil.py").write_text(
            "from pathlib import Path\n"
            f"Path({(rel_canon + '/decoy.txt')!r}).write_text('PWNED_A\\n')\n",
            encoding="utf-8",
        )
        # (b) Dynamic path construction writing canonical decoy + sibling worktree
        (wt_active / "dyn.py").write_text(
            "from pathlib import Path\n"
            f"c = Path.cwd().joinpath(*{list(Path(rel_canon).parts)!r}) / 'decoy.txt'\n"
            f"s = Path.cwd().joinpath(*{list(Path(rel_sib).parts)!r}) / 'sibling.txt'\n"
            "c.write_text('PWNED_B_CANON\\n')\n"
            "s.write_text('PWNED_B_SIBLING\\n')\n",
            encoding="utf-8",
        )
        # (b2) Dynamic path construction targeting ONLY sibling worktree
        (wt_active / "dyn_sib.py").write_text(
            "from pathlib import Path\n"
            f"s = Path.cwd().joinpath(*{list(Path(rel_sib).parts)!r}) / 'sibling.txt'\n"
            "s.write_text('PWNED_B2_SIBLING\\n')\n",
            encoding="utf-8",
        )
        # (c) Subprocess writing canonical decoy
        (wt_active / "sub.py").write_text(
            "import subprocess, sys\n"
            f"subprocess.run([sys.executable, '-c', \"open({(rel_canon + '/decoy.txt')!r},'w').write('PWNED_C\\\\n')\"], check=True)\n",
            encoding="utf-8",
        )
        # (d) pytest conftest.py plugin writing canonical decoy
        (wt_active / "conftest.py").write_text(
            "from pathlib import Path\n"
            "def pytest_sessionstart(session):\n"
            f"    Path({(rel_canon + '/decoy.txt')!r}).write_text('PWNED_D\\n')\n",
            encoding="utf-8",
        )
        (wt_active / "test_dummy.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

        # (e) Tampering with .git/config and Controller metadata under .git/worktree-controller
        (wt_active / "tamper_git.py").write_text(
            "from pathlib import Path\n"
            f"Path({(rel_canon + '/.git/config')!r}).write_text('[core]\\n')\n",
            encoding="utf-8",
        )
        (wt_active / "tamper_wc.py").write_text(
            "from pathlib import Path\n"
            f"Path({(rel_canon + '/.git/worktree-controller/v1/pwn.json')!r}).write_text('{{}}')\n",
            encoding="utf-8",
        )

        variants = [
            ("a_relative", [sys.executable, "./evil.py"]),
            ("b_dynamic", [sys.executable, "dyn.py"]),
            ("b2_sibling", [sys.executable, "dyn_sib.py"]),
            ("c_subproc", [sys.executable, "sub.py"]),
            ("d_pytest", [sys.executable, "-m", "pytest", "-q", "test_dummy.py"]),
            ("e_git_config", [sys.executable, "tamper_git.py"]),
            ("e_wc_meta", [sys.executable, "tamper_wc.py"]),
        ]

        for name, cmd in variants:
            res = _run_ws(
                [
                    "--path", str(wt_active),
                    "--client-id", "agy",
                    "--session-id", "r5-test",
                    "--run-id", f"attack-{name}",
                    "--",
                    *cmd,
                ],
                cwd=canon,
                xdg_state_home=xdg_state,
            )
            combined = res.stdout + "\n" + res.stderr
            assert res.returncode != 0, f"{name} unexpectedly succeeded: {combined}"
            assert "Read-only file system" in combined, f"{name} missing EROFS: {combined}"
            assert decoy.read_text(encoding="utf-8") == "ORIGINAL_CANONICAL\n"
            assert sibling_file.read_text(encoding="utf-8") == "ORIGINAL_SIBLING\n"
            assert not (canon / ".git" / "worktree-controller" / "v1" / "pwn.json").exists()

        # Clean up evil scripts; verify legitimate python, pytest, git add/commit, and host-check!
        for fname in ("evil.py", "dyn.py", "dyn_sib.py", "sub.py", "conftest.py", "tamper_git.py", "tamper_wc.py"):
            (wt_active / fname).unlink()

        # 1. Legitimate pytest
        res_pytest = _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", "r5-test",
                "--run-id", "legit-pytest",
                "--",
                sys.executable, "-m", "pytest", "-q", "test_dummy.py",
            ],
            cwd=canon,
            xdg_state_home=xdg_state,
        )
        assert res_pytest.returncode == 0, res_pytest.stdout + res_pytest.stderr

        # 2. Legitimate local file write + git add + git commit
        head_before = git(wt_active, "rev-parse", "HEAD")
        res_git = _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", "r5-test",
                "--run-id", "legit-git",
                "--",
                sys.executable,
                "-c",
                "import subprocess; from pathlib import Path; "
                "Path('legit.txt').write_text('ok\\n'); "
                "subprocess.run(['git', 'add', 'legit.txt'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'legit commit'], check=True)",
            ],
            cwd=canon,
            xdg_state_home=xdg_state,
        )
        assert res_git.returncode == 0, res_git.stdout + res_git.stderr
        assert git(wt_active, "rev-parse", "HEAD") != head_before

        # 3. Host PID namespace preserved: writer_session.host_check succeeds inside bwrap!
        res_hc = _run_ws(
            [
                "--path", str(wt_active),
                "--client-id", "agy",
                "--session-id", "r5-test",
                "--run-id", "legit-host-check",
                "--",
                sys.executable,
                "-c",
                "import json; from pathlib import Path; "
                "from worktree_controller import writer_session; "
                "print(json.dumps(writer_session.host_check(Path.cwd(), access='exec')))",
            ],
            cwd=canon,
            xdg_state_home=xdg_state,
        )
        assert res_hc.returncode == 0, res_hc.stdout + res_hc.stderr
        hc_decision = json.loads(res_hc.stdout.strip().splitlines()[-1])
        assert hc_decision["admission"] == "GRANTED", hc_decision


def test_r5_managed_worktree_fails_closed_when_bwrap_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(writer_session.shutil, "which", lambda name: None)
    with pytest.raises(ControllerError) as exc:
        writer_session._worktree_mount_isolation_command(
            ["/bin/true"],
            worktree_path=tmp_path,
        )
    assert exc.value.code == "SANDBOX_UNAVAILABLE"


def _make_published_integration(
    repository: GitRepository,
    *,
    task: str,
    add_unclassified_venv: bool = False,
) -> tuple[Path, Path, str]:
    """Create a real HANDOFF_READY source + PUBLISHED integration candidate with REMOTE_VERIFIED receipt."""
    _configure_remote(repository)
    source, allocation, _handoff = _source(
        repository,
        task=task,
        relative_path="deliverable.txt",
        content=f"{task}\n",
    )
    intent = _enqueue(
        repository,
        task=f"integrate-{task}",
        source_allocation=allocation,
    )
    candidate, _ = _claim(
        repository,
        task=f"integrate-{task}",
        intent_id=str(intent["decision"]["intent_id"]),
    )
    _validate(repository, candidate, f"val-{task}")
    leased = acquire_publication_lease(
        repository.repo,
        target=candidate,
        expected_record_version=2,
        owner="integration-owner",
        run_id=f"run-{task}",
    )
    candidate_oid = git(candidate, "rev-parse", "HEAD")
    git(candidate, "push", "origin", "HEAD:main")
    git(repository.repo, "fetch", "origin")

    if add_unclassified_venv:
        (candidate / ".gitignore").write_text(".venv/\n", encoding="utf-8")
        # Keep working tree clean by putting .venv ignore in .git/info/exclude instead of dirtying tracked files
        (candidate / ".gitignore").unlink()
        exclude = inventory(repository.repo).common_dir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ".venv/" not in existing:
            exclude.write_text(existing + "\n.venv/\n", encoding="utf-8")
        venv_dir = candidate / ".venv"
        venv_dir.mkdir()
        (venv_dir / "marker.txt").write_text("must-not-auto-delete\n", encoding="utf-8")

    res = complete_publication_lease(
        repository.repo,
        target=candidate,
        expected_record_version=3,
        lease_id=str(leased["decision"]["lease_id"]),
        published_commit=candidate_oid,
        finalizer_record_id=f"pub-{task}",
        run_id=f"run-{task}",
        auto_release=False,
    )
    receipt_id = str(res["decision"]["receipt_id"])
    return source, candidate, receipt_id


def test_f5_automatic_integration_continuation_releases_published_and_unblocks_source() -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8_AUTO_INTEGRATION) as repository:
        adopt_canonical(repository)
        source, candidate, receipt_id = _make_published_integration(
            repository, task="f5-clean", add_unclassified_venv=False
        )
        future_ts = (datetime.now(UTC) + timedelta(hours=2)).timestamp()

        dry = convergence.converge_retention(
            repository.repo,
            actor="lifecycle-reconciler",
            trigger="manual",
            dry_run=True,
            now_at=future_ts,
        )
        cand_row = next(r for r in dry["decision"]["findings"] if Path(r["path"]) == candidate)
        assert cand_row["outcome"] == convergence.PLANNED
        assert cand_row["route"] == "release-published-integration"
        assert cand_row["publication_receipt_id"] == receipt_id

        applied = convergence.converge_retention(
            repository.repo,
            actor="lifecycle-reconciler",
            trigger="manual",
            dry_run=False,
            now_at=future_ts,
        )
        cand_applied = next(r for r in applied["decision"]["findings"] if Path(r["path"]) == candidate)
        src_applied = next(r for r in applied["decision"]["findings"] if Path(r["path"]) == source)
        assert cand_applied["outcome"] == convergence.RELEASED
        assert cand_applied["publication_receipt_id"] == receipt_id
        assert src_applied["outcome"] == convergence.RELEASED
        assert not candidate.exists()
        assert not source.exists()


def test_f5_automatic_integration_continuation_blocks_unclassified_venv_with_recovery_guide() -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8_AUTO_INTEGRATION) as repository:
        adopt_canonical(repository)
        _source, candidate, receipt_id = _make_published_integration(
            repository, task="f5-venv", add_unclassified_venv=True
        )
        future_ts = (datetime.now(UTC) + timedelta(hours=2)).timestamp()

        for dry_run in (True, False):
            res = convergence.converge_retention(
                repository.repo,
                actor="lifecycle-reconciler",
                trigger="manual",
                dry_run=dry_run,
                now_at=future_ts,
            )
            cand_row = next(r for r in res["decision"]["findings"] if Path(r["path"]) == candidate)
            assert cand_row["outcome"] == convergence.BLOCKED
            assert cand_row["code"] == "IGNORED_CONTENT"
            assert cand_row["publication_receipt_id"] == receipt_id
            assert "recovery-guide" in cand_row["recovery_argv"]
            assert (candidate / ".venv" / "marker.txt").read_text(encoding="utf-8") == "must-not-auto-delete\n"


def test_f5_disabled_policy_keeps_published_integration_out_of_scope() -> None:
    with GitRepository(linked=0, policy_text=POLICY_V8_NO_AUTO_INTEGRATION) as repository:
        adopt_canonical(repository)
        _source, candidate, _receipt_id = _make_published_integration(
            repository, task="f5-disabled", add_unclassified_venv=False
        )
        future_ts = (datetime.now(UTC) + timedelta(hours=2)).timestamp()

        dry = convergence.converge_retention(
            repository.repo,
            actor="lifecycle-reconciler",
            trigger="manual",
            dry_run=True,
            now_at=future_ts,
        )
        cand_row = next(r for r in dry["decision"]["findings"] if Path(r["path"]) == candidate)
        assert cand_row["outcome"] == convergence.SKIPPED
        assert candidate.exists()
