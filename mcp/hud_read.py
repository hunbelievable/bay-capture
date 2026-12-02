"""Reads the GSPro HUD strips stored by hud_collector.py: the ball-lie slope
(UP/RIGHT) and the wind banner (speed + arrow).

Deterministic, not OCR. GSPro draws these in one font at one size on a flat
panel, so every character is a small bitmap that looks the same each time. A
strip is cut into glyphs at the blank columns between them, and each glyph is
compared with stored templates (mcp/hud_glyphs/<W>x<H>.json, one file per GSPro
screen size): a close match is that character, anything else leaves the whole
strip unread. It never guesses.

The wind arrow is not a character (it turns to any angle), so its direction
is measured: from the notch between its wings to the nose (see arrow_angle).
Degrees clockwise from straight up: 0 = toward the target, 180 = toward the
golfer (GSPro draws it relative to the aim line, never the compass). Checked
against GSPro's wind Direction slider at 16:9 (2026-11-09): its quarter points
read 181, 272, 2 and 91 degrees, each within 2; in-between angles unchecked.

Only projector.py calls the read functions (all meaning lives in the
projection). The command line is for building the templates:

  python mcp/hud_read.py learn  --region lie  [--dir DIR]   # cluster unknown glyphs
  python mcp/hud_read.py label  --region lie  LABELS        # add them as templates
  python mcp/hud_read.py check  --region lie  [--dir DIR]   # read every strip, tally
  (without --dir, the strips stored in the database)

learn writes local/hud_learn/<region>_clusters.png (each unknown glyph shape,
numbered) and <region>_clusters.json; write the character(s) each number shows
as `0=8 1=. 2=°` (or edit the json's "label" fields) and run label.
"""
from __future__ import annotations

import io
import json
import math
import re
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageStat

GLYPH_DIR = Path(__file__).resolve().parent / "hud_glyphs"

# Distance between a glyph and a template: the ink that differs as a share of
# the ink present (0 = identical, 100 = nothing in common), at the best of a
# +-1 px shift. A glyph is a character when its nearest template is within
# MATCH_MAX *and* every template of another character is at least MARGIN times
# farther: one cutoff alone is not enough. On compressed recordings
# (2026-11-06) right matches reached 22.7 while the nearest wrong digit (3 vs
# 8) was 21.5, but never closer than 1.34x the right one. Live captures are
# lossless and sit well inside both.
MATCH_MAX = 30.0
MARGIN = 1.25
# learn clusters tighter than it matches, so each character keeps a few
# variants (sub-pixel positions) instead of one template stretched over all.
CLUSTER_MAX = 12.0

RE_LIE = re.compile(r"^(-?\d+(?:\.\d+)?)°(UP|DOWN)(-?\d+(?:\.\d+)?)°(RIGHT|LEFT)$")
RE_WIND = re.compile(r"^(\d+(?:\.\d+)?)(MPH|KM/H|KPH|M/S)$")


# --------------------------------------------------------------------------
# templates
# --------------------------------------------------------------------------

def template_path(screen_w: int, screen_h: int) -> Path:
    return GLYPH_DIR / f"{screen_w}x{screen_h}.json"


def load_templates(screen_w: int, screen_h: int) -> dict | None:
    p = template_path(screen_w, screen_h)
    if not p.exists():
        return None
    t = json.loads(p.read_text(encoding="utf-8"))
    t["_size"] = (screen_w, screen_h)
    for regs in t["regions"].values():
        for g in regs["glyphs"]:
            g["px"] = bytes.fromhex(g["hex"])
    return t


def save_templates(t: dict, screen_w: int, screen_h: int) -> Path:
    out = {"note": t.get("note", ""), "regions": {}}
    for name, regs in t["regions"].items():
        r = {k: v for k, v in regs.items() if k != "glyphs"}
        r["glyphs"] = sorted(
            ({"label": g["label"], "w": g["w"], "h": g["h"], "top": g["top"],
              "hex": g["px"].hex()} for g in regs["glyphs"]),
            key=lambda g: (g["label"], g["w"], g["top"], g["hex"]))
        out["regions"][name] = r
    GLYPH_DIR.mkdir(exist_ok=True)
    p = template_path(screen_w, screen_h)
    p.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


