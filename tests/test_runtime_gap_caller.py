import errno
import os
from pathlib import Path

from worktree_controller import environment


def _denied(pid: int) -> environment._ProcessScan:
    return environment._ProcessScan(
        path=Path(f"/proc/{pid}"),
        identity=None,
        issues=(environment._RuntimeIssue("cwd", "EACCES", errno.EACCES),),
    )


def test_launcher_chain_is_not_a_host_visibility_gap(monkeypatch, tmp_path):
    unrelated = 2**22 + 7
    monkeypatch.setattr(environment, "own_ancestry", lambda: {os.getpid(), os.getppid()})
    monkeypatch.setattr(
        environment,
        "_runtime_process_scans",
        lambda *a: (_denied(os.getppid()), _denied(unrelated)),
    )
    evidence = environment.runtime_authority_evidence(tmp_path)
    assert [row["pid"] for row in evidence["host_visibility_gaps"]] == [unrelated]
