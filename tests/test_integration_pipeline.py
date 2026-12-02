from __future__ import annotations

import hashlib
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.test_controlled import (
    _commit_reproducible_project,
    _configure_remote,
    _create_reproducible_venv,
    acquire_one,
    adopt_canonical,
    handoff_one,
)
from tests.test_shadow import POLICY, GitRepository, git
from worktree_controller.controller import guard_write, plan, status
from worktree_controller.git_backend import inventory
from worktree_controller.lifecycle import (
    abort_publication_lease,
    acquire_publication_lease,
    claim_integration,
    complete_publication_lease,
    enqueue_integration,
    integration_queue,
    reconcile_integration_intents,
    refresh_integration,
    register_disposable,
    validate_integration,
)
from worktree_controller.models import ControllerError
from worktree_controller.store import MetadataStore
from worktree_controller.transaction_scope import terminal_state

POLICY_THREE_CANDIDATES = """\
schema_version = 4

[limits]
normal_limit = 7
hard_limit = 9

[canonical]
protected = true
allowed_roles = ["canonical", "control-plane", "integration", "publication", "verification"]

[slots]
integration_prepare_limit = 3
feature_or_audit = 3
emergency = 1
recovery_reserve = 1

[publication]
main_publish_limit = 1
remote = "origin"
branch = "main"

[release]
automatic_feature_audit = true
automatic_integration_continuation = true
preserved_auto_release = false
intent_ttl_seconds = 3600

[review]
stale_warning_days = 7

[authority]
require_adoption = true
require_task_key = true
require_authority_key = true
unique_active_feature_authority = true
"""

POLICY_THREE_CANDIDATES_V2 = (
    POLICY_THREE_CANDIDATES.replace("schema_version = 4", "schema_version = 2")
    .replace("integration_prepare_limit", "integration_candidate_limit")
    .replace(
        """\
[release]
automatic_feature_audit = true
automatic_integration_continuation = true
preserved_auto_release = false
intent_ttl_seconds = 3600

""",
        "",
    )
)


def _source(
    repository: GitRepository,
    *,
    task: str,
    relative_path: str,
    content: str,
) -> tuple[Path, str, str]:
    target, payload = acquire_one(
        repository,
        task=task,
        authority=task,
        scope_paths=(relative_path,),
    )
    destination = target / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8")
    git(target, "add", relative_path)
    git(target, "commit", "-m", f"add {task}")
    handoff_one(repository, target)
    decision = payload["decision"]
    assert isinstance(decision, dict)
    return (
        target,
        str(decision["allocation_id"]),
        git(target, "rev-parse", "HEAD"),
    )


def _enqueue(
    repository: GitRepository,
    *,
    task: str,
    source_allocation: str,
) -> dict[str, Any]:
    return enqueue_integration(
        repository.repo,
        task_key=task,
        authority_key=task,
        module="integration",
        owner="integration-owner",
        source_allocations=(source_allocation,),
    )


def _claim(
    repository: GitRepository,
    *,
    task: str,
    intent_id: str,
) -> tuple[Path, dict[str, Any]]:
    target = repository.root / task
    payload = claim_integration(
        repository.repo,
        owner="integration-owner",
        intent_id=intent_id,
        target=target,
        branch=f"integration/{task}",
    )
    return target, payload


def _validate(
    repository: GitRepository,
    target: Path,
    evidence: str,
    *,
    expected_record_version: int = 1,
) -> dict[str, Any]:
    digest = hashlib.sha256(git(target, "rev-parse", "HEAD").encode()).hexdigest()
    review = {"snapshot_id": digest, "status": "complete", "truncated": False, "evidence_gap": False}
    with patch("worktree_controller.lifecycle.verify_candidate_snapshot", return_value=review):
        return validate_integration(
            repository.repo, target=target, expected_record_version=expected_record_version,
            owner="integration-owner", validation_evidence_id=evidence,
            tests_receipt_id=f"tests:{evidence}", snapshot_receipt_id=digest,
        )


