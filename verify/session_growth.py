#!/usr/bin/env python3
"""Per-session context growth for Claude Code, computed from local transcripts.

Session length is a cost driver that model selection does not touch. Every turn
re-reads the transcript accumulated so far, so cache read cost compounds with
turn count. This report shows where that cost concentrates, per session, so the
sessions that grew past their task are visible.

Reads ~/.claude/projects/**/*.jsonl. Nothing is transmitted. No conversation
content is printed; output is aggregate numbers and truncated session ids.

Usage:
    python3 session_growth.py             # last 14 days
    python3 session_growth.py --days 30
    python3 session_growth.py --top 15    # rows in the largest-sessions table

Peak context approximates context occupancy at the session's largest request:
fresh input plus cache read plus cache write tokens on a single call. A session
writes several transcript files, including one per subagent run; they share a
session id and are aggregated back together here. Cost-equivalent applies
published API list rates to token counts; it is a comparison unit, not a bill.
"""
import argparse
import glob
import json
import os
from datetime import datetime, timedelta

# USD per million tokens (input, output, cache read), matched by model id
# prefix, most specific first. Cache read is priced per model because it is not
# a fixed multiple of input: Fable 5.1 reads at 0.025x and Opus 5.5 at 0.05x.
# Update when list prices change.
RATES = [
    ("claude-fable-5-2", (8.0, 40.0, 0.20)),
    ("claude-fable-5-1", (10.0, 50.0, 0.25)),
    ("claude-fable", (10.0, 50.0, 1.0)),
    ("claude-opus-5-6", (4.0, 20.0, 0.20)),
    ("claude-opus-5-5", (4.0, 20.0, 0.20)),
    ("claude-opus", (5.0, 25.0, 0.50)),
    ("claude-sonnet-5-6", (2.0, 10.0, 0.10)),
    ("claude-sonnet-5-5", (2.0, 10.0, 0.10)),
    ("claude-sonnet-5", (2.0, 10.0, 0.20)),
    ("claude-sonnet", (3.0, 15.0, 0.30)),
    ("claude-haiku-5-5", (0.10, 0.50, 0.01)),
    ("claude-haiku", (1.0, 5.0, 0.10)),
]
# Haiku 5.5 is priced by prompt size. The row above covers prompts up to
# 100,000 tokens; a longer prompt bills every token at these rates instead.
HAIKU_5_5_LONG = (0.50, 2.50, 0.05)
LONG_PROMPT_TOKENS = 100_000
TIERS = ("fable", "opus", "sonnet", "haiku")
# Cache writes, as multiples of the input rate. Claude Code writes mostly with
# the 1-hour TTL. Records without the TTL breakdown are priced as 5-minute.
CACHE_WRITE_5M_MULTIPLIER = 1.25
CACHE_WRITE_1H_MULTIPLIER = 2.0

TRANSCRIPT_ROOT = os.path.expanduser("~/.claude/projects")

MIN_TURNS = 3  # ignore trivial sessions


def prompt_tokens(usage):
    """Input side of one request: fresh input plus cache reads and cache writes."""
    usage = usage or {}
    return (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0))


def rates_of(model, usage=None):
    """(input, output, cache read) in USD per million tokens."""
    name = (model or "").lower()
    if name.startswith("claude-haiku-5-5") and prompt_tokens(usage) > LONG_PROMPT_TOKENS:
        return HAIKU_5_5_LONG
    for prefix, rates in RATES:
        if name.startswith(prefix):
            return rates
    return 0.0, 0.0, 0.0


def cache_write_cost(usage, rate_in):
    """USD for one message's cache writes, split by TTL where the record has it."""
    total = usage.get("cache_creation_input_tokens", 0)
    long_ttl = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
    return ((total - long_ttl) * CACHE_WRITE_5M_MULTIPLIER
            + long_ttl * CACHE_WRITE_1H_MULTIPLIER) * rate_in / 1e6


def first_sighting(record, seen):
    """True the first time a request's usage appears.

    Claude Code writes one transcript record per content block (thinking, text,
    each tool call), and every one of them repeats the full usage of the
    response. Summing usage per record counts each request two to three times.
    A request is identified by its message id and request id, across all files,
    since a forked or resumed session can copy earlier records. Records that
    carry neither id are kept.
    """
    message = record.get("message") or {}
    key = (message.get("id"), record.get("requestId"))
    if key == (None, None):
        return True
    if key in seen:
        return False
    seen.add(key)
    return True


