"""v0.6: "Is this productive?" pop-up for YouTube videos OptiDay doesn't recognize as productive."""
import pytest

from optiday import video_prompt, videos
from optiday.live import LiveState
from optiday.models import Snapshot
from test_live import DAY, T0, Clock, feed

CH = dict(app="Google Chrome", bundle_id="com.google.Chrome")


def yt(vid, title, **kw):
    return dict(CH, title=f"{title} - YouTube", url=f"https://www.youtube.com/watch?v={vid}", **kw)


class Asker:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, message, timeout, app):
        self.asked.append((message, timeout, app))
        return self.answers.pop(0) if self.answers else None


def make(cfg, store, *answers, **kw):
    asker, notes = Asker(*answers), []
    p = video_prompt.VideoPrompter(cfg, store, ask=asker, notify=lambda t, x: notes.append((t, x)),
                                   background=False, **kw)
    p.asker, p.notes = asker, notes
    return p


def look(p, win, ts=T0, **kw):
    p.ingest(Snapshot(ts=ts, span=5, **win, **kw))


def test_asks_once_for_unsure_video_and_remembers_yes(cfg, store):
    p = make(cfg, store, "Yes")
    for i in range(5):                                    # watching for a while: one pop-up
        look(p, yt("gx1", "Night City trailer breakdown reaction"), T0 + i * 5)
    assert len(p.asker.asked) == 1
    msg, timeout, app = p.asker.asked[0]
    assert msg.startswith("Is this productive?") and "Night City trailer" in msg
    assert timeout == 60 and app == "Google Chrome"       # shown on top of the browser
    assert p.judge.judge({"id": "gx1", "title": "x"})["label"] == videos.LEARN
    assert p.judge.judge({"id": "gx1", "title": "x"})["source"] == "you"
    look(p, yt("other", "Lecture 3: Graph theory"), T0 + 30)    # learning: no pop-up
    look(p, yt("gx1", "Night City trailer breakdown reaction"), T0 + 35)
    assert len(p.asker.asked) == 1


def test_no_marks_waste_and_channel_is_not_asked_again(cfg, store):
    p = make(cfg, store, "No")
    screen = "Some title\nOpen World Daily\nSubscribe\n2.1M subscribers"
    look(p, yt("w1", "Everything we know so far"), ocr=screen)
    assert len(p.asker.asked) == 1 and "by Open World Daily" in p.asker.asked[0][0]
    assert p.judge.judge({"id": "w1", "title": ""})["label"] == videos.WASTE
    # another video from the same channel: no pop-up, just a quiet reminder, once
    look(p, yt("w2", "Map size compared"), T0 + 10, ocr=screen)
    look(p, yt("w3", "unrelated"), T0 + 15)
    p.asker.answers = [None]
    look(p, yt("w2", "Map size compared"), T0 + 20, ocr=screen)
    assert len(p.asker.asked) == 2                         # only w3 (unknown channel) was asked
    assert len(p.notes) == 1 and "Open World Daily" in p.notes[0][1]


def test_waste_by_title_rules_asks_too(cfg, store):
    p = make(cfg, store, None)
    look(p, yt("m1", "Some Artist - Song Name (Official Video)"))
    assert len(p.asker.asked) == 1 and "thinks it's a waste" in p.asker.asked[0][0]
    # ignored: not asked again today, the video stays as it was
    look(p, yt("m2", "TOO LATE FOR YOU"), T0 + 5)
    look(p, yt("m1", "Some Artist - Song Name (Official Video)"), T0 + 10)
    assert [a[0].splitlines()[2] for a in p.asker.asked] == ["“Some Artist - Song Name (Official Video)”",
                                                              "“TOO LATE FOR YOU”"]
    assert p.judge.judge({"id": "m1", "title": "Some Artist - Song Name (Official Video)"})["source"] == "rules"
    # next day it's asked again
    look(p, yt("m3", "x"), T0 + 86400)
    look(p, yt("m1", "Some Artist - Song Name (Official Video)"), T0 + 86400 + 5)
    assert len(p.asker.asked) == 4


