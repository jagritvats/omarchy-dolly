"""Area of interest (AOI): what the viewer should be looking at, frame by frame.

The cursor alone is a bad proxy: people type in a terminal with the mouse
parked elsewhere, logs scroll, dialogs open far from the pointer. The AOI
combines, per sample (10 Hz):

  * an **activity map**: where pixels actually changed (frame differences on a
    small grayscale proxy, dilated so glyphs merge into lines/blocks)
  * the **focused window** and the window list (Hyprland events)
  * **typing** (key events), **pointer** activity (moves/clicks) and window
    **layout** changes (open/close/move/resize)

Noise is filtered so the camera never chases it:
  * whole-screen changes (workspace slides, fullscreen toggles, Hyprland
    animations) are *transitions*, not activity -> the camera cuts instead
  * activity outside the focused window (bar clock, spinners, notifications,
    other windows) is ignored unless the pointer is right there
  * tiny isolated changes (blinking caret, cursor-sized flicker) only count
    while the user is typing
  * big continuous changes inside a window (a scrolling build log) mean
    "frame the whole window", not "jitter after each line"

Output: AOITrack with, per sample, a rect (video px) or None, a kind
("typing" | "scroll" | "pointer" | "layout" | None), a focus point (the
freshest change, e.g. the caret) and the transition intervals.
"""
from __future__ import annotations

import math
import statistics
import struct
import subprocess
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from itertools import compress
from pathlib import Path

from . import grid, num
from .events import Timeline

TERMINAL_CLASSES = {"alacritty", "foot", "footclient", "kitty", "ghostty", "com.mitchellh.ghostty",
                    "org.wezfurlong.wezterm", "wezterm", "xterm", "konsole", "org.gnome.console", "terminal"}


@dataclass
class AOIConfig:
    fps: float = 10.0
    proxy_w: int = 480
    diff_thresh: int = 14
    transition_frac: float = 0.30       # >30 % of the screen changed in one sample = transition
    tiny_area: float = 0.0008           # blobs smaller than this fraction of the screen are "tiny"
    scroll_frac: float = 0.45           # one blob covering > 45 % of its window = a full redraw
    typing_window: float = 1.0          # keys within this many seconds = typing mode
    typing_lookback: float = 1.6        # union activity over this span while typing
    pointer_window: float = 1.2
    layout_window: float = 0.8          # a window that just moved/resized stays the subject this long
    open_window: float = 1.5            # ... and one that just opened
    near_cursor: float = 260.0          # video px; activity this close to an active cursor counts
    margin_lines: float = 1.2           # AOI margin around text activity, in text lines
    panel_area: float = 0.006           # a solid new region this big (of the screen) = a dialog / menu
    panel_max: float = 0.14             # ... and a compact changed region up to this big, right after a click

    @classmethod
    def from_dict(cls, d):
        c = cls()
        for k, v in (d or {}).items():
            if hasattr(c, k):
                setattr(c, k, type(getattr(c, k))(v))
        return c


@dataclass
class Activity:
    """Per-sample blobs from frame differences."""
    t: list                                      # sample times (s)
    frac: list                                   # changed fraction of the whole frame
    blobs: list = field(default_factory=list)    # per sample: [(x0, y0, x1, y1, area_frac), ...] video px
    w: int = 0
    h: int = 0
    reactions: list = field(default_factory=list)  # [(t_click, rect | None)]: solid region a click changed


def _single(x: float) -> float:
    """`x` rounded to single precision (see _dimmed)."""
    return struct.unpack("f", struct.pack("f", x))[0]


def _dimmed(now: bytes, before: bytes, changed: bytes, need: int, share: float, rnd=float):
    """A modal backdrop or a fade dims (or brightens) everything by one factor: that is not
    activity, the dialog on top of it is. When more than `need` of the changed pixels were
    brighter than grey 20 and more than `share` of those moved by one common factor, the
    mask of the pixels that moved by about that factor; otherwise None.

    The factors are sorted into 46 bins and one that lies on the edge of a bin has to fall
    where it always fell, so `rnd` rounds as the NumPy code this replaces did: double
    precision between two samples, single precision for a click."""
    both = grid.pairs(now, before)
    seen = Counter(compress(both, changed))         # of the changed pixels: how many went from which grey to which
    edges = [rnd(v) for v in num.linspace(0.2, 2.5, 47)]
    hist, factor, total = [0] * 46, {}, 0
    for code, n in seen.items():
        was = code >> 8
        if was <= 20:
            continue
        total += n
        f = factor[code] = rnd(((code & 255) + 1.0) / (was + 1.0))
        if edges[0] <= f <= edges[-1]:
            hist[min(45, bisect_right(edges, f) - 1)] += n
    if total <= need:
        return None
    k = hist.index(max(hist))
    mode = rnd(edges[k] + edges[k + 1]) / 2
    if not (hist[k] > share * total and abs(rnd(mode - 1.0)) > rnd(0.12)):
        return None
    drop = bytearray(65536)
    for code, f in factor.items():
        if abs(rnd(f - mode)) < rnd(0.07):
            drop[code] = grid.SET
    return grid.look_up(drop, both)


