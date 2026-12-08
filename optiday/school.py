"""The school briefing: one page, once each morning, instead of hopping between an AI chat,
Canvas, your degree planner (Stellic), your student portal, email and calendar.

Where every line comes from (nothing is ever made up):
* Calendar: your calendar's private iCal address (optiday connect-calendar).
* Email waiting on you: your IMAP inbox (optiday connect-email) and/or the Mail app
  (optiday connect-mail-app, for school Microsoft 365 / Outlook accounts that block app passwords).
* Canvas: your Canvas calendar feed (optiday connect-canvas) and, optionally, a Canvas access token
  you create yourself, which adds submitted/not-submitted status and grade weights.
* Degree planner and student portal: the text OptiDay already reads from your screen when you
  visit those pages. Only lines that look like unmet requirements, holds or to-dos are kept, word
  for word, with the time you last saw them.

When a source isn't connected, the briefing says so and how to connect it.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import calendar_source
from .rules import domain_of, fmt_dur

log = logging.getLogger("optiday.school")

AI_PLACES = {"ChatGPT", "Claude", "Gemini", "Perplexity", "Copilot", "Grok"}
EMAIL_PLACES = {"Outlook", "Gmail", "outlook.office.com", "outlook.office365.com", "outlook.live.com",
                "mail.google.com", "Mail"}
CAL_MISSING = "Calendar not connected — run: optiday connect-calendar"
MAIL_MISSING = "Email not connected — run: optiday connect-email"
CANVAS_MISSING = "Canvas not connected — run: optiday connect-canvas"
DONE_PREFIX = "school-done:"
ITEM_PREFIX = "school-item:"
SEEN_PREFIX = "school-seen:"


def school_cfg(cfg) -> dict:
    d = {"enabled": False, "canvas_ics_url": "", "canvas_url": "", "days_ahead": 7,
         "day_start": "08:00", "day_end": "23:00", "deep_work_minutes": 90, "deep_work_at": "17:00",
         "timezone": "", "portal_hosts": [], "portal_name": "", "degree_name": "Stellic",
         "save_to": "~/.optiday/automation/school_briefing.md"}
    d.update(cfg.get("school", {}) or {})
    return d


def zone(cfg) -> dt.tzinfo:
    name = str(school_cfg(cfg).get("timezone") or "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001
            log.warning("unknown time zone %r, using this Mac's", name)
    return calendar_source.local_zone()


def zone_name(tz: dt.tzinfo) -> str:
    return getattr(tz, "key", None) or dt.datetime.now(tz).tzname() or "local time"


# ----------------------------------------------------------------- places --

def learned_portals(store) -> list[str]:
    try:
        return list(json.loads(store.get_meta("school-portal-hosts") or "[]"))
    except ValueError:
        return []


def place_kind(place: str, portal_hosts: list[str] | tuple = ()) -> str | None:
    """What a place (a friendly name like "Outlook" or a host like canvas.example.edu) is, for school."""
    p = (place or "").strip().lower()
    if not p:
        return None
    if place in AI_PLACES:
        return "ai"
    if place in EMAIL_PLACES or p in {x.lower() for x in EMAIL_PLACES}:
        return "email"
    if "instructure.com" in p or p.startswith("canvas.") or ".canvas." in p:
        return "canvas"
    if "stellic" in p:
        return "degree"
    if any(p == h.lower() or p.endswith("." + h.lower()) for h in portal_hosts if h):
        return "portal"
    if p.endswith(".edu") and "." in p:
        return "portal"
    return None


def is_school_handoff(places: list[str], portal_hosts=()) -> bool:
    """An AI chat going back and forth with school sites: the briefing replaces this."""
    kinds = [place_kind(p, portal_hosts) for p in places]
    return "ai" in kinds and all(k is not None for k in kinds) and any(k != "ai" for k in kinds)


def absorb_handoffs(store, cfg=None) -> list[dict]:
    """Marks pending agent suggestions like "ChatGPT ↔ canvas" as replaced by the briefing.
    Student-portal hosts seen in them are remembered so the briefing reads those pages too."""
    from . import automations
    portals = set(learned_portals(store)) | set(school_cfg(cfg).get("portal_hosts", []) if cfg else [])
    changed = []
    for it in automations.queue(store):
        places = (it.get("evidence") or {}).get("places") or []
        if it.get("status") != "suggested" or not is_school_handoff(places, list(portals)):
            continue
        for p in places:
            if place_kind(p, list(portals)) == "portal" and "." in p:
                portals.add(p.lower())
        it.update(status="replaced", replaced_by="School briefing", updated=time.time())
        store.put_note(automations.PREFIX + it["id"], it.get("day", store.today()), it)
        changed.append(it)
    store.set_meta("school-portal-hosts", json.dumps(sorted(portals - set(school_cfg(cfg).get("portal_hosts", [])
                                                                           if cfg else []))))
    return changed


# ---------------------------------------------------- degree / portal text --

_DEGREE_UNMET = re.compile(r"\b(not met|unmet|not satisfied|not complete|incomplete|still needed|remaining|"
                           r"missing|not started|needs? \d|\d+ (credits?|courses?|hours?) (needed|remaining|left))\b",
                           re.I)
_DEGREE_PLANNED = re.compile(r"\b(planned|in progress|registered|enrolled|tracking|next term|"
                             r"(spring|summer|fall|winter) \d{4})\b", re.I)
_COURSE = re.compile(r"\b[A-Z]{1,5}[- ]?[A-Z]?\d{3}[A-Z]?\b")
_PORTAL_TODO = re.compile(r"\b(holds?|to[- ]?dos?|tasks?|action (items?|required)|overdue|past due|due|"
                          r"incomplete|required|outstanding|balance)\b", re.I)
_PORTAL_NONE = re.compile(r"\b(no|0|zero)\s+(active\s+|open\s+|current\s+)?(holds?|tasks?|to[- ]?dos?|items?|"
                          r"action items?)\b|\bnothing (to do|due)\b|\ball (done|caught up)\b", re.I)


def _clean_lines(text: str) -> list[str]:
    out, seen = [], set()
    for ln in (text or "").splitlines():
        ln = re.sub(r"\s+", " ", ln).strip()
        if not (4 <= len(ln) <= 180) or ln.lower() in seen:
            continue
        seen.add(ln.lower())
        out.append(ln)
    return out


def extract_degree(text: str) -> dict:
    lines = _clean_lines(text)
    unmet = [ln for ln in lines if _DEGREE_UNMET.search(ln)][:10]
    planned = [ln for ln in lines if _COURSE.search(ln) and _DEGREE_PLANNED.search(ln) and ln not in unmet][:8]
    return {"unmet": unmet, "planned": planned}


def extract_portal(text: str) -> dict:
    lines = _clean_lines(text)
    none = [ln for ln in lines if _PORTAL_NONE.search(ln)]
    todo = [ln for ln in lines if _PORTAL_TODO.search(ln) and ln not in none
            and not re.fullmatch(r"(my )?(holds?|tasks?|to[- ]?dos?( list)?|due)", ln, re.I)][:10]
    return {"todo": todo, "none": none[:3]}


def _short_title(title: str, host: str) -> str:
    for part in re.split(r"\s+[|–—-]\s+", title or ""):
        part = part.strip()
        if 2 <= len(part) <= 24:
            return part
    return host


class ScreenWatcher:
    """Recorder listener: keeps the latest degree-planner / student-portal text, nothing else.
    Runs only when a check on one of those pages comes with fresh screen text, so it costs nothing
    the rest of the day."""

    def __init__(self, store, cfg):
        self.store, self.cfg = store, cfg
        self._portals_at = 0.0
        self._portals: list[str] = []

    def portals(self) -> list[str]:
        if time.time() - self._portals_at > 600:
            self._portals = list(school_cfg(self.cfg).get("portal_hosts", [])) + learned_portals(self.store)
            self._portals_at = time.time()
        return self._portals

    def ingest(self, snap) -> None:
        if not snap.ocr or snap.private or snap.away or not snap.url:
            return
        try:
            self.observe(snap.url, snap.title, snap.ocr, snap.ts)
        except Exception:  # noqa: BLE001 - never break the recorder
            log.exception("school screen watch failed")

    def observe(self, url: str, title: str, text: str, ts: float) -> None:
        host = domain_of(url)
        kind = place_kind(host, self.portals())
        if kind not in ("degree", "portal"):
            return
        # .edu pages that aren't a known portal only count when they look like a portal page
        found = extract_degree(text) if kind == "degree" else extract_portal(text)
        key = f"{SEEN_PREFIX}{kind}:{host}"
        note = self.store.get_note(key)
        known = kind == "degree" or note is not None or any(host == h or host.endswith("." + h)
                                                              for h in self.portals())
        if not known and not found.get("todo"):
            return
        note = note or {"host": host, "kind": kind, "pages": {}}
        page = urllib.parse.urlsplit(url)._replace(query="", fragment="").geturl()
        if note["pages"].get(page, {}).get("ts", 0) > ts:
            return  # already have a newer read of this page
        note["pages"][page] = {"title": (title or "")[:140], "ts": ts, **found}
        if len(note["pages"]) > 12:
            for old in sorted(note["pages"], key=lambda k: note["pages"][k]["ts"])[:-12]:
                del note["pages"][old]
        note["name"] = note.get("name") or _short_title(title, host)
        note["last"] = max(ts, note.get("last", 0))
        self.store.put_note(key, self.store.day_of(ts), note)


def backfill(store, cfg, days: int = 7) -> int:
    """One time (and again when new portal sites are learned): read the last week's recorded screen
    text from degree-planner / portal pages, so the first briefing isn't empty."""
    w = ScreenWatcher(store, cfg)
    sig = json.dumps(sorted(w.portals()))
    if store.get_meta("school-backfill") == sig:
        return 0
    n = 0
    for day in store.days()[:days]:
        for snap in store.snapshots(day):
            if snap.ocr and snap.url and not snap.private and place_kind(domain_of(snap.url), w.portals()) in (
                    "degree", "portal"):
                w.observe(snap.url, snap.title, snap.ocr, snap.ts)
                n += 1
    store.set_meta("school-backfill", sig)
    return n


