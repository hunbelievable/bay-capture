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
"""
import re
import sqlite3
from datetime import datetime, timezone

STALL_S = 8.0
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
    except ValueError:
        return None
    if ((now or datetime.now(timezone.utc)) - t).total_seconds() < STALL_S:
        return None
    return {"id": -int(ap["id"]), "kind": "hazard"}
