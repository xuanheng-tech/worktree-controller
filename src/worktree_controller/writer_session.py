"""Fail-closed executor admission; only post-exit cleanup is advisory.

Every caller uses this explicit session contract. No error-code denylist:
NOT_APPLICABLE requires positive evidence that the path is outside governance.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .git_backend import inventory, resolve_repository
from .models import ControllerError, MetadataRecord, WriterHolder
from .policy import load_policy
from .store import MetadataStore
from .writer_lease import (
    HOLDER_RESOLVER_VERSION,
    acquire_writer_lease,
    release_writer_lease,
    resolve_holder,
    same_holder,
    writer_requirement,
)

HOST_MANAGED_WRITER_SESSION_VERSION = 2
HOST_MANAGED_MODE = "host-managed-v2"
HOST_HANDOFF_CONTINUATION_VERSION = 2
HOST_ACCESS_CLASSES = ("read", "exec", "write")
# Lifecycles a holder's own handoff leaves on its still-leased allocation. They end
# feature writes on that checkout, not the holder's session.
CONTINUATION_LIFECYCLES = frozenset({"HANDOFF_READY", "PRESERVED"})


def host_managed_requested() -> bool:
    return "CONTROLLER_WRITER_MODE" in os.environ or "CONTROLLER_WRITER_CONTEXT" in os.environ


def _context_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate context key")
        value[key] = item
    return value


def _check_file_scope(root: Path, target: Path, scopes: tuple[str, ...]) -> None:
    from .semantics import path_in_scopes

    if not target.is_absolute() or ".." in target.parts or not target.is_relative_to(root):
        raise ControllerError("INVALID_TARGET", "write target must be inside the leased checkout")
    relative = target.relative_to(root)
    if (not relative.parts or ".git" in relative.parts or target.resolve() != target
            or (scopes and not path_in_scopes(relative.as_posix(), scopes))):
        raise ControllerError("INVALID_TARGET", "write target is outside the allocated file scope")
    existing = next(parent for parent in (target, *target.parents) if parent.is_dir())
    governed = governed_target(existing, load_metadata=False)
    if not governed or governed[1] != root:
        raise ControllerError("INVALID_TARGET", "write target belongs to a different checkout")
    if target.is_file() and target.stat().st_nlink != 1:
        raise ControllerError("INVALID_TARGET", "write target has multiple filesystem names")


def host_check(
    path: Path, *, access: str | None = None, target: Path | None = None
) -> dict[str, Any]:
    """Validate a host declaration against current authority; never mutate a lease.

    Without ``access`` this is the feature-write entitlement. A caller naming one
    access class may also continue its own frozen handoff; see ``_continuation``.
    """
    from .controller import guard_write
    from .semantics import managed_record as _managed_record

    try:
        if access is not None and access not in HOST_ACCESS_CLASSES:
            raise ValueError("unsupported host access class")
        if (access == "write") != (target is not None):
            raise ValueError("a write access check requires exactly one target path")
        mode = os.environ.get("CONTROLLER_WRITER_MODE")
        if mode not in {HOST_MANAGED_MODE, "host-managed-v1"}:
            raise ValueError("unsupported or missing host-managed mode")
        context = json.loads(
            os.environ.get("CONTROLLER_WRITER_CONTEXT", ""), object_pairs_hook=_context_object
        )
        # A process survives activation with its original environment. Normalize
        # only the complete published v1 shape; authority still comes from the
        # current lease and its unchanged holder, never from this declaration.
        if mode == "host-managed-v1" and isinstance(context, dict):
            if "provider" not in context or "client_id" in context:
                raise ValueError("v1 host context requires provider identity")
            context["client_id"] = context.pop("provider")
        fields = {
            "holder",
            "client_id",
            "session_id",
            "run_id",
            "repository_path",
            "worktree_path",
            "allocation_id",
            "lease_id",
        }
        if not isinstance(context, dict) or context.keys() != fields:
            raise ValueError("host context requires the exact v2 fields, including explicit run_id")
        for key in fields - {"holder", "run_id"}:
            if not isinstance(context[key], str) or not context[key].strip():
                raise ValueError(f"invalid host context field: {key}")
        if context["run_id"] is not None and (
            not isinstance(context["run_id"], str) or not context["run_id"].strip()
        ):
            raise ValueError("run_id must be a nonempty string or explicit null")
        identity = context["holder"]
        if (
            not isinstance(identity, dict)
            or identity.keys() != {"pid", "boot_id", "start_ticks"}
            or any(
                type(identity[key]) is not int or identity[key] <= 0
                for key in ("pid", "start_ticks")
            )
            or not isinstance(identity["boot_id"], str)
            or not identity["boot_id"].strip()
        ):
            raise ValueError("complete host holder identity is required")
        declared = WriterHolder(
            **identity,
            client_id=context["client_id"],
            session_id=context["session_id"],
            run_id=context["run_id"],
        )
        holder = resolve_holder(
            str(declared.pid),
            client_id=declared.client_id,
            session_id=declared.session_id,
            run_id=declared.run_id,
        )
        if not same_holder(declared, holder):
            raise ControllerError("WRITER_LEASE_MISMATCH", "host holder differs from live identity")
        from .environment import verify_holder_lineage

        verify_holder_lineage(holder, os.getpid())
        # The snapshot loaded under the lock below is the metadata check.
        governed = _governed_target_with_state(path, load_metadata=False)
        if governed is None:
            raise ControllerError("WRITER_LEASE_REQUIRED", "host-managed writes require governance")
        repository, root, state = governed
        if context["repository_path"] != str(repository) or context["worktree_path"] != str(root):
            raise ControllerError("WRITER_LEASE_MISMATCH", "host repository/worktree differs")
        store = MetadataStore(state.common_dir)
        if not store.lock_file.is_file() or store.lock_file.is_symlink():
            raise ControllerError("INVALID_METADATA", "host check requires its repository lock")
        # Hold the existing shared lock through the ordinary guard: lease ID and
        # entitlement cannot come from different Controller mutation snapshots.
        with store.lock(exclusive=False):
            snapshot = store._load_unlocked(include_history=False, include_intents=False)
            item, record = _managed_record(state, snapshot, root)
            if item.detached or item.locked or item.prunable:
                raise ControllerError("INVALID_TARGET", "writer checkout requires review")
            lease = snapshot.writer_leases.get(record.allocation_id)
            if record.allocation_id != context["allocation_id"]:
                raise ControllerError("WRITER_LEASE_MISMATCH", "host allocation differs")
            if lease is None:
                raise ControllerError("WRITER_LEASE_REQUIRED", "host lease is missing")
            if lease.lease_id != context["lease_id"]:
                raise ControllerError("WRITER_LEASE_MISMATCH", "host lease ID differs")
            decision = guard_write(
                repository,
                target=root,
                task_key=record.task_key,
                authority_key=record.authority_key,
                owner=record.owner,
                operation="feature-write",
                holder=holder,
                observe=False,
                state=state,
                snapshot=snapshot,
            )["decision"]
            if decision["code"] == "WRITE_ALLOWED" and target is not None:
                _check_file_scope(root, target, record.scope_paths)
            if decision["code"] != "WRITE_ALLOWED" and access is not None:
                return _continuation(
                    decision,
                    access=access,
                    target=target,
                    repository=repository,
                    root=root,
                    state=state,
                    snapshot=snapshot,
                    item=item,
                    record=record,
                    lease=lease,
                    holder=holder,
                )
        return {
            **decision,
            "admission": "GRANTED" if decision["code"] == "WRITE_ALLOWED" else "REFUSED",
        }
    except (ControllerError, OSError, ValueError) as exc:
        return {
            "admission": "REFUSED",
            "code": getattr(exc, "code", "INVALID_HOST_WRITER_CONTEXT"),
            "reason": str(exc),
        }


def _continuation(
    refusal: dict[str, Any],
    *,
    access: str,
    target: Path | None,
    repository: Path,
    root: Path,
    state: Any,
    snapshot: Any,
    item: Any,
    record: Any,
    lease: Any,
    holder: WriterHolder,
) -> dict[str, Any]:
    """Let the exact holder of its own frozen handoff continue through Controller.

    The handoff fence is unchanged: the frozen checkout still refuses writes and new
    bindings or writer sessions, which never pass an access class. The same holder
    may read, run commands whose Controller verbs keep their own guards, and write
    outside governance or into an integration candidate built from this allocation.
    Every other state keeps the original refusal.
    """
    from .controller import guard_write
    from .semantics import evidence_head_issues
    from .semantics import managed_record as _managed_record
    from .writer_lease import check_writer_entitlement

    if (
        refusal["code"] != "BLOCK_FEATURE_WRITE_LIFECYCLE"
        or record.lifecycle not in CONTINUATION_LIFECYCLES
    ):
        return {**refusal, "admission": "REFUSED"}
    # Same snapshot as the guard: only the live holder of this exact lease, with
    # no foreign runtime binding, keeps its session after its own handoff.
    check_writer_entitlement(snapshot.repository_id, record, item.path, lease, holder)
    drift = evidence_head_issues(item, record)
    if drift:
        raise ControllerError("RECOVERY_REQUIRED", "frozen handoff HEAD drift requires recovery")
    granted = {
        "admission": "CONTINUATION_GRANTED",
        "access": access,
        "allocation_id": record.allocation_id,
        "lifecycle": record.lifecycle,
    }
    if access != "write":
        return {**granted, "code": "HOST_HANDOFF_CONTINUATION",
                "reason": f"{access} access continues after this holder's handoff"}
    if target is None or not target.is_absolute():
        raise ControllerError("INVALID_TARGET", "continuation write target must be absolute")
    resolved = target.resolve(strict=False)
    directory = next(parent for parent in (resolved, *resolved.parents) if parent.is_dir())
    # Metadata of the target repository is loaded (and validated) below.
    governed = governed_target(directory, load_metadata=False)
    if governed is None:
        return {**granted, "code": "HOST_HANDOFF_CONTINUATION",
                "reason": "write target is outside Controller governance"}
    target_repository, target_root = governed
    if target_root == root:
        return {**refusal, "admission": "REFUSED"}
    same = (state, snapshot) if target_repository == repository else None
    held = _held_checkout(target_repository, target_root, holder, target=target, known=same)
    if held is not None:
        return {**granted, "code": "HOST_HANDOFF_CONTINUATION",
                "reason": "write target is another checkout this process holds a writer lease on",
                "target_allocation_id": held}
    if target_repository != repository:
        raise ControllerError(
            "BLOCK_HOST_CONTINUATION_TARGET", "frozen holder has no authority in that repository"
        )
    _target_item, candidate = _managed_record(state, snapshot, target_root)
    if candidate.role != "integration" or record.allocation_id not in candidate.source_allocations:
        raise ControllerError(
            "BLOCK_HOST_CONTINUATION_TARGET",
            "frozen holder may write only into an integration candidate of its own handoff",
        )
    decision = guard_write(
        repository,
        target=target_root,
        task_key=candidate.task_key,
        authority_key=candidate.authority_key,
        owner=candidate.owner,
        operation="integration-write",
        observe=False,
        state=state,
        snapshot=snapshot,
    )["decision"]
    if decision["code"] != "WRITE_ALLOWED":
        return {**decision, "admission": "REFUSED"}
    _check_file_scope(target_root, target, candidate.scope_paths)
    return {**granted, "code": "HOST_HANDOFF_CONTINUATION",
            "reason": "write target is an integration candidate of this handoff",
            "candidate_allocation_id": candidate.allocation_id}


def _held_checkout(
    repository: Path, root: Path, holder: WriterHolder, *, target: Path, known: tuple[Any, Any] | None = None
) -> str | None:
    """The allocation at ``root`` when this exact live process holds its writer lease.

    One process may hold several leases under different client/session identities;
    the process identity (PID, boot ID, start ticks) is what the lease bound. The
    ordinary feature-write guard of that allocation still decides.
    """
    from .controller import guard_write
    from .semantics import managed_record as _managed_record

    if known is not None:
        state, snapshot = known
    else:
        state = inventory(root)
        snapshot = MetadataStore(state.common_dir).load()
    _item, record = _managed_record(state, snapshot, root)
    lease = snapshot.writer_leases.get(record.allocation_id)
    if (
        lease is None
        or lease.owner != record.owner
        or (
            lease.holder.pid,
            lease.holder.boot_id,
            lease.holder.start_ticks,
            lease.holder.client_id,
            lease.holder.session_id,
        )
        != (
            holder.pid,
            holder.boot_id,
            holder.start_ticks,
            holder.client_id,
            holder.session_id,
        )
    ):
        return None
    decision = guard_write(
        repository,
        target=root,
        task_key=record.task_key,
        authority_key=record.authority_key,
        owner=record.owner,
        operation="feature-write",
        holder=holder,
        observe=False,
        state=state,
        snapshot=snapshot,
    )["decision"]
    if decision["code"] != "WRITE_ALLOWED":
        return None
    _check_file_scope(root, target, record.scope_paths)
    return record.allocation_id


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _governance_marker(root: Path, common: Path | None = None) -> bool:
    if _present(root / ".agents/worktree-policy.toml") or _present(
        (common or root / ".git") / "worktree-controller"
    ):
        return True
    marker = root / ".git"
    if common is None and marker.is_file():
        # A broken linked HEAD can defeat Git discovery while its admin pointer
        # still identifies governance. These hints can only cause refusal, never
        # establish Git/worktree identity or grant admission.
        with marker.open("rb") as stream:
            pointer = os.fsdecode(stream.read(4097)).strip()
        if len(pointer) <= 4096 and pointer.startswith("gitdir: "):
            admin = root / pointer.removeprefix("gitdir: ")
            link = admin / "commondir"
            if _present(link):
                with link.open("rb") as stream:
                    relative = os.fsdecode(stream.read(4097)).strip()
                if relative and len(relative) <= 4096:
                    return _present(admin / relative / "worktree-controller")
    return False


def _governed_target_with_state(
    path: Path, *, load_metadata: bool = True
) -> tuple[Path, Path, Any] | None:
    """Resolve governance target and return its lightweight inventory to avoid duplicate Git scans."""
    resolved = path.expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ControllerError("INVALID_TARGET", "writer path must be an existing directory")
    selected = None
    governed = None
    broken_roots = []
    for parent in (resolved, *resolved.parents):
        explicit = _governance_marker(parent)
        marker = _present(parent / ".git") or (
            _present(parent / "HEAD") and _present(parent / "objects")
        )
        if not explicit and not marker:
            continue
        try:
            root, common = resolve_repository(parent)
        except ControllerError as exc:
            # Only failed Git root discovery without governance evidence is
            # inapplicable. Inventory/policy/metadata errors below never enter here.
            if explicit or exc.code != "GIT_ERROR":
                raise
            broken_roots.append(parent)
            continue
        if root != parent:
            if explicit:
                raise ControllerError("GIT_DRIFT", "Git root does not match its discovery marker")
            broken_roots.append(parent)
            continue
        repository = inventory(root, observe_paths=frozenset())
        if selected is None:
            selected = root
        if explicit or _governance_marker(repository.canonical_path, common):
            if any(broken.is_relative_to(root) for broken in broken_roots):
                raise ControllerError("GIT_ERROR", "malformed Git marker inside governed worktree")
            policy = load_policy(repository.canonical_path)
            if policy.path.is_symlink():
                raise ControllerError("INVALID_POLICY", "policy marker is a symlink")
            if load_metadata:
                MetadataStore(common).load()
            if selected != root:
                raise ControllerError(
                    "UNREGISTERED_WORKTREE", "nested repository lies inside a governed path"
                )
            governed = repository.canonical_path, root, repository
    return governed


def governed_target(path: Path, *, load_metadata: bool = True) -> tuple[Path, Path] | None:
    """Separate Git discovery failures from evidence of Controller governance.

    An unrelated broken ancestor marker is not a repository authority. Once a
    policy, metadata or actual governed Git root is found, all failures propagate.
    Nested repositories cannot hide an enclosing governed worktree.
    ``load_metadata=False`` is for callers that load (and so validate) the same
    metadata themselves before deciding anything.
    """
    result = _governed_target_with_state(path, load_metadata=load_metadata)
    return None if result is None else (result[0], result[1])


def describe(path: Path, *, selector: str | None = None) -> dict[str, Any]:
    """Project the recorded writer identity for a path. Read-only, grants nothing.

    A caller that survived a Controller activation may still speak an older request
    shape. Reconstructing the strict request needs the identity the Controller
    already recorded, not identity guessed from a pid, an owner or a directory, so
    this returns exactly what is on record and nothing derived.

    When the caller names the holder it believes it is, that selector is resolved by
    the same version 1 resolver every other path uses and compared against the
    recorded lease. ``holder_matches`` is the only agreement signal; it is never a
    substitute for the Controller's own checks on the request that follows.
    """
    from .semantics import managed_record as _managed_record

    try:
        target = _governed_target_with_state(path, load_metadata=False)
        if target is None:
            return {"admission": "NOT_APPLICABLE", "code": "OUTSIDE_CONTROLLER_GOVERNANCE"}
        repository, root, state = target
        store = MetadataStore(state.common_dir)
        if not store.lock_file.is_file() or store.lock_file.is_symlink():
            raise ControllerError("INVALID_METADATA", "governed read requires its repository lock")
        with store.lock(exclusive=False):
            snapshot = store._load_unlocked(include_history=False, include_intents=False)
            item, record = _managed_record(state, snapshot, root)
            lease = snapshot.writer_leases.get(record.allocation_id)
        matches: bool | None = None
        if selector is not None and lease is not None:
            try:
                matches = same_holder(
                    lease.holder,
                    resolve_holder(
                        selector,
                        client_id=lease.holder.client_id,
                        session_id=lease.holder.session_id,
                        run_id=lease.holder.run_id,
                    ),
                )
            except ControllerError:
                # An unresolvable or changed selector is a disagreement, never a match.
                matches = False
        return {
            "admission": "NOT_APPLICABLE",
            "code": "WRITER_SESSION_DESCRIBED",
            "repository_path": str(repository),
            "worktree_path": str(root),
            "allocation_id": record.allocation_id,
            "owner": record.owner,
            "role": record.role,
            "lifecycle": record.lifecycle,
            "writer_requirement": writer_requirement(record.role),
            "holder_matches": matches,
            "lease": None
            if lease is None
            else {
                "lease_id": lease.lease_id,
                "owner": lease.owner,
                "expires_at": lease.expires_at,
                "holder": asdict(lease.holder),
            },
        }
    except (ControllerError, OSError) as exc:
        return {
            "admission": "REFUSED",
            "code": getattr(exc, "code", "PATH_UNAVAILABLE"),
            "reason": str(exc),
        }


def check(
    path: Path,
    *,
    client_id: str,
    selector: str,
    session_id: str | None = None,
    run_id: str | None = None,
    access: str | None = None,
    target: Path | None = None,
) -> dict[str, Any]:
    """Check an existing entitlement; never acquire or infer one from a PID.

    ``access``/``target`` follow ``host_check``: the exact lease holder keeps its
    own frozen handoff's Controller flow, and nothing else changes.
    """
    from .controller import guard_write
    from .semantics import managed_record as _managed_record

    try:
        if access is not None and access not in HOST_ACCESS_CLASSES:
            raise ValueError("unsupported access class")
        if (access == "write") != (target is not None):
            raise ValueError("a write access check requires exactly one target path")
        governed = _governed_target_with_state(path, load_metadata=False)
        if governed is None:
            return {"admission": "NOT_APPLICABLE", "code": "OUTSIDE_CONTROLLER_GOVERNANCE"}
        repository, root, state = governed
        store = MetadataStore(state.common_dir)
        if not store.lock_file.is_file() or store.lock_file.is_symlink():
            raise ControllerError("INVALID_METADATA", "governed check requires its repository lock")
        # Keep the guard and its continuation on one locked snapshot, as in
        # host_check. A concurrent lease/lifecycle change waits for this decision.
        with store.lock(exclusive=False):
            snapshot = store._load_unlocked(include_history=False, include_intents=False)
            item, record = _managed_record(state, snapshot, root)
            if item.detached or item.locked or item.prunable:
                raise ControllerError("INVALID_TARGET", "writer checkout requires review")
            holder = resolve_holder(selector, client_id=client_id, session_id=session_id, run_id=run_id)
            if writer_requirement(record.role) == "NOT_APPLICABLE":
                return {
                    "admission": "NOT_APPLICABLE",
                    "code": "DEDICATED_ROLE_GATE",
                    "role": record.role,
                }
            decision = guard_write(
                repository,
                target=root,
                task_key=record.task_key,
                authority_key=record.authority_key,
                owner=record.owner,
                operation="feature-write",
                holder=holder,
                observe=False,
                state=state,
                snapshot=snapshot,
            )["decision"]
            if decision["code"] == "WRITE_ALLOWED" and target is not None:
                _check_file_scope(root, target, record.scope_paths)
            if decision["code"] != "WRITE_ALLOWED" and access is not None:
                return _continuation(
                    decision,
                    access=access,
                    target=target,
                    repository=repository,
                    root=root,
                    state=state,
                    snapshot=snapshot,
                    item=item,
                    record=record,
                    lease=snapshot.writer_leases.get(record.allocation_id),
                    holder=holder,
                )
        return {
            **decision,
            "admission": "GRANTED" if decision["code"] == "WRITE_ALLOWED" else "REFUSED",
        }
    except (ControllerError, OSError, ValueError) as exc:
        return {
            "admission": "REFUSED",
            "code": getattr(exc, "code", "PATH_UNAVAILABLE"),
            "reason": str(exc),
        }


def admission(
    path: Path,
    *,
    client_id: str,
    selector: str,
    session_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    try:
        target = governed_target(path)
        if target is None:
            return {"admission": "NOT_APPLICABLE", "code": "OUTSIDE_CONTROLLER_GOVERNANCE"}
        repository, root = target
        holder = resolve_holder(selector, client_id=client_id, session_id=session_id, run_id=run_id)
        return acquire_writer_lease(
            repository,
            target=root,
            client_id=client_id,
            holder_pid=holder.pid,
            session_id=session_id,
            run_id=run_id,
            holder=holder,
        )["decision"]
    except (ControllerError, OSError) as exc:
        return {
            "admission": "REFUSED",
            "code": getattr(exc, "code", "PATH_UNAVAILABLE"),
            "reason": str(exc),
        }


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["floor-exec"]:
        # Its own parser: the shell script is one opaque argument, never parsed here.
        from .floor_exec import main as floor_exec_main

        return floor_exec_main(argv[1:])
    parser = argparse.ArgumentParser(prog="worktree-controller writer-session")
    commands = parser.add_subparsers(dest="action", required=True)
    host_parser = commands.add_parser("host-check", help="read-only exact host entitlement check")
    host_parser.add_argument("path", type=Path)
    host_parser.add_argument("--access", choices=HOST_ACCESS_CLASSES)
    host_parser.add_argument("--target", type=Path)
    describe_parser = commands.add_parser(
        "describe", help="read-only recorded writer identity for a path"
    )
    describe_parser.add_argument("path", type=Path)
    describe_parser.add_argument("holder", nargs="?", default=None)
    acquire_parser = commands.add_parser("acquire")
    acquire_parser.add_argument("client_id")
    acquire_parser.add_argument("path", type=Path)
    acquire_parser.add_argument("holder", nargs="?", default=str(os.getppid()))
    check_parser = commands.add_parser("check")
    check_parser.add_argument("client_id")
    check_parser.add_argument("path", type=Path)
    check_parser.add_argument("holder", nargs="?", default=str(os.getppid()))
    check_parser.add_argument("--access", choices=HOST_ACCESS_CLASSES)
    check_parser.add_argument("--target", type=Path)
    release_parser = commands.add_parser("release")
    release_parser.add_argument("path", type=Path)
    release_parser.add_argument("holder", nargs="?", default=str(os.getppid()))
    release_parser.add_argument("--client-id", required=True)
    for subparser in (acquire_parser, check_parser, release_parser):
        subparser.add_argument("--session-id")
        subparser.add_argument("--run-id")
    parsed = parser.parse_args(argv)
    if parsed.action == "describe":
        # Deliberately before the host-managed branch: a projection is read-only and
        # never an admission, so a host context must not turn it into one.
        decision = describe(parsed.path, selector=parsed.holder)
        print(
            json.dumps(
                {
                    "command": "writer-session",
                    "holder_resolver_version": HOLDER_RESOLVER_VERSION,
                    "decision": decision,
                },
                sort_keys=True,
            )
        )
        return 0 if decision.get("code") != "PATH_UNAVAILABLE" else 2
    if parsed.action == "host-check" or host_managed_requested():
        # Even a legacy acquire/release invocation cannot mutate a host-owned lease.
        decision = host_check(
            parsed.path,
            access=getattr(parsed, "access", None),
            target=getattr(parsed, "target", None),
        )
        result = 0 if decision.get("admission") in {"GRANTED", "CONTINUATION_GRANTED"} else 2
    elif parsed.action in {"acquire", "check"}:
        extra = (
            {"access": parsed.access, "target": parsed.target} if parsed.action == "check" else {}
        )
        operation = admission if parsed.action == "acquire" else check
        decision = operation(
            parsed.path,
            client_id=parsed.client_id,
            selector=parsed.holder,
            session_id=parsed.session_id,
            run_id=parsed.run_id,
            **extra,
        )
        result = (
            0
            if decision.get("admission") in {"GRANTED", "NOT_APPLICABLE", "CONTINUATION_GRANTED"}
            else 2
        )
    else:
        # This entry point is for post-exit cleanup; failures stay visible but cannot
        # replace the original client_id exit status. Direct release API/CLI is strict.
        try:
            target = governed_target(parsed.path)
            if target is None:
                decision = {"code": "NO_TERMINAL_ACTION"}
            else:
                repository, root = target
                holder = resolve_holder(
                    parsed.holder,
                    client_id=parsed.client_id,
                    session_id=parsed.session_id,
                    run_id=parsed.run_id,
                )
                decision = release_writer_lease(repository, target=root, holder=holder)["decision"]
        except (ControllerError, OSError) as exc:
            decision = {
                "code": "NO_TERMINAL_ACTION",
                "blocker": getattr(exc, "code", "PATH_UNAVAILABLE"),
                "reason": str(exc),
            }
        result = 0
    print(
        json.dumps(
            {
                "command": "writer-session",
                "holder_resolver_version": HOLDER_RESOLVER_VERSION,
                "decision": decision,
            },
            sort_keys=True,
        )
    )
    return result


def _bwrap_available(bwrap_path: str) -> bool:
    probe = subprocess.run(
        [bwrap_path, "--ro-bind", "/", "/", "--", "/bin/true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return probe.returncode == 0


def _resolve_linked_gitdir(worktree_path: Path) -> Path | None:
    marker = worktree_path / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                raw = Path(text.split(":", 1)[1].strip())
                return (
                    raw.resolve(strict=False)
                    if raw.is_absolute()
                    else (worktree_path / raw).resolve(strict=False)
                )
    except OSError:
        return None
    return None


_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def _parse_packed_head_refs(common_dir: Path) -> dict[str, str]:
    """Return {branch_name: oid} for refs/heads/* entries in common_dir/packed-refs."""
    packed = common_dir / "packed-refs"
    refs: dict[str, str] = {}
    if packed.is_symlink():
        raise ControllerError("GIT_ERROR", f"packed-refs must not be a symlink: {packed}")
    try:
        content = packed.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return refs
    except OSError as exc:
        raise ControllerError("GIT_ERROR", f"cannot read packed-refs: {exc}") from exc
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("^"):
            continue
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        oid, refname = parts
        if refname.startswith("refs/heads/") and _OID_RE.match(oid):
            branch = refname.removeprefix("refs/heads/")
            if _validate_branch_name(branch) == branch:
                refs[branch] = oid
    return refs


def _validate_branch_name(branch: str | None) -> str | None:
    if not branch or not isinstance(branch, str):
        return None
    cleaned = branch.strip()
    if (
        not cleaned
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or ".." in cleaned.split("/")
        or "\\" in cleaned
    ):
        return None
    return cleaned


def _resolve_worktree_branch(
    worktree_path: Path,
    *,
    repo_inventory: Any | None = None,
    allowed_branch: str | None = None,
) -> str | None:
    """Resolve the single branch ref this linked worktree is authorized to update.

    Git inventory / linked worktree ``HEAD`` symbolic ref defines the checked-out
    task branch; detached HEAD returns None (no branch ref updates permitted).
    """
    explicit = _validate_branch_name(allowed_branch)
    if explicit is not None:
        return explicit
    if repo_inventory is not None:
        resolved_wt = worktree_path.resolve(strict=False)
        for wt in repo_inventory.worktrees:
            if wt.path.resolve(strict=False) == resolved_wt:
                if wt.detached:
                    return None
                branch = _validate_branch_name(wt.branch)
                if branch is not None:
                    return branch
                break
    wt_gitdir = _resolve_linked_gitdir(worktree_path)
    if wt_gitdir is not None:
        head_file = wt_gitdir / "HEAD"
        try:
            if head_file.is_file() and not head_file.is_symlink():
                text = head_file.read_text(encoding="utf-8").strip()
                if text.startswith("ref: refs/heads/"):
                    return _validate_branch_name(text.removeprefix("ref: refs/heads/"))
        except OSError:
            pass
    return None


def _read_only_ref_tree(host: Path, replica: Path, directories: set[Path]) -> Path:
    """Reuse the host tree when the writable mountpoint exists and links stay excluded."""
    # The common Git directory is read-only in the child. A symlink in a bind
    # source could point outside that mount. Preserve the original link filtering.
    if all((host / relative).is_dir() for relative in directories) and all(
        not any((Path(base) / name).is_symlink() for name in dirs)
        and all(not (Path(base) / name).is_symlink() and (Path(base) / name).is_file()
                for name in files)
        for base, dirs, files in os.walk(host)
    ):
        return host

    for base, _, files in os.walk(host):
        directory = replica / Path(base).relative_to(host)
        directory.mkdir(parents=True, exist_ok=True)
        for name in files:
            source = Path(base) / name
            if not source.is_symlink() and source.is_file():
                shutil.copyfile(source, directory / name)
    # Git may have pruned this entire namespace while packing the allowed ref.
    for relative in directories:
        (replica / relative).mkdir(parents=True, exist_ok=True)
    return replica


class _RefIsolationStage:
    """Kernel-enforced per-branch ref isolation for ``common_dir/refs/heads``.

    The ref and reflog trees are read-only except for the directory
    where Git locks and renames the allowed branch. Siblings in that directory
    are read-only mounts. Only the allowed branch and its reflog sync to host.

    ``packed-refs``, ``refs/tags/*``, ``config``, ``hooks``, ``HEAD``, and sibling
    worktree gitdirs remain strictly kernel read-only.
    """

    def __init__(self, common_dir: Path, *, allowed_branch: str | None) -> None:
        self.common_dir = common_dir.resolve(strict=False)
        self.allowed_branch = _validate_branch_name(allowed_branch)
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wc-ref-stage-")
        self._root = Path(self._tmpdir.name)
        self.stage_heads = self._root / "refs_heads"
        self.stage_logs_heads = self._root / "logs_refs_heads"
        self.stage_heads.mkdir()
        self.stage_logs_heads.mkdir()

        self.mounts: list[tuple[str, Path, Path]] = []
        self._last_synced_oid: str | None = None
        self._synced_log_size: int = 0
        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watcher: threading.Thread | None = None

        self._prepare_mounts()

    def _prepare_mounts(self) -> None:
        heads = self.common_dir / "refs" / "heads"
        logs = self.common_dir / "logs" / "refs" / "heads"
        packed = _parse_packed_head_refs(self.common_dir)
        allowed = Path(self.allowed_branch) if self.allowed_branch else None
        parent = allowed.parent if allowed else Path(".")
        # Missing siblings still need mountpoints in the writable directory.
        # A packed descendant reserves its entire first subdirectory.
        directories = {parent}
        siblings: dict[str, bool] = {}
        for branch in packed:
            relative = Path(branch)
            directories.add(relative.parent)
            if relative != allowed and relative.is_relative_to(parent):
                parts = relative.relative_to(parent).parts
                if parts:
                    siblings[parts[0]] = len(parts) > 1

        for host, stage in ((heads, self.stage_heads), (logs, self.stage_logs_heads)):
            if not host.is_dir() or host.is_symlink():
                continue
            source = _read_only_ref_tree(host, self._root / ("ro_" + stage.name), directories)
            if allowed is None or parent != Path("."):
                self.mounts.append(("--ro-bind", source, host))
            if allowed is None:
                continue

            writable = stage / parent
            writable.mkdir(parents=True, exist_ok=True)
            self.mounts.append(("--bind", writable, host / parent))
            entries = {entry.name: entry for entry in (source / parent).iterdir()}
            current = entries.pop(allowed.name, None)
            staged = stage / allowed
            if current is not None:
                shutil.copyfile(current, staged)
            elif host == heads and str(allowed) in packed:
                staged.write_text(packed[str(allowed)] + "\n", encoding="ascii")
            if staged.is_file():
                if host == heads:
                    oid = staged.read_bytes().decode("ascii", errors="replace").strip()
                    if _OID_RE.fullmatch(oid):
                        self._last_synced_oid = oid
                else:
                    self._synced_log_size = staged.stat().st_size

            # Process heads first so a loose branch with no reflog also gets a
            # protected log mountpoint. Existing log-only entries are kept.
            siblings.update((name, entry.is_dir()) for name, entry in entries.items())
            for name, is_directory in sorted(siblings.items()):
                placeholder = writable / name
                if is_directory:
                    placeholder.mkdir()
                elif host == heads and name not in entries:
                    placeholder.write_text(packed[str(parent / name)] + "\n", encoding="ascii")
                else:
                    placeholder.touch()
                self.mounts.append(("--ro-bind", entries.get(name, placeholder), host / parent / name))

        # The default profile retains the host /tmp. Hide the source paths so
        # protected replicas can only be accessed through their read-only views.
        hidden = self._root / "empty"
        hidden.mkdir()
        self.mounts.append(("--ro-bind", hidden, self._root))

    def sync_to_host(self) -> None:
        if self.allowed_branch is None:
            return
        with self._sync_lock:
            staged = self.stage_heads / self.allowed_branch
            if not staged.exists() or staged.is_symlink() or not staged.is_file():
                return
            try:
                new_oid = staged.read_text(encoding="utf-8", errors="strict").strip()
            except (OSError, UnicodeDecodeError):
                return
            if not _OID_RE.match(new_oid):
                return
            if new_oid != self._last_synced_oid:
                verify = subprocess.run(
                    ["git", "--git-dir", str(self.common_dir), "cat-file", "-t", new_oid],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if verify.returncode != 0 or verify.stdout.strip() != "commit":
                    return
                expected_old = (
                    self._last_synced_oid
                    if self._last_synced_oid is not None
                    else "0" * len(new_oid)
                )
                upd = subprocess.run(
                    [
                        "git",
                        "--git-dir",
                        str(self.common_dir),
                        "-c",
                        "core.logAllRefUpdates=false",
                        "update-ref",
                        "--no-deref",
                        f"refs/heads/{self.allowed_branch}",
                        new_oid,
                        expected_old,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if upd.returncode == 0:
                    self._last_synced_oid = new_oid
            staged_log = self.stage_logs_heads / self.allowed_branch
            if staged_log.exists() and not staged_log.is_symlink() and staged_log.is_file():
                try:
                    data = staged_log.read_bytes()
                    if len(data) > self._synced_log_size:
                        delta = data[self._synced_log_size:]
                        host_log = self.common_dir / "logs" / "refs" / "heads" / self.allowed_branch
                        host_log.parent.mkdir(parents=True, exist_ok=True)
                        with host_log.open("ab") as out:
                            out.write(delta)
                        self._synced_log_size = len(data)
                except OSError:
                    pass

    def start_watcher(self, interval: float = 0.2) -> None:
        if self.allowed_branch is None or self._watcher is not None:
            return

        def _loop() -> None:
            while not self._stop_event.wait(interval):
                self.sync_to_host()

        self._watcher = threading.Thread(target=_loop, name="wc-ref-sync", daemon=True)
        self._watcher.start()

    def stop_and_final_sync(self) -> None:
        self._stop_event.set()
        if self._watcher is not None:
            self._watcher.join(timeout=2.0)
            self._watcher = None
        self.sync_to_host()

    def close(self) -> None:
        self._tmpdir.cleanup()


def _worktree_mount_isolation_command(
    command: list[str],
    *,
    worktree_path: Path,
    repo_inventory: Any | None = None,
    strict_rootfs: bool = False,
    ref_stage: _RefIsolationStage | None = None,
) -> list[str]:
    """Unified minimum protection floor for all managed/hosted linked worktree profiles.

    Profiles:
    - Default / ``auto`` (``strict_rootfs=False``): keeps host rootfs + host ``/proc``
      intact while mounting canonical checkout, sibling linked worktrees, and
      ``common_dir`` (``.git/config``, ``.git/hooks``, ``.git/HEAD``,
      ``.git/packed-refs``, ``.git/refs/tags``, ``.git/worktrees/<sibling>``,
      ``.git/worktree-controller/*``) strictly kernel read-only (``--ro-bind`` ->
      EROFS). Remote-tracking refs and ``FETCH_HEAD`` stay writable so ``git fetch``
      and Git Finalizer publication work; they are caches of remote state that
      publication re-verifies with ``ls-remote``.
    - Explicit ``bwrap`` (``strict_rootfs=True``): strictly NARROWS the floor with
      ``--ro-bind / /``, ``--proc /proc`` (without ``--unshare-pid`` so host PID
      lineage remains visible), and ``--tmpfs /tmp``, while applying the exact same
      minimal narrowed Git/worktree mounts — NEVER mounting entire ``common_dir`` rw.

    When ``ref_stage`` is supplied, ``refs/heads`` and ``logs/refs/heads`` are
    isolated so ONLY the current task branch may be updated and synced to host, while
    ``main`` and all other branch refs fail closed (EROFS/EBUSY).
    """
    bwrap_path = shutil.which("bwrap")
    if bwrap_path is None or not _bwrap_available(bwrap_path):
        raise ControllerError(
            "SANDBOX_UNAVAILABLE",
            "bwrap mount isolation is required for managed linked worktree execution "
            "but is unavailable in this environment",
        )
    inv = repo_inventory if repo_inventory is not None else inventory(worktree_path)
    target_wt = worktree_path.resolve(strict=False)
    canonical_root = inv.canonical_path.resolve(strict=False)
    common_dir = inv.common_dir.resolve(strict=False)

    if strict_rootfs:
        argv = [
            bwrap_path,
            "--die-with-parent",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
        ]
    else:
        argv = [
            bwrap_path,
            "--die-with-parent",
            "--bind",
            "/",
            "/",
            "--dev",
            "/dev",
        ]

    ro_roots: list[Path] = []
    seen_ro: set[Path] = set()
    for candidate in (
        canonical_root,
        common_dir,
        *(wt.path.resolve(strict=False) for wt in inv.worktrees),
    ):
        if candidate == target_wt or candidate in seen_ro:
            continue
        if candidate.exists():
            seen_ro.add(candidate)
            ro_roots.append(candidate)
    ro_roots.sort(key=lambda p: (len(p.parts), str(p)))
    for ro_root in ro_roots:
        # Sibling checkouts can be removed by other sessions before bwrap mounts them;
        # only the canonical checkout and the common dir must exist for the session.
        flag = "--ro-bind" if ro_root in (canonical_root, common_dir) else "--ro-bind-try"
        argv.extend([flag, str(ro_root), str(ro_root)])

    # Allow only the minimal Git shared subpaths needed for linked-worktree Git ops
    # (objects + remote-tracking refs/FETCH_HEAD for fetch + this worktree's own
    # gitdir + optional shallow/modules), plus the 0-byte advisory repo.lock file so
    # read-only host-check/status flock works while all Controller metadata, config,
    # hooks, HEAD, packed-refs and refs/tags remain strictly kernel read-only.
    rw_paths: list[Path] = []
    wt_gitdir = _resolve_linked_gitdir(target_wt)
    if wt_gitdir is not None and wt_gitdir.exists():
        rw_paths.append(wt_gitdir)
    for sub in ("objects", "refs/remotes", "logs/refs/remotes", "FETCH_HEAD", "shallow", "modules"):
        sub_path = common_dir / sub
        if sub_path.exists():
            rw_paths.append(sub_path)
    lock_file = MetadataStore(common_dir).lock_file
    if lock_file.is_file() and not lock_file.is_symlink():
        rw_paths.append(lock_file)

    seen_rw: set[Path] = set()
    for rw_path in rw_paths:
        resolved_rw = rw_path.resolve(strict=False)
        if resolved_rw in seen_rw:
            continue
        seen_rw.add(resolved_rw)
        argv.extend(["--bind", str(resolved_rw), str(resolved_rw)])

    if ref_stage is not None:
        for flag, src, dst in ref_stage.mounts:
            argv.extend([flag, str(src), str(dst)])

    argv.extend(["--bind", str(target_wt), str(target_wt)])
    argv.append("--")
    argv.extend(command)
    return argv


def _sandbox_command(
    command: list[str],
    *,
    sandbox: str | None,
    worktree_path: Path,
    common_dir: Path | None,
    repo_inventory: Any | None = None,
    ref_stage: _RefIsolationStage | None = None,
) -> list[str]:
    if sandbox is None:
        return command
    bwrap_path = shutil.which("bwrap")
    if bwrap_path is None or not _bwrap_available(bwrap_path):
        if sandbox == "bwrap":
            raise ControllerError(
                "SANDBOX_UNAVAILABLE",
                "bwrap sandbox was explicitly requested but is unavailable in this environment",
            )
        return command
    if (
        common_dir is not None
        and common_dir != worktree_path
        and (repo_inventory is not None or (common_dir.exists() and worktree_path.exists()))
    ):
        return _worktree_mount_isolation_command(
                command,
                worktree_path=worktree_path,
                repo_inventory=repo_inventory,
                strict_rootfs=True,
                ref_stage=ref_stage,
            )
    argv = [
        bwrap_path,
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    if common_dir is not None and common_dir != worktree_path:
        argv.extend(["--ro-bind", str(common_dir), str(common_dir)])
    argv.extend(["--bind", str(worktree_path), str(worktree_path)])
    argv.append("--")
    argv.extend(command)
    return argv


def _scoped_file_command(
    command: list[str], root: Path, repository: Path, record: MetadataRecord,
    store: MetadataStore, holder: WriterHolder, lease_id: str,
) -> int:
    """Run a byte edit on a private copy. Commit one file under the lease lock."""
    from .controller import guard_write

    if len(record.scope_paths) != 1:
        raise ControllerError("INVALID_SCOPE", "scoped-file requires one existing regular file")
    name = record.scope_paths[0]
    target = root / name
    _check_file_scope(root, target, record.scope_paths)
    if not target.is_file():
        raise ControllerError("INVALID_TARGET", "scoped-file requires an existing regular file")
    original = target.read_bytes()
    mode = stat.S_IMODE(target.stat().st_mode)
    with tempfile.TemporaryDirectory() as temp:
        stage = Path(temp) / "content"
        stage.write_bytes(original)
        dest = "/work/" + name
        # Expose the one staged inode, system executables, and private scratch.
        # No host checkout, Git directory, home, service sockets or environment.
        argv = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--new-session",
                "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
                "--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", "/usr", "/usr"]
        for alias in ("bin", "lib", "lib64"):
            system = Path("/") / alias
            if system.exists():
                argv.extend(["--ro-bind", str(system), str(system)])
        argv.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                     "--bind", str(stage), dest, "--remount-ro", "/", "--chdir", "/work",
                     "--", *command])
        result = subprocess.run(argv, cwd=temp, env={}, stdin=subprocess.DEVNULL, check=False)
        if result.returncode:
            return result.returncode
        updated = stage.read_bytes()
    with store.lock(exclusive=True):
        state = inventory(root)
        snapshot = store._load_unlocked(include_history=False, include_intents=False)
        live = snapshot.records.get(record.allocation_id)
        lease = snapshot.writer_leases.get(record.allocation_id)
        if (not live or not lease or lease.lease_id != lease_id or
                live.scope_paths != record.scope_paths):
            raise ControllerError("WRITER_LEASE_MISMATCH", "file edit lost its original authority")
        decision = guard_write(repository, target=root, task_key=live.task_key,
                               authority_key=live.authority_key, owner=live.owner,
                               operation="feature-write", holder=holder, observe=False,
                               state=state, snapshot=snapshot)["decision"]
        if decision["code"] != "WRITE_ALLOWED":
            raise ControllerError(decision["code"], "file edit no longer authorized")
        _check_file_scope(root, target, live.scope_paths)
        if target.read_bytes() != original or stat.S_IMODE(target.stat().st_mode) != mode:
            raise ControllerError("INVALID_TARGET", "file changed during staged edit")
        if updated != original:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                pending = Path(out.name)
            try:
                pending.write_bytes(updated)
                shutil.copystat(target, pending)
                os.utime(pending, None)
                pending.replace(target)
            finally:
                pending.unlink(missing_ok=True)
    return 0


def _is_protected_canonical_path(candidate: Path) -> bool:
    """Return True iff ``candidate`` lies inside a protected canonical checkout."""
    from .policy import load_policy

    target = governed_target(candidate, load_metadata=False)
    if target is None:
        return False
    repo, root = target
    if repo != root:
        return False
    try:
        return bool(load_policy(repo).canonical_protected)
    except ControllerError:
        return True


def _is_managed_linked_projection(projected: dict[str, Any] | None) -> bool:
    """Return True iff ``projected`` proves an ACTIVE Controller-managed linked worktree."""
    if not isinstance(projected, dict) or projected.get("code") != "WRITER_SESSION_DESCRIBED":
        return False
    repo_path = projected.get("repository_path")
    wt_path = projected.get("worktree_path")
    if (
        not isinstance(repo_path, str)
        or not repo_path
        or not isinstance(wt_path, str)
        or not wt_path
        or not projected.get("allocation_id")
    ):
        return False
    if Path(repo_path).resolve(strict=False) == Path(wt_path).resolve(strict=False):
        return False
    return projected.get("lifecycle") == "ACTIVE" and (
        projected.get("writer_requirement") == "REQUIRED"
        or projected.get("role") in {"integration", "verification"}
    )


def run_main(argv: list[str] | None = None) -> int:
    """Run any executable under the same explicit writer contract.

    The parent holds the lease until its child finishes. Nested tools receive the
    exact host context, so they check that lease instead of acquiring another one.
    """
    parser = argparse.ArgumentParser(prog="worktree-session", allow_abbrev=False)
    parser.add_argument("--path", type=Path, required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--sandbox", choices=("auto", "bwrap", "scoped-file"), default=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    parsed = parser.parse_args(argv)
    command = parsed.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("an executable after -- is required")
    if not parsed.session_id.strip() or (parsed.run_id is not None and not parsed.run_id.strip()):
        parser.error("session_id and an explicit run_id must be nonempty")
    try:
        resolve_holder(
            str(os.getpid()),
            client_id=parsed.client_id,
            session_id=parsed.session_id,
            run_id=parsed.run_id,
        )
    except ControllerError as exc:
        parser.error(str(exc))
    path = parsed.path.expanduser().resolve()
    try:
        if _is_protected_canonical_path(path):
            raise ControllerError(
                "BLOCK_CANONICAL",
                "worktree-session cannot execute against a protected canonical checkout",
            )
        launch_command = (command if parsed.sandbox == "scoped-file" else
                          _sandbox_command(command, sandbox=parsed.sandbox, worktree_path=path, common_dir=None))
    except (ControllerError, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    identity = {
        "client_id": parsed.client_id,
        "selector": str(os.getpid()),
        "session_id": parsed.session_id,
        "run_id": parsed.run_id,
    }
    hosted = host_managed_requested()
    execution = None
    projected = None
    if not hosted:
        projected = describe(path)
        if projected.get("admission") == "REFUSED":
            print(json.dumps(projected, sort_keys=True), file=sys.stderr)
            return 2
        if not _is_managed_linked_projection(projected):
            try:
                caller_in_protected_canonical = _is_protected_canonical_path(Path.cwd())
            except (ControllerError, OSError):
                caller_in_protected_canonical = True
            if caller_in_protected_canonical:
                print(
                    "REFUSED: worktree-session host execution from a protected canonical "
                    "checkout is forbidden; target a Controller-managed linked worktree or "
                    "run from an ungoverned host directory",
                    file=sys.stderr,
                )
                return 2
        execution = "managed" if projected.get("writer_requirement") == "REQUIRED" else "host"

    def reserve_execution(*, cancel: bool = False) -> dict[str, Any]:
        from .resource_admission import admit_execution, host_execution

        if execution == "managed":
            return admit_execution(Path(projected["repository_path"]), target=Path(projected["worktree_path"]),
                owner=projected["owner"], client_id=parsed.client_id, session_id=parsed.session_id,
                run_id=parsed.run_id, cancel=cancel)["decision"]
        return host_execution("cancel" if cancel else "admit", target=path,
            client_id=parsed.client_id, session_id=parsed.session_id, run_id=parsed.run_id)["decision"]

    try:
        resources = reserve_execution() if execution else None
    except (ControllerError, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    waiting_reason = None
    while resources and resources.get("code") == "RESOURCE_WAIT":
        # This existing session wrapper owns the command. Waiting owns no writer;
        # the persisted operation can be inspected after disconnection/restart.
        reason = (resources.get("code"), tuple(resources.get("blockers", [])))
        # Ctrl-C anywhere in the wait (report, sleep or re-poll) cancels it; a request
        # admitted meanwhile refuses cancellation and stays for reconciliation.
        try:
            if reason != waiting_reason:
                print(json.dumps({key: resources.get(key) for key in ("code", "blockers", "request_ids")}, sort_keys=True), file=sys.stderr)
                waiting_reason = reason
            import time

            time.sleep(5)
            try:
                resources = reserve_execution()
            except (ControllerError, OSError) as exc:
                print(f"Waiting request retained for reconciliation: {exc}", file=sys.stderr)
                return 2
        except KeyboardInterrupt:
            try:
                reserve_execution(cancel=True)
            except (ControllerError, OSError, KeyError) as exc:
                print(f"Waiting request retained for reconciliation: {type(exc).__name__}", file=sys.stderr)
            return 130
    admitted = host_check(path) if hosted else admission(path, **identity)
    if admitted.get("admission") not in {"GRANTED", "NOT_APPLICABLE"}:
        print(json.dumps(admitted, sort_keys=True), file=sys.stderr)
        if execution:
            try:
                reserve_execution(cancel=True)
            except (ControllerError, OSError) as exc:
                print(f"Admission cleanup deferred: {exc}", file=sys.stderr)
        return 2
    own_lease = not hosted and admitted.get("admission") == "GRANTED"
    projection: dict[str, Any] | None = None
    finished = False
    runtime_bound = False
    managed_binding: tuple[str, str, str, str] | None = None
    host_request_id: str | None = None
    try:
        checked = host_check(path) if hosted else check(path, **identity)
        if checked.get("admission") not in {"GRANTED", "NOT_APPLICABLE"}:
            print(json.dumps(checked, sort_keys=True), file=sys.stderr)
            return 2
        environment = os.environ.copy()
        if own_lease:
            projection = describe(path, selector=identity["selector"])
            lease = projection.get("lease")
            if (
                projection.get("holder_matches") is not True
                or not isinstance(lease, dict)
                or lease.get("lease_id") != admitted.get("lease_id")
            ):
                raise ControllerError("WRITER_LEASE_MISMATCH", "admitted lease changed")
            recorded = lease["holder"]
            context = {
                "holder": {key: recorded[key] for key in ("pid", "boot_id", "start_ticks")},
                **{key: recorded[key] for key in ("client_id", "session_id", "run_id")},
                **{
                    key: projection[key]
                    for key in ("repository_path", "worktree_path", "allocation_id")
                },
                "lease_id": lease["lease_id"],
            }
            environment["CONTROLLER_WRITER_MODE"] = HOST_MANAGED_MODE
            environment["CONTROLLER_WRITER_CONTEXT"] = json.dumps(context, sort_keys=True)
        if execution == "managed":
            from .lifecycle import update_external_binding
            from .writer_lease import RUNTIME_BINDING_PREFIX

            if not own_lease or projection is None:
                raise ControllerError(
                    "WRITER_LEASE_REQUIRED",
                    "managed execution requires a verified active writer lease projection",
                )
            common_dir = inventory(path).common_dir
            snapshot = MetadataStore(common_dir).load(include_history=False, include_intents=False)
            record = snapshot.records[projection["allocation_id"]]
            binding = RUNTIME_BINDING_PREFIX + json.dumps({"holder": recorded,
                "lease_id": admitted["lease_id"], "kind": "command"}, sort_keys=True, separators=(",", ":"))
            update_external_binding(Path(projection["repository_path"]), target=Path(projection["worktree_path"]),
                owner=record.owner, expected_record_version=record.record_version, binding=binding, action="add")
            managed_binding = (
                projection["repository_path"],
                projection["worktree_path"],
                record.owner,
                binding,
            )
            runtime_bound = True
        elif execution == "host":
            from .resource_admission import host_execution

            common_dir = None
            host_request_id = resources["request_ids"][0]
            host_execution("bind", request_id=host_request_id, holder_pid=os.getpid())
            runtime_bound = True
        else:
            governed = governed_target(path, load_metadata=False)
            common_dir = resolve_repository(governed[1])[1] if governed is not None else None
        if parsed.sandbox == "scoped-file":
            if execution != "managed" or not own_lease:
                raise ControllerError("WRITER_LEASE_REQUIRED", "scoped-file requires a fresh managed lease")
            holder = resolve_holder(identity["selector"], client_id=parsed.client_id,
                                    session_id=parsed.session_id, run_id=parsed.run_id)
            result = _scoped_file_command(command, Path(projection["worktree_path"]),
                                          Path(projection["repository_path"]), record, MetadataStore(common_dir),
                                          holder, admitted["lease_id"])
            finished = True
            return result if result >= 0 else 128 - result
        if common_dir is None and parsed.sandbox == "bwrap":
            governed_bwrap = governed_target(path, load_metadata=False)
            if governed_bwrap is not None and not _is_protected_canonical_path(path):
                common_dir = resolve_repository(governed_bwrap[1])[1]
        use_unified_isolation = common_dir is not None and (
            execution == "managed"
            or parsed.sandbox == "bwrap"
            or (
                hosted
                and governed_target(path, load_metadata=False) is not None
                and not _is_protected_canonical_path(path)
            )
        )
        ref_stage: _RefIsolationStage | None = None
        if use_unified_isolation and common_dir is not None:
            # Enforce unified minimum protection floor across ALL profiles (None, auto,
            # bwrap) with per-branch ref isolation; explicit --sandbox bwrap strictly
            # narrows rootfs (--ro-bind / /, --tmpfs /tmp, --proc /proc) without ever
            # widening Git metadata mounts.
            repo_inv = inventory(path)
            allowed_branch = _resolve_worktree_branch(
                path,
                repo_inventory=repo_inv,
            )
            ref_stage = _RefIsolationStage(common_dir, allowed_branch=allowed_branch)
            launch_command = _worktree_mount_isolation_command(
                command,
                worktree_path=path,
                repo_inventory=repo_inv,
                strict_rootfs=(parsed.sandbox == "bwrap"),
                ref_stage=ref_stage,
            )
        elif parsed.sandbox is not None and common_dir is not None:
            launch_command = _sandbox_command(
                command,
                sandbox=parsed.sandbox,
                worktree_path=path,
                common_dir=common_dir,
            )
        if launch_command is not command:
            cmd0 = command[0]
            if "/" in cmd0:
                candidate_cmd = Path(cmd0) if os.path.isabs(cmd0) else (path / cmd0)
                if not candidate_cmd.exists():
                    raise FileNotFoundError(cmd0)
            elif shutil.which(cmd0, path=environment.get("PATH")) is None:
                raise FileNotFoundError(cmd0)
        if ref_stage is not None:
            ref_stage.start_watcher()
            try:
                result = subprocess.run(
                    launch_command, cwd=path, env=environment, check=False
                ).returncode
            finally:
                ref_stage.stop_and_final_sync()
                ref_stage.close()
        else:
            result = subprocess.run(launch_command, cwd=path, env=environment, check=False).returncode
        finished = True
        return result if result >= 0 else 128 - result
    except KeyboardInterrupt:
        return 130
    except (ControllerError, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    finally:
        if not hosted and finished and projected and projected.get("repository_path"):
            try:
                from .session import main as session_end

                # The starting checkout may already have been handed off and
                # released. Select the real session across the repository.
                with contextlib.redirect_stdout(sys.stderr):
                    session_end(["--path", projected["repository_path"],
                                 "--trigger", "task-terminal", "--client-id", parsed.client_id,
                                 "--session-id", parsed.session_id, "--holder", identity["selector"],
                                 *(["--run-id", parsed.run_id] if parsed.run_id is not None else [])])
            except (ControllerError, OSError) as exc:
                print(f"Session cleanup deferred: {exc}", file=sys.stderr)
            if own_lease and managed_binding is not None:
                try:
                    from .lifecycle import release_own_runtime_binding

                    repo_dir, wt_dir, bind_owner, binding_value = managed_binding
                    release_own_runtime_binding(
                        Path(repo_dir),
                        target=Path(wt_dir),
                        owner=bind_owner,
                        binding=binding_value,
                        holder_pid=os.getpid(),
                    )
                except (ControllerError, OSError) as exc:
                    print(f"Runtime binding cleanup deferred: {exc}", file=sys.stderr)
        elif own_lease:
            if managed_binding is not None:
                try:
                    from .lifecycle import release_own_runtime_binding

                    repo_dir, wt_dir, bind_owner, binding_value = managed_binding
                    release_own_runtime_binding(
                        Path(repo_dir),
                        target=Path(wt_dir),
                        owner=bind_owner,
                        binding=binding_value,
                        holder_pid=os.getpid(),
                    )
                except (ControllerError, OSError) as exc:
                    print(f"Runtime binding cleanup deferred: {exc}", file=sys.stderr)
            try:
                target = governed_target(path)
                if target is not None:
                    repository, root = target
                    holder = resolve_holder(
                        identity["selector"],
                        client_id=parsed.client_id,
                        session_id=parsed.session_id,
                        run_id=parsed.run_id,
                    )
                    release_writer_lease(
                        repository, target=root, holder=holder, lease_id=admitted["lease_id"]
                    )
            except (ControllerError, OSError) as exc:
                print(f"Session cleanup deferred: {exc}", file=sys.stderr)
        if execution == "host" and runtime_bound and host_request_id is not None:
            try:
                from .resource_admission import settle_own_host_execution

                settle_own_host_execution(host_request_id, holder_pid=os.getpid())
            except (ControllerError, OSError) as exc:
                print(f"Host execution cleanup deferred: {exc}", file=sys.stderr)
        elif execution and not runtime_bound:
            try:
                reserve_execution(cancel=True)
            except (ControllerError, OSError) as exc:
                print(f"Execution cleanup deferred: {exc}", file=sys.stderr)
