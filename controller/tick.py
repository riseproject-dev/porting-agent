# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m controller tick``: move every contribution one tick forward.

One process does everything a tick does: it reads GitHub (through the HTTP
cache, ``--http-cache``), makes the remote effects that are due, folds what
it read into the lifecycle state, and writes the state into the checkout.
Every write to GitHub goes through ``collect.write``: with ``--dry-run`` it
is logged and not sent, and no state is written.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path

import app_token
import collect
import isolation
import migrate
import state
from common import INTAKE_LABEL, load_policy, repository_root
from controller import inventory, reconcile, report, tokens
from controller.options import TickOptions

LOG = logging.getLogger("porting.controller")


def configure_logging(options: TickOptions) -> None:
    """The log of the tick on stderr, and in ``--log`` when it is named."""
    root = logging.getLogger("porting")
    for handler in list(root.handlers):
        if getattr(handler, "_porting", False):
            root.removeHandler(handler)
            handler.close()
    root.setLevel(logging.DEBUG if options.verbose else logging.INFO)
    root.propagate = False
    form = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if options.log:
        handlers.append(logging.FileHandler(options.log, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(form)
        handler._porting = True
        root.addHandler(handler)


def run(options: TickOptions) -> int:
    """One tick. Exits 0 when the tick ran, processing errors charged to one
    contribution included, and 1 when it stopped and wrote nothing."""
    with tempfile.TemporaryDirectory(prefix="porting-publications-") as scratch:
        return _run(options, Path(scratch))


def _run(options: TickOptions, scratch: Path) -> int:
    configure_logging(options)
    policy = load_policy()
    dry_run = options.dry_run or bool(policy.get("read_only", True))
    if dry_run and not options.dry_run:
        LOG.info("the policy is read-only: every write is logged and not sent")
    collect.WRITES.clear()
    collect.configure(http_cache=options.http_cache, dry_run=dry_run)
    root = Path(options.root) if options.root else repository_root()
    now = datetime.now(timezone.utc)
    # The migration job of the controller (``migrate``) runs a one-shot
    # migration of the state in a commit of its own, before this runs: the
    # state is never read while one is pending. A committed file that is not
    # valid state in the current shape stops the run before anything is
    # read from GitHub: no code reads an earlier shape.
    try:
        if migrate.pending(root, policy):
            print("state awaits a migration: run `python -m migrate` and publish its "
                  "commit first", file=sys.stderr)
            return 1
        store, snapshot = reconcile.load_snapshot(root, policy, run=state.run_from_env())
    except state.StateError as error:
        print(f"state refused: {error}", file=sys.stderr)
        return 1
    token = os.environ.get("GH_TOKEN", "")
    if not token and not options.offline:
        print("GH_TOKEN is required: the tick reads and writes GitHub with it "
              "(`export GH_TOKEN=$(gh auth token)` locally)", file=sys.stderr)
        return 1
    api = collect.Api(token)
    # The Results of the planner and worker runs, collected into
    # ``--publications`` or a scratch directory.
    directory = None
    if not options.offline:
        directory = options.publications or str(scratch / "publications")
        inventory.collect_publications(api, Path(directory), snapshot.contributions.values())
    publications = reconcile._publication_outcomes(directory)
    # The credentials of the fork organization's App leave the environment
    # before anything else runs.
    mint = tokens.fork_minter()
    try:
        provision_outcome = None if options.offline else reconcile.provisioning_pass(
            api, snapshot, policy, mint)
        effect_outcomes = {} if options.offline else reconcile.effects_pass(
            api, snapshot, policy, mint, token, now)
    except app_token.MintError as error:
        # Only the provisioning pass raises it (a failed mint of an effect
        # is an outcome of its contribution). Minted once, and never
        # replaced by another token: the run fails, the record stays where
        # it is, and the next run mints again.
        print(f"::error title=App token::minting a token of the fork organization's App "
              f"failed; the controller run fails, nothing is committed, and the workflow "
              f"token is never used in its place: {error}", file=sys.stderr)
        return 1
    # What a dry run stopped at its first write is reported, never folded.
    dry_effects = [o for o in [provision_outcome, *effect_outcomes.values()]
                   if isinstance(o, dict) and o.get("status") == "dry_run"]
    if isinstance(provision_outcome, dict) and provision_outcome.get("status") == "dry_run":
        provision_outcome = None
    effect_outcomes = {cid: o for cid, o in effect_outcomes.items()
                       if o.get("status") != "dry_run"}
    issues = [] if options.offline else collect.intake_issues(api)
    tracking = sorted(
        {record["tracking_issue"]["number"] for record in snapshot.contributions.values()}
        | {issue["number"] for issue in issues}
    )
    # A tracking issue the owner deleted answers 404 or 410 on a direct read:
    # it is read first, so no later list of the issue is asked for.
    deleted_issues: set[int] = set()
    issue_snapshots = {} if options.offline else collect.tracking_issues(
        api, snapshot.contributions.values(), issues, deleted_issues)
    comments = [] if options.offline else collect.command_comments(
        api, tracking, options.since, deleted_issues)
    source_snapshots = {} if options.offline else collect.upstream_snapshots(
        api, snapshot.contributions.values(), issues, policy, comments, snapshot.consumed)
    acceptances = {} if options.offline else collect.label_acceptances(
        api, issues, INTAKE_LABEL, policy["command_authority"]["actor_ids"])
    runs = readings = None
    if not options.offline:
        try:
            runs = collect.task_runs(api)
            readings = reconcile.task_run_readings(
                api, snapshot.contributions, runs,
                reconcile.publication_collection(directory),
                reconcile.processed_runs(directory))
        except (collect.CollectError, OSError, ValueError) as error:
            runs = readings = None
            print(f"task run recovery and launches skipped this tick: {error}", file=sys.stderr)
    try:
        output = reconcile.tick(
            api, snapshot, policy=policy, now=now,
            run_id=os.environ.get("GITHUB_RUN_ID"),
            pipeline=reconcile.pipeline_version(),
            publications=publications, issues=issues, comments=comments,
            observe=not options.offline, task_runs=runs, run_readings=readings,
            manual=options.manual, acceptances=acceptances,
            tracking_issues=issue_snapshots, deleted_issues=frozenset(deleted_issues),
            upstream_snapshots=source_snapshots, provision=provision_outcome,
            effect_outcomes=effect_outcomes,
        )
    except isolation.TickFailure as failure:
        # A pipeline failure: nothing is written, so nothing is committed.
        print(f"reconciliation stopped: {failure}", file=sys.stderr)
        for cause in failure.failures or (failure,):
            traceback.print_exception(cause, file=sys.stderr)
        return 1
    for failure in output.failures:
        # The traceback stays in the workflow log; state and the tracking
        # issue get the bounded description only.
        print(f"contribution not processed in this tick: {failure}", file=sys.stderr)
        traceback.print_exception(failure, file=sys.stderr)
    for kind, record in output.staged:
        store.stage(kind, record)
    output.report["dry_run"] = dry_run
    if dry_run:
        # Nothing is written: the report names what the tick would write.
        output.report["written"] = []
        output.report["would_write"] = store.pending_writes()
        for path in output.report["would_write"]:
            LOG.warning("DRY-RUN write %s", path)
    else:
        output.report["written"] = store.write_staged()
    if dry_effects:
        output.report["dry_run_effects"] = dry_effects
    output.report["writes"] = list(collect.WRITES)
    output.report["http_cache"] = collect.http_cache_report()
    text = report.write(output.report, options.report)
    if not options.report:
        print(text)
    report.step_summary(output.report)
    # A processing error is charged to one contribution and the tick goes
    # on, so the run succeeds. The annotation keeps a pipeline bug visible
    # on the workflow run. It goes to stdout unless the report does.
    for line in (report.processing_error_annotations(output.report)
                 + report.held_annotations(output.report)):
        print(line, file=sys.stdout if options.report else sys.stderr)
    return 0