def _publish(
    repository: GitRepository,
    target: Path,
    *,
    expected_record_version: int = 2,
    auto_release: bool = True,
) -> dict[str, Any]:
    leased = acquire_publication_lease(
        repository.repo,
        target=target,
        expected_record_version=expected_record_version,
        owner="integration-owner",
        run_id=f"publish-{target.name}",
    )
    candidate = git(target, "rev-parse", "HEAD")
    git(target, "push", "origin", "HEAD:main")
    return complete_publication_lease(
        repository.repo,
        target=target,
        expected_record_version=expected_record_version + 1,
        lease_id=str(leased["decision"]["lease_id"]),
        published_commit=candidate,
        finalizer_record_id=f"publication-{target.name}",
        run_id=str(leased["decision"]["run_id"]),
        auto_release=auto_release,
    )


@pytest.mark.parametrize("profile", ["local", "host-user", "missing", "incomplete", "bad-encoding", "missing-user"])
def test_claim_uses_operator_identity_for_diverged_handoff(monkeypatch, profile) -> None:
    from worktree_controller import git_backend

    with GitRepository(linked=0) as repository:
        adopt_canonical(repository)
        _configure_remote(repository)
        _, allocation, source_head = _source(
            repository, task="identity-source", relative_path="source.txt", content="source\n"
        )
        (repository.repo / "main.txt").write_text("main\n", encoding="utf-8")
        git(repository.repo, "add", "main.txt")
        git(repository.repo, "commit", "-m", "separate main change")
        git(repository.repo, "push", "origin", "main")
        main_head = git(repository.repo, "rev-parse", "HEAD")
        queued = _enqueue(repository, task="identity-merge", source_allocation=allocation)["decision"]
        config = repository.root / "operator.gitconfig"
        if profile == "missing-user":
            def missing_user(_uid):
                raise KeyError(_uid)
            monkeypatch.setattr(git_backend.pwd, "getpwuid", missing_user)
        else:
            monkeypatch.setattr(git_backend, "_host_identity_file", lambda: config)
        for kind in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{kind}_NAME", "Fixture caller")
            monkeypatch.setenv(f"GIT_{kind}_EMAIL", "caller@example.invalid")
        if profile == "local":
            expected = git(repository.repo, "config", "--local", "user.email")
        else:
            git(repository.repo, "config", "--unset", "user.name")
            git(repository.repo, "config", "--unset", "user.email")
            expected = "fixture-integrator@example.invalid"
            if profile != "missing":
                git(repository.repo, "config", "worktreecontroller.integrationIdentity", "host-user")
                git(repository.repo, "config", "--file", str(config), "user.name", "Fixture integrator")
                if profile != "incomplete":
                    git(repository.repo, "config", "--file", str(config), "user.email", expected)
        if profile == "bad-encoding":
            config.write_bytes(config.read_bytes().replace(b"Fixture integrator", b"Fixture \xff"))
        if profile in {"missing", "incomplete", "missing-user", "bad-encoding"}:
            with pytest.raises(ControllerError) as error:
                _claim(repository, task="identity-merge", intent_id=queued["intent_id"])
            assert error.value.code == "INTEGRATION_IDENTITY_UNAVAILABLE"
            return
        candidate, _ = _claim(repository, task="identity-merge", intent_id=queued["intent_id"])
        assert git(candidate, "show", "-s", "--format=%P", "HEAD") == f"{main_head} {source_head}"
        assert git(candidate, "show", "-s", "--format=%ae %ce", "HEAD") == f"{expected} {expected}"
        assert f"Integration-Identity-Source: {profile}" in git(candidate, "log", "-1", "--format=%B")


