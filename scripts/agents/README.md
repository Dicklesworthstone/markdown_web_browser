# Agent Starter Scripts

These Typer CLIs reuse the main `scripts/mdwb_cli.py` plumbing (settings, HTTP
client, polling) so you can compose lightweight automations without re-implementing
auth or job orchestration.

## Available commands

- `summarize_article`: capture (or reuse via `--job-id`) and print the first *N*
  sentences of the resulting Markdown.
- `generate_todos`: capture/reuse and emit TODO-style bullets (checkboxes, bullet
  lists, headings such as “Next Steps” or “Action Items”). Supports `--json`.

Both starters use the same extractors as the public `/jobs/{id}/summary` and
`/jobs/{id}/todos` endpoints. Summaries select article sentences; task extraction
keeps unfinished checkboxes, explicit task markers, and lists under action
headings. Completed tasks, ordinary descriptive paragraphs, generated metadata,
and fenced/indented examples are excluded from task output.

For automation that needs provenance and complete/partial/error status, use the
canonical commands instead of the starters' text-oriented output:

```bash
mdwb agent summarize job_abc123 --sentences 4
mdwb agent todos job_abc123 --limit 8
```

Each canonical response contains the same extracted text plus its original
Markdown SHA-256, exact source quotations and character offsets, and safe `cite`
continuations. A sentence/task can have several source spans around hidden link
destinations. Exit 0 means complete; exit 2 means partial coverage or more tasks
than the requested limit; exit 1 means an error or refusal. These are deterministic
extractors: they do not invent actions or infer conclusions from the source.

## Usage

```bash
# Summarize a fresh capture and persist the summary
uv run python -m scripts.agents.summarize_article summarize --url https://example.com --sentences 4 --out summary.txt

# Summarize an existing job id (skips capture)
uv run python -m scripts.agents.summarize_article summarize --job-id job_abc123 --out summary.txt

# Generate TODOs and emit JSON (saved to disk)
uv run python -m scripts.agents.generate_todos todos --url https://status.example --json --out todos.json

# Reuse a job, limit to 5 action items, and save newline text
uv run python -m scripts.agents.generate_todos todos --job-id job_abc123 --limit 5 --out todos.txt
```

All commands accept `--api-base`, `--http2/--no-http2`, `--profile`,
`--ocr-policy`, and `--out` just like the main CLI, and default to
`--reuse-session` so each command reuses a single HTTP client across submit /
poll / fetch. Disable it with `--no-reuse-session` if you need to isolate
connections. Credentials and defaults come from `.env` via `scripts/mdwb_cli.py`.
