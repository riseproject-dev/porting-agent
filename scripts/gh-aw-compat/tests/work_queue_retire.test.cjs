// SPDX-FileCopyrightText: 2026 The RISE Project
// SPDX-License-Identifier: MIT
// @ts-check
// The dispatcher's retirement of queued Work no dispatch may serve
// (scripts/work_queue_retire.cjs) against the exact gh-aw v1.2.2 queue
// library: every ledger write goes through its commit validation and replay.
import { describe, expect, it } from "vitest";
import { createRequire } from "node:module";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
const require = createRequire(import.meta.url);
const root = process.env.PORTING_AGENT_ROOT;
if (!root) throw new Error("PORTING_AGENT_ROOT names the porting-agent checkout");
const { decide, knownContributions, main, retire } = require(path.join(root, "scripts/work_queue_retire.cjs"));
const replay = require("./work_queue_replay.cjs");
const codec = require("./work_queue_codec.cjs");
const intents = require("./work_queue_intents.cjs");
const lib = {
  binding: require("./work_queue_binding.cjs"),
  deployment: require("./work_queue_deployment.cjs"),
  native: require("./work_queue_native.cjs"),
};

const REPOSITORY = "owner/repo";
const context = { repo: { owner: "owner", repo: "repo" } };
const REF = "1".repeat(40);

function profile(name) {
  return {
    logical_contract: crypto.createHash("sha256").update(`${name}@${REF}`).digest("hex"),
    workflow: `.github/workflows/${name}.lock.yml`,
    ref: REF,
    trust_domain: "default",
    credential_scope: "repository",
    effect_scope: REPOSITORY,
    max_claims: 1,
    share_keys: false,
  };
}

const POLICY = {
  authorization: "aw",
  mode: "weighted-priority",
  class_weights: [8, 4, 2, 1, 1],
  accounting_weights: { "": 1 },
  producers: {},
  pools: {
    default: {
      default_profile: "planner",
      profiles: { planner: profile("planner"), worker: profile("worker") },
      logical_limit: 16,
      native_limit: 16,
      allowed_repositories: [REPOSITORY],
      max_observation_age_ms: 60000,
      retry: { max_attempts: 3, backoff_ms: 30000 },
      reconciliation: { max_attempts: 5, deadline_ms: 300000 },
    },
  },
  limits: {
    ledger_bytes: 67108864,
    recovery_bytes: 16777216,
    payload_bytes: 16384,
    graph_nodes: 4096,
    predecessors: 64,
    pending_nodes: 4096,
    operations: 256,
    assignment_bytes: 49152,
    result_bytes: 4096,
    evidence_bytes: 1024,
    observation_writes: 4096,
  },
};

const administrator = { role: "administrator", principal: "1001", repository: REPOSITORY, workflow: ".github/workflows/dispatcher.lock.yml", run_id: "77", run_attempt: 1 };
const dispatcher = { ...administrator, role: "dispatcher", run_id: "78" };

function node(contribution, key) {
  return {
    graph_id: `porting:${codec.digest(key).slice(0, 32)}`,
    node_key: "task",
    pool: "default",
    priority: 3,
    fairness_key: "",
    worker_profile: "planner",
    depends_on: [],
    payload: { version: 1, task: "planning", contribution_id: contribution, dedupe_key: key },
  };
}

// An in-memory ledger whose reads and writes use the library's replay and
// commit validation, as the Git-backed store does.
function ledger() {
  let transactions = [];
  const state = () => (transactions.length ? replay.replayTransactions(transactions) : replay.newState());
  const append = (request, actor, operations, epoch) => {
    const current = state();
    const commit = { version: 3, id: replay.proposedCommitId(current, request), previous: current.tip || null, request, actor, policy_epoch: epoch, at: Date.now(), operations };
    transactions = replay.appendCommit(transactions, commit).transactions;
  };
  const genesis = { kind: "Policy", epoch: "epoch_genesis", policy: POLICY };
  append(replay.newRequest("genesis", "policy", administrator, { operations: [genesis] }), administrator, [genesis], "epoch_genesis");
  const submit = nodes => {
    const current = state();
    const at = Date.now();
    const parameters = intents.normalizeSubmitParameters({ nodes }, current.policy, at, current);
    const request = replay.newRequest(`request:${codec.digest(parameters)}`, "submit", dispatcher, parameters);
    const decision = replay.generateRequestOperations(current, request, dispatcher, at, replay.proposedCommitId(current, request));
    if (decision.operations.length) append(request, dispatcher, decision.operations, current.policy_epoch);
    return decision;
  };
  const readWorkQueueLog = async () => ({ sha: "a".repeat(40), transactions, state: state() });
  const publishWorkQueueRequest = async options => {
    const current = state();
    const decision = await options.generateOperations(current, options.request, options.actor, Date.now(), "unused");
    const operations = Array.isArray(decision) ? decision : decision.operations;
    append(options.request, options.actor, operations, current.policy_epoch);
    return { state: state() };
  };
  return { submit, state, queue: { readWorkQueueLog, publishWorkQueueRequest } };
}

