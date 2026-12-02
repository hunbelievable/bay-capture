"""Stable identifiers for rounds and shots.

`shots.id` is an autoincrement and a round's id may be a synthetic negative number, so
both change when `projector.py --replay` rebuilds the projections. An outside app that
stored one would lose its data. This gives each round and shot a UUID that a replay
brings back.

Two tables:

* `entity_uids` -- the permanent record: uid <-> natural key. A replay never clears it
  (it is not in `clear_projections`), like `synthetic_sessions`.
* `uid_index` -- which current row each uid belongs to. Derived: cleared by a replay
  and rebuilt here from the natural keys, so a replayed row gets its old uid back.

Natural keys are built from raw log times, never "now", so a replay produces the same
keys:

* round: `started_at | course`
* shot:  `round key | fired_at (else created_at) | player | hole`, with `#n` added for
  the second and later shots that share all of that.

A uid is stable while the natural key is. A parser fix that changes a shot's player,
hole or time gives it a new uid, and the old one stays in `entity_uids` unused. A shot
row the projector replaces (a placeholder, a duplicate) is a different row and gets its
own uid.

Not projection logic: this reads projected rows and writes identifiers, nothing about
GSPro is parsed here.
"""
import uuid
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS entity_uids (
    uid TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    natural_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (kind, natural_key)
);

CREATE TABLE IF NOT EXISTS uid_index (
    kind TEXT NOT NULL,
    row_id INTEGER NOT NULL,
    uid TEXT NOT NULL,
    PRIMARY KEY (kind, row_id)
);
CREATE INDEX IF NOT EXISTS uid_index_uid ON uid_index (uid);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)


def _uid_for(cur, kind, key):
    """The uid for a natural key: the stored one, else a new one."""
    row = cur.execute("SELECT uid FROM entity_uids WHERE kind=? AND natural_key=?",
                      (kind, key)).fetchone()
    if row:
        return row[0], False
    uid = str(uuid.uuid4())
    cur.execute("INSERT INTO entity_uids (uid, kind, natural_key, created_at) VALUES (?,?,?,?)",
                (uid, kind, key, datetime.now(timezone.utc).isoformat()))
    return uid, True


def round_key(started_at, course):
    return "%s|%s" % (started_at or "", course or "")


def assign(cur, conn):
    """Give every round and shot without one its uid; drop index rows whose row is gone.
    Returns (rows indexed, new uids made). Safe to run every cycle."""
    cur.execute("DELETE FROM uid_index WHERE kind='round' AND row_id NOT IN (SELECT round_id FROM rounds)")
    cur.execute("DELETE FROM uid_index WHERE kind='shot' AND row_id NOT IN (SELECT id FROM shots)")

    indexed = made = 0
    round_keys = {}
    for rid, started, course in cur.execute("SELECT round_id, started_at, course FROM rounds").fetchall():
        round_keys[rid] = round_key(started, course)

    for (rid,) in cur.execute(
            "SELECT r.round_id FROM rounds r LEFT JOIN uid_index u "
            "ON u.kind='round' AND u.row_id=r.round_id WHERE u.uid IS NULL ORDER BY r.round_id").fetchall():
        uid, new = _uid_for(cur, "round", round_keys[rid])
        cur.execute("INSERT OR REPLACE INTO uid_index (kind, row_id, uid) VALUES ('round',?,?)", (rid, uid))
        indexed += 1
        made += new

    todo = cur.execute(
        "SELECT s.id, s.round_id, COALESCE(s.fired_at, s.created_at), s.player, s.hole FROM shots s "
        "LEFT JOIN uid_index u ON u.kind='shot' AND u.row_id=s.id WHERE u.uid IS NULL ORDER BY s.id").fetchall()
    for sid, rid, when, player, hole in todo:
        base = "%s|%s|%s|%s" % (round_keys.get(rid, "none"), when or "", player, hole)
        n = 0
        while True:
            key = base if n == 0 else "%s#%d" % (base, n)
            uid, new = _uid_for(cur, "shot", key)
            taken = cur.execute("SELECT 1 FROM uid_index WHERE kind='shot' AND uid=? AND row_id<>?",
                                (uid, sid)).fetchone()
            if not taken:
                break
            n += 1
        cur.execute("INSERT OR REPLACE INTO uid_index (kind, row_id, uid) VALUES ('shot',?,?)", (sid, uid))
        indexed += 1
        made += new
    conn.commit()
    return indexed, made
