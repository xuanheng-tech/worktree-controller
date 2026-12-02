"""An intent whose owning session is gone can be adopted without losing its evidence."""

import pytest

from tests.test_integration_abort import (
    POLICY_THREE_CANDIDATES_V5,
    _intent,
    _prepared_candidate,
    _record,
)
from tests.test_shadow import GitRepository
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
