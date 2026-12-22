# RISE porting agent

[`riseproject-dev/porting-agent`](https://github.com/riseproject-dev/porting-agent) is the trusted control plane for AI-assisted RISC-V porting work. It helps upstream projects of any language build, test, and release for Linux `riscv64` through their own build, test, and release processes; Python wheels are one case among others.

## Repository contract

- Root Python modules own trusted control behavior; there is no package wrapper or `src/` tree.
- `.state/` is lifecycle authority. Only schema-valid state files may be published in a plain fast-forward commit on `main`.
- Authored gh-aw workflows and generated lock workflows move together.
- Pull-request validation is read-only and receives no App private key, destination token, package credential, or state-publisher environment.
- The controller mints control App tokens for the state commit, for the issue projection and the submission package, for the acknowledgement reaction on an `/upstreaming` comment, and for launching the planner and worker runs (`contents: read`, `actions: write`). Its reconcile step, trusted code of `main` with no model, also makes every remote effect on a fork itself: it creates the fork, opens the development pull request, starts or reruns CI, and writes the upstream branch, each with a destination token it mints for exactly one fork, and each by reading first, writing only what is absent, and reading back.
- The planner receives only scoped read access, returns one verified artifact Result, and cannot push or mutate upstream resources.
- The worker model receives no destination credential. It runs inside standard AWF, with no model key: the managed API proxy mints Gemini tokens from the job's OIDC token. Web research goes through MCP. Docker reproduction is not yet available inside that sandbox; the existing reproduction gate remains unchanged. The worker commits in its checkout and delivers its commits as a git bundle; a separate job of the same run, on a fresh runner after the agent job ended, mints a token for exactly that one fork (`contents: write`, plus `workflows: write` only when the commits touch workflow files), pushes the exact commits with a lease on the expected head, and checks the pushed commits afterwards. A prompt-injected worker can therefore push arbitrary content to its one fork, including the head of a live upstream pull request in upstream review; this is an accepted risk, bounded by the one-fork token the model never holds and by a forks' organization that holds no secrets fork CI can read.
- The worker reviews its own patch with fresh reviewers it launches as foreground children of its process (a review loop on the `subagent` tool of `pi-subagents`, at most 3 rounds, with read, grep, find and ls only), before it delivers the patch. Trusted code checks the shape of the loop it reports on the pushed commits, and the controller accepts no pushed head while a P0 finding is open. The dispatcher is the one locked-down agent: no shell, no file writes, no web access and no extension.
- Public status is generated at <https://riseproject-dev.github.io/porting-agent/status/> from committed state. The documentation site at <https://riseproject-dev.github.io/porting-agent/> renders `docs/`.
- The control repository is `riseproject-dev/porting-agent`; destination forks remain in `riseproject-upstreaming`.

## Local validation

```sh
uv run pytest
uv run python scripts/dependencies/sync.py
uv run python scripts/check-lifecycle.py
uv run python scripts/check-state.py
uv run ruff check .
uv run python scripts/audit_repository_settings.py --snapshot tests/fixtures/repository-settings.json
scripts/check_gh_aw.sh /path/to/pinned-gh-aw
```

`pytest` runs the tests in parallel, one worker per CPU (pytest-xdist, `-n auto` in `pyproject.toml`); `uv run pytest -n 0` runs them in one process. The final command checks that the planner and worker locks are current for the pinned gh-aw v1.5.4.

The code lives in two packages. `pipeline/` is the controller and everything it shares: the lifecycle table and its engine, the state, the reads and writes of GitHub, and `python -m pipeline tick`. `scripts/` holds the modules the planner and worker workflows run (`python -m scripts.X`) and the tools of the repository; they import `pipeline`.

Local and read-only entry points:

```sh
python scripts/check-state.py
python -m pipeline.state check-diff BASE CANDIDATE
python scripts/check-lifecycle.py
python -m pipeline.triggers audit
python -m pipeline.commands parse FILE
python -m pipeline tick --offline
python -m pipeline migrate --pending
```

A tick of the controller runs on a workstation the way the `tick` job runs it. It reads and writes GitHub with `GH_TOKEN`, and the fork organization's App credentials (`RISEPROJECT_UPSTREAMING_APP_CLIENT_ID`, `RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY`) let it make the effects on forks:

```sh
export GH_TOKEN=$(gh auth token)
uv run --locked python -m pipeline tick --dry-run \
    --http-cache ~/.cache/porting-agent/http-cache.sqlite --report /tmp/report.json -v
```

`--dry-run` logs every write and sends none, and writes no state. Without it the tick makes every write, writes the state into the checkout and commits it on the checked-out branch; `--push` also pushes that commit to `origin/main`, rebased on its tip when a commit that left `.state/` alone landed there first, and the checked-out branch follows the commit that landed. When the tip moved `.state/`, the commit is dropped, the checkout moves to the tip, and the tick fails; the next tick computes the state from `main`. The checkout moves only when its `HEAD` is the state commit and nothing in the working tree is in the way. A tick that writes races the scheduled `Controller` runs: disable `controller.yml` first.

`python -m pipeline loop --interval 1m [tick options]` runs one tick after another in the same process, each starting one interval (`30s`, `1m`, `1h`) after the start of the one before, with the options of `tick`. A tick that fails is logged and the loop goes on; Ctrl-C stops it. The loop does not pull before a tick. With `--push`, each push leaves the checkout on `main`, so a state commit another controller pushed costs one dropped tick. Without it, the state commits pile up on the checked-out branch, and since that state is not the state of `origin/main`, no tick after the first projects it or launches its tasks.

## Documentation

The documentation is published at <https://riseproject-dev.github.io/porting-agent/>.

- [Pipeline](https://riseproject-dev.github.io/porting-agent/pipeline/): requests, planning, development with its review loop, and submission
- [Operations](https://riseproject-dev.github.io/porting-agent/operations/): repository setup, workflows, recovery, and the website
- [Security Model](https://riseproject-dev.github.io/porting-agent/security/): credentials, agent isolation, state publication, and untrusted input
- [State Machine](https://riseproject-dev.github.io/porting-agent/state-machine/), its [Lifecycle Table](https://riseproject-dev.github.io/porting-agent/state-machine/table/), the [Transition Engine](https://riseproject-dev.github.io/porting-agent/state-machine/engine/), and the [Known Gaps](https://riseproject-dev.github.io/porting-agent/state-machine/known-gaps/)

## License

The control implementation is available under the [MIT License](LICENSE).
