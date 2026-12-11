# Worktree Controller

Worktree Controller (WC) helps people and AI agents share a Git repository without losing track of
who owns each working directory, what it may change, and whether it is safe to close.

- Check repository policy and resource budgets before opening a task worktree.
- Bind each writer lease to a live process. Client hooks can check the lease before a write.
- Record who handed off a change, which commit passed integration and when a checkout can be released.
- If a task stops midway, inspect its recorded state with `recovery-guide` to find the next permitted action.

The core uses the Python standard library. Git tracks files, branches, commits and registered worktrees.

## Quick look

In the [disposable example](#try-it-in-a-disposable-repository), two requests try to write to the
same checkout. The lease holder passes and a different owner is refused. These consecutive lines
come from a run with the PyPI release used below:

```text
plan: CREATE_ALLOWED
acquire: ACQUIRED
writer-lease-acquire: WRITER_LEASE_ACQUIRED
write-guard: WRITE_ALLOWED
write-guard: BLOCK_OWNER_MISMATCH
```

## Install

To run the example with its matching [PyPI release](https://pypi.org/project/worktree-controller/),
create a virtual environment in a new directory:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install worktree-controller==1.36.5
worktree-controller --version
worktree-controller capabilities --json
```

WC requires Git and readable Linux `/proc` on Python 3.12–3.14. Core commands have zero required
third-party runtime dependencies; install `worktree-controller[native-session]==1.36.5` only when
using optional WebSocket-backed native session recovery (`websockets>=15,<16`).
On Ubuntu, if creating the environment reports that `ensurepip` is unavailable, install the
distribution's `python3.12-venv` package first (for example, `sudo apt install python3.12-venv`).

The current source version is **1.41.13**, with CLI contract **64** and storage layout **5**.
Use `capabilities --json` to inspect the contracts advertised by your installed version.

## Try it in a disposable repository

With the environment above active:

```bash
git clone https://github.com/xuanheng-tech/worktree-controller.git wc
cd wc
git checkout v1.36.5
python examples/quickstart.py --workspace "$HOME/wc-first-run"
```

The workspace path must not exist; its parent must already exist. The example creates its own
repository and isolated HOME, uses no credentials or remote, and leaves existing projects alone.
It runs a small inspection task: admit a worktree, bind a live writer, check permission, observe an
expected wrong-owner refusal, inspect recovery guidance, and formally close the unchanged task.
On success it prints `PASS`, releases the linked checkout through WC, and keeps the repository,
branch and command log. On failure it stops and preserves results for inspection.

The [getting started guide](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/getting-started.md)
explains the output and how to proceed to tasks that change files. The example also ships in the
source distribution; it requires only WC and Git, with no companion delivery tools.

To actually change a file, publish to a local bare remote, integrate and recover a paused task,
follow [your first change](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/first-change.md).
That complete example additionally uses public Git Finalizer and Snapshot Runner installations.

## Everyday tasks

| Task | Command | What it tells you or does |
| --- | --- | --- |
| Inspect a repository | `status`, `doctor` | List registered checkouts and diagnose drift or blockers. |
| Start a task | `plan`, `acquire` | Check admission, then create or reuse a checkout for the declared scope. |
| Run a writer | `worktree-session` | Bind a lease to a client session for the duration of a command. |
| Hand off a change | `handoff` | Record the reviewed commit and its delivery evidence for the next owner. |
| Integrate a handoff | `integration-enqueue`, `integration-claim`, `integration-validate` | Queue the change, prepare a candidate and bind its validation evidence. |
| Close or recover | `release`, `recovery-guide` | Check whether a checkout can be removed or find the next step for a blocked task. |

Run the subcommands with `worktree-controller`. The separate `worktree-session` and
`worktree-session-end` executables handle writer commands and session closeout.

Use `worktree-controller task list` to see live checkout tasks and `task show --task-key <task>`
for the recorded owner and next formal step. The [everyday task guide](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/daily-workflow.md)
covers simpler start, original-task checkpoint/resume, guarded no-change release and exact
Finalizer handoff.

For client developers, the [AI client integration guide](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/client-integration.md) describes the
public identity and closeout contract, with an offline example that continues the same unfinished
task from two independent client processes while preserving its files and checkpoint.
`scripts/install-controller-consumers` installs the CLI and hook shims from
`scripts/controller-consumer` alongside their shared governance marker module. Use `--dry-run` to
preview an installation or `--check` to verify it.

## Use WC in a real project

WC recognizes a repository by its `.agents/worktree-policy.toml` or the Controller's
`worktree-controller/v1/repo.json` in the Git common directory. An ordinary repository with only a
Controller lock file stays writable.
Start with read-only `status` and `doctor`; adopt existing checkouts explicitly rather than
assuming that a clean directory is unowned. Follow the
[operations guide](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/operations.md)
for task admission, writer identity, handoff, integration and safe release. It also covers
[cleanup after publication or no-change completion](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/operations.md#cleanup-after-publication-or-no-change-completion).

WC manages checkout authority and lifecycle. It does not implement your task, commit changes or
publish a branch. Real handoff and integration flows use separate delivery evidence from
[Git Finalizer](https://github.com/xuanheng-tech/git-finalizer).
Context Loader and the maintenance checker are optional. The complete integration example uses
Snapshot Runner for the explicit review receipts required by its policy; see
[optional integrations](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/reference.md#optional-integrations-and-dependencies).

When blocked, run `worktree-controller recovery-guide --repo /path/to/repo --path /path/to/checkout --json`
and follow the state-specific guidance. Preserve unfinished changes and unknown files.
At session end, use the full recorded session identity and check every allocation's result;
a successful process exit alone does not prove that all worktrees are settled.

## Documentation and help

- [Getting started](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/getting-started.md)
- [Operations and recovery](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/operations.md)
- [Technical reference](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/reference.md)
- [Architecture](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/architecture.md)
- [Exact CLI and capability contract](https://github.com/xuanheng-tech/worktree-controller/blob/main/tool_cli_contract.json)
- [Changelog](https://github.com/xuanheng-tech/worktree-controller/blob/main/CHANGELOG.md)
- [Publishing and recovery](https://github.com/xuanheng-tech/worktree-controller/blob/main/docs/publishing.md)
- [Releases](https://github.com/xuanheng-tech/worktree-controller/releases) · [PyPI](https://pypi.org/project/worktree-controller/)
- [Report a bug](https://github.com/xuanheng-tech/worktree-controller/issues) · [Contribute](https://github.com/xuanheng-tech/worktree-controller/blob/main/CONTRIBUTING.md)
- [Report a security issue](https://github.com/xuanheng-tech/worktree-controller/blob/main/SECURITY.md)

## License

Licensed under the [Apache License 2.0](https://github.com/xuanheng-tech/worktree-controller/blob/main/LICENSE).
