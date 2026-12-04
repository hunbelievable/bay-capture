"""Read-only decoder for GSPro's Settings.vgs (.NET BinaryFormatter / MS-NRBF).

Only the GameData settings (RotationStyle, PlayMode, ...) and each saved profile's name and
handicap are returned. The profiles also carry email addresses, an account ID and a GUID:
those are decoded in passing (the format requires it) but never returned.
"""
import struct

_PRIM = {1: "?", 2: "B", 6: "d", 7: "h", 8: "i", 9: "q", 10: "b", 11: "f",
         12: "q", 13: "q", 14: "H", 15: "I", 16: "Q"}


class _Reader:
    def __init__(self, data: bytes):
        self.b, self.p = data, 0

    def u8(self):
        v = self.b[self.p]
        self.p += 1
        return v

    def i32(self):
        v = struct.unpack_from("<i", self.b, self.p)[0]
        self.p += 4
        return v

    def lps(self):
        n, shift = 0, 0
        while True:
            c = self.u8()
            n |= (c & 0x7F) << shift
            shift += 7
            if not c & 0x80:
                break
        s = self.b[self.p:self.p + n].decode("utf-8", "replace")
        self.p += n
        return s

    def prim(self, t):
        if t in (5, 18):  # Decimal, String
            return self.lps()
        if t == 3:  # Char: one UTF-8 character
            start = self.p
            self.p += 1
            while self.p < len(self.b) and (self.b[self.p] & 0xC0) == 0x80:
                self.p += 1
            return self.b[start:self.p].decode("utf-8", "replace")
        f = _PRIM[t]
        v = struct.unpack_from("<" + f, self.b, self.p)[0]
        self.p += struct.calcsize(f)
        return v


class _Parser:
    def __init__(self, data: bytes):
        self.r = _Reader(data)
        self.meta = {}
        self.objs = {}

    def _class_info(self):
        oid, name, n = self.r.i32(), self.r.lps(), self.r.i32()
        return oid, name, [self.r.lps() for _ in range(n)]

    def _member_types(self, n):
        kinds = [self.r.u8() for _ in range(n)]
        info = []
        for k in kinds:
            if k in (0, 7):
                info.append(self.r.u8())
            elif k == 3:
                info.append(self.r.lps())
            elif k == 4:
                info.append((self.r.lps(), self.r.i32()))
            else:
                info.append(None)
        return list(zip(kinds, info))

    def _values(self, oid, name, members, types):
        obj = {"__class": name}
        for m, (kind, info) in zip(members, types):
            obj[m] = self.r.prim(info) if kind == 0 else self.record()
        self.objs[oid] = obj
        return obj

    def _elements(self, oid, n):
        out = []
        while len(out) < n:
            v = self.record()
            if isinstance(v, list) and v and all(x is None for x in v):
                out.extend(v)  # ObjectNullMultiple
            else:
                out.append(v)
        self.objs[oid] = out
        return out

    def record(self):
        rt = self.r.u8()
        if rt == 0:  # SerializedStreamHeader
            self.r.p += 16
            return self.record()
        if rt == 12:  # BinaryLibrary
            self.r.i32()
            self.r.lps()
            return self.record()
        if rt in (4, 5):  # (System)ClassWithMembersAndTypes
            oid, name, members = self._class_info()
            types = self._member_types(len(members))
            if rt == 5:
                self.r.i32()
            self.meta[oid] = (name, members, types)
            return self._values(oid, name, members, types)
        if rt == 1:  # ClassWithId
            oid, mid = self.r.i32(), self.r.i32()
            self.meta[oid] = self.meta[mid]
            return self._values(oid, *self.meta[mid])
        if rt == 6:  # BinaryObjectString
            oid, s = self.r.i32(), self.r.lps()
            self.objs[oid] = s
            return s
        if rt == 8:  # MemberPrimitiveTyped
            return self.r.prim(self.r.u8())
        if rt == 9:  # MemberReference
            return ("ref", self.r.i32())
        if rt == 10:
            return None
        if rt == 13:
            return [None] * self.r.u8()
        if rt == 14:
            return [None] * self.r.i32()
        if rt == 15:  # ArraySinglePrimitive
            oid, n, t = self.r.i32(), self.r.i32(), self.r.u8()
            arr = [self.r.prim(t) for _ in range(n)]
            self.objs[oid] = arr
            return arr
        if rt in (16, 17):  # ArraySingleObject / ArraySingleString
            oid, n = self.r.i32(), self.r.i32()
            return self._elements(oid, n)
        if rt == 7:  # BinaryArray
            oid, kind, rank = self.r.i32(), self.r.u8(), self.r.i32()
            lengths = [self.r.i32() for _ in range(rank)]
            if kind in (3, 4, 5):
                for _ in range(rank):
                    self.r.i32()
            bt = self.r.u8()
            info = (self.r.u8() if bt in (0, 7) else self.r.lps() if bt == 3
                    else (self.r.lps(), self.r.i32()) if bt == 4 else None)
            n = 1
            for L in lengths:
                n *= L
            if bt == 0:
                arr = [self.r.prim(info) for _ in range(n)]
                self.objs[oid] = arr
                return arr
            return self._elements(oid, n)
        if rt == 11:  # MessageEnd
            return "__end"
        raise ValueError(f"unsupported NRBF record type {rt} at byte {self.r.p - 1}")

    def resolve(self, v, depth=0):
        while isinstance(v, tuple) and v and v[0] == "ref" and depth < 8:
            v, depth = self.objs.get(v[1]), depth + 1
        return v


def read_game_settings(data: bytes) -> dict:
    """GameData scalar settings from a Settings.vgs file's bytes, e.g.
    {"RotationStyle": 0, "PlayMode": 0, ...}. RotationStyle 0 = Classic."""
    ps = _Parser(data)
    root = ps.record()
    while True:  # read on so references to later records resolve
        try:
            if ps.record() == "__end":
                break
        except (IndexError, struct.error):
            break
    game = ps.resolve(root.get("Game_s")) if isinstance(root, dict) else None
    if not isinstance(game, dict):
        return {}
    return {k: v for k, v in game.items()
            if k != "__class" and isinstance(v, (bool, int, float, str))}


def read_player_handicaps(data: bytes) -> list:
    """Each saved profile's name and handicap from a Settings.vgs file's bytes, e.g.
    [{"name": "Sam", "hcp": -8, "use_gsphc": False, "use_cloud": False}, ...].

    `hcp` is GSPro's own number, as its scorecard prints it ("Sam (HCP: -8)"): a golfer who
    receives 8 strokes is stored as -8, a plus handicap of 3 as 3. Only named, valid profiles are
    returned, and nothing else of them: never the email, account ID or GUID."""
    ps = _Parser(data)
    root = ps.record()
    while True:  # read on so references to later records resolve
        try:
            if ps.record() == "__end":
                break
        except (IndexError, struct.error):
            break
    players = ps.resolve(root.get("PlayerData_a")) if isinstance(root, dict) else None
    out = []
    for p in players if isinstance(players, list) else []:
        p = ps.resolve(p)
        if not isinstance(p, dict) or not p.get("valid") or not p.get("Name"):
            continue
        hcp = p.get("hcp")
        if isinstance(hcp, bool) or not isinstance(hcp, int):
            continue
        out.append({"name": str(p["Name"]), "hcp": hcp,
                    "use_gsphc": bool(p.get("UseGSPHC")), "use_cloud": bool(p.get("UseGSProCloudHandicap"))})
    return out
