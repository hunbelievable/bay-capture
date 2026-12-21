"""GSPro 4.1.9's relief menu (OB, water, lateral, drop zone, as it lies), inferred from the log.

4.1.9 logs no "Haz entry Point" for these menus. After a shot comes to rest it writes
`ActivePlayer: ...` and, 0.4 s later at the median (2.4 s at p95), `Selecting shot for
player: N`; the menu logs nothing until someone chooses (the same inference a controller makes). So: a shot fired, its ActivePlayer line,
and STALL_S of quiet with no pick, hole-out or round end after it = a menu is waiting on
a tap.

Read-only over the raw tables, cheap (indexed id). It lives here and not in the iPad
service because it parses log lines, and nothing outside bay-capture reads the database.
The right home is the projector (a screen_prompts row), but it needs a clock and the
projector is line-driven; until then api.py serves this through /api/ipad_state.

Since the Streamer (4.2.2) the quiet log is the fallback only. When GSPro's own stream heard
the strike, its `penalty` message says whether a menu is open: an open `ob` or `hazard` is
the menu at once, a strike with no penalty is no menu. Only when the stream too stays quiet
FEED_GAP_S after the ball rests (a gap, a dropped connection), or never heard the strike (an
older build, the collector down), does the STALL_S rule apply.
"""
import json
import re
import sqlite3
from datetime import datetime, timezone

STALL_S = 8.0
FEED_GAP_S = 20.0      # the stream quiet for this long after the ball rests: a gap, not an answer
SAME_STRIKE_S = 5.0    # the log's 'Shot Fired!' against the stream's shot_sent: about 0.2 s apart
_RE_PICK_OR_END = re.compile(
    r"Selecting shot for player|Shot Fired!|Hole out|AllPlayersHoledOut|Round Is Complete|"
    r"End Round|Loading Course file|Auto putt|Gimmie|Concede|Quick Selecting")


def stalled_menu(cur, now=None) -> dict | None:
    """A prompt dict like a screen_prompts row ({"id": -<ActivePlayer row id>, "kind":
    "hazard"}) while a menu is up, else None. `cur` needs sqlite3.Row rows."""
    best = None
    for table in ("raw_events_beta", "raw_events"):
        try:
            rows = cur.execute(
                f"SELECT id, created_at, line FROM {table} ORDER BY id DESC LIMIT 300"
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        if rows and (best is None or rows[0]["created_at"] > best[0]["created_at"]):
            best = rows
    if not best:
        return None
    rows = list(reversed(best))
    sf = max((i for i, r in enumerate(rows) if "Shot Fired!" in r["line"]), default=None)
    if sf is None:
        return None
    after = rows[sf + 1:]
    ap = next((r for r in after if r["line"].startswith("ActivePlayer:")), None)
    if ap is None:
        return None
    if any(_RE_PICK_OR_END.search(r["line"]) for r in after):
        return None
    try:
        t = datetime.fromisoformat(ap["created_at"])
        fired = datetime.fromisoformat(rows[sf]["created_at"]).timestamp()
    except ValueError:
        return None
    now = now or datetime.now(timezone.utc)
    quiet = (now - t).total_seconds()
    said = stream_penalty(cur, fired)
    if said is not None:
        state, spoke = said
        if state:
            return {"id": -int(ap["id"]), "kind": "hazard", "penalty": state, "from": "stream"}
        if now.timestamp() - max(spoke, t.timestamp()) < FEED_GAP_S:
            return None
    if quiet < STALL_S:
        return None
    return {"id": -int(ap["id"]), "kind": "hazard"}


def stream_penalty(cur, fired: float):
    """What GSPro's stream says of the strike fired at `fired` (epoch s): (the open penalty's state
    "ob" or "hazard", or "" when none is open, when it last spoke) if it heard the strike, else None
    (no stream table, an older build, the collector down, the connection reopened since)."""
    try:
        rows = cur.execute(
            "SELECT kind, payload FROM raw_streamer_events ORDER BY id DESC LIMIT 200").fetchall()
    except sqlite3.OperationalError:
        return None
    last, spoke = None, None   # the newest penalty message since the strike decides: open or clear
    for r in rows:      # newest first, back to the strike
        if r["kind"] != "msg":
            return None
        try:
            m = json.loads(r["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(m, dict) or not isinstance(m.get("ts"), (int, float)):
            continue
        spoke = spoke or m["ts"] / 1000.0
        if m.get("event") == "penalty" and last is None:
            last = str(m.get("state") or "")
        elif m.get("event") == "shot_sent":
            if abs(m["ts"] / 1000.0 - fired) > SAME_STRIKE_S:
                return None
            return ("" if last in (None, "", "clear") else last), spoke
    return None
