"""Run one agent shell command under the kernel write floor.

Consumer hooks no longer infer a command's side effects from its text. They hand
the unchanged command to ``writer-session floor-exec``, which runs it in a bwrap
mount namespace where every Controller-governed checkout is read-only except the
linked worktrees this exact session holds a writer lease for. Reads always work;
a write the session is not entitled to fails in the kernel with EROFS.

Mount floor (host rootfs otherwise unchanged):

- protected canonical checkout, its Git common directory and every linked
  worktree: read-only;
- Git object store, loose tags, remote-tracking refs and ``FETCH_HEAD`` of every
  governed repository: writable, so fetch, push and tag creation work;
- linked worktrees held by this session (re-confirmed by ``check``): writable,
  together with their own Git admin directory and the repository's branch refs;
- when the command starts inside a protected canonical checkout, the trusted
  host tool directories are read-only and the rclone configuration is hidden,
  matching the earlier canonical guard.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .models import ControllerError, WriterHolder
from .store import MetadataStore
from .writer_lease import resolve_holder, same_holder

FLOOR_EXEC_VERSION = 1
FLOOR_ENV_MARKER = "CONTROLLER_FLOOR"
_COMMON_WRITABLE = (
    "objects",
    "refs/remotes",
    "logs/refs/remotes",
    "FETCH_HEAD",
    "shallow",
)
_HELD_WRITABLE = ("refs/heads", "logs/refs/heads", "packed-refs", "ORIG_HEAD")
_CANONICAL_HOST_DIRS = ("bin", ".local/bin", ".local/share/uv/tools", ".config/worktree-controller")


def config_path() -> Path:
    return Path.home() / ".config" / "worktree-controller" / "floor.toml"


def search_roots(path: Path | None = None) -> tuple[Path, ...]:
    """Host-declared directories whose direct children may be governed canonicals."""
    source = path or config_path()
    try:
        data = tomllib.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ControllerError(
            "FLOOR_CONFIG_MISSING",
            f"{source} is required; install it with scripts/install-controller-consumers",
        ) from exc
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ControllerError("FLOOR_CONFIG_INVALID", f"{source}: {exc}") from exc
    roots = data.get("search_roots")
    if data.get("schema_version") != 1 or not isinstance(roots, list) or not roots:
        raise ControllerError(
            "FLOOR_CONFIG_INVALID", f"{source}: schema_version 1 with search_roots is required"
        )
    resolved = []
    for raw in roots:
        if not isinstance(raw, str) or not Path(os.path.expanduser(raw)).is_absolute():
            raise ControllerError("FLOOR_CONFIG_INVALID", f"{source}: absolute paths only")
        resolved.append(Path(os.path.expanduser(raw)).resolve(strict=False))
    return tuple(resolved)


@dataclass
class GovernedRepository:
    canonical: Path
    common_dir: Path
    protected: bool
    # linked worktree path -> its admin directory under common_dir/worktrees
    linked: dict[Path, Path] = field(default_factory=dict)


def _canonical_protected(canonical: Path) -> bool:
    # Same rule as the consumer: anything but an explicit `protected = false` protects.
    try:
        data = tomllib.loads(
            (canonical / ".agents" / "worktree-policy.toml").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return True
    section = data.get("canonical")
    return not (isinstance(section, dict) and section.get("protected") is False)


def discover(roots: tuple[Path, ...]) -> list[GovernedRepository]:
    """List governed repositories by their Controller marker, using file reads only."""
    found = []
    for root in roots:
        try:
            children = sorted(root.iterdir())
        except FileNotFoundError:
            continue
        for child in children:
            common = child / ".git"
            if not (os.path.isdir(common) and not os.path.islink(common)):
                continue
            if not os.path.isdir(common / "worktree-controller"):
                continue
            repository = GovernedRepository(
                canonical=child.resolve(),
                common_dir=common.resolve(),
                protected=_canonical_protected(child),
            )
            admin_root = common / "worktrees"
            if os.path.isdir(admin_root):
                for admin in sorted(admin_root.iterdir()):
                    try:
                        pointer = (admin / "gitdir").read_text(encoding="utf-8").strip()
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    worktree = Path(pointer).parent
                    if worktree.is_absolute() and os.path.isdir(worktree):
                        repository.linked[worktree.resolve()] = admin.resolve()
            found.append(repository)
    return found


def held_worktrees(
    repository: GovernedRepository,
    holder: WriterHolder,
    *,
    client_id: str,
    selector: str,
    session_id: str,
) -> list[Path]:
    """Linked worktrees whose current writer lease names this exact holder.

    The lease match only nominates candidates; Controller's own ``check`` decides,
    so a frozen handoff or other lifecycle refusal keeps the checkout read-only.
    """
    from .writer_session import check

    snapshot = MetadataStore(repository.common_dir).load(
        include_history=False, include_intents=False
    )
    held = []
    for lease in snapshot.writer_leases.values():
        if not same_holder(lease.holder, holder):
            continue
        worktree = Path(lease.worktree_path).resolve(strict=False)
        if worktree not in repository.linked:
            continue
        decision = check(worktree, client_id=client_id, selector=selector, session_id=session_id)
        if decision.get("admission") == "GRANTED":
            held.append(worktree)
    return held


def _within(child: Path, root: Path) -> bool:
    return child == root or root in child.parents


def mount_arguments(
    repositories: list[GovernedRepository],
    writable: set[Path],
    *,
    cwd: Path,
    home: Path,
) -> list[str]:
    """bwrap mount arguments, ordered so later (narrower) binds win."""
    read_only: list[Path] = []
    # Another session may remove a linked worktree between discovery and bwrap's mount;
    # a vanished checkout has nothing left to protect, so its bind must not fail the command.
    vanishable: set[Path] = set()
    read_write: list[Path] = []
    for repository in repositories:
        if repository.protected:
            read_only.append(repository.canonical)
        read_only.append(repository.common_dir)
        read_only.extend(repository.linked)
        vanishable.update(path for path in repository.linked if path not in writable)
        held = [path for path in repository.linked if path in writable]
        read_write.extend(repository.common_dir / name for name in _COMMON_WRITABLE)
        # Creating an annotated tag locks only its loose ref, even after pack-refs.
        tags = repository.common_dir / "refs/tags"
        if tags.is_dir() and tags.resolve() == tags:
            read_write.append(tags)
        # repo.lock stays writable so read-only Controller queries can take their shared flock.
        read_write.append(MetadataStore(repository.common_dir).lock_file)
        if held:
            read_write.extend(repository.common_dir / name for name in _HELD_WRITABLE)
            for path in held:
                read_write.extend((path, repository.linked[path]))
    arguments: list[str] = []
    for path in sorted(set(read_only), key=lambda p: (len(p.parts), str(p))):
        flag = "--ro-bind-try" if path in vanishable else "--ro-bind"
        arguments += [flag, str(path), str(path)]
    for path in sorted(set(read_write), key=lambda p: (len(p.parts), str(p))):
        if os.path.lexists(path):
            arguments += ["--bind", str(path), str(path)]
    if any(r.protected and _within(cwd, r.canonical) for r in repositories):
        for name in _CANONICAL_HOST_DIRS:
            if os.path.isdir(home / name):
                arguments += ["--ro-bind", str(home / name), str(home / name)]
        if os.path.isdir(home / ".config/rclone"):
            arguments += ["--tmpfs", str(home / ".config/rclone")]
    return arguments


def _quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def build_argv(
    script: str,
    *,
    client_id: str,
    session_id: str,
    cwd: Path,
    roots: tuple[Path, ...] | None = None,
) -> list[str]:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ControllerError("SANDBOX_UNAVAILABLE", "bwrap is required for floor-exec")
    repositories = discover(roots if roots is not None else search_roots())
    selector = f"ancestor:{client_id}"
    writable: set[Path] = set()
    try:
        holder = resolve_holder(selector, client_id=client_id, session_id=session_id)
    except ControllerError:
        # No live client ancestor means nothing can be held: all governed paths stay read-only.
        holder = None
    if holder is not None:
        for repository in repositories:
            writable.update(
                held_worktrees(
                    repository,
                    holder,
                    client_id=client_id,
                    selector=selector,
                    session_id=session_id,
                )
            )
    return [
        bwrap,
        "--bind", "/", "/",
        "--dev-bind", "/dev", "/dev",
        *mount_arguments(repositories, writable, cwd=cwd, home=Path.home().resolve()),
        "--setenv", FLOOR_ENV_MARKER, str(FLOOR_EXEC_VERSION),
        "--chdir", str(cwd),
        "--",
        "/bin/bash", "-c", script,
    ]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="worktree-controller writer-session floor-exec")
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--report-cwd", type=Path)
    parser.add_argument("--explain", action="store_true", help="print the launch argv as JSON")
    parser.add_argument("script")
    parsed = parser.parse_args(argv)
    cwd = Path.cwd().resolve()
    script = parsed.script
    if parsed.report_cwd is not None:
        # Lets the client's own shell follow a `cd` made inside the namespace.
        script = f'{script}\n__wc_rc=$?; pwd -P >{_quote(str(parsed.report_cwd))}; exit "$__wc_rc"'
    try:
        launch = build_argv(
            script,
            client_id=parsed.client_id,
            session_id=parsed.session_id,
            cwd=cwd,
        )
    except (ControllerError, OSError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(f"REFUSED: floor-exec {code}: {exc}", file=sys.stderr)
        return 2
    if parsed.explain:
        print(json.dumps(launch))
        return 0
    os.execv(launch[0], launch)
    return 127