# Starting settings for a region with no templates yet. panel = the HUD panel's
# colour, ink = how much brighter than it a pixel must be to count as text;
# text_left / text_right = where the text may be (the wind banner's arrow box is
# to its left, its rounded corner at the right edge).
# min_glyph_peak = how bright every glyph's brightest pixel must be (above the
# panel): GSPro fades the text in and out, and a half-faded glyph can look like
# a different character (recordings: LEFT read as "LEET", RIGHT as "PIGHT"), so
# a strip caught mid-fade is "fading", never read. Full text peaks at ~235.
REGION_DEFAULTS = {
    "lie":  {"panel": [11, 20, 32], "ink": 70, "text_left": 0, "min_glyph_peak": 200},
    "wind": {"panel": [11, 20, 32], "ink": 70, "text_left": 72, "text_right": 204,
             "min_glyph_peak": 200, "arrow_box": [0, 0, 68, 75]},
}


# --------------------------------------------------------------------------
# segmentation and matching
# --------------------------------------------------------------------------

def _luma(img: Image.Image):
    g = img.convert("L")
    return g.load(), g.size


def panel_share(img: Image.Image, panel, x0=0, tol=28) -> float:
    """Fraction of the strip (from x0) that is the panel's colour or text on it.
    Under ~0.9 means the panel is not on screen (scenery, a menu, a dialog)."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.load()
    ok = n = 0
    for y in range(0, h, 2):
        for x in range(x0, w, 2):
            r, g, b = px[x, y]
            n += 1
            if abs(r - panel[0]) + abs(g - panel[1]) + abs(b - panel[2]) < tol * 3:
                ok += 1
            elif min(r, g, b) > 120 and max(r, g, b) - min(r, g, b) < 40:  # white-ish text
                ok += 1
    return ok / n if n else 0.0


def _panelish(p, panel) -> bool:
    """Panel colour, or text on it: white blended over the panel raises all
    three channels by about the same amount (scenery does not)."""
    d0, d1, d2 = p[0] - panel[0], p[1] - panel[1], p[2] - panel[2]
    hi, lo = max(d0, d1, d2), min(d0, d1, d2)
    return lo >= -10 and hi - lo <= 14 + 0.15 * hi


def panel_left(img: Image.Image, panel) -> int:
    """x where a right-anchored panel starts: walk left from the strip's right
    edge while each column is (nearly all) panel or text on it. GSPro's lie
    panel keeps its right edge and grows left on the tee (more icons), so the
    strip is sized for the widest panel and trimmed to the one on screen."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.load()
    ys = range(0, h, 2)
    x = w - 1
    while x >= 0:
        if sum(_panelish(px[x, y], panel) for y in ys) < 0.9 * len(ys):
            break
        x -= 1
    return x + 1


def segment(img: Image.Image, spec: dict) -> list[dict]:
    """Glyphs, left to right: runs of columns holding ink, cropped to their ink rows.
    Each glyph: x, w, top, h and px (bytes, ink above the panel, row-major)."""
    lum, (w, h) = _luma(img)
    p = spec["panel"]
    base = round(0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2])
    ink = spec["ink"]
    x0 = spec.get("text_left", 0)
    w = min(w, spec.get("text_right", w))
    cols = [any(lum[x, y] - base > ink for y in range(h)) for x in range(w)]
    glyphs, x = [], x0
    while x < w:
        if not cols[x]:
            x += 1
            continue
        s = x
        while x < w and cols[x]:
            x += 1
        # include the faint anti-aliased edge columns on each side
        a, b = max(x0, s - 1), min(w, x + 1)
        rows = [y for y in range(h) if any(lum[c, y] - base > ink for c in range(s, x))]
        top, bot = max(0, rows[0] - 1), min(h, rows[-1] + 2)
        px = bytes(max(0, min(255, lum[c, y] - base)) for y in range(top, bot) for c in range(a, b))
        glyphs.append({"x": a, "w": b - a, "top": top, "h": bot - top, "px": px})
    return glyphs


