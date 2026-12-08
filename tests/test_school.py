"""v0.5: the school briefing, TLS that works on a fresh python.org Python, the Mail app source."""
import datetime as dt
import json
import os
import ssl
import time
from zoneinfo import ZoneInfo

import pytest

from optiday import automations, mailapp_source, school
from optiday.models import Snapshot

TZ = ZoneInfo("America/New_York")
DAY = dt.date(2026, 3, 9)  # a Monday


def ts(day, h, m=0):
    return dt.datetime(day.year, day.month, day.day, h, m, tzinfo=TZ).timestamp()


def _ics(events):
    out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Fake Canvas//EN"]
    for uid, title, start, end in events:
        out += ["BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{title}",
                f"DTSTART:{dt.datetime.fromtimestamp(start, dt.timezone.utc):%Y%m%dT%H%M%SZ}",
                f"DTEND:{dt.datetime.fromtimestamp(end, dt.timezone.utc):%Y%m%dT%H%M%SZ}", "END:VEVENT"]
    return "\r\n".join(out + ["END:VCALENDAR"]) + "\r\n"


def canvas_feed(day):
    nxt = day + dt.timedelta(days=2)
    return _ics([
        ("event-assignment-101", "Lab report 3 [BIO 101]", ts(day, 23, 59), ts(day, 23, 59)),
        ("event-assignment-102", "Quiz 6 [HIST 210]", ts(nxt, 9), ts(nxt, 9)),
        ("event-calendar-event-77", "Final exam [ECON 110]", ts(day + dt.timedelta(days=6), 19, 40),
         ts(day + dt.timedelta(days=6), 21, 40)),
        ("event-assignment-103", "Essay draft [ENG 120]", ts(day + dt.timedelta(days=12), 12), ts(day + dt.timedelta(days=12), 12)),
    ])


# ------------------------------------------------------------------ canvas --

def test_canvas_feed_parses_course_kind_and_window():
    start = dt.datetime(DAY.year, DAY.month, DAY.day, tzinfo=TZ)
    items = school.canvas_from_ics(canvas_feed(DAY), start, start + dt.timedelta(days=8))
    by = {i["title"]: i for i in items}
    assert set(by) == {"Lab report 3", "Quiz 6", "Final exam"}          # the essay is outside 7 days
    assert by["Lab report 3"]["course"] == "BIO 101" and by["Lab report 3"]["kind"] == "assignment"
    assert by["Quiz 6"]["kind"] == "quiz"
    assert by["Final exam"]["kind"] == "exam" and by["Final exam"]["end"] - by["Final exam"]["due"] == 2 * 3600
    assert all(i["submitted"] is None for i in items)                    # a feed can't know


def fake_canvas_api(day):
    due_today = dt.datetime(day.year, day.month, day.day, 23, 59, tzinfo=TZ).astimezone(dt.timezone.utc)
    later = due_today + dt.timedelta(days=3)

    def get(url, token):
        assert token == "tok"
        if "/courses?" in url:
            return [{"id": 1, "course_code": "BIO 101", "apply_assignment_group_weights": True},
                    {"id": 2, "course_code": "OLD 100", "access_restricted_by_date": True}], ""
        if "assignment_groups" in url:
            return [{"id": 10, "name": "Labs", "group_weight": 20}, {"id": 11, "name": "Final", "group_weight": 27.5}], ""
        if "/assignments?" in url:
            return [{"name": "Lab report 3", "due_at": due_today.isoformat().replace("+00:00", "Z"),
                     "assignment_group_id": 10, "points_possible": 10, "submission": {"workflow_state": "unsubmitted"}},
                    {"name": "Lab report 2", "due_at": due_today.isoformat().replace("+00:00", "Z"),
                     "assignment_group_id": 10, "submission": {"workflow_state": "submitted",
                                                               "submitted_at": "2026-03-08T10:00:00Z"}},
                    {"name": "Take-home final", "due_at": later.isoformat().replace("+00:00", "Z"),
                     "assignment_group_id": 11, "points_possible": 100, "submission": {}},
                    {"name": "No due date", "due_at": None}], ""
        if "calendar_events" in url:
            assert "context_codes%5B%5D=course_1" in url
            return [], ""
        raise AssertionError(url)
    return get


