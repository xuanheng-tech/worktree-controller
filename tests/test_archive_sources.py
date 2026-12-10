"""Idle sources outside RETAINED feature/audit can be archived on their exact branch."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.test_controlled import acquire_one, adopt_canonical
from tests.test_retention_convergence import repo  # noqa: F401  (fixture)
from tests.test_shadow import git
from worktree_controller import disposable, lifecycle
from worktree_controller.controller import doctor
from worktree_controller.delivered_closeout import archive_retained
from worktree_controller.models import ControllerError
from worktree_controller.store import MetadataStore

assert adopt_canonical  # imported for fixture parity with sibling modules


def _commit(path: Path, task: str) -> str:
    (path / f"{task}.txt").write_text("superseded synthetic result\n")
    git(path, "add", f"{task}.txt")
    git(path, "commit", "-m", f"synthetic {task}")
    return git(path, "rev-parse", "HEAD")


def _archive_then_release(repository, path, version, owner="module-owner"):
    args = dict(target=path, expected_record_version=version, owner_release=owner, actor="gov")
    planned = archive_retained(repository.repo, **args, dry_run=True)
    assert planned["decision"]["code"] == "ARCHIVE_READY", planned
    closed = archive_retained(repository.repo, **args, plan_id=planned["decision"]["plan_id"])
    released = lifecycle.release(
        repository.repo,
        target=path,
        expected_record_version=closed["decision"]["record_version"],
        owner_release=owner,
    )
    assert released["decision"]["code"] == "RELEASED", released
    assert not path.exists()


def test_active_hotfix_is_archived_on_its_branch_and_released(repo):  # noqa: F811
    path, allocation = acquire_one(repo, task="old-hotfix", authority="old-hotfix", role="hotfix")
    head = _commit(path, "old-hotfix")
    branch = git(path, "branch", "--show-current")
    _archive_then_release(repo, path, 1)
    assert git(repo.repo, "rev-parse", branch) == head
    record = MetadataStore(repo.repo / ".git").load().records[allocation["decision"]["allocation_id"]]
    assert record.lifecycle == "RELEASED"
    assert doctor(repo.repo)["decision"]["code"] == "PASS"


@pytest.mark.parametrize("role", ["feature", "hotfix"])
def test_superseded_frozen_handoff_is_archived_and_released(repo, role):  # noqa: F811
    task = f"frozen-{role}"
    path, allocation = acquire_one(
        repo, task=task, authority=task, role=role, scope_paths=(f"{task}.txt",)
    )
    head = _commit(path, task)
    branch = git(path, "branch", "--show-current")
    lifecycle.handoff(
        repo.repo,
        target=path,
        expected_record_version=1,
        kind="integration-ready",
        commit=head,
        finalizer_record_id=f"finalizer:{task}",
    )
    _archive_then_release(repo, path, 2)
    assert git(repo.repo, "rev-parse", branch) == head


def test_archive_still_refuses_dirty_and_drifted_handoffs(repo):  # noqa: F811
    path, _ = acquire_one(repo, task="dirty-hotfix", authority="dirty-hotfix", role="hotfix")
    _commit(path, "dirty-hotfix")
    (path / "dirty-hotfix.txt").write_text("unsaved\n")
    args = dict(target=path, expected_record_version=1, owner_release="module-owner", actor="gov")
    with pytest.raises(ControllerError) as dirty:
        archive_retained(repo.repo, **args, dry_run=True)
    assert dirty.value.code == "DIRTY_WORKTREE"
    git(path, "checkout", "--", "dirty-hotfix.txt")
    with pytest.raises(ControllerError) as owner:
        archive_retained(repo.repo, **{**args, "owner_release": "someone-else"}, dry_run=True)
    assert owner.value.code == "OWNER_MISMATCH"


def test_active_feature_still_requires_park_before_archive(repo):  # noqa: F811
    path, _ = acquire_one(repo, task="live-feature", authority="live-feature")
    _commit(path, "live-feature")
    args = dict(target=path, expected_record_version=1, owner_release="module-owner", actor="gov")
    with pytest.raises(ControllerError) as refused:
        archive_retained(repo.repo, **args, dry_run=True)
    assert refused.value.code == "INVALID_LIFECYCLE"


def _strict_venv(root: Path) -> Path:
    venv = root / ".venv"
    target = Path(sys.executable).resolve()
    (venv / "bin").mkdir(parents=True)
    (venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages").mkdir(
        parents=True
    )
    version = ".".join(map(str, sys.version_info[:3]))
    (venv / "pyvenv.cfg").write_text(
        f"home = {target.parent}\ninclude-system-site-packages = false\nversion_info = {version}\n"
    )
    (venv / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (venv / "bin" / "python").symlink_to(target)
    for data in ("etc/jupyter", "share/jupyter"):
        (venv / data).mkdir(parents=True)
    return venv


def test_venv_package_data_directories_are_part_of_its_identity(repo):  # noqa: F811
    path, _ = acquire_one(repo, task="data-venv", authority="data-venv")
    if Path(sys.executable).resolve().name != f"python{sys.version_info.major}.{sys.version_info.minor}":
        pytest.skip("host interpreter name does not follow the venv alias shape")
    venv = _strict_venv(path)
    identity = disposable._venv_identity(path, venv)
    assert identity["python_version"].startswith("3.")
    (venv / "share").rename(path / "outside-share")
    (venv / "share").symlink_to(path / "outside-share")
    with pytest.raises(ControllerError) as escaped:
        disposable._venv_identity(path, venv)
    assert escaped.value.code == "RESOURCE_PATH_ESCAPE"
