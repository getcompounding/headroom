# Headroom — repository instructions

Headroom is a small self-hosted dashboard of remaining AI usage limits (Claude Code, Codex,
Antigravity). What it is and how it works: [docs/design.md](docs/design.md). How to install
and use it: [README.md](README.md) and the guides it links in `docs/`. Visual reference:
the screenshot in the README and the page specification in
[docs/design.md §6](docs/design.md#6-page-ui).

For platform seams and porting Headroom to another OS, see [docs/porting.md](docs/porting.md).

## Stack and checks

Python 3.12 + FastAPI + Uvicorn managed with `uv`; one static page in
`src/headroom/static/` with no build step. Before every push run, and CI runs:

```
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run pytest
```

Commit `uv.lock` with dependency changes. Keep runtime dependencies minimal.

## Rules that always apply

- Never commit, log, print or paste into issues/PRs: tokens, credentials, raw provider
  output (CLI stdout/stderr, HTTP bodies), account ids, emails, or home-directory paths
  and full command lines (for process evidence use `ps -o pid,pgid,comm`). Report only normalized
  records. Test fixtures are redacted.
- Tests never call real provider CLIs, real credentials or the network.
- The web service binds `127.0.0.1` only. Never use `tailscale funnel`.
- Do not install or restart the `systemd --user` units on a machine from a branch or
  worktree; a maintainer deploys from `main`.
- Issues and PRs are the record of intent and work; `docs/design.md`, `README.md` and
  the user guides in `docs/` describe the current system. Fix spec gaps found while building in the same PR and call
  them out.

## Workflow

- Labels: `draft` (not workable), `ready`, `in progress`, `needs operator`. A contributor
  claims an issue by commenting on it; a maintainer then replaces `ready` with
  `in progress`. When blocked on a maintainer's decision or access, say what is needed in
  a comment on the issue; a maintainer applies `needs operator`.
- Branch per issue, named `issue-<n>-<slug>`, from an up-to-date `main`. A separate git
  worktree per branch is recommended so parallel work and the main checkout stay clean,
  for example `git worktree add <path> -b issue-<n>-<slug> origin/main` with any path
  outside the checkout. Fork-based contributions work the same way.
- One PR per issue, closing it (`Closes #n`). PRs are squash-merged by a maintainer,
  never by their author.
- Commit messages from agents end with a trailer `Agent: <harness>/<model>`. When a
  maintainer squash-merges, the squash commit message keeps those trailers and adds a
  `Co-Authored-By: <agent name> <agent's noreply address>` line for each agent that
  authored commits in the PR.
- Reviews are posted as a comment **on the issue the PR closes**, not as a GitHub PR
  review, so the issue holds the whole record.

## Implementer procedure

Take one `ready` issue that is unclaimed and has no open blockers. Claim it with a comment
naming your harness and model (a maintainer applies `in progress`; with triage access,
replace `ready` with `in progress` yourself). Work on your own
branch, ideally in its own worktree. Implement only the issue: raise ambiguity on the
issue rather than widen scope, and preserve unrelated work. Fix a specification gap found
while building in the same PR, and call it out.

Open a PR that closes the issue, with evidence for each acceptance criterion (numbered as
in the issue) and the checks you ran, and anything you could not verify. Confirm CI is
green (`gh pr checks <n> --watch`) before requesting review. Commits carry an
`Agent: <harness>/<model>` trailer. Fix review findings while your session lives;
otherwise a new implementer takes over. Never merge your own PR. Stop at handoff.

## Reviewer procedure

Review one target against its intent: a PR against its issue and linked documents, or a
document or plan you were asked to review, in a fresh session independent of the author's.
A different model is optional. Confirm the exact target version (PR head SHA) and that the
required sources exist; missing inputs mean an incomplete review, not a clean one.

Check actual behavior, not only the diff or the stated intent: check out the PR head in a
separate worktree, run the checks, and verify each acceptance criterion. Scrutinize
consequential conclusions and suggested replacement wording too. Mark each finding
**must fix** or **suggestion**, with location, evidence, consequence and the smallest
useful correction. Do not force findings.

Start the review body with exactly one line, `Verdict: no must-fix findings` or
`Verdict: N must-fix findings`, then a completeness line: `Completeness: complete`, or
`Completeness: incomplete — <what wasn't checked>`. Then the reviewed head SHA, findings,
sources consulted, known inherited context and checks not performed.

Record the review as a comment on the issue the PR closes,
`gh issue comment <issue> --body-file <file>`, naming the PR number in the body, and
never push to the PR you review; on re-review, confirm each earlier finding against the
new head. Do not expand the task. Stop.