def test_toggle_shorts_private_and_non_youtube(cfg, store):
    p = make(cfg, store)
    look(p, dict(CH, title="Shorts - YouTube", url="https://www.youtube.com/shorts/abc123"))
    look(p, yt("pv", "TOO LATE FOR YOU"), private=True)
    look(p, dict(CH, title="r/funny", url="https://www.reddit.com/r/funny"))
    look(p, yt("aw", "TOO LATE FOR YOU"), away=True)
    assert p.asker.asked == []
    cfg["youtube"]["ask_if_productive"] = False
    look(p, yt("off", "TOO LATE FOR YOU"))
    assert p.asker.asked == []
    cfg["youtube"].update(ask_if_productive=True, ask_on_shorts=True)
    look(p, dict(CH, title="Shorts - YouTube", url="https://www.youtube.com/shorts/abc123"), T0 + 5)
    assert len(p.asker.asked) == 1


def test_only_one_popup_at_a_time(cfg, store):
    p = make(cfg, store)
    p._busy.acquire()                                     # a pop-up is open
    look(p, yt("b1", "TOO LATE FOR YOU"))
    assert p.asker.asked == []
    p._busy.release()
    look(p, yt("b1", "TOO LATE FOR YOU"), T0 + 5)         # asked once you're done with the first
    assert len(p.asker.asked) == 1


def test_answer_updates_the_live_view(cfg, store, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(store, "today", lambda: DAY.isoformat())
    live = LiveState(cfg, store, clock=clock)
    p = make(cfg, store, "No", judge=live.judge, label=live.label_video)
    win = yt("lv1", "TOO LATE FOR YOU")
    live.ingest(Snapshot(ts=clock.t, span=5, **win))
    p.ingest(Snapshot(ts=clock.t, span=5, **win))
    feed(live, clock, win, 60)
    cur = live.snapshot()["current"]["video"]
    assert cur["label"] == videos.WASTE and cur["source"] == "you"


def test_question_text():
    q = video_prompt.question({"title": "x" * 200}, {"label": videos.UNSURE, "channel": ""})
    assert "can't tell" in q and "…" in q and "Yes = Learning, No = Waste" in q


def test_dialog_off_mac_returns_none(monkeypatch):
    monkeypatch.setattr(video_prompt.sys, "platform", "linux")
    assert video_prompt.ask_dialog("Is this productive?", 5, "Safari") is None


def test_dialog_parses_osascript(monkeypatch):
    calls = []

    class R:
        def __init__(self, code, out, err=""):
            self.returncode, self.stdout, self.stderr = code, out, err

    results = [R(1, "", "Not authorized to send Apple events"), R(0, "No\n")]
    monkeypatch.setattr(video_prompt.sys, "platform", "darwin")
    monkeypatch.setattr(video_prompt.subprocess, "run",
                        lambda args, **kw: (calls.append(args), results.pop(0))[1])
    assert video_prompt.ask_dialog("Is “this” productive?", 30, "Google Chrome") == "No"
    assert calls[0][-1] == "Google Chrome" and calls[1][-1] == ""     # falls back to a plain pop-up
    assert calls[0][3] == "Is “this” productive?"                     # passed as an argument, never spliced
    results[:] = [R(1, "", "execution error: User canceled. (-128)")]
    assert video_prompt.ask_dialog("q", 30, "Safari") is None
    results[:] = [R(0, "\n")]                                         # gave up
    assert video_prompt.ask_dialog("q", 30) is None


@pytest.mark.parametrize("key", ["ask_if_productive", "ask_on_shorts", "remind_known_waste",
                                 "dialog_timeout_seconds"])
def test_config_defaults(cfg, key):
    assert key in cfg["youtube"]


def test_restart_same_day_does_not_ask_or_remind_again(cfg, store):
    p = make(cfg, store, None, "No")
    look(p, yt("r1", "TOO LATE FOR YOU"))                                   # ignored
    screen = "Title\nOpen World Daily\nSubscribe\n2.1M subscribers"
    look(p, yt("r2", "Everything we know so far"), T0 + 5, ocr=screen)     # No: channel is waste
    look(p, yt("r3", "Map size compared"), T0 + 10, ocr=screen)            # reminder
    assert len(p.asker.asked) == 2 and len(p.notes) == 1
    again = make(cfg, store, "Yes")                                         # OptiDay restarted
    for i, (vid, title) in enumerate([("r1", "TOO LATE FOR YOU"), ("r2", "Everything we know so far"),
                                      ("r3", "Map size compared")]):
        look(again, yt(vid, title), T0 + 60 + i * 5, ocr=screen)
    assert again.asker.asked == [] and again.notes == []
    look(again, yt("r1", "TOO LATE FOR YOU"), T0 + 86400)                   # tomorrow: asked again
    assert len(again.asker.asked) == 1
