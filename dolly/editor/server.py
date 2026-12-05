"""Local editor server (stdlib only).

Serves the single-page editor plus a small JSON API for one project. Binds to
127.0.0.1 on a random port. Who may talk to it:

- only this user: each connection's other end is looked up in the kernel's socket table
  and refused when another account owns it (peer_uid), so a token another local user
  got hold of does not open the editor (DOLLY_EDITOR_PEER_CHECK=0 in the editor's
  environment turns this one check off, for a system where it gets in the way);
- only with the per-session token (query `t` or header X-Dolly-Token);
- only this page: a Host or Origin that is not this server is refused (a web page in the
  user's own browser cannot post here, also not under a made-up host name).

The server caps concurrent connections and limits the total time to read each request's
headers, before any of these checks can take place.

The browser is not started with the token on its command line (any local user can read
command lines): it gets an address with a code that works once, and is sent on from
there (Editor.launch_code).

    GET  /                      editor page (token in query, or ?k= a launch code)
    GET  /api/project           timeline summary, segments, style, presets
    GET  /api/path?fps=30       camera path for preview (z, cx, cy, cursor)
    POST /api/save              {segments, style, trim, zoom_config}
    POST /api/auto              re-plan auto segments {zoom_config?, keep_manual?} -> {segments, zoom_config}
    POST /api/export            {format, quality, width, fps} -> starts job
    GET  /api/export/status     progress of the running job
    GET  /media/raw.mp4         the recording (Range requests supported)
    GET  /api/preview           preview readiness, independent of zoom analysis
    POST /api/preview           rebuild the current recording preview
    GET  /media/wallpaper/N     theme wallpaper thumbnails
    GET  /media/export/<name>   finished export
    POST /api/open              open exports folder / file with xdg-open
    POST /api/quit
    GET  /api/nav?seq=N         long-poll: the page follows navigation requests (one editor window)
    POST /api/navigate          {view, dir?}: another `dolly edit/library/settings` reuses this editor
    GET  /api/images            background images to offer (theme, ~/Pictures, uploaded)
    GET  /media/image?path=P    a checked background image (see dolly/images.py)
    POST /api/images/check      {path} -> image info or error
    POST /api/images/upload?name=N   raw image bytes from the browser's file dialog

Only one editor runs per session: serve() first looks for a live one (runtime
editor.json), asks it to navigate, focuses its window, and only starts a server
and a window when there is none.
"""
from __future__ import annotations

import fcntl
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time
import webbrowser
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import project as projmod
from ..events import Timeline
from ..render import export, shift_timeline
from ..zoom import Segment, ZoomConfig, build_segments

STATIC = Path(__file__).parent / "static"

GONE = -1          # peer_uid: the socket table has no such connection


def _tcp_key(addr) -> str:
    """ip:port the way /proc/net/tcp prints it (the address as the machine stores it)."""
    return "%08X:%04X" % (struct.unpack("=I", socket.inet_aton(addr[0]))[0], int(addr[1]))


def peer_uid(client, server, table: str = "/proc/net/tcp") -> int | None:
    """The user id that owns the other end of a loopback connection, from the kernel's
    socket table (readable by everyone; a process cannot keep its sockets out of it).
    GONE: the table has no such open connection (the client sent its request and hung up;
    the kernel lists what is left of a closed socket as root's, so it is never trusted).
    None: this system has no readable table, and the caller has only the token."""
    try:
        want = (_tcp_key(client), _tcp_key(server))
        with open(table, encoding="ascii", errors="replace") as f:
            for line in f:
                p = line.split()
                if len(p) > 7 and p[1] == want[0] and p[2] == want[1]:
                    return int(p[7]) if p[3] == "01" else GONE       # 01: established
    except (OSError, ValueError, TypeError, IndexError, struct.error):
        return None
    return GONE


LAUNCH_CODE_SECONDS = 120.0
WINDOW_START_GRACE = 8.0             # allow Chromium to map its app window and load the page
HEADER_TIMEOUT = 5.0
REQUEST_IO_TIMEOUT = 30.0


class EditorHTTPServer(ThreadingHTTPServer):
    max_connections = 32
    request_queue_size = max_connections

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # Reserve the slot before ThreadingHTTPServer starts a worker.
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _RequestReader(io.RawIOBase):
    """Apply one deadline across all socket reads of a request line and its headers."""

    def __init__(self, connection):
        self.connection = connection
        self.deadline = None

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("editor request headers timed out")
            self.connection.settimeout(remaining)
        return self.connection.recv_into(buffer)


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"running": False, "done": 0, "total": 0, "fps": 0.0, "out": None, "error": None}

    def update(self, **kw):
        with self.lock:
            self.state.update(kw)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def claim(self, **kw) -> bool:
        """Mark a job as running unless one already is, in one step: two requests at once (a
        double submit, export and share together) must not both start one."""
        with self.lock:
            if self.state.get("running"):
                return False
            self.state.update(kw, running=True)
            return True


