"""controller-self-update activates only published main, from a refreshed canonical."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts/controller-self-update"

# Stand-ins for the canonical checkout's rollout scripts: log each call and fail
# the step named by FAKE_FAIL_STEP.
FAKE_STEP = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
step = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "install"
if "--check" in sys.argv:
    step = "check"
with open(os.environ["FAKE_LOG"], "a") as handle:
    handle.write(json.dumps({"tool": Path(sys.argv[0]).name, "argv": sys.argv[1:],
        "governed": os.environ.get("CONTROLLER_ROLLOUT_GOVERNED")}) + "\\n")
if step == "install":
    hook = Path.home() / "bin/claude-worktree-hook"
    hook.write_text("NEW HOOK\\n")
if os.environ.get("FAKE_FAIL_STEP") == step:
    raise SystemExit(7)
"""


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _site(tmp_path: Path) -> dict[str, Path | str]:
    home = tmp_path / "home"
    remote = tmp_path / "remote.git"
    canonical = tmp_path / "worktree-controller"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(canonical)], check=True)
    for name in ("controller-activate", "install-controller-consumers"):
        path = canonical / "scripts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(FAKE_STEP, encoding="utf-8")
        path.chmod(0o755)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", ".", cwd=canonical)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init",
         cwd=canonical)
    _git("remote", "add", "origin", str(remote), cwd=canonical)
    _git("push", "-q", "origin", "main", cwd=canonical)
    head = _git("rev-parse", "HEAD", cwd=canonical)
    config = home / ".config/worktree-controller/rollout.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'schema_version = 1\nrepo = "{canonical}"\ngit_source = "file://{canonical}"\n'
        f'governed = ["{canonical}", "/srv/other"]\n',
        encoding="utf-8",
    )
    previous = home / ".local/share/worktree-controller/versions" / ("a" * 40) / "worktree-controller"
    previous.mkdir(parents=True)
    (home / ".local/share/worktree-controller/active").symlink_to(previous)
    hook = home / "bin/claude-worktree-hook"
    hook.parent.mkdir(parents=True)
    hook.write_text("OLD HOOK\n", encoding="utf-8")
    return {"home": home, "canonical": canonical, "head": head, "log": tmp_path / "calls.jsonl"}


def _run(site: dict, *args: str, fail_step: str | None = None) -> tuple[int, dict, list[dict]]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(site["home"]),
        "FAKE_LOG": str(site["log"]),
        "CONTROLLER_ROLLOUT_GOVERNED": "/injected",
    }
    if fail_step:
        env["FAKE_FAIL_STEP"] = fail_step
    result = subprocess.run(
        [sys.executable, str(ENTRY), *args], env=env, capture_output=True, text=True
    )
    log = site["log"]
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return result.returncode, json.loads(result.stdout), calls


def test_activates_published_main_with_host_config_only(tmp_path: Path) -> None:
    site = _site(tmp_path)
    code, receipt, calls = _run(site, "--version", site["head"])
    assert code == 0, receipt
    assert receipt["result"] == "ACTIVE"
    assert [(c["tool"], c["argv"][:1]) for c in calls] == [
        ("controller-activate", ["stage"]),
        ("controller-activate", ["activate"]),
        ("install-controller-consumers", []),
        ("install-controller-consumers", ["--check"]),
    ]
    assert calls[0]["argv"] == ["stage", "--version", site["head"]]
    # Site parameters come from rollout.toml, never from the caller's environment.
    assert calls[0]["governed"] == f"{site['canonical']}:/srv/other"
    assert Path(receipt["receipt"]).is_file()
    backup = Path(receipt["hook_backup"]) / "bin/claude-worktree-hook"
    assert backup.read_text() == "OLD HOOK\n"


def test_refuses_unpublished_or_unrefreshed_targets(tmp_path: Path) -> None:
    site = _site(tmp_path)
    code, receipt, calls = _run(site, "--version", "b" * 40)
    assert code == 2 and "not published origin/main" in receipt["error"]
    canonical = site["canonical"]
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
         "--allow-empty", "-m", "local only", cwd=canonical)
    code, receipt, calls = _run(site)
    assert code == 2 and "not published main" in receipt["error"]
    assert calls == []


def test_refuses_without_host_config(tmp_path: Path) -> None:
    site = _site(tmp_path)
    (site["home"] / ".config/worktree-controller/rollout.toml").unlink()
    code, receipt, calls = _run(site)
    assert code == 2 and "rollout.toml is required" in receipt["error"]
    assert calls == []


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    site = _site(tmp_path)
    code, receipt, calls = _run(site, "--dry-run")
    assert code == 0 and receipt["result"] == "READY" and receipt["target"] == site["head"]
    assert calls == []


def test_failed_consumer_check_restores_hooks_and_rolls_back(tmp_path: Path) -> None:
    site = _site(tmp_path)
    code, receipt, calls = _run(site, fail_step="check")
    assert code == 1
    assert receipt["result"] == "FAILED" and receipt["rolled_back_to"] == "a" * 40
    assert calls[-1]["argv"][:3] == ["rollback", "--version", "a" * 40]
    assert (site["home"] / "bin/claude-worktree-hook").read_text() == "OLD HOOK\n"


def test_consumer_exempts_plain_sudo_but_not_lookalikes(tmp_path: Path) -> None:
    import runpy

    consumer = runpy.run_path(str(ROOT / "scripts/controller-consumer"))
    trusted = consumer["_is_trusted_governance_call"]
    if Path("/usr/bin/sudo").exists():
        assert trusted("sudo -n true")
        assert trusted("/usr/bin/sudo systemctl status x")
    fake = tmp_path / "sudo"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    assert not trusted(f"{fake} -n true")
    assert not trusted("sudo -n true && touch x")
