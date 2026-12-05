"""Recordings library: "find previous ones".

* `index()` scans the recordings folder and writes a cached JSON index
  (`$XDG_CACHE_HOME/dolly/library.json`). The bar panel reads that file
  directly (instant, never blocks the shell) and asks for a background
  refresh; each entry is re-read only when its folder changed.
* `poster()` keeps a small poster frame (`thumb.jpg`) per recording.
* rename (title stored in project.json; the folder keeps its timestamp name),
  trash with undo (freedesktop trash spec, so Files can restore it too), and
  "clean up raw files of exported recordings".
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path

from . import project as projmod
from . import fsutil

INDEX_VERSION = 3          # 3: no share links in the index (0.7.3)
VIDEO_EXT = (".mp4", ".gif", ".webm", ".mkv")


def project_identity(path: str | Path) -> str:
    """Canonical job/row identity; `dir` stays the user's path for actions.

    A library root or the project folder itself may be a symlink (only links
    *inside* a project are refused). Resolve both sides of the association.
    """
    return str(Path(path).expanduser().resolve())


def cache_path() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "dolly" / "library.json"


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "dolly"


def _du(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _sig(d: Path) -> str:
    """Changes when anything the entry shows changes (files added/removed, project saved)."""
    parts = []
    for name in ("project.json", "events.json", "capture.json", "shares.json", "raw.mkv", "raw.mp4", "thumb.jpg"):
        try:
            st = (d / name).stat()
            parts.append(f"{name}:{int(st.st_mtime)}:{st.st_size}")
        except OSError:
            pass
    try:
        ex = d / "exports"
        parts.append(f"ex:{int(ex.stat().st_mtime)}:{len(os.listdir(ex))}")
    except OSError:
        pass
    return "|".join(parts)


def poster(pdir: Path, refresh: bool = False, duration: float | None = None) -> Path | None:
    """thumb.jpg: a 320 px frame a third in (max 2 s), from the raw video or the newest export.
    `duration`: the length when the caller knows it before events.json is written."""
    pdir = Path(pdir)
    out = pdir / "thumb.jpg"
    if out.exists() and not refresh:
        return out
    src = projmod.Project(pdir).raw
    if not src.exists():
        exps = sorted((p for p in (pdir / "exports").glob("*.mp4") if p.stat().st_size > 0),
                      key=lambda p: p.stat().st_mtime) if (pdir / "exports").is_dir() else []
        src = exps[-1] if exps else None
    if not src:
        return None
    try:
        from .ff import ffmpeg_bin
        dur = 3.0
        try:
            dur = float(duration) if duration else float(fsutil.read_json(pdir / "events.json")["video"]["duration"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        t = max(0.0, min(2.0, dur / 3))
        tmp = out.with_suffix(".tmp.jpg")
        subprocess.run([ffmpeg_bin(), "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                        "-vf", "scale=320:-2", "-q:v", "4", str(tmp)], capture_output=True, timeout=30)
        if tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(out)
            return out
    except Exception:
        pass
    return None


def _has_captions(d: Path, data) -> bool:
    """The caption lane has lines: project.json "captions", else captions.srt (before 0.8.0)."""
    if isinstance(data, dict) and isinstance(data.get("captions"), list):
        return bool(data["captions"])
    return (d / "captions.srt").exists()


def entry(d: Path, with_poster: bool = True) -> dict | None:
    d = Path(d)
    if not d.is_dir() or d.name.startswith("."):
        return None
    proj = projmod.Project(d)
    meta = {}
    try:
        meta = fsutil.read_json(d / "capture.json")
    except (OSError, ValueError):
        pass
    if not isinstance(meta, dict):          # any of these files can come from someone else
        meta = {}
    raw = proj.raw
    if not raw.exists() and not meta and not (d / "exports").is_dir():
        return None
    data = {}
    try:
        data = fsutil.read_json(proj.file)
    except (OSError, ValueError):            # fsutil.DamagedFile is a ValueError
        pass
    if not isinstance(data, dict):
        data = {}
    duration = 0.0
    finalized = (d / "events.json").exists()
    try:
        duration = float(fsutil.read_json(d / "events.json")["video"]["duration"])
        duration = duration if 0 <= duration < 1e7 else 0.0
    except (OSError, ValueError, KeyError, TypeError):
        pass
    exports = []
    if (d / "exports").is_dir():
        for f in sorted((d / "exports").iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            # an empty file is the name an export in progress has claimed (render._reserve_export_name)
            if f.suffix.lower() in VIDEO_EXT and ".tmp" not in f.name and f.stat().st_size > 0:
                exports.append({"name": f.name, "path": str(f), "bytes": f.stat().st_size,
                                "vertical": "-9x16" in f.name or "-shorts" in f.name or "vertical" in f.name,
                                "square": "-1x1" in f.name, "gif": f.suffix.lower() == ".gif"})
    shares = []
    try:
        shares = json.loads((d / "shares.json").read_text())
    except (OSError, ValueError):
        pass
    if not isinstance(shares, list):
        shares = []
    created = meta.get("started")
    if isinstance(created, bool) or not isinstance(created, (int, float)) or not 0 < created < 1e11:
        created = None
    if not created:
        try:
            created = time.mktime(time.strptime(d.name[:19], "%Y-%m-%d_%H-%M-%S"))
        except ValueError:
            created = d.stat().st_mtime
    reason = meta.get("stop_reason") if isinstance(meta.get("stop_reason"), str) else None
    title = data.get("title").strip() if isinstance(data.get("title"), str) else ""
    thumb = poster(d) if with_poster else (d / "thumb.jpg" if (d / "thumb.jpg").exists() else None)
    return {
        "dir": str(d), "projectdir": project_identity(d), "id": d.name, "title": title or default_title(d.name, meta),
        "named": bool(title), "created": created, "duration": round(duration, 2),
        "bytes": _du(d), "raw_bytes": raw.stat().st_size if raw.exists() else 0, "raw": raw.exists(),
        "exports": exports, "exported": bool(exports),
        "shared": any(s.get("action") in ("upload", "copy") for s in shares if isinstance(s, dict)),
        "captions": _has_captions(d, data),
        "vertical": any(e["vertical"] for e in exports),
        "recovered": reason == "recovered" or (not finalized and raw.exists()),
        "partial": reason in ("recorder-died", "disk-full", "suspend", "lock", "monitor-removed", "hyprland-exit"),
        "stop_reason": reason, "replay": d.name.endswith("-replay"),
        "mode": meta.get("mode") if isinstance(meta.get("mode"), str) else "screen",
        "monitor": meta.get("monitor") if isinstance(meta.get("monitor"), str) else None, "thumb": str(thumb) if thumb else None, "sig": _sig(d),
    }


def links(d: str | Path) -> list[str]:
    """Links of a recording's uploads that were not deleted since. Read from its share
    history when someone asks: a link to a private bucket is what lets a person download,
    so it is not copied into the index."""
    try:
        shares = json.loads((Path(d) / "shares.json").read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(shares, list):
        return []
    return [s["url"] for s in shares
            if isinstance(s, dict) and isinstance(s.get("url"), str) and s["url"] and not s.get("deleted")]


def default_title(folder: str, meta: dict) -> str:
    try:
        t = time.strptime(folder[:19], "%Y-%m-%d_%H-%M-%S")
        label = time.strftime("%b %-d, %H:%M", t)
    except ValueError:
        label = folder
    return ("Replay · " if folder.endswith("-replay") else "") + label


def _load_cache() -> dict:
    try:
        c = json.loads(cache_path().read_text())
        if c.get("version") == INDEX_VERSION:
            # Additive cache migration: reuse v3 entries without probing videos,
            # making posters or discarding their original action paths.
            for e in c.get("items", []):
                if isinstance(e, dict) and isinstance(e.get("dir"), str):
                    e["projectdir"] = project_identity(e["dir"])
            return c
    except (OSError, ValueError):
        pass
    return {"version": INDEX_VERSION, "items": []}


def _write_atomic(p: Path, data: dict):
    fsutil.private_dir(p.parent)
    # a cache: rebuilt if lost. Private: it lists every recording's title and folder
    fsutil.atomic_write_json(p, data, durable=False, private=True)


def drop_cached_links() -> bool:
    """At session start: an index written before 0.7.3 holds a copy of every share link and
    is readable by whoever the umask allows. Take the links out and make the file this
    user's alone, without waiting for the panel to be opened. True when it was rewritten."""
    p = cache_path()
    try:
        c = json.loads(p.read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        c = None
    try:
        if not isinstance(c, dict) or not isinstance(c.get("items"), list):
            p.unlink()                      # not an index: the next scan writes a new one
            return True
        if c.get("version") == INDEX_VERSION and not p.stat().st_mode & 0o077:
            return False
        for e in c["items"]:
            if isinstance(e, dict):
                e.pop("links", None)
        c["version"] = INDEX_VERSION
        _write_atomic(p, c)
    except OSError:
        return False
    return True


def index(refresh: bool = True, posters: bool = True) -> dict:
    """Scan, reuse unchanged entries, write the cache. Newest first."""
    root = projmod.videos_root()
    cache = _load_cache()
    old = {e["dir"]: e for e in cache.get("items", [])}
    items, skipped = [], []
    live = _live_dir()
    if root.is_dir():
        for d in root.iterdir():
            if not d.is_dir() or d.name.startswith(".") or (live and d.resolve() == live):
                continue                    # the recording in progress is not a (recovered) recording
            prev = old.get(str(d))
            if prev and not refresh:
                items.append(prev)
                continue
            if prev and prev.get("sig") == _sig(d) and (prev.get("thumb") or not posters):
                items.append(prev)
                continue
            try:
                e = entry(d, with_poster=posters)
            except projmod.UnsafeFolder:
                skipped.append({"dir": str(d), "id": d.name, "reason": "symbolic links inside"})
                continue
            except Exception as ex:         # a folder from elsewhere with files Dolly cannot read
                skipped.append({"dir": str(d), "id": d.name, "reason": f"unreadable ({type(ex).__name__})"})
                continue
            if e:
                items.append(e)
    # newest first; same start time (copied/imported projects, test fixtures) falls back to the
    # folder name, which is the start timestamp - never the filesystem's directory order (VM, Nov 10)
    items.sort(key=lambda e: (e["created"] or 0, e["id"]), reverse=True)
    # display text for every size (one rule for the bar panel, the editor and the CLI:
    # dolly.units.human_size); added here so cached entries get it too
    from .units import human_size
    for e in items:
        e["size_text"] = human_size(e.get("bytes"))
        for x in e.get("exports") or []:
            x["size_text"] = human_size(x.get("bytes"))
    total = sum(e["bytes"] for e in items)
    cleanable = sum(e["raw_bytes"] for e in items if e["exported"] and e["raw"])
    free = _free(root)
    out = {"version": INDEX_VERSION, "root": str(root), "updated": time.time(), "items": items,
           "skipped": skipped,
           "total_bytes": total, "raw_bytes": sum(e["raw_bytes"] for e in items),
           "cleanable_bytes": cleanable, "free_bytes": free,
           "total_text": human_size(total), "cleanable_text": human_size(cleanable),
           "free_text": human_size(free) if free is not None else None}
    try:
        _write_atomic(cache_path(), out)
    except OSError:
        pass
    return out


def _live_dir() -> Path | None:
    try:
        from .capture import read_state
        st = read_state()
        return Path(st["dir"]).resolve() if st else None
    except Exception:
        return None


def _free(root: Path) -> int | None:
    from .health import disk_free_bytes
    return disk_free_bytes(root)


def find(ident: str) -> Path:
    """A recording by folder name, path or title."""
    p = Path(ident).expanduser()
    if p.is_dir():
        return p
    root = projmod.videos_root()
    if (root / ident).is_dir():
        return root / ident
    for e in index(refresh=False, posters=False)["items"]:
        if e["title"] == ident:
            return Path(e["dir"])
    raise FileNotFoundError(f"no recording {ident!r} in {root}")


# ------------------------------------------------------------------ rename
def rename(pdir: Path, title: str) -> dict:
    title = " ".join(str(title).split())[:120]
    proj = projmod.Project(pdir)
    data = fsutil.read_json(proj.file) if proj.file.exists() else {}
    data["title"] = title
    fsutil.atomic_write_json(proj.file, data, indent=2, backup=True)
    return entry(Path(pdir), with_poster=False)


# ------------------------------------------------------------------ trash (freedesktop spec) + undo
def _scrub_stamp() -> Path:
    from .guards import state_dir
    return state_dir() / "typed-keys-scrubbed"


def scrub_typed_keys(once: bool = False, folder: str | Path | None = None) -> dict | None:
    """Remove typed text from the event files of every recording in the library (see
    events.scrub_typed_keys), and of the recordings in the Trash. `folder`: another folder
    of recordings (an old library folder, a backup), or one recording. `once`: only until it
    has gone through the whole library once on this machine; None when that was done."""
    from .events import scrub_typed_keys as scrub_one
    stamp = _scrub_stamp()
    if once and stamp.exists():
        return None
    root, live = Path(folder).expanduser() if folder else projmod.videos_root(), _live_dir()
    recordings = keys = failed = 0
    dirs = [root] + sorted(root.iterdir()) if root.is_dir() else []
    if not folder:
        try:                                # recordings moved to the Trash still hold their files
            dirs += [d for d in sorted((trash_dir() / "files").iterdir()) if (d / "capture.json").is_file()]
        except OSError:
            pass
    for d in dirs:
        if not d.is_dir() or d.is_symlink() or (live and d.resolve() == live):
            continue
        try:
            n = scrub_one(d)
        except OSError:
            failed += 1                     # read-only or full disk: the next session start tries again
            continue
        if n:
            recordings, keys = recordings + 1, keys + n
    if not folder and not failed:
        try:
            stamp.write_text(f"{time.time():.0f}\n")
        except OSError:
            pass
    return {"recordings": recordings, "keys": keys, "root": str(root), "failed": failed}


def scrub_typed_keys_in_background() -> bool:
    """At session start: go through the library once without holding up the bar. A library
    of long takes is hundreds of megabytes of event files to read."""
    import subprocess
    import sys
    if _scrub_stamp().exists():
        return False
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
    subprocess.Popen([sys.executable, "-m", "dolly.cli", "library", "scrub-keys", "--once"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    return True


def trash_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "Trash"


def _trash_one(p: Path) -> dict:
    p = Path(p)
    p = p.parent.resolve() / p.name         # the entry itself, never what a link points at
    td = trash_dir()
    for sub in (td, td / "files", td / "info"):
        sub.mkdir(parents=True, exist_ok=True, mode=0o700)      # as file managers make it
    base, n = p.name, 1
    name = base
    while (td / "files" / name).exists() or (td / "info" / f"{name}.trashinfo").exists():
        n += 1
        name = f"{base}.{n}"
    info = td / "info" / f"{name}.trashinfo"
    info.write_text("[Trash Info]\nPath=" + urllib.parse.quote(str(p)) +
                    "\nDeletionDate=" + time.strftime("%Y-%m-%dT%H:%M:%S") + "\n")
    try:
        shutil.move(str(p), str(td / "files" / name))
    except Exception:
        info.unlink(missing_ok=True)
        raise
    return {"from": str(p), "trashed": str(td / "files" / name), "info": str(info)}


def _undo_file() -> Path:
    return state_dir() / "undo.json"


def trash(pdirs: list) -> dict:
    """Move recordings to the trash; remembers them for `undo()`."""
    moved = []
    root = projmod.videos_root().resolve()
    for d in pdirs:
        d = Path(d).resolve()
        if not d.is_dir() or root not in d.parents:
            raise ValueError(f"{d} is not a recording in {root}")
        moved.append(_trash_one(d))
    _write_atomic(_undo_file(), {"time": time.time(), "items": moved})
    index(refresh=False, posters=False)
    _refresh_last()
    return {"trashed": len(moved), "items": moved}


def _refresh_last():
    from .guards import set_last
    try:
        set_last(projmod.latest_project())
    except OSError:
        pass


def undo() -> dict:
    try:
        u = json.loads(_undo_file().read_text())
    except (OSError, ValueError):
        return {"restored": 0}
    n = 0
    for it in u.get("items", []):
        src, dst = Path(it["trashed"]), Path(it["from"])
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            Path(it["info"]).unlink(missing_ok=True)
            n += 1
    _undo_file().unlink(missing_ok=True)
    index(refresh=True, posters=False)
    _refresh_last()
    return {"restored": n}


def trash_raw(pdir: Path) -> int:
    """Raw capture files of one recording to the trash (keeps exports, events, project)."""
    freed = 0
    pdir = Path(pdir)
    for name in ("raw.mkv", "raw.mp4", "webcam.mkv"):
        f = pdir / name
        if f.is_file() and not f.is_symlink():
            freed += f.stat().st_size
            _trash_one(f)
    if freed:
        try:
            proj = projmod.Project(pdir)
            data = fsutil.read_json(proj.file) if proj.file.exists() else {}
            data["raw_removed"] = time.time()
            fsutil.atomic_write_json(proj.file, data, indent=2, backup=True)
        except (OSError, ValueError):
            pass
    return freed


def cleanup_candidates(older_than_days: float = 0) -> list[dict]:
    now = time.time()
    return [e for e in index(refresh=True, posters=False)["items"]
            if e["exported"] and e["raw"] and now - (e["created"] or now) >= older_than_days * 86400]


def cleanup(older_than_days: float = 0, dry_run: bool = False) -> dict:
    cands = cleanup_candidates(older_than_days)
    freed = 0
    if not dry_run:
        for e in cands:
            freed += trash_raw(Path(e["dir"]))
        index(refresh=True, posters=False)
    else:
        freed = sum(e["raw_bytes"] for e in cands)
    return {"recordings": len(cands), "bytes": freed, "dry_run": dry_run, "dirs": [e["dir"] for e in cands]}


def auto_cleanup() -> dict | None:
    """Settings > Storage > clean up after N days (run after each recording)."""
    try:
        from .config import load
        days = load()["storage"]["cleanup_days"]
    except Exception:
        return None
    if not days:
        return None
    return cleanup(days)


# ------------------------------------------------------------------ desktop actions
def reveal(path: Path) -> list[str]:
    """Files (nautilus, Omarchy's file manager) with the item selected; else xdg-open."""
    path = Path(path)
    if shutil.which("nautilus"):
        cmd = ["nautilus", "--select", str(path)]
        if shutil.which("uwsm-app"):
            cmd = ["uwsm-app", "--", *cmd]
        return cmd
    return ["xdg-open", str(path if path.is_dir() else path.parent)]


def best_file(pdir: Path) -> Path | None:
    """What "Copy video" / "Share" use: the newest 16:9 MP4 export, else the raw capture."""
    e = entry(Path(pdir), with_poster=False)
    if not e:
        return None
    mp4 = [x for x in e["exports"] if x["name"].endswith(".mp4") and not x["vertical"] and not x["square"]]
    if mp4:
        return Path(mp4[0]["path"])
    if e["exports"]:
        return Path(e["exports"][0]["path"])
    raw = projmod.Project(pdir).raw
    return raw if raw.exists() else None