def test_canvas_api_hides_submitted_and_shows_weights(store, cfg):
    cfg["school"].update(canvas_url="https://canvas.example.edu")
    sec = school.canvas_section(store, cfg, DAY, TZ, api_get=fake_canvas_api(DAY), token="tok")
    titles = [i["title"] for i in sec["items"]]
    assert titles == ["Lab report 3", "Take-home final"]                # submitted one is not "due"
    assert sec["today"][0]["weight"] == "20% (Labs)" and sec["status_known"]
    assert sec["upcoming"][0]["weight"] == "27.5% (Final)"


def test_canvas_section_done_marks_manual_items_and_missing(store, cfg):
    sec = school.canvas_section(store, cfg, DAY, TZ, fetch_ics=lambda u: "")
    assert sec["message"] == school.CANVAS_MISSING and not sec["items"]
    cfg["school"]["canvas_ics_url"] = "https://canvas.example.edu/feeds/calendars/user_x.ics"
    sec = school.canvas_section(store, cfg, DAY, TZ, fetch_ics=lambda u: canvas_feed(DAY), force=True)
    assert [i["title"] for i in sec["today"]] == ["Lab report 3"] and not sec["status_known"]
    school.set_done(store, sec["today"][0]["key"])
    school.add_manual(store, "Group project demo", ts(DAY + dt.timedelta(days=1), 14), course="CS 150",
                      weight="15%")
    sec = school.canvas_section(store, cfg, DAY, TZ, fetch_ics=lambda u: canvas_feed(DAY))   # cached feed
    assert not sec["today"]
    assert "Group project demo" in [i["title"] for i in sec["upcoming"]]
    # offline: keep this morning's copy
    sec2 = school.canvas_section(store, cfg, DAY, TZ, fetch_ics=lambda u: (_ for _ in ()).throw(OSError("x")),
                                 force=True)
    assert sec2["errors"] and "Quiz 6" in [i["title"] for i in sec2["items"]]


# ---------------------------------------------------------------- calendar --

def test_free_blocks_and_deep_work_at_five(cfg):
    events = [{"title": "Lecture", "start": ts(DAY, 9, 30), "end": ts(DAY, 10, 45), "all_day": False},
              {"title": "Club", "start": ts(DAY, 12), "end": ts(DAY, 13), "all_day": False},
              {"title": "Holiday", "start": ts(DAY, 0), "end": ts(DAY + dt.timedelta(days=1), 0), "all_day": True}]
    d = school.day_section(events, [], [], cfg, DAY, TZ, now=ts(DAY, 7))
    assert d["first_meeting"]["title"] == "Lecture"
    assert [(f["start"], f["end"]) for f in d["free"]][:2] == [(ts(DAY, 8), ts(DAY, 9, 30)), (ts(DAY, 10, 45), ts(DAY, 12))]
    assert d["longest"]["start"] == ts(DAY, 13)
    assert d["deep_work"]["start"] == ts(DAY, 17) and d["deep_work"]["end"] == ts(DAY, 18, 30)


def test_deep_work_falls_back_to_longest_block(cfg):
    events = [{"title": "Shift", "start": ts(DAY, 14), "end": ts(DAY, 19), "all_day": False}]
    d = school.day_section(events, [], [], cfg, DAY, TZ, now=ts(DAY, 7))
    assert not d["deep_work"]["at_target"] and d["deep_work"]["start"] == ts(DAY, 8)
    # an exam from Canvas blocks time too
    exam = [{"due": ts(DAY, 8), "end": ts(DAY, 13, 30)}]
    d = school.day_section(events, [], exam, cfg, DAY, TZ, now=ts(DAY, 7))
    assert d["deep_work"]["start"] == ts(DAY, 19)


def test_no_calendar_means_no_invented_meetings(cfg):
    d = school.day_section(None, [], [], cfg, DAY, TZ, now=ts(DAY, 7))
    assert d["message"] == "Calendar not connected — run: optiday connect-calendar"
    assert d["events"] == [] and d["first_meeting"] is None


# ------------------------------------------------------------------- email --

def test_email_section_and_by_when():
    assert school.email_section(None, [], [])["message"] == "Email not connected — run: optiday connect-email"
    assert school.by_when("Can you send the slides by Friday?") == "Friday"
    assert school.by_when("please confirm by Mar 12 at 5pm") == "Mar 12 at 5pm"
    assert school.by_when("thanks!") == ""
    sec = school.email_section([{"from_name": "Dr. Rivera", "from_addr": "rivera@uni.example", "subject": "Lab partners",
                                 "snippet": "Let me know by tomorrow who you're working with?", "ts": 1.0, "asks": True}],
                               [], ["me@uni.example"])
    m = sec["items"][0]
    assert m["by_when"] == "tomorrow" and m["action"].startswith("Reply")


