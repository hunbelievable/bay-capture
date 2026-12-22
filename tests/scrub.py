"""Remove personal data from captured GSPro data before it leaves your PC.

Used by make_fixture.py, and meant for anyone sharing a log sample: when a GSPro
release changes the log format, a scrubbed sample is what lets someone else fix
the parser. What it replaces:

  player names        -> PlayerA, PlayerB, ... (one consistent name each, in order
                         of first appearance, so who-did-what survives)
  SGT account IDs     -> 1000000000000001, ... ("SGTRefID" in GSPro's per-shot JSON)
  GUIDs               -> 00000000-0000-4000-8000-000000000001, ... (GSPro user IDs)
  email addresses     -> player@example.com
  Windows user folder -> C:\\Users\\player
  private addresses   -> 192.168.0.1, 172.16.0.1, 10.0.0.1, 100.64.0.1 (shared space, also
                         Tailscale), 169.254.0.1, fd00::1, fe80::1: one per range

Settings.vgs (.NET binary) holds every saved player profile, emails included. It
is scrubbed structurally: every string value is blanked to the same length and
every GUID zeroed, so the file still parses and its game settings (rotation
style, play mode) read back unchanged -- which scrub_settings_vgs verifies.

Nothing here is a guarantee. leaks() checks the output for every name it was
told about plus the patterns above, and make_fixture.py refuses to write a
fixture that fails it -- but read what you share.
"""
import ipaddress
import json
import re
import socket
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp"))
import gspro_nrbf  # noqa: E402

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|net|org|edu|gov|io|me|us|ca|uk|co|au|de)\b")
_GUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_SGT = re.compile(r'("SGTRefID"\s*:\s*)(\d+)')
_USER_DIR = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"']+)", re.IGNORECASE)

# Every private range, with the address that stands in for it.
_PRIVATE = [(ipaddress.ip_network(net), stand_in) for net, stand_in in (
    ("192.168.0.0/16", "192.168.0.1"), ("172.16.0.0/12", "172.16.0.1"), ("10.0.0.0/8", "10.0.0.1"),
    ("100.64.0.0/10", "100.64.0.1"), ("169.254.0.0/16", "169.254.0.1"),
    ("fc00::/7", "fd00::1"), ("fe80::/10", "fe80::1"))]
# Anything shaped like an address; _private() decides. Not part of a longer dotted number: a file
# name's date and time (catalog_2026.10.23.18.49.30) is not an address.
_IP = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)"
                 r"|(?<![0-9A-Za-z:.])f[cde][0-9a-f]{2}:[0-9a-f:]*[0-9a-f](?![0-9A-Za-z:])", re.IGNORECASE)