class Editor:
    """One local app: the Library (home), the editor for one recording at a time, and Settings."""

    def __init__(self, pdir: Path | None, view: str = "edit"):
        self.proj = projmod.Project(pdir) if pdir else None
        self.view = view if pdir or view != "edit" else "library"
        self.token = secrets.token_urlsafe(16)
        self._codes: dict[str, float] = {}     # launch code -> when it stops working
        self._codes_lock = threading.Lock()
        self._window_starting: dict[str, float] = {}
        self.job = Job()
        self.last_ping = time.time()
        self.page_seen = 0.0             # last page load or navigation poll
        self.nav_seq = 0
        self.section = None                # a Settings group to scroll to (`dolly settings --section`)
        self.nav_cv = threading.Condition()
        self._plan_wait = False          # the page was given a take whose zoom plan is still coming
        self._previews: dict[Path, threading.Thread] = {}
        self._preview_lock = threading.Lock()

    def launch_code(self, window_mode: str | None = None) -> str | None:
        """A code for the address the browser is started with. It opens the editor once,
        within two minutes, and the browser is then sent on to the address with the token.
        The token itself would stay readable in the browser's command line for as long as
        the browser runs; a used code is worth nothing."""
        code = secrets.token_urlsafe(16)
        now = time.time()
        with self._codes_lock:
            if window_mode is not None:
                clock = time.monotonic()
                if self._window_starting.get(window_mode, 0) > clock:
                    return None
                self._window_starting[window_mode] = clock + WINDOW_START_GRACE
            for c in [c for c, end in self._codes.items() if end < now]:
                del self._codes[c]
            self._codes[code] = now + LAUNCH_CODE_SECONDS
        return code

    def take_launch_code(self, code) -> bool:
        if not isinstance(code, str):
            return False
        with self._codes_lock:
            end = None
            for c in list(self._codes):                    # compare every one in constant time
                if hmac.compare_digest(c.encode(), code.encode()):
                    end = self._codes.pop(c)
        return end is not None and end >= time.time()

    def start_preview(self, *, rebuild: bool = False) -> None:
        """Encode the browser-friendly preview of the open take in the background. The
        window opens and shows the take's timeline at once; the page loads the video when
        /api/preview says the preview is ready. (It used to be encoded before the window opened:
        a wait that grew with the length of the take.)"""
        proj = self.proj
        if not proj:
            return
        d = proj.dir
        with self._preview_lock:
            self._previews = {path: worker for path, worker in self._previews.items() if worker.is_alive()}
            if d in self._previews or not proj.raw.exists() or (not rebuild and _current_preview(d, proj.raw)):
                return
            worker = threading.Thread(target=ensure_preview, args=(d,),
                                      kwargs={"rebuild": True} if rebuild else {}, daemon=True)
            self._previews[d] = worker
            worker.start()

    def preview_pending(self) -> bool:
        proj = self.proj
        with self._preview_lock:
            worker = self._previews.get(proj.dir) if proj else None
            return worker is not None and worker.is_alive()

    def preview_status(self) -> dict:
        proj = self.proj
        if not proj or not proj.raw.exists():
            return {"preview": "missing"}
        return {"preview": "pending" if self.preview_pending() else "ready"}

    def plan_pending(self) -> bool:
        """The open take's zoom plan is still being worked out (dolly.analysis). A job that
        died (crash, logout) is started again here: opening the take heals it."""
        from .. import analysis
        info = analysis.pending(self.proj.dir) if self.proj else None
        if info is None:
            return False
        now = time.time()
        # Stop starts the job itself; give it (and one we started) a moment to take the lock
        if now - float(info.get("since") or 0) > 15 and now - getattr(self, "_plan_spawned", 0.0) > 15                 and not analysis.running(self.proj.dir):
            self._plan_spawned = now
            analysis.spawn(self.proj.dir)
        return True

    def plan_payload(self) -> dict:
        """What the page asks for while it waits: the plan once it is there."""
        preview = "pending" if self.preview_pending() else "ready"
        if self.plan_pending():
            return {"analysis": "pending", "preview": preview}
        data = self.proj.load()
        tl = self.timeline(data["style"])
        zcfg = ZoomConfig.from_dict(data.get("zoom_config"))
        segs = data["segments"]
        if segs is None:
            segs = [s.to_dict() for s in _plan(tl, zcfg, self.aoi(tl, zcfg))]
        self._plan_wait = False          # from here on the page's segments and speed are saved again
        return {"analysis": "ready", "preview": preview, "segments": segs, "speed": data.get("speed") or []}

    def navigate(self, view: str, pdir: Path | None = None, section: str | None = None) -> dict:
        """Show another view / recording in the existing window (bumps the sequence the
        page long-polls on)."""
        if view not in ("edit", "share", "library", "settings"):
            raise ValueError(f"unknown view {view}")
        if pdir is not None and (not self.proj or self.proj.dir != pdir.resolve()):
            self.open(pdir)
        self.view = "edit" if view == "share" else view
        if self.view == "edit" and not self.proj:
            self.view = "library"
        self.section = str(section) if section and self.view == "settings" else None
        with self.nav_cv:
            self.nav_seq += 1
            self.nav_cv.notify_all()
        return self.nav_state()

    def nav_state(self) -> dict:
        return {"seq": self.nav_seq, "view": self.view, "project": self.proj.name if self.proj else None,
                "section": self.section, "page": time.time() - self.page_seen < 30}

    def wait_nav(self, seq: int, timeout: float = 25.0) -> dict:
        self.page_seen = time.time()
        with self.nav_cv:
            self.nav_cv.wait_for(lambda: self.nav_seq > seq, timeout=timeout)
        self.page_seen = time.time()
        return self.nav_state()

    def open(self, pdir: Path):
        """Switch the editor to another recording from the Library."""
        from .. import library
        d = Path(pdir).resolve()
        root = projmod.videos_root().resolve()
        if root not in d.parents or not (d / "events.json").exists():
            raise ValueError("not a finalized recording in the library")
        if not projmod.Project(d).raw.exists():
            raise ValueError("the raw video of this recording was cleaned up; its exports are still in the library")
        self.proj = projmod.Project(d)
        self._aoi = None
        self._plan_wait = False
        self.start_preview()
        self.view = "edit"
        library.index(refresh=False, posters=False)
        return {"ok": True, "dir": str(d)}

    def app_payload(self) -> dict:
        snap = projmod.theme_snapshot()
        return {"view": self.view, "project": self.proj.name if self.proj else None,
                "theme": {**snap, "gradients": projmod.gradient_presets(snap["colors"])},
                "version": _version(), "videos_root": str(projmod.videos_root()), "nav_seq": self.nav_seq,
                "section": self.section}

    def settings_payload(self) -> dict:
        from .. import config as cfgmod
        out = cfgmod.describe()
        from ..share import config as scfg
        try:
            sc = scfg.load()
            out["share_targets"] = [_public_target(n, t) for n, t in sc["targets"].items()]
            out["share_default"] = sc["default"]
        except scfg.ConfigError as e:
            out["share_targets"], out["share_error"] = [], str(e)
        out["share_path"] = str(scfg.config_path())
        out["hotkeys"] = hotkeys()
        from .. import integration
        out["shortcuts"] = integration.shortcut_view()
        out["set_up"] = integration.status(check_live=False)["set_up"]
        out["mic_devices"] = mic_devices()
        out["videos_root"] = str(projmod.videos_root())
        out["theme"] = projmod.theme_snapshot()
        out["capture_bakes_cursor"] = capture_bakes_cursor()
        return out

    def timeline(self, style=None) -> Timeline:
        tl = Timeline.load(self.proj.events)
        if style:
            shift_timeline(tl, float(style.get("sync_offset", 0.0)))
        return tl

    def project_payload(self) -> dict:
        from ..config import export_frame_rates
        data = self.proj.load()
        tl = self.timeline(data["style"])
        zcfg = ZoomConfig.from_dict(data.get("zoom_config"))
        segs = data["segments"]
        waiting = self.plan_pending()
        self._plan_wait = waiting
        if waiting:
            segs = []                    # shown at once; /api/plan delivers the zooms when they are ready
        elif segs is None:
            segs = [s.to_dict() for s in _plan(tl, zcfg, self.aoi(tl, zcfg))]
        colors = projmod.theme_colors()
        from .. import captions as captions_mod
        cues = captions_mod.load(self.proj.dir)
        return {
            "analysis": "pending" if waiting else "ready",
            "preview": "pending" if self.preview_pending() else "ready",
            "name": self.proj.name, "dir": str(self.proj.dir),
            "video": {"w": tl.w, "h": tl.h, "fps": tl.fps, "duration": tl.duration},
            "export_fps": export_frame_rates(),
            "capture": tl.capture,
            "clicks": [{"t": c["t"], "x": c["x"], "y": c["y"]} for c in tl.clicks],
            "keys": [{"t": k["t"], "key": k["key"], "mods": k["mods"]} for k in tl.keys],
            "segments": segs, "style": data["style"], "trim": data["trim"] or [0, tl.duration],
            "speed": data.get("speed") or [], "privacy": data.get("privacy") or [],
            "cuts": __import__("dolly.timemap", fromlist=["clean_cuts"]).clean_cuts(data.get("cuts")),
            "has_audio": self.has_audio(), "has_webcam": any((self.proj.dir / n).exists() for n in ("webcam.mkv", "webcam.mp4")),
            "has_captions": bool(cues),
            "audio_tracks": tl.capture.get("audio_tracks") or [], "mic_mutes": tl.capture.get("mic_mutes") or [],
            "camera_mode": tl.capture.get("camera_mode", "off"),
            "webcam_offset": float(tl.capture.get("webcam_offset", 0.0) or 0.0),
            "captions": cues, "transcriber": captions_mod.backend(),
            "styles": list_styles(),
            "zoom_config": zcfg.to_dict(),
            "title": (data.get("title") or ""),
            "theme": {**projmod.theme_snapshot(), "colors": colors,
                      "pinned": data["style"].get("theme"),
                      "gradients": projmod.gradient_presets(projmod.style_colors(data["style"])),
                      "wallpapers": [str(p) for p in projmod.wallpapers()]},
            "exports": sorted([p.name for p in self.proj.exports.glob("*") if p.suffix in (".mp4", ".gif")])
            if self.proj.exports.exists() else [],
        }

    def has_audio(self) -> bool:
        from ..ff import probe
        if any((self.proj.dir / t["file"]).exists() for t in (self.timeline().capture.get("audio_tracks") or [])):
            return True
        return any(s.get("codec_type") == "audio" for s in probe(self.proj.raw).get("streams", []))

    def path_payload(self, fps: float, body: dict | None = None, aspect: str = "16:9") -> dict:
        data = self.proj.load()
        if body:
            data["style"] = projmod.deep_merge(data["style"], body.get("style"))
            if body.get("segments") is not None:
                data["segments"] = body["segments"]
        tl = self.timeline(data["style"])
        zcfg = ZoomConfig.from_dict(data.get("zoom_config"))
        if self.plan_pending():
            aoi, segs = None, []         # an un-zoomed preview until the plan arrives
        else:
            aoi = self.aoi(tl, zcfg)
            segs = [Segment.from_dict(s) for s in data["segments"]] if data["segments"] is not None \
                else _plan(tl, zcfg, aoi)
        from ..render import Compositor
        comp = Compositor(tl, projmod.deep_merge(data["style"], {"output": {"fps": fps}}), segs, zcfg, 0.0,
                          tl.duration, aspect=aspect or "16:9", aoi=aoi)
        times = [i / fps for i in range(int(round(tl.duration * fps)))]
        cur_a = [round(comp.cursor_alpha(t), 2) for t in times]
        shapes = {}
        if comp.shapes:
            for i in range(0, len(times), max(1, int(fps / 10))):
                sh = comp.cursor_shape(times[i])
                if sh != "arrow":
                    shapes[i] = sh
        r = lambda a: [round(float(v), 1) for v in a]  # noqa: E731
        if aspect and aspect != "16:9":
            c = comp.crop
            return {"fps": fps, "aspect": aspect, "cx": r(c.cx), "cy": r(c.cy), "cw": r(c.cw), "ch": r(c.ch),
                    "cur_x": r(c.cur_x), "cur_y": r(c.cur_y), "cur_a": cur_a, "cur_shape": shapes,
                    "cuts": list(c.cuts or []),
                    "geom": {"W": tl.w, "H": tl.h, "OW": comp.lay.OW, "OH": comp.lay.OH, "card": list(comp.card),
                             "card_r": comp.card_r, "cursor_base": comp.lay.cursor_base}}
        lay, p = comp.lay, comp.path
        return {**p.to_json(), "cur_a": cur_a, "cur_shape": shapes,
                "geom": {"W": lay.geom.W, "H": lay.geom.H, "px": lay.geom.px, "py": lay.geom.py,
                         "CW": lay.geom.CW, "CH": lay.geom.CH, "OW": lay.OW, "OH": lay.OH,
                         "radius_v": lay.radius_v, "cursor_base": lay.cursor_base}}

    def aoi(self, tl, zcfg):
        if not zcfg.use_aoi:
            return None
        if getattr(self, "_aoi", None) is None or self._aoi[0] != (tl.duration, len(tl.keys)):
            from ..render import load_aoi
            self._aoi = ((tl.duration, len(tl.keys)), load_aoi(self.proj.dir, tl, zcfg))
        return self._aoi[1]

    def save(self, body: dict):
        from .. import analysis
        if self._plan_wait:
            # the page still holds "no zooms yet": its segments and speed must not replace
            # the plan that is on its way (it asks /api/plan, then they are saved again)
            body = {k: v for k, v in body.items() if k not in ("segments", "speed")}
        with analysis.project_lock(self.proj.dir):
            self._save(body)

    def _save(self, body: dict):
        data = self.proj.load()
        for k in ("segments", "style", "trim", "zoom_config", "speed", "privacy"):
            if k in body:
                data[k] = body[k]
        if "captions" in body:
            from ..captions import clean_cues
            data["captions"] = clean_cues(body["captions"])
        if "cuts" in body:
            from ..timemap import clean_cuts
            data["cuts"] = clean_cuts(body["cuts"])
        bg = (data.get("style") or {}).get("background")
        if isinstance(bg, dict) and bg.get("type") == "wallpaper":
            # export opens this path: only a checked image (never an arbitrary file the page names)
            from .. import images
            try:
                bg["path"] = str(images.check(bg.get("path", "")))
            except images.ImageError as e:
                raise ValueError(f"background image: {e}") from None
            bg.pop("index", None)       # theme wallpaper order changes with the theme; the path is the truth
        self.proj.save(data)

    # Auto-zoom options the editor may change per recording (Settings > Auto-zoom names)
    ZOOM_KEYS = {"enabled": bool, "zoom_default": float, "zoom_clicks": bool, "follow_typing": bool,
                 "zoom_windows": bool, "glide": bool, "stay_gap": float, "motion": str}

    def auto(self, body: dict | None = None) -> dict:
        """Re-plan the automatic zooms. body.zoom_config: options for this recording;
        body.keep_manual: zooms the user added or edited stay (auto ones overlapping them go)."""
        body = body or {}
        from .. import analysis
        analysis.ensure(self.proj.dir)       # re-planning builds on the first plan's analysis
        data = self.proj.load()
        zc = dict(data.get("zoom_config") or {})
        for k, v in (body.get("zoom_config") or {}).items():
            if k in self.ZOOM_KEYS:
                try:
                    zc[k] = self.ZOOM_KEYS[k](v)
                except (TypeError, ValueError):
                    continue
        if "zoom_default" in zc:
            zc["zoom_default"] = min(max(float(zc["zoom_default"]), 1.25), 3.0)
            zc["zoom_max"] = max(float(zc.get("zoom_max", 2.5)), zc["zoom_default"])
        if "stay_gap" in zc:
            zc["stay_gap"] = min(max(float(zc["stay_gap"]), 2.0), 12.0)
        if zc.get("motion") not in (None, "calm", "normal", "quick"):
            zc["motion"] = "normal"
        data["zoom_config"] = zc
        tl = self.timeline(data["style"])
        zcfg = ZoomConfig.from_dict(zc)
        segs = [s.to_dict() for s in _plan(tl, zcfg, self.aoi(tl, zcfg))]
        if body.get("keep_manual"):
            manual = [s for s in (data.get("segments") or []) if s.get("source") == "manual"]
            keep = []
            for s in segs:            # auto zooms make room for manual ones (pieces under 0.6 s go)
                pieces = [(s["start"], s["end"])]
                for m in manual:
                    pieces = [q for a, b in pieces for q in ((a, min(b, m["start"])), (max(a, m["end"]), b)) if q[1] > q[0]]
                for k, (a, b) in enumerate(p for p in pieces if p[1] - p[0] >= 0.6):
                    keep.append({**s, "start": round(a, 3), "end": round(b, 3), "id": s["id"] + ("" if k == 0 else f"-{k}")})
            segs = sorted(manual + keep, key=lambda s: s["start"])
        data["segments"] = segs
        self.proj.save(data)
        return {"segments": segs, "zoom_config": ZoomConfig.from_dict(zc).to_dict()}

    def start_job(self, label: str, fn):
        if not self.job.claim(done=0, total=0, fps=0.0, out=None, error=None, label=label,
                              result=None, started=time.time()):
            raise RuntimeError("another job is running")

        def run():
            try:
                res = fn(lambda i, n, el=None: self.job.update(done=i, total=n or 0, fps=(i / el) if el else 0))
                self.job.update(running=False, result=res, out=(res or {}).get("out") if isinstance(res, dict) else None)
            except Exception as e:  # pragma: no cover
                self.job.update(running=False, error=str(e))
        threading.Thread(target=run, daemon=True).start()

    def share_export(self, body: dict):
        from .. import share
        self.save(body.get("project", {}))
        preset = body["preset"]

        def fn(progress):
            r = share.share_preset(self.proj.dir, preset, progress=progress, log=lambda m: None)
            return {"out": r["file"].name, "file": str(r["file"]), "size": r["file"].stat().st_size,
                    "report": r["report"], "preset": r["preset"]["label"]}
        self.start_job(f"Export for {preset}", fn)

    def scrub(self):
        from ..privacy import scan_secrets

        def fn(progress):
            from .. import analysis
            analysis.ensure(self.proj.dir)       # one writer of project.json at a time
            tl = self.timeline()
            boxes = scan_secrets(self.proj.raw, tl.duration, progress=lambda i, n: progress(i, int(tl.duration) + 1))
            data = self.proj.load()
            data["privacy"] = [b for b in data.get("privacy", []) if b.get("source") != "secret"] + boxes
            self.proj.save(data)
            return {"privacy": data["privacy"], "found": len(boxes)}
        self.start_job("Scanning for secrets", fn)

    def captions(self):
        from ..captions import transcribe

        def fn(progress):
            cues = transcribe(self.proj.dir, progress=progress)
            return {"cues": cues}
        self.start_job("Transcribing", fn)

    def speed_detect(self) -> list:
        from ..timemap import SpeedConfig, cached_activity, detect_speedups
        from .. import analysis
        analysis.ensure(self.proj.dir)
        data = self.proj.load()
        segs = detect_speedups(self.timeline(), cached_activity(self.proj.dir),
                               SpeedConfig.from_dict(data.get("speed_config")))
        data["speed"] = segs
        self.proj.save(data)
        return segs

    def cut_pauses(self) -> list:
        """"Cut pauses": the stretches where nothing is typed, clicked, changed or said become
        cuts. Earlier automatic pause cuts are replaced; cuts made by hand stay."""
        from ..timemap import apply_pause_cuts
        return apply_pause_cuts(self.proj.dir, self.timeline())

    def start_export(self, body: dict):
        from ..ff import parse_export_fps
        if self.job.snapshot()["running"]:          # early answer; claim() below decides
            raise RuntimeError("an export is already running")
        fmt = body.get("format", "mp4")
        over = {"output": {}}
        if body.get("width"):
            w = int(body["width"])
            over["output"]["width"] = w
            over["output"]["height"] = int(round(w * 9 / 16 / 2) * 2)
        frame_rate = parse_export_fps(body["fps"]) if body.get("fps") is not None else None
        if not self.job.claim(done=0, total=0, fps=0.0, out=None, error=None, started=time.time()):
            raise RuntimeError("an export is already running")

        def run():
            try:
                from .. import analysis
                analysis.ensure(self.proj.dir)       # never export a take whose zoom plan is not there yet
                out = export(self.proj.dir, None, fmt, body.get("quality"),
                             progress=lambda i, n, el: self.job.update(done=i, total=n, fps=i / el if el else 0),
                             style_over=over, aspect=body.get("aspect") or None, notify=True, frame_rate=frame_rate)
                self.job.update(running=False, out=out.name)
            except Exception as e:  # pragma: no cover
                self.job.update(running=False, error=str(e))
        threading.Thread(target=run, daemon=True).start()


