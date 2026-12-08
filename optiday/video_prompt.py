"""v0.6: "Is this productive?" when you open a YouTube video OptiDay doesn't trust.

The recorder already looks at the front window, so this costs nothing extra: it hooks onto
the recorder's listeners and only does work when the YouTube video in front of you changes.

* Learning (your call, your channel call, the local AI, or the title rules): nothing happens.
* Waste or "not sure", and you haven't answered for this video or its channel yet:
  a small macOS pop-up asks "Is this productive?". Yes = Learning, No = Waste. Your answer is
  saved exactly like a tap on the Live view, for the video and its channel, so you're asked once.
* A video from a channel you already called a waste: a quiet notification (once per video per day).
* Ignored pop-ups close by themselves; that video isn't asked about again until tomorrow.

The pop-up runs on its own thread, so recording never waits for you. Nothing leaves this Mac.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import threading

from . import rules, videos

log = logging.getLogger("optiday.video_prompt")

YES, NO = "Yes", "No"
HANDLED = "video-prompted:"   # note per day: videos already asked or reminded about (survives restarts)

_DIALOG = """on run argv
  set msg to item 1 of argv
  set secs to (item 2 of argv) as integer
  set target to item 3 of argv
  if target is "" then
    set r to display dialog msg with title "OptiDay" buttons {"No", "Yes"} default button "Yes" with icon caution giving up after secs
  else
    tell application target
      activate
      set r to display dialog msg with title "OptiDay" buttons {"No", "Yes"} default button "Yes" with icon caution giving up after secs
    end tell
  end if
  if gave up of r then return ""
  return button returned of r
end run"""


def ask_dialog(message: str, timeout: int, app: str = "") -> str | None:
    """Show the pop-up. Returns "Yes", "No", or None (ignored, closed, or not on a Mac).

    It's shown by the browser you're watching in (OptiDay already has permission to talk to it,
    which is how it reads the tab's address), so it appears right on top of the video. If that
    doesn't work it falls back to a plain pop-up."""
    if sys.platform != "darwin":
        log.info("would ask: %s", message.replace("\n", " "))
        return None
    for target in ([app, ""] if app else [""]):
        try:
            p = subprocess.run(["osascript", "-e", _DIALOG, message, str(int(timeout)), target],
                               capture_output=True, text=True, timeout=timeout + 15)
        except (OSError, subprocess.TimeoutExpired):
            log.exception("pop-up failed")
            continue
        if p.returncode == 0:
            out = p.stdout.strip()
            return out if out in (YES, NO) else None
        if "-128" in p.stderr:   # closed with Esc / Cancel
            return None
        log.warning("pop-up via %r failed: %s", target or "osascript", p.stderr.strip()[:200])
    return None


def question(video: dict, verdict: dict) -> str:
    title = video.get("title") or "this video"
    if len(title) > 90:
        title = title[:88] + "…"
    lines = ["Is this productive?", "", f"“{title}”"]
    if verdict.get("channel"):
        lines.append(f"by {verdict['channel']}")
    lines.append("")
    if verdict.get("label") == videos.WASTE:
        lines.append(f"OptiDay thinks it's a waste of time ({verdict.get('reason', '').rstrip('.')}).")
    else:
        lines.append("OptiDay can't tell if this is learning or a waste of time.")
    lines.append("Yes = Learning, No = Waste. You'll only be asked once.")
    return "\n".join(lines)


class VideoPrompter:
    """A recorder listener. `label(vid, label)` saves your answer (the live view's label_video,
    so the live page updates at once); `ask(message, timeout, app)` shows the pop-up."""

    def __init__(self, cfg, store, judge: videos.VideoJudge | None = None, label=None, ask=ask_dialog,
                 notify=None, background: bool = True):
        self.cfg = cfg
        self.store = store
        self.judge = judge or videos.VideoJudge(store, cfg)
        self._label = label or (lambda vid, lab: self.judge.label(vid, lab))
        self.ask = ask
        self.notify = notify
        self.background = background
        self._last_vid: str | None = None
        self._day = ""
        self._seen: set[str] = set()      # videos already handled today (asked, reminded or fine)
        self._busy = threading.Lock()     # one pop-up at a time
        self.answers: list[tuple[str, str | None]] = []

    @property
    def settings(self) -> dict:
        return self.cfg.get("youtube") or {}

    def ingest(self, snap) -> None:
        s = self.settings
        if not s.get("ask_if_productive", True) and not s.get("remind_known_waste", True):
            return
        if snap.private or snap.away or not snap.url and not snap.title:
            self._last_vid = None
            return
        v = rules.youtube_video(snap.url, snap.title, snap.app)
        if not v:
            self._last_vid = None
            return
        if v["id"] == self._last_vid:      # same video as last look: nothing to do (the cheap path)
            return
        self._last_vid = v["id"]
        day = self.store.day_of(snap.ts)
        if day != self._day:
            self._day, self._seen = day, self._load_handled(day)
        if v["id"] in self._seen:
            return
        if v["kind"] == "short" and not s.get("ask_on_shorts", False):
            return
        channel = rules.channel_from_screen(snap.ocr) if snap.ocr else ""
        self.judge.remember(v, day, channel)
        verdict = self.judge.judge(v, channel)
        lab, src = verdict["label"], verdict["source"]
        if lab == videos.LEARN:
            self._seen.add(v["id"])
            return
        if src in ("you", "channel"):
            # You already answered for this video or channel: never ask again.
            if lab == videos.WASTE and s.get("remind_known_waste", True) and self.notify:
                why = (f"You said {verdict['channel']} is a waste of time." if src == "channel"
                       else "You said this video is a waste of time.")
                if self._mark_handled(v["id"]):
                    self.notify("YouTube: not productive", f"{why} Still want to watch “{v['title'][:60]}”?")
            return
        if not s.get("ask_if_productive", True):
            return
        if not self._busy.acquire(blocking=False):
            self._last_vid = None    # a pop-up is already open: look at this video again next time
            return
        self._mark_handled(v["id"])
        args = (v, verdict, snap.app if rules.is_browser(snap.app, snap.bundle_id) else "")
        if self.background:
            threading.Thread(target=self._ask, args=args, name="video-prompt", daemon=True).start()
        else:
            self._ask(*args)

    def _load_handled(self, day: str) -> set[str]:
        try:
            return set(self.store.get_note(HANDLED + day) or [])
        except Exception:  # noqa: BLE001
            log.exception("couldn't load today's asked videos")
            return set()

    def _mark_handled(self, vid: str) -> bool:
        """Remember (across restarts) that this video was asked or reminded about today."""
        if vid in self._seen:
            return False
        self._seen.add(vid)
        try:
            self.store.put_note(HANDLED + self._day, self._day, sorted(self._seen))
        except Exception:  # noqa: BLE001
            log.exception("couldn't save today's asked videos")
        return True

    def _ask(self, video: dict, verdict: dict, app: str) -> None:
        try:
            timeout = int(self.settings.get("dialog_timeout_seconds", 60) or 60)
            answer = self.ask(question(video, verdict), timeout, app)
            self.answers.append((video["id"], answer))
            if answer in (YES, NO):
                self._label(video["id"], videos.LEARN if answer == YES else videos.WASTE)
                log.info("you said %s for a YouTube video", answer)
        except Exception:  # noqa: BLE001 - a pop-up problem must never touch recording
            log.exception("couldn't ask about a video")
        finally:
            self._busy.release()
