"""Keeps every message of GSPro's Streamer API (4.2.2 and later) in raw_streamer_events.

The game serves a read-only event stream on the loopback (ws://127.0.0.1:[ports] streamer). It
keeps nothing: an event nobody was listening for is gone, so this is a capture service. A GSPro
without the Streamer API (4.2.1 and earlier) has nothing on the port, and this waits quietly.

Raw capture only, no parsing: each text frame is stored as received, with the time it arrived;
`open` and `closed` rows mark when the connection was up, so a gap can be told from a quiet game.
streamer_project.py (run by projector.py) reads them. Standard library only; nothing is sent to
the game but the handshake and pongs.

Usage:
  python streamer_collector.py
  python streamer_collector.py --import FILE.jsonl [...]   # recordings: one {"rx": ms, "msg": {...}} per line
"""
import base64
import json
import os
import socket
import sqlite3
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402

DB_PATH = sim_config.path("paths.db")
PORT = sim_config.get("ports.streamer")
RETRY_S = 3.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_streamer_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,        -- msg | open | closed
    payload TEXT,              -- the frame's text, as received (msg only)
    received_at TEXT NOT NULL  -- UTC ISO
);
"""


def iso(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc).isoformat()


def connect_db(path=None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def store(conn, kind, payload=None, received_at=None):
    conn.execute("INSERT INTO raw_streamer_events (kind, payload, received_at) VALUES (?,?,?)",
                 (kind, payload, received_at or iso()))
    conn.commit()


class Stream:
    """A minimal WebSocket client: enough for a server that only talks."""

    def __init__(self, port, host="127.0.0.1"):
        self.sock = socket.create_connection((host, port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            byte = self.sock.recv(1)
            if not byte or len(head) > 8192:
                raise ConnectionError("no handshake")
            head += byte
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("not a WebSocket server")

    def _exact(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("closed")
            data += chunk
        return data

    def _send(self, opcode, payload):
        mask = os.urandom(4)
        self.sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask +
                          bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))

    def messages(self):
        """Every text message, until the connection closes."""
        data = b""
        while True:
            self.sock.settimeout(None)      # the game is silent for minutes between shots
            head = self._exact(2)
            self.sock.settimeout(10)        # a frame that has started should finish
            fin, opcode, length = head[0] & 0x80, head[0] & 0x0F, head[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._exact(8))[0]
            if length > 1 << 20:
                raise ConnectionError("oversized frame")
            payload = self._exact(length) if length else b""
            if opcode == 0x8:
                return
            if opcode == 0x9:
                self._send(0xA, payload[:125])
                continue
            if opcode == 0xA:
                continue
            data += payload
            if fin:
                yield data.decode("utf-8", "replace")
                data = b""

    def close(self):
        self.sock.close()


def import_recordings(conn, paths) -> int:
    """Load recordings (one {"rx": ms, "msg": {...}} per line). A message already stored is
    skipped, so importing twice, or two recordings of the same session, adds nothing."""
    seen = {r[0] for r in conn.execute("SELECT payload FROM raw_streamer_events WHERE kind='msg'")}
    rows = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            for line in f:
                record = json.loads(line)
                msg = record.get("msg")
                if not isinstance(msg, dict):
                    continue
                payload = json.dumps(msg, separators=(",", ":"))
                if payload not in seen:
                    seen.add(payload)
                    rows.append((record["rx"], payload))
    rows.sort(key=lambda r: r[0])
    conn.executemany("INSERT INTO raw_streamer_events (kind, payload, received_at) VALUES ('msg',?,?)",
                     [(payload, iso(rx / 1000)) for rx, payload in rows])
    conn.commit()
    return len(rows)


def main(argv):
    conn = connect_db()
    if "--import" in argv:
        n = import_recordings(conn, argv[argv.index("--import") + 1:])
        print(f"[streamer] imported {n} message(s) into {DB_PATH}")
        return
    print(f"Streamer collector waiting for GSPro on 127.0.0.1:{PORT}")
    print(f"Writing raw_streamer_events to {DB_PATH}")
    while True:
        try:
            stream = Stream(PORT)
        except OSError:                     # no GSPro, or one without the Streamer API
            time.sleep(RETRY_S)
            continue
        print(f"{iso()}  connected")
        store(conn, "open")
        try:
            for text in stream.messages():
                store(conn, "msg", text)
        except OSError as e:
            print(f"{iso()}  connection lost: {e}")
        finally:
            stream.close()
        store(conn, "closed")
        time.sleep(RETRY_S)


if __name__ == "__main__":
    main(sys.argv[1:])