@pytest.mark.parametrize("crash_after_intent", [False, True])
def test_claim_recovers_after_candidate_record_precedes_intent(
    monkeypatch, crash_after_intent
) -> None:
    with GitRepository(linked=0) as repository:
        adopt_canonical(repository)
        _configure_remote(repository)
        _source_path, source_allocation, _head = _source(
            repository,
            task="recover-claim-source",
            relative_path="source.txt",
            content="source\n",
        )
        queued = _enqueue(
            repository, task="recover-claim", source_allocation=source_allocation
        )["decision"]
        original = MetadataStore.replace_integration_intent

        def crash_around_intent(self, intent):
            if intent.intent_id == queued["intent_id"]:
                if crash_after_intent:
                    original(self, intent)
                raise ControllerError("INJECTED_CLAIM_CRASH", "crash around intent claim")
            return original(self, intent)

        arguments = {
            "owner": "integration-owner",
            "intent_id": queued["intent_id"],
            "target": repository.root / "recover-claim",
            "branch": "integration/recover-claim",
        }
        with monkeypatch.context() as patch:
            patch.setattr(MetadataStore, "replace_integration_intent", crash_around_intent)
            with pytest.raises(ControllerError, match="crash around intent claim"):
                claim_integration(repository.repo, **arguments)

        store = MetadataStore(inventory(repository.repo).common_dir)
        interrupted = store.load()
        intent = interrupted.integration_intents[queued["intent_id"]]
        if crash_after_intent:
            assert intent.state == "PREPARING_INTEGRATION"
            assert intent.allocation_id is not None
        else:
            assert intent.state == "QUEUED" and intent.allocation_id is None
        allocation = next(
            record.allocation_id
            for record in interrupted.records.values()
            if record.task_key == "recover-claim"
        )
        transaction, = store.transactions_dir.glob("*.json")
        with store.lock(exclusive=False):
            assert terminal_state(store, transaction.stem) == (
                "ACQUIRE_EVIDENCE_SUPERSEDED" if crash_after_intent else None
            )

        recovered = claim_integration(repository.repo, **arguments)["decision"]
        assert recovered["code"] == "INTEGRATION_CANDIDATE_CLAIMED"
        assert recovered["allocation_id"] == allocation
        claimed = store.load().integration_intents[queued["intent_id"]]
        assert claimed.state == "PREPARING_INTEGRATION"
        assert claimed.allocation_id == allocation
        with store.lock(exclusive=False):
            assert terminal_state(store, transaction.stem) == "ACQUIRE_EVIDENCE_SUPERSEDED"

        before = store.load()
        events = store.list_lifecycle_events("recover-claim")
        repeated = claim_integration(repository.repo, **arguments)["decision"]
        assert repeated["allocation_id"] == allocation
        assert store.load() == before
        assert store.list_lifecycle_events("recover-claim") == events


def test_policy_v1_queues_and_publishes_frozen_source() -> None:
    with GitRepository(linked=0, policy_text=POLICY) as repository:
        adopt_canonical(repository)
        _configure_remote(repository)
        _source_path, source_allocation, source_head = _source(
            repository,
            task="source-v1",
            relative_path="source.txt",
            content="policy v1 source\n",
        )
        queued = _enqueue(
            repository,
            task="candidate-v1",
            source_allocation=source_allocation,
        )
        assert queued["decision"]["code"] == "INTEGRATION_ENQUEUED"
        intent_id = str(queued["decision"]["intent_id"])
        intent = (
            MetadataStore(inventory(repository.repo).common_dir)
            .load()
            .integration_intents[intent_id]
        )
        assert intent.source_handoffs == (source_head,)

        target, claimed = _claim(repository, task="candidate-v1", intent_id=intent_id)
        assert claimed["decision"]["code"] == "INTEGRATION_CANDIDATE_CLAIMED"
        candidate = git(target, "rev-parse", "HEAD")
        git(target, "merge-base", "--is-ancestor", source_head, candidate)
        _validate(repository, target, "policy-v1-validation")
        published = _publish(repository, target, auto_release=False)
        assert published["decision"]["code"] == "PUBLICATION_COMPLETED"
        assert (
            git(repository.repo, "ls-remote", "origin", "refs/heads/main").split()[0] == candidate
        )


def test_integration_queue_requires_explicit_policy() -> None:
    with GitRepository(linked=0, policy=False) as repository:
        adopt_canonical(repository)
        with pytest.raises(ControllerError, match="explicit policy") as error:
            _enqueue(repository, task="candidate-no-policy", source_allocation="unused")
        assert error.value.code == "INVALID_POLICY"