def test_mail_app_parse_and_waiting():
    US, RS = "\x1f", "\x1e"
    raw = RS.join([
        US.join(["School", "Dr. Rivera <rivera@uni.example>", "Lab partners", "-3600", "false", "false", "<a@x>",
                 "me@uni.example"]),
        US.join(["School", "Canvas <notifications@instructure.com>", "New announcement", "-60", "false", "false",
                 "<b@x>", "me@uni.example"]),
        US.join(["School", "Sam <sam@uni.example>", "Notes", "-7200", "true", "true", "<c@x>", "me@uni.example"]),
        US.join(["School", "Me <me@uni.example>", "Note to self", "-10", "false", "true", "<d@x>", "me@uni.example"]),
    ]) + RS
    msgs = mailapp_source.parse(raw, now=10_000.0)
    assert len(msgs) == 4 and msgs[0]["ts"] == 6400.0
    w = mailapp_source.waiting_on_you(msgs)
    assert [x["from_addr"] for x in w] == ["rivera@uni.example"]          # not bulk, not replied, not me
    # an older unanswered message in a thread whose newest message was answered isn't waiting
    older = dict(msgs[0], ts=1.0, replied=False)
    newer = dict(msgs[0], subject="Re: Lab partners", replied=True)
    assert mailapp_source.waiting_on_you([older, newer]) == []


def test_same_title_in_two_courses_is_kept():
    a = {"title": "Quiz 1", "course": "BIO 101", "due": 1000.0}
    b = {"title": "Quiz 1", "course": "HIST 210", "due": 1000.0}
    feed_a = {"title": "Quiz 1", "course": "BIO 101", "due": 1020.0}
    manual = {"title": "Quiz 1", "course": "", "due": 1000.0}
    assert len(school.merge_items([a, b], [feed_a], [manual])) == 2
    nocourse = {"title": "Quiz 1", "course": "", "due": 1000.0}
    assert len(school.merge_items([nocourse], [dict(a)])) == 1          # either order


def test_mail_threads_are_per_account():
    base = {"from_name": "P", "from_addr": "p@uni.example", "subject": "Hi", "read": False, "msg_id": "", "mine": []}
    a = dict(base, account="School", ts=1.0, replied=False)
    b = dict(base, account="Personal", ts=2.0, replied=True)
    assert [x["account"] for x in mailapp_source.waiting_on_you([a, b])] == ["School"]


def test_mail_app_script_never_writes():
    import re
    s = mailapp_source.SCRIPT.lower()
    for verb in (r"\bsend\b", r"\bdelete\b", r"\bmove\b", r"set read status", r"set flagged", r"make new"):
        assert not re.search(verb, s)


# ----------------------------------------------------- degree and portal text --

def test_screen_watcher_keeps_only_requirement_lines(store, cfg):
    w = school.ScreenWatcher(store, cfg)
    t0 = ts(DAY, 8)
    w.observe("https://app.stellic.example/plan?x=1", "Plan | Stellic",
              "Home\nMy Plan\nGeneral Education: Not Met\nWriting intensive — 1 course needed\n"
              "BIO 230 Planned Fall 2026\nMath requirement: Complete", t0)
    w.observe("https://one.uni.edu/tasks", "Student Center | Uni", "Tasks\nSubmit immunization form — due Mar 20\n"
              "You have no holds", t0 + 60)
    w.observe("https://library.uni.edu/", "Library", "Opening hours\nStudy rooms", t0 + 90)   # not a portal page
    g = school.degree_section(store, cfg, now=t0 + 100)
    assert g["unmet"] == ["General Education: Not Met", "Writing intensive — 1 course needed"]
    assert g["planned"] == ["BIO 230 Planned Fall 2026"]
    portals = school.portal_section(store, cfg, now=t0 + 100)
    assert [p["host"] for p in portals] == ["one.uni.edu"]
    assert portals[0]["todo"] == ["Submit immunization form — due Mar 20"]
    # later visit with nothing open
    w.observe("https://one.uni.edu/tasks", "Student Center | Uni", "Tasks\nNo tasks\nYou have no holds", t0 + 3600)
    p = school.portal_section(store, cfg, now=t0 + 4000)[0]
    assert p["message"] == f"No {p['name']} tasks open."
    # an older read never replaces a newer one (backfill order)
    w.observe("https://one.uni.edu/tasks", "Student Center | Uni", "Overdue: parking fine", t0 - 86400)
    assert school.portal_section(store, cfg, now=t0 + 4000)[0]["todo"] == []