def distance(g: dict, t: dict) -> float:
    """Differing ink as a % of ink present, best of a +-1 px shift."""
    if abs(g["w"] - t["w"]) > 2 or abs(g["h"] - t["h"]) > 2 or abs(g["top"] - t["top"]) > 2:
        return 999.0
    # Pixel arithmetic in Pillow (C), not Python: ~100 templates x 9 shifts
    # per glyph took ~0.5 s a strip in pure Python.
    best = 999.0
    M = 4  # canvas margin: room for the shift plus the +-2 px top difference
    W = max(g["w"], t["w"]) + 2 * M
    H = max(g["h"], t["h"]) + 2 * M
    gi = Image.new("L", (W, H), 0)
    gi.paste(_img(g), (M, M))
    gsum = _ink(g)
    off = g["top"] - t["top"]
    ti = _img(t)
    tsum = _ink(t)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            tc = Image.new("L", (W, H), 0)
            tc.paste(ti, (M - dx, M - off - dy))
            diff = sum(ImageStat.Stat(ImageChops.difference(gi, tc)).sum)
            # sum(max(a, b)) = (sum a + sum b + sum |a - b|) / 2
            tot = (gsum + tsum + diff) / 2
            if tot:
                d = 100.0 * diff / tot
                if d < best:
                    best = d
    return best


def _img(g: dict) -> Image.Image:
    im = g.get("_img")
    if im is None:
        im = g["_img"] = Image.frombytes("L", (g["w"], g["h"]), g["px"])
    return im


def _ink(g: dict) -> int:
    s = g.get("_ink")
    if s is None:
        s = g["_ink"] = sum(g["px"])
    return s


_MATCH_CACHE: dict = {}


def match(g: dict, templates: list[dict]):
    """(label, distance), or (None, distance) when no template is both close
    and clearly closer than every other character's. Live strips are lossless,
    so the same glyph bitmap comes back again and again: cached."""
    key = (id(templates), len(templates), g["w"], g["h"], g["top"], g["px"])
    hit = _MATCH_CACHE.get(key)
    if hit is None:
        if len(_MATCH_CACHE) > 20000:
            _MATCH_CACHE.clear()
        hit = _MATCH_CACHE[key] = _match(g, templates)
    return hit


def _match(g: dict, templates: list[dict]):
    best, label, other = 999.0, None, 999.0
    for t in templates:
        d = distance(g, t)
        if d < best:
            if t["label"] != label:
                other = best
            best, label = d, t["label"]
        elif d < other and t["label"] != label:
            other = d
    if best <= MATCH_MAX and other >= best * MARGIN:
        return label, best
    return None, best


def text_glyphs(img: Image.Image, spec: dict):
    """(status, glyphs): "blank" (panel with no text), "fading" (text not at
    full brightness), or None and the glyphs to read."""
    glyphs = segment(img, spec)
    if not glyphs:
        return "blank", []
    if min(max(g["px"]) for g in glyphs) < spec.get("min_glyph_peak", 200):
        return "fading", []
    return None, glyphs


def read_text(img: Image.Image, spec: dict):
    """(text, worst match distance, unknown glyph count), or (status, ...) for a
    blank or fading strip. Spaces are dropped: the formats below are
    unambiguous without them."""
    state, glyphs = text_glyphs(img, spec)
    if state:
        return state, None, None
    out, worst, unknown = [], 0.0, 0
    for g in glyphs:
        label, d = match(g, spec.get("glyphs", []))
        if label is None:
            unknown += 1
            out.append("?")
        else:
            out.append(label)
            worst = max(worst, d)
    return "".join(out), worst, unknown


# --------------------------------------------------------------------------
# region readers -- each returns a dict for hud_readings
# --------------------------------------------------------------------------

