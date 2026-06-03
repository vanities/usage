#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["rich>=13.7"]
# ///
"""usage — live plan limits + usage stats for Claude Code and Codex/ChatGPT.

A terminal dashboard for your AI coding usage:
  • Live plan limits (5-hour + weekly) with % used and reset times, for both
    Claude (Max/Pro) and Codex/ChatGPT — straight from the providers.
  • Per-model token & cost breakdowns from local session logs (`--all`).

Live limits use the same signals the official tools use:
  Claude  the `anthropic-ratelimit-unified-*` headers returned on any
          /v1/messages call (a 1-token probe), via $CLAUDE_CODE_OAUTH_TOKEN.
  Codex   GET chatgpt.com/backend-api/codex/usage, via the OAuth token Codex
          or Hermes keep in ~/.hermes / ~/.codex (used read-only).

Usage history is read from local logs:
  Claude  ~/.claude/projects/**/*.jsonl   (assistant message.usage)
  Codex   ~/.codex/sessions/**/rollout-*.jsonl

Costs are *estimated API-equivalent* (per-million-token rates) — notional if
you're on a subscription. Override pricing/caps via
~/.config/usage/{pricing,limits}.json (see --dump-pricing).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ── Pricing (USD per 1,000,000 tokens) ──────────────────────────────────────
# Matched by substring of the model name, longest family wins.
DEFAULT_CLAUDE_RATES = {
    # family : input, output, cache-read, cache-write-5m, cache-write-1h
    "opus":   {"in": 15.0, "out": 75.0, "cread": 1.50, "cw5": 18.75, "cw1": 30.0},
    "sonnet": {"in": 3.0,  "out": 15.0, "cread": 0.30, "cw5": 3.75,  "cw1": 6.0},
    "haiku":  {"in": 1.0,  "out": 5.0,  "cread": 0.10, "cw5": 1.25,  "cw1": 2.0},
}
DEFAULT_OPENAI_RATES = {
    # family : input, output (incl. reasoning), cached-input
    "gpt-5": {"in": 1.25, "out": 10.0, "cached": 0.125},
}
CLAUDE_FALLBACK = "sonnet"   # used if a Claude model matches no family
OPENAI_FALLBACK = "gpt-5"    # used if an OpenAI model matches no family

CLAUDE_COLOR = "#d97757"     # Anthropic clay
CODEX_COLOR = "#10a37f"      # OpenAI green
BARS = "▁▂▃▄▅▆▇█"


# ── small helpers ────────────────────────────────────────────────────────────
def fmt_cost(x: float) -> str:
    return f"${x:,.2f}"


def fmt_tok(n: float) -> str:
    n = int(n)
    if n >= 1_000_000_000:
        return f"{n / 1e9:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1e6:.2f}M"
    if n >= 1_000:
        return f"{n / 1e3:.1f}K"
    return str(n)


def parse_ts(s: str | None):
    """ISO-8601 (often ...Z) -> local-tz aware datetime, or None."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


def fmt_reset(epoch: float | None) -> str:
    """Countdown + local clock time, e.g. '4.9h · 10:48pm' or '2.1d · Thu 3pm'."""
    if not epoch:
        return ""
    d = float(epoch) - time.time()
    if d <= 0:
        return "now"
    cd = (f"{int(d // 60)}m" if d < 3600
          else f"{d / 3600:.1f}h" if d < 86400
          else f"{d / 86400:.1f}d")
    dt = datetime.fromtimestamp(float(epoch)).astimezone()
    hour = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    when = (f"{hour}:{dt.minute:02d}{ampm}" if d < 86400
            else f"{dt.strftime('%a')} {hour}{ampm}")
    return f"{cd} · {when}"


def spark(values: list[float]) -> str:
    if not values:
        return ""
    mx = max(values)
    if mx <= 0:
        return BARS[0] * len(values)
    return "".join(BARS[min(len(BARS) - 1, int(v / mx * (len(BARS) - 1)))] for v in values)


def pick(rates: dict, model: str, fallback: str) -> dict:
    m = (model or "").lower()
    best, best_len = None, -1
    for fam in rates:
        if fam in m and len(fam) > best_len:
            best, best_len = fam, len(fam)
    return rates[best] if best else rates[fallback]


def load_pricing(override_path: Path | None):
    claude = {k: dict(v) for k, v in DEFAULT_CLAUDE_RATES.items()}
    openai = {k: dict(v) for k, v in DEFAULT_OPENAI_RATES.items()}
    path = override_path or (Path.home() / ".config" / "usage" / "pricing.json")
    if path.exists():
        try:
            data = json.loads(path.read_text())
            for fam, r in (data.get("claude") or {}).items():
                claude.setdefault(fam, {}).update(r)
            for fam, r in (data.get("openai") or {}).items():
                openai.setdefault(fam, {}).update(r)
        except (json.JSONDecodeError, OSError) as e:
            print(f"warning: ignoring bad pricing file {path}: {e}", file=sys.stderr)
    return claude, openai