def _color_changed(raw: Path, ta: float, tb: float, pw: int, ph: int, level: float):
    """Mask of the proxy pixels whose red, green or blue differs by more than `level` between
    the frames at ta and tb; None when ffmpeg did not give it (luminance alone still finds
    most dialogs). One ffmpeg call: it seeks to ta, decodes on to tb and compares the two."""
    from .ff import ffmpeg_bin
    ta, tb = round(max(0.0, ta), 3), round(tb, 3)
    over = f"gt(val,{level})*255"
    vf = (f"select='eq(n,0)+gte(t,{tb - ta - 0.0005:.4f})',scale={pw}:{ph}:flags=area,format=rgb24,format=gbrp,"
          f"tblend=all_mode=difference,lut=r='{over}':g='{over}':b='{over}'")
    try:
        out = subprocess.run([ffmpeg_bin(), "-v", "error", "-filter_threads", "1", "-ss", f"{ta:.3f}", "-i", str(raw),
                              "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gbrp", "-"],
                             timeout=30, capture_output=True).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    size = pw * ph
    if len(out) < 3 * size:
        return None
    return grid.either(grid.either(out[:size], out[size:2 * size]), out[2 * size:3 * size])


def _reaction(fa: bytes, fb: bytes, pw: int, ph: int, thresh: int, raw, ta: float, tb: float):
    """The solid region (x0, y0, x1, y1 in proxy pixels) that differs between the grey
    pictures `fa` and `fb`, taken at ta and tb, or None."""
    changed = grid.differ(fb, fa, thresh)
    if raw is not None:      # colour catches dark-on-dark dialogs that luminance misses
        tint = _color_changed(raw, ta, tb, pw, ph, thresh * 0.6)
        if tint is not None:
            changed = grid.either(changed, tint)
    # a modal backdrop dims everything by one factor: drop pixels that just got darker by
    # the dominant ratio, so only the dialog itself remains
    dim = _dimmed(fb, fa, changed, 50, 0.25, _single)
    if dim is not None:
        changed = grid.without(changed, dim)
    stats = grid.regions(grid.close_gaps(changed, pw, ph, 2), pw, ph)
    best = None
    for x, y, w, h, area in stats:
        frac = area / (pw * ph)
        if frac < 0.006 or frac > 0.3 or area / max(w * h, 1) < 0.5:
            continue
        if best is None or area > best[4]:
            best = (x, y, w, h, area)
    if best is None:
        return None
    # parts of the same panel (title bar, field rows) split by unchanged pixels
    bx0, by0, bx1, by1 = best[0], best[1], best[0] + best[2], best[1] + best[3]
    grown = True
    while grown:
        grown = False
        for x, y, w, h, area in stats:
            if area < 4:
                continue
            if bx0 <= x and x + w <= bx1 and by0 <= y and y + h <= by1:
                continue
            ovx = min(x + w, bx1) - max(x, bx0)
            ovy = min(y + h, by1) - max(y, by0)
            gapx = max(bx0 - (x + w), x - bx1, 0)
            gapy = max(by0 - (y + h), y - by1, 0)
            # rows above/below within the panel's columns, or columns beside it on its rows
            stacked = ovx > 0.5 * w and x >= bx0 - 3 and x + w <= bx1 + 3 and gapy <= max(6, 0.6 * (by1 - by0))
            beside = ovy > 0.5 * h and y >= by0 - 3 and y + h <= by1 + 3 and gapx <= 6 and area / max(w * h, 1) > 0.4
            if stacked or beside:
                bx0, by0, bx1, by1 = min(bx0, x), min(by0, y), max(bx1, x + w), max(by1, y + h)
                grown = True
    return bx0, by0, bx1, by1


def click_reactions(frames: dict, n: int, pw: int, ph: int, fps: float, W: int, H: int, clicks,
                    thresh: int = 14, raw=None) -> list:
    """For each click: the solid region that differs between just before and 0.6 s after
    (a dialog, menu or dropdown it opened, or closed). Dimming overlays barely pass the
    threshold; text-only changes are not solid, so both are ignored.

    `frames`: grey proxy pictures (pw * ph bytes) by sample number; those of
    _click_frame_indices and the last of the `n` samples are all it reads."""
    if n == 0:
        return []
    sx, sy = W / pw, H / ph
    out, done = [], {}
    for t in clicks:
        a = min(max(round((t - 0.1) * fps), 0), n - 1)
        b = min(max(round((t + 0.6) * fps), 0), n - 1)
        if b <= a:
            out.append((t, None))
            continue
        if (a, b) not in done:              # clicks in quick succession look at the same two pictures
            done[a, b] = _reaction(frames[a], frames[b], pw, ph, thresh, raw, a / fps, b / fps)
        r = done[a, b]
        out.append((t, None if r is None else (r[0] * sx, r[1] * sy, r[2] * sx, r[3] * sy)))
    return out


