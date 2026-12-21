"""The lie slope and wind GSPro showed, looked up from hud_readings.

Shared by the projector (shot_conditions), dashboard/api.py (/api/live `hud`) and
mcp/server.py. Reads only; the readings themselves are made by mcp/hud_read.py.
"""
from datetime import datetime, timezone

HUD_RECOVER_MAX_AGE_S = 300  # an ok reading older than this is not carried to a shot
HUD_UNSTEADY = ("moving", "fading")  # the panel was changing: no value, but nothing was hidden
_HUD_VALUE_COLS = ("up_deg", "right_deg", "wind_speed", "wind_unit", "wind_dir_deg")


def _epoch_iso(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def hud_value_at(cur, region, at):
    """(frame_id, status, age_s, values) of a region's HUD at time `at`.

    The newest reading at or before `at` gives the status. If it is ok, that is
    the value (age_s = how long before `at`). If it is moving / fading, the last
    ok reading is used instead, provided only moving / fading rows came after it
    (a blank or no_panel row means the panel was gone) and it is recent enough:
    frame_id and age_s are then those of the recovered reading and status stays
    the newest reading's, so a recovered value is recognisable. Otherwise no
    value."""
    cols = "frame_id, status, captured_at, " + ", ".join(_HUD_VALUE_COLS)
    latest = cur.execute(
        f"SELECT {cols} FROM hud_readings WHERE region = ? AND captured_at <= ? "
        "ORDER BY captured_at DESC, frame_id DESC LIMIT 1", (region, at)).fetchone()
    if not latest:
        return None, None, None, {}
    row = latest
    if latest[1] in HUD_UNSTEADY:
        row = cur.execute(
            f"SELECT {cols} FROM hud_readings WHERE region = ? AND captured_at <= ? "
            "AND status NOT IN ('moving', 'fading') ORDER BY captured_at DESC, frame_id DESC LIMIT 1",
            (region, at)).fetchone()
    if not row or row[1] != "ok":
        return latest[0], latest[1], None, {}
    try:
        age = round(_epoch_iso(at) - _epoch_iso(row[2]), 2)
    except ValueError:
        age = None
    if row is not latest and (age is None or age > HUD_RECOVER_MAX_AGE_S):
        return latest[0], latest[1], None, {}
    return row[0], latest[1], age, dict(zip(_HUD_VALUE_COLS, row[3:]))


def hud_now(cur, now=None):
    """The `hud` object of /api/live: the lie and wind on screen now. status is the
    newest reading's (ok, moving, fading, blank, no_panel, ...); the values are the
    last ok reading when the status is ok, or moving / fading after it, and age_s says
    how old they are (None with no value)."""
    at = now or datetime.now(timezone.utc).isoformat()
    _, lie_status, lie_age, lie = hud_value_at(cur, "lie", at)
    _, wind_status, wind_age, wind = hud_value_at(cur, "wind", at)
    return {
        "lie": {"up_deg": lie.get("up_deg"), "right_deg": lie.get("right_deg"),
                "status": lie_status, "age_s": lie_age},
        "wind": {"speed": wind.get("wind_speed"), "unit": wind.get("wind_unit"),
                 "dir_deg": wind.get("wind_dir_deg"), "status": wind_status, "age_s": wind_age},
    }


def shot_conditions(cur, ids):
    """{shot_id: {"lie": {...}, "wind": {...}}} from the shot_conditions table, in the
    same shape as /api/live `hud` (plus age_s at the strike). A shot with no row, or a
    database without the table, is simply missing."""
    ids = list(ids)
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    try:
        columns = {r[1] for r in cur.execute("PRAGMA table_info(shot_conditions)").fetchall()}
        source = "lie_source" if "lie_source" in columns else "NULL"
        rows = cur.execute(
            "SELECT shot_id, lie_status, up_deg, right_deg, lie_age_s, wind_status, wind_speed, "
            f"wind_unit, wind_dir_deg, wind_age_s, {source} FROM shot_conditions WHERE shot_id IN ({marks})",
            ids).fetchall()
    except Exception:
        return {}
    return {r[0]: {
        "lie": {"up_deg": r[2], "right_deg": r[3], "status": r[1], "age_s": r[4],
                "source": r[10] or ("screen" if r[2] is not None else None)},
        "wind": {"speed": r[6], "unit": r[7], "dir_deg": r[8], "status": r[5], "age_s": r[9]},
    } for r in rows}
