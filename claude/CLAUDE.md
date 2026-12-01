# Agent dashboard: identify + report (applies to every session)

You are one of many Claude agents the user runs in parallel. A dashboard
tracks all of them, and the user reads it as the permanent record of what
was done. Two small duties, near-zero cost:

**1. Identify yourself at session start** (before the first significant task):

```bash
python3 /path/to/dashboard/dashboard_log.py identify "<name>"
```

Lowercase, hyphen-separated, ~3 tokens, derived from the work in front of
you — e.g. `auth-token-fix`, `api-docs-update`, `pbs-triage`.
Re-run `identify` if the session's focus changes fundamentally.

**2. Report as you work** (the CLI never crashes the caller):

```bash
python3 /path/to/dashboard/dashboard_log.py task "<name>" --topic T --total N
python3 /path/to/dashboard/dashboard_log.py progress --pct 40 --msg "..."
python3 /path/to/dashboard/dashboard_log.py done --msg "<outcome summary>"
python3 /path/to/dashboard/dashboard_log.py note "one-line decision/surprise"
python3 /path/to/dashboard/dashboard_log.py achievement "<title>" --category milestone
python3 /path/to/dashboard/dashboard_log.py ask "question for the human"
```

- Long-running/parallel work: register a `task` and update `progress`;
  write `note`s at decisions and surprises; `done`/`fail` with a summary
  that makes sense months later.
- Blocked on the human? `ask "..."` — it flips your status to
  `awaiting_input` and shows in the dashboard banner; check replies with
  `read --channel requests`.
- The full protocol (status vocabulary, achievement categories, ping
  semantics) is in the `dashboard-reporting` skill — invoke it when you
  want the details.