def _click_frame_indices(clicks, fps: float) -> set:
    want = set()
    for t in clicks:
        want.add(max(0, int(round((t - 0.1) * fps))))
        want.add(max(0, int(round((t + 0.6) * fps))))
    return want


def _stream_proxy(raw: Path, fps: float, pw: int, ph: int, thresh: int):
    """The recording as small grey pictures, `fps` of them a second, one at a time (never
    the whole file in memory), each with the mask of what changed since the one before:
    (picture, changed), pw * ph bytes each.

    ffmpeg does the per-pixel work and writes three planes a sample: the picture, the
    picture with the one before taken off it and cut at `thresh`, and a spare copy (the
    grey picture is spread over three planes because tblend can treat planes, not parts
    of one, differently). tpad repeats the first picture, so that it has one before it
    too and comes out with nothing changed."""
    from .ff import ffmpeg_bin
    vf = (f"fps={fps},scale={pw}:{ph}:flags=area,format=gray,tpad=start=1:start_mode=clone,format=gbrp,"
          f"tblend=c1_mode=difference,lut=b='gt(val,{int(thresh)})*255'")
    # one filter thread: on pictures this small, handing out rows costs more than it saves
    cmd = [ffmpeg_bin(), "-v", "error", "-filter_threads", "1", "-i", str(raw), "-vf", vf,
           "-f", "rawvideo", "-pix_fmt", "gbrp", "-"]
    size = pw * ph
    for buf in grid.read(cmd, 3 * size):
        yield buf[:size], buf[size:2 * size]


def _with_changes(frames, size: int, thresh: int):
    """What _stream_proxy gives, for pictures that are already here."""
    prev = None
    for f in frames:
        f = bytes(f)
        if len(f) != size:
            raise ValueError(f"a proxy picture is {size} bytes, not {len(f)}")
        yield f, bytes(size) if prev is None else grid.differ(f, prev, thresh)
        prev = f


def compute_activity(raw: Path, W: int, H: int, cfg: AOIConfig | None = None, frames=None, clicks=()) -> Activity:
    """`frames` (grey proxy pictures as bytes, cfg.proxy_w wide, one a sample) stands in for
    the decoding (tests)."""
    cfg = cfg or AOIConfig()
    pw = cfg.proxy_w
    ph = max(2, int(round(pw * H / W / 2)) * 2)
    decoded = frames is None
    if decoded:
        source = _stream_proxy(raw, cfg.fps, pw, ph, cfg.diff_thresh)
    else:
        source = _with_changes(frames, pw * ph, cfg.diff_thresh)
    sx, sy = W / pw, H / ph
    area = pw * ph
    want = _click_frame_indices(clicks, cfg.fps)
    keep: dict = {}
    fracs: list = []
    blobs: list = []
    prev = None
    for i, (cur, ch) in enumerate(source):
        if i in want:
            keep[i] = cur
        changed = ch.count(grid.SET)
        if changed / area > 0.05:
            dim = _dimmed(cur, prev, ch, 200, 0.4)
            if dim is not None:
                ch = grid.without(ch, dim)
                changed = ch.count(grid.SET)
        fracs.append(changed / area)
        row = []
        if changed:
            # 4 pixels to each side, horizontal only: glyphs merge into words/lines, lines stay apart
            for x, y, w, h, _ in grid.regions(ch, pw, ph, reach=4):
                row.append((x * sx, y * sy, (x + w) * sx, (y + h) * sy, grid.count(ch, pw, x, y, w, h) / area))
        blobs.append(row)
        prev = cur
    n = len(fracs)
    if n:
        keep[n - 1] = prev            # click_reactions clips indices past the end to the last picture
    act = Activity([i / cfg.fps for i in range(n)], fracs, blobs, W, H)
    act.reactions = click_reactions(keep, n, pw, ph, cfg.fps, W, H, clicks, cfg.diff_thresh,
                                    raw if decoded else None)
    return act


ACTIVITY_CACHE = "aoi-activity-v9.json"
OLD_ACTIVITY_CACHES = ("aoi-activity-v8.pkl",)      # pickle: never read again (see cached_activity)


def activity_to_doc(act: Activity) -> dict:
    return {"w": int(act.w), "h": int(act.h),
            "t": [float(v) for v in act.t], "frac": [float(v) for v in act.frac],
            "blobs": [[[float(v) for v in b] for b in row] for row in act.blobs],
            "reactions": [[float(t), None if r is None else [float(v) for v in r]] for t, r in act.reactions]}


