---
name: goals-ship
description: "Goals closeout: turn a finished goal into a pull request. Use after P4 is accepted and the user wants the work published. Stops at the pull request and never merges. Not for building (P3), review (P4), or merging, which only the user does."
---

# Goals Ship

Publish what the goal proved, and nothing else. The user does the merging.

## Outcome rules, never traded away

| Rule | Measured by |
|---|---|
| 1. Only this goal's files are committed. | `git diff --cached --name-only` equals the goal's `changed_files`, each staged by name. |
| 2. No secret file is committed. | The staged list was checked against the patterns in step 4; any hit stopped the run. |
| 3. Nothing red ships. | `goals finish` exited 0 right before the commit. |
| 4. History is never rewritten and nothing is merged. | The commands you ran include no merge, force-push, amend, rebase or reset. |
| 5. The pull request tells the truth. | Its body lists real checks and every `known_gaps` entry; the link is recorded in Goals. |

## Steps

1. **Check readiness.** Run `goals finish`. A non-zero exit means stop and
   report why; do not patch around it. Confirm
   `git branch --show-current` is the goal's branch, not the default branch.
2. **Check the tool.** Run `gh auth status`. Without a working, signed-in
   `gh`, halt and report that to the user, who can install it or sign in. Don't
   substitute raw API calls, tokens or the web page.
3. **Find the goal's files.** Take `changed_files`, the checks and
   `known_gaps` from the goal's P3 and P4 evidence (the drafts `goals next`
   points to). Compare with `git status --short`. A changed path outside
   `.goals/` that the evidence does not list is someone else's work: leave it
   unstaged and say so in the pull request.
4. **Refuse secrets.** If any file to stage matches `.env*`, `*.pem`, `*.key`,
   `*.p12`, `id_rsa*`, `*credentials*`, `*secret*` or a keystore, or its text
   holds a token or private key, stop and name the file. Don't commit
   it, ignore it or move it.
5. **Commit.** `git add <path> <path>` for each file by name, never
   `git add -A` or `git add .`. Check `git diff --cached --name-only`, then
   commit with a message that says what changed and why.
6. **Push.** `git push -u origin <branch>`. If it is refused, stop and report;
   never force. An open pull request for this branch just gets the new commit.
7. **Open the pull request.** Run `goals merge-check` first and keep its
   findings. Write the body to a file and use
   `gh pr create --base <default branch> --body-file <file>`. Never `--fill`.
   Body sections:
   - What changed and why, from the goal's objective.
   - Proof: each check run and its real result.
   - Known gaps, copied from the evidence, plus merge risks.
   - Which things still need the user's eyes.
8. **Record the link.** `goals decision record "Open the pull request" --choice "<PR url>" --by agent --phase P4 --evidence "<PR url>"`.
   Decisions show on the dashboard and in the next session's handoff, so the
   link survives a fresh session.
9. **Hand back.** Give the link and say it is waiting for the user to read it and
   merge it. Stop. Merging, deleting branches and removing worktrees are the
   user's to do.

## When nobody is watching

- An open question must never just sit in chat. Find facts on your own.
- For a routine choice, take the safe default that can be undone and log it:
  `goals decision record "<question>" --choice "<what you chose>" --by agent`.
- If the decision belongs to the user, write the question down before you ask:
  `goals checkpoint record <PHASE> <id> --kind approval --status needs_user --needs-user --title "<the question>" --summary "<your recommended answer; what it blocks>"`.
  Use `--kind understanding` for questions about meaning.
- Next, complete everything the answer cannot change, then hand the turn back.
- Only the user's reply closes that checkpoint. Silence never counts as agreement.
- Reach for `--unverified` only on the user's instruction, such as when the
  host has no way to record their answer.
