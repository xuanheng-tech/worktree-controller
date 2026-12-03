"""Worktree Controller governance marker shared with the standalone consumer hooks."""

from pathlib import Path


def entry_present(path: Path) -> bool:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def has_governance_marker(root: Path, common: Path) -> bool:
    """A checkout policy or an adopted common directory establishes governance."""
    policy = Path(".agents/worktree-policy.toml")
    return (
        entry_present(root / policy)
        or entry_present(common / "worktree-controller/v1/repo.json")
        # A linked branch may predate the policy tracked by the canonical checkout.
        or (common.name == ".git" and common.parent != root and entry_present(common.parent / policy))
    )
