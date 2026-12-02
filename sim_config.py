"""Machine-specific settings for every service and page, in one place.

config.example.toml (committed) documents every setting and holds the defaults.
config.toml (yours, git-ignored) overrides any of them -- only what differs from
the example needs to be in it. Set GSPRO_SIM_CONFIG to the path of another file
to run against a different setup; the fixture tests and the demo database do.

Standard library only (tomllib, Python 3.11+), so the collectors can import it
without adding dependencies.

    import sim_config as cfg
    cfg.get("ports.api")        # 7480
    cfg.path("paths.db")        # absolute Path, ~ and %VARS% expanded
"""
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXAMPLE = ROOT / "config.example.toml"
LOCAL = ROOT / "config.toml"
ENV_VAR = "GSPRO_SIM_CONFIG"

_MISSING = object()


def _merge(base, over):
    """Tables merge key by key; anything else (lists included) replaces."""
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _read(path):
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        # The bare error names a line but not the file; every service dies here
        # at startup, so say which file to open.
        raise SystemExit("Config error in %s: %s" % (path, e)) from None


def _load():
    cfg = _read(EXAMPLE)
    override = os.environ.get(ENV_VAR)
    local = Path(override) if override else LOCAL
    if local.exists():
        return _merge(cfg, _read(local)), local
    if override:
        raise SystemExit("%s points at %s, which does not exist." % (ENV_VAR, local))
    return cfg, None


CFG, SOURCE = _load()


def get(dotted, default=_MISSING):
    """A setting by dotted name, e.g. get("floor.capture_region")."""
    node = CFG
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            if default is _MISSING:
                raise KeyError("No setting %r in %s or %s" % (dotted, EXAMPLE.name, LOCAL.name))
            return default
        node = node[part]
    return node


def expand(value):
    """~ and %VARS% expanded; a relative path is taken from the project root."""
    p = Path(os.path.expandvars(os.path.expanduser(str(value))))
    return p if p.is_absolute() else ROOT / p


def path(dotted):
    return expand(get(dotted))


def tool(dotted):
    """An external program: a bare name ("ffmpeg") is left for PATH to find,
    anything with a directory in it is expanded like path()."""
    value = str(get(dotted))
    return str(expand(value)) if ("/" in value or "\\" in value) else value


def client_config():
    """The subset the browser pages need, served by api.py at /api/config.

    Nothing secret goes in here -- it is readable by every device on the LAN.
    """
    return {
        "ports": get("ports"),
    }


if __name__ == "__main__":
    # python sim_config.py                -> which files are in effect, and the merged result
    # python sim_config.py --get ports.api -> one value, for the .bat / .ps1 launchers
    import json
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--get":
        value = get(sys.argv[2])
        print(tool(sys.argv[2]) if sys.argv[2].startswith("paths.") else value)
    else:
        print("defaults: %s" % EXAMPLE)
        print("override: %s" % (SOURCE or "(none -- using defaults only)"))
        print(json.dumps(CFG, indent=2))
