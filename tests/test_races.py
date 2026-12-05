"""Races at the two "only one may run" points: starting a recording, and finding the editor.

Marketplace review of 0.9.2 (omacom/omarchy-plugin-marketplace#15643):
- an editor at its connection cap turned discovery's probe away, discovery took that for a
  dead editor, deleted its registry and started a second editor on the same recordings;
- two starts at once could both pass the "already recording?" check, share one output
  folder and write over each other's state file.
"""
import json
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_settings import home  # noqa: E402,F401
from dolly import capture as C  # noqa: E402
from dolly.editor import server as S  # noqa: E402


# ------------------------------------------------------------------ the editor
def _quit(reg_entry):
    urllib.request.urlopen(urllib.request.Request(
        f"http://127.0.0.1:{reg_entry['port']}/api/quit?t={reg_entry['token']}", data=b"{}", method="POST"),
        timeout=5).close()


def test_an_editor_at_its_connection_cap_is_not_replaced(home, monkeypatch):
    launched = []
    monkeypatch.setattr(S, "launch", launched.append)
    monkeypatch.setattr(S, "editor_windows", lambda: [])
    monkeypatch.setattr(S, "ATTACH_RETRY_SECONDS", 0.6)
    monkeypatch.setattr(S, "WINDOW_START_GRACE", 0)
    monkeypatch.setattr(S.EditorHTTPServer, "max_connections", 1)
    monkeypatch.delenv("DOLLY_EDITOR_NEW", raising=False)
    t = threading.Thread(target=S.serve, args=(None,), kwargs={"view": "library"}, daemon=True)
    t.start()
    reg = S._registry_file()
    for _ in range(200):
        if reg.exists() and launched:
            break
        time.sleep(0.05)
    first = json.loads(reg.read_text())
    hog = socket.create_connection(("127.0.0.1", first["port"]))       # takes the only slot, sends nothing
    try:
        time.sleep(0.2)
        with pytest.raises(S.EditorBusy):
            S.serve(None, view="library")
        assert reg.exists() and json.loads(reg.read_text()) == first    # the live editor keeps its entry
        assert len(launched) == 1                                       # and no second editor was started
        assert t.is_alive()
    finally:
        hog.close()
    for _ in range(150):                    # once the slot is free, the same editor is reused
        try:
            S.serve(None, view="library")
            break
        except S.EditorBusy:
            time.sleep(0.1)
    assert json.loads(reg.read_text()) == first and len(launched) == 2
    _quit(first)
    t.join(5)
    assert not reg.exists()


def test_a_crashed_editor_is_told_by_its_lock_not_by_a_probe(home):
    """Nothing holds the registry: the entry is stale even if its pid is alive (reused)."""
    reg = S._registry_file()
    reg.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)                           # accepts and never answers
    reg.write_text(json.dumps({"pid": 1, "port": srv.getsockname()[1], "token": "x"}))
    try:
        assert not S._registry_held(reg)
        held = S._hold_registry(reg)
        try:
            assert S._registry_held(reg)
        finally:
            import os
            os.close(held)
        assert not S._registry_held(reg)
    finally:
        srv.close()


def test_a_live_but_silent_editor_raises_busy_and_keeps_its_entry(home, monkeypatch):
    import os
    monkeypatch.setattr(S, "ATTACH_RETRY_SECONDS", 0.3)
    reg = S._registry_file()
    reg.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    def refuse():                           # like the connection cap: accept, close at once
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.close()
    threading.Thread(target=refuse, daemon=True).start()
    reg.write_text(json.dumps({"pid": os.getpid(), "port": port, "token": "x"}))
    held = S._hold_registry(reg)
    try:
        with pytest.raises(S.EditorBusy):
            S._attach("library", None)
        assert reg.exists()
    finally:
        os.close(held)
        srv.close()
    assert S._attach("library", None) is None and not reg.exists()      # gone with its process


# ------------------------------------------------------------------ starting a recording
def test_a_second_start_waits_for_nobody_and_spawns_nothing(home, monkeypatch):
    """While another start holds the claim (between its checks and its state file), a start
    refuses before it looks at, heals or spawns anything."""
    from dolly import health
    ran = []
    monkeypatch.setattr(C, "_recover_stale", lambda: ran.append("recover"))
    monkeypatch.setattr(health, "heal", lambda **k: ran.append("heal"))
    monkeypatch.setattr(C, "_start_capture", lambda a, t0, ui: ran.append("capture"))
    monkeypatch.setattr(health, "_refresh", lambda: None, raising=False)
    with C._runtime_lock("start.lock", wait=False):
        with pytest.raises(SystemExit) as e:
            C.start(object())
        assert "starting" in str(e.value) and ran == []
    C.start(object())
    assert ran == ["recover", "heal", "capture"]


