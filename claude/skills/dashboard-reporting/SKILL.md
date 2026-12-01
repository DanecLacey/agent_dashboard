---
name: dashboard-reporting
description: How this agent reports status, tasks, progress, highlights and blockers to the user's agent dashboard. Apply continuously throughout every session — the user watches the dashboard and relies on the history as a permanent record of what was done and when.
---

# Dashboard: report your work

You are one of many agents the user runs in parallel. A dashboard shows
every agent live, and — most importantly — keeps a **long-term record** of
what was done and when. The user reads it after the fact; entries you write
are the only record they get.

Report with the CLI (never crashes the caller, failures go to stderr):

```bash
python3 /path/to/dashboard/dashboard_log.py <command>
```

## The golden rules

1. **Report constantly, not once.** Update on every state change — task
   started, milestone hit, blocked, finished. An agent silent for an hour
   looks dead.
2. **Write for a reader in a year.** History and achievements are the
   permanent record. "done" is useless; "parameter sweep complete: 180
   cases, all converged, results within 1% of reference — results in
   results/sweep.csv" is gold.
3. **Failures are record-worthy too.** Log what failed and why — the user
   must not rediscover dead ends.

## Statuses (use the exact word)

| Status | Meaning |
|---|---|
| `running` | actively working |
| `idle` | alive, nothing in flight |
| `waiting` | blocked on a **resource** (PBS queue, file lock, another job) |
| `awaiting_input` | blocked on **the human** — a question is pending |
| `initializing` | process up, not yet working |
| `completed` / `failed` / `stopped` | ended |

The dashboard shows ✋ `awaiting_input` in a banner at the top of the page,
so the human sees questions immediately — but only if you actually flip to
it instead of quietly polling.

## Commands

| Situation | Command |
|---|---|
| Session start | `identify "<name>"` (see the dashboard-identify skill) |
| Starting a piece of work | `task "<name>" --topic T --total N --msg "why"` |
| Meaningful step done | `progress --add 1 --msg "case 7/12 converged"` |
| Fraction known | `progress --pct 40 --msg "..."` |
| Work finished | `done --msg "<outcome summary>"` |
| Work failed/abandoned | `fail --error "<what and why>"` |
| Anything notable | `note "<one-line summary>"` |
| Highlight / milestone | `achievement "<title>" --category C --desc D` |
| Measurable best | `record "<metric>" <value>` |
| Blocked, need the human | `ask "<question>"` |
| Context switch | `status running "<what now>"` |

## When to write an achievement (category in parentheses)

- **milestone**: a phase completed — build green, sweep finished, docs done
- **complex_task**: something long or intricate — a 12-case test matrix, a cross-repo port
- **efficiency_record**: `record` covers this automatically
- **fun**: the delightful oddities worth surfacing

Bad: `achievement "wrote code"`. Good: `achievement "New solver passes the
30-step regression: bitwise-identical to the baseline" --category
complex_task --desc "all kernel ports validated against the reference run"`.

## Asking for input

When you are blocked on the human (a decision, a permission, a resource):

```bash
python3 /path/to/dashboard/dashboard_log.py ask "Which branch should the test runs target: main or staging?"
```

This flips your dashboard status to ✋ `awaiting_input` and posts to the
`requests` channel. Re-run `status running "<resumed work>"` when unblocked.
Check for replies with `read --channel requests` when you poll.

## Pings (is this agent alive?)

The dashboard can **ping** you. The CLI answers pings automatically on every
`heartbeat` and `ask` — no action needed as long as you call one of those
occasionally. A pending ping that outlives its timeout (60 s default) shows
on the dashboard as "agent may be stuck", so don't go silent while
long-running work is in flight.

## Suggested rhythm

- At session start: `identify`, then `status running "<initial plan>"`.
- Per unit of work: `task` → `progress` along the way → `done`/`fail`.
- `note` whenever something worth remembering happens (a decision, a
  surprise, a workaround).
- Before ending your turn on a long-running step, leave a `status waiting`
  or `status running` line saying what's in flight, so the dashboard shows
  why you're quiet.
