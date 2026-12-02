"""Video recordings: when each screen recording (OBS) started and stopped, for
lining the video up with captured shots.

The recorder reports each recording itself (POST /api/recordings/start and
/stop on dashboard/api.py), the way the swing bot reports its sessions. It
measures every time on its own side and sends it, so the HTTP hop adds no
error. Times are Unix epoch seconds (float), the clock time.time() reads; the
same clock stamps raw_events.created_at and club_readings.captured_epoch.

  start_epoch       the moment the recording's first frame was taken. Best
                    measured as (time when GetRecordStatus answered) minus its
                    outputDuration, not when the "started" event arrived.
  flash_*_epoch     a sync flash shown on the recording near its start and
                    end: finding those frames in the file gives the exact
                    offset and any drift, and checks start_epoch.
  stop_epoch        when the recording stopped.

Raw data, written as it happens: projector.py --replay never clears it.
"""
import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS video_recordings (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    source                TEXT,   -- what recorded, e.g. 'OBS'
    label                 TEXT,   -- free text from the recorder
    course_name           TEXT,   -- as the recorder knew it; rounds are matched by time
    start_epoch           REAL,   -- first frame, Unix seconds
    start_method          TEXT,   -- how start_epoch was measured, e.g. 'record_status'
    start_flash_on_epoch  REAL,
    start_flash_off_epoch REAL,
    end_flash_on_epoch    REAL,
    end_flash_off_epoch   REAL,
    stop_epoch            REAL,
    output_path           TEXT,   -- the recording file, as the recorder named it
    detail                TEXT,   -- JSON from the recorder, kept verbatim
    reported_at           REAL,   -- when api.py received the start
    updated_at            REAL
)
"""

START_FIELDS = ("source", "label", "course_name", "start_epoch", "start_method",
                "start_flash_on_epoch", "start_flash_off_epoch", "output_path")
STOP_FIELDS = ("stop_epoch", "end_flash_on_epoch", "end_flash_off_epoch", "output_path")
EPOCH_FIELDS = {"start_epoch", "start_flash_on_epoch", "start_flash_off_epoch",
                "end_flash_on_epoch", "end_flash_off_epoch", "stop_epoch"}


def ensure(conn):
    conn.execute(SCHEMA)
    conn.commit()


def _clean(body, fields):
    out = {}
    for k in fields:
        v = body.get(k)
        if v is None:
            continue
        if k in EPOCH_FIELDS:
            v = float(v)
            if not 1e9 < v < 1e10:   # 2001..2286: catches ms or a relative time by mistake
                raise ValueError("%s must be Unix epoch seconds, got %r" % (k, body.get(k)))
        out[k] = v
    return out


def start(conn, body, now):
    """Record a recording's start. start_epoch is required."""
    ensure(conn)
    row = _clean(body, START_FIELDS)
    if "start_epoch" not in row:
        raise ValueError("start_epoch is required")
    row["detail"] = json.dumps(body["detail"]) if body.get("detail") is not None else None
    row["reported_at"] = row["updated_at"] = now
    cols = ", ".join(row)
    cur = conn.execute("INSERT INTO video_recordings (%s) VALUES (%s)" % (cols, ", ".join("?" * len(row))),
                       tuple(row.values()))
    conn.commit()
    return cur.lastrowid


def stop(conn, rid, body, now):
    """Fill in a recording's end. Returns False if there is no such recording."""
    ensure(conn)
    row = _clean(body, STOP_FIELDS)
    if body.get("detail") is not None:
        # The stop's detail is kept beside the start's, never over it.
        old = conn.execute("SELECT detail FROM video_recordings WHERE id = ?", (rid,)).fetchone()
        if old is None:
            return False
        merged = {"start": json.loads(old[0]) if old[0] else None, "stop": body["detail"]}
        row["detail"] = json.dumps(merged)
    row["updated_at"] = now
    sets = ", ".join("%s = ?" % k for k in row)
    n = conn.execute("UPDATE video_recordings SET %s WHERE id = ?" % sets, tuple(row.values()) + (rid,)).rowcount
    conn.commit()
    return n > 0


def listing(cur, limit=50):
    try:
        cur.execute("SELECT * FROM video_recordings ORDER BY id DESC LIMIT ?", (limit,))
    except Exception:   # table not created yet: nothing has ever recorded
        return []
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]