def seen_sites(store, kind: str) -> list[dict]:
    return [n for n in store.notes_with_prefix(f"{SEEN_PREFIX}{kind}:").values() if isinstance(n, dict)]


def degree_section(store, cfg, now: float, max_age_days: int = 21) -> dict:
    name = school_cfg(cfg).get("degree_name") or "Stellic"
    sites = [s for s in seen_sites(store, "degree") if now - s.get("last", 0) < max_age_days * 86400]
    if not sites:
        return {"name": name, "seen": False, "unmet": [], "planned": [], "last": None,
                "message": f"{name} not seen in the last {max_age_days} days — open it once and OptiDay "
                           "will read it from your screen."}
    unmet, planned, last = [], [], 0.0
    for s in sites:
        last = max(last, s.get("last", 0))
        for p in sorted(s["pages"].values(), key=lambda p: -p["ts"]):
            for ln in p.get("unmet", []):
                if ln not in unmet:
                    unmet.append(ln)
            for ln in p.get("planned", []):
                if ln not in planned:
                    planned.append(ln)
    msg = "" if unmet else f"No {name} decision today"
    return {"name": name, "seen": True, "unmet": unmet[:10], "planned": planned[:8], "last": last, "message": msg}


def portal_section(store, cfg, now: float, max_age_days: int = 14) -> list[dict]:
    sc = school_cfg(cfg)
    out = []
    for s in seen_sites(store, "portal"):
        if now - s.get("last", 0) >= max_age_days * 86400:
            continue
        todo, none = [], False
        for p in sorted(s["pages"].values(), key=lambda p: -p["ts"]):
            none = none or bool(p.get("none"))
            for ln in p.get("todo", []):
                if ln not in todo:
                    todo.append(ln)
        name = sc.get("portal_name") or s.get("name") or s["host"]
        out.append({"name": name, "host": s["host"], "todo": todo[:10], "last": s["last"],
                    "message": "" if todo else f"No {name} tasks open."})
    out.sort(key=lambda x: -x["last"])
    if not out:
        hosts = list(sc.get("portal_hosts", [])) + learned_portals(store)
        name = sc.get("portal_name") or (hosts[0] if hosts else "student portal")
        out.append({"name": name, "host": hosts[0] if hosts else "", "todo": [], "last": None, "seen": False,
                    "message": f"{name} not seen in the last {max_age_days} days — open it once and OptiDay "
                               "will read it from your screen."})
    return out[:3]