def read_lie(img: Image.Image, spec: dict) -> dict:
    if spec.get("right_anchored"):
        x0 = panel_left(img, spec["panel"])
        if img.width - x0 < spec.get("min_panel_w", 200):
            return {"status": "no_panel"}
        img = img.crop((x0, 0, img.width, img.height))
    if panel_share(img, spec["panel"]) < 0.9:
        return {"status": "no_panel"}
    text, worst, unknown = read_text(img, spec)
    if worst is None:
        return {"status": text}
    r = {"text": text, "match": round(worst, 1)}
    if unknown:
        return {**r, "status": "unknown_glyph"}
    m = RE_LIE.match(text)
    if not m:
        return {**r, "status": "unparsed"}
    up = float(m.group(1)) * (-1 if m.group(2) == "DOWN" else 1)
    right = float(m.group(3)) * (-1 if m.group(4) == "LEFT" else 1)
    return {**r, "status": "ok", "up_deg": up + 0.0, "right_deg": right + 0.0}  # no -0.0


def arrow_angle(img: Image.Image, box) -> float | None:
    """Degrees clockwise from straight up that the blue arrow points on screen,
    or None (no arrow, or the box mid-fade: its white turns grey).

    The arrow is a dart (nose, two wing tips, a notch between the wings) drawn
    in perspective, so the point farthest from its centre is as often a wing
    tip as the nose. The notch is unambiguous: it is where the arrow's convex
    hull holds the most non-arrow area. Direction = notch -> the hull corner
    farthest from it (the nose)."""
    rgb = img.convert("RGB")
    px = rgb.load()
    x0, y0, x1, y1 = box
    x1, y1 = min(x1, rgb.size[0]), min(y1, rgb.size[1])
    blue, white, n = set(), 0, 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            r, g, b = px[x, y]
            n += 1
            if b > 150 and b - r > 90:
                blue.add((x, y))
            elif min(r, g, b) > 225:
                white += 1
    if len(blue) < 30 or white < 0.5 * (n - len(blue)):
        return None
    hull = _hull(list(blue))
    if len(hull) < 3:
        return None
    mask = Image.new("1", (x1, y1), 0)
    ImageDraw.Draw(mask).polygon(hull, fill=1)
    mp = mask.load()
    gap = [(x, y) for y in range(y0, y1) for x in range(x0, x1) if mp[x, y] and (x, y) not in blue]
    if len(gap) < 5:
        return None
    nx = sum(p[0] for p in gap) / len(gap)
    ny = sum(p[1] for p in gap) / len(gap)
    tip = max(hull, key=lambda p: (p[0] - nx) ** 2 + (p[1] - ny) ** 2)
    return round(math.degrees(math.atan2(tip[0] - nx, -(tip[1] - ny))) % 360, 1)


def _hull(pts):
    """Convex hull (monotone chain), counter-clockwise."""
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lo, hi = [], []
    for p in pts:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], p) <= 0:
            lo.pop()
        lo.append(p)
    for p in reversed(pts):
        while len(hi) >= 2 and cross(hi[-2], hi[-1], p) <= 0:
            hi.pop()
        hi.append(p)
    return lo[:-1] + hi[:-1]


def read_wind(img: Image.Image, spec: dict) -> dict:
    if panel_share(img, spec["panel"], x0=spec.get("text_left", 0)) < 0.9:
        return {"status": "no_panel"}
    text, worst, unknown = read_text(img, spec)
    if worst is None:
        return {"status": text, "wind_dir_deg": arrow_angle(img, spec["arrow_box"])}
    r = {"text": text, "match": round(worst, 1),
         "wind_dir_deg": arrow_angle(img, spec["arrow_box"])}
    if unknown:
        return {**r, "status": "unknown_glyph"}
    m = RE_WIND.match(text)
    if not m:
        return {**r, "status": "unparsed"}
    return {**r, "status": "ok", "wind_speed": float(m.group(1)), "wind_unit": m.group(2)}


def colour_share(img: Image.Image, box, rgb, tol=12) -> float:
    """Fraction of the box (every 2nd pixel) within tol per channel of rgb."""
    px = img.convert("RGB").load()
    x0, y0, x1, y1 = box
    n = ok = 0
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            p = px[x, y]
            n += 1
            if abs(p[0] - rgb[0]) <= tol and abs(p[1] - rgb[1]) <= tol and abs(p[2] - rgb[2]) <= tol:
                ok += 1
    return ok / n if n else 0.0