def test_three_candidates_claim_concurrently_fourth_queues_and_one_lease() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES) as repository:
        adopt_canonical(repository)
        _configure_remote(repository)
        source_allocations = [
            _source(
                repository,
                task=f"source-{index}",
                relative_path=f"module-{index}.txt",
                content=f"source {index}\n",
            )[1]
            for index in range(1, 4)
        ]
        intents = [
            _enqueue(
                repository,
                task=f"candidate-{index}",
                source_allocation=source_allocations[(index - 1) % 3],
            )["decision"]
            for index in range(1, 5)
        ]

        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [
                executor.submit(
                    _claim,
                    repository,
                    task=f"candidate-{index}",
                    intent_id=str(intents[index - 1]["intent_id"]),
                )
                for index in range(1, 4)
            ]
            claimed = [future.result() for future in futures]

        fourth_path, fourth = _claim(
            repository,
            task="candidate-4",
            intent_id=str(intents[3]["intent_id"]),
        )
        assert fourth["decision"]["code"] == "INTEGRATION_WAITING_SCOPE"
        assert not fourth_path.exists()

        payload = status(repository.repo)
        assert payload["repository"]["worktree_count"] == 7
        assert payload["repository"]["normal_slots_remaining"] == 0
        assert payload["repository"]["hard_slots_remaining"] == 2
        assert payload["repository"]["integration_queue_depth"] == 1
        assert sum(item["role"] == "integration" for item in payload["worktrees"]) == 3
        assert (
            sum(item["role"] in {"recovery", "preservation"} for item in payload["worktrees"]) == 0
        )
        recovery = plan(
            repository.repo,
            task_key="recovery-slot-check",
            authority_key="recovery-slot-check",
            module="governance",
            role="recovery",
        )
        assert recovery["decision"]["code"] == "CREATE_RECOVERY_ALLOWED"

        candidates = [target for target, _claim_payload in claimed]
        for index, target in enumerate(candidates, start=1):
            validation = _validate(repository, target, f"validation-{index}")
            assert validation["decision"]["queue_wait_duration_ms"] is not None
        blocked_feature = guard_write(
            repository.repo,
            target=candidates[0],
            task_key="candidate-1",
            authority_key="candidate-1",
            owner="integration-owner",
            operation="feature-write",
        )
        assert blocked_feature["decision"]["code"] == "BLOCK_INTEGRATION_FEATURE_WRITE"
        blocked_validated_write = guard_write(
            repository.repo,
            target=candidates[0],
            task_key="candidate-1",
            authority_key="candidate-1",
            owner="integration-owner",
            operation="integration-write",
        )
        assert blocked_validated_write["decision"]["code"] == "BLOCK_VALIDATED_CANDIDATE_FROZEN"

        def acquire_lease(candidate: Path) -> dict[str, Any] | str:
            try:
                return acquire_publication_lease(
                    repository.repo,
                    target=candidate,
                    expected_record_version=2,
                    owner="integration-owner",
                    run_id=f"concurrent-{candidate.name}",
                )
            except ControllerError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=3) as executor:
            lease_results = list(executor.map(acquire_lease, candidates))
        successful = [result for result in lease_results if isinstance(result, dict)]
        blocked = [result for result in lease_results if isinstance(result, str)]
        assert len(successful) == 1
        assert blocked == ["PUBLICATION_LEASE_HELD", "PUBLICATION_LEASE_HELD"]
        lease = successful[0]["decision"]
        holder = next(
            candidate
            for candidate in candidates
            if candidate.name == str(lease["run_id"]).removeprefix("concurrent-")
        )
        aborted = abort_publication_lease(
            repository.repo,
            target=holder,
            expected_record_version=3,
            lease_id=str(lease["lease_id"]),
            owner="integration-owner",
            run_id=str(lease["run_id"]),
        )
        assert aborted["decision"]["code"] == "PUBLICATION_LEASE_ABORTED"
        assert integration_queue(repository.repo)["decision"]["queued"] == 1