# ----------------------------------------------------------------- canvas --

_COURSE_SUFFIX = re.compile(r"^(.*?)\s*\[([^\]]{1,80})\]\s*$")


def _key(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _kind_of(title: str, default: str) -> str:
    t = title.lower()
    if re.search(r"\b(final|midterm|exam|test)\b", t):
        return "exam"
    if "quiz" in t:
        return "quiz"
    if re.search(r"\b(reading|module|chapter)\b", t):
        return "reading"
    return default


def canvas_from_ics(text: str, start: dt.datetime, end: dt.datetime) -> list[dict]:
    """Assignments and events from a Canvas calendar feed. The feed can't tell whether you've
    already submitted something, so those items are marked `submitted=None` (unknown)."""
    raw = calendar_source.parse_ics(text, local=start.tzinfo, calendar="Canvas")
    out = []
    for ev in calendar_source.events_between(raw, start, end):
        m = _COURSE_SUFFIX.match(ev.title)
        title, course = (m.group(1), m.group(2)) if m else (ev.title, "")
        is_assignment = "assignment" in ev.uid.lower()
        out.append({"key": _key(title.lower(), course.lower(), round(ev.start / 60)), "title": title.strip(),
                    "course": course.strip(), "kind": _kind_of(title, "assignment" if is_assignment else "event"),
                    "due": ev.start, "end": ev.end if (not is_assignment and ev.end > ev.start) else None,
                    "all_day": ev.all_day, "weight": "", "points": None, "submitted": None, "source": "Canvas feed"})
    return out


def _http_json(url: str, token: str, timeout: float = 20) -> tuple[object, str]:
    from .net import urlopen
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                               "User-Agent": "OptiDay"})
    with urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(5_000_000).decode("utf-8", "replace"))
        link = r.headers.get("Link", "") or ""
    nxt = ""
    for part in link.split(","):
        if 'rel="next"' in part:
            nxt = part.split(";")[0].strip().strip("<>")
    return data, nxt


