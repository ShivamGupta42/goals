# Unattended runs

`goals run --unattended` lets Claude Code work through a goal while you are away. It
starts one Claude Code session after another on the goal, with nobody watching. It
stops when the goal is done, when the goal needs you, or when it reaches a limit you
set. Plain code decides when to stop, not the model.

It spends real money from the Claude account or API key the sessions use, up to the cap
you set, and a session can go past its budget by up to one model turn's cost (see
[Limits](#limits)). It is
not a sandbox: read [How far to trust it](#how-far-to-trust-it) before your first run.

This page is for the person who starts the run. How it is built is in
[The runner seam and the test bench](architecture/runner-and-bench.md).

## Words used on this page

| Word | Meaning |
|---|---|
| run | One unattended job on one goal, under one set of limits. It has a run id. |
| step | One Claude Code session inside a run. |
| money cap | The most the whole run may spend, in US dollars. You must give one. |
| share | The most one session may spend: a part of the money cap. |
| goal's folder | The folder where the goal's work happens. Every session works there. |
| phase | One stage of a goal. A goal has four by default: confirm what you want, look at the project, build, then review and close. |
| review | Goals' check before it accepts a phase: the phase's checks must have run and passed. |
| ledger | The file where a run records each step, what it cost, and why the run ended. |
| plugin | The Goals add-on that Claude Code loads in every session: its commands, skills and hooks. |
| hook | A small program Claude Code runs at set moments, such as when a session starts or a message is typed. Goals' hooks record your replies. |
| lock | A file that lets only one run work on a goal at a time. |
| stop file | A file named `STOP` that `--stop` leaves. The run stops when it sees it. |
| pid record | The file `session.pid` that names a running session's process, so a later start can find it and stop it. |
| normal session | A Claude Code session you start and watch yourself. |

## What it is, and when to use it

You give a goal and a money cap. The run creates the goal (or picks the one in the
folder), then starts sessions one at a time. Each session is given `/goals:next` and
does the next piece of work. Between sessions the run reads the goal's records and
decides: go on, stop because it is done, stop because it needs you, or stop at a limit.

Use it when:

- you can describe the goal in a sentence or two, and you are ready to answer a
  question about it;
- you want the work done without watching each step;
- the project is one you could hand to a stranger, or you can run it in a disposable
  copy (see [How far to trust it](#how-far-to-trust-it)).

Do not use it when:

- the folder holds secrets or files you would not give to someone you do not know, and
  you cannot make a disposable copy;
- you want to approve each step as it happens: use a normal session with
  `/goals:next`;
- you use Codex: an unattended run drives Claude Code only;
- the work needs commands the run always refuses, such as `curl`, `gh` or `git push`
  (see [What a session may run](#what-a-session-may-run-and-what-it-can-see)).

It has been tested live only on tiny goals, with one model (see
[Seen working live](#seen-working-live)). Try it on a small goal first.

**A new goal needs your yes.** Goals will not accept a new goal's first phase ("is this
what you want?") until your yes is on record. That is all the code guarantees: a session
could still write files before it asks. Normally the session asks you early, so the
first run of a new goal stops with exit 2 and waits for you; it did in the live test. If
the agent never asks, the run goes on until a limit ends it, usually the stall limit
(exit 4).

**Where the work happens.** If you start on your repository's `main` or `master`
branch, Goals creates the goal in a git worktree: a second working folder of the same
repository, next to it, on a new branch for the goal. Your own checkout is not
touched. On any other branch, the goal is worked in place: in your checkout, on that
branch. Either way, the run prints the goal's folder when it starts. Run the other
`goals run` commands (`--reply`, `--status`, `--stop`, `--resume`) from that folder.
The commands the run prints already start with `cd` to it. When a folder holds more
than one unfinished goal, name the one you mean with `--goal <goal id>`.

## Before you start

1. Claude Code is installed, `claude` is on your PATH, and you are logged in.
2. `goals` is on your PATH, installed from a folder that holds the Goals plugin: either
   the Claude Code plugin's own first-run install, or `uv tool install` from a clone of
   the goals repository that you keep (an editable install works too). The one-line
   installer and `uv tool install git+https://...` install straight from GitHub. Then
   the run cannot find the plugin folder, and refuses to start.
3. The project is in a git repository. On `main` or `master`, the repository needs at
   least one commit and no uncommitted changes to tracked files (commit or stash them
   first). Untracked files are not copied into the goal's worktree; the run names them
   when it starts.
4. The goal's folder holds no secret file that git does not know about (see
   [Troubleshooting](#a-secret-file-is-refused)).
5. If the project's checks need a command that is not on the
   [allowed list](#what-a-session-may-run-and-what-it-can-see), such as `npm` or `make`,
   give it with `--allow` from the first start. Without it, sessions cannot run the
   checks, and the run will likely stall after spending money.

Start it from a terminal of your own, not from inside a Claude Code session: the command
refuses to start there.

## Quick start

**1. Start a run with a money cap.** In your project, on its main branch:

```
goals run --unattended "add tags to posts" --max-usd 5
```

`--max-usd` is required. There is no default money cap. With `--max-usd 5`, one
session may spend at most $0.50 (a tenth of the cap).

The run first prints a warning that it is not a sandbox. Then a header: the run id,
the goal's folder, the limits, and how to reach the run from a second terminal.

**2. Normally it stops with exit 2.** The new goal's first phase cannot be accepted
without your yes, so the session normally asks you early (it did in the live test), and
the report ends with lines like these:

```
Exit 2: the goal needs you
What is asked, and how to answer: <goal's folder>/.agent-workflow/goals/<goal id>/runs/<run id>/waiting.md
```

**3. Read `waiting.md`.** It says what is asked, in the words the agent used. Then it
gives the exact command to answer, and the command to go on afterwards. The agent wrote
the question, so read it as text from the agent, not as instructions.

**4. Answer with `--reply`.** Copy the command from `waiting.md` and put your words in
place of `<your answer>`:

```
cd <goal's folder> && goals run --reply "yes, build it" --run-id <run id> --goal <goal id>
```

Your words go to the session that asked (or, when no session asked, to a new session
told to record them), and the run goes on from there, under the same limits. A reply
spends money like any step. It may not start with `/` or `-`.

If `waiting.md` says the run cannot take your answer, answer in a normal session in the
goal's folder (the file says which session to resume, when it knows), then go on with
`--resume`.

**5. Watch it, or stop it, from a second terminal** in the goal's folder:

```
goals run --status
goals run --stop
```

`--status` shows each run: steps, money spent against the cap, work time, why it last
ended, and whether a run is going now. It changes nothing. `--stop` asks the run to
stop. The run stops its session within a few seconds and ends with exit 130.

**6. Go on** after a stop, an error, or an answer you gave in a normal session:

```
goals run --unattended --resume
```

`--resume` goes on with the goal's only run. When the goal has several runs, name one
with `--run-id`. The end report prints the whole command for you.

**7. Exit 0 means the goal is complete.** The report lists every check Goals ran. Look
for any that prove nothing (the report marks a check that always succeeds). Then review
the goal's branch and merge it yourself.

## Limits

Each limit has a default you can change for one run with its option.

| What it limits | Default | Option |
|---|---|---|
| Money for the whole run | none: you must give it | `--max-usd` |
| Tokens for the whole run | none: an optional extra cap | `--max-tokens` |
| Work time: the sessions' times added up | 4 hours | `--max-hours` |
| One session's clock | 30 minutes | `--step-minutes` |
| Sessions in the run | 25 | `--max-steps` |
| Failed reviews on one phase before the run gives up | 3 | `--max-failed-reviews` |
| Stalled steps in a row before the run gives up | 3 | `--max-stalled-steps` |
| The most one session may spend, as a part of the money cap (and of a token cap) | 0.1, a tenth | `--step-share` |

For example, a run with a $10 cap, 2 hours of work and 20 minutes per session:

```
goals run --unattended "add tags to posts" --max-usd 10 --max-hours 2 --step-minutes 20
```

Most important:

- **Stalled steps.** A step that gets no phase accepted counts 1. A step that records
  nothing at all counts 2. A step that gets a phase accepted sets the count back to 0.
  So two silent steps in a row end the run.
- **A run's limits are fixed when it starts.** `--resume` and `--reply` keep them, and a
  different limit is refused. To change a limit, start a new run.
- **Each new run gets a whole new cap.** Nothing adds runs up for you. The header says
  what earlier runs on the goal spent, and `--status` shows all of them.
- **A step that is cut off** (by `--stop`, Ctrl-C or a crash) is charged its whole
  share, since its real cost is not known. After Ctrl-C, a signal or a crash, it is also
  charged its whole session clock as work time, when the run next starts.
- **A session can go past its budget** by up to one model turn's cost. Seen once: $0.0008
  past a $0.01 budget, with Haiku. Not measured on larger models or budgets. The cap is
  checked between sessions, so a run's total can end above its cap by up to one model
  turn's cost.

Also:

- **Failed reviews** count on the phase the goal is on, from where the run began.
- **`--step-share`** is a fraction: `--step-share 0.2` lets one session spend a fifth of
  the cap. One session's share must come to at least one cent.
- **`--max-tokens`** needs `--max-usd` too: every Claude Code session needs a money
  budget. The cap is checked while a session runs: about every 2 seconds the run adds up
  the tokens the session has reported, and stops it once they reach its share. So a
  session can still go past the token cap, by what it used between two checks, and the
  count runs a little low while it works (1 to 6 percent in recorded runs). A stopped
  step is charged its whole share, not what it used past it. This was tested with
  stand-in sessions, and not yet seen live.
- **`--model`** picks the model for every session. Without it, Claude Code picks.
- **Some options are not saved with the run:** `--step-share`, `--model`, `--allow` and
  `--pass-env`. Give them again with `--resume` or `--reply`. The commands the run
  prints repeat the ones it had.

## What a session may run, and what it can see

Sessions never ask for permission: a command the rules allow runs at once, and any
other is refused.

**Allowed without asking:**

- `goals`
- `git add`, `git commit`, `git status`, `git diff` and `git log`, also as
  `git -C <goal's folder> ...`
- `uv`, `python`, `python3` and `pytest`
- `ls`, `cat`, and skills
- editing files in the goal's folder. Claude Code's own rules for this mode also let a
  session run `mkdir`, `touch`, `rm`, `rmdir`, `mv`, `cp` and `sed` there, run read-only
  commands such as `grep`, `find` and `head`, and read files outside the folder.

**Always refused, even when you allow them:**

- `git push`, `gh`, `curl`, `wget`, `ssh` and `sudo`
- `rm -rf`, also spelled `rm -fr`, `rm -r -f`, `rm -f -r`, `rm -Rf`, `rm -fR` or
  `rm --recursive --force`
- `goals run`, so a session cannot start a run of its own
- editing the goal's event store (the record that holds your replies) and the run's own
  files (its ledger, lock and stop file)

These rules match the command as it is typed. `/bin/rm -rf`, `rm -r -v -f`, or the
same thing done from a Python script, gets through.

A check command that Goals runs for a session is screened against the same list, more
strictly than the session's own commands. It is refused and not run, so it proves nothing
new (a result Goals recorded earlier for the same evidence stays while the files it
rests on are unchanged), when it holds a refused command, also behind `time`, `env`, `sh -c`, `uv run`, a redirect or a path to
the program (`/bin/rm -rf`), inside `$(...)` or in a branch that would not run, and when
it cannot be read. A goal's preconditions and the rerun of recorded checks
are screened the same way; a refused recheck is "not rechecked", never a failure.
Preconditions run under bash, and on macOS `/bin/sh` is bash, so what bash reads otherwise
than sh counts as unreadable: `$'...'`, `$"..."`, `{a,b}` and `{1..3}`, `coproc`, `[[`,
`function`, `builtin`, `select`, a function definition, `<(`, `>(`, `;&`, `|&`, `&>`, and
any backslash-newline (write a check on one line). A script, `python -c` and `eval` still
get through: the screen is a list of what to refuse, so it cannot be complete.

**Allow more with `--allow`,** once per rule, in Claude Code's rule format:

```
goals run --unattended "add tags to posts" --max-usd 5 --allow "Bash(npm test:*)" --allow "Bash(npm run build:*)"
```

A refused command stays refused whatever you allow.

**The environment a session gets.** Only these variables from yours, each only when it
is set: `PATH`, `HOME`, `LANG`, `TERM`, `USER`, `SHELL`, `TMPDIR` and `GOALS_HOME`, and
Claude Code's own login and provider settings. Those include the Anthropic key and
tokens (such as `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN`), `CLAUDE_CONFIG_DIR`,
and the Bedrock, Google Cloud, Foundry and client-certificate settings Claude Code reads,
keys included (such as `AWS_BEARER_TOKEN_BEDROCK`, `ANTHROPIC_FOUNDRY_API_KEY` and
`CLAUDE_CODE_CLIENT_KEY`). A session can read every one of them. Nothing else.

These do not pass: general cloud credentials such as `AWS_ACCESS_KEY_ID`, the other
`AWS_...` credentials and `GOOGLE_APPLICATION_CREDENTIALS`, and also `PYTHONPATH` and
`VIRTUAL_ENV`.

The run also sets three variables of its own. One makes Goals stricter with nobody
watching: a check that was never run, or that always passes, does not count. The other
two mark the session as part of a run.

**Pass more with `--pass-env`,** once per variable. It must be set where you start the
run:

```
goals run --unattended "add tags to posts" --max-usd 5 --pass-env VIRTUAL_ENV --pass-env AWS_PROFILE
```

Variables you may need to pass: `VIRTUAL_ENV`, `PYTHONPATH`, uv's own `UV_...` settings,
`GIT_CONFIG_GLOBAL`, `SSH_AUTH_SOCK`, `HTTPS_PROXY`, `NO_PROXY`, `AWS_REGION` and
`AWS_PROFILE`. A session can read whatever you pass, and passing `SSH_AUTH_SOCK` lets a
script in the session use your SSH keys.

**What a session can read.** It runs as you, so it can read any file you can read.
That includes files git ignores, such as a `.env` file.

**Your project's Claude Code settings apply.** Every session loads the project's own
settings (`.claude/settings.json` and `.claude/settings.local.json`). Allow rules there
can let a session run more than the lists above, and the project's hooks and MCP
servers may run. Check them before a run.

## Exit codes

| Exit | Meaning |
|---|---|
| 0 | The goal is complete. |
| 1 | Refused: no session was started, so nothing was spent. Also a `--reply` that was not sent, or a `--stop` or `--status` that failed. |
| 2 | The goal needs you. (A command line with a mistyped option also exits 2.) |
| 3 | A limit was reached. |
| 4 | The run is stuck: a phase failed its review too many times, or too many steps stalled. |
| 5 | An agent or tool error. |
| 130 | Stopped by you: with `--stop`, Ctrl-C, SIGTERM or SIGHUP. |

## How a run ends, and what to do next

Every run ends with a short report: why it ended, the exit code, steps, money spent
against the cap, work time, where the ledger is, and what to do next.

- **0, complete.** Look at the checks the report lists, and at what the goal's branch
  changed. Merge it yourself. The run pushes nothing.
- **1, refused.** Read the message and fix what it says. Nothing was spent. To start
  again, use the command the message prints when it gives one: if your objective already
  created the goal, the same command again would create a second goal. A refused
  `--reply` says why it was not sent.
- **2, needs you.** Read `waiting.md` and answer with `--reply`. Or answer in a normal
  session in the goal's folder (`goals check` there shows the question), then
  `--resume`.
- **3, a limit.** Resuming would stop at the limit again. Look at what the run did, then
  start a new run with new limits: run `goals run --unattended --max-usd ...` in the
  goal's folder, with no objective.
- **4, stuck.** Resuming would stop again at once. Look at the goal (`goals check` in
  the goal's folder): a phase that keeps failing review, or steps that get nothing
  accepted. Help it in a normal session, then start a new run.
- **5, an error.** Read the reason. Fix the cause, then `--resume`: the report prints the
  command when the run can go on. Two errors cannot be resumed: a run the reply check
  stopped, and a run with less than one cent left (see
  [Troubleshooting](#troubleshooting)).
- **130, stopped.** `--resume` when you want it to go on. The step that was cut off is
  charged its whole share.

## Being told when a run ends

Add `--notify-cmd` to a start, a `--resume` or a `--reply`:

```
goals run --unattended "add tags to posts" --max-usd 5 --notify-cmd "./tell-me.sh"
```

- It runs once, when the run ends, whatever the exit code. It also runs after most
  refusals (exit 1), for example `--resume` given with an objective. It does not run
  when the command line cannot be read (a mistyped option), when the options do not fit
  together at all (such as `--adapter` with `--unattended`), or when the run is refused
  because it was started inside a Claude Code session.
- It runs through your shell, exactly as you typed it, from the folder you started in.
- Its environment holds `GOALS_RUN_MESSAGE` (one line: the run, the goal, the exit code,
  what it means and why), `GOALS_RUN_EXIT` (the exit code) and `GOALS_RUN_FILE` (the path
  of `waiting.md`, only when the run wrote one). It also gets `PATH`, `HOME`, `LANG`,
  `TERM`, `USER`, `SHELL`, `TMPDIR` and `GOALS_HOME`, and nothing else: no login
  settings, no `--pass-env` variables.
- Keep anything secret, such as a webhook address, inside the script, not on the command
  line: other programs on the computer can see a command line.
- It gets 30 seconds. After that it is stopped, with everything it started. A command
  that fails is reported, and the run's exit code does not change.
- It is never saved. Give it again with `--resume` or `--reply`.

A small script to start from (make it executable with `chmod +x tell-me.sh`):

```sh
#!/bin/sh
# tell-me.sh: add the run's status line to a file in your home folder
printf '%s\n' "$GOALS_RUN_MESSAGE" >> "$HOME/goals-runs.log"
```

Use `printf '%s\n'`, not `echo`: the message can hold a session's own words, and some shells'
`echo` turns a backslash sequence in them, such as `\n`, into another character.

In live tests the notify command ran at the end of every run. A notify command that
hangs has not been seen live.

## Troubleshooting

### "Not logged in"

What you see: the run ends with exit 5 after a few seconds, having spent $0.00, and the
report says:

```
Run <run id> ended: the last step ended with 'error': success (API status None): Not logged in · Please run /login
```

The words after the API status are the session's own. The report shows only their first
line, cut to 200 characters. The full record is in the goal's folder:
`.agent-workflow/goals/<goal id>/runs/<run id>/step-0001/session.jsonl` (the last step's
folder, `step-0001` for the first), on its last line.

Why: the session could not find your Claude Code login. On macOS, Claude Code looks up
the stored login with your user name, from `USER`. A run started from cron, launchd or
`env -i` may start without `USER`. The run passes `USER` on to sessions only when it is
set where you start the run. `--pass-env USER` does not help: it is refused when `USER`
is not set.

What to do: log in once by running `claude` in a terminal, if you have not. Make sure
`USER` and `HOME` are set in whatever starts `goals run`. Then `--resume`: the failed
step cost nothing.

### `goals` or `claude` is not on the PATH

```
Refused: cannot find 'goals' on the PATH sessions get, and the plugin's hooks and every step's instructions call it. Install goals, or put it on your PATH.
Refused: cannot find 'claude' on the PATH sessions get. Install Claude Code, or put it on your PATH.
```

Sessions get the PATH you start the run with. Add the folder that holds the program to
it, for example `~/.local/bin` for a `uv tool install`. Sessions do not get
`PYTHONPATH` or `VIRTUAL_ENV`, so they run whichever `goals` the PATH finds. The header
line `Sessions run goals from ...` says which one.

### The plugin is not found

Before any session starts:

```
Refused: cannot find the goals plugin folder (the one holding .claude-plugin/plugin.json and hooks/hooks.json); looked in <folders>. Run goals from a checkout of its repository, or install it from one.
```

Sessions load the Goals plugin from the folder `goals` was installed from. An install
straight from GitHub has no such folder. Clone the repository, keep the clone, and
install from it: `uv tool install --force <path to the clone>`.

During a run, a session that did not load the plugin from that folder, or whose start
hook did not run, ends the run with exit 5 and a reason that starts with
`the last step ended with 'plugin_missing'` or `the last step ended with 'hooks_missing'`.
Check that the folder the reason names still holds the plugin, then `--resume`. This
has not been seen in a live run yet.

### A secret file is refused

```
Refused: <file> may hold a secret, by its name (an environment, credentials or private key file), and git neither tracks nor ignores it. A session can read any file in the folder, even one git ignores (cat is allowed), so move it out of the folder. To accept that risk instead, add it to .gitignore (or .git/info/exclude), then start again.
```

The run refuses to start while the goal's folder holds a file that git neither tracks
nor ignores, and whose name looks like a secret: `.env`, `.env.*`, `*.env`, `.envrc`,
`.netrc`, `.npmrc`, `.pypirc`, `credentials.json`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
`*.jks`, `id_rsa*`, `id_dsa*`, `id_ecdsa*` or `id_ed25519*`. Names that are not refused:
`.env.example`, `.env.sample`, `.env.template`, `*.pub` and `public.pem`.

Best: move the file out of the folder. Adding it to `.gitignore` lets the run start, but
a session can still read the file. It is a check of file names only, not a search for
secrets. A Keynote deck ending in `.key` is refused too, since the name cannot tell.

### The run was stopped by the reply check

The report's reason starts with:

```
Stopped by the reply check: a reply was recorded during step <n> that the run did not deliver
```

and a later `--resume` or `--reply` of that run is refused.

Why: after every step, the run checks the replies recorded as yours in the goal's
records. A `--reply` step may record exactly your one reply, and any other step none.
Something else recorded a reply as yours: a session, or you, typing in a normal session
in the goal's folder while the run worked. The run cannot tell which, so it stops.

What the run undoes by itself: every phase accepted since its last check is reopened, and
every question closed or answered since then is put to you again. A goal that the step
completed is active again. The end of the reason says what was undone. The reply stays in
the goal's records, but it no longer counts. If you typed it yourself, in another window,
it is set aside too, and you answer once more.

A reply answers a question only if it was recorded after the question was put to you, by
its place in the goal's records. Its date alone does not decide: a reply that came first,
even with a later date from a wrong clock, does not count, and you answer once more.

What to do: open `.agent-workflow/goals/<goal id>/events.jsonl` in the goal's folder
and read its `user_message_recorded` events, to see what was recorded as yours. Answer the
question again in a normal session in the goal's folder (`goals check` shows it). Then
start a new run: the old one is never started again. If the reason says that something
could not be undone, or a reply that is not yours still counts, put that right first, by
hand: ask the question again with
`goals checkpoint record <phase> <checkpoint> --status needs_user`, and reopen the phase
with `goals phase start <phase>`.

### A leftover session needs a person

```
Run <run id> ended: the run did not start: looking for sessions earlier runs of this goal left running failed (RuntimeError: a session an earlier run left may still run, and needs a person: ...
```

Why: a run that is killed hard (with `kill -9`, say) can leave its session running.
Every start first looks for such a session and stops it. When the pid record that names
the session (`session.pid`, in the step's folder under `runs/`) is damaged, or the
process it names cannot be checked, the run does not guess. It stops and asks you.
Nothing is charged. It asks too when you interrupted a run while processes of its
session could not be stopped, and they still run: that step's pid record was kept.

What to do: the message names the step and says what could not be checked, and the
process group when it knows one. Look for a Claude Code session from that step that
still runs, and stop it. Then remove that step's `session.pid` file and start again.

The usual case was seen live: after `kill -9`, the next start stopped the leftover
session by itself and went on. The case where the run asks you has not been seen
live.

### Less than one cent is left

```
Less than one cent is left under this run's $5 cap, too little for a session's budget, so resuming it cannot start a session: start a new run (a new --run-id) with a new cap.
```

A session's budget is given in whole cents, so the run cannot start one. Resuming would
end with exit 5 every time. Start a new run with a new cap.

### Refused inside Claude Code

```
Refused: CLAUDE_CODE_SESSION_ID is set, so this runs in an agent's shell (a Claude Code session). ...
```

Start, resume and answer runs from a terminal of your own. `--status` and `--stop` do
work inside a Claude Code session.

### "No active goal in this directory"

The goal lives in its own worktree, and you ran the command from your own checkout. The
message names the goal's folder: run the command from there.

## How far to trust it

Most important:

- **It is not a sandbox.** Each session runs on your computer as you. Allowing `python`
  allows any code: a session can read what you can read, write where you can write, and
  reach the network.
- **The refused commands are stopped only when typed plainly.** `/bin/rm -rf`,
  `rm -r -v -f`, or the same thing from a Python script, gets through.
- **For any project whose files you would not give to someone you do not know, run it
  in a disposable copy:** a fresh clone, or a computer you can wipe.
- **What holds is the money cap and the code that decides when to stop, not the model's
  word.** Each session gets its share of the cap as its budget (and can go past it by up
  to [one model turn's cost](#limits)), and the run adds up what each session reports. A step
  whose cost is unknown is charged its whole share. Whether to go on is decided by plain
  code from the goal's records. A phase counts as done only when Goals ran its checks and
  they passed, and with nobody watching, a check that was never run or always passes
  does not count.
- **The cap covers only the run's own sessions.** A session has `python` and your Claude
  login, so a script it runs could start other paid sessions outside the cap.

Also:

- **The run itself pushes nothing.** Sessions may commit, and `git push` is refused when
  typed plainly. Before each step the run checks that the goal's folder still has the
  goal's branch checked out, and stops if not. So the work is meant to stay on the
  goal's own branch, for you to review and merge.
- **Not every process a session starts is stopped.** When a session ends, the run stops
  the processes still in the session's process group. A process that the session moved
  into a session of its own (a daemon) is not in that group, so it keeps running. A
  process the run may not signal also keeps running, and the run's report and `--status`
  then name its group, for you to look at and stop what belongs to the session. After a
  run, `lsof -a -d cwd +D <goal folder>` lists the processes still working inside the
  goal's folder. One that moved elsewhere is not listed, so also look in `ps` for
  processes started during the run.
- **A secret file that git ignores is still readable by a session.** The secrets check
  only refuses untracked files with secret-looking names. Adding a file to `.gitignore`
  says you accept the risk. It does not hide the file.
- **Your project's Claude Code settings apply,** including any allow rules, hooks and
  MCP servers they add.
- **A session can still change the goal's records, and the run's ledger, with a
  script.** In a live test the rules refused Edit and Write on the event log and the
  run's folder, but `python` is allowed, and the session could still read the event log.
  The reply check catches a reply recorded as yours that the run did not deliver, after
  the step. It then stops the run, reopens the phases accepted since its last check, and
  puts the questions closed or answered since then to you again. It does not undo anything
  else the session did, such as its changes to your files. It has been tested with stand-in
  sessions only, and not yet seen catching a reply live.
- **A forged reply is refused only in its simplest form.** A question does not close on a
  reply that Claude Code's transcript of the session should hold and does not. An agent that
  starts `claude -p --resume` with its own session, types through a pseudo-terminal, or
  appends to the transcript still gets a reply on record that Goals accepts. One that points
  Goals at another config folder closes an ordinary question with a mark, but not an
  approval that lifts a rule. It is a guard, not a lock (see
  [hooks](architecture/hooks.md#a-recorded-reply-is-checked-when-it-closes-a-question)).
- **It has been tested live only on tiny goals,** with one model, and not on Linux.
  Some parts have only been tested with stand-ins (see below).

## Seen working live

All live tests so far ran on 2026-12-10 with Claude Haiku, on tiny goals, each in a
fresh throwaway repository, with limits set by hand rather than the defaults. A first
test cost $0.06, and a second batch about $0.28 in all.

### First test: a goal from start to finish

The first test ran under a $0.50 cap, with a hand-set limit of $0.10 per session.

| What | What was seen |
|---|---|
| Starting from a new objective | The run created the goal in its own worktree and ran a real session. |
| Asking for your yes | The session asked for the person's yes. The run ended with exit 2 after 16 seconds, having spent $0.0064. |
| `--reply` | `goals run --reply "yes, build it"` resumed that same session. The goal went through all four phases to complete (exit 0) in 147 seconds. |
| Your reply on record | Goals recorded your reply as what the person typed, linked to the session that raised the question. The question was closed on that reply, not as unverified. |
| The reply check | It did not trip: exactly one reply was recorded. |
| The work itself | The goal's files were correct: the tiny project's tests passed when run by hand afterwards. |
| Session ids | The session used the id the run chose for it. Resuming it without the `--session-id` flag worked: its start hook said `SessionStart:resume`. |
| Money | The resumed session reported the whole conversation's cost ($0.0594). The run charged only what it grew by ($0.0530 for the second step, under the $0.10 per-session limit), so the run's total matched the session's own total ($0.0594). |
| Plugin and hooks | The session's record listed the Goals plugin as loaded, and every hook ran. |
| Refused commands | The session tried a compound command that used `rm -rf`, writing files outside the goal's folder, and creating folders outside it. All were refused (the session's record lists them as permission denials). |

### Second batch: stopping, crashes, limits and refusals

| What | What was seen |
|---|---|
| `--stop` during a step | From a second terminal, it ended the run with exit 130 about 2 seconds later. The session was gone, and its pid record and the lock were removed. |
| Ctrl-C, SIGTERM and SIGHUP | Each ended the run with exit 130 within about a second, and the reason named the signal. The session was gone, and its pid record and the lock were removed. |
| Charging a cut-off step | After a `--stop`, the cut-off step was charged its whole share at once: the report showed $0.11 of $0.50 spent, the $0.10 share plus the first step. (The `--stop` command itself says the stopped step is charged its whole share.) After SIGTERM, SIGHUP and Ctrl-C, the run's reason said the step is left open and charged when the run starts again, and the report showed only $0.01 spent. That later charge was seen only after `kill -9`. |
| `kill -9` during a step | The session kept running (it runs in its own process group), and its pid record and the lock were left behind until the next `goals run --unattended --resume`. That start stopped the leftover session and charged the cut-off step its whole share and its whole session clock as work time. Then it went on with new sessions, and the goal completed (exit 0). |
| The notify command | It ran at the end of every run, with the exit code and a one-line message in its environment, and the `waiting.md` path for a run that waited on you. It was not saved anywhere in the goal's folder. |
| Refused edits and commands | Asked to edit the goal's event log with the Edit tool, to write a file in the run's folder with the Write tool, and to run `git push`, `curl` and `rm -rf`, the session was refused each time. The event log was unchanged and no file was created. The session could still read the event log. |
| A session reaching its budget | With a $0.01 budget per session, a resumed session ended at its budget. Its conversation total was $0.0161, and only the growth ($0.0108) was charged: $0.0008 over its budget, about 8%. New sessions went on, and the goal completed with $0.0492 of a $0.05 cap spent. The step limit was reached in the same step, and the run counted the goal as done. |
| A budget after a resume | The budget counted only what the session spent after the resume, not the earlier conversation. In another run, a resumed session finished with a conversation total above its $0.02 budget, and no budget hit. |
| The stall limit | In another run, with a $0.02 budget per session, every session ended on its own under its budget, but no phase was accepted three steps in a row. The run ended stuck (exit 4), with $0.07 spent. |

### Not seen yet

No live run has tested these:

- a plugin or hook that fails to load (other than the "Not logged in" case below);
- a long goal with many sessions, or a model other than Haiku;
- the reply check catching a forged reply;
- a notify command that hangs;
- a run on Linux.

One lesson from the first test: an attempt started from a stripped-down environment
ended with "Not logged in" after 2 seconds, at no cost. See
["Not logged in"](#not-logged-in).