def _plan(tl, zcfg, aoi) -> list:
    """The automatic zooms for a timeline. A countdown recorded before the take (pre-roll)
    is not part of it: no zoom may start there."""
    from ..capture import _from_go
    return _from_go(build_segments(tl, zcfg, aoi), (getattr(tl, "capture", None) or {}).get("go"))


STALE_PAGE = b"""<!doctype html><meta charset="utf-8"><title>Dolly</title>
<body style="font:15px system-ui,sans-serif;background:#16161e;color:#c0caf5;margin:15vh auto;max-width:34em;padding:0 2em">
<h3>This Dolly window is from an earlier session</h3>
<p>The editor it belonged to has closed. Close this window and open the editor again
from the record button on the bar, or with <code>dolly edit</code>.</p>
<script>setTimeout(function(){ window.close() }, 4000)</script>"""

USED_PAGE = b"""<!doctype html><meta charset="utf-8"><title>Dolly</title>
<body style="font:15px system-ui,sans-serif;background:#16161e;color:#c0caf5;margin:15vh auto;max-width:34em;padding:0 2em">
<h3>This address has already been used</h3>
<p>The address Dolly starts the browser with opens the editor once. Close this window
and open the editor again from the record button on the bar, or with <code>dolly edit</code>.</p>"""