def _get_all(url: str, token: str, get=_http_json, pages: int = 4) -> list:
    out: list = []
    for _ in range(pages):
        data, nxt = get(url, token)
        if isinstance(data, list):
            out.extend(data)
        if not nxt:
            break
        url = nxt
    return out


def _parse_iso(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def canvas_from_api(base: str, token: str, start: dt.datetime, end: dt.datetime, get=_http_json) -> list[dict]:
    """Assignments (with submission status and grade weight) and course events, via the Canvas API."""
    base = base.rstrip("/")
    s_ts, e_ts = start.timestamp(), end.timestamp()
    out: list[dict] = []
    courses = [c for c in _get_all(f"{base}/api/v1/courses?enrollment_state=active&per_page=50", token, get)
               if isinstance(c, dict) and c.get("id") and not c.get("access_restricted_by_date")]
    for c in courses:
        cname = str(c.get("course_code") or c.get("name") or "")
        weights = {}
        if c.get("apply_assignment_group_weights"):
            for g in _get_all(f"{base}/api/v1/courses/{c['id']}/assignment_groups?per_page=50", token, get):
                if isinstance(g, dict) and g.get("group_weight"):
                    weights[g["id"]] = (float(g["group_weight"]), str(g.get("name", "")))
        asg = _get_all(f"{base}/api/v1/courses/{c['id']}/assignments?include[]=submission&order_by=due_at"
                       "&per_page=100", token, get)
        for a in asg:
            if not isinstance(a, dict):
                continue
            due = _parse_iso(a.get("due_at"))
            if due is None or not (s_ts <= due < e_ts):
                continue
            sub = a.get("submission") or {}
            submitted = bool(sub.get("submitted_at")) or sub.get("workflow_state") in (
                "submitted", "graded", "pending_review") or bool(sub.get("excused"))
            w = weights.get(a.get("assignment_group_id"))
            weight = f"{w[0]:g}% ({w[1]})" if w and w[1] else (f"{w[0]:g}%" if w else "")
            kind = "quiz" if a.get("is_quiz_assignment") or "online_quiz" in (a.get("submission_types") or []) \
                else _kind_of(str(a.get("name", "")), "assignment")
            out.append({"key": _key(str(a.get("name", "")).lower(), cname.lower(), round(due / 60)),
                        "title": str(a.get("name", "")), "course": cname, "kind": kind, "due": due, "end": None,
                        "all_day": False, "weight": weight, "points": a.get("points_possible"),
                        "submitted": submitted, "source": "Canvas"})
    if courses:
        q = urllib.parse.urlencode([("type", "event"), ("start_date", start.date().isoformat()),
                                    ("end_date", end.date().isoformat()), ("per_page", "100")]
                                   + [("context_codes[]", f"course_{c['id']}") for c in courses[:10]])
        names = {f"course_{c['id']}": str(c.get("course_code") or c.get("name") or "") for c in courses}
        for ev in _get_all(f"{base}/api/v1/calendar_events?{q}", token, get):
            if not isinstance(ev, dict):
                continue
            st, en = _parse_iso(ev.get("start_at")), _parse_iso(ev.get("end_at"))
            if st is None or not (s_ts <= st < e_ts):
                continue
            title = str(ev.get("title", ""))
            course = names.get(str(ev.get("context_code", "")), "")
            out.append({"key": _key(title.lower(), course.lower(), round(st / 60)), "title": title, "course": course,
                        "kind": _kind_of(title, "event"), "due": st, "end": en if en and en > st else None,
                        "all_day": bool(ev.get("all_day")), "weight": "", "points": None, "submitted": None,
                        "source": "Canvas"})
    return out


def manual_items(store) -> list[dict]:
    return [dict(v, source="added by you") for v in store.notes_with_prefix(ITEM_PREFIX).values()
            if isinstance(v, dict)]


def add_manual(store, title: str, due: float, end: float | None = None, course: str = "", weight: str = "") -> dict:
    item = {"key": _key("manual", title.lower(), course.lower(), round(due / 60)), "title": title.strip(),
            "course": course.strip(), "kind": _kind_of(title, "assignment"), "due": due, "end": end,
            "all_day": False, "weight": weight.strip(), "points": None, "submitted": None}
    store.put_note(ITEM_PREFIX + item["key"], store.day_of(due), item)
    return item


def set_done(store, key: str, done: bool = True) -> None:
    store.put_note(DONE_PREFIX + key, store.today(), {"done": bool(done), "at": time.time()})


def merge_items(*groups: list[dict]) -> list[dict]:
    """Same item from two sources (API and feed) -> keep the first (richer) one."""
    out, seen = [], {}
    for g in groups:
        for it in g:
            course = re.sub(r"\W+", "", (it.get("course") or "").lower())
            k = (re.sub(r"\W+", "", it["title"].lower()), round(it["due"] / 300), course)
            # a copy without a course (feed title with no [course], or added by you) matches any course
            k = next((kk for kk in seen if kk[:2] == k[:2] and (not course or not kk[2] or kk[2] == course)), k)
            if k in seen:
                cur = seen[k]
                for f in ("weight", "course", "end"):
                    if not cur.get(f) and it.get(f):
                        cur[f] = it[f]
                continue
            seen[k] = it
            out.append(it)
    return sorted(out, key=lambda x: x["due"])


def canvas_section(store, cfg, today: dt.date, tz, fetch_ics=None, api_get=_http_json, token: str | None = None,
                   force: bool = False) -> dict:
    sc = school_cfg(cfg)
    days = int(sc.get("days_ahead", 7))
    start = dt.datetime(today.year, today.month, today.day, tzinfo=tz)
    end = start + dt.timedelta(days=days + 1)
    day_end = (start + dt.timedelta(days=1)).timestamp()
    connected = bool(sc.get("canvas_ics_url") or (sc.get("canvas_url") and token))
    errors: list[str] = []
    cache_key = f"canvas:{today.isoformat()}"
    cached = store.get_note(cache_key)
    if cached and not force and time.time() - cached.get("fetched_at", 0) < 3 * 3600:
        fetched = cached.get("items", [])
        errors = cached.get("errors", [])
    else:
        api_items, feed_items = [], []
        if sc.get("canvas_url") and token:
            try:
                api_items = canvas_from_api(sc["canvas_url"], token, start, end, get=api_get)
            except Exception as e:  # noqa: BLE001
                errors.append(f"Canvas API: {_friendly(e)}")
        if sc.get("canvas_ics_url"):
            try:
                text = (fetch_ics or calendar_source.fetch_ics)(sc["canvas_ics_url"])
                feed_items = canvas_from_ics(text, start, end)
            except Exception as e:  # noqa: BLE001
                errors.append(f"Canvas feed: {_friendly(e)}")
        fetched = merge_items(api_items, feed_items)
        if errors and not fetched and cached:
            fetched = cached.get("items", [])   # offline: keep this morning's copy
        store.put_note(cache_key, today.isoformat(), {"items": fetched, "errors": errors, "fetched_at": time.time()})
    s_ts, e_ts = start.timestamp(), end.timestamp()
    items = merge_items(fetched, [m for m in manual_items(store) if s_ts <= m["due"] < e_ts])
    done = {k[len(DONE_PREFIX):] for k, v in store.notes_with_prefix(DONE_PREFIX).items()
            if isinstance(v, dict) and v.get("done")}
    shown = []
    for it in items:
        if it.get("submitted") or it["key"] in done:
            continue  # already handed in: not "due"
        shown.append(dict(it, today=it["due"] < day_end))
    return {"connected": connected or bool(manual_items(store)), "feed_connected": connected,
            "items": shown, "today": [i for i in shown if i["today"]],
            "upcoming": [i for i in shown if not i["today"]], "errors": errors, "days": days,
            "status_known": bool(sc.get("canvas_url") and token),
            "message": "" if connected else CANVAS_MISSING}


def _friendly(e: Exception) -> str:
    msg = str(e)
    if "401" in msg or "Unauthorized" in msg:
        return "Canvas rejected the access token. Make a new one and run: optiday connect-canvas"
    if "CERTIFICATE_VERIFY_FAILED" in msg:
        return "secure connection failed (certificates). Update OptiDay."
    return msg[:160]


# ------------------------------------------------------------ calendar day --

def _hhmm(s: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(s).split(":"))
        return h, m
    except ValueError:
        return default


def free_blocks(busy: list[tuple[float, float]], start: float, end: float, min_len: float = 15 * 60) -> list[dict]:
    spans = sorted((max(a, start), min(b, end)) for a, b in busy if b > start and a < end)
    out, cur = [], start
    for a, b in spans:
        if a - cur >= min_len:
            out.append({"start": cur, "end": a, "seconds": a - cur})
        cur = max(cur, b)
    if end - cur >= min_len:
        out.append({"start": cur, "end": end, "seconds": end - cur})
    return out


def propose_deep_work(blocks: list[dict], target: float, minutes: int = 90) -> dict | None:
    """At the target time (5pm) if that's free, otherwise in the longest free block."""
    need = minutes * 60
    for b in blocks:
        if b["start"] <= target and target + need <= b["end"]:
            return {"start": target, "end": target + need, "seconds": need, "at_target": True, "short": False}
    if not blocks:
        return None
    b = max(blocks, key=lambda x: x["seconds"])
    length = min(need, b["seconds"])
    return {"start": b["start"], "end": b["start"] + length, "seconds": length, "at_target": False,
            "short": length < need}


def day_section(events: list[dict] | None, cal_errors: list[str], canvas_today: list[dict], cfg, today: dt.date,
                tz, now: float) -> dict:
    sc = school_cfg(cfg)
    sh, sm = _hhmm(sc.get("day_start", "08:00"), (8, 0))
    eh, em = _hhmm(sc.get("day_end", "23:00"), (23, 0))
    base = dt.datetime(today.year, today.month, today.day, tzinfo=tz)
    d_start = (base + dt.timedelta(hours=sh, minutes=sm)).timestamp()
    d_end = (base + dt.timedelta(hours=eh, minutes=em)).timestamp()
    th, tm = _hhmm(sc.get("deep_work_at", "17:00"), (17, 0))
    target = (base + dt.timedelta(hours=th, minutes=tm)).timestamp()
    from_ts = max(d_start, (now // 300 + 1) * 300) if now > d_start else d_start
    connected = events is not None
    timed = [e for e in (events or []) if not e.get("all_day")]
    busy = [(e["start"], e["end"]) for e in timed]
    busy += [(i["due"], i["end"]) for i in canvas_today if i.get("end")]
    blocks = free_blocks(busy, from_ts, d_end)
    longest = max(blocks, key=lambda b: b["seconds"]) if blocks else None
    deep = propose_deep_work(blocks, target, int(sc.get("deep_work_minutes", 90)))
    first = min(timed, key=lambda e: e["start"]) if timed else None
    return {"date": today.isoformat(), "timezone": zone_name(tz), "connected": connected,
            "message": "" if connected else CAL_MISSING, "errors": cal_errors, "events": events or [],
            "first_meeting": first, "free": blocks, "longest": longest, "deep_work": deep}


# -------------------------------------------------------------------- email --

_BY_WHEN = re.compile(r"\b(?:by|before|due|no later than|until)\s+((?:today|tonight|tomorrow|eod|end of (?:the )?day|"
                      r"end of (?:the )?week|this week|next week|(?:this |next )?(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
                      r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.? \d{1,2}(?:st|nd|rd|th)?|"
                      r"\d{1,2}/\d{1,2}(?:/\d{2,4})?|noon|midnight|\d{1,2}(?::\d{2})?\s?(?:am|pm))"
                      r"(?:\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s?(?:am|pm))?)", re.I)


def by_when(text: str) -> str:
    m = _BY_WHEN.search(text or "")
    return m.group(1).strip() if m else ""


def email_section(replies: list[dict] | None, errors: list[str], sources: list[str]) -> dict:
    if replies is None:
        return {"connected": False, "message": MAIL_MISSING, "items": [], "errors": errors, "sources": []}
    items = []
    for r in replies:
        text = f"{r.get('subject', '')}\n{r.get('snippet', '')}"
        action = r.get("next_step") or ("Reply — they asked you something" if r.get("asks") else "Reply")
        items.append({"from": r.get("from_name") or r.get("from_addr", ""), "from_addr": r.get("from_addr", ""),
                      "subject": r.get("subject", ""), "received": r.get("ts"), "action": action,
                      "by_when": by_when(text), "account": r.get("account", "")})
    items.sort(key=lambda x: -(x["received"] or 0))
    return {"connected": True, "message": "", "items": items[:12], "errors": errors, "sources": sources}


# --------------------------------------------------------------- distraction --

def distraction_section(cfg, yesterday_report: dict | None) -> dict:
    live = cfg.get("live", {}) or {}
    budget = int(live.get("distraction_budget_minutes", 30) or 30)
    out = {"budget_min": budget, "yesterday_s": None, "biggest": "", "later": []}
    m = (yesterday_report or {}).get("metrics") or {}
    if m and not m.get("empty"):
        out["yesterday_s"] = m.get("distracting_s", 0)
        vids = [v for v in m.get("videos", []) if v.get("label") in ("waste", "unclear")]
        vids.sort(key=lambda v: -v.get("seconds", 0))
        if vids:
            b = vids[0]
            out["biggest"] = f"{fmt_dur(b['seconds'])} on “{b.get('title', 'a video')[:70]}”"
        out["later"] = [{"title": v.get("title", "")[:90], "channel": v.get("channel", ""), "url": v.get("url", ""),
                         "seconds": v.get("seconds", 0)} for v in vids[:5]]
    return out


# ----------------------------------------------------------------- assemble --

def build(*, cfg, today: dt.date, tz, now: float, calendar: dict | None, email: dict, canvas: dict,
          degree: dict, portals: list[dict], distraction: dict, replaced: list[dict] | None = None) -> dict:
    cal_events = calendar.get("events") if calendar is not None else None
    day = day_section(cal_events, (calendar or {}).get("errors", []), canvas.get("today", []), cfg, today, tz, now)
    return {"date": today.isoformat(), "generated_at": now, "timezone": zone_name(tz), "day": day,
            "canvas": canvas, "email": email, "degree": degree, "portals": portals, "distraction": distraction,
            "replaced": [{"id": r["id"], "title": r.get("title", "")} for r in (replaced or [])]}


def _t(ts: float, tz) -> str:
    return dt.datetime.fromtimestamp(ts, tz).strftime("%-I:%M %p").replace(":00 ", " ")


def _when(ts: float, tz, today: dt.date, all_day: bool = False) -> str:
    d = dt.datetime.fromtimestamp(ts, tz)
    day = "Today" if d.date() == today else ("Tomorrow" if d.date() == today + dt.timedelta(days=1)
                                              else d.strftime("%a %b %-d"))
    return day if all_day else f"{day}, {_t(ts, tz)}"


def item_line(it: dict, tz, today: dt.date) -> str:
    when = _when(it["due"], tz, today, it.get("all_day"))
    if it.get("end"):
        when += f"–{_t(it['end'], tz)}"
    bits = [f"**{it['course']}** — {it['title']}" if it.get("course") else f"**{it['title']}**",
            ("due " if it["kind"] not in ("event", "exam") else "") + when]
    extra = []
    if it.get("weight"):
        extra.append(it["weight"])
    if it.get("points"):
        extra.append(f"{it['points']:g} pts")
    if extra:
        bits.append(", ".join(extra))
    return " · ".join(bits)


def to_markdown(b: dict, tz=None) -> str:
    """The saved file and the "copy for ChatGPT/Claude" text: the five sections, in order, nothing else."""
    tz = tz or calendar_source.local_zone()
    today = dt.date.fromisoformat(b["date"])
    d = b["day"]
    L = [f"# School briefing — {today.strftime('%A, %B %-d, %Y')}", ""]
    L += ["## 1. Today at a glance", f"- Date: {today.strftime('%a %b %-d, %Y')} ({b['timezone']})"]
    if not d["connected"]:
        L.append(f"- {d['message']}")
    else:
        fm = d["first_meeting"]
        L.append(f"- First meeting: {_t(fm['start'], tz)} — {fm['title']}" if fm else "- First meeting: none today")
        for e in d["events"]:
            L.append(f"  - {'All day' if e.get('all_day') else _t(e['start'], tz) + '–' + _t(e['end'], tz)} · "
                     f"{e['title']}")
        if d["free"]:
            parts = []
            for f in d["free"]:
                s = f"{_t(f['start'], tz)}–{_t(f['end'], tz)} ({fmt_dur(f['seconds'])})"
                parts.append(f"**{s}** (longest)" if f is d["longest"] or f == d["longest"] else s)
            L.append("- Free: " + ", ".join(parts))
        else:
            L.append("- Free: no free block of 15+ minutes left today")
        for err in d["errors"]:
            L.append(f"- Calendar problem: {err}")
    dw = d["deep_work"]
    if dw:
        how = "at your usual time" if dw["at_target"] else "in your longest free block"
        note = " — check it's free, calendar not connected" if not d["connected"] else ""
        short = f" (only {fmt_dur(dw['seconds'])} free in one stretch)" if dw["short"] else ""
        L.append(f"- Deep-work block: **{_t(dw['start'], tz)}–{_t(dw['end'], tz)}** {how}{short}{note}")
    L.append("")
    c = b["canvas"]
    L.append(f"## 2. Due today / next {c['days']} days (Canvas)")
    if c["message"]:
        L.append(f"- {c['message']}")
    if c["feed_connected"] or c["items"]:
        L.append("- **Due today:**" + ("" if c["today"] else " nothing"))
        L += [f"  - {item_line(i, tz, today)}" for i in c["today"]]
        L.append(f"- **Next {c['days']} days:**" + ("" if c["upcoming"] else " nothing"))
        L += [f"  - {item_line(i, tz, today)}" for i in c["upcoming"]]
        if c["feed_connected"] and not c["status_known"]:
            L.append("- (The Canvas feed doesn't say what you've submitted. Tick items off on the School page, "
                     "or add a Canvas token: optiday connect-canvas)")
    for err in c["errors"]:
        L.append(f"- Canvas problem: {err}")
    L.append("")
    e = b["email"]
    L.append("## 3. Waiting on you (email)")
    if not e["connected"]:
        L.append(f"- {e['message']}")
    elif not e["items"]:
        L.append("- Nothing waiting on you.")
    for m in e["items"]:
        when = f", by {m['by_when']}" if m["by_when"] else ""
        got = _when(m["received"], tz, today) if m.get("received") else ""
        L.append(f"- **{m['from']}** — “{m['subject']}” (received {got}) → {m['action']}{when}")
    for err in e["errors"]:
        L.append(f"- Email problem: {err}")
    L.append("")
    g = b["degree"]
    L.append(f"## 4. {g['name']} / " + " / ".join(p["name"] for p in b["portals"]) + " decisions")
    if g["unmet"]:
        L.append(f"- {g['name']} (last seen {_when(g['last'], tz, today)}), still unmet:")
        L += [f"  - {x}" for x in g["unmet"]]
    else:
        L.append(f"- {g['message']}")
    if g["planned"]:
        L.append(f"- {g['name']}, tracked for next term:")
        L += [f"  - {x}" for x in g["planned"]]
    for p in b["portals"]:
        if p["todo"]:
            L.append(f"- {p['name']} (last seen {_when(p['last'], tz, today)}):")
            L += [f"  - {x}" for x in p["todo"]]
        else:
            L.append(f"- {p['message']}")
    L.append("")
    x = b["distraction"]
    L.append("## 5. Distraction plan")
    L.append(f"- Budget: {x['budget_min']}m of distracting time today. Save videos for later instead of "
             "watching them in the work window.")
    if x["yesterday_s"] is not None:
        L.append(f"- Yesterday: {fmt_dur(x['yesterday_s'])} distracting"
                 + (f"; biggest leak {x['biggest']}" if x["biggest"] else "") + ".")
    if x["later"]:
        L.append("- Saved for later (watch after your deep-work block):")
        L += [f"  - {v['title']}" + (f" — {v['channel']}" if v.get("channel") else "") for v in x["later"]]
    return "\n".join(L).rstrip() + "\n"


def save_markdown(text: str, path: str) -> Path:
    p = Path(os.path.expanduser(path))
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    return p


def headline(b: dict, tz=None) -> str:
    bits = []
    c = b["canvas"]
    if c["today"]:
        bits.append(f"{len(c['today'])} due today")
    if c["upcoming"]:
        bits.append(f"{len(c['upcoming'])} more this week")
    if b["email"]["items"]:
        bits.append(f"{len(b['email']['items'])} email{'s' if len(b['email']['items']) != 1 else ''} waiting")
    dw = b["day"]["deep_work"]
    if dw:
        tz = tz or calendar_source.local_zone()
        bits.append(f"deep work {_t(dw['start'], tz)}")
    s = ", ".join(bits) or "Nothing due"
    return s[0].upper() + s[1:] + "."
