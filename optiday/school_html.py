"""The School page (/school): the morning briefing, in the same order as the saved Markdown."""
from __future__ import annotations

import datetime as dt

from . import school
from .report_html import _e, _page
from .rules import fmt_dur

_JS = """
document.querySelectorAll('button.sch-done').forEach(b=>b.addEventListener('click',async()=>{
  b.disabled=true;
  const r=await fetch('/api/school/done',{method:'POST',headers:{'Content-Type':'application/json','X-OptiDay':'1'},
    body:JSON.stringify({key:b.dataset.key,done:true})});
  if(r.ok){b.closest('li').remove()}else{b.disabled=false;alert('Could not save')}
}));
"""

_CSS = """<style>
.sch-grid{display:grid;grid-template-columns:1.25fr 1fr;gap:14px}.sch-grid .card{margin:0 0 14px}
.slot{display:inline-block;font-variant-numeric:tabular-nums;padding:2px 8px;border-radius:8px;background:var(--pill-mid);
margin:0 6px 6px 0;font-size:13px}.slot.best{background:var(--pill-good);font-weight:600}
.deep{margin-top:8px;padding:10px 12px;border-radius:10px;background:var(--pill-good)}
.miss{padding:10px 12px;border-radius:10px;background:var(--pill-mid)}
.due-today{border-left:3px solid var(--bad);padding-left:10px}.course{font-weight:600}
.sch-done{font:inherit;font-size:12px;border:1px solid var(--line);background:var(--card);color:var(--fg);
border-radius:8px;padding:1px 8px;cursor:pointer;margin-left:auto;white-space:nowrap}
.src{font-size:12px;color:var(--muted)}.sch-grid ul.plain li .t{flex-shrink:0}
@media (max-width:760px){.sch-grid{grid-template-columns:1fr}}
</style>"""


def _t(ts, tz) -> str:
    return school._t(ts, tz)


def _items(items: list[dict], tz, today, interactive: bool, empty: str) -> str:
    if not items:
        return f'<p class="muted">{_e(empty)}</p>'
    rows = []
    for it in items:
        when = school._when(it["due"], tz, today, it.get("all_day"))
        if it.get("end"):
            when += "–" + _t(it["end"], tz)
        extra = []
        if it.get("weight"):
            extra.append(it["weight"])
        if it.get("points"):
            extra.append(f"{it['points']:g} pts")
        tag = f'<span class="tag">{_e(it["kind"])}</span>'
        done = (f'<button class="sch-done" data-key="{_e(it["key"])}" title="Hide it from the briefing">'
                'Handed in</button>') if interactive and it["kind"] not in ("event", "exam") else ""
        rows.append(f'<li><span class="t">{_e(when)}</span><span>{tag} '
                    + (f'<span class="course">{_e(it["course"])}</span> · ' if it.get("course") else "")
                    + f'{_e(it["title"])}'
                    + (f' <span class="muted">· {_e(", ".join(extra))}</span>' if extra else "")
                    + f'</span>{done}</li>')
    return '<ul class="plain">' + "".join(rows) + "</ul>"


