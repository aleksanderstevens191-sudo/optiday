# School briefing

One briefing, once a day, with everything needed to ask questions and plan the day, instead of
hopping between ChatGPT/Claude, Canvas, a degree planner (Stellic), a student portal, Outlook,
email and calendar.

## When it runs

The first time you use your Mac each morning (after `[report] morning_brief_after`, 6am by
default) OptiDay builds the briefing, saves it to `~/.optiday/automation/school_briefing.md`
(readable only by you), sends a notification and opens the School page. You can open it any time
from **◉ → School briefing**, at `http://127.0.0.1:8765/school`, or with `optiday school`.
Set `[report] morning_brief = "notify"` for just the notification.

It's light on battery: Canvas is fetched at most every 3 hours, calendar every hour, email every
20 minutes, and only when the briefing is built or the page is open. Degree-planner and portal
text is kept only when OptiDay already read the screen on one of those pages.

## Sections, in order

1. **Today at a glance**: date, first meeting, every event, free blocks of 15+ minutes between
   `day_start` and `day_end` (the longest one highlighted) and a deep-work block of
   `deep_work_minutes` at `deep_work_at` (17:00) when free, otherwise in the longest free block.
   Canvas exams with a start and end time count as busy.
2. **Due today / next 7 days (Canvas)**: course, title, due date and time, grade weight and points
   when Canvas says. Items you submitted are left out (Canvas token), or hidden once you click
   **Handed in** (calendar feed only).
3. **Waiting on you (email)**: sender, subject, when it arrived, what to do and, when the email
   says so, by when. Only emails you haven't answered, from people (not newsletters or
   notifications). From your IMAP account and/or Mail app accounts.
4. **Stellic / portal decisions**: unmet requirements and courses tracked for next term from
   your degree planner, open tasks and holds from your student portal, word for word, with when
   you last saw them. "No Stellic decision today" / "No *portal* tasks open." when there's
   nothing.
5. **Distraction plan**: your `[live] distraction_budget_minutes`, yesterday's distracting time
   and biggest leak, and yesterday's low-value or unclear videos, saved for later.

Never invented: if a source isn't connected the section says so, e.g.
"Calendar not connected — run: optiday connect-calendar" or
"Email not connected — run: optiday connect-email".

## Setup

| Command | What it connects |
|---|---|
| `optiday connect-canvas` | Canvas calendar feed (Canvas → Calendar → Calendar Feed), and optionally an access token (Account → Settings → New Access Token) for submitted status and grade weights. The token is kept in the Keychain. |
| `optiday connect-calendar` | Any calendar's private iCal address (Google: Settings → your calendar → Secret address in iCal format) |
| `optiday connect-email` | Gmail/iCloud/Fastmail over read-only IMAP with an app password |
| `optiday connect-mail-app` | Accounts in the Mail app, e.g. a school Microsoft 365 / Outlook account |
| `optiday school add "Title" --due "YYYY-MM-DD HH:MM" [--end HH:MM] [--course X] [--weight 25%]` | Something Canvas doesn't list |
| `optiday school done <n>` | Mark item *n* as handed in |

Degree-planner pages are recognized by "stellic" in the address. Student-portal pages are any
`.edu` page that shows tasks or holds, any host in `[school] portal_hosts`, and any site that
appeared in a "ChatGPT/Claude ↔ site" agent suggestion. Those suggestions are marked
**Replaced by School briefing** instead of waiting for your OK.

## Examples

Questions the briefing is meant to answer without opening the other sites first (paste it with
**Copy briefing for ChatGPT / Claude**):

* YouTube summary for a class
* A paper deadline coming up
* Which dining hall is open
* How to make my homework better

## Checks that it works

- Canvas due dates match Canvas on the same day.
- Meetings match the connected calendar, with none invented.
- Only emails actually waiting on you are listed.
- You can answer a school question from the briefing alone.
- Morning app switches drop compared with before.
- The proposed deep-work block is longer than your longest focus block so far.
