"""What GSPro is showing right now, stored so that a reader of the database needs no GSPro
knowledge: the lie slope and wind on screen, the selected club, and a relief menu waiting on a tap.

The projector calls refresh() about once a second. The table holds only the present: one row per
key, rewritten when its value changes. Readers (bay-api's /v1/state) serve what is here.

    lie, wind   {"status", "values" (or null), "value_at", "expires_at", "read_at"}
                lie also has "source": "streamer" while GSPro's event stream has the turn in play,
                else "screen".
                status is the newest HUD reading's. While the panel is moving or fading the last
                still value is carried (hud_lookup's rule): expires_at says until when.
    club        {"code", "name", "set_at"}: GSPro's latest pre-shot message to the launch monitor
                (wire_collector.py; no row without it)
    menu        {"id", "kind", "since"} while a relief menu is inferred to be up (relief_menu.py),
                else null
"""
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relief_menu  # noqa: E402
import streamer_project  # noqa: E402
from hud_lookup import HUD_RECOVER_MAX_AGE_S, hud_value_at  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_state (
    key TEXT PRIMARY KEY,     -- lie | wind | club | menu
    value TEXT NOT NULL,      -- JSON (see mcp/live_state.py)
    updated_at TEXT NOT NULL  -- when the value last changed
);
"""

# Open Connect club codes (GSPro -> launch monitor "Code 201" messages) to the names
# GSPro's HUD shows. Driver / 9 Iron / L Wedge seen on screen; the rest follow the pattern.
CLUB_NAMES = {"DR": "Driver", "PT": "Putter", "PW": "P Wedge", "GW": "G Wedge",
              "SW": "S Wedge", "LW": "L Wedge"}
CLUB_KINDS = {"W": "Wood", "H": "Hybrid", "I": "Iron"}

_VALUES = {"lie": ("up_deg", "right_deg"), "wind": ("wind_speed", "wind_unit", "wind_dir_deg")}


def club_display(code):
    if not code:
        return None
    if code in CLUB_NAMES:
        return CLUB_NAMES[code]
    m = re.fullmatch(r"([WHI])(\d+)", code)
    return f"{m.group(2)} {CLUB_KINDS[m.group(1)]}" if m else code


def screen_value(cur, region):
    """The lie or wind as of the newest reading, or None when the region was never read."""
    newest = cur.execute("SELECT captured_at FROM hud_readings WHERE region = ? "
                         "ORDER BY captured_at DESC, frame_id DESC LIMIT 1", (region,)).fetchone()
    if not newest:
        return None
    read_at = newest[0]
    frame, status, _age, values = hud_value_at(cur, region, read_at)
    out = {"status": status, "values": None, "value_at": None, "expires_at": None, "read_at": read_at}
    if values:
        value_at = cur.execute("SELECT captured_at FROM hud_readings WHERE frame_id = ?", (frame,)).fetchone()[0]
        out.update(values={k: values.get(k) for k in _VALUES[region]}, value_at=value_at)
        if status != "ok":
            until = datetime.fromisoformat(value_at.replace("Z", "+00:00")) + timedelta(seconds=HUD_RECOVER_MAX_AGE_S)
            out["expires_at"] = until.isoformat()
    return out


def lie_value(cur, now):
    """The slope under the ball: the Streamer's while it has the turn in play, else the screen's."""
    feed = streamer_project.current_lie(cur, now.timestamp(), HUD_RECOVER_MAX_AGE_S)
    if feed is None:
        screen = screen_value(cur, "lie")
        return screen and {**screen, "source": "screen"}
    at, up, right = feed
    when = datetime.fromtimestamp(at, timezone.utc)
    return {"status": "ok", "values": {"up_deg": up, "right_deg": right}, "value_at": when.isoformat(),
            "expires_at": (when + timedelta(seconds=HUD_RECOVER_MAX_AGE_S)).isoformat(),
            "read_at": when.isoformat(), "source": "streamer"}


def selected_club(cur):
    try:
        row = cur.execute("SELECT club, created_at FROM wire_player_info ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None     # wire_collector has never run
    if not row or not row[0]:
        return None
    return {"code": row[0], "name": club_display(row[0]), "set_at": row[1]}


def open_menu(cur, now):
    """The inferred relief menu. `since` is the line it was inferred from."""
    rows = cur.connection.cursor()
    rows.row_factory = sqlite3.Row
    menu = relief_menu.stalled_menu(rows, now)
    if not menu:
        return None
    since = None
    for table in ("raw_events_beta", "raw_events"):
        try:
            row = rows.execute("SELECT created_at, line FROM %s WHERE id = ?" % table, (-menu["id"],)).fetchone()
        except sqlite3.OperationalError:
            continue
        if row and row["line"].startswith("ActivePlayer:"):
            since = max(since or "", row["created_at"])
    return {"id": menu["id"], "kind": menu["kind"], "since": since}


def refresh(cur, conn, now=None):
    """Bring live_state up to date. Writes, and commits, only what changed."""
    now = now or datetime.now(timezone.utc)
    current = {"lie": lie_value(cur, now), "wind": screen_value(cur, "wind"), "club": selected_club(cur)}
    try:
        current["menu"] = open_menu(cur, now)
    except Exception as e:      # an inference must never stop the projector
        print(f"[projector] relief menu check failed: {e!r}", flush=True)
    stored = dict(cur.execute("SELECT key, value FROM live_state").fetchall())
    changed = False
    for key, value in current.items():
        text = json.dumps(value, sort_keys=True)
        if stored.get(key) != text:
            cur.execute("INSERT OR REPLACE INTO live_state (key, value, updated_at) VALUES (?,?,?)",
                        (key, text, now.isoformat()))
            changed = True
    if changed:
        conn.commit()
    return changed