def new_acc():
    return defaultdict(lambda: {"in": 0, "out": 0, "cr": 0, "cw": 0, "cost": 0.0, "n": 0})


def load_limits(override_path: Path | None):
    """Optional plan caps so Claude windows render as real gauges.

    ~/.config/usage/limits.json:
      {"claude": {"session_tokens": 2.0e8, "weekly_tokens": 1.0e9},
       "codex":  {"session_tokens": ...,   "weekly_tokens": ...}}
    """
    path = override_path or (Path.home() / ".config" / "usage" / "limits.json")
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            print(f"warning: ignoring bad limits file {path}: {e}", file=sys.stderr)
    return {}


# ── Live Codex limits via the ChatGPT backend ────────────────────────────────
# codex 0.130 no longer writes rate limits to `codex exec` rollouts, so for a
# live reading we hit the same endpoint the CLI/app use, authenticating with the
# OAuth token in ~/.codex/auth.json (refreshing it if expired — tokens rotate,
# so the new one is persisted back, exactly as codex itself does).
CODEX_AUTH = Path.home() / ".codex" / "auth.json"
HERMES_AUTH = Path.home() / ".hermes" / "auth.json"   # Hermes' pooled creds
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"   # Codex CLI public client
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/codex/usage"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_PROBE_MODEL = "claude-haiku-4-5-20251001"   # cheap 1-token probe to read limit headers