def session_meta(path):
    """(start time, session id) for a transcript file.

    Two corrections live here. File mtime is not the session start: resuming an
    old session updates its mtime, which sorts long-lived sessions into the
    later period and manufactures growth that did not occur. And a transcript
    file is not a session: one session writes several files, including one per
    subagent run, so counting files understates session length by a factor that
    itself varies between periods. Both are bucketed from the records instead.
    """
    started = sid = None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if sid is None:
                    sid = record.get("sessionId")
                if started is None and record.get("timestamp"):
                    try:
                        started = (datetime
                                   .fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                                   .astimezone().replace(tzinfo=None))
                    except ValueError:
                        pass
                if started and sid:
                    break
    except OSError:
        pass
    if started is None:
        started = datetime.fromtimestamp(os.path.getmtime(path))
    return started, sid or path


def percentile(sorted_values, q):
    if not sorted_values:
        return 0
    index = min(len(sorted_values) - 1, int(round(q * (len(sorted_values) - 1))))
    return sorted_values[index]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args()

    cutoff = datetime.now() - timedelta(days=args.days)
    merged = {}
    seen = set()
    for path in glob.glob(os.path.join(TRANSCRIPT_ROOT, "**", "*.jsonl"), recursive=True):
        started, sid = session_meta(path)
        if started < cutoff:
            continue
        entry = merged.setdefault(sid, {"id": str(sid)[:8], "turns": 0, "cost": 0.0,
                                        "cread_cost": 0.0, "cread_tokens": 0, "peak": 0})
        try:
            handle = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                message = record.get("message") or {}
                usage = message.get("usage") or {}
                if not usage or not first_sighting(record, seen):
                    continue
                entry["turns"] += 1
                rate_in, rate_out, rate_read = rates_of(message.get("model"), usage)
                cread = usage.get("cache_read_input_tokens", 0)
                cwrite = usage.get("cache_creation_input_tokens", 0)
                fresh = usage.get("input_tokens", 0)
                entry["cread_tokens"] += cread
                entry["cread_cost"] += cread * rate_read / 1e6
                entry["cost"] += ((fresh * rate_in
                          + cread * rate_read
                          + usage.get("output_tokens", 0) * rate_out) / 1e6
                         + cache_write_cost(usage, rate_in))
                entry["peak"] = max(entry["peak"], fresh + cread + cwrite)

    sessions = [s for s in merged.values() if s["turns"] >= MIN_TURNS]

    if not sessions:
        print("No transcripts found in the window.")
        return

    total_cost = max(sum(s["cost"] for s in sessions), 1e-9)
    total_cread_cost = max(sum(s["cread_cost"] for s in sessions), 1e-9)
    turns_sorted = sorted(s["turns"] for s in sessions)
    peaks_sorted = sorted(s["peak"] for s in sessions)

    print("SESSION GROWTH, LAST %d DAYS" % args.days)
    print("sessions: %d (sessions under %d turns ignored)" % (len(sessions), MIN_TURNS))
    print("\n%-24s%10s%10s%10s" % ("", "p50", "p90", "max"))
    print("%-24s%10d%10d%10d"
          % ("turns per session", percentile(turns_sorted, 0.5),
             percentile(turns_sorted, 0.9), turns_sorted[-1]))
    print("%-24s%9.2fM%9.2fM%9.2fM"
          % ("peak context tokens", percentile(peaks_sorted, 0.5) / 1e6,
             percentile(peaks_sorted, 0.9) / 1e6, peaks_sorted[-1] / 1e6))

    by_cost = sorted(sessions, key=lambda s: s["cost"], reverse=True)
    decile = max(1, len(sessions) // 10)
    decile_cost = sum(s["cost"] for s in by_cost[:decile])
    p90_turns = percentile(turns_sorted, 0.9)
    long_cread = sum(s["cread_cost"] for s in sessions if s["turns"] >= p90_turns)

    print("\nCONCENTRATION")
    print("cache read share of cost-equivalent: %.1f%%" % (100 * total_cread_cost / total_cost))
    print("top %d sessions by cost hold %.1f%% of cost-equivalent"
          % (decile, 100 * decile_cost / total_cost))
    print("sessions of %d+ turns (p90) hold %.1f%% of cache read cost"
          % (p90_turns, 100 * long_cread / total_cread_cost))

    print("\nLARGEST SESSIONS BY COST-EQUIVALENT")
    print("%-10s%8s%12s%13s%10s%8s"
          % ("session", "turns", "peak ctx", "cache read", "cost", "share"))
    for s in by_cost[:args.top]:
        print("%-10s%8d%11.2fM%12.1fM%10.2f%7.1f%%"
              % (s["id"], s["turns"], s["peak"] / 1e6, s["cread_tokens"] / 1e6,
                 s["cost"], 100 * s["cost"] / total_cost))

    print("\nEvery turn re-reads the accumulated transcript. A session that has grown")
    print("past its task pays for its full history on every subsequent turn. Starting")
    print("a fresh session resets that cost to zero.")
    print("\nNot measured: whether long sessions carried context the work actually needed.")


if __name__ == "__main__":
    main()
