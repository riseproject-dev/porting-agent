---
title: Website
parent: Operations
nav_order: 5
permalink: /operations/website/
---

# Website
{: .no_toc }

`website.yml` builds and deploys the public documentation, status page, and same-repository pull-request previews.

## Build and generated pages

The site is built from `docs/` with Just the Docs. `scripts/generate_doc.py` generates the status page from committed `.state/` and history. Builds run for relevant pushes to `main`, documentation pull requests, and manual dispatch.

`python -m scripts.generate_state_machine_doc` generates state-machine reference pages and schema fields derived from the lifecycle table. Run it with `--check` to detect stale generated files. `engine.md` and `known-gaps.md` remain hand-written.

## Pull-request previews

Open pull requests from repository branches that change `docs/` receive a preview at `/porting-agent/pr/<number>/`; a comment links to it. One deployment contains the main site and all open previews. Fork pull requests receive no preview.

## Preview safety

Previews run under `pull_request_target` in the trusted base context. The workflow executes only trusted `main` scripts, extracts the pull request's `docs/` tree as data without symlinks, and renders it in Jekyll safe mode without a token.

## Actions policy

The `website-pull-request-target` repository policy allows only `website.yml`, its `pull_request_target`, `push`, and `workflow_dispatch` events, and trusted repository roles plus the control App and bot. The deploy job additionally requires a branch of this repository. An administrator manages the policy with `scripts/website_actions_policy.sh`; `DRY_RUN=1` prints its request.

## Deployment and retries

Deploy has only Pages and read permissions; preview comments have only pull-request write permission. Neither has a model or destination-App credential.

Before deployment, `scripts/pages_artifact.py await` confirms the exact `github-pages` artifact visible to the same Results service used by `actions/deploy-pages`. Empty listings receive bounded retries; duplicate or mismatched artifacts fail immediately. Deployment retries up to three times after bounded waits, then fails explicitly.

## Contributing

Edit Markdown under [`docs/`](https://github.com/riseproject-dev/porting-agent/tree/main/docs) on a repository branch and use the preview. Pages need unique titles, correct navigation metadata, relative-url links, and descriptions of current behavior only.