# What the editor page may load and run: its own script (the nonce), and files from this
# server. No script from an attribute or a string, whatever ends up in the page's HTML.
PAGE_CSP = ("default-src 'none'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make_handler(ed: Editor):
    class H(BaseHTTPRequestHandler):
        server_version = "dolly-editor"

        def setup(self):
            super().setup()
            self.rfile.close()
            self._reader = _RequestReader(self.connection)
            self.rfile = io.BufferedReader(self._reader)

        def handle_one_request(self):
            self._reader.deadline = time.monotonic() + HEADER_TIMEOUT
            super().handle_one_request()

        def parse_request(self):
            try:
                parsed = super().parse_request()
                if time.monotonic() >= self._reader.deadline:
                    raise TimeoutError("editor request headers timed out")
                return parsed
            finally:
                self._reader.deadline = None
                self.connection.settimeout(REQUEST_IO_TIMEOUT)

        def log_message(self, *a):
            pass

        def _gate(self) -> bool:
            """Before anything else: is this the user's own browser (or `dolly`) talking to
            this server? Answers 403 and returns False when not."""
            port = self.server.server_address[1]
            names = (f"127.0.0.1:{port}", f"localhost:{port}")
            host, origin = self.headers.get("Host"), self.headers.get("Origin")
            ok = host is None or host.strip().lower() in names
            if ok and origin is not None and self.command != "GET":
                ok = origin.strip().lower() in tuple("http://" + n for n in names)
            if ok and os.environ.get("DOLLY_EDITOR_PEER_CHECK") != "0":
                try:
                    uid = peer_uid(self.client_address, self.connection.getsockname())
                except OSError:
                    uid = GONE
                ok = uid is None or uid == os.getuid()
            if not ok:
                self.send_error(403)
            return ok

        def _html(self, body: bytes, code: int = 200, csp: str = "default-src 'none'; style-src 'unsafe-inline'; "
                  "script-src 'unsafe-inline'"):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", csp)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _page(self):
            ed.page_seen = time.time()
            nonce = secrets.token_urlsafe(16)
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace("<script>", f'<script nonce="{nonce}">')
            self._html(html.encode(), csp=PAGE_CSP.format(nonce=nonce))

        def _auth(self, q) -> bool:
            tok = q.get("t", [None])[0] or self.headers.get("X-Dolly-Token")
            if not isinstance(tok, str) or not hmac.compare_digest(tok.encode(), ed.token.encode()):
                if self.command == "GET" and urlparse(self.path).path in ("/", "/index.html"):
                    # a window left over from an editor that has exited, reloaded against a
                    # newer one: say so instead of the bare "Error response" page
                    self._html(STALE_PAGE, 403)
                else:
                    self.send_error(403)
                return False
            return True

        def _json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def _body(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def _file(self, path: Path, ctype=None, *, no_store=False):
            try:
                f = path.open("rb")
            except FileNotFoundError:
                return self.send_error(404)
            with f:                        # Retry may replace the proxy while a Range request is in flight.
                size = os.fstat(f.fileno()).st_size
                ctype = ctype or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                rng = self.headers.get("Range")
                start, end = 0, size - 1
                if rng:
                    m = re.match(r"bytes=(\d*)-(\d*)", rng)
                    if m:
                        if m.group(1):
                            start = int(m.group(1))
                            end = int(m.group(2)) if m.group(2) else size - 1
                        else:
                            start = size - int(m.group(2))
                    end = min(end, size - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                if no_store:
                    self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(end - start + 1))
                # a file from a recording folder or ~/Pictures is shown, never run: opened as a
                # page of its own (an .html or .svg someone put there) it gets no script. Plain
                # video, audio, pictures and fonts cannot hold script and are left alone (a video
                # opened in a tab does not play in a sandbox).
                self.send_header("X-Content-Type-Options", "nosniff")
                kind = ctype.split(";")[0].strip().lower()
                if not kind.startswith(("video/", "audio/", "font/", "image/")) or "svg" in kind:
                    self.send_header("Content-Security-Policy", "sandbox")
                self.end_headers()
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    left -= len(chunk)

        def do_GET(self):
            if not self._gate():
                return
            u = urlparse(self.path)
            q = parse_qs(u.query)
            ed.last_ping = time.time()
            if u.path in ("/", "/index.html"):
                if "k" in q and "t" not in q:              # the address the browser was started with
                    if not ed.take_launch_code(q["k"][0]):
                        return self._html(USED_PAGE, 403)
                    self.send_response(302)                # the browser keeps the #view of that address
                    self.send_header("Location", f"/?t={ed.token}")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self._auth(q):
                    return
                return self._page()
            if u.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if u.path.startswith("/static/"):
                name = u.path[len("/static/"):]
                p = (STATIC / name).resolve()
                if STATIC.resolve() not in p.parents:
                    return self.send_error(404)
                return self._file(p)
            if not self._auth(q):
                return
            try:
                if u.path == "/api/app":
                    return self._json(ed.app_payload())
                if u.path == "/api/nav":
                    return self._json(ed.wait_nav(int(q.get("seq", ["0"])[0] or 0),
                                                  min(25.0, float(q.get("timeout", ["25"])[0] or 25))))
                if u.path == "/api/images":
                    from .. import images
                    return self._json(images.candidates())
                if u.path == "/media/image":
                    from .. import images
                    try:
                        p = images.check(q.get("path", [""])[0])
                    except images.ImageError as e:
                        return self._json({"error": str(e)}, 404)
                    return self._file(p)
                if u.path == "/api/settings/look":
                    from .. import config as cfgmod
                    st = cfgmod.style_defaults()
                    return self._json({"style": {k: st[k] for k in ("background", "padding", "radius", "shadow",
                                                                     "cursor", "keys", "theme")},
                                       "gradients": projmod.gradient_presets(projmod.style_colors(st))})
                if u.path == "/api/library":
                    from .. import library
                    return self._json(library.index(refresh=q.get("refresh", ["1"])[0] == "1"))
                if u.path == "/api/settings":
                    return self._json(ed.settings_payload())
                if u.path == "/media/thumb":
                    from .. import library
                    d = _library_dir(q.get("dir", [""])[0])
                    pth = library.poster(d)
                    return self._file(pth, "image/jpeg") if pth else self.send_error(404)
                if u.path == "/media/library-export":
                    d = _library_dir(q.get("dir", [""])[0])
                    if not projmod.usable(d):           # a link inside a folder from someone else
                        return self.send_error(404)
                    return self._file(d / "exports" / Path(q.get("name", [""])[0]).name)
                if ed.proj is None and u.path != "/api/state" and not u.path.startswith("/media/wallpaper/") and \
                        (u.path.startswith("/api/") or u.path.startswith("/media/")):
                    return self._json({"error": "no recording open", "view": ed.view}, 409)
                if u.path == "/api/project":
                    return self._json(ed.project_payload())
                if u.path == "/api/state":
                    # theme (changes mid-session) + recorder/export phase, polled by the editor
                    from .. import health
                    return self._json({"theme": projmod.theme_snapshot(),
                                       "phase": health.get_phase().get("phase", "idle"), "jobs": health.jobs()})
                if u.path == "/api/plan":
                    return self._json(ed.plan_payload())
                if u.path == "/api/preview":
                    return self._json(ed.preview_status())
                if u.path == "/api/path":
                    return self._json(ed.path_payload(float(q.get("fps", ["30"])[0]), aspect=q.get("aspect", ["16:9"])[0]))
                if u.path == "/api/share/presets":
                    from .. import share
                    return self._json({"presets": share.estimate_all(ed.proj.dir)})
                if u.path == "/api/share/targets":
                    from ..share import config as scfg
                    try:
                        cfg = scfg.load()
                        return self._json({"targets": [{"name": n, "type": t["type"], "public": t["type"] == "litterbox"
                                                        or bool(t.get("public_base_url"))} for n, t in cfg["targets"].items()],
                                           "default": cfg["default"], "path": str(scfg.config_path())})
                    except scfg.ConfigError as e:
                        return self._json({"targets": [], "error": str(e), "path": str(scfg.config_path())})
                if u.path == "/api/share/history":
                    from .. import share
                    return self._json({"history": share.history(ed.proj.dir)})
                if u.path == "/api/export/status":
                    return self._json(ed.job.snapshot())
                if u.path == "/media/webcam.mp4":
                    cam = ensure_webcam_preview(ed.proj.dir)
                    return self._file(cam, "video/mp4") if cam else self.send_error(404)
                if u.path == "/media/raw.mp4":
                    proj = ed.proj
                    prev = _current_preview(proj.dir, proj.raw)
                    media = prev or proj.raw
                    ctype = "video/x-matroska" if media.suffix == ".mkv" else "video/mp4"
                    return self._file(media, ctype, no_store=True)
                if u.path.startswith("/media/wallpaper/"):
                    i = int(u.path.rsplit("/", 1)[1])
                    walls = projmod.wallpapers()
                    return self._file(walls[i]) if 0 <= i < len(walls) else self.send_error(404)
                if u.path.startswith("/media/export/"):
                    name = Path(u.path.rsplit("/", 1)[1]).name
                    return self._file(ed.proj.exports / name)
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            self.send_error(404)

        def do_POST(self):
            if not self._gate():
                return
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._auth(q):
                return
            ed.last_ping = time.time()
            try:
                if u.path == "/api/launch-code":           # `dolly edit` reusing this editor: a new window
                    mode = self._body().get("window_mode")
                    window_mode = mode if mode in ("custom", "software-video", "accelerated-video") else None
                    return self._json({"code": ed.launch_code(window_mode)})
                if u.path == "/api/images/upload":
                    from .. import images
                    n = int(self.headers.get("Content-Length", 0) or 0)
                    if n <= 0 or n > images.MAX_BYTES:
                        return self._json({"error": "image is empty or larger than 50 MB"}, 413)
                    try:
                        return self._json(images.save_upload(self.rfile.read(n), q.get("name", [""])[0]))
                    except images.ImageError as e:
                        return self._json({"error": str(e)}, 400)
                body = self._body()
                if u.path == "/api/navigate":
                    pdir = body.get("dir")
                    try:
                        return self._json(ed.navigate(str(body.get("view") or "edit"), Path(pdir) if pdir else None,
                                                      section=body.get("section")))
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                if u.path == "/api/images/check":
                    from .. import images
                    try:
                        return self._json(images.info(body.get("path", "")))
                    except images.ImageError as e:
                        return self._json({"error": str(e)}, 400)
                if u.path.startswith("/api/library/"):
                    return self._json(library_action(ed, u.path.rsplit("/", 1)[1], body))
                if u.path == "/api/settings":
                    from .. import config as cfgmod
                    try:
                        cfgmod.set_many(body.get("updates") or {})
                    except cfgmod.ConfigError as e:
                        return self._json({"error": str(e)}, 400)
                    return self._json(ed.settings_payload())
                if ed.proj is None and u.path != "/api/quit":
                    return self._json({"error": "no recording open"}, 409)
                if u.path == "/api/preview":
                    if body.get("dir") != str(ed.proj.dir):
                        return self._json({"error": "recording changed"}, 409)
                    ed.start_preview(rebuild=True)
                    return self._json(ed.preview_status())
                if u.path == "/api/save":
                    ed.save(body)
                    return self._json({"ok": True})
                if u.path == "/api/path":
                    return self._json(ed.path_payload(float(body.get("fps", 30)), body, body.get("aspect", "16:9")))
                if u.path == "/api/share/export":
                    ed.share_export(body)
                    return self._json({"ok": True})
                if u.path == "/api/share/copy":
                    from .. import share
                    f = ed.proj.exports / Path(body["file"]).name
                    share.copy_to_clipboard(ed.proj.dir, f, as_text=bool(body.get("path")))
                    return self._json({"ok": True})
                if u.path == "/api/share/upload":
                    from .. import share
                    f = ed.proj.exports / Path(body["file"]).name
                    return self._json(share.upload(ed.proj.dir, f, body.get("target") or None))
                if u.path == "/api/share/delete":
                    from .. import share
                    return self._json(share.delete_remote(ed.proj.dir, body["id"]))
                if u.path == "/api/speed/detect":
                    return self._json({"speed": ed.speed_detect()})
                if u.path == "/api/cuts/pauses":
                    return self._json({"cuts": ed.cut_pauses()})
                if u.path == "/api/scrub":
                    ed.scrub()
                    return self._json({"ok": True})
                if u.path == "/api/captions":
                    ed.captions()
                    return self._json({"ok": True})
                if u.path == "/api/styles":
                    save_style(body["name"], body["style"])
                    return self._json({"styles": list_styles()})
                if u.path == "/api/auto":
                    return self._json(ed.auto(body))
                if u.path == "/api/export":
                    ed.save(body.get("project", {}))
                    ed.start_export(body)
                    return self._json({"ok": True})
                if u.path == "/api/open":
                    target = ed.proj.exports if not body.get("file") else ed.proj.exports / Path(body["file"]).name
                    subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return self._json({"ok": True})
                if u.path == "/api/quit":
                    self._json({"ok": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            self.send_error(404)

    return H


def _version() -> str:
    try:
        return json.loads((Path(__file__).resolve().parents[2] / "manifest.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        return "?"


def _library_dir(d: str) -> Path:
    p = Path(d).resolve()
    root = projmod.videos_root().resolve()
    if root not in p.parents or not p.is_dir():
        raise ValueError("not a recording in the library")
    return p


def _public_target(name: str, t: dict) -> dict:
    """A share target without anything secret (no keys, env var names only as "set"/"missing")."""
    out = {"name": name, "type": t.get("type"), "public": t.get("type") == "litterbox" or bool(t.get("public_base_url"))}
    for k in ("bucket", "region", "endpoint", "remote", "prefix", "time", "link_expire", "presign_days"):
        if t.get(k) not in (None, ""):
            out[k] = t[k]
    creds = []
    for k in ("access_key_env", "secret_key_env"):
        if t.get(k):
            creds.append(f"{t[k]} {'set' if os.environ.get(t[k]) else 'missing'}")
    if t.get("profile"):
        creds.append(f"profile {t['profile']}")
    if t.get("access_key") or t.get("secret_key"):
        creds.append("inline keys (file is 0600)")
    out["credentials"] = ", ".join(creds) or ("rclone config" if t.get("type") == "rclone" else "none needed")
    return out


def hotkeys() -> list[dict]:
    """Dolly's bindings as written by dolly-setup (read-only in Settings)."""
    f = Path.home() / ".config/hypr/bindings.lua"
    out = []
    try:
        block = re.search(r"-- >>> dolly.*?-- <<< dolly", f.read_text(), re.S)
        for m in re.finditer(r'o\.bind\("([^"]+)",\s*"([^"]+)"', block.group(0) if block else ""):
            out.append({"keys": m.group(1).replace(" + ", "+"), "action": m.group(2)})
    except OSError:
        pass
    if not out:
        out = [{"keys": k, "action": a, "default": True} for k, a in (
            ("SUPER+ALT+R", "Dolly: record / stop demo"), ("SUPER+ALT+P", "Dolly: pause / resume recording"),
            ("SUPER+ALT+M", "Dolly: zoom here (while recording)"), ("SUPER+ALT+SHIFT+R", "Dolly: save instant replay"),
            ("SUPER+ALT+L", "Dolly: recordings library"))]
    return out


def mic_devices() -> list[dict]:
    import shutil
    if not shutil.which("pactl"):
        return []
    try:
        out = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=2).stdout
    except Exception:
        return []
    devs = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) > 1 and not parts[1].endswith(".monitor"):
            devs.append({"name": parts[1]})
    return devs


def library_action(ed: "Editor", action: str, body: dict) -> dict:
    from .. import library
    if action == "open":
        return ed.open(_library_dir(body["dir"]))
    if action == "rename":
        return {"item": library.rename(_library_dir(body["dir"]), body.get("title", ""))}
    if action == "trash":
        dirs = [_library_dir(d) for d in body.get("dirs", [])]
        if ed.proj and any(d == ed.proj.dir.resolve() for d in dirs):
            ed.proj = None
            ed.view = "library"
        return library.trash(dirs)
    if action == "undo":
        return library.undo()
    if action == "cleanup":
        return library.cleanup(float(body.get("days", 0) or 0), dry_run=bool(body.get("dry_run")))
    if action == "reveal":
        d = _library_dir(body["dir"])
        f = library.best_file(d) or d
        subprocess.Popen(library.reveal(f), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True}
    if action == "copy":
        from .. import share
        d = _library_dir(body["dir"])
        f = library.best_file(d)
        if not f:
            raise ValueError("nothing to copy yet")
        share.copy_to_clipboard(d, f)
        return {"ok": True, "file": f.name}
    raise ValueError(f"unknown library action {action}")


def styles_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "dolly" / "styles"


def list_styles() -> list:
    d = styles_dir()
    out = []
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            out.append({"name": f.stem, "style": json.loads(f.read_text())})
        except ValueError:
            pass
    return out


def save_style(name: str, style: dict):
    name = "".join(c for c in name if c.isalnum() or c in " -_")[:40].strip() or "style"
    d = styles_dir()
    d.mkdir(parents=True, exist_ok=True)
    keep = {k: style[k] for k in ("background", "padding", "radius", "shadow", "cursor", "keys", "spotlight",
                                   "webcam", "title", "captions") if k in style}
    (d / f"{name}.json").write_text(json.dumps(keep, indent=2))


def ensure_webcam_preview(pdir: Path) -> Path | None:
    """A browser-friendly proxy of webcam.mkv for the bubble preview."""
    from ..ff import ffmpeg_bin
    cam = next((p for p in (pdir / "webcam.mkv", pdir / "webcam.mp4") if p.exists()), None)
    if not cam:
        return None
    prev = pdir / "webcam-preview.mp4"
    if not prev.exists() or prev.stat().st_mtime < cam.stat().st_mtime:
        subprocess.run([ffmpeg_bin(), "-v", "error", "-y", "-i", str(cam), "-vf", "scale=-2:360", "-c:v", "libx264",
                        "-preset", "veryfast", "-crf", "24", "-g", "15", "-pix_fmt", "yuv420p", "-an",
                        "-movflags", "+faststart", str(prev)], check=False)
    return prev if prev.exists() else None


@lru_cache(maxsize=32)
def _preview_has_video(path: Path, _inode: int, _mtime_ns: int, _size: int) -> bool:
    """Check a cached proxy once per write, including previews left by older releases."""
    from ..ff import probe

    try:
        return any(stream.get("codec_type") == "video" for stream in probe(path, timeout=2).get("streams", ()))
    except (OSError, RuntimeError):
        return False


def _current_preview(pdir: Path, raw: Path) -> Path | None:
    prev = pdir / "preview.mp4"
    try:
        info = prev.stat()
        if info.st_size > 0 and info.st_mtime_ns >= raw.stat().st_mtime_ns:
            if _preview_has_video(prev, info.st_ino, info.st_mtime_ns, info.st_size):
                return prev
    except OSError:
        pass
    return None


def ensure_preview(pdir: Path, *, rebuild: bool = False):
    """Browsers can't always decode the raw capture (e.g. 4:4:4, huge res,
    VFR). Make a light, seekable, all-keyframe-ish preview proxy once."""
    from ..ff import ffmpeg_bin
    prev = pdir / "preview.mp4"
    raw = projmod.Project(pdir).raw
    if not rebuild and _current_preview(pdir, raw):
        return
    scale = "scale='min(1920,trunc(iw/2)*2)':-2"
    fd, name = tempfile.mkstemp(prefix="preview.", suffix=".part.mp4", dir=pdir)
    os.close(fd)
    part = Path(name)                         # renamed when complete
    try:
        r = subprocess.run([ffmpeg_bin(), "-v", "error", "-y", "-i", str(raw), "-vf", scale, "-c:v", "libx264",
                            "-preset", "veryfast", "-crf", "20", "-g", "15", "-pix_fmt", "yuv420p", "-an",
                            "-movflags", "+faststart", str(part)], check=False)
        if r.returncode == 0 and part.exists() and part.stat().st_size > 0:
            part.replace(prev)
    finally:
        part.unlink(missing_ok=True)


def _registry_file() -> Path:
    from ..health import runtime_dir
    return runtime_dir() / "editor.json"


ATTACH_RETRY_SECONDS = 3.0


class EditorBusy(SystemExit):
    """The editor named in the registry is alive but did not answer (at its connection cap,
    or stuck). Not a reason to start a second editor on the same recordings."""

    def __init__(self):
        super().__init__("dolly: the open editor is not answering right now; try again in a moment")


def _hold_registry(reg: Path):
    """Lock the registry entry for as long as this editor runs (the lock goes with the process,
    crash included). Discovery tells a live editor from a stale entry by this lock, never by
    whether one HTTP probe got through: a probe can be turned away at the connection cap."""
    fd = os.open(reg, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
    except OSError:
        os.close(fd)
        raise
    return fd


def _registry_held(reg: Path) -> bool:
    """True while the editor that wrote `reg` is still running."""
    try:
        fd = os.open(reg, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def _attach(view: str, pdir: Path | None, section: str | None = None):
    """Reuse the running editor: ask it to show `view` (and `pdir`), return (url, page_open)
    or None when there is no live editor. A navigation the editor refuses (e.g. a recording
    whose raw video was cleaned up) is an error for the caller, not a reason for a second editor.
    Neither is an editor that is alive but does not answer: that raises EditorBusy."""
    import urllib.error
    import urllib.request
    f = _registry_file()
    try:
        reg = json.loads(f.read_text())
        base, tok = f"http://127.0.0.1:{int(reg['port'])}", str(reg["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return None

    def call(path, body=None, timeout=2.0):
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Dolly-Token": tok, "Content-Type": "application/json"},
                                     method="GET" if body is None else "POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    deadline = time.monotonic() + ATTACH_RETRY_SECONDS
    while True:
        try:
            call("/api/app")
            break
        except urllib.error.HTTPError:
            raise EditorBusy() from None           # it answered, but not as the editor we registered
        except (OSError, ValueError):
            if not _registry_held(f):
                f.unlink(missing_ok=True)          # a stale entry (editor exited or crashed)
                return None
            if time.monotonic() >= deadline:
                raise EditorBusy() from None
            time.sleep(0.25)                       # alive but turned us away: its slots free up quickly
    try:
        st = call("/api/navigate", {"view": view, "dir": str(pdir) if pdir else None, "section": section},
                  timeout=120)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("error") or str(e)
        except ValueError:
            msg = str(e)
        raise SystemExit(f"dolly: {msg}") from None
    except (OSError, ValueError):
        if not _registry_held(f):
            f.unlink(missing_ok=True)              # it exited between the two calls
            return None
        raise EditorBusy() from None
    def open_url() -> str | None:
        code = call("/api/launch-code", {"window_mode": _window_mode()})["code"]
        return f"{base}/?k={code}#{st['view']}" if code else None
    return f"{base}/?t={tok}#{st['view']}", bool(st.get("page")), open_url


def _retire_running_editor() -> None:
    """Ask the editor named in the registry to exit, and forget it."""
    import urllib.request
    f = _registry_file()
    try:
        reg = json.loads(f.read_text())
        req = urllib.request.Request(f"http://127.0.0.1:{int(reg['port'])}/api/quit", data=b"{}", method="POST",
                                     headers={"X-Dolly-Token": str(reg["token"]), "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    f.unlink(missing_ok=True)


def focus_window(address: str) -> bool:
    """Focus a window by address (dolly.hypr: Lua dispatcher on Hyprland 0.55+, else legacy)."""
    import shutil
    if not shutil.which("hyprctl"):
        return False
    from .. import hypr
    return hypr.focus(address)


def raise_window(address: str) -> bool:
    """On top of other windows without taking focus (a floating workspace would otherwise
    leave the editor under the window you were using)."""
    import shutil
    if not shutil.which("hyprctl"):
        return False
    from .. import hypr
    return hypr.raise_top(address)


def editor_windows() -> list[dict]:
    """Open editor app windows (Chromium --app on 127.0.0.1, page title "Dolly …"),
    most recently focused first."""
    from ..logger import hypr_json
    wins = [c for c in (hypr_json("clients") or [])
            if str(c.get("class", "")).startswith("chrome-127.0.0.1") and "dolly" in str(c.get("title", "")).lower()]
    return sorted(wins, key=lambda c: c.get("focusHistoryID", 1 << 30))


def _editor_browser_mode() -> str:
    return "accelerated-video" if os.environ.get("DOLLY_EDITOR_ACCELERATED_VIDEO") == "1" else "software-video"


def _window_mode() -> str:
    return "custom" if os.environ.get("DOLLY_BROWSER") else _editor_browser_mode()


def _editor_profile() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    if not data.is_absolute():
        data = Path.home() / ".local/share"
    return data / "dolly" / ("editor-browser-" + _editor_browser_mode())


def _editor_window_matches(window: dict) -> bool:
    # Chromium --app uses a URL-derived Wayland class even with --class, and may
    # flatten /proc argv for its process title. Its profile lock identifies the
    # browser PID without parsing a path/URL out of that title (or logging auth).
    try:
        pid = int(window.get("pid", 0))
        owner = int(os.readlink(_editor_profile() / "SingletonLock").rsplit("-", 1)[1])
        if pid != owner:
            return False
        args = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").split()
    except (OSError, ValueError, TypeError):
        return False
    return (b"--disable-accelerated-video-decode" in args) == (_editor_browser_mode() == "software-video")


def _reuse_editor(pdir: Path | None, open_browser: bool, view: str, section: str | None) -> bool:
    got = _attach(view, Path(pdir).resolve() if pdir else None, section)
    if not got:
        return False
    url, page_open, open_url = got
    _drop_url_file(pdir)
    if open_browser:
        wins = editor_windows() if page_open else []
        if not os.environ.get("DOLLY_BROWSER"):
            # Reuse windows with the requested browser profile and decode flags.
            wins = [w for w in wins if _editor_window_matches(w)]
        if wins:
            if os.environ.get("DOLLY_KEEP_FOCUS") == "1":
                raise_window(wins[0]["address"])
            else:
                focus_window(wins[0]["address"])
        else:
            import urllib.error
            try:
                new_url = open_url()
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise EditorBusy() from None
                # An editor from before 0.7.2 (no launch codes) may still be running across an update.
                _retire_running_editor()
                return False
            except (OSError, ValueError, KeyError):
                if _registry_held(_registry_file()):
                    raise EditorBusy() from None   # alive: never a second editor on the same recordings
                _registry_file().unlink(missing_ok=True)
                return False
            if new_url:
                launch(new_url)
    print(url, flush=True)
    return True


def serve(pdir: Path | None, port: int = 0, open_browser: bool = True, view: str = "edit",
          section: str | None = None):
    from ..fsutil import atomic_write_json

    reg = _registry_file()
    # The automatic post-recording open and the card action can arrive together.
    # Serialize discovery through launch so they agree on which server owns the window.
    with reg.with_name("editor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if os.environ.get("DOLLY_EDITOR_NEW") != "1" and not port and _reuse_editor(pdir, open_browser, view, section):
            return
        ed = Editor(pdir, view=view)
        ed.section = str(section) if section and view == "settings" else None
        ed.start_preview()
        httpd = EditorHTTPServer(("127.0.0.1", port), make_handler(ed))
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        held = None
        try:
            atomic_write_json(reg, {"pid": os.getpid(), "port": httpd.server_address[1], "token": ed.token},
                              durable=False, private=True)
            held = _hold_registry(reg)       # before editor.lock is let go: discovery sees it held
        except OSError:
            reg = None
        _drop_url_file(pdir)
        print(f"{base}/?t={ed.token}#{ed.view}", flush=True)
        if open_browser:
            code = ed.launch_code(_window_mode())
            launch(f"{base}/?k={code}#{ed.view}")

    def idle_watch():  # exit when the page has been gone for a while
        while True:
            time.sleep(15)
            if time.time() - ed.last_ping > 300 and not ed.job.snapshot()["running"]:
                httpd.shutdown()
                return
    threading.Thread(target=idle_watch, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if reg is not None and json.loads(reg.read_text()).get("pid") == os.getpid():
                reg.unlink()
        except (OSError, ValueError):
            pass
        if held is not None:
            os.close(held)
        httpd.server_close()


def _drop_url_file(pdir) -> None:
    """Older versions left the editor's address, token included, in a file in the recording
    folder (nothing read it). Remove one that is still there."""
    if pdir:
        try:
            (Path(pdir) / ".editor-url").unlink(missing_ok=True)
        except OSError:
            pass


def launch(url: str):
    """Open as an app window (Omarchy web-app style) when possible. `url` ends up on a
    command line, which every local user can read: pass an address with a launch code
    (Editor.launch_code), never the one with the token. After a recording
    (DOLLY_KEEP_FOCUS=1) the window must not steal focus: launch it with Hyprland's
    no_initial_focus exec rule, and if the browser still grabbed focus (an already
    running browser owns the new window, so the rule cannot match), hand focus back.

    Chromium can decode frames yet draw black video into a canvas on some GPU/driver
    paths (observed on AMD + NVIDIA Wayland). Disable accelerated *video decoding*
    only for Dolly; GPU compositing stays available. This is a compatibility default,
    not hardware detection. DOLLY_EDITOR_ACCELERATED_VIDEO=1 opts out on working
    platforms. Each mode has its own private profile/process so an existing browser
    cannot silently ignore the changed flags. Explicit DOLLY_BROWSER wrappers retain
    control of their own flags/profile."""
    if os.environ.get("DOLLY_NO_BROWSER"):
        return
    import shutil
    from ..health import exec_unfocused
    keep = os.environ.get("DOLLY_KEEP_FOCUS") == "1"
    prev = None
    if keep:
        from ..logger import hypr_json
        prev = (hypr_json("activewindow") or {}).get("address")
    cmd = None
    if os.environ.get("DOLLY_BROWSER"):            # e.g. a Chromium wrapper (test harness: Wayland flags)
        cmd = [os.environ["DOLLY_BROWSER"], f"--app={url}"]
    else:
        from ..fsutil import private_dir
        mode = _editor_browser_mode()
        profile = private_dir(_editor_profile())
        flags = [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
        if mode == "software-video":
            flags.append("--disable-accelerated-video-decode")
        if shutil.which("omarchy-launch-webapp"):
            cmd = ["omarchy-launch-webapp", url, *flags]
        else:
            for b in ("chromium", "google-chrome-stable", "brave", "google-chrome"):
                if shutil.which(b):
                    cmd = [b, *flags, f"--app={url}"]
                    break
    if cmd is None:
        webbrowser.open(url)
        return
    if keep:
        exec_unfocused(cmd)
        if prev:
            threading.Thread(target=_give_focus_back, args=(prev,), daemon=True).start()
    else:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _give_focus_back(prev: str, timeout: float = 8.0):
    from ..logger import hypr_json
    t_end = time.time() + timeout
    while time.time() < t_end:
        time.sleep(0.25)
        aw = (hypr_json("activewindow") or {})
        if aw.get("address") and aw.get("address") != prev and "dolly" in (aw.get("title") or "").lower():
            focus_window(prev)          # Lua dispatcher on Hyprland 0.55+ (the legacy one fails there)
            raise_window(aw["address"])  # focusing prev raised it over the editor on floating layouts
            return


def capture_bakes_cursor() -> bool:
    """Would a recording on this system have the real cursor baked into the video
    (wf-recorder: gpu-screen-recorder missing or unable to capture here, e.g. a VM)?"""
    import shutil
    try:
        from .. import deps
        if not shutil.which("gpu-screen-recorder"):
            return bool(shutil.which("wf-recorder"))
        return bool(deps.gsr_unusable())
    except Exception:
        return False