def test_stale_main_refreshes_independent_candidate_and_blocks_only_conflict() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES) as repository:
        shared = repository.repo / "shared.txt"
        shared.write_text("base\n", encoding="utf-8")
        git(repository.repo, "add", "shared.txt")
        git(repository.repo, "commit", "-m", "add shared base")
        adopt_canonical(repository)
        _configure_remote(repository)
        _source_a, allocation_a, _handoff_a = _source(
            repository,
            task="source-a",
            relative_path="shared.txt",
            content="published-a\n",
        )
        _source_b, allocation_b, _handoff_b = _source(
            repository,
            task="source-b",
            relative_path="independent.txt",
            content="independent-b\n",
        )
        _source_c, allocation_c, _handoff_c = _source(
            repository,
            task="source-c",
            relative_path="shared.txt",
            content="conflicting-c\n",
        )
        claims: dict[str, Path] = {}
        intent_ids: dict[str, str] = {}
        for name, allocation in (("a", allocation_a), ("b", allocation_b)):
            intent = _enqueue(
                repository,
                task=f"candidate-{name}",
                source_allocation=allocation,
            )
            intent_ids[name] = str(intent["decision"]["intent_id"])
            target, _claimed = _claim(
                repository,
                task=f"candidate-{name}",
                intent_id=intent_ids[name],
            )
            _validate(repository, target, f"validation-{name}")
            claims[name] = target

        waiting = _enqueue(
            repository,
            task="candidate-c",
            source_allocation=allocation_c,
        )
        intent_ids["c"] = str(waiting["decision"]["intent_id"])
        waiting_path, waiting_claim = _claim(
            repository,
            task="candidate-c",
            intent_id=intent_ids["c"],
        )
        assert waiting_claim["decision"]["code"] == "INTEGRATION_WAITING_SCOPE"
        assert not waiting_path.exists()

        published = _publish(repository, claims["a"])
        assert published["decision"]["code"] == "PUBLICATION_RELEASED"
        assert published["decision"]["publication_lease_duration_ms"] >= 0
        assert published["decision"]["remote_verified_to_released_ms"] >= 0
        assert not claims["a"].exists()

        reconciled = reconcile_integration_intents(
            repository.repo,
            actor="test-reconciler",
            intent_ids=(intent_ids["c"],),
        )
        assert reconciled["decision"]["promoted_intent_ids"] == [intent_ids["c"]]
        conflict_path, conflict = _claim(
            repository,
            task="candidate-c",
            intent_id=intent_ids["c"],
        )
        assert conflict["decision"]["code"] == "INTEGRATION_CONFLICT_BLOCKED"
        assert conflict["decision"]["state"] == "ATTENTION_REQUIRED"
        assert not conflict_path.exists()

        stale = acquire_publication_lease(
            repository.repo,
            target=claims["b"],
            expected_record_version=2,
            owner="integration-owner",
            run_id="stale-b",
        )
        assert stale["decision"]["code"] == "NEEDS_REPREPARE"
        refreshed = refresh_integration(
            repository.repo,
            target=claims["b"],
            expected_record_version=3,
            owner="integration-owner",
        )
        assert refreshed["decision"]["code"] == "INTEGRATION_REFRESHED"
        assert refreshed["decision"]["candidate_revision"] == 2
        assert refreshed["decision"]["attempt"] == 2
        assert refreshed["decision"]["validation_evidence_id"] is None
        assert refreshed["decision"]["validated_oid"] is None
        revalidated = _validate(repository, claims["b"], "validation-b-refresh",
                                expected_record_version=4)
        assert revalidated["decision"]["state"] == "READY_TO_PUBLISH"

        payload = status(repository.repo)
        by_path = {item["path"]: item for item in payload["worktrees"]}
        assert by_path[str(claims["b"])]["lifecycle"] == "HANDOFF_READY"
        snapshot = MetadataStore(inventory(repository.repo).common_dir).load()
        assert snapshot.integration_intents[intent_ids["c"]].state == "ATTENTION_REQUIRED"
        receipt = next(iter(snapshot.publication_receipts.values()))
        assert receipt.status == "REMOTE_VERIFIED"
        assert receipt.lease_duration_ms >= 0
        release_receipt = next(iter(snapshot.release_receipts.values()))
        assert release_receipt.result == "RELEASED"


