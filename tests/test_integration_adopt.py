"""An intent whose owning session is gone can be adopted without losing its evidence."""

import pytest

from tests.test_integration_abort import (
    POLICY_THREE_CANDIDATES_V5,
    _intent,
    _prepared_candidate,
    _record,
)
from tests.test_integration_conflict import failed, merge
from tests.test_integration_retry import _failed
from tests.test_shadow import GitRepository
from worktree_controller.controller import doctor
from worktree_controller.integration_conflict import resolve_integration
from worktree_controller.integration_retry import retry_integration
from worktree_controller.lifecycle import adopt_integration_intent, claim_integration
from worktree_controller.models import ControllerError

OLD = "integration-owner"
NEW = "repository-control"


def _adopt(repository, intent_id, **overrides):
    arguments = {
        "intent_id": intent_id,
        "expected_owner": OLD,
        "new_owner": NEW,
        "actor": "repository-control-session",
        "reason": "owning session ended; queue position kept",
    }
    arguments.update(overrides)
    return adopt_integration_intent(repository.repo, **arguments)["decision"]


def test_adoption_moves_intent_and_candidate_and_keeps_evidence() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES_V5) as repository:
        candidate, claimed, _source = _prepared_candidate(repository)
        before = _intent(repository, claimed["intent_id"])

        decision = _adopt(repository, claimed["intent_id"])

        assert decision["code"] == "INTEGRATION_OWNER_ADOPTED"
        after = _intent(repository, claimed["intent_id"])
        assert after.owner == NEW
        assert after.queue_sequence == before.queue_sequence
        assert after.candidate_oid == before.candidate_oid
        assert after.source_handoffs == before.source_handoffs
        assert after.state == before.state
        assert after.history[-1]["event"] == "OWNER_ADOPTED"
        assert after.history[-1]["previous_owner"] == OLD
        assert after.history[-1]["actor"] == "repository-control-session"
        assert _record(repository, claimed["allocation_id"]).owner == NEW


def test_adoption_requires_the_exact_current_owner_and_a_change() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES_V5) as repository:
        _candidate, claimed, _source = _prepared_candidate(repository)
        with pytest.raises(ControllerError) as mismatch:
            _adopt(repository, claimed["intent_id"], expected_owner="someone-else")
        assert mismatch.value.code == "OWNER_MISMATCH"
        with pytest.raises(ControllerError) as unchanged:
            _adopt(repository, claimed["intent_id"], new_owner=OLD)
        assert unchanged.value.code == "OWNER_UNCHANGED"
        with pytest.raises(ControllerError) as reason:
            _adopt(repository, claimed["intent_id"], reason=" ")
        assert reason.value.code == "INVALID_ABORT_REASON"
        assert _intent(repository, claimed["intent_id"]).owner == OLD


def test_live_writer_of_the_recorded_owner_blocks_adoption(monkeypatch) -> None:
    from worktree_controller import writer_lease

    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES_V5) as repository:
        _candidate, claimed, _source = _prepared_candidate(repository)
        from dataclasses import replace

        from worktree_controller.git_backend import inventory
        from worktree_controller.store import MetadataStore

        store = MetadataStore(inventory(repository.repo).common_dir)
        original = store._load_unlocked

        class _Lease:
            owner = OLD
            allocation_id = "unrelated"
            holder = object()

        def _with_lease():
            snapshot = original()
            return replace(snapshot, writer_leases={"x": _Lease()})

        monkeypatch.setattr(MetadataStore, "_load_unlocked", lambda self: _with_lease())
        monkeypatch.setattr(writer_lease, "holder_is_live", lambda holder: True)
        with pytest.raises(ControllerError) as live:
            _adopt(repository, claimed["intent_id"])
        assert live.value.code == "OWNER_LIVE"


