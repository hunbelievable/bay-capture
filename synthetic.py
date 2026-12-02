"""Synthetic (robot) sessions: windows of play driven by a swing bot, not a golfer.

The bot reports each session itself (POST /api/synthetic/start, /ping, /stop on
dashboard/api.py). Shots it sends are captured like real play: nothing in the log,
the wire or currentRound.dat tells them apart, so this table is the only record.
It is raw data, written as it happens: projector.py --replay never clears it.

A round is synthetic if its time span overlaps a session. A session the bot never
stopped (killed, PC froze) counts only up to its last ping plus GRACE, so it
cannot flag the real rounds that follow it.
Shared by dashboard/api.py and mcp/server.py; read-only apart from the API's writes.
"""
import json
from datetime import datetime, timedelta, timezone

GRACE = timedelta(minutes=2)   # the bot pings every minute while connected

SCHEMA = """
CREATE TABLE IF NOT EXISTS synthetic_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT,   -- what sent the shots, e.g. 'swing-bot'
    label      TEXT,   -- free text from the bot: the command or plan it ran
    detail     TEXT,   -- JSON from the bot, kept verbatim
    started_at TEXT,   -- UTC ISO, same format as raw_events.created_at
    last_seen  TEXT,   -- last start/ping
    ended_at   TEXT    -- NULL while open (or never stopped)
)
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ensure(conn):
    conn.execute(SCHEMA)
    conn.commit()


def start(conn, source, label=None, detail=None):
    """Open a session. An earlier one still open is closed at its last ping: one
    bot, one socket, so a new start means the old one is over."""
    ensure(conn)
    ts = now_iso()
    conn.execute("UPDATE synthetic_sessions SET ended_at = last_seen WHERE ended_at IS NULL")
    cur = conn.execute(
        "INSERT INTO synthetic_sessions (source, label, detail, started_at, last_seen) VALUES (?,?,?,?,?)",
        (source, label, json.dumps(detail) if detail is not None else None, ts, ts))
    conn.commit()
    return cur.lastrowid


def ping(conn, sid):
    ensure(conn)
    n = conn.execute("UPDATE synthetic_sessions SET last_seen = ? WHERE id = ? AND ended_at IS NULL",
                     (now_iso(), sid)).rowcount
    conn.commit()
    return n > 0


def stop(conn, sid=None):
    """Close one session, or every open one when sid is None."""
    ensure(conn)
    ts = now_iso()
    if sid is None:
        n = conn.execute("UPDATE synthetic_sessions SET ended_at = ?, last_seen = ? WHERE ended_at IS NULL",
                         (ts, ts)).rowcount
    else:
        n = conn.execute("UPDATE synthetic_sessions SET ended_at = ?, last_seen = ? WHERE id = ? AND ended_at IS NULL",
                         (ts, ts, sid)).rowcount
    conn.commit()
    return n


def _t(s):
    if not s:
        return None
    t = datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def windows(cur):
    """[(start, end, row)] with end = ended_at, else last ping + GRACE (capped at now)."""
    try:
        rows = cur.execute("SELECT id, source, label, started_at, last_seen, ended_at "
                           "FROM synthetic_sessions ORDER BY id").fetchall()
    except Exception:   # table not created yet: no bot has ever reported
        return []
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        sid, source, label, started, seen, ended = tuple(r)
        end = _t(ended) or min(now, (_t(seen) or _t(started)) + GRACE)
        out.append((_t(started), end, {"id": sid, "source": source, "label": label,
                                       "started_at": started, "last_seen": seen, "ended_at": ended,
                                       "open": ended is None and end >= now}))
    return out


def synthetic_round_ids(cur):
    """round_ids whose span overlaps a bot session."""
    wins = windows(cur)
    if not wins:
        return set()
    now = datetime.now(timezone.utc)
    ids = set()
    for rid, started, ended in cur.execute("SELECT round_id, started_at, ended_at FROM rounds"):
        a, b = _t(started), _t(ended) or now
        if a and any(ws <= b and a <= we for ws, we, _ in wins):
            ids.add(rid)
    return ids
