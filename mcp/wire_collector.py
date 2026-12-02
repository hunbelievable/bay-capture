"""Captures Uneekor-to-GSPconnect Open Connect traffic (127.0.0.1:59002) off the
loopback adapter, extracts club/ball JSON shot payloads, and correlates them
against the GSPro-log-based `shots` table in gspro.sqlite by matching
ball-flight numbers (there's no shared shot ID between the two streams).

Two capture processes run side by side:
- dumpcap writes wire_capture.pcapng — the raw archive of the session.
- tshark streams each TCP segment live; wire_parse.StreamAssembler reassembles
  the JSON as it arrives. Each segment is processed exactly once. (The earlier
  version re-read the whole pcap with tshark every 2 s — one tshark run per TCP
  stream — which kept tshark busy nonstop and grew with session length.)

Every {"Code":201} "GSPro Player Information" message is stored verbatim in
wire_player_info: GSPro sends it before the shot whenever the club, lie or
distance changes, so it's the live pre-shot state (Club, Surface,
DistanceToTarget, Handed) for the floor HUD.

Null-handling, confirmed against real captures on 2026-08-03:
- ClubData.Speed == 0.0 means the club wasn't detected that swing. In that case
  Speed, Path, and SpeedAtImpact are all stored as NULL, not 0.0.
- When Speed is a real nonzero reading, Path == 0.0 is a genuine "dead straight"
  measurement, not a missing value, and is stored as-is.
- AngleOfAttack, FaceToTarget, Lie, Loft, VerticalFaceImpact, and
  HorizontalFaceImpact were 0.0 on every shot across two full capture sessions,
  regardless of whether Speed/Path succeeded -- the EYE MINI does not appear to
  measure these at all. They're stored raw, unfiltered, and should not be trusted
  as real values the way Path is.

Usage:
    python mcp/wire_collector.py
    python mcp/wire_collector.py --db test.sqlite --port 59099   # testing only
"""
import argparse
import json
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

from wire_parse import StreamAssembler, TSHARK_FIELDS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402

TSHARK = sim_config.tool("paths.tshark")
DUMPCAP = sim_config.tool("paths.dumpcap")
LOOPBACK_INTERFACE = sim_config.get("launch_monitor.capture_interface")  # by name — tshark -D indices can shift
PORT = sim_config.get("ports.open_connect")
RECONCILE_EVERY = 2.0       # seconds
RECONCILE_WINDOW_MIN = 15   # after startup, only retry readings this recent (a shot's log row lands within seconds)
DEDUP_WINDOW_MIN = 10       # a repeated ShotNumber within this window is the same shot; older ones are a restarted launcher's counter

