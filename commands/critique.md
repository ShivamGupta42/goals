---
description: Look back at a completed, stalled or broken Goals goal and record what to change next time. Runs the goals-reflect skill.
---

Run the **goals-reflect** skill on the current goal. `/goals:critique` is the
older name for this step and still works. It is optional: run it once
`goals check` reports the goal complete, or any time a goal was painful,
stalled, broken or complex.

1. Confirm there is a goal to look back on: `goals check` (status and blocking
   signals) and `goals lineage` (failed reviews, re-recorded evidence). If it
   was a clean one-phase pass, say so and stop; there is nothing to learn.
2. Follow the **goals-reflect** SKILL.md steps: gather the trace,
   `goals memory absorb`, sort findings into tool and agent, record 1 to 5
   lessons with `goals memory record`, then `goals memory suggest` for patterns
   across goals. Write `REFLECTION.md` in the goal worktree.
3. **Upstream is opt-in.** Engine findings can be filed to the Goals repo only
   after the user's recorded yes; show the sanitized text first and ask.
   Without that yes, nothing leaves the machine.

End by showing the user the lessons recorded (with memory ids) and any engine
findings waiting on their decision to file upstream.