def test_registered_venv_is_cleaned_before_published_candidate_auto_release() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES) as repository:
        _commit_reproducible_project(repository)
        adopt_canonical(repository)
        _configure_remote(repository)
        _source_path, allocation, _handoff = _source(
            repository,
            task="venv-source",
            relative_path="feature.txt",
            content="feature\n",
        )
        intent = _enqueue(
            repository,
            task="venv-candidate",
            source_allocation=allocation,
        )
        candidate, _claimed = _claim(
            repository,
            task="venv-candidate",
            intent_id=str(intent["decision"]["intent_id"]),
        )
        venv = _create_reproducible_venv(candidate)
        registered = register_disposable(
            repository.repo,
            target=candidate,
            expected_record_version=1,
            owner="integration-owner",
            resource_path=".venv",
            kind="python-venv",
            reproducible=True,
            creator="test-fixture",
            teardown_policy="on-release",
        )
        assert registered["decision"]["code"] == "DISPOSABLE_REGISTERED"
        _validate(repository, candidate, "validation-venv", expected_record_version=2)

        published = _publish(
            repository,
            candidate,
            expected_record_version=3,
        )
        assert published["decision"]["code"] == "PUBLICATION_RELEASED"
        assert not candidate.exists()
        assert not venv.exists()
        store = MetadataStore(inventory(repository.repo).common_dir)
        snapshot = store.load()
        receipt = next(iter(snapshot.publication_receipts.values()))
        assert receipt.status == "REMOTE_VERIFIED"
        assert len(snapshot.release_receipts) == 2
        assert any(
            receipt.allocation_id == _claimed["decision"]["allocation_id"]
            for receipt in snapshot.release_receipts.values()
        )
        assert len(tuple(store.teardown_receipts_dir.glob("*.json"))) == 1


def test_unknown_untracked_blocks_release_but_receipt_allows_idempotent_recovery() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES) as repository:
        adopt_canonical(repository)
        _configure_remote(repository)
        _source_path, allocation, _handoff = _source(
            repository,
            task="unknown-source",
            relative_path="feature.txt",
            content="feature\n",
        )
        intent = _enqueue(
            repository,
            task="unknown-candidate",
            source_allocation=allocation,
        )
        candidate, _claimed = _claim(
            repository,
            task="unknown-candidate",
            intent_id=str(intent["decision"]["intent_id"]),
        )
        _validate(repository, candidate, "validation-unknown")
        leased = acquire_publication_lease(
            repository.repo,
            target=candidate,
            expected_record_version=2,
            owner="integration-owner",
            run_id="unknown-run",
        )
        candidate_oid = git(candidate, "rev-parse", "HEAD")
        git(candidate, "push", "origin", "HEAD:main")
        unknown = candidate / "unknown-local.txt"
        unknown.write_text("preserve me\n", encoding="utf-8")

        with pytest.raises(ControllerError) as blocked:
            complete_publication_lease(
                repository.repo,
                target=candidate,
                expected_record_version=3,
                lease_id=str(leased["decision"]["lease_id"]),
                published_commit=candidate_oid,
                finalizer_record_id="publication-unknown",
                run_id="unknown-run",
            )
        assert blocked.value.code == "DIRTY_WORKTREE"
        assert unknown.read_text(encoding="utf-8") == "preserve me\n"
        snapshot = MetadataStore(inventory(repository.repo).common_dir).load()
        receipt = snapshot.publication_receipts[str(leased["decision"]["lease_id"])]
        assert receipt.status == "REMOTE_VERIFIED"
        assert snapshot.publication_lease is None
        assert snapshot.records[receipt.allocation_id].lifecycle == "PUBLISHED"

        unknown.unlink()
        recovered = complete_publication_lease(
            repository.repo,
            target=candidate,
            expected_record_version=4,
            lease_id=receipt.receipt_id,
            published_commit=candidate_oid,
            finalizer_record_id="publication-unknown",
            run_id="unknown-run",
        )
        assert recovered["decision"]["code"] == "PUBLICATION_RELEASED"
        assert not candidate.exists()
        idempotent = complete_publication_lease(
            repository.repo,
            target=candidate,
            expected_record_version=5,
            lease_id=receipt.receipt_id,
            published_commit=candidate_oid,
            finalizer_record_id="publication-unknown",
            run_id="unknown-run",
        )
        assert idempotent["decision"]["code"] == "PUBLICATION_RELEASED"
        assert (
            git(repository.repo, "ls-remote", "origin", "refs/heads/main").split()[0]
            == candidate_oid
        )