def test_two_starts_at_once_run_one_capture(home, monkeypatch):
    from dolly import health
    monkeypatch.setattr(C, "_recover_stale", lambda: None)
    monkeypatch.setattr(health, "heal", lambda **k: None)
    monkeypatch.setattr(health, "_refresh", lambda: None, raising=False)
    monkeypatch.setattr(health, "get_phase", lambda: {"phase": "idle"})   # both pass the phase check
    inside, release = threading.Event(), threading.Event()
    captures = []

    def capture(a, t0, ui):
        captures.append(threading.current_thread().name)
        inside.set()
        release.wait(5)
    monkeypatch.setattr(C, "_start_capture", capture)
    results = []

    def go():
        try:
            C.start(object())
            results.append("started")
        except SystemExit as e:
            results.append(str(e))
    a = threading.Thread(target=go, name="a")
    a.start()
    assert inside.wait(5)
    b = threading.Thread(target=go, name="b")
    b.start()
    b.join(5)
    release.set()
    a.join(5)
    assert captures == ["a"]
    assert sorted(results)[0].startswith("dolly: a recording is starting") and "started" in results


def test_takes_started_in_the_same_second_get_their_own_folders(home):
    root = home / "Videos" / "Dolly"
    stamp = "2026-12-05_10-00-00"
    a, b, c = (C.new_recording_dir(root, stamp) for _ in range(3))
    assert [p.name for p in (a, b, c)] == [stamp, stamp + "-2", stamp + "-3"]
    assert all(p.is_dir() for p in (a, b, c))


def test_state_updates_touch_only_their_own_take(home):
    newer = {"dir": "/videos/newer", "recorder_pid": 1}
    C.state_path().write_text(json.dumps(newer))
    assert C._update_state(Path("/videos/older"), muted=True) is None    # another take: untouched
    assert json.loads(C.state_path().read_text()) == newer
    assert C._update_state(Path("/videos/newer"), muted=True)["muted"] is True


# ------------------------------------------------------------------ stopping, replay, ledgers
def test_a_take_being_stopped_is_left_to_its_stopper(home, monkeypatch):
    """A second stop, `dolly recover` and a cancel step back while another process stops it."""
    import os
    import subprocess as sp
    other = sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        pdir = home / "Videos" / "Dolly" / "take"
        pdir.mkdir(parents=True)
        st = {"dir": str(pdir), "recorder_pid": other.pid, "logger_pid": None, "stopping": other.pid}
        C.state_path().write_text(json.dumps(st))
        assert C._stopping(st) and C._claim_stop(st) is None
        assert C._live_state() is None                     # pause and mute leave it alone too
        C.cancel()                                         # never deletes a take being saved
        assert pdir.exists() and C.state_path().exists()
        recovered = []
        monkeypatch.setattr(C, "recover_dir", lambda d: recovered.append(d))
        st["recorder_pid"] = 0                             # the recorder is gone, the stopper is not
        C.state_path().write_text(json.dumps(st))
        C._recover_stale()
        assert recovered == [] and C.state_path().exists()
    finally:
        other.kill()
        other.wait()
    # its stopper died: the claim is free again, and only one process gets it
    st = json.loads(C.state_path().read_text())
    assert not C._stopping(st)
    claimed = C._claim_stop(st)
    assert claimed["stopping"] == os.getpid()


def test_two_replay_starts_at_once_start_one_buffer(home, monkeypatch, capsys):
    from dolly import replay
    started = []
    monkeypatch.setattr(replay, "_start", lambda a: started.append(a))
    with C._runtime_lock("replay-start.lock", wait=False):
        replay.start(object())
    assert started == [] and "already starting" in capsys.readouterr().err
    replay.start("go")
    assert started == ["go"]


def test_windows_made_solid_together_are_all_put_back(home, monkeypatch):
    from dolly import solid
    monkeypatch.setattr(solid.shutil, "which", lambda c: "/usr/bin/" + c)
    monkeypatch.setattr(solid, "_get", lambda a: (time.sleep(0.02), "false")[1])
    monkeypatch.setattr(solid, "_set", lambda a, v: True)
    addrs = [f"0x{i:x}" for i in range(1, 25)]
    ts = [threading.Thread(target=solid.make_solid, args=([a],)) for a in addrs]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert sorted(solid._load()) == sorted(addrs)          # none forgotten
    assert solid.restore() == len(addrs) and solid._load() == {}


