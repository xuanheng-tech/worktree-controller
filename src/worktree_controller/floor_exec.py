"""Run one agent shell command under the kernel write floor.

Consumer hooks no longer infer a command's side effects from its text. They hand
the unchanged command to ``writer-session floor-exec``, which runs it in a bwrap
mount namespace where every Controller-governed checkout is read-only except the
linked worktrees this exact session holds a writer lease for. Reads always work;
a write the session is not entitled to fails in the kernel with EROFS.

Mount floor (host rootfs otherwise unchanged):

- protected canonical checkout, its Git common directory and every linked
  worktree: read-only;
- Git object store, remote-tracking refs and ``FETCH_HEAD``: writable for fetch and push;
- release tags: created through a private Git tag transaction on the named repository;
- linked worktrees held by this session (re-confirmed by ``check``): writable,
  together with their own Git admin directory and the repository's branch refs;
- when the command starts inside a protected canonical checkout, the trusted
  host tool directories are read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .git_backend import git_environment
from .governance_marker import has_governance_marker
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


def default_worktree_root(path: Path | None = None) -> Path:
    """Host-declared base directory for new linked worktrees (defaults to ~/worktrees)."""
    source = path or config_path()
    try:
        data = tomllib.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Path.home() / "worktrees"
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ControllerError("FLOOR_CONFIG_INVALID", f"{source}: {exc}") from exc
    raw = data.get("default_worktree_root")
    if raw is None:
        return Path.home() / "worktrees"
    if not isinstance(raw, str) or not raw.strip() or not Path(os.path.expanduser(raw)).is_absolute():
        raise ControllerError(
            "FLOOR_CONFIG_INVALID",
            f"{source}: default_worktree_root must be an absolute path",
        )
    return Path(os.path.expanduser(raw)).resolve(strict=False)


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
            if not has_governance_marker(child, common):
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
    return arguments


def _quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def build_argv(
    script: str,
    *,
    client_id: str,
    session_id: str,
    cwd: Path,
    repositories: list[GovernedRepository],
    release_tag: bool = False,
) -> list[str]:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ControllerError("SANDBOX_UNAVAILABLE", "bwrap is required for floor-exec")
    selector = f"ancestor:{client_id}"
    writable: set[Path] = set()
    try:
        holder = resolve_holder(selector, client_id=client_id, session_id=session_id)
    except ControllerError:
        # No live client ancestor means nothing can be held: all governed paths stay read-only.
        holder = None
    if holder is not None and not release_tag:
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


@dataclass(frozen=True)
class ReleaseTag:
    checkout: Path
    common: Path
    name: str
    revision: str
    messages: tuple[str, ...]


def _release_tag(script: str, cwd: Path, repositories: list[GovernedRepository]) -> ReleaseTag | None:
    # Only literal annotated version-tag creates use the private transaction. The
    # ordinary shell still handles other Git syntax with the usual read-only refs.
    if not script.lstrip().startswith(("git ", "/usr/bin/git ")):
        return None
    unquoted = re.sub(r"'[^']*'|\"[^\"\\$`]*\"", "x", script)
    if any(ch in unquoted for ch in "\\$`\n;&|<>(){}*?[]#~'\""):
        return None
    try:
        words = shlex.split(script)
    except ValueError:
        return None
    if not words or words.pop(0) not in {"git", "/usr/bin/git"}:
        return None
    checkout = cwd
    if words[:1] == ["-C"] and len(words) >= 2:
        checkout = (cwd / words[1]).resolve()
        del words[:2]
    if words[:1] != ["tag"]:
        return None
    annotated = False
    names, messages = [], []
    args = iter(words[1:])
    for word in args:
        if word in {"-a", "--annotate"}:
            annotated = True
        elif word in {"-m", "--message"}:
            message = next(args, None)
            if message is None:
                return None
            messages.append(message)
        else:
            names.append(word)
    if not annotated or len(names) not in (1, 2) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", names[0]):
        return None
    revision = names[1] if len(names) == 2 else "HEAD"
    if revision != "HEAD" and not re.fullmatch(r"[0-9a-fA-F]{4,40}", revision):
        return None
    for repo in repositories:
        if checkout == repo.canonical or checkout in repo.linked:
            return ReleaseTag(checkout, repo.common_dir, names[0], revision, tuple(messages))
    return None


def _create_release_tag(request: ReleaseTag, launch: list[str]) -> int:
    """Git creates the annotation under the floor. Publish only a new tag by CAS."""
    floor = launch[:launch.index("--")]
    git_env = git_environment()
    git = ["/usr/bin/git", "--no-replace-objects", "-C", str(request.checkout)]

    def read_git(*args: str) -> str:
        return subprocess.check_output([*floor, "--", *git, *args], env=git_env, text=True).removesuffix("\n")

    commit = read_git("rev-parse", "--verify", "--end-of-options", f"{request.revision}^{{commit}}")
    real_tags = request.common / "refs/tags"
    if real_tags.resolve() != real_tags or not real_tags.is_dir():
        raise ControllerError("INVALID_TAG_DIRECTORY", "release tag directory is not a real Git directory")
    with tempfile.TemporaryDirectory(prefix="wc-release-tag-") as directory:
        admin = Path(directory)
        tags = admin / "tags"
        tags.mkdir()
        # A private Git administrative directory lets the configured editor write
        # TAG_EDITMSG. The repository's objects, config and hooks are still used.
        (admin / "commondir").write_text(str(request.common) + "\n")
        (admin / "HEAD").write_text(commit + "\n")
        # Object preparation has private refs. Real reference hooks run at the final CAS.
        private_hooks = admin / "private-hooks"
        private_hooks.mkdir()
        options = [arg for msg in request.messages for arg in ("-m", msg)]
        private_git = [
            *floor, "--bind", str(tags), str(real_tags),
            "--setenv", "GIT_DIR", str(admin), "--setenv", "GIT_COMMON_DIR", str(request.common),
            "--setenv", "GIT_WORK_TREE", str(request.checkout), "--", *git,
            "-c", f"core.hooksPath={private_hooks}",
        ]
        result = subprocess.run(
            [*private_git, "tag", "-a", *options, "--", request.name, commit], env=git_env, check=False
        )
        if result.returncode:
            return result.returncode
        oid = subprocess.check_output(
            [*private_git, "rev-parse", "--verify", f"refs/tags/{request.name}^{{tag}}"],
            env=git_env, text=True,
        ).strip()
        if not re.fullmatch(r"[0-9a-f]{40}", oid) or read_git("rev-parse", f"{oid}^{{commit}}") != commit:
            raise ControllerError("INVALID_RELEASE_TAG", "annotation does not identify the requested commit")
        # The final Git process can lock the new ref in its one destination. Its
        # reference-transaction hook receives Git's original stdin, phase and exit
        # semantics, inside the normal read-only tag mount. No shell has the grant.
        hook_path = read_git("rev-parse", "--path-format=absolute", "--git-path", "hooks/reference-transaction")
        with tempfile.TemporaryDirectory(prefix="wc-tag-hooks-") as hooks:
            forward = Path(hooks) / "reference-transaction"
            hook = shlex.quote(hook_path)
            tags_arg = shlex.quote(str(real_tags))
            forward.write_text(
                f"#!/bin/sh\nif [ ! -x {hook} ]; then exit 0; fi\n"
                f"unset GIT_CONFIG_PARAMETERS\n"
                f"exec {shlex.quote(floor[0])} --bind / / --ro-bind {tags_arg} {tags_arg} "
                f"-- {hook} \"$@\"\n"
            )
            forward.chmod(0o700)
            return subprocess.run([
                *floor, "--bind", str(real_tags), str(real_tags), "--ro-bind", hooks, hooks,
                "--", *git, "-c", f"core.hooksPath={hooks}", "update-ref", "--no-deref",
                f"refs/tags/{request.name}", oid, "0" * 40,
            ], env=git_env, check=False).returncode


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
        repositories = discover(search_roots())
        tag = _release_tag(parsed.script, cwd, repositories)
        protected_cwd = any(r.protected and _within(cwd, r.canonical) for r in repositories)
        launch = build_argv(
            script,
            client_id=parsed.client_id,
            session_id=parsed.session_id,
            cwd=tag.checkout if tag and not protected_cwd else cwd,
            repositories=repositories,
            release_tag=tag is not None,
        )
        if tag is not None and not parsed.explain:
            return _create_release_tag(tag, launch)
    except (ControllerError, OSError, subprocess.CalledProcessError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(f"REFUSED: floor-exec {code}: {exc}", file=sys.stderr)
        return 2
    if parsed.explain:
        print(json.dumps(launch))
        return 0
    os.execv(launch[0], launch)
    return 127