PCAP_PATH = sim_config.path("paths.wire_pcap")
DB_PATH = sim_config.path("paths.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS club_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uneekor_shot_number INTEGER,
    ball_speed REAL,
    hla REAL,
    vla REAL,
    carry REAL,
    club_speed REAL,
    club_path REAL,
    club_speed_at_impact REAL,
    angle_of_attack_raw REAL,
    face_to_target_raw REAL,
    lie_raw REAL,
    loft_raw REAL,
    vertical_face_impact_raw REAL,
    horizontal_face_impact_raw REAL,
    club_name TEXT,
    matched_shot_id INTEGER,
    created_at TEXT,
    captured_epoch REAL  -- packet capture time, Unix seconds (see wire_parse.py)
);
CREATE TABLE IF NOT EXISTS wire_player_info (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    club TEXT,
    surface TEXT,
    distance_to_target REAL,
    handed TEXT,
    raw_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    captured_epoch REAL  -- packet capture time, Unix seconds (see wire_parse.py)
);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect_db(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL;")
    # GSPro can spam the log (a Unity grass-shader exception loop hit ~900
    # lines/second on 2026-09-15), and the writers then collide: the projector
    # died with "database is locked" mid-league. Wait instead of failing.
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(SCHEMA)
    for table in ("club_readings", "wire_player_info"):   # tables made before captured_epoch
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN captured_epoch REAL")
        except sqlite3.OperationalError:
            pass  # already there
    for col, coltype in (("club_speed", "REAL"), ("club_path", "REAL"), ("club_name", "TEXT")):
        try:
            conn.execute(f"ALTER TABLE shots ADD COLUMN {col} {coltype}")
        except sqlite3.OperationalError:
            pass  # column already exists (or no shots table in a test DB)
    conn.commit()
    return conn


def start_archive(port, pcap_path):
    pcap_path.unlink(missing_ok=True)
    return subprocess.Popen(
        [DUMPCAP, "-i", LOOPBACK_INTERFACE, "-f", f"tcp port {port}", "-w", str(pcap_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def start_live(port):
    args = [TSHARK, "-i", LOOPBACK_INTERFACE, "-f", f"tcp port {port}", "-l", "-n",
            "-Y", "tcp.len > 0", "-T", "fields"]
    for f in TSHARK_FIELDS:
        args += ["-e", f]
    return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, bufsize=1)


def reader(proc, out):
    """Thread: turn tshark's line stream into decoded messages on a queue."""
    asm = StreamAssembler()
    for line in proc.stdout:
        for item in asm.feed_line_timed(line):
            out.put(item)
    out.put(None)  # tshark exited


def store_player_info(conn, msg, captured_epoch=None):
    player = msg.get("Player") or {}
    conn.execute(
        "INSERT INTO wire_player_info (club, surface, distance_to_target, handed, raw_json, created_at, "
        "captured_epoch) VALUES (?,?,?,?,?,?,?)",
        (player.get("Club"), player.get("Surface"), player.get("DistanceToTarget"),
         player.get("Handed"), json.dumps(msg), now_iso(), captured_epoch),
    )
    conn.commit()
    print(f"[player_info] club={player.get('Club')} surface={player.get('Surface')} "
          f"dist={player.get('DistanceToTarget')}")


def store_reading(conn, msg, current_club, captured_epoch=None):
    """Insert a new club_readings row for this Uneekor shot, unmatched for now.
    Matching happens separately in reconcile_unmatched, since the wire message
    routinely arrives before GSPro finishes writing its own log entry for the
    same shot -- matching only at insert time misses it every time.

    current_club is whatever the most recent {"Code":201,"Player":{"Club":...}}
    message said -- GSPro sends that ahead of the shot it applies to.

    captured_epoch is when the packet was captured (wire_parse.py): the closest
    record of the strike, for lining shots up with video. created_at stays the
    insert time, which the de-duplication and shot matching are built on."""
    cur = conn.cursor()
    ball = msg.get("BallData")
    club = msg.get("ClubData")
    opts = msg.get("ShotDataOptions", {})
    if not ball or not club or opts.get("IsHeartBeat"):
        return

    # ShotNumber is a per-launcher-session counter (it ticks with every 1 s
    # heartbeat) and restarts whenever the Uneekor launcher does, so the same
    # number recurs across days. Only a recent row with that number is a
    # duplicate: matching on the number alone silently dropped a 2026-09-22
    # drive because 2026-09-08 already had ShotNumber 2318.
    shot_number = msg.get("ShotNumber")
    dup_since = (datetime.now(timezone.utc) - timedelta(minutes=DEDUP_WINDOW_MIN)).isoformat()
    if cur.execute(
        "SELECT 1 FROM club_readings WHERE uneekor_shot_number=? AND created_at >= ?",
        (shot_number, dup_since),
    ).fetchone():
        return  # already recorded

    club_speed = club.get("Speed", 0.0)
    detected = club_speed not in (0.0, None)

    cur.execute(
        """INSERT INTO club_readings
        (uneekor_shot_number, ball_speed, hla, vla, carry, club_speed, club_path,
         club_speed_at_impact, angle_of_attack_raw, face_to_target_raw, lie_raw,
         loft_raw, vertical_face_impact_raw, horizontal_face_impact_raw, club_name, created_at,
         captured_epoch)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            shot_number, ball.get("Speed"), ball.get("HLA"), ball.get("VLA"), ball.get("CarryDistance"),
            club.get("Speed") if detected else None,
            club.get("Path") if detected else None,
            club.get("SpeedAtImpact") if detected else None,
            club.get("AngleOfAttack"), club.get("FaceToTarget"), club.get("Lie"),
            club.get("Loft"), club.get("VerticalFaceImpact"), club.get("HorizontalFaceImpact"),
            current_club, now_iso(), captured_epoch,
        ),
    )
    conn.commit()
    print(f"[club_data] uneekor_shot={shot_number} club={current_club} recorded (club_speed={'detected' if detected else 'not detected'})")


MATCH_WINDOW_DAYS = 1   # see reconcile_unmatched


def reconcile_unmatched(conn, since=None):
    """Retry matching unmatched club_readings rows against shots. Run this every
    cycle, not just at insert time -- the log-side row may not exist yet when a
    reading first arrives, but usually does a few seconds later.

    since: only rows created at/after this ISO timestamp. Readings that never
    matched (range shots, shots with no log row) pile up — 1,227 by 2026-09-14 —
    and re-checking all of them every 2 s cost ~20% of a CPU thread, growing
    forever. So main() does one full pass at startup, then a recent window.

    A reading only matches a shot captured within MATCH_WINDOW_DAYS of it, nearest
    first, and never a shot that already has a reading. Flight numbers alone are
    not unique: a swing bot re-sends real shots' exact numbers days later, and with
    no time bound the startup pass attached those to the original shots and
    overwrote their club (97 readings in the pre-v4 archive, 2026-11-05). A day
    still covers a log collector catching up on a log captured late.

    A reading with no carry (the swing bot sends no CarryDistance) is matched on
    speed and launch angles alone: comparing a missing carry matched nothing, so no
    bot shot from 2026-11-06 on had club data."""
    cur = conn.cursor()
    sql = ("SELECT id, uneekor_shot_number, ball_speed, hla, vla, carry, club_speed, club_path, club_name, created_at "
           "FROM club_readings WHERE matched_shot_id IS NULL")
    params = ()
    if since is not None:
        sql += " AND created_at >= ?"
        params = (since,)
    try:
        unmatched = cur.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return

    for reading_id, shot_number, ball_speed, hla, vla, carry, club_speed, club_path, club_name, read_at in unmatched:
        try:
            match = cur.execute(
                """SELECT id FROM shots s
                WHERE club_speed IS NULL
                  AND ABS(COALESCE(launch_speed,-999) - ?) < 0.05
                  AND ABS(COALESCE(hla,-999) - ?) < 0.05
                  AND ABS(COALESCE(vla,-999) - ?) < 0.05
                  AND (? IS NULL OR ABS(COALESCE(carry,-999) - ?) < 0.05)
                  AND ABS(julianday(s.created_at) - julianday(?)) <= ?
                  AND NOT EXISTS (SELECT 1 FROM club_readings r WHERE r.matched_shot_id = s.id)
                ORDER BY ABS(julianday(s.created_at) - julianday(?))
                LIMIT 1""",
                (ball_speed, hla, vla, carry, carry, read_at, MATCH_WINDOW_DAYS, read_at),
            ).fetchone()
        except sqlite3.OperationalError:
            return  # no shots table (test DB)

        if not match:
            continue

        cur.execute("UPDATE club_readings SET matched_shot_id=? WHERE id=?", (match[0], reading_id))
        cur.execute("UPDATE shots SET club_name=? WHERE id=?", (club_name, match[0]))
        if club_speed is not None:
            cur.execute(
                "UPDATE shots SET club_speed=?, club_path=? WHERE id=?",
                (club_speed, club_path, match[0]),
            )
            print(f"[club_data] matched shot_id={match[0]} club={club_name} club_speed={club_speed:.1f} club_path={club_path:.1f}")
        else:
            print(f"[club_data] matched shot_id={match[0]} club={club_name} club_speed=NULL (not detected)")
        conn.commit()


def last_known_club(conn):
    """Resume current_club across a restart from the last stored 201 message."""
    row = conn.execute(
        "SELECT club FROM wire_player_info WHERE club IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else None


def main():
    p = argparse.ArgumentParser(description="Open Connect wire collector")
    p.add_argument("--db", default=str(DB_PATH), help="SQLite DB (default: paths.db in config)")
    p.add_argument("--port", type=int, default=PORT, help="TCP port to watch (default: ports.open_connect in config)")
    p.add_argument("--pcap", default=str(PCAP_PATH), help="raw archive path")
    p.add_argument("--reconcile", action="store_true",
                   help="match every unmatched reading to shots once and exit; captures nothing and "
                        "leaves the pcap alone (after a replay, or a projector catch-up)")
    args = p.parse_args()

    conn = connect_db(args.db)
    if args.reconcile:
        before = conn.execute("SELECT COUNT(*) FROM club_readings WHERE matched_shot_id IS NULL").fetchone()[0]
        reconcile_unmatched(conn)
        after = conn.execute("SELECT COUNT(*) FROM club_readings WHERE matched_shot_id IS NULL").fetchone()[0]
        print(f"Matched {before - after} reading(s); {after} still unmatched (range shots and the like).")
        return
    archive = start_archive(args.port, Path(args.pcap))
    live = start_live(args.port)
    msgs = queue.Queue()
    threading.Thread(target=reader, args=(live, msgs), daemon=True).start()
    print(f"Wire collector watching tcp port {args.port} on the loopback adapter")
    print(f"dumpcap PID {archive.pid} -> {args.pcap}; live tshark PID {live.pid}")

    current_club = last_known_club(conn)
    reconcile_unmatched(conn)              # one full pass over everything left from before
    next_reconcile = time.monotonic() + RECONCILE_EVERY
    try:
        while True:
            try:
                msg = msgs.get(timeout=max(0.1, next_reconcile - time.monotonic()))
            except queue.Empty:
                msg = False
            epoch = None
            if msg:
                msg, epoch = msg
            if msg is None:
                print("[wire_collector] live tshark exited - restarting it in 2 s")
                time.sleep(2)  # never spin if tshark can't start at all
                live = start_live(args.port)
                threading.Thread(target=reader, args=(live, msgs), daemon=True).start()
            elif msg:
                if msg.get("Code") == 201:
                    current_club = (msg.get("Player") or {}).get("Club", current_club)
                    store_player_info(conn, msg, epoch)
                elif "Code" not in msg:
                    store_reading(conn, msg, current_club, epoch)
            if time.monotonic() >= next_reconcile:
                reconcile_unmatched(conn, since=(datetime.now(timezone.utc)
                                                 - timedelta(minutes=RECONCILE_WINDOW_MIN)).isoformat())
                next_reconcile = time.monotonic() + RECONCILE_EVERY
    except KeyboardInterrupt:
        pass
    finally:
        live.terminate()
        archive.terminate()


if __name__ == "__main__":
    main()