def read_ob(img: Image.Image, spec: dict) -> dict:
    """GSPro's centre dialog: whether it is the out-of-bounds one ("You have hit
    OB!") and whether its Mulligan button is offered.

    The title is read with glyph templates, so another dialog in the same place
    (hazard options...) reads as its own text, never as OB. With mulligans on
    the dialog has two buttons, Mulligan left of Rehit; with them off, one
    centred button (the controller's 16:9 map) -- so the left end of the button
    row is Mulligan-button coloured, or plain panel."""
    title = img.crop(tuple(spec["title_box"]))
    if panel_share(title, spec["panel"]) < 0.9:
        return {"status": "no_panel"}
    text, worst, unknown = read_text(title, spec)
    if worst is None:
        return {"status": text}
    r = {"text": text, "match": round(worst, 1)}
    if unknown:
        return {**r, "status": "unknown_glyph"}
    ob = text == spec.get("ob_title", "YouhavehitOB!")
    mb = tuple(spec["mulligan_box"])
    if colour_share(img, mb, spec["mulligan_colour"]) > 0.6:
        mull = True
    elif colour_share(img, mb, spec["panel"]) > 0.6:
        mull = False
    else:
        mull = None
    return {**r, "status": "ok", "ob_visible": ob, "mulligan": mull}


READERS = {"lie": read_lie, "wind": read_wind, "ob": read_ob}


def read_frame(region: str, png: bytes, templates: dict | None) -> dict:
    """Decode one stored strip. Never raises on a bad image."""
    if templates is None or region not in templates["regions"]:
        return {"status": "no_templates"}
    reader = READERS.get(region)
    if reader is None:
        return {"status": "no_reader"}
    try:
        img = Image.open(io.BytesIO(png))
        img.load()
    except Exception:
        return {"status": "bad_image"}
    return reader(img, templates["regions"][region])


# --------------------------------------------------------------------------
# template building (command line)
# --------------------------------------------------------------------------

def _samples(args, region):
    """(name, PIL image, screen size) from a folder of PNGs or raw_hud_frames."""
    if args.dir:
        for p in sorted(Path(args.dir).glob("*.png")):
            yield p.name, Image.open(p), tuple(args.screen)
        return
    import sqlite3
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import sim_config
    db = args.db_path or sim_config.path("paths.db")
    c = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    for fid, sw, sh, png in c.execute(
            "SELECT id, screen_w, screen_h, png FROM raw_hud_frames "
            "WHERE region=? AND png IS NOT NULL ORDER BY id", (region,)):
        yield f"frame {fid}", Image.open(io.BytesIO(png)), (sw, sh)


def _spec_for(t, region):
    regs = t["regions"].setdefault(region, {**REGION_DEFAULTS.get(region, REGION_DEFAULTS["lie"])})
    regs.setdefault("glyphs", [])
    return regs


def _load_or_new(size):
    return load_templates(*size) or {"note": "GSPro HUD glyphs; built with mcp/hud_read.py", "regions": {}}


