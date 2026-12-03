"""One explicit execution contract without caller-private files or adapters."""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_retention_admission import _record, _store
from tests.test_runtime_scan import procfs as procfs
from tests.test_shadow import git
from tests.test_write_admission import ROOT
from tests.test_write_admission import task as task
from worktree_controller import resource_admission, writer_lease, writer_session
from worktree_controller.cli import main as controller_main

SESSION_ENTRYPOINT = """
import signal
# Like an interactive terminal: Ctrl-C reaches the session. A suite started as a
# background job inherits SIGINT ignored, and so would every child it launches.
signal.signal(signal.SIGINT, signal.default_int_handler)
from worktree_controller import resource_admission as resources
from worktree_controller.writer_session import run_main
real_filesystem = resources.filesystem
resources.filesystem = lambda path: dict(
    real_filesystem(path), available_bytes=10**15, available_inodes=10**12
)
resources.pressure = lambda: {
    'available_memory_bytes': 10**15, 'observed_at_ns': 1,
    'psi_avg10': {'cpu': 0.0, 'io': 0.0, 'memory': 0.0},
}
raise SystemExit(run_main())
"""


def invoke(
    path: Path,
    home: Path,
    client: str,
    command: list[str],
    *,
    wait: bool = True,
    run_id: str = "explicit-run",
    entrypoint: str = SESSION_ENTRYPOINT,
):
    launch = subprocess.run if wait else subprocess.Popen
    return launch(
        [
            sys.executable,
            "-B",
            "-c",
            entrypoint,
            "--path",
            str(path),
            "--client-id",
            client,
            "--session-id",
            "explicit-session",
            "--run-id",
            run_id,
            "--",
            *command,
        ],
        cwd=home.parent,
        env={
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        **({"timeout": 45, "check": False} if wait else {}),
    )


@pytest.mark.parametrize("client", ["terminal", "executor-a", "any.executor:17"])
def test_same_contract_checks_host_identity_and_preserves_exit_status(
    task, tmp_path, client,
):
    repo, path, allocation = task
    home = tmp_path / "empty-home"
    home.mkdir()
    child = (
        "import json,os; from pathlib import Path; "
        "from worktree_controller.writer_session import host_check; "
        "d=host_check(Path.cwd()); assert d['code']=='WRITE_ALLOWED'; "
        "c=json.loads(os.environ['CONTROLLER_WRITER_CONTEXT']); "
        "assert c['session_id']=='explicit-session' and c['run_id']=='explicit-run'; "
        "Path('mine.txt').write_text('owned change'); print(json.dumps(c)); raise SystemExit(37)"
    )
    result = invoke(path, home, client, [sys.executable, "-B", "-c", child])
    assert result.returncode == 37, result.stderr
    assert json.loads(result.stdout)["client_id"] == client
    assert (path / "mine.txt").read_bytes() == b"owned change"
    assert allocation not in _store(repo).load().writer_leases
    # Clean normal exit with no surviving descendants auto-cleans own runtime binding
    # and settles its execution resource row without parking the active worktree.
    assert _record(repo, allocation).external_bindings == ()
    assert _record(repo, allocation).lifecycle == "ACTIVE"
    rows = [row for row in resource_admission.AdmissionLedger().read()["requests"].values()
            if row["request"].get("kind") == "execution"]
    assert len(rows) == 1 and rows[0]["state"] == "RELEASED"
    assert list(home.iterdir()) == []


def test_live_background_descendant_keeps_runtime_binding_and_blocks_removal(
    task, tmp_path, capsys,
):
    repo, path, allocation = task
    home = tmp_path / "bg-home"
    home.mkdir()
    pid_file = tmp_path / "bg.pid"
    # Spawn a detached background process whose cwd stays inside the worktree, then exit 0.
    spawner = (
        "import subprocess, sys; from pathlib import Path; "
        "Path('mine.txt').write_text('owned change'); "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "start_new_session=True); "
        f"Path({str(pid_file)!r}).write_text(str(p.pid))"
    )
    result = invoke(path, home, "terminal", [sys.executable, "-B", "-c", spawner], run_id="bg-run")
    assert result.returncode == 0, result.stderr
    bg_pid = int(pid_file.read_text().strip())
    try:
        assert allocation not in _store(repo).load().writer_leases
        bindings = _record(repo, allocation).external_bindings
        assert len(bindings) == 1 and bindings[0].startswith(writer_lease.RUNTIME_BINDING_PREFIX)
        assert "bg-run" in bindings[0]
        request_id = next(
            key for key, row in resource_admission.AdmissionLedger().read()["requests"].items()
            if row["request"].get("kind") == "execution"
        )
        assert resource_admission.AdmissionLedger().read()["requests"][request_id]["state"] == "ALLOCATED"
        # While the real background descendant is alive in the worktree, binding-remove must refuse.
        record = _record(repo, allocation)
        assert controller_main([
            "binding-remove", "--repo", str(repo.repo), "--path", str(path),
            "--owner", record.owner, "--expected-record-version", str(record.record_version),
            "--binding", bindings[0], "--json",
        ]) == 2
        assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "RUNTIME_OCCUPIED"
        assert _record(repo, allocation).external_bindings == bindings
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(bg_pid, signal.SIGKILL)
    deadline = time.monotonic() + 5.0
    while Path(f"/proc/{bg_pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)

    assert controller_main([
        "admission-queue", "--repo", str(repo.repo), "--apply", "--json",
    ]) == 0
    reconciled = json.loads(capsys.readouterr().out)
    outcome = next(row for row in reconciled["decision"]["outcomes"]
                   if row["request_id"] == request_id)
    assert outcome["result"]["code"] == "EXECUTION_RESOURCES_RELEASED", reconciled
    assert not _record(repo, allocation).external_bindings, reconciled
    assert _record(repo, allocation).lifecycle != "RELEASED"
    rows = [row for row in resource_admission.AdmissionLedger().read()["requests"].values()
            if row["request"].get("kind") == "execution"]
    assert len(rows) == 1 and rows[0]["state"] == "RELEASED"
    assert list(home.iterdir()) == []


def test_uncertain_procfs_blocks_runtime_binding_removal_and_admission_reconcile(
    task, tmp_path, procfs, capsys,
):
    repo, path, allocation = task
    home = tmp_path / "uncertain-home"
    home.mkdir()
    pid_file = tmp_path / "uncertain-bg.pid"
    spawner = (
        "import subprocess, sys; from pathlib import Path; "
        "Path('mine.txt').write_text('owned change'); "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "start_new_session=True); "
        f"Path({str(pid_file)!r}).write_text(str(p.pid))"
    )
    result = invoke(path, home, "terminal", [sys.executable, "-B", "-c", spawner], run_id="unc-run")
    assert result.returncode == 0, result.stderr
    bg_pid = int(pid_file.read_text().strip())
    with contextlib.suppress(ProcessLookupError):
        os.kill(bg_pid, signal.SIGKILL)
    deadline = time.monotonic() + 5.0
    while Path(f"/proc/{bg_pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)

    bindings = _record(repo, allocation).external_bindings
    assert len(bindings) == 1
    request_id = next(
        key for key, row in resource_admission.AdmissionLedger().read()["requests"].items()
        if row["request"].get("kind") == "execution"
    )
    kept = {"mine.txt": b"owned change", "untracked.txt": b"keep this",
            "generated/cache.bin": b"\x00checkpoint"}
    for name in ("untracked.txt", "generated/cache.bin"):
        destination = path / name
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(kept[name])
    head = git(path, "rev-parse", "HEAD")

    _, _, create = procfs
    process = create()
    (process / "maps").write_text("malformed\n")
    record = _record(repo, allocation)
    assert controller_main([
        "binding-remove", "--repo", str(repo.repo), "--path", str(path),
        "--owner", record.owner, "--expected-record-version", str(record.record_version),
        "--binding", bindings[0], "--json",
    ]) == 2
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "RUNTIME_SCAN_UNCERTAIN"
    for public_cli in (False, True):
        if public_cli:
            assert controller_main([
                "admission-queue", "--repo", str(repo.repo), "--apply", "--json",
            ]) == 0
            refused = json.loads(capsys.readouterr().out)
        else:
            refused = resource_admission.reconcile(apply=True)
        outcome = next(row for row in refused["decision"]["outcomes"]
                       if row["request_id"] == request_id)
        assert outcome.get("blocker") == "RUNTIME_SCAN_UNCERTAIN", refused
        assert _record(repo, allocation).external_bindings == bindings
        assert resource_admission.AdmissionLedger().read()["requests"][request_id]["state"] == "ALLOCATED"
        assert git(path, "rev-parse", "HEAD") == head
        assert {name: (path / name).read_bytes() for name in kept} == kept
    (process / "maps").write_bytes(b"00001000-00002000 r--p 00000000 00:00 0\n")

    assert controller_main([
        "admission-queue", "--repo", str(repo.repo), "--apply", "--json",
    ]) == 0
    reconciled = json.loads(capsys.readouterr().out)
    outcome = next(row for row in reconciled["decision"]["outcomes"]
                   if row["request_id"] == request_id)
    assert outcome["result"]["code"] == "EXECUTION_RESOURCES_RELEASED", reconciled
    assert not _record(repo, allocation).external_bindings, reconciled
    assert _record(repo, allocation).lifecycle != "RELEASED"
    rows = [row for row in resource_admission.AdmissionLedger().read()["requests"].values()
            if row["request"].get("kind") == "execution"]
    assert len(rows) == 1 and rows[0]["state"] == "RELEASED"
    settled = _record(repo, allocation)
    resource_admission.reconcile(apply=True)
    assert _record(repo, allocation) == settled
    assert resource_admission.AdmissionLedger().read()["requests"][request_id] == rows[0]
    assert git(path, "rev-parse", "HEAD") == head
    assert {name: (path / name).read_bytes() for name in kept} == kept
    assert list(home.iterdir()) == []


def test_competing_lease_waits_without_execution_and_preserves_its_owner(task, tmp_path):
    repo, path, allocation = task
    lease = writer_lease.acquire_writer_lease(
        repo.repo,
        target=path,
        client_id="another-client",
        holder_pid=os.getpid(),
        session_id="another-session",
        run_id="another-run",
    )["decision"]["lease_id"]
    before = _store(repo).load().writer_leases[allocation]
    waiting = invoke(path, tmp_path, "terminal", [sys.executable, "-c", "raise SystemExit(93)"], wait=False)
    try:
        assert select.select([waiting.stderr], [], [], 10)[0]
        assert "RESOURCE_WAIT" in waiting.stderr.readline()
        assert waiting.poll() is None
        waiting.send_signal(signal.SIGINT)
        stdout, stderr = waiting.communicate(timeout=10)
        assert waiting.returncode == 130 and not stdout, stderr
    finally:
        if waiting.poll() is None:
            waiting.terminate()
            waiting.wait(timeout=10)
    after = _store(repo).load().writer_leases[allocation]
    assert after == before and after.lease_id == lease
    assert _record(repo, allocation).lifecycle == "ACTIVE"
    rows = [row for row in resource_admission.AdmissionLedger().read()["requests"].values()
            if row["request"].get("kind") == "execution"]
    assert len(rows) == 1 and rows[0]["state"] == "CANCELLED"


INTERRUPTED_REPOLL_ENTRYPOINT = """
import time
from worktree_controller import resource_admission
real_sleep, real_admit, polls = time.sleep, resource_admission.admit_execution, []
time.sleep = lambda seconds: real_sleep(min(seconds, 0.05))
def admit_then_interrupt(*args, cancel=False, **kwargs):
    # Ctrl-C arriving while the wait loop re-polls, after the first report.
    result = real_admit(*args, cancel=cancel, **kwargs)
    polls.append(cancel)
    if polls.count(False) == 2 and not cancel:
        raise KeyboardInterrupt
    return result
resource_admission.admit_execution = admit_then_interrupt
""" + SESSION_ENTRYPOINT


def test_interrupt_during_a_wait_repoll_cancels_the_waiting_request(task, tmp_path):
    repo, path, allocation = task
    writer_lease.acquire_writer_lease(
        repo.repo, target=path, client_id="another-client", holder_pid=os.getpid(),
        session_id="another-session", run_id="another-run",
    )
    result = invoke(path, tmp_path, "terminal", [sys.executable, "-c", "raise SystemExit(93)"],
                    entrypoint=INTERRUPTED_REPOLL_ENTRYPOINT)
    assert result.returncode == 130 and not result.stdout, result.stderr
    rows = [row for row in resource_admission.AdmissionLedger().read()["requests"].values()
            if row["request"].get("kind") == "execution"]
    assert len(rows) == 1 and rows[0]["state"] == "CANCELLED"


def test_failed_exec_releases_only_its_lease_without_ending_the_task(task, tmp_path):
    repo, path, allocation = task
    result = invoke(path, tmp_path, "terminal", [str(tmp_path / "missing-executable")])
    assert result.returncode == 2
    assert allocation not in _store(repo).load().writer_leases
    assert _record(repo, allocation).lifecycle == "ACTIVE"


def test_run_identity_is_required_to_check_the_same_session(task):
    repo, path, allocation = task
    identity = {
        "client_id": "terminal",
        "selector": str(os.getpid()),
        "session_id": "task-session",
        "run_id": "run-a",
    }
    assert writer_session.admission(path, **identity)["admission"] == "GRANTED"
    assert writer_session.check(path, **identity)["code"] == "WRITE_ALLOWED"
    before = _store(repo).load().writer_leases[allocation]
    assert writer_session.check(path, **(identity | {"run_id": "run-b"}))["admission"] == "REFUSED"
    assert _store(repo).load().writer_leases[allocation] == before


def test_ungoverned_terminal_command_needs_no_client_home_files(tmp_path):
    home = tmp_path / "empty-home"
    home.mkdir()
    # The M2 admission invariant refuses a target that is the client home root
    # or an ancestor of it; an ordinary session directory is admitted as before.
    session = tmp_path / "session"
    session.mkdir()
    result = invoke(session, home, "unregistered-client", [sys.executable, "-c", "print('ready')"])
    assert result.returncode == 0 and result.stdout == "ready\n"
    assert list(home.iterdir()) == []


def test_next_standalone_admission_recovers_finished_host_execution(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    first_path, second_path = tmp_path / "first", tmp_path / "second"
    first_path.mkdir()
    second_path.mkdir()
    command = [sys.executable, "-c", "raise SystemExit(0)"]
    assert invoke(first_path, home, "terminal", command).returncode == 0
    rows = resource_admission.AdmissionLedger().read()["requests"]
    first = next(iter(rows))
    assert rows[first]["state"] == "RELEASED"
    # A leftover ALLOCATED row whose bound holder process exited is settled by the next admission.
    resource_admission.host_execution(
        "admit",
        target=first_path,
        client_id="terminal",
        session_id="stale-session",
        run_id="stale-run",
        memory_bytes=resource_admission.DEFAULT_EXECUTION_MEMORY,
    )
    stale_id = next(
        key
        for key, row in resource_admission.AdmissionLedger().read()["requests"].items()
        if row["request"].get("run_id") == "stale-run"
    )
    dead_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        resource_admission.host_execution(
            "bind",
            request_id=stale_id,
            holder_pid=dead_proc.pid,
        )
    finally:
        dead_proc.kill()
        dead_proc.wait(timeout=5)
    assert invoke(second_path, home, "terminal", command, run_id="next-run").returncode == 0
    rows = resource_admission.AdmissionLedger().read()["requests"]
    assert rows[stale_id]["state"] == "RELEASED"
    assert sum(row["state"] == "ALLOCATED" for row in rows.values()) == 0


def test_next_admission_recovers_only_the_previous_managed_binding(task, tmp_path):
    repo, path, allocation = task
    home = tmp_path / "home"
    home.mkdir()
    command = [
        sys.executable,
        "-c",
        "from pathlib import Path;Path('mine.txt').write_text('change')",
    ]
    # Normal clean exit auto-cleans its own binding; simulate a killed session that left a
    # dead managed runtime binding behind so next admission recovery is exercised directly.
    pid_file = tmp_path / "stale-bg.pid"
    spawner = [
        sys.executable,
        "-c",
        (
            "import subprocess, sys; from pathlib import Path; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
            "start_new_session=True); "
            f"Path({str(pid_file)!r}).write_text(str(p.pid))"
        ),
    ]
    assert invoke(path, home, "terminal", spawner, run_id="stale-managed-run").returncode == 0
    bg_pid = int(pid_file.read_text().strip())
    assert len(_record(repo, allocation).external_bindings) == 1
    first = next(
        key
        for key, row in resource_admission.AdmissionLedger().read()["requests"].items()
        if row["request"].get("kind") == "execution"
    )
    os.kill(bg_pid, signal.SIGKILL)
    deadline = time.monotonic() + 5.0
    while Path(f"/proc/{bg_pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert invoke(path, home, "terminal", command, run_id="clean-next-run").returncode == 0
    rows = resource_admission.AdmissionLedger().read()["requests"]
    assert rows[first]["state"] == "RELEASED"
    assert len(_record(repo, allocation).external_bindings) == 0
    assert _record(repo, allocation).lifecycle == "ACTIVE"
