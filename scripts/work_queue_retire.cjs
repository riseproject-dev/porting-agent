// SPDX-FileCopyrightText: 2026 The RISE Project
// SPDX-License-Identifier: MIT
"use strict";
// Cancel the queued Work that no dispatch may serve any more.
//
// A dispatch request asks the queue for the next available Work of the pool,
// whatever contribution it belongs to. Two kinds of available Work would
// take a Claim and a run, or stay in the queue forever, for no record:
//
// * Work of a contribution that has no record in the committed state (the
//   record was removed by its owner): a dispatch claims it ahead of the
//   tasks the controller requested, and its run is charged to nobody while
//   the requested task is left unclaimed and charged a lost dispatch.
//   Such Work is cancelled (`contribution_removed`) when it was enqueued
//   before the state commit this run read, so Work a later dispatcher run
//   submitted for a record this run cannot see yet is never touched.
// * Work admitted under a worker contract that a later compilation of its
//   worker workflow replaced (`obsoleteWork` of gh-aw: available, unpinned,
//   with no delivery barrier, and incompatible with the active deployment):
//   no dispatch can serve it again. gh-aw cancels it only in a maintenance
//   run this repository does not have, so it is cancelled here with gh-aw's
//   own reason (`worker_contract_obsolete`, version 1), which its replay
//   checks; the controller then allocates a fresh graph for its task.
//
// The dispatcher runs this module before it stages any Work, authenticated
// as this workflow run with the administrator role, like the Policy
// reinstall. A failure never fails the run: the Work stays queued, and the
// next dispatcher run tries again. Every queue function comes from the gh-aw
// actions directory of the run (`actionsDir`).

const childProcess = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

function library(actionsDir) {
  const load = name => require(path.join(actionsDir, name));
  return {
    binding: load("work_queue_binding.cjs"),
    deployment: load("work_queue_deployment.cjs"),
    native: load("work_queue_native.cjs"),
  };
}

function values(works) {
  if (!works) return [];
  return typeof works.values === "function" ? [...works.values()] : Object.values(works);
}

function lookup(works, id) {
  if (!works) return undefined;
  if (typeof works.get === "function") return works.get(id);
  return Object.hasOwn(works, id) ? works[id] : undefined;
}

// Available Work that no Claim holds and that no delivery waits on.
function idle(work) {
  return work && work.state === "available" && !work.claim_id && (work.barrier === undefined || work.barrier === "none");
}

/**
 * The cancellations due in `projection`: `known` is the set of contribution
 * ids that have a record in the committed state the run read, committed at
 * `stateAt` (milliseconds).
 */
function decide(lib, projection, known, stateAt) {
  const operations = [];
  for (const work of values(projection.works).sort((a, b) => (a.work_id < b.work_id ? -1 : a.work_id > b.work_id ? 1 : 0))) {
    if (!idle(work)) continue;
    if (lib.deployment.obsoleteWork(projection, work)) {
      operations.push({ kind: "WorkCancellation", version: 1, work_id: work.work_id, reason: "worker_contract_obsolete" });
      continue;
    }
    const contribution = work.payload && work.payload.contribution_id;
    if (typeof contribution === "string" && !known.has(contribution) && Number.isSafeInteger(work.enqueued) && Number.isSafeInteger(stateAt) && work.enqueued < stateAt) {
      operations.push({ kind: "WorkCancellation", work_id: work.work_id, reason: "contribution_removed" });
    }
  }
  const limit = (projection.policy && projection.policy.limits && projection.policy.limits.operations) || 256;
  return operations.slice(0, Math.min(256, limit));
}

/** The contribution ids of the records under `stateDir`. */
function knownContributions(stateDir) {
  const known = new Set();
  const dir = path.join(stateDir, "contributions");
  for (const name of fs.readdirSync(dir)) {
    if (!name.endsWith(".json")) continue;
    const file = path.join(dir, name);
    if (fs.lstatSync(file).isSymbolicLink()) throw new Error(`${file} is a link`);
    const record = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!record || typeof record.contribution_id !== "string") throw new Error(`${file} names no contribution`);
    known.add(record.contribution_id);
  }
  return known;
}

/** The commit time of the checkout at `root`, in milliseconds. */
function committedAt(root) {
  const seconds = Number(childProcess.execFileSync("git", ["-C", root, "log", "-1", "--format=%ct"], { encoding: "utf8" }).trim());
  if (!Number.isSafeInteger(seconds) || seconds <= 0) throw new Error("the checkout has no commit time");
  return seconds * 1000;
}

async function retire(options) {
  const lib = options.lib || library(options.actionsDir);
  const queue = { githubClient: options.github, context: options.context, core: options.core, policyProposal: undefined, ...(options.queue || {}) };
  const latest = await lib.binding.loadQueue(queue);
  const projection = latest.projection;
  if (!projection.policy || projection.policy.authorization !== "aw") return { cancelled: [] };
  const operations = decide(lib, projection, options.known, options.stateAt);
  if (!operations.length) return { cancelled: [] };
  const authenticate = options.authenticate || (role => lib.native.authenticatePublisher({ githubClient: options.github, context: options.context, role }));
  const administrator = await authenticate("administrator");
  await lib.binding.publishOperations(queue, administrator, ["retire-work", projection.tip, operations], "cancel_work", operations, state => {
    // Refuse before writing when a Work changed since it was read.
    for (const operation of operations) {
      if (!idle(lookup(state.works, operation.work_id))) throw new Error(`work_queue_retire_stale: ${operation.work_id}`);
    }
  });
  const after = await lib.binding.loadQueue(queue);
  const missed = operations.filter(operation => (lookup(after.projection.works, operation.work_id) || {}).state !== "cancelled");
  if (missed.length) throw new Error("work_queue_retire_not_durable");
  return { cancelled: operations.map(({ work_id, reason }) => ({ work_id, reason })) };
}

// The dispatcher step. A failure never fails the run.
async function main(options) {
  const core = options.core;
  try {
    const root = options.root || process.env.GITHUB_WORKSPACE;
    const known = options.known || knownContributions(path.join(root, ".state"));
    const stateAt = options.stateAt ?? committedAt(root);
    const result = await retire({ ...options, known, stateAt });
    for (const entry of result.cancelled) {
      const work = entry.work_id;
      core.info(entry.reason === "contribution_removed" ? `Cancelled Work ${work}: its contribution has no record.` : `Cancelled Work ${work}: its worker contract was replaced, so no dispatch can serve it.`);
    }
    if (!result.cancelled.length) core.info("No queued Work to retire.");
    core.setOutput("cancelled", String(result.cancelled.length));
    return result;
  } catch (error) {
    core.warning(`Retiring queued Work failed: ${error && error.message ? error.message : error}`);
    core.setOutput("cancelled", "failed");
    return { cancelled: [], failed: true };
  }
}

module.exports = { committedAt, decide, knownContributions, main, retire };
