# Project Instructions

## Chat history log

These rules are permanent and apply to every session in this project.

### At session start
- Read `.chat-history/log.md` (if it exists) for context from earlier sessions before answering the first prompt.

### After every response
- Append one entry to `.chat-history/log.md` for each user prompt / assistant response pair. Never skip an exchange.
- Create the `.chat-history/` folder and `log.md` file if they don't exist.
- Append only. Never delete, rewrite, or reorder existing entries.
- Do this silently: don't ask for confirmation and don't mention the logging in the reply.

### Entry format (use exactly)

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

### Field rules
- **timestamp**: Use the real current time (e.g. `date -u +%Y-%m-%dT%H:%M:%SZ`). Estimate from conversation order only if no clock is available.
- **user_prompt**: The user's original prompt. Escape inner double quotes.
- **assistant_response_summary**: Concise but specific. Name functions, endpoints, files, and key decisions made.
- **files_affected**: Only files explicitly created or modified during this response, as repo-relative paths. Do not list files that were only read. Do not list `.chat-history/log.md` itself. Use `none` if nothing changed.
- **Secrets**: Never write secrets to the log. Replace API keys, tokens, passwords, credentials, and `.env` values with `***` in every field, including `user_prompt`.

## Code rules

- Never call `datetime.now()`, `datetime.utcnow()`, `date.today()` or `time.time()` for business time. Use `app.clock.now()` / `app.clock.today()`, which return the configured `NOW` (default `2026-10-12T09:30:00-05:00`, override with the `NOW` env var).
- Approval thresholds live in `rules.yaml`. Never hard-code them in Python.
- Never write to SAP or the reporting database. Everything under `data/` is read-only: open files there only for reading, and never point `DATABASE_PATH` / `OUTPUT_PATH` inside it (enforced in `app/config.py`). Load the reporting export via `app.reporting.get_reporting_data()`.