def _http_json(url, headers, body=None, timeout=25):
    """GET (body=None) or POST a JSON body. Returns (status|None, parsed-dict)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method="POST" if data else "GET",
        headers={"Accept": "application/json", "User-Agent": "codex_cli_rs", **headers})
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except (json.JSONDecodeError, ValueError):
            return e.code, {}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, {"error": {"message": str(e)}}


def _refresh_codex_token(auth: dict):
    """Exchange the refresh_token for a fresh access token, persisting the
    rotated tokens back to auth.json (backup once). Returns (access|None, err)."""
    tok = auth.get("tokens") or {}
    rt = tok.get("refresh_token")
    if not rt:
        return None, "no refresh_token in auth.json"
    code, body = _http_json(OAUTH_TOKEN_URL, {}, body={
        "client_id": OAUTH_CLIENT_ID, "grant_type": "refresh_token",
        "refresh_token": rt, "scope": "openid profile email"})
    if code != 200:
        err = body.get("error") or {}
        return None, (err.get("code") or err.get("message") or f"HTTP {code}")
    bak = CODEX_AUTH.with_name("auth.json.usage-bak")
    if not bak.exists():
        try:
            shutil.copy2(CODEX_AUTH, bak)
        except OSError:
            pass
    tok["access_token"] = body["access_token"]
    if body.get("refresh_token"):
        tok["refresh_token"] = body["refresh_token"]
    if body.get("id_token"):
        tok["id_token"] = body["id_token"]
    auth["tokens"] = tok
    auth["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    try:
        tmp = CODEX_AUTH.with_name("auth.json.tmp")
        tmp.write_text(json.dumps(auth, indent=2))
        tmp.replace(CODEX_AUTH)
    except OSError as e:
        print(f"  live: refreshed token but could not save it ({e})", file=sys.stderr)
    return body["access_token"], None


def normalize_usage(body: dict):
    """Map the /codex/usage response onto {primary, secondary} windows with
    used_percent / window_minutes / resets_at. The live shape is
    {plan_type, rate_limit:{primary_window, secondary_window:{used_percent,
    limit_window_seconds, reset_at}}}; tolerant of field-name drift."""
    src = body
    for k in ("rate_limit", "rate_limits", "usage", "limits"):
        if isinstance(body.get(k), dict):
            src = body[k]
            break

    def win(d):
        if not isinstance(d, dict):
            return None
        up = next((d[k] for k in ("used_percent", "usage_percent", "utilization", "used")
                   if d.get(k) is not None), None)
        if up is None:
            return None
        wm = next((d[k] for k in ("window_minutes", "window_size_minutes")
                   if d.get(k) is not None), None)
        if wm is None and d.get("limit_window_seconds") is not None:
            wm = d["limit_window_seconds"] / 60
        ra = next((d[k] for k in ("reset_at", "resets_at") if d.get(k) is not None), None)
        if ra is None:
            secs = next((d[k] for k in ("reset_after_seconds", "resets_in_seconds", "resets_in")
                         if d.get(k) is not None), None)
            if secs is not None:
                ra = time.time() + float(secs)
        return {"used_percent": float(up), "window_minutes": wm, "resets_at": ra}

    out = {}
    p = win(src.get("primary") or src.get("primary_window"))
    s = win(src.get("secondary") or src.get("secondary_window"))
    if p:
        out["primary"] = p
    if s:
        out["secondary"] = s
    if out and body.get("plan_type"):
        out["_plan"] = body["plan_type"]
    return out or None


def _codex_token_candidates():
    """OAuth tokens for the ChatGPT/codex backend, best first:
      (label, access_token, account_id, auth_obj_for_refresh|None)
    Hermes' pooled creds are used READ-ONLY (auth=None) — we never rotate the
    tokens an actively-running Hermes depends on. The codex-CLI copy is ours to
    refresh+persist (auth=its parsed json)."""
    cands = []
    try:
        h = json.loads(HERMES_AUTH.read_text())
        acct = (((h.get("providers") or {}).get("openai-codex") or {}).get("tokens") or {}).get("account_id")
        for c in (h.get("credential_pool") or {}).get("openai-codex") or []:
            if c.get("access_token"):
                cands.append(("hermes", c["access_token"], acct or c.get("account_id"), None))
    except (OSError, json.JSONDecodeError):
        pass
    try:
        a = json.loads(CODEX_AUTH.read_text())
        t = a.get("tokens") or {}
        if t.get("access_token"):
            cands.append(("codex", t["access_token"], t.get("account_id"), a))
    except (OSError, json.JSONDecodeError):
        pass
    return cands


def fetch_codex_usage_live():
    """Hit the live ChatGPT usage endpoint with whatever fresh OAuth token is on
    disk (Hermes' openai-codex creds first, then codex CLI). Returns
    (rate_limits, now, raw) or None (printing the reason)."""
    cands = _codex_token_candidates()
    if not cands:
        print("  live: no openai-codex token in ~/.hermes or ~/.codex — run `hermes login`",
              file=sys.stderr)
        return None
    last = ""
    for label, access, acct, auth in cands:
        if not acct:
            last = f"{label}: no account_id"
            continue

        def call(at):
            return _http_json(CODEX_USAGE_URL,
                              {"Authorization": f"Bearer {at}", "ChatGPT-Account-Id": acct})

        code, body = call(access)
        if code == 401 and auth is not None:   # only the codex-CLI copy is ours to rotate
            access, err = _refresh_codex_token(auth)
            if not access:
                last = f"{label}: refresh failed ({err})"
                continue
            code, body = call(access)
        if code == 200:
            rl = normalize_usage(body)
            if rl:
                return rl, datetime.now().astimezone(), body
            last = f"{label}: response not recognized (see `usage --codex-usage-raw`)"
        else:
            last = f"{label}: HTTP {code} {(body.get('error') or {}).get('message', '')[:80]}"
    print(f"  live: {last or 'usage fetch failed'} — try `hermes login` to refresh openai-codex",
          file=sys.stderr)
    return None


def _claude_oauth_token():
    """The Claude Code OAuth token (sk-ant-oat…) — from the env Claude Code
    itself uses, falling back to the export in the shell rc files. It's a
    setup-token (user:inference): enough to read the unified rate-limit response
    headers below, though not the user:profile-only /api/oauth/usage endpoint."""
    t = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if t:
        return t
    for rc in (".zshrc", ".zshenv", ".bashrc", ".bash_profile", ".profile"):
        try:
            m = re.search(r'CLAUDE_CODE_OAUTH_TOKEN\s*=\s*["\']?(sk-ant-[A-Za-z0-9_\-]+)',
                          (Path.home() / rc).read_text())
            if m:
                return m.group(1)
        except OSError:
            pass
    return None


def fetch_claude_usage_live():
    """Live Claude 5h/weekly limits. Anthropic returns them as
    `anthropic-ratelimit-unified-{5h,7d}-{utilization,reset}` headers on any
    /v1/messages response, so we send a 1-token probe and read the headers —
    works with the ordinary Claude Code OAuth token (no user:profile / Keychain /
    login needed). Returns (rate_limits, now, headers) or None. The probe costs
    ~nothing and barely registers against the limits it reports."""
    tok = _claude_oauth_token()
    if not tok:
        return None
    body = json.dumps({"model": CLAUDE_PROBE_MODEL, "max_tokens": 1,
                       "messages": [{"role": "user", "content": "."}]}).encode()
    req = urllib.request.Request(ANTHROPIC_MESSAGES_URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {tok}", "anthropic-version": "2023-06-01",
        "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json",
        "User-Agent": "claude-code/2.1.161"})
    try:
        hdrs = urllib.request.urlopen(req, timeout=20).headers
    except urllib.error.HTTPError as e:
        hdrs = e.headers          # rate-limit headers ride on error responses too
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    def win(prefix, mins):
        u = hdrs.get(f"anthropic-ratelimit-unified-{prefix}-utilization")
        if u is None:
            return None
        reset = hdrs.get(f"anthropic-ratelimit-unified-{prefix}-reset")
        return {"used_percent": float(u) * 100, "window_minutes": mins,
                "resets_at": float(reset) if reset else None}

    rl = {}
    p, s = win("5h", 300), win("7d", 10080)
    if p:
        rl["primary"] = p
    if s:
        rl["secondary"] = s
    return (rl, datetime.now().astimezone(), dict(hdrs)) if rl else None


# rolling-window cutoff: keep timestamped events from the last 8 days so we can
# compute the current 5-hour and 7-day burn without holding every event.
NOW = datetime.now().astimezone()
RECENT_CUTOFF = NOW - timedelta(days=8)


def window_sums(recent: list):
    """recent = [(dt, cost, tokens)] -> {'5h': (cost, tok), '7d': (cost, tok)}."""
    h5, d7 = NOW - timedelta(hours=5), NOW - timedelta(days=7)
    out = {"5h": [0.0, 0], "7d": [0.0, 0]}
    for dt, cost, tok in recent:
        if dt >= d7:
            out["7d"][0] += cost; out["7d"][1] += tok
        if dt >= h5:
            out["5h"][0] += cost; out["5h"][1] += tok
    return out


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


# ── Claude ───────────────────────────────────────────────────────────────────
def parse_claude(root: Path, rates: dict, on_file=None, recent_only=False):
    """recent_only restricts the scan to files modified in the last ~8 days —
    enough for the 5h/weekly burn windows, ~30x less I/O than the full history
    (used for the default limits view; --all/--json do the full scan)."""
    by_model = new_acc()
    by_day = defaultdict(lambda: {"cost": 0.0, "tok": 0})
    recent = []
    seen = set()
    sessions = set()
    first = last = None
    files = sorted(root.rglob("*.jsonl")) if root.exists() else []
    if recent_only:
        cutoff = RECENT_CUTOFF.timestamp()
        files = [f for f in files if _mtime(f) >= cutoff]
    for i, fp in enumerate(files):
        if on_file:
            on_file(i + 1, len(files), "claude")
        try:
            fh = fp.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"usage"' not in line:           # cheap gate: only assistant turns
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("type") != "assistant":
                    continue
                msg = d.get("message") or {}
                model = msg.get("model")
                u = msg.get("usage")
                if not u or not model or model == "<synthetic>":
                    continue
                key = (msg.get("id") or d.get("uuid"), d.get("requestId"))
                if key in seen:
                    continue
                seen.add(key)

                inp = u.get("input_tokens", 0) or 0
                out = u.get("output_tokens", 0) or 0
                cr = u.get("cache_read_input_tokens", 0) or 0
                cw = u.get("cache_creation_input_tokens", 0) or 0
                r = pick(rates, model, CLAUDE_FALLBACK)
                cost = inp / 1e6 * r["in"] + out / 1e6 * r["out"] + cr / 1e6 * r["cread"]
                cc = u.get("cache_creation") or {}
                w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
                if w5 is not None or w1 is not None:
                    cost += (w5 or 0) / 1e6 * r["cw5"] + (w1 or 0) / 1e6 * r["cw1"]
                else:
                    cost += cw / 1e6 * r["cw5"]

                a = by_model[model]
                a["in"] += inp; a["out"] += out; a["cr"] += cr; a["cw"] += cw
                a["cost"] += cost; a["n"] += 1

                if d.get("sessionId"):
                    sessions.add(d["sessionId"])
                ts = parse_ts(d.get("timestamp"))
                if ts:
                    day = ts.date()
                    tok = inp + out + cr + cw
                    by_day[day]["cost"] += cost
                    by_day[day]["tok"] += tok
                    first = ts if first is None or ts < first else first
                    last = ts if last is None or ts > last else last
                    if ts >= RECENT_CUTOFF:
                        recent.append((ts, cost, tok))
    return {
        "by_model": dict(by_model), "by_day": dict(by_day), "recent": recent,
        "sessions": len(sessions), "first": first, "last": last,
    }


# ── Codex ────────────────────────────────────────────────────────────────────
def parse_codex(root: Path, rates: dict, on_file=None):
    by_model = new_acc()
    by_day = defaultdict(lambda: {"cost": 0.0, "tok": 0})
    recent = []
    sessions = 0
    first = last = None
    best_rl = None            # (event_ts, rate_limits) — most recent across all rollouts
    files = sorted(root.rglob("rollout-*.jsonl")) if root.exists() else []
    for i, fp in enumerate(files):
        if on_file:
            on_file(i + 1, len(files), "codex")
        try:
            fh = fp.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        cur_model = OPENAI_FALLBACK
        had_usage = False
        with fh:
            for line in fh:
                if '"model"' in line and '"turn_context"' in line:
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    m = (d.get("payload") or {}).get("model")
                    if m:
                        cur_model = m
                    continue
                if '"token_count"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = d.get("payload") or {}
                if payload.get("type") != "token_count":
                    continue
                info = payload.get("info") or {}
                if payload.get("rate_limits"):
                    rts = parse_ts(d.get("timestamp"))
                    if rts and (best_rl is None or rts > best_rl[0]):
                        best_rl = (rts, payload["rate_limits"])
                last_u = info.get("last_token_usage")   # per-turn delta
                if not last_u:
                    continue
                inp = last_u.get("input_tokens", 0) or 0
                cached = last_u.get("cached_input_tokens", 0) or 0
                out = last_u.get("output_tokens", 0) or 0
                if inp == 0 and out == 0:
                    continue
                r = pick(rates, cur_model, OPENAI_FALLBACK)
                cost = (max(inp - cached, 0) / 1e6 * r["in"]
                        + cached / 1e6 * r["cached"]
                        + out / 1e6 * r["out"])

                a = by_model[cur_model]
                a["in"] += inp; a["cr"] += cached; a["out"] += out
                a["cost"] += cost; a["n"] += 1
                had_usage = True

                ts = parse_ts(d.get("timestamp"))
                if ts:
                    day = ts.date()
                    tok = inp + out
                    by_day[day]["cost"] += cost
                    by_day[day]["tok"] += tok
                    first = ts if first is None or ts < first else first
                    last = ts if last is None or ts > last else last
                    if ts >= RECENT_CUTOFF:
                        recent.append((ts, cost, tok))
        if had_usage:
            sessions += 1
    # snapshot = the most recent rate_limits event found in any rollout, dated by
    # that event (NOT the newest file — a fresh exec session has no rate limits).
    return {
        "by_model": dict(by_model), "by_day": dict(by_day), "recent": recent,
        "sessions": sessions, "first": first, "last": last,
        "rate_limits": best_rl[1] if best_rl else None,
        "rate_limits_at": best_rl[0] if best_rl else None,
    }


# ── aggregation over days ────────────────────────────────────────────────────
def period_sums(by_day: dict):
    today = datetime.now().astimezone().date()
    d7, d30 = today - timedelta(days=6), today - timedelta(days=29)
    out = {"Today": 0.0, "7 days": 0.0, "30 days": 0.0, "All time": 0.0}
    for day, v in by_day.items():
        c = v["cost"]
        out["All time"] += c
        if day >= d30:
            out["30 days"] += c
        if day >= d7:
            out["7 days"] += c
        if day == today:
            out["Today"] += c
    return out


def grand_total(prov: dict) -> float:
    return sum(m["cost"] for m in prov["by_model"].values())


# ── rendering ─────────────────────────────────────────────────────────────────
def render(claude, codex, daily_days: int, limits: dict, full: bool):
    from rich import box
    from rich.columns import Columns
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text

    console = Console()
    blocks = []

    def hbar(pct, width=22):
        pct = max(0.0, min(pct, 100.0))
        filled = int(round(pct / 100 * width))
        return "█" * filled + "░" * (width - filled)

    def thr_color(pct, base):
        return "red" if pct >= 85 else "yellow3" if pct >= 60 else base

    def summary_panel(name, color, prov, money_unit="$"):
        tot = grand_total(prov)
        tin = sum(m["in"] for m in prov["by_model"].values())
        tout = sum(m["out"] for m in prov["by_model"].values())
        tcr = sum(m["cr"] for m in prov["by_model"].values())
        tcw = sum(m["cw"] for m in prov["by_model"].values())
        msgs = sum(m["n"] for m in prov["by_model"].values())
        first, last = prov.get("first"), prov.get("last")
        span = ""
        if first and last:
            days = (last.date() - first.date()).days + 1
            span = f"{first:%b %d} → {last:%b %d}  ·  {days}d"
        t = Text()
        t.append(f"{fmt_cost(tot)}\n", style=f"bold {color}")
        t.append("est. API-equivalent\n\n", style="dim italic")
        t.append(f"{prov['sessions']:,} sessions   {msgs:,} turns\n", style="white")
        t.append(f"in {fmt_tok(tin)}   out {fmt_tok(tout)}\n", style="dim")
        cache_line = f"cache rd {fmt_tok(tcr)}"
        if tcw:
            cache_line += f"   wr {fmt_tok(tcw)}"
        t.append(cache_line + "\n", style="dim")
        if span:
            t.append(f"\n{span}", style="dim")
        return Panel(t, title=f"[bold {color}]{name}[/]", border_style=color,
                     box=box.ROUNDED, padding=(1, 2))

    # ── Windows & limits (always — this is the headline) ──────────────────
    WIN = [("5h", "5-hour", "session_tokens", "session_cost"),
           ("7d", "weekly", "weekly_tokens", "weekly_cost")]

    def burn_panel(name, color, prov, caps):
        sums = window_sums(prov.get("recent", []))
        caps = caps or {}
        any_cap = False
        body = Text()
        for key, label, tkey, ckey in WIN:
            cost, tok = sums[key]
            body.append(f"{label:<8}", style="white")
            body.append(f"{fmt_tok(tok):>9}", style=color)
            body.append(f"  {fmt_cost(cost):>10}", style="dim")
            ccap, tcap = caps.get(ckey), caps.get(tkey)
            pct = (cost / ccap * 100) if ccap else (tok / tcap * 100) if tcap else None
            if pct is not None:
                any_cap = True
                col = thr_color(pct, color)
                body.append("  ")
                body.append(hbar(pct, 14), style=col)
                body.append(f" {pct:3.0f}%", style=f"bold {col}")
            body.append("\n")
        title = "plan limits" if any_cap else "usage"
        sub = "vs your budget · now" if any_cap else "5h + 7-day burn · no limit data"
        return Panel(body, title=f"[bold {color}]{name} · {title}[/]",
                     subtitle=f"[dim]{sub}[/]", border_style=color,
                     box=box.ROUNDED, padding=(1, 2))

    def gauge_line(d, label, color):
        pct = float(d.get("used_percent", 0))
        w = int(d.get("window_minutes") or 0)
        wl = (f"{w // 1440}d" if w and w % 1440 == 0 else f"{w // 60}h" if w else "")
        col = thr_color(pct, color)
        rs = fmt_reset(d.get("resets_at"))
        t = Text()
        t.append(f"{label} ({wl})".ljust(14), style="white")
        t.append(hbar(pct), style=col)
        t.append(f" {pct:3.0f}%", style=f"bold {col}")
        if rs and rs != "now":
            t.append("  ↻ ", style="dim")
            t.append(rs, style=col)
        return t

    def limit_panel(name, color, rl, rl_at, plan=None):
        glines = [gauge_line(rl[k], lbl, color) for k, lbl in
                  (("primary", "session"), ("secondary", "weekly")) if rl.get(k)]
        if rl_at and (NOW - rl_at).total_seconds() < 600:
            sub = "[bold green]● live[/]" + (f"[dim] · {plan}[/]" if plan else "")
        elif rl_at and (NOW - rl_at).days >= 1:
            sub = f"[yellow3]⚠ as of {rl_at:%b %d} (stale)[/]"
        elif rl_at:
            sub = f"[dim]as of {rl_at:%b %d %H:%M}[/]"
        else:
            sub = "[dim]live[/]"
        return Panel(Group(*glines), title=f"[bold {color}]{name} · plan limits[/]",
                     subtitle=sub, border_style=color, box=box.ROUNDED, padding=(1, 2))

    wpanels = []
    crl = claude.get("rate_limits")
    if crl and (crl.get("primary") or crl.get("secondary")):
        wpanels.append(limit_panel("CLAUDE", CLAUDE_COLOR, crl, claude.get("rate_limits_at")))
    elif claude.get("recent") or claude["by_model"]:
        wpanels.append(burn_panel("CLAUDE", CLAUDE_COLOR, claude, (limits or {}).get("claude")))

    krl, krl_at = codex.get("rate_limits"), codex.get("rate_limits_at")
    if krl and (krl.get("primary") or krl.get("secondary")):
        wpanels.append(limit_panel("CODEX", CODEX_COLOR, krl, krl_at, krl.get("_plan")))
    elif codex["by_model"]:
        wpanels.append(burn_panel("CODEX", CODEX_COLOR, codex, (limits or {}).get("codex")))

    if wpanels:
        blocks.append(Columns(wpanels, equal=True, expand=True))
        if krl and krl_at and (NOW - krl_at).days >= 1:
            blocks.append(Text("  Codex limits are stale (live fetch failed) — "
                               "run `hermes login` to refresh the openai-codex token",
                               style="dim italic"))
        if not crl and (claude.get("recent") or claude["by_model"]) and not (limits or {}).get("claude"):
            blocks.append(Text(
                '  Claude shows 7-day token burn (live % needs a fresh `claude` login); '
                'set ~/.config/usage/limits.json {"claude":{"weekly_tokens":1e9}} to gauge vs your cap',
                style="dim italic"))

    # per-model: Claude
    def model_table(title, color, prov, kind):
        tbl = Table(title=title, title_style=f"bold {color}", box=box.SIMPLE_HEAD,
                    header_style=f"bold {color}", expand=True, title_justify="left")
        tbl.add_column("model", style="white", no_wrap=True)
        tbl.add_column("turns", justify="right", style="dim")
        if kind == "claude":
            tbl.add_column("input", justify="right")
            tbl.add_column("output", justify="right")
            tbl.add_column("cache rd", justify="right")
            tbl.add_column("cache wr", justify="right")
        else:
            tbl.add_column("input", justify="right")
            tbl.add_column("cached", justify="right")
            tbl.add_column("output", justify="right")
        tbl.add_column("cost", justify="right", style=f"bold {color}")
        for model, a in sorted(prov["by_model"].items(), key=lambda kv: -kv[1]["cost"]):
            short = model.replace("claude-", "").replace("-20251001", "")
            row = [short, f"{a['n']:,}"]
            if kind == "claude":
                row += [fmt_tok(a["in"]), fmt_tok(a["out"]), fmt_tok(a["cr"]), fmt_tok(a["cw"])]
            else:
                row += [fmt_tok(a["in"]), fmt_tok(a["cr"]), fmt_tok(a["out"])]
            row.append(fmt_cost(a["cost"]))
            tbl.add_row(*row)
        return tbl

    # ── full usage breakdown (only with --all) ────────────────────────────
    if full and claude["by_model"]:
        blocks.append(summary_panel("CLAUDE CODE", CLAUDE_COLOR, claude))
        blocks.append(model_table("Claude — by model", CLAUDE_COLOR, claude, "claude"))

        cp = period_sums(claude["by_day"])
        pt = Table(title="Claude — by period", title_style="bold", box=box.SIMPLE_HEAD,
                   header_style="bold", expand=True, title_justify="left")
        pt.add_column("period", style="white")
        pt.add_column("est. cost", justify="right", style=f"bold {CLAUDE_COLOR}")
        pt.add_column("tokens", justify="right", style="dim")
        cd = {p: 0 for p in cp}
        today = datetime.now().astimezone().date()
        for day, v in claude["by_day"].items():
            for p, lo in (("Today", today), ("7 days", today - timedelta(days=6)),
                          ("30 days", today - timedelta(days=29)), ("All time", today.min)):
                if day >= lo:
                    cd[p] += v.get("tok", 0)
        for p in ("Today", "7 days", "30 days", "All time"):
            pt.add_row(p, fmt_cost(cp[p]), fmt_tok(cd[p]))
        blocks.append(pt)

        days = sorted(claude["by_day"])[-daily_days:]
        if days:
            dt = Table(title=f"Claude — last {len(days)} active days", title_style="bold",
                       box=box.SIMPLE_HEAD, header_style="bold", expand=True, title_justify="left")
            dt.add_column("date", style="white", no_wrap=True)
            dt.add_column("est. cost", justify="right", style=CLAUDE_COLOR)
            dt.add_column("tokens", justify="right", style="dim")
            series = []
            for day in days:
                v = claude["by_day"].get(day, {})
                series.append(v.get("cost", 0.0))
                dt.add_row(f"{day:%a %m-%d}", fmt_cost(v.get("cost", 0.0)), fmt_tok(v.get("tok", 0)))
            trend = Text("\n  trend  ", style="dim")
            trend.append(spark(series), style=CLAUDE_COLOR)
            trend.append("  (oldest → newest)", style="dim italic")
            blocks.append(Group(dt, trend))

        # Codex live extras: per-model limits, credits, plan
        raw = codex.get("live_raw") or {}
        addl, cred = raw.get("additional_rate_limits") or [], raw.get("credits") or {}
        if addl or cred:
            ex = Text()
            if cred:
                ex.append("credits  ", style="white")
                ex.append("unlimited" if cred.get("unlimited")
                          else f"{cred.get('balance', '0')}"
                          + (" ⚠ overage reached" if cred.get("overage_limit_reached") else ""),
                          style="dim")
            for a in addl:
                w = (a.get("rate_limit") or {}).get("secondary_window") or {}
                up = w.get("used_percent")
                if up is None:
                    continue
                ex.append(f"\n{(a.get('limit_name') or a.get('metered_feature') or 'extra')[:24]:<24}",
                          style="white")
                ex.append(hbar(float(up), 14), style=thr_color(float(up), CODEX_COLOR))
                ex.append(f" {up:.0f}% wk", style=f"bold {CODEX_COLOR}")
            blocks.append(Panel(ex, title=f"[bold {CODEX_COLOR}]CODEX · extra limits[/]",
                                border_style=CODEX_COLOR, box=box.ROUNDED, padding=(1, 2)))

    console.print()
    console.print(Rule("[bold]AI USAGE[/]", style="dim"))
    console.print()
    for b in blocks:
        console.print(b)
        console.print()
    if full and claude["by_model"]:
        foot = Text()
        foot.append("  CLAUDE TOTAL  ", style="bold reverse")
        foot.append(f"  {fmt_cost(grand_total(claude))}  ", style="bold")
        foot.append("est. API-equivalent · OpenAI usage → `hermes insights`", style="dim italic")
        console.print(foot)
    elif not full:
        console.print(Text("  limits view · `usage --all` for the full usage breakdown",
                           style="dim italic"))
    console.print()


def to_jsonable(prov):
    win = window_sums(prov.get("recent", []))
    rl_at = prov.get("rate_limits_at")
    return {
        "sessions": prov["sessions"],
        "first": prov["first"].isoformat() if prov.get("first") else None,
        "last": prov["last"].isoformat() if prov.get("last") else None,
        "total_cost": grand_total(prov),
        "by_model": {m: {**a} for m, a in prov["by_model"].items()},
        "by_day": {str(d): v for d, v in sorted(prov["by_day"].items())},
        "windows": {k: {"cost": v[0], "tokens": v[1]} for k, v in win.items()},
        "rate_limits": prov.get("rate_limits"),
        "rate_limits_at": rl_at.isoformat() if rl_at else None,
    }


def main():
    ap = argparse.ArgumentParser(
        prog="usage", description="Fancy local usage stats for Claude Code + Codex.")
    ap.add_argument("-a", "--all", action="store_true",
                    help="full usage breakdown (default shows a focused limits view)")
    ap.add_argument("--daily", type=int, default=14, metavar="N",
                    help="recent active days in the --all daily table (default 14)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of the dashboard")
    ap.add_argument("--offline", action="store_true",
                    help="skip the live ChatGPT limits check; use the last on-disk snapshot")
    ap.add_argument("-r", "--refresh", action="store_true", help=argparse.SUPPRESS)  # live is default
    ap.add_argument("--no-claude", action="store_true", help="skip Claude Code logs")
    ap.add_argument("--no-codex", action="store_true", help="skip Codex logs")
    ap.add_argument("--claude-dir", type=Path, default=Path.home() / ".claude" / "projects")
    ap.add_argument("--codex-dir", type=Path, default=Path.home() / ".codex" / "sessions")
    ap.add_argument("--pricing", type=Path, default=None, help="path to a pricing.json override")
    ap.add_argument("--limits", type=Path, default=None, help="path to a limits.json override")
    ap.add_argument("--dump-pricing", action="store_true",
                    help="print the active pricing table as JSON and exit")
    ap.add_argument("--codex-usage-raw", action="store_true",
                    help="print the raw Codex /usage API response and exit (debug)")
    args = ap.parse_args()

    claude_rates, openai_rates = load_pricing(args.pricing)
    limits = load_limits(args.limits)
    if args.dump_pricing:
        print(json.dumps({"claude": claude_rates, "openai": openai_rates}, indent=2))
        return

    if args.codex_usage_raw:
        live = fetch_codex_usage_live()
        print(json.dumps(live[2] if live else {"error": "no live usage — see messages above"},
                         indent=2))
        return

    progress = None
    if not args.json and sys.stderr.isatty():
        def progress(i, n, which):
            print(f"\r\033[2K  scanning {which} … {i}/{n}", end="", file=sys.stderr, flush=True)

    empty = {"by_model": {}, "by_day": {}, "recent": [], "sessions": 0, "first": None, "last": None}
    recent_only = not (args.all or args.json)   # default limits view only needs recent burn
    claude = (dict(empty) if args.no_claude
              else parse_claude(args.claude_dir, claude_rates, progress, recent_only=recent_only))
    codex = (dict(empty, rate_limits=None, rate_limits_at=None) if args.no_codex
             else parse_codex(args.codex_dir, openai_rates, progress))
    if progress:
        print("\r\033[2K", end="", file=sys.stderr, flush=True)

    if not args.offline:
        if not args.no_claude:
            cl = fetch_claude_usage_live()
            if cl:
                claude["rate_limits"], claude["rate_limits_at"], claude["live_raw"] = cl
        if not args.no_codex:
            live = fetch_codex_usage_live()
            if live:
                codex["rate_limits"], codex["rate_limits_at"], codex["live_raw"] = live

    if args.json:
        print(json.dumps({"claude": to_jsonable(claude), "codex": to_jsonable(codex),
                          "total_cost": grand_total(claude) + grand_total(codex)}, indent=2))
        return

    if not claude["by_model"] and not codex["by_model"]:
        print("No usage found. Checked:\n  "
              f"{args.claude_dir}\n  {args.codex_dir}", file=sys.stderr)
        sys.exit(1)
    render(claude, codex, args.daily, limits, args.all)


if __name__ == "__main__":
    main()
