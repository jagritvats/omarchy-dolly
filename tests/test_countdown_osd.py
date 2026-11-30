"""The countdown shows on Omarchy's on-screen display where the shell has one, as cards elsewhere."""
import json

from dolly import capture, health


def setup(monkeypatch, mode, with_osd=True):
    monkeypatch.setenv("DOLLY_COUNTDOWN", mode)
    osd, cards, gone = [], [], []
    def shell(target, *args, **kwargs):
        assert target == "osd"
        osd.append(args)
        return "ok" if with_osd else None
    monkeypatch.setattr(health, "_shell", shell)
    monkeypatch.setattr(capture, "notify", lambda *a, **k: cards.append(a[0]))
    monkeypatch.setattr(capture, "_dismiss_toast", lambda s: gone.append(s))
    monkeypatch.setattr(health, "set_phase", lambda *a, **k: None)
    return osd, cards, gone


def test_osd_when_the_shell_has_one(monkeypatch):
    osd, cards, _ = setup(monkeypatch, "osd")
    capture.countdown(1)
    assert cards == []
    assert osd[0][0] == "show" and json.loads(osd[0][1])["message"] == capture.t("notify.countdown", 1)
    assert json.loads(osd[0][1])["icon"]                  # an empty icon makes the shell draw its muted speaker
    assert osd[-1] == ("close",) and len(osd) == 2       # shown once, closed before the take starts


def test_cards_where_there_is_no_osd(monkeypatch):
    osd, cards, gone = setup(monkeypatch, "osd", with_osd=False)
    capture.countdown(1)
    assert len(osd) == 1 and osd[0][0] == "show" and cards == [capture.t("notify.countdown", 1)]
    assert capture.t("notify.countdown", 1) in gone      # and the card is taken down before the take


def test_cards_on_request(monkeypatch):
    osd, cards, _ = setup(monkeypatch, "cards")
    capture.countdown(1)
    assert osd == [] and len(cards) == 1


def test_window_picker_tip_and_phase_clear_on_escape(monkeypatch, tmp_path):
    from types import SimpleNamespace
    calls = []
    monkeypatch.setenv("DOLLY_SKIP_DEPS", "1")
    monkeypatch.setenv("DOLLY_DIR", str(tmp_path))
    monkeypatch.setattr(capture, "_recover_stale", lambda: None)
    monkeypatch.setattr(capture, "_toasts_at_start", lambda: 0)
    monkeypatch.setattr(health, "disk_plan", lambda *_: {"level": "ok"})
    monkeypatch.setattr(health, "other_recorder", lambda: None)
    monkeypatch.setattr(health, "_shell", lambda *args, **kwargs: calls.append(args) or "ok")

    def cancel_picker(mode, pick):
        assert mode == "window" and pick is None
        assert health.get_phase()["phase"] == "picking"
        assert health.get_phase()["mode"] == "window"
        show = next(args for args in calls if args[:2] == ("osd", "show"))
        assert json.loads(show[2])["message"] == capture.t("capture.picking.window")
        raise capture.Cancelled()

    monkeypatch.setattr(capture, "pick_target", cancel_picker)
    capture.start(SimpleNamespace(mode="window", desktop_feedback=True))
    assert ("osd", "close") in calls and health.get_phase()["phase"] == "idle"