def test_adopted_queued_intent_is_claimable_by_the_new_owner() -> None:
    from tests.test_controlled import _configure_remote, adopt_canonical
    from tests.test_integration_pipeline import _enqueue, _source

    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES_V5) as repository:
        adopt_canonical(repository)
        _configure_remote(repository)
        _target, allocation, _oid = _source(
            repository, task="src-q", relative_path="src/q.txt", content="q\n"
        )
        intent = _enqueue(repository, task="int-q", source_allocation=allocation)["decision"]
        decision = _adopt(repository, intent["intent_id"])
        assert decision["allocation_id"] is None
        with pytest.raises(ControllerError) as retry:
            retry_integration(repository.repo, intent_id=intent["intent_id"], owner=NEW,
                              reason="no preparation failure", dry_run=True)
        assert retry.value.code == "RETRY_NOT_ELIGIBLE"
        with pytest.raises(ControllerError) as old:
            claim_integration(
                repository.repo,
                owner=OLD,
                intent_id=intent["intent_id"],
                target=repository.root / "int-q",
                branch="integration/int-q",
            )
        assert old.value.code == "OWNER_MISMATCH"
        claimed = claim_integration(
            repository.repo,
            owner=NEW,
            intent_id=intent["intent_id"],
            target=repository.root / "int-q",
            branch="integration/int-q",
        )["decision"]
        assert claimed["intent_id"] == intent["intent_id"]


def test_adoption_preserves_conflict_retry_and_pending_merge_claim() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES_V5) as repository:
        intent_id, source = failed(repository)
        failure = _intent(repository, intent_id).history[-1]
        _adopt(repository, intent_id)
        args = dict(intent_id=intent_id, owner=NEW, reason="resolve the frozen source")
        plan = retry_integration(repository.repo, **args, dry_run=True)["decision"]
        assert plan["plan"]["failure_evidence"]["failure_event"] == failure
        assert any(w["code"] == "INTEGRATION_CONFLICT_PENDING" and w["intent_id"] == intent_id
                   for w in doctor(repository.repo)["warnings"])
        retry_integration(repository.repo, **args, expected_plan_id=plan["plan_id"])
        target = repository.root / "resolution"
        claim = dict(intent_id=intent_id, target=target, resolve_conflicts=True)
        first = claim_integration(repository.repo, owner=NEW, **claim)["decision"]
        adopt = _adopt(repository, intent_id, expected_owner=NEW, new_owner="successor")
        reused = claim_integration(repository.repo, owner="successor", **claim)["decision"]
        assert reused["allocation_id"] == first["allocation_id"]
        assert reused["pending_merge_source"] == source
        head = merge(repository, target, source)
        result = resolve_integration(
            repository.repo, target=target, expected_record_version=adopt["allocation_record_version"],
            owner="successor", expected_head=head, finalizer_record_id="fixture:merge-finalizer",
        )
        assert result["decision"]["candidate_oid"] == head


def test_adopted_abort_retries_with_original_owners_receipts() -> None:
    with GitRepository(linked=0, policy_text=POLICY_THREE_CANDIDATES_V5) as repository:
        intent_id, _, abort = _failed(repository)
        args = dict(intent_id=intent_id, reason="retry released candidate")
        stale = retry_integration(repository.repo, owner=OLD, **args, dry_run=True)["decision"]
        _adopt(repository, intent_id)
        with pytest.raises(ControllerError) as drift:
            retry_integration(repository.repo, owner=NEW, **args, expected_plan_id=stale["plan_id"])
        assert drift.value.code == "BLOCK_DRIFT"
        plan = retry_integration(repository.repo, owner=NEW, **args, dry_run=True)["decision"]
        assert plan["plan"]["failure_evidence"]["abort_receipt_id"] == abort["abort_receipt_id"]
        result = retry_integration(repository.repo, owner=NEW, **args, expected_plan_id=plan["plan_id"])
        assert result["decision"]["code"] == "INTEGRATION_RETRY_QUEUED"
