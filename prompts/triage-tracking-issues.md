# Review the open upstreaming requests with me

Go through every open tracking issue of the porting-agent pipeline with me, one issue at a time. For each one that needs me, summarize it, ask me what to do, and carry out my answer. Keep a list of what we leave for later.

## 1. Gather the state

- Run `git fetch origin` and read the ledger from `origin/main` (`.state/contributions/<project>--<number>.json`), never from the local checkout. Note the ledger commit and its time.
- List the open issues: `gh issue list -R riseproject-dev/porting-agent --label upstreaming-request --state open --limit 200`.
- For each issue, read from its record: `phase`, `activity`, `pending_human_action.kind`, `revision`, `active_task`, `fork`, `upstream_pr`, `updated_at`.
- Read the latest pipeline comment on each issue that contains "Your action", plus every comment posted after it. A command or answer I already posted after the latest ask means the issue is waiting for the controller, not for me.
- Use what this pass reads for the opening table only. You and I act on issues in parallel, so never build options from it: step 3.1 reads each issue again.
- For each upstream PR, read its live state: open, merged or closed, review decision, latest comments and reviews, checks, and head SHA. Compare that head with the ledger's `upstream_pr.head_sha`.

## 2. Pick the issues that need me

An issue needs me when any of these holds:

- `activity` is `waiting_human`, whatever the pending action (`answer_question`, `answer_reviewer`, `head_ci_missing`, `clean_head_ci_missing`, `repair_budget_exhausted`, `pr_closed_unmerged`, `upstream_head_changed`, and so on).
- `handoff / awaiting_submission`, only when the riscv64 job never ran on the candidate head, or the project requires a CLA or DCO. I submit the others by hand: list them in the table as "yours to submit" and don't ask.
- `handoff / waiting_upstream_pr`: the submission package is posted and I have to open the upstream PR.
- The pipeline is in `waiting_ci_or_review`, but the upstream PR shows something only I can act on: a CLA not signed, a maintainer question nobody answered, a failing check, no activity for more than a week after I replied, or a PR merged or closed that the ledger hasn't recorded.
- A maintainer comment on the upstream PR posted after the latest ask, which the ledger has not recorded.
- The ledger disagrees with GitHub in some other way, for example a review comment of mine that was never recorded.

Leave out issues that are waiting for the controller to apply a command I already posted, issues where a task is running, and issues that are only waiting on upstream with nothing for me to do.

Before the first question, show a short table: every open issue, its state, and one line on whether it needs me.

## 3. One issue at a time

I answer the questions myself, so handle exactly one issue at a time. Ask one question, wait for my answer, carry it out, then move to the next issue.

For each issue:

1. Re-read its record and its latest comments right before presenting it; the state may have changed since step 1.
2. Write a header with the position and the plain-text issue URL, for example `**3 of 21: abseil/abseil-cpp, https://github.com/riseproject-dev/porting-agent/issues/625**`. Every link you give me is a plain URL I can copy and paste: issues, PRs, comments, runs. Never only a Markdown link text.
3. Write one paragraph covering:
   - what the contribution changes;
   - where it stands (phase, revision, pending action);
   - what went wrong, or what is being asked, with the evidence you checked yourself: logs, diffs, upstream comments.
4. Check facts before turning them into options. Read `skills/pipeline-troubleshooting/SKILL.md` first: it says what each command does in each state and lists the known causes of a failure that lie in the pipeline, not in the project.
   - Don't take the worker's question or the pipeline's options at their word. Read the code and docs on `origin/main` to check what each option really does. For example, which command widens scope, what a resume restarts, which rows apply.
   - Before recommending a resume, check what it does for this pending action. Some start a worker task even when nothing needs changing, and some start nothing.
   - Read failing CI logs, and compare with the upstream project's own CI on its default branch. Check that the CI evidence holds a riscv64 job that actually ran.
   - For a failure, look in `git log origin/main` since the failed run for a pipeline fix that already landed.
   - Check whether I have already answered on the issue, the dev PR or the upstream PR.
   - Note anything else that changed, such as a head I pushed by hand.
5. Ask with the question tool. Recommend one option, put it first, and mark it "(Recommended)".
   - Each option says exactly what you will post or run: the full comment text (for an answer to a worker question, quoted as section 4 describes) and the exact command, for example `/upstreaming resume revision=N reason="..."`, with the revision taken from the ledger.
   - The dialog may be all I see. Put any draft text, such as a reply to a maintainer, inside the question itself, never only in your message above it. Upstream posts follow the review rules in section 4.
   - Always offer **"Keep for later"**: the issue goes on the later list with a one-line note, and nothing is posted.