const authenticate = async role => ({ ...administrator, role, authenticated: true, roles: [role] });
const core = () => {
  const messages = [];
  return { messages, info: m => messages.push(["info", m]), warning: m => messages.push(["warning", m]), setOutput: (n, v) => messages.push(["output", n, v]) };
};

function workOf(state, contribution) {
  return [...state.works.values()].find(work => work.payload.contribution_id === contribution);
}

describe("retiring queued Work", () => {
  it("cancels the available Work of a contribution that has no record", async () => {
    const queue = ledger();
    queue.submit([node("example-org--widget/6", "example-org--widget/6@g0.r2:planning"), node("example-org--widget/7", "example-org--widget/7@g0.r0:planning")]);
    const known = new Set(["example-org--widget/7"]);
    const result = await retire({ lib, context, authenticate, queue: queue.queue, known, stateAt: Date.now() + 1000 });
    const orphan = workOf(queue.state(), "example-org--widget/6");
    expect(result.cancelled).toEqual([{ work_id: orphan.work_id, reason: "contribution_removed" }]);
    expect(orphan.state).toBe("cancelled");
    expect(orphan.cancellation_reason).toBe("contribution_removed");
    expect(workOf(queue.state(), "example-org--widget/7").state).toBe("available");
    // A second run finds nothing more to do.
    expect((await retire({ lib, context, authenticate, queue: queue.queue, known, stateAt: Date.now() + 1000 })).cancelled).toEqual([]);
  });

  it("never cancels Work enqueued after the state the run read", async () => {
    const queue = ledger();
    queue.submit([node("example-org--widget/8", "example-org--widget/8@g0.r0:planning")]);
    const result = await retire({ lib, context, authenticate, queue: queue.queue, known: new Set(), stateAt: Date.now() - 60000 });
    expect(result.cancelled).toEqual([]);
    expect(workOf(queue.state(), "example-org--widget/8").state).toBe("available");
  });

  it("leaves Work that a Claim holds or a delivery waits on", () => {
    const works = new Map([
      ["w1", { work_id: "w1", state: "claimed", claim_id: "c1", barrier: "none", pool: "default", worker_profile: "planner", enqueued: 1, payload: { contribution_id: "gone/1" } }],
      ["w2", { work_id: "w2", state: "available", barrier: "pending", pool: "default", worker_profile: "planner", enqueued: 1, payload: { contribution_id: "gone/1" } }],
      ["w3", { work_id: "w3", state: "completed", barrier: "none", pool: "default", worker_profile: "planner", enqueued: 1, payload: { contribution_id: "gone/1" } }],
    ]);
    expect(decide(lib, { policy: POLICY, works }, new Set(), 10)).toEqual([]);
  });

  it("cancels obsolete Work with gh-aw's own reason", () => {
    const works = new Map([["w1", { work_id: "w1", state: "available", barrier: "none", pool: "default", worker_profile: "planner", enqueued: 1, payload: { contribution_id: "kept/1" } }]]);
    const obsolete = { ...lib, deployment: { obsoleteWork: (_state, work) => work.work_id === "w1" } };
    expect(decide(obsolete, { policy: POLICY, works }, new Set(["kept/1"]), 10)).toEqual([{ kind: "WorkCancellation", version: 1, work_id: "w1", reason: "worker_contract_obsolete" }]);
    // gh-aw's predicate is the one used: Work with no deployment is not obsolete.
    expect(decide(lib, { policy: POLICY, works }, new Set(["kept/1"]), 10)).toEqual([]);
  });

  it("reads the known contributions from the committed records", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "porting-retire-"));
    fs.mkdirSync(path.join(dir, "contributions"));
    fs.writeFileSync(path.join(dir, "contributions", "example-org--widget--7.json"), JSON.stringify({ contribution_id: "example-org--widget/7" }));
    expect([...knownContributions(dir)]).toEqual(["example-org--widget/7"]);
  });

  it("never fails the dispatcher run", async () => {
    const log = core();
    const result = await main({ lib, context, core: log, authenticate, known: new Set(), stateAt: 1, queue: { readWorkQueueLog: async () => { throw new Error("ledger unavailable"); } } });
    expect(result.failed).toBe(true);
    expect(log.messages).toContainEqual(["output", "cancelled", "failed"]);
  });
});