def test_expired_lease_is_fenced_and_dirty_canonical_is_unchanged() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES) as repository:
        canonical_file = repository.repo / "canonical.txt"
        canonical_file.write_text("base\n", encoding="utf-8")
        git(repository.repo, "add", "canonical.txt")
        git(repository.repo, "commit", "-m", "add canonical fixture")
        adopt_canonical(repository)
        _configure_remote(repository)
        _source_a, allocation_a, _handoff_a = _source(
            repository,
            task="lease-source-a",
            relative_path="a.txt",
            content="a\n",
        )
        _source_b, allocation_b, _handoff_b = _source(
            repository,
            task="lease-source-b",
            relative_path="b.txt",
            content="b\n",
        )
        candidates: list[Path] = []
        for name, allocation in (("a", allocation_a), ("b", allocation_b)):
            intent = _enqueue(
                repository,
                task=f"lease-candidate-{name}",
                source_allocation=allocation,
            )
            candidate, _claimed = _claim(
                repository,
                task=f"lease-candidate-{name}",
                intent_id=str(intent["decision"]["intent_id"]),
            )
            _validate(repository, candidate, f"validation-{name}")
            candidates.append(candidate)

        canonical_file.write_text("staged\n", encoding="utf-8")
        git(repository.repo, "add", "canonical.txt")
        canonical_file.write_text("staged-and-modified\n", encoding="utf-8")
        untracked = repository.repo / "canonical-untracked.txt"
        untracked.write_text("untracked\n", encoding="utf-8")
        index_path = Path(git(repository.repo, "rev-parse", "--git-path", "index"))
        if not index_path.is_absolute():
            index_path = repository.repo / index_path
        before = {
            "file": canonical_file.read_bytes(),
            "untracked": untracked.read_bytes(),
            "index": index_path.read_bytes(),
            "head_ref": git(repository.repo, "symbolic-ref", "HEAD"),
            "main_oid": git(repository.repo, "rev-parse", "refs/heads/main"),
            "status": subprocess.run(
                ["git", "-C", str(repository.repo), "status", "--porcelain=v1", "-z"],
                check=True,
                capture_output=True,
            ).stdout,
        }

        old_lease = acquire_publication_lease(
            repository.repo,
            target=candidates[0],
            expected_record_version=2,
            owner="integration-owner",
            run_id="expired-writer",
            ttl_seconds=1,
        )
        time.sleep(1.1)
        current_lease = acquire_publication_lease(
            repository.repo,
            target=candidates[1],
            expected_record_version=2,
            owner="integration-owner",
            run_id="current-writer",
        )
        with pytest.raises(ControllerError) as fenced:
            complete_publication_lease(
                repository.repo,
                target=candidates[0],
                expected_record_version=4,
                lease_id=str(old_lease["decision"]["lease_id"]),
                published_commit=git(candidates[0], "rev-parse", "HEAD"),
                finalizer_record_id="stale-publication",
                run_id="expired-writer",
            )
        assert fenced.value.code == "LEASE_MISMATCH"
        aborted = abort_publication_lease(
            repository.repo,
            target=candidates[1],
            expected_record_version=3,
            lease_id=str(current_lease["decision"]["lease_id"]),
            owner="integration-owner",
            run_id="current-writer",
        )
        assert aborted["decision"]["code"] == "PUBLICATION_LEASE_ABORTED"

        publication = acquire_publication_lease(
            repository.repo,
            target=candidates[1],
            expected_record_version=4,
            owner="integration-owner",
            run_id="dirty-canonical-publication",
        )
        published_oid = git(candidates[1], "rev-parse", "HEAD")
        git(candidates[1], "push", "origin", "HEAD:main")
        completed = complete_publication_lease(
            repository.repo,
            target=candidates[1],
            expected_record_version=5,
            lease_id=str(publication["decision"]["lease_id"]),
            published_commit=published_oid,
            finalizer_record_id="dirty-canonical-publication",
            run_id="dirty-canonical-publication",
        )
        assert completed["decision"]["code"] == "PUBLICATION_RELEASED"

        after = {
            "file": canonical_file.read_bytes(),
            "untracked": untracked.read_bytes(),
            "index": index_path.read_bytes(),
            "head_ref": git(repository.repo, "symbolic-ref", "HEAD"),
            "main_oid": git(repository.repo, "rev-parse", "refs/heads/main"),
            "status": subprocess.run(
                ["git", "-C", str(repository.repo), "status", "--porcelain=v1", "-z"],
                check=True,
                capture_output=True,
            ).stdout,
        }
        assert after == before