def test_degree_not_seen_is_said_not_guessed(store, cfg):
    g = school.degree_section(store, cfg, now=time.time())
    assert not g["seen"] and "not seen" in g["message"] and "decision" not in g["message"]


# ---------------------------------------------------------------- handoffs --

def _put_handoff(store, places, status="suggested"):
    aid = automations._id("loop:" + ",".join(sorted(places)))
    store.put_note(automations.PREFIX + aid, store.today(), {
        "id": aid, "created": time.time(), "updated": time.time(), "status": status, "day": store.today(),
        "kind": "loop", "title": "Repeated back-and-forth: " + " ↔ ".join(places), "task": "x", "evidence": {
            "kind": "loop", "places": places}})
    return aid


def test_briefing_replaces_school_handoffs(store, cfg):
    assert school.is_school_handoff(["ChatGPT", "canvas.uni.edu"])
    assert school.is_school_handoff(["Claude", "app.stellic.example"])
    assert school.is_school_handoff(["ChatGPT", "Outlook"])
    assert not school.is_school_handoff(["Google Sheets", "HubSpot"])
    assert not school.is_school_handoff(["ChatGPT", "Google Sheets"])
    a = _put_handoff(store, ["ChatGPT", "one.uni.edu"])
    b = _put_handoff(store, ["Google Sheets", "HubSpot"])
    changed = school.absorb_handoffs(store, cfg)
    assert [c["id"] for c in changed] == [a]
    assert store.get_note(automations.PREFIX + a)["status"] == "replaced"
    assert store.get_note(automations.PREFIX + b)["status"] == "suggested"
    assert "one.uni.edu" in school.learned_portals(store)
    assert a not in [i["id"] for i in automations.queue(store)]          # hidden from the approval queue


# ------------------------------------------------------------ whole briefing --

def test_whole_briefing_nothing_connected(cfg, monkeypatch, tmp_path):
    from optiday.service import Context
    cfg["school"]["save_to"] = str(tmp_path / "auto" / "school_briefing.md")
    ctx = Context(cfg)
    ctx.llm = None
    b = ctx.school_briefing()
    md = b["markdown"]
    heads = [ln for ln in md.splitlines() if ln.startswith("## ")]
    assert [h[:5] for h in heads] == ["## 1.", "## 2.", "## 3.", "## 4.", "## 5."]
    assert "Calendar not connected — run: optiday connect-calendar" in md
    assert "Email not connected — run: optiday connect-email" in md
    assert "Canvas not connected — run: optiday connect-canvas" in md
    assert "Budget: 30m" in md
    p = tmp_path / "auto" / "school_briefing.md"
    assert p.read_text() == md and oct(p.stat().st_mode & 0o777) == "0o600"


def test_whole_briefing_connected(cfg, tmp_path, monkeypatch):
    from optiday.service import Context
    ctx0 = Context(cfg)
    today = dt.date.fromisoformat(ctx0.store.today())
    tz = school.zone(cfg)

    def lt(h, m=0, d=0):
        x = today + dt.timedelta(days=d)
        return dt.datetime(x.year, x.month, x.day, h, m, tzinfo=tz).timestamp()
    cal = _ics([("m1", "Office hours", lt(10), lt(11))])
    cfg["calendar"]["ics_urls"] = ["https://cal.example/a.ics"]
    cfg["school"].update(enabled=True, canvas_ics_url="https://canvas.uni.edu/feeds/x.ics",
                         save_to=str(tmp_path / "b.md"))
    cfg["email"]["mail_app_accounts"] = ["School"]
    feed = _ics([("event-assignment-5", "Problem set 4 [MATH 140]", lt(23, 59), lt(23, 59)),
                 ("event-assignment-6", "Reading response [PHIL 101]", lt(12, 0, 3), lt(12, 0, 3))])
    from optiday import calendar_source
    monkeypatch.setattr(calendar_source, "fetch_ics", lambda url, timeout=20: cal)
    US = "\x1f"
    monkeypatch.setattr(mailapp_source, "fetch_raw", lambda accts, days: US.join(
        ["School", "TA Jordan <jordan@uni.example>", "Regrade request", "-1800", "false", "false", "<z@x>",
         "me@uni.example"]) + "\x1e")
    ctx = Context(cfg)
    b = ctx.school_briefing(fetch_ics=lambda u: feed)
    md = b["markdown"]
    assert "Office hours" in md and "First meeting:" in md
    assert "MATH 140" in md.split("Next 7 days")[0]                      # due today
    assert "PHIL 101" in md.split("Next 7 days")[1]
    assert "TA Jordan" in md and "Regrade request" in md
    assert "Deep-work block:" in md
    assert b["saved_to"] == str(tmp_path / "b.md")
    from optiday.school_html import render_school
    html = render_school(b, tz)
    assert "School briefing" in html and "Handed in" in html and "Copy briefing" in html