def cmd_learn(args):
    out_dir = Path(__file__).resolve().parent.parent / "local" / "hud_learn"
    out_dir.mkdir(parents=True, exist_ok=True)
    clusters, size, t, spec = [], None, None, None
    for name, img, sz in _samples(args, args.region):
        if size is None:
            size = sz
            t = _load_or_new(size)
            spec = _spec_for(t, args.region)
        if sz != size:
            continue
        x0 = spec.get("text_left", 0)
        if panel_share(img, spec["panel"], x0=x0) < 0.9:
            continue
        state, glyphs = text_glyphs(img, spec)
        for g in glyphs:
            if match(g, spec["glyphs"])[0] is not None:
                continue
            for c in clusters:
                if distance(g, c["rep"]) <= CLUSTER_MAX:
                    c["n"] += 1
                    break
            else:
                clusters.append({"rep": g, "n": 1, "first": name})
    if not clusters:
        print("No unknown glyphs.")
        return
    clusters.sort(key=lambda c: -c["n"])
    scale, cell_w = 4, max(c["rep"]["w"] for c in clusters) * 4 + 60
    cell_h = max(c["rep"]["h"] for c in clusters) * 4 + 24
    per_row = 8
    rows = (len(clusters) + per_row - 1) // per_row
    sheet = Image.new("L", (cell_w * per_row, cell_h * rows), 40)
    d = ImageDraw.Draw(sheet)
    for i, c in enumerate(clusters):
        g = c["rep"]
        im = Image.frombytes("L", (g["w"], g["h"]), g["px"]).resize((g["w"] * scale, g["h"] * scale), Image.NEAREST)
        ox, oy = (i % per_row) * cell_w, (i // per_row) * cell_h
        sheet.paste(im, (ox + 50, oy + 4))
        d.text((ox + 4, oy + 4), str(i), fill=255)
        d.text((ox + 4, oy + 18), f"x{c['n']}", fill=160)
    png = out_dir / f"{args.region}_clusters.png"
    sheet.save(png)
    js = out_dir / f"{args.region}_clusters.json"
    js.write_text(json.dumps({"screen": list(size), "region": args.region, "clusters": [
        {"i": i, "label": None, "n": c["n"], "first": c["first"],
         "w": c["rep"]["w"], "h": c["rep"]["h"], "top": c["rep"]["top"], "hex": c["rep"]["px"].hex()}
        for i, c in enumerate(clusters)]}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{len(clusters)} unknown glyph shapes -> {png}\nlabel them: python mcp/hud_read.py label "
          f"--region {args.region} 0=8 1=. ...   (or fill \"label\" in {js})")


def cmd_label(args):
    js = Path(__file__).resolve().parent.parent / "local" / "hud_learn" / f"{args.region}_clusters.json"
    data = json.loads(js.read_text(encoding="utf-8"))
    labels = {}
    for a in args.labels:
        i, _, lab = a.partition("=")
        labels[int(i)] = lab
    size = tuple(data["screen"])
    t = _load_or_new(size)
    spec = _spec_for(t, args.region)
    added = 0
    for c in data["clusters"]:
        lab = labels.get(c["i"], c["label"])
        if lab in (None, "", "skip"):
            continue
        spec["glyphs"].append({"label": lab, "w": c["w"], "h": c["h"], "top": c["top"],
                               "px": bytes.fromhex(c["hex"])})
        added += 1
    p = save_templates(t, *size)
    print(f"added {added} templates -> {p}")


def cmd_check(args):
    from collections import Counter
    status, texts, size, t = Counter(), Counter(), None, None
    for name, img, sz in _samples(args, args.region):
        if t is None or sz != size:
            size, t = sz, load_templates(*sz)
        if t is None or args.region not in t["regions"]:
            status["no_templates"] += 1
            continue
        r = READERS[args.region](img, t["regions"][args.region])
        status[r["status"]] += 1
        if r["status"] != "no_panel":
            texts[(r["status"], r.get("text"), r.get("wind_dir_deg") if args.region == "wind" else None)] += 1
        if args.verbose:
            print(name, r)
    print(dict(status))
    for (st, tx, ang), n in texts.most_common(args.top):
        print(f"  {n:5d}  {st:14s} {tx}" + (f"  arrow {ang}" if ang is not None else ""))


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("learn", "check"):
        s = sub.add_parser(name)
        s.add_argument("--region", required=True)
        s.add_argument("--dir", help="folder of strip PNGs (instead of raw_hud_frames)")
        s.add_argument("--screen", type=int, nargs=2, default=[2880, 2160],
                       help="GSPro screen size the --dir strips came from")
        s.add_argument("--db-path", help="database (default: paths.db)")
        s.add_argument("--top", type=int, default=40)
        s.add_argument("-v", "--verbose", action="store_true")
    s = sub.add_parser("label")
    s.add_argument("--region", required=True)
    s.add_argument("labels", nargs="*", help="N=TEXT, from the learn sheet")
    args = ap.parse_args()
    {"learn": cmd_learn, "label": cmd_label, "check": cmd_check}[args.cmd](args)


if __name__ == "__main__":
    main()