def activity_from_doc(doc) -> Activity:
    """The Activity a cache file describes. Anything that is not exactly numbers in the
    expected shape raises (ValueError, TypeError, KeyError) and the cache is worked out again."""
    def nums(xs, n):
        out = tuple(float(v) for v in xs)
        if len(out) != n:
            raise ValueError("wrong length")
        return out
    t = [float(v) for v in doc["t"]]
    frac = [float(v) for v in doc["frac"]]
    blobs = [[nums(b, 5) for b in row] for row in doc["blobs"]]
    if not (len(t) == len(frac) == len(blobs)):
        raise ValueError("lengths differ")
    act = Activity(t, frac, blobs, int(doc["w"]), int(doc["h"]))
    act.reactions = [(float(tc), None if r is None else nums(r, 4)) for tc, r in doc["reactions"]]
    return act


def cached_activity(project_dir: Path, tl: Timeline, cfg: AOIConfig | None = None) -> Activity:
    """The frame-difference analysis of a take, kept next to it as JSON. It used to be a
    pickle: loading one runs whatever code the file names, and a recording folder is something
    people pass around (a shared drive, an archive someone sent). A pickle left by an older
    version is deleted unread."""
    import json
    from . import fsutil
    project_dir = Path(project_dir)
    from .project import Project
    raw = Project(project_dir).raw
    for name in OLD_ACTIVITY_CACHES:
        try:
            (project_dir / name).unlink(missing_ok=True)
        except OSError:
            pass
    cache = project_dir / ACTIVITY_CACHE
    try:
        if cache.stat().st_mtime >= raw.stat().st_mtime:
            return activity_from_doc(json.loads(cache.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    act = compute_activity(raw, tl.w, tl.h, cfg, clicks=[c["t"] for c in tl.clicks])
    try:
        fsutil.atomic_write_text(cache, json.dumps(activity_to_doc(act), separators=(",", ":")), durable=False)
    except OSError:
        pass                                    # a read-only folder: the analysis still stands
    return act


def estimate_line_h(tl: Timeline, act: Activity, cfg: AOIConfig) -> float:
    """Text line height (video px). Preferred: the line *pitch*, i.e. the
    vertical spacing between rows of new text that appear together (command
    output). Fallback: the height of what changes while typing (caret cell)."""
    scale = float(tl.capture.get("scale", 1.0) or 1.0)
    lo, hi = 9 * scale, 48 * scale
    pitches = []
    tol = 3.5 * scale
    terms = {c.lower() for c in (tl.capture.get("terminals") or [])} | TERMINAL_CLASSES
    for t, blobs in zip(act.t, act.blobs):
        win = tl.focused_window_at(t)
        if win is None or str(win.get("class", "")).lower() not in terms:
            continue          # app list rows / cards have a much larger pitch than text lines
        wr = tuple(win["rect"])
        rows = sorted((b for b in blobs if b[4] < 0.02 and (b[3] - b[1]) < hi
                       and (wr is None or _inside((b[0] + b[2]) / 2, (b[1] + b[3]) / 2, wr))), key=lambda b: b[1])
        # adjacent left-aligned rows of new text: command output, list items
        for a, b in zip(rows, rows[1:]):
            d = b[1] - a[1]
            if lo <= d <= hi and abs(a[0] - b[0]) <= 2 * tol and (a[3] - a[1]) < d and (b[3] - b[1]) < d:
                pitches.append(d)
    if len(pitches) >= 6:
        edges = num.arange(lo, hi + 2 * scale, 2 * scale)
        h = [0] * (len(edges) - 1)
        for p in pitches:                   # bins [edge, next edge); the last one takes its upper edge too
            if edges[0] <= p <= edges[-1]:
                h[min(len(h) - 1, bisect_right(edges, p) - 1)] += 1
        # the lowest strong peak: rows that skipped a line in a sample show up at 2x the pitch
        strong = 0.25 * max(h)
        k = next(i for i, v in enumerate(h) if v >= strong)
        near = [p for p in pitches if edges[max(0, k - 1)] <= p <= edges[min(len(edges) - 1, k + 2)]]
        return float(statistics.median(near))
    keys = sorted(k["t"] for k in tl.keys)
    hs = []
    j = 0
    for i, t in enumerate(act.t):
        while j < len(keys) and keys[j] < t - 0.3:
            j += 1
        if j < len(keys) and keys[j] <= t:
            win = tl.focused_window_at(t)
            wr = tuple(win["rect"]) if win else None
            for (x0, y0, x1, y1, a) in act.blobs[i]:
                h = y1 - y0
                if a < 0.01 and 5 * scale <= h <= 60 * scale and (wr is None or _inside((x0 + x1) / 2, (y0 + y1) / 2, wr)):
                    hs.append(h)
    if len(hs) < 5:
        return 18.0 * scale
    # the caret (a full cell in most terminals) dominates what changes while typing
    return float(num.clip(num.percentile(hs, 75), 10 * scale, 48 * scale))


# ------------------------------------------------------------------ helpers
def transitions(act: Activity, cfg: AOIConfig) -> list[tuple[float, float]]:
    """Intervals where most of the screen changed (workspace slides, fullscreen, ...)."""
    out = []
    on = None
    for t, f in zip(act.t, act.frac):
        if f >= cfg.transition_frac:
            on = t if on is None else on
            end = t
        elif on is not None:
            out.append((on - 1 / cfg.fps, end + 0.5 / cfg.fps))
            on = None
    if on is not None:
        out.append((on - 1 / cfg.fps, end))
    return out


def _union(rects):
    rects = [r for r in rects if r is not None]
    if not rects:
        return None
    return (min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects))


def _inside(px, py, r, pad=0.0):
    return r is not None and r[0] - pad <= px <= r[2] + pad and r[1] - pad <= py <= r[3] + pad


def _open_layers(tl: Timeline, t: float) -> list:
    state: dict = {}
    for l in tl.layers:
        if l["t"] > t:
            break
        if l["open"] and l["rect"]:
            state[l["namespace"]] = l
        else:
            state.pop(l["namespace"], None)
    return list(state.values())


TOAST_PAD = 0.8           # s around a change of the card count: the card sliding in or fading out


def _toast_rects(tl: Timeline, t: float) -> list:
    """Where notification cards are on this recording around time t (corner boxes), from the
    shell's own count and the notification area of the recorded monitor. The top of the area,
    tall enough for that many cards with action buttons, like the privacy boxes."""
    areas = tl.capture.get("notification_areas") or []
    evs = getattr(tl, "toasts", None) or []
    if not areas or not evs:
        return []
    n, cur = 0, int(evs[0]["count"])          # the first count is what was already there
    for e in evs:
        if e["t"] <= t - TOAST_PAD:
            cur = int(e["count"])
        elif e["t"] <= t + TOAST_PAD:
            n = max(n, cur, int(e["count"]))  # the count before and after a change in the window
            cur = int(e["count"])
        else:
            break
    n = max(n, cur) if not any(t - TOAST_PAD < e["t"] <= t + TOAST_PAD for e in evs) else n
    if n <= 0:
        return []
    vs = float(tl.capture.get("scale", 1.0) or 1.0)
    out = []
    for ax0, ay0, ax1, ay1 in areas:
        x0, y0, x1, y1 = max(0.0, ax0), max(0.0, ay0), min(tl.w, ax1), min(tl.h, ay1, ay0 + (60 + 150 * n) * vs)
        if x1 - x0 >= 8 and y1 - y0 >= 8:     # (an area on another monitor is not in this recording)
            out.append((x0, y0, x1, y1))
    return out


def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / u if u > 0 else 0.0


def _clip(r, W, H):
    if r is None:
        return None
    x0, y0, x1, y1 = max(0, r[0]), max(0, r[1]), min(W, r[2]), min(H, r[3])
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None


@dataclass
class AOITrack:
    t: list               # sample times (s), rising
    rect: list            # per sample (x0, y0, x1, y1) or None
    kind: list            # per sample str | None
    focus: list           # per sample (x, y) or None: freshest change (caret / newest output)
    transitions: list     # [(t0, t1)]
    line_h: float         # text line height estimate (video px)
    idle: list | None = None   # per sample: only the followed window is named (window mode, nothing happening)

    def _sample(self, t: float) -> int:
        """The last sample at or before t (the first one for an earlier t)."""
        return min(max(bisect_right(self.t, t) - 1, 0), len(self.t) - 1)

    def at(self, t: float):
        if len(self.t) == 0:
            return None, None, None
        i = self._sample(t)
        return self.rect[i], self.kind[i], self.focus[i]

    def idle_at(self, t: float) -> bool:
        """Window mode with nothing happening: the sample names the followed window itself.
        That is where the camera rests, not something a shot has to show."""
        if not self.idle or len(self.t) == 0:
            return False
        return bool(self.idle[self._sample(t)])

    def in_transition(self, t: float, pad: float = 0.0) -> bool:
        return any(a - pad <= t <= b + pad for a, b in self.transitions)

    def to_json(self):
        r = lambda v: None if v is None else [round(float(x), 1) for x in v]
        return {"t": [round(float(x), 3) for x in self.t], "rect": [r(x) for x in self.rect], "kind": self.kind,
                "focus": [r(x) for x in self.focus], "transitions": self.transitions, "line_h": self.line_h}


def build_aoi(tl: Timeline, act: Activity | None, cfg: AOIConfig | None = None) -> AOITrack:
    cfg = cfg or AOIConfig()
    W, H = tl.w, tl.h
    scale = float(tl.capture.get("scale", 1.0) or 1.0)
    line_h = estimate_line_h(tl, act, cfg) if act is not None else 18.0 * scale
    if act is None:
        return AOITrack([], [], [], [], [], line_h)
    terms = {c.lower() for c in (tl.capture.get("terminals") or [])} | TERMINAL_CLASSES
    # wf-recorder bakes the pointer into the video; Omarchy hides it on every key press
    baked = bool(tl.capture.get("cursor_baked"))
    ptr_r = 40.0 * scale
    trans = transitions(act, cfg)
    idle_idx: set = set()
    # workspace switches are cuts even when the two workspaces look alike (Omarchy switches
    # instantly; with animations on, the frame-diff interval above covers the slide)
    cur_ws = None
    for w in tl.workspaces:
        if w.get("special"):
            continue
        if w["name"] == cur_ws:      # e.g. the special workspace closing: same workspace again
            continue
        first = cur_ws is None
        cur_ws = w["name"]
        if first and w["t"] < 0.2:
            continue
        a, b = w["t"] - 0.5 / cfg.fps, w["t"] + 1.5 / cfg.fps
        trans.append((a, b))
    trans.sort()
    merged = []
    for a, b in trans:
        if merged and a <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    trans = merged
    # typing = plain keys (Shift allowed); Super+Return, Ctrl+S... are commands, not typing
    keys = sorted(k["t"] for k in tl.keys if not (set(k.get("mods", [])) & {"ctrl", "alt", "super"}))
    clicks = sorted(c["t"] for c in tl.clicks)
    # pointer activity instants: real movement (> 6 px) or clicks
    pmoves = []
    lx = ly = None
    for t, x, y in zip(tl.moves_t, tl.moves_x, tl.moves_y):
        if lx is None:
            lx, ly = x, y           # where the pointer rests when recording starts is not movement
        elif abs(x - lx) + abs(y - ly) > 10 * scale:   # a resting hand jitters a few px
            pmoves.append(t)
            lx, ly = x, y
    # the instants the recorded pointer disappears: the first key after the pointer moved or
    # clicked. Right after a click (a terminal clicked to focus it) the hiding pointer is a
    # change right where the click was, which read as typing there: the camera went to the
    # empty spot that was clicked before finding the prompt
    hides: list = []
    if baked:
        acts_p = sorted(pmoves + [c["t"] for c in tl.clicks])
        last_key = -1.0
        for kt in keys:
            pi = bisect_right(acts_p, kt)
            if pi > 0 and acts_p[pi - 1] > last_key:
                hides.append(kt)
            last_key = kt
    layout_t = sorted(c["t"] for c in tl.layout_changes if c["reason"] in ("close", "move", "resize", "fullscreen"))
    open_t = sorted(c["t"] for c in tl.layout_changes if c["reason"] == "open")

    def recent(arr, t, span):
        i = bisect_right(arr, t)
        return i > 0 and t - arr[i - 1] <= span

    target = tl.capture.get("target") if tl.capture.get("mode") == "window" else None
    rects, kinds, foci = [], [], []
    bigflags: list = []
    scroll_until = -1.0
    panels: list = []          # dialogs / menus / popups that opened and are still open
    reactions = sorted(getattr(act, "reactions", []) or [], key=lambda r: r[0])
    ri = 0
    tiny = cfg.tiny_area
    for i, t in enumerate(act.t):
        if any(a <= t <= b + 0.35 for a, b in trans):    # the new screen settling in is not activity
            rects.append(None); kinds.append(None); foci.append(None); bigflags.append(False)
            panels = []
            continue
        win = tl.focused_window_at(t)
        if panels and win is not None and panels[-1]["win"] != win.get("address"):
            panels = []
        panels = [p for p in panels if t - p["t0"] < 30.0]
        while ri < len(reactions) and reactions[ri][0] + 0.15 <= t:
            tc, rr = reactions[ri]
            ri += 1
            if rr is None:
                continue
            hit = next((p for p in panels if _iou(p["rect"], rr) > 0.4), None)
            if hit is not None:
                panels.remove(hit)          # the same region changed back: it closed
            else:
                panels.append({"rect": rr, "t0": tc + 0.15, "win": win.get("address") if win else None})
        if target:   # window mode: the followed window is the frame of reference
            tr = tl.window_rect_at(t, target)
            win = {"rect": tr, "class": win.get("class", "") if win else ""} if tr else win
        wrect = _clip(tuple(win["rect"]) if win else None, W, H)
        cx, cy = tl.cursor_at(t)
        # a dialog drawn dark on a dark page changes only its text and border, so it is not
        # the solid region click_reactions looks for. It still appears as one compact blob
        # in the focused window within a second of the click; the same blob again is it closing.
        if wrect is not None and recent(clicks, t, 1.0):
            for (x0, y0, x1, y1, a) in act.blobs[i]:
                box = (x1 - x0) * (y1 - y0) / (W * H)
                if a < cfg.panel_area or box > cfg.panel_max or not _inside((x0 + x1) / 2, (y0 + y1) / 2, wrect):
                    continue
                br = (float(x0), float(y0), float(x1), float(y1))
                hit = next((p for p in panels if _iou(p["rect"], br) > 0.4), None)
                if hit is None:
                    panels.append({"rect": br, "t0": float(t), "win": win.get("address") if win else None})
                elif t - hit["t0"] > 0.5:
                    panels.remove(hit)          # the same region changed again: it closed
                else:
                    hit["rect"] = _union([hit["rect"], br])     # still fading in
        typing = recent(keys, t, cfg.typing_window)
        terminal_typing = typing and win is not None and str(win.get("class", "")).lower() in terms
        pointer = recent(pmoves, t, cfg.pointer_window) or recent(clicks, t, cfg.pointer_window)
        layout = recent(layout_t, t, cfg.layout_window) or recent(open_t, t, cfg.open_window)
        # notification toasts (layers without keyboard focus) are never the subject
        toasts = [l["rect"] for l in _open_layers(tl, t) if not l["keyboard"]] + _toast_rects(tl, t)
        # gather recent blobs (lookback depends on mode) that pass the filters
        span = cfg.typing_lookback if typing else 0.6
        lo = bisect_left(act.t, t - span)
        kept, freshest, fresh_h, big = [], None, 0.0, False
        term_ink = None
        now_area, now_rows, now_y0, now_y1 = 0.0, 0, float("inf"), float("-inf")
        for j in range(lo, i + 1):
            for (x0, y0, x1, y1, a) in act.blobs[j]:
                bx, by = (x0 + x1) / 2, (y0 + y1) / 2
                if toasts and any(_inside(bx, by, r, pad=4) for r in toasts):
                    continue
                if baked and abs(bx - cx) < ptr_r and abs(by - cy) < ptr_r \
                        and (x1 - x0) < 2 * ptr_r and (y1 - y0) < 2 * ptr_r \
                        and (not pointer or recent(hides, act.t[j], 0.25)):
                    continue                        # the recorded pointer hiding/showing while typing
                in_win = _inside(bx, by, wrect)
                near_ptr = pointer and math.hypot(bx - cx, by - cy) < cfg.near_cursor
                if not (in_win or near_ptr):
                    continue                        # clocks, notifications, other windows
                if a < tiny and not typing and not near_ptr:
                    continue                        # blinking caret / spinner while idle
                if wrect is not None and in_win:
                    wa = (wrect[2] - wrect[0]) * (wrect[3] - wrect[1]) / (W * H)
                    if a > cfg.scroll_frac * wa:
                        big = True
                    if j == i:
                        now_area += a
                        now_rows += 1
                        now_y0, now_y1 = min(now_y0, y0), max(now_y1, y1)
                kept.append((x0, y0, x1, y1))
                if terminal_typing and in_win and j >= i - 2 and y1 - y0 <= 4 * line_h:
                    term_ink = ((bx, by), y1 - y0)
                if j == i or freshest is None:
                    if j >= i - 2:
                        freshest, fresh_h = ((x0 + x1) / 2, (y0 + y1) / 2), y1 - y0
        if wrect is not None and not big:
            # scrolling text: many rows change at once over most of the window's height
            wa = (wrect[2] - wrect[0]) * (wrect[3] - wrect[1]) / (W * H)
            wh = wrect[3] - wrect[1]
            if now_rows >= 6 and (now_y1 - now_y0) > 0.55 * wh and now_area > 0.03 * wa:
                big = True
        bigflags.append(bool(big))
        if big:
            scroll_until = t + 0.6
        if (big or t < scroll_until) and wrect is not None:
            rects.append(wrect); kinds.append("scroll"); foci.append(freshest)
        elif typing and kept:
            if term_ink is not None:
                # Recent glyphs still identify the command while a large repaint lingers
                # in the lookback. Keep single-line changes at any width.
                text = [r for r in kept if r[2] - r[0] <= 0.5 * W or r[3] - r[1] <= 4 * line_h]
                if len(text) < len(kept):
                    kept = text
                    freshest, fresh_h = term_ink
            u = _union(kept)
            m = cfg.margin_lines * line_h
            x0 = u[0] - m
            if terminal_typing and wrect is not None:
                x0 = wrect[0]      # a command line reads from the prompt, not from the last few glyphs
            tr = _clip((x0, u[1] - m, u[2] + m, u[3] + m), W, H)
            kb = [l["rect"] for l in _open_layers(tl, t) if l.get("keyboard") and l.get("rect")]
            if kb and tr is not None and _inside((tr[0] + tr[2]) / 2, (tr[1] + tr[3]) / 2, kb[-1]):
                # typing into a menu or launcher: its text is no wider than the menu (the margin
                # round the glyphs made it wider than the 9:16 strip, which then cut the menu)
                L = kb[-1]
                tr = _clip((max(tr[0], L[0]), max(tr[1], L[1]), min(tr[2], L[2]), min(tr[3], L[3])), W, H) or tr
            rects.append(tr); kinds.append("typing")
            # the caret is where the newest glyphs are. A window painting itself while the
            # first keys arrive is not glyphs: its middle is not a caret (the camera would
            # frame, and the vertical crop widen for, the middle of the window)
            if freshest is not None and fresh_h <= 4 * line_h:
                foci.append(freshest)
            elif u[3] - u[1] <= 6 * line_h:
                foci.append(freshest or ((u[0] + u[2]) / 2, (u[1] + u[3]) / 2))
            else:
                foci.append(None)
        elif typing and wrect is not None:
            rects.append(wrect); kinds.append("typing"); foci.append(None)
        elif layout and wrect is not None:
            # every window that just changed (a split being dragged resizes both sides)
            recent_ch = [c for c in tl.layout_changes
                         if t - (cfg.open_window if c["reason"] == "open" else cfg.layout_window) <= c["t"] <= t]
            opened = [c for c in recent_ch if c["reason"] == "open"]
            if opened:      # a new window: it is the subject (its neighbours just make room)
                changed = [tl.window_rect_at(t + 0.35, opened[-1]["address"])]
                base = []
            else:           # a split being dragged resizes both sides
                changed = [tl.window_rect_at(t, c["address"]) for c in recent_ch if c["reason"] in ("resize", "move")]
                base = [wrect]
            u = _clip(_union(base + [tuple(r) for r in changed if r is not None]), W, H)
            rects.append(u or wrect); kinds.append("layout"); foci.append(None)
        elif kept and not pointer and any(_inside((k[0] + k[2]) / 2, (k[1] + k[3]) / 2, wrect) for k in kept) \
                and sum((k[2] - k[0]) * (k[3] - k[1]) for k in kept) > tiny * 4 * W * H:
            # new output in the focused window (command results, a page loading)
            ink = [k for k in kept if _inside((k[0] + k[2]) / 2, (k[1] + k[3]) / 2, wrect)]
            u = _union(ink)
            m = cfg.margin_lines * line_h
            x0 = wrect[0] if str(win.get("class", "")).lower() in terms else u[0] - m
            rects.append(_clip((x0, u[1] - m, u[2] + m, u[3] + m), W, H)); kinds.append("output")
            foci.append(None)
        elif pointer:
            pr = (cx - 110, cy - 90, cx + 110, cy + 90)
            near = [k for k in kept if math.hypot((k[0] + k[2]) / 2 - cx, (k[1] + k[3]) / 2 - cy) < cfg.near_cursor * 1.6]
            rects.append(_clip(_union([pr] + near), W, H)); kinds.append("pointer"); foci.append((cx, cy))
        elif target and wrect is not None:
            idle_idx.add(len(kinds))        # nothing is happening: the followed window is only the resting frame
            rects.append(wrect); kinds.append("layout"); foci.append(None)
        else:
            rects.append(None); kinds.append(None); foci.append(None)
        # a dialog / menu that is open frames whatever happens inside it, and right
        # after a click it opened, the click and the dialog together
        if panels and kinds[-1] in ("typing", "pointer", "output", None):
            r = rects[-1]
            for p in panels:
                pr = p["rect"]
                inside = r is not None and _inside((r[0] + r[2]) / 2, (r[1] + r[3]) / 2, pr, pad=line_h)
                fresh = t - p["t0"] < 1.0 and recent(clicks, p["t0"], 0.8)
                if fresh and r is not None and kinds[-1] == "pointer" and not inside \
                        and not _inside(cx, cy, pr, pad=3 * line_h):
                    # the pointer is leaving the dialog it opened: the dialog is the subject
                    rects[-1], kinds[-1], foci[-1] = pr, "output", None
                    continue
                if inside or (fresh and r is not None):
                    rects[-1] = _union([r, pr])
                    if kinds[-1] is None:
                        kinds[-1] = "pointer"
                elif r is None and t - p["t0"] < 0.6:
                    rects[-1], kinds[-1] = pr, "output"
    # scrolling must be sustained: one or two big redraws (a modal popping in over a
    # dimmed page, a page switch) are not a scrolling log
    bf = bigflags + [False] * (len(kinds) - len(bigflags))
    i = 0
    while i < len(kinds):
        if kinds[i] == "scroll":
            j = i
            while j < len(kinds) and kinds[j] == "scroll":
                j += 1
            if sum(bf[i:j]) < 3:
                for k in range(i, j):
                    rects[k], kinds[k], foci[k] = None, None, None
            i = j
        else:
            i += 1
    return AOITrack(act.t, rects, kinds, foci, trans, line_h,
                    [i in idle_idx and kinds[i] == "layout" for i in range(len(kinds))])
