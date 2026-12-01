# Repository process

These rules are mandatory for every change to this repository.

- Update `docs/` in the same change as any implementation change, so the docs stay accurate to the code.
- Record every known place where the code does not yet follow the lifecycle table in `docs/state-machine/known-gaps.md`, and remove the entry in the change that fixes it.
- Keep the website free of milestones and other temporary implementation-plan details. Describe current behavior.
- Never mention AI, assistants, or tools in commit messages, and never add Co-Authored-By or session trailers.
- Never use the U+2014 character.
- Every commit adds one bullet to `SESSIONLOG.md`, in the same commit: one or two sentences on what changed and how, and nothing else.
- Fix the pipeline, never the resources it manages by hand.
- `.state/`, committed on a git branch of this repository, is the ledger of the pipeline and must remain it. This rule requires that the ledger exists; it does not fix what the ledger records.
- **CRITICAL: never fall back to the workflow `GITHUB_TOKEN` (`github.token`, `secrets.GITHUB_TOKEN`) when an App installation token fails to mint or lacks a permission.** A step that needs an App token uses that token or fails. Fix the App's permissions or installation, or make the failure visible and recoverable; never swap in the workflow token.