6. Before carrying out my answer, state exactly what you will run or post, then do it, and report the URL of each comment you posted.
7. If my answer asks for something other than the options (research, a different reply, a clarification), do that first. Then ask again. If I pick "Edit" without saying what to change, ask me for the changes.
8. If my answer calls for a pipeline change, launch a background agent on your own to make it in a worktree under `.claude/worktrees/`, following `AGENTS.md`, with a full brief: the defect, the files, the tests. Move on to the next issue while it runs. When it reports, review its diff yourself, show me the diff and the test results, and push to `main` only when I approve. Then return to the issue that needed it.

## 4. Rules for acting

- Post only what I approved, word for word. Use `--body-file` for comment bodies.
- An answer to a worker question on the tracking issue quotes what it answers, so it reads on its own:
  - Start with the worker's question, copied word for word from the pipeline comment as a Markdown quote, keeping its links: `> **Question:** ...`.
  - Then a blank line and my answer in plain text.
  - When the answer picks one of the worker's options, end with that option's text, copied word for word as a Markdown quote.
  - For example:

    ```markdown
    > **Question:** In [run 50056018258](https://github.com/riseproject-upstreaming/acora/actions/runs/50056018258) ... How should we handle these pre-existing CI failures on the fork?

    Let's go option 1.

    > Disable the 30 pre-existing bitrotted jobs in a fork-only `{debug}` commit in `.github/workflows/ci.yml` so fork CI turns green while keeping the upstream patch minimal (stripped on submission).
    ```

  - The draft I approve in the question dialog is that full comment, quotes included. The command (`/upstreaming resume ...` or `/upstreaming refresh ...`) goes in a separate comment after it.
- Never edit `.state/` or other pipeline-managed resources by hand. The exceptions are actions the pipeline explicitly asks a human to take: enabling a fork workflow, rerunning a job, signing a CLA (mine to do).
- Anything posted to an upstream repository (a PR or issue comment, a review reply, a review request, an edit of a description) goes out under my account, and I have full review control over it:
  - Draft the exact text and show it to me in full, inside the question itself, with the target URL and the kind of post (top-level comment, reply to a given review comment, and so on).
  - The options are: post as is, edit (I give the changes), or don't post. Never post a draft I haven't approved word for word in its final form. If I ask for changes, show the revised text in full and ask again before posting.
  - Never fold an upstream post into another approval. Approving a command on the tracking issue doesn't approve an upstream comment, and the reverse.
  - Every link inside an upstream post points at a public URL in the upstream or fork repository, never at this control repository's issues or ledger, unless I ask.
  - When an option would make the pipeline itself post or push upstream (for example a resume that leads a worker to reply on the upstream PR), say so in that option.
- If a call fails, report it, and don't retry blindly. For example, `gh pr edit` fails on classic Projects; use the REST API instead. Requesting reviewers needs collaborator access.
- A comment on the development PR goes out under my account too: show me its exact text and the PR URL, and post it only when I approve.
- Never write a bare `@login` on the tracking issue or the development PR: it notifies that person. Put a login in a code span unless I ask to notify them.
- Never use the U+2014 character. Never mention any AI or assistant in what you post.
- When a maintainer asks why the project needs riscv64 support, offer my usual reply as the default draft, adapted to the project: "It came about because <project> is one of the most downloaded Python packages, and I want to make sure any user can seamlessly migrate their workloads to RISC-V. Enabling it and making a binary wheel available on riscv64 helps end users in that goal. I'm happy to drop it if you don't think it's necessary."

## 5. Keep a list for later

Keep a running list of:

- every issue I answered with "Keep for later";
- every gap in the pipeline you find along the way (a state the pipeline misses, a check that is too strict or too loose, a missing feature);
- every promise made during the session, for example "draft a reply once the worker has pushed".

For each, give the plain issue URL and one line on what is needed. Mention the list's size briefly when an item is added, and remove a promise once it is kept.

## 6. At the end

When every issue has been through, show:

- A table of every issue handled: the plain URL, what was decided, and what was posted or run.
- A fresh check of the ledger: which of the commands posted this session the controller has applied, and which issues came back needing me.
- The later list, grouped into pipeline work, deeper analysis, and follow-ups. Offer to write a short, self-contained prompt for any item, to run in a separate session.

## 7. Look back

Last, look back over the session and propose changes to two files, so the next session starts from what this one learned:

- `prompts/triage-tracking-issues.md`, for how to run the triage: which issues to bring to me, what to check before asking, how I answered and what I corrected.
- `skills/pipeline-troubleshooting/SKILL.md`, for how the pipeline behaves: what blocked a contribution, how it was unblocked, what a command really does in a state. Follow the skill's own rules for maintaining it.

Show me each proposed change, with the reason for it. Make the ones I approve in one commit, following `AGENTS.md`, and push to `main` only when I approve.
