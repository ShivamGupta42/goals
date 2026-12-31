# Changelog

All notable changes to Goals are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `goals run --unattended` drives a goal with Claude Code sessions, under a money cap you set, until it is done, needs you or reaches a limit; `GOALS_UNATTENDED=1` applies its stricter proof rules to a run you drive yourself (#59, #83 to #90).
- Workflow skills `goals-plan`, `goals-build`, `goals-test`, `goals-review` and `goals-ship` (opens a pull request, never merges); `goals next` names the one to load (#68 to #78).
- `goals note` leaves a handoff for the next session, `goals metrics` counts how past goals went, and `goals check` shows how checks were proven (#47, #50, #69).
- `GOAL.md` shows the goal's known gaps and open questions (#63).
- `goals --version` prints the installed version.
- CI lints the shell scripts with shellcheck, and runs the tests on Python 3.11 to 3.14.

### Changed

- A newly started goal cannot pass the P2 review until it says whether it is research or a build and has a budget; a research goal also names the decision it serves, and a failing `goals assess precondition` blocks too (#92).
- A goal no longer finishes on old proof: recorded checks run again first, and a changed `goals phase verify --input` file makes the proof stale (#92).
- Repeated usage lines of one reply now count once, so a `GOALS_MAX_TOKENS` limit set earlier is reached later than before (#92).
- A session in which Goals has recorded your reply can no longer close a checkpoint with `--unverified` (#82).
- `goal-state.json` in `.goals/` is now `spec_version` 3: it no longer holds raw check output or paths of the goal's folder (#93).
- `goals-critique` is now `goals-reflect`, `goals-problem-solving` is part of `goals-plan`, and phase one runs discovery only for an open-ended or vague goal (#70, #73, #81).

### Fixed

- A guard against a reply piped into the reply hook: when Claude Code's transcript should hold your reply and does not, the question stays open and is put to you again. It does not stop an agent that resumes its own session (#94).
- A repeated check id can no longer pass a failed check, the committable export drops raw check output, and an installed copy now has the permission policies (#93).
- An open required checkpoint or unproven load-bearing assumption on an accepted phase now holds the finish, and a review that only waits on you uses up no attempt (#96).
- `goals start` accepts a folder whose only changes are untracked files, and a new session names the goal that is really in progress (#51, #53).
- A changed file that Goals may not read is reported as "cannot be read"; before, `goals check`, `next`, `verify` and others could end with a traceback.
- `goals phase verify` warns when the review will not count a check because its input is missing, unreadable or changed; `goals check` and `goals brief` show a replaced precondition, and a waiting question about skipped checks names them in `goals check`, `goals brief`, `goals checkpoint current` and the dashboard.
- A passing review no longer says "verified by executed checks" for criteria that rest only on a written reason (a manual, production or waived check): it names them.
- The question and the command of a failed precondition are shown with control characters as visible escapes.
- Host notices no longer count as your reply, the Stop gate finds a goal in another worktree, and failed reviews count across fix rounds (#55, #57, #58).

## [0.2.0] - 2026-09-26

### Added

- Discovery, a first phase that starts from your pain and waits for your yes: `/goals:discover`, `goals assess pain` and `goals assess want` (#43, #44).
- A checkpoint meant for you closes only on your own recorded reply, or with `--unverified`, which every view labels "not verified" (#44).
- A Claude Code plugin that installs its own CLI, and `goals setup` for Claude Code and Codex.
- A one-line installer (#12).
- The everyday commands `goals start`, `next`, `check`, `view` and `finish` (#1, #22).
- Portable goal files in `.goals/` (`goals export`) and in `AGENTS.md` or `CLAUDE.md` (`goals context sync`) (#3).
- Design, check and import your own goal loops with `goals loop` (#6, #24).
- Skills are found live in your agent folders: `goals skills list` and `goals skills install` (#5).
- `goals assess` records assumptions and problem breakdowns in plain language (#18).
- `goals capability check` says which tools a goal needs and which are missing (#21).
- An opt-in stop gate (`GOALS_ENFORCE=1`) with a cap on review attempts and on tokens (#34).
- A private, editable memory of how you like goals run: `goals memory` and `goals user` (#33).

### Changed

- Goals runs a phase's automated checks itself (`goals phase verify`) and ignores results that the agent sets; a load-bearing assumption needs an automated check that passed (#19).
- The dashboard shows the goal as a journey with a decision timeline, and works offline (#11, #32, #40).

### Removed

- `goals safety-check` (#3).

## [0.1.0] - 2026-06-13

### Added

- Goals with their own git worktree, file-backed state and phases: `goals create` and `goals status`.
- Phase evidence, review and acceptance with `goals phase`.
- A static progress page with `goals dashboard`.
- `goals run` prepares the next instruction for a Claude Code or Codex `/goal` loop, and `goals adapter check` checks that one is available.
- `goals validate`, `goals doctor`, `goals repair` and a report-only `goals cleanup`.
- `goals safety-check` scans a repository for secrets and local paths before publishing.