def test_dashboard_school_page_and_done(cfg, tmp_path):
    import urllib.request
    from optiday.dashboard import Dashboard
    from optiday.service import Context
    cfg["school"]["save_to"] = str(tmp_path / "b.md")
    ctx = Context(cfg)
    ctx.llm = None
    d = Dashboard(ctx, port=18875)
    d.poll_interval = 0.2
    d.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(path, method="GET", body=None, headers=None):
            r = urllib.request.Request(d.url + path, data=body, method=method,
                                       headers={"Host": f"127.0.0.1:{d.port}", **(headers or {})})
            try:
                with opener.open(r, timeout=20) as resp:
                    return resp.status, resp.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, ""
        code, html = req("/school")
        assert code == 200 and "1 · Today at a glance" in html and "Calendar not connected" in html
        body = json.dumps({"key": "0123456789ab", "done": True}).encode()
        assert req("/api/school/done", "POST", body)[0] == 403              # needs the header
        assert req("/api/school/done", "POST", body, {"X-OptiDay": "1"})[0] == 200
        assert ctx.store.get_note(school.DONE_PREFIX + "0123456789ab")["done"] is True
        bad = json.dumps({"key": "../x"}).encode()
        assert req("/api/school/done", "POST", bad, {"X-OptiDay": "1"})[0] == 400
    finally:
        d.stop()


# --------------------------------------------------------------------- TLS --

def test_tls_context_verifies_and_has_roots(monkeypatch):
    from optiday import net
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    net._ctx = None
    ctx = net.ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert ctx.cert_store_stats()["x509_ca"] > 50                         # real root certificates loaded
    net._ctx = None


def test_calendar_and_imap_use_the_certifi_context(monkeypatch):
    from optiday import calendar_source, email_source, net
    seen = {}

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"

    monkeypatch.setattr(net, "urlopen", lambda req, timeout=20: seen.setdefault("url", req.full_url) and R())
    calendar_source._FETCHED.clear()
    assert "VCALENDAR" in calendar_source.fetch_ics("webcal://cal.example/x.ics")
    assert seen["url"] == "https://cal.example/x.ics"
    import imaplib

    def fake_imap(host, port, ssl_context=None, timeout=None):
        seen["ctx"] = ssl_context
        raise OSError("stop here")
    monkeypatch.setattr(imaplib, "IMAP4_SSL", fake_imap)
    with pytest.raises(OSError):
        email_source.fetch("me@example.com", "pw", "imap.example.com")
    assert seen["ctx"] is net.ssl_context()


def test_school_config_defaults(cfg):
    sc = school.school_cfg(cfg)
    assert sc["save_to"] == "~/.optiday/automation/school_briefing.md" and sc["deep_work_minutes"] == 90
    assert sc["enabled"] is False and os.path.basename(sc["save_to"]) == "school_briefing.md"


def test_screen_watcher_ignores_private_and_non_school(store, cfg):
    w = school.ScreenWatcher(store, cfg)
    w.ingest(Snapshot(ts=1.0, app="Safari", url="https://app.stellic.example/", ocr="Not Met", private=True))
    w.ingest(Snapshot(ts=1.0, app="Safari", url="https://news.example.com/", ocr="Overdue taxes"))
    assert store.notes_with_prefix(school.SEEN_PREFIX) == {}