def render_school(b: dict, tz, nav: str = "", interactive: bool = True) -> str:
    today = dt.date.fromisoformat(b["date"])
    d, c, em, g, x = b["day"], b["canvas"], b["email"], b["degree"], b["distraction"]

    # 1. today at a glance
    if d["connected"]:
        fm = d["first_meeting"]
        glance = [f'<p>First meeting: <b>{_e(_t(fm["start"], tz))}</b> · {_e(fm["title"])}</p>' if fm
                  else '<p>No meetings today.</p>']
        if d["events"]:
            glance.append('<ul class="plain">' + "".join(
                f'<li><span class="t">{"All day" if e.get("all_day") else _e(_t(e["start"], tz) + "–" + _t(e["end"], tz))}'
                f'</span><span>{_e(e["title"])}</span></li>' for e in d["events"]) + "</ul>")
        slots = "".join(f'<span class="slot{" best" if f == d["longest"] else ""}">{_e(_t(f["start"], tz))}–'
                        f'{_e(_t(f["end"], tz))} · {_e(fmt_dur(f["seconds"]))}</span>' for f in d["free"])
        glance.append(f'<h3>Free time</h3><div>{slots or "<span class=muted>No free block of 15+ minutes left today.</span>"}</div>')
        for err in d["errors"]:
            glance.append(f'<p class="warn small">Calendar problem: {_e(err)}</p>')
    else:
        glance = [f'<p class="miss">{_e(d["message"])}</p>']
    dw = d["deep_work"]
    if dw:
        how = "at your usual time" if dw["at_target"] else "in your longest free block"
        warn = " Calendar isn't connected, so check it's free." if not d["connected"] else ""
        short = f" Only {fmt_dur(dw['seconds'])} free in one stretch." if dw["short"] else ""
        glance.append(f'<div class="deep">Deep work: <b>{_e(_t(dw["start"], tz))}–{_e(_t(dw["end"], tz))}</b> '
                      f'{_e(how)}.{_e(short)}{_e(warn)} Phone away, one tab.</div>')

    # 2. canvas
    canvas = []
    if c["message"]:
        canvas.append(f'<p class="miss">{_e(c["message"])}</p>')
    if c["feed_connected"] or c["items"]:
        canvas.append('<h3>Due today</h3><div class="due-today">'
                      + _items(c["today"], tz, today, interactive, "Nothing due today.") + "</div>")
        canvas.append(f'<h3>Next {c["days"]} days</h3>' + _items(c["upcoming"], tz, today, interactive, "Nothing else."))
        if c["feed_connected"] and not c["status_known"]:
            canvas.append('<p class="src">The Canvas feed doesn\'t say what you\'ve submitted: click “Handed in” to '
                          'hide an item, or add a Canvas token with <code>optiday connect-canvas</code>.</p>')
    for err in c["errors"]:
        canvas.append(f'<p class="warn small">{_e(err)}</p>')

    # 3. email
    if not em["connected"]:
        mail = f'<p class="miss">{_e(em["message"])}</p>'
    elif not em["items"]:
        mail = '<p class="muted">Nothing waiting on you.</p>'
    else:
        mail = '<ul class="plain">' + "".join(
            f'<li><span class="t">{_e(school._when(m["received"], tz, today)) if m.get("received") else ""}</span>'
            f'<span><b>{_e(m["from"])}</b> · “{_e(m["subject"])}”<br><span class="muted small">{_e(m["action"])}'
            + (f' · by <b>{_e(m["by_when"])}</b>' if m["by_when"] else "") + '</span></span></li>'
            for m in em["items"]) + "</ul>"
    mail += "".join(f'<p class="warn small">{_e(err)}</p>' for err in em["errors"])
    if em.get("sources"):
        mail += f'<p class="src">From: {_e(", ".join(em["sources"]))}</p>'

    # 4. degree / portal
    dec = []
    if g["unmet"]:
        dec.append(f'<p><b>{_e(g["name"])}</b>, still unmet <span class="src">(seen {_e(school._when(g["last"], tz, today))})'
                   '</span></p><ul class="dots">' + "".join(f"<li>{_e(u)}</li>" for u in g["unmet"]) + "</ul>")
    else:
        dec.append(f'<p>{_e(g["message"])}</p>')
    if g["planned"]:
        dec.append(f'<p class="small muted">Tracked for next term:</p><ul class="dots small">'
                   + "".join(f"<li>{_e(u)}</li>" for u in g["planned"]) + "</ul>")
    for p in b["portals"]:
        if p["todo"]:
            dec.append(f'<p><b>{_e(p["name"])}</b> <span class="src">(seen {_e(school._when(p["last"], tz, today))})'
                       '</span></p><ul class="dots">' + "".join(f"<li>{_e(u)}</li>" for u in p["todo"]) + "</ul>")
        else:
            dec.append(f'<p>{_e(p["message"])}</p>')

    # 5. distraction plan
    dis = [f'<p>Budget: <b>{x["budget_min"]}m</b> of distracting time today. Save videos for later instead of '
           'watching them in the work window.</p>']
    if x["yesterday_s"] is not None:
        dis.append(f'<p class="muted small">Yesterday: {_e(fmt_dur(x["yesterday_s"]))} distracting'
                   + (f'; biggest leak {_e(x["biggest"])}' if x["biggest"] else "") + ".</p>")
    if x["later"]:
        dis.append('<h3>Saved for later</h3><ul class="plain">' + "".join(
            f'<li><span>{_e(v["title"])}' + (f' <span class="muted">· {_e(v["channel"])}</span>' if v.get("channel") else "")
            + "</span></li>" for v in x["later"]) + "</ul>")

    portal_names = " / ".join(p["name"] for p in b["portals"])
    copy = ""
    if interactive:
        copy = ('<div class="draft" style="margin-top:8px"><textarea hidden>' + _e(b.get("markdown", "")) +
                '</textarea><button class="copy" type="button">Copy briefing for ChatGPT / Claude</button></div>')
    replaced = ""
    if b.get("replaced"):
        replaced = (f'<p class="src">Replaced {len(b["replaced"])} pending agent handoff'
                    f'{"s" if len(b["replaced"]) != 1 else ""}: ' + _e("; ".join(r["title"] for r in b["replaced"])) + "</p>")
    body = f"""{_CSS}
<header class="hero">
  <div class="brand">OptiDay · School briefing</div>
  <h1>{_e(today.strftime("%A, %B %-d"))}</h1>
  <p class="brief">{_e(school.headline(b, tz))}</p>
  <p class="src">Times in {_e(b["timezone"])} · prepared {_e(_t(b["generated_at"], tz))} on this Mac
  · <a href="/school?refresh=1">Refresh</a></p>{copy}{replaced}
</header>
<div class="sch-grid">
<div>
<section class="card"><h2>1 · Today at a glance</h2>{"".join(glance)}</section>
<section class="card"><h2>2 · Due today / next {c["days"]} days (Canvas)</h2>{"".join(canvas)}</section>
</div>
<div>
<section class="card"><h2>3 · Waiting on you</h2>{mail}</section>
<section class="card"><h2>4 · {_e(g["name"])} / {_e(portal_names)}</h2>{"".join(dec)}</section>
<section class="card"><h2>5 · Distraction plan</h2>{"".join(dis)}</section>
</div>
</div>
<footer class="muted small">Pulled straight from your calendar, inbox, Canvas and the pages you visited. Nothing is
made up, and the briefing is kept only on this Mac.</footer>
"""
    html = _page("School briefing", body, nav, interactive, b["date"])
    if interactive:
        html = html.replace("</body>", f"<script>{_JS}</script></body>")
    return html