def test_displaced_candidate_gets_bounded_turn_and_expired_publication_recovers(monkeypatch, capsys):
    import json
    from datetime import datetime, timedelta

    from worktree_controller import cli, lifecycle

    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES) as repo:
        adopt_canonical(repo)
        _configure_remote(repo)

        def prepare(name):
            _, source, _ = _source(repo, task=name, relative_path=name, content=name)
            queued = _enqueue(repo, task=f"publish-{name}", source_allocation=source)
            path, _ = _claim(repo, task=f"candidate-{name}", intent_id=queued["decision"]["intent_id"])
            _validate(repo, path, name)
            return path

        oldest = prepare("older")
        younger = prepare("younger")
        git(repo.repo, "commit", "--allow-empty", "-m", "advance publication base")
        git(repo.repo, "push", "origin", "main")
        owner = "integration-owner"
        # The younger intent completes its refresh first. Queue order still gives
        # the older displaced publisher time to validate its own rebuilt candidate.
        fresh = refresh_integration(repo.repo, target=younger, owner=owner, expected_record_version=2)
        young_ready = _validate(repo, younger, "young-refresh",
                                expected_record_version=fresh["decision"]["record_version"])["decision"]
        stale = acquire_publication_lease(repo.repo, target=oldest, expected_record_version=2, owner=owner)
        assert stale["decision"]["code"] == "NEEDS_REPREPARE"
        refreshed = refresh_integration(repo.repo, target=oldest, owner=owner,
                                        expected_record_version=stale["decision"]["record_version"])

        def try_younger():
            return acquire_publication_lease(repo.repo, target=younger, owner=owner,
                                             expected_record_version=young_ready["record_version"])

        with pytest.raises(ControllerError) as waiting:
            try_younger()
        assert waiting.value.code == "PUBLICATION_TURN_RESERVED"
        assert waiting.value.details["intent_id"] == stale["decision"]["intent_id"]
        now = datetime.fromisoformat(lifecycle.now_iso())
        with monkeypatch.context() as clock:
            clock.setattr(lifecycle, "now_iso", lambda: (now + timedelta(hours=1)).isoformat())
            lease = try_younger()["decision"]
            aborted = abort_publication_lease(repo.repo, target=younger, owner=owner,
                                    expected_record_version=lease["record_version"],
                                    lease_id=lease["lease_id"], run_id=lease["run_id"])
        ready = _validate(repo, oldest, "refreshed", expected_record_version=refreshed["decision"]["record_version"])
        leased = acquire_publication_lease(repo.repo, target=oldest, expected_record_version=ready["decision"]["record_version"],
                                           owner=owner, run_id="recover publication", ttl_seconds=1)["decision"]
        git(oldest, "push", "origin", "HEAD:main")
        monkeypatch.setattr(lifecycle, "now_iso", lambda: (now + timedelta(minutes=2)).isoformat())
        args = ["lease-acquire", "--repo", str(repo.repo), "--path", str(younger), "--owner", owner,
                "--expected-record-version", str(aborted["decision"]["record_version"]), "--json"]
        assert cli.main(args) == 2
        refusal = json.loads(capsys.readouterr().out)
        assert refusal["errors"][0]["code"] == "PUBLICATION_RECOVERY_REQUIRED"
        command = refusal["decision"]["recovery_argv"]
        assert command[:2] == ["worktree-controller", "lease-complete"]
        assert cli.main(command[1:]) == 0
        completion = json.loads(capsys.readouterr().out)["decision"]
        assert completion["receipt_id"] == leased["lease_id"] and completion["code"] == "PUBLICATION_RELEASED"
        assert MetadataStore(inventory(repo.repo).common_dir).load().publication_lease is None
