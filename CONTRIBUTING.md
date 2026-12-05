# Contributing to Headroom

This page is for anyone who wants to change Headroom, by hand or with an AI agent. What
Headroom is: [README.md](README.md). How it is built: [docs/design.md](docs/design.md).
Running the checks and previewing with demo data:
[docs/development.md](docs/development.md).

- **Porting to macOS or Windows?** Start with the [porting guide](docs/porting.md) and
  open a [Platform port](.github/ISSUE_TEMPLATE/platform-port.md) issue.
- **Contributing as an AI agent?** Follow [AGENTS.md](AGENTS.md), which has the full
  implementer and reviewer procedures, claim comments and commit trailers.

Headroom uses Python 3.12, FastAPI and Uvicorn, managed with
[`uv`](https://docs.astral.sh/uv/). Before every push, run the
[checks](docs/development.md#checks) that CI runs. Commit `uv.lock` with any dependency
change, and keep runtime dependencies to a minimum.

## From issue to pull request

1. **Start from an issue.** Pick an unclaimed issue labelled `ready` with no open
   blockers, or open a new one. New issues start as `draft` until a maintainer approves
   them; `needs operator` marks work waiting on a maintainer's decision or access. Claim
   an issue by commenting on it; a maintainer then applies `in progress` in place of
   `ready`.
2. **Make a branch** named `issue-<n>-<slug>` from an up-to-date `main`. A separate git
   worktree keeps your main checkout clean. Branches on a fork work the same way.
3. **Stay in scope.** Implement only the issue. If, while building, you find that
   `docs/design.md`, `README.md` or a guide in `docs/` is wrong or incomplete, fix it in
   the same PR and say so in the description.
4. **Open one PR per issue**, with `Closes #<n>`, evidence for each acceptance criterion,
   the checks you ran, and anything you couldn't verify. Wait for CI to pass before asking
   for review.
5. **Reviews go on the issue.** Reviewers post a comment on the issue the PR closes, not a
   GitHub PR review, so the issue holds the whole record.
6. **A maintainer squash-merges** approved PRs. Authors never merge their own.

## Rules that always apply

- **No secrets or raw provider output.** Never commit, log, print or paste into issues or
  PRs: tokens, credentials, raw provider output (CLI stdout/stderr, HTTP bodies), account
  ids, emails, home-directory paths or full command lines. For process evidence use
  `ps -o pid,pgid,comm`. Report only normalized records, and keep test fixtures redacted.
- **Tests stay offline.** They never call real provider CLIs, real credentials or the
  network.
- **Local-only web service.** `headroom-web` binds `127.0.0.1` only. Never use
  `tailscale funnel`.
- **No deploys from branches.** Don't install or restart the `systemd --user` unit on a
  machine from a branch or worktree; a maintainer deploys from `main`.
