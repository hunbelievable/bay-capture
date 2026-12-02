"""Where GSPro is on screen: its window's client area, in physical screen pixels.

GSPro runs at more than one size on one sim -- 4:3 at 2880x2160 for play,
16:9 at 3840x2160 while recording -- and two monitors can share a size, so the
screen is found by GSPro's own window, never by monitor size. Conventions shared
with the controller project: the window is the visible
top-level window of a gspro.exe (every build is titled "GSPro", so the exe path
decides), and a display profile is named by the client area's exact size,
e.g. 4x3_2880x2160 / 16x9_3840x2160.

Standard library only (ctypes).
"""
import ctypes
import ctypes.wintypes as wt
from math import gcd

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_dpi_done = False


def dpi_aware():
    """Per-monitor DPI awareness, so rects are physical pixels (the GSPro screen
    is scaled 300% on this sim). Must run before any window or mss call."""
    global _dpi_done
    if not _dpi_done:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except OSError:
            pass
        _dpi_done = True


def _exe_path(hwnd) -> str:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wt.DWORD(len(buf))
        kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        return buf.value
    finally:
        kernel32.CloseHandle(h)


def _client_rect(hwnd):
    r = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return {"left": pt.x, "top": pt.y, "width": r.right, "height": r.bottom}


def find_all():
    """Every visible, non-minimised gspro.exe window, front-most first
    (EnumWindows walks the Z order top-down). Several can be open at once: the
    release, the Public Beta and v4 install side by side and all run gspro.exe."""
    dpi_aware()
    found = []
    proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            exe = _exe_path(hwnd)
            if exe.lower().endswith("\\gspro.exe"):
                rect = _client_rect(hwnd)
                if rect["width"] > 0 and rect["height"] > 0:
                    pid = wt.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    found.append({**rect, "exe": exe, "pid": pid.value, "z": len(found)})
        return True

    user32.EnumWindows(proc(cb), 0)
    return found


def find():
    """GSPro's client area {left, top, width, height, exe, pid, others}, or None.
    The largest window wins (a splash or a windowed second copy is smaller);
    between equal sizes, the front-most. others = how many more were open --
    with more than one GSPro running, say which one was used."""
    found = find_all()
    if not found:
        return None
    best = max(found, key=lambda r: (r["width"] * r["height"], -r["z"]))
    return {**best, "others": len(found) - 1}


def size_key(w, h) -> str:
    """The config / template key for a screen size: "2880x2160"."""
    return f"{w}x{h}"


def profile_name(w, h) -> str:
    """Control's profile name: aspect then size, e.g. 4x3_2880x2160."""
    g = gcd(w, h)
    return f"{w // g}x{h // g}_{w}x{h}"


if __name__ == "__main__":
    r = find()
    print(r and {**r, "profile": profile_name(r["width"], r["height"])})