def _private(address):
    """The stand-in for a private address, or None when it is public or not an address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    return next((stand_in for net, stand_in in _PRIVATE if ip.version == net.version and ip in net), None)


def _word(name):
    """name as a whole token: 'Art' must not match inside 'Artifact'. Any case:
    GSPro also logs names in capitals ("Quick Selecting Shot For: ART")."""
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", re.IGNORECASE)


class Scrubber:
    def __init__(self, names, watch=()):
        """names: players to replace, in order of first appearance.
        watch: further names to check for in leaks() but not replace (e.g. every
        name in your database), so a profile name that slipped in is caught."""
        self.names = {}
        for n in names:
            if n and n not in self.names:
                self.names[n] = "Player" + _letters(len(self.names))
        # longest first, so "jsmith" is replaced before a shorter name inside it ("smith") could be
        self._name_res = [(_word(n), p) for n, p in sorted(self.names.items(), key=lambda kv: -len(kv[0]))]
        self.watch = set(watch) | set(self.names)
        self.sgt, self.guids = {}, {}
        self.extra = {socket.gethostname(), Path.home().name}

    # -- text ---------------------------------------------------------------

    def text(self, s: str) -> str:
        for rx, pseudonym in self._name_res:
            s = rx.sub(pseudonym, s)
        s = _SGT.sub(lambda m: m.group(1) + self._sgt(m.group(2)), s)
        s = _GUID.sub(lambda m: self._guid(m.group()), s)
        s = _EMAIL.sub("player@example.com", s)
        s = _USER_DIR.sub(lambda m: m.group(1) + "player", s)
        s = _IP.sub(lambda m: _private(m.group()) or m.group(), s)
        for word in self.extra:
            if len(word) >= 4:
                s = _word(word).sub("player", s)
        return s

    def _sgt(self, original):
        if original not in self.sgt:
            self.sgt[original] = str(1000000000000001 + len(self.sgt))
        return self.sgt[original]

    def _guid(self, original):
        key = original.lower()
        if key not in self.guids:
            self.guids[key] = "00000000-0000-4000-8000-%012d" % (len(self.guids) + 1)
        return self.guids[key]

    # -- GSPro's state files -------------------------------------------------

    def current_round(self, data: bytes) -> bytes:
        """currentRound.dat is JSON text: scrubbed as text, so the bytes stay
        exactly as GSPro wrote them apart from the replaced values."""
        out = self.text(data.decode("utf-8")).encode("utf-8")
        json.loads(out)  # must still parse
        return out

    def settings_vgs(self, data: bytes) -> bytes:
        return scrub_settings_vgs(data)

    # -- checking ------------------------------------------------------------

    def leaks(self, s: str, allow=()) -> list:
        """Anything personal still present in s, as human-readable findings."""
        found = []
        for n in sorted(self.watch - set(allow)):
            if len(n) >= 3 and _word(n).search(s):
                found.append("name %r" % n)
        for rx, label in ((_EMAIL, "email"), (_USER_DIR, "user folder")):
            for m in rx.finditer(s):
                if m.group() != "player@example.com" and \
                        not (label == "user folder" and m.group(2) == "player"):
                    found.append("%s %r" % (label, m.group()))
        for m in _IP.finditer(s):
            if _private(m.group()) not in (None, m.group()):
                found.append("private address %r" % m.group())
        for original in self.sgt:
            if original in s:
                found.append("SGT id %s" % original)
        for original in self.guids:
            if original in s.lower():
                found.append("GUID %s" % original)
        for word in self.extra:
            if len(word) >= 4 and _word(word).search(s):
                found.append("machine/user name %r" % word)
        return sorted(set(found))


def _letters(i):
    """0 -> A, 25 -> Z, 26 -> AA ..."""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


# -- Settings.vgs ---------------------------------------------------------------

class _SpanReader(gspro_nrbf._Reader):
    """Records where each string VALUE sits (never member or type names)."""

    def __init__(self, data):
        super().__init__(data)
        self.spans = []

    def value_lps(self):
        n, shift = 0, 0
        while True:
            c = self.u8()
            n |= (c & 0x7F) << shift
            shift += 7
            if not c & 0x80:
                break
        self.spans.append((self.p, self.p + n))
        s = self.b[self.p:self.p + n].decode("utf-8", "replace")
        self.p += n
        return s

    def prim(self, t):
        if t == 18:  # String
            return self.value_lps()
        return super().prim(t)


class _SpanParser(gspro_nrbf._Parser):
    def __init__(self, data):
        super().__init__(data)
        self.r = _SpanReader(data)
        self.guid_spans = []

    def record(self):
        if self.r.b[self.r.p] == 6:  # BinaryObjectString: a string value
            self.r.u8()
            oid = self.r.i32()
            s = self.r.value_lps()
            self.objs[oid] = s
            return s
        return super().record()

    def _values(self, oid, name, members, types):
        start = self.r.p
        obj = super()._values(oid, name, members, types)
        if name == "System.Guid":
            self.guid_spans.append((start, self.r.p))
        return obj


def scrub_settings_vgs(data: bytes) -> bytes:
    ps = _SpanParser(data)
    ps.record()
    while True:
        try:
            if ps.record() == "__end":
                break
        except (IndexError, struct.error):
            break
    out = bytearray(data)
    for a, b in ps.r.spans:
        out[a:b] = b"x" * (b - a)       # same byte length: the structure is untouched
    for a, b in ps.guid_spans:
        out[a:b] = b"\x00" * (b - a)    # Guid.Empty
    out = bytes(out)

    def scalars(d):
        return {k: v for k, v in gspro_nrbf.read_game_settings(d).items() if not isinstance(v, str)}
    if scalars(out) != scalars(data):
        raise ValueError("Settings.vgs scrub changed the game settings -- refusing to use it")
    return out
