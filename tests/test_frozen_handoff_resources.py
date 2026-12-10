import json

import pytest

from tests.test_controlled import acquire_one, adopt_canonical, handoff_one
from tests.test_shadow import POLICY, GitRepository, git
from worktree_controller import build_resources as build
from worktree_controller import lifecycle
from worktree_controller.models import ControllerError

OUTPUTS = (".astro", ".generated", "dist", "node_modules")


@pytest.fixture
def frozen(monkeypatch):
    """A frozen handoff whose venv was registered while ACTIVE, plus Node build outputs."""
    monkeypatch.setattr(lifecycle, "_validate_runtime_clear", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "_typed_runtime_evidence", lambda *a: {
        "managed_references": [], "observed_references": [],
        "managed_visibility_uncertainties": [], "scan_uncertainties": [],
    })
    with GitRepository(linked=0, policy_text=POLICY) as repo:
        root = repo.repo / "apps/docs"
        root.mkdir(parents=True)
        (root / "package.json").write_text(json.dumps({"name": "docs", "scripts": {"build": "astro build"}}))
        (root / "package-lock.json").write_text(json.dumps({"name": "docs", "lockfileVersion": 3}))
        (repo.repo / ".gitignore").write_text(
            "\n".join(f"apps/docs/{n}/" for n in OUTPUTS) + "\n.venv/\n"
        )
        git(repo.repo, "add", ".")
        git(repo.repo, "commit", "-m", "synthetic build inputs")
        adopt_canonical(repo)
        target, _ = acquire_one(repo, role="feature")
        (target / ".venv").mkdir()
        (target / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        lifecycle.register_disposable(
            repo.repo, target=target, expected_record_version=1, owner="module-owner",
            resource_path=".venv", kind="python-venv", reproducible=True,
            creator="uv sync --locked", teardown_policy="on-release",
        )
        handoff_one(repo, target, expected=2)
        paths = tuple(f"apps/docs/{n}" for n in OUTPUTS)
        for name in paths:
            (target / name).mkdir()
            (target / name / "output").write_bytes(b"generated")
        yield repo, target, paths


def register_build(repo, target, version, paths):
    options = dict(target=target, owner="module-owner", expected_record_version=version,
                   expected_head=git(target, "rev-parse", "HEAD"), project="apps/docs",
                   recipe="build", paths=paths, attest_rebuildable=True)
    preview = build.register(repo.repo, **options)["decision"]
    return build.register(repo.repo, **options, dry_run=False,
                          expected_plan_id=preview["plan_id"])["decision"]


def clean_venv(repo, target, version):
    return lifecycle.cleanup_disposable(repo.repo, target=target, expected_record_version=version,
                                        owner="module-owner", resource_path=".venv")["decision"]


def typed_plan(repo, target, version):
    return lifecycle.cleanup_typed_disposable(
        repo.repo, target=target, owner="module-owner", expected_record_version=version,
        dry_run=True,
    )["decision"]["plan"]


def test_build_registration_requires_registered_venv_cleaned_first(frozen):
    repo, target, paths = frozen
    with pytest.raises(ControllerError) as refused:
        register_build(repo, target, 3, paths)
    assert refused.value.code == "DISPOSABLE_RESOURCE_PRESENT"
    assert clean_venv(repo, target, 3)["record_version"] == 4
    assert register_build(repo, target, 4, paths)["record_version"] == 5
    plan = typed_plan(repo, target, 5)
    assert not plan["blockers"], plan["blockers"]
    assert set(plan["cleanup_paths"]) == set(paths)


def test_stale_build_registration_is_superseded_not_wedged(frozen):
    repo, target, paths = frozen
    clean_venv(repo, target, 3)
    assert register_build(repo, target, 4, paths)["record_version"] == 5
    with pytest.raises(ControllerError) as current:
        register_build(repo, target, 5, paths)
    assert "already has its exact build registration" in str(current.value)
    # Any later record change (here a no-op review) leaves the proof stale.
    lifecycle.review(repo.repo, target=target, expected_record_version=5, owner="module-owner")
    stale = typed_plan(repo, target, 6)
    assert "UNKNOWN_IGNORED_RESOURCE" in {row["code"] for row in stale["blockers"]}
    assert not stale["cleanup_paths"]
    assert register_build(repo, target, 6, paths)["record_version"] == 7
    plan = typed_plan(repo, target, 7)
    assert not plan["blockers"], plan["blockers"]
    assert set(plan["cleanup_paths"]) == set(paths)
