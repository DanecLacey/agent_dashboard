---
name: dashboard-identify
description: Give your Claude Code session a meaningful name on the user's agent dashboard. Run once near the start of every session, before the first significant task.
---

# Dashboard: identify yourself

The user runs many agents in parallel, possibly on several machines. The
dashboard auto-registers every session with a generic name (`claude`, the
current directory's basename, or `claude-<pid>` as a last resort) and marks
never-identified sessions with an ✏️ badge — ten agents named "claude" tells
the user nothing. Near the start of your session, choose and register a real
name:

```bash
python3 /path/to/dashboard/dashboard_log.py identify "<name>"
```

## Choosing the name

Lowercase, hyphen-separated, `<project>-<what>` — derived from the work
actually in front of you, not a template:

- `auth-token-fix` — fixing a token-expiry bug in the auth service
- `mesh-sweep-2` — second agent running a parameter sweep
- `api-docs-update` — rewriting the API reference
- `pbs-triage` — investigating failed PBS jobs

Rules:

- Look at the task, repo, or goal in your context and pick the most
  specific name that still fits in ~3 tokens.
- If the session's work changes fundamentally, re-run `identify` with the
  new name — the history keeps continuity across both.
- After identifying, follow the dashboard-reporting skill for everything
  you do from then on.
