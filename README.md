# usage

A fast terminal dashboard for your AI coding usage — **live plan limits** (5-hour + weekly, with % used and reset times) for both **Claude Code** and **Codex / ChatGPT**, plus per-model token & cost breakdowns from your local session logs.

```
─────────────────────────────── AI USAGE ───────────────────────────────

╭────────────── CLAUDE · plan limits ──────────────╮ ╭────────────── CODEX · plan limits ───────────────╮
│  session (5h)  █████░░░░░░░░░░░░  22%  ↻ 2.8h ·…  │ │  session (5h)  ██░░░░░░░░░░░░░░░   8%  ↻ 4.5h ·… │
│  weekly (7d)   ██████░░░░░░░░░░░  28%  ↻ Thu 6pm  │ │  weekly (7d)   ██████████░░░░░░░  46%  ↻ Sun 2pm │
╰───────────────────── ● live ─────────────────────╯ ╰──────────────── ● live · prolite ────────────────╯

  limits view · `usage --all` for the full usage breakdown
```

`usage` shows the limits at a glance; `usage --all` adds Claude's per-model / per-period / daily token & cost breakdown.

## Why

The official tools show this (Claude Code's `/usage`, Codex's `/status`) but only *inside* their own TUIs. `usage` puts **both** in one command you can run anywhere — no dashboards, no copy-paste, no waiting for a TUI.

## How the live limits work

Both numbers come from the **same signals the official clients use** — no scraping, no extra login:

- **Claude** — every `/v1/messages` response carries `anthropic-ratelimit-unified-5h-*` and `-7d-*` headers (utilization + reset). `usage` sends a 1-token probe with your `CLAUDE_CODE_OAUTH_TOKEN` and reads them. (The probe costs a few tokens and barely moves the gauge it reports.)
- **Codex / ChatGPT** — `GET https://chatgpt.com/backend-api/codex/usage` returns the 5h + weekly windows. `usage` authenticates with the OAuth token the Codex CLI / [Hermes](https://github.com/NousResearch) keep in `~/.hermes` or `~/.codex` (read-only — it never rotates your tokens).

If a live call can't be made (offline, or no token), it falls back to a usage view derived from your local logs.

## Install

Requires [`uv`](https://docs.astral.sh/uv/) (the script is self-contained — `uv` auto-installs its one dependency, `rich`).

```bash
git clone https://github.com/vanities/usage.git ~/git/usage
ln -s ~/git/usage/usage.py /usr/local/bin/usage   # or anywhere on your PATH
usage
```

No tokens are stored or required by `usage` itself — it reads whatever Claude Code / Codex already have on your machine, at runtime.

## Usage

```bash
usage                 # limits at a glance (both providers, live)
usage --all           # + full Claude per-model / period / daily breakdown
usage --offline       # skip live calls; use local logs only
usage --json          # machine-readable output
usage --no-codex      # / --no-claude — one provider only
usage --dump-pricing  # print the active price table
```

## Config (optional)

Drop JSON files in `~/.config/usage/`:

**`pricing.json`** — override per-million-token rates (USD):

```json
{
  "claude": { "opus": {"in": 15, "out": 75}, "haiku": {"in": 1, "out": 5} },
  "openai": { "gpt-5": {"in": 1.25, "out": 10, "cached": 0.125} }
}
```

**`limits.json`** — budget caps to gauge against when live limits aren't available (offline fallback):

```json
{ "claude": { "weekly_cost": 12000, "session_cost": 1200 } }
```

Use `*_cost` (USD) or `*_tokens` keys; cost wins if both are set.

## Notes

- Costs are **estimated API-equivalent** (per-million-token rates). On a Max / ChatGPT subscription these are notional — what the same tokens *would* cost on the metered API, not what you paid.
- Reads `~/.claude/projects/**/*.jsonl` (Claude) and `~/.codex/sessions/**/rollout-*.jsonl` (Codex). The default view only scans recent files; `--all` scans full history.
- macOS / Linux. The live endpoints are undocumented and may change.

## License

MIT © Adam Mischke