def test_share_history_keeps_every_entry_when_written_together(home):
    from dolly import share
    pdir = home / "Videos" / "Dolly" / "take"
    pdir.mkdir(parents=True)
    ts = [threading.Thread(target=share.record, args=(pdir, {"action": "upload", "n": i})) for i in range(20)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert sorted(e["n"] for e in share.history(pdir)) == list(range(20))


def test_an_editor_job_starts_once_when_asked_twice_at_once():
    job = S.Job()
    got = []
    gate = threading.Barrier(8)

    def ask():
        gate.wait()
        got.append(job.claim(label="x"))
    ts = [threading.Thread(target=ask) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert got.count(True) == 1 and job.snapshot()["running"]


def test_exports_in_the_same_second_get_their_own_files(home):
    from dolly import render
    d = home / "exports"
    d.mkdir()
    a = render._reserve_export_name(d, "take-101500", "mp4")
    b = render._reserve_export_name(d, "take-101500", "mp4")
    assert (a.name, b.name) == ("take-101500.mp4", "take-101500-2.mp4")


def test_a_failed_export_gives_its_reserved_name_back(home, monkeypatch):
    from dolly import render
    d = home / "exports"
    d.mkdir()

    def failing(*a, _reserved=None, **k):
        _reserved.append(render._reserve_export_name(d, "take", "mp4"))
        raise RuntimeError("disk full")
    monkeypatch.setattr(render, "_export", failing)
    with pytest.raises(RuntimeError):
        render.export("x")
    assert list(d.iterdir()) == []


def test_recover_skips_a_folder_with_a_planted_lock_link(home, tmp_path):
    from dolly import analysis
    root = home / "Videos" / "Dolly"
    pdir = root / "2026-12-05_10-00-00"
    pdir.mkdir(parents=True)
    (pdir / "events.json").write_text("{}")
    analysis.set_pending(pdir, True)
    victim = tmp_path / "victim"
    (pdir / analysis.LOCK).symlink_to(victim)
    assert analysis.unfinished(root) == [] and not victim.exists()
    assert analysis.running(pdir) is False and not victim.exists()


# ------------------------------------------------------------------ the shared input bridge
def test_a_take_ending_leaves_the_bridge_to_instant_replay(home, monkeypatch):
    """A recording made while instant replay runs used to switch the bridge off at its end
    (and heal() at its start), so replays saved afterwards had no clicks or keys."""
    import fcntl
    import os
    from dolly import health, logger
    calls = []
    monkeypatch.setattr(logger, "hypr_eval", lambda code: (calls.append(code), (True, ""))[1])
    f = logger.runtime_dir() / "input.jsonl"
    f.write_text("")
    replay_logger = os.open(logger.runtime_dir() / logger.BRIDGE_USERS, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(replay_logger, fcntl.LOCK_SH)        # instant replay's logger follows the bridge
    try:
        take = logger.Logger.__new__(logger.Logger)
        take._bridge_fd = os.open(logger.runtime_dir() / logger.BRIDGE_USERS, os.O_RDWR)
        fcntl.flock(take._bridge_fd, fcntl.LOCK_SH)
        take.stop_lua_bridge()
        assert calls == [] and f.exists()
        health.heal(key_repeat=False)
        assert f.exists()
    finally:
        os.close(replay_logger)
    logger.Logger.__new__(logger.Logger).stop_lua_bridge()   # the last one out switches it off
    assert calls and not f.exists()


# ------------------------------------------------------------------ PIDs reused by another program
def test_a_pid_now_used_by_another_program_is_never_signalled(home):
    import os
    import subprocess as sp
    from dolly import health
    p = sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        st = health.stamp_pids({"recorder_pid": p.pid, "logger_pid": p.pid, "track_pids": [p.pid],
                                "dir": "/videos/take"})
        assert health.scrub_pids(dict(st))["recorder_pid"] == p.pid      # the same process: kept
        st["pid_starts"][str(p.pid)] -= 1                                 # as if the number were reused
        C.state_path().write_text(json.dumps(st))
        got = C.load_state_any()
        assert got["recorder_pid"] is None and got["logger_pid"] is None and got["track_pids"] == []
        assert C.read_state() is None and C._live_state() is None
        ph = health.stamp_pids({"phase": "countdown", "pid": p.pid})
        ph["pid_starts"][str(p.pid)] -= 1
        (C.runtime_dir() / "phase.json").write_text(json.dumps(ph))
        assert health.get_phase() == {"phase": "idle"}
        C.cancel()                                                         # nothing to kill
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()
    assert health.scrub_pids({"recorder_pid": os.getpid()})["recorder_pid"] == os.getpid()   # old files
