"""Which folder GSPro loads its courses from.

The folder can be anywhere, and a PC can have courses in more than one place, so a folder that exists is no
proof that GSPro uses it. GSPro's log is: each course load names the file it reads
(`Loading Course file D:\\GSpro_Courses/slug/slug.gkd`). The newest load named in a log decides. Until there is
one, [paths] gspro_courses stands.

Standard library only; the logs are read, never written.
"""
import re
from pathlib import Path

LOGS = ("Player.log", "output_log.txt", "Player-prev.log")
CHUNK = 1024 * 1024
OVERLAP = 4096          # a line cut by a chunk's edge is seen whole in the next one

_LOAD = re.compile(rb"Loading Course file[ \t]+([^\r\n]+?)[/\\][^/\\\r\n]+[/\\][^/\\\r\n]+\.(?:gkd|gspcrse|unity3d)[ \t]*\r?$",
                   re.IGNORECASE | re.MULTILINE)


def _last_load(f, start, end):
    """The folder of the last course load in f[start:end], reading back from the end, or None."""
    while end > start:
        begin = max(start, end - CHUNK)
        f.seek(begin)
        found = _LOAD.findall(f.read(end - begin))
        if found:
            folder = found[-1].decode("utf-8", "replace").strip()
            return folder + "\\" if folder.endswith(":") else folder
        if begin == start:
            return None
        end = begin + OVERLAP
    return None


class Finder:
    """Keeps its place in each log, so looking again reads only what GSPro has written since."""

    def __init__(self, log_dir, configured):
        self.log_dir, self.configured = Path(log_dir), Path(configured)
        self._read = {}         # log name -> (bytes read, folder)

    def _in_log(self, path):
        size = path.stat().st_size
        done, folder = self._read.get(path.name, (0, None))
        if size < done:         # GSPro rewrote the log
            done, folder = 0, None
        if size > done:
            with path.open("rb") as f:
                folder = _last_load(f, max(0, done - OVERLAP), size) or folder
            self._read[path.name] = (size, folder)
        return folder

    def named(self):
        """The folder in the newest log that names one, or None."""
        logs = []
        for name in LOGS:
            path = self.log_dir / name
            try:
                logs.append((path.stat().st_mtime, path))
            except OSError:
                continue
        for _mtime, path in sorted(logs, key=lambda p: p[0], reverse=True):
            try:
                folder = self._in_log(path)
            except OSError:
                continue
            if folder:
                return folder
        return None

    def find(self):
        """{'folder', 'source': 'log' or 'config', 'found': it exists, 'named': what the log says or None}."""
        named = self.named()
        if named and Path(named).is_dir():
            return {"folder": Path(named), "source": "log", "found": True, "named": named}
        return {"folder": self.configured, "source": "config", "found": self.configured.is_dir(), "named": named}
