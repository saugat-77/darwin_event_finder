# Darwin Event Finder 🎶📅

An AI agent that reads Darwin's event listings every week, picks out the events I'd
actually enjoy, and adds them to my Google Calendar with a reminder. No manual searching.

> **The problem:** Darwin has great events, but they're spread across several websites
> and I kept finding out about them after they'd happened. Instead of checking three
> sites every week, I built an agent that does it for me.

---

## How it works

```mermaid
flowchart LR
    A[3 event websites] -->|Jina Reader<br/>page → text| B[Gemini]
    B -->|structured JSON<br/>events + relevance| C[Filter]
    C -->|relevant, upcoming,<br/>not seen before| D[Google Calendar]
    D --> E[seen_events.json]
    F[GitHub Actions<br/>every Wednesday 8am] -.runs.-> A
```

1. **Fetch:** Downloads three Darwin event listing pages through
   [Jina Reader](https://jina.ai/reader/), which converts any web page into clean text an LLM can read.
2. **Understand:** Sends each page to **Google Gemini** with my interests. Gemini returns
   structured JSON (validated with Pydantic) listing every event's title, dates, times, venue
   and link, plus whether the event is a real dated event and whether it matches my interests.
3. **Filter:** Drops anything without a date, generic listings (ads, opening hours,
   daily tours), events that don't match, and events that have already finished.
4. **Deduplicate:** Skips events it has added before, using three checks (see below).
5. **Act:** Creates a Google Calendar event with the description, the event link,
   a reminder one day before, and "free" status so it doesn't block my calendar.
6. **Remember:** Records what it added in `seen_events.json`. GitHub Actions commits that
   file back to the repo so the memory persists between runs.

**Sources:**
[City of Darwin – What's On](https://www.darwin.nt.gov.au/community/things-to-do/whats-on) ·
[NorthernTerritory.com – Darwin events](https://northernterritory.com/darwin-and-surrounds/events) ·
[Visit Top End – Events](https://www.visittopend.com.au/events)

---

## Tech stack

| Area | Tools |
|---|---|
| Language | Python 3.12 |
| AI / LLM | Google Gemini API (`google-genai`) with structured JSON output |
| Data validation | Pydantic v2 |
| Web scraping | Jina Reader + `requests` |
| Calendar | Google Calendar API v3, service account authentication |
| Automation | GitHub Actions (cron schedule + manual trigger) |
| Config | Environment variables / `.env` (`python-dotenv`) |

---

## Engineering highlights

- **Model fallback chain:** If Gemini returns *503 high demand* or *429 rate limit*, the agent
  retries and then moves on to the next model in a list. If a model has been retired (404), it's
  skipped for the rest of the run. If every listed model fails, the agent asks the API
  which Flash models exist right now and tries the newest one.
- **Three layers of duplicate protection:**
  1. `seen_events.json` (local memory)
  2. A deterministic SHA-256 **fingerprint** (title + start + venue), used as the calendar event ID,
     so the same event can't be inserted twice even if the memory file is lost
  3. A calendar lookup for an event with the same title on the same day (catches the same event
     listed on two different sites)
- **Timezone-correct:** All dates are handled in `Australia/Darwin` (ACST, UTC+9:30),
  including events that finish after midnight and all-day / multi-day events.
- **Crash-safe state:** `seen_events.json` is written atomically after each successful insert,
  and a corrupted file is backed up rather than crashing the run.
- **Strict relevance:** The prompt tells Gemini to match interests by *meaning*, not
  keywords, and never to invent missing details.
- **Safe operations:** Secrets never live in the repo, and a `PAUSED` switch stops all
  activity without a code change (see [HOW_TO_STOP.md](HOW_TO_STOP.md)).

---

## Configuration (environment variables)

All settings are read from environment variables:

- **GitHub Actions:** repo **Settings → Secrets and variables → Actions**
- **Locally:** a `.env` file in the project folder (git-ignored, never committed)

### Required (store these as **Secrets**)

| Name | What it is | Where to get it |
|---|---|---|
| `GEMINI_API_KEY` | API key for Google Gemini | [Google AI Studio](https://aistudio.google.com/apikey) → *Create API key* |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | The **full contents** of a Google Cloud service account JSON key | Google Cloud Console → enable **Google Calendar API** → IAM & Admin → Service Accounts → *Keys → Add key → JSON* |
| `GOOGLE_CALENDAR_ID` | The calendar events are added to | Google Calendar → calendar *Settings → Integrate calendar → Calendar ID* |

> ⚠️ Share the target calendar with the service account's `client_email` (found in the JSON)
> and give it **"Make changes to events"** permission. Otherwise the agent can't write to it.

### Optional

| Name | Default | Where | Purpose |
|---|---|---|---|
| `PAUSED` | *(not set = running)* | **Variable** | `true` stops every run immediately, with no fetching and no calendar changes, until set back to `false` |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Variable / `.env` | Preferred Gemini model, tried first |
| `GEMINI_FALLBACK_MODELS` | `gemini-3.8-flash, 3.7-flash, 3.6-flash, 3.5-flash, 3.5-flash-lite` | Variable / `.env` | Comma-separated fallback order |
| `LOG_LEVEL` | `INFO` | Variable / `.env` | Set to `DEBUG` for more detailed logs |

> **Secrets vs Variables on GitHub:** secrets are encrypted and hidden, so use them for keys.
> Variables are plain values, which suits switches like `PAUSED`.
> The workflow currently passes `PAUSED` through to the agent; to use the other optional settings
> on GitHub, add them to the `env:` block in `.github/workflows/run_agent.yml`.

### Example `.env`

```dotenv
GEMINI_API_KEY=your-gemini-key
# Multi-line JSON must be wrapped in single quotes
GOOGLE_SERVICE_ACCOUNT_JSON='{
  "type": "service_account",
  "project_id": "...",
  "private_key": "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n",
  "client_email": "...@....iam.gserviceaccount.com",
  ...
}'
GOOGLE_CALENDAR_ID=you@gmail.com
PAUSED=false
```

---

## Running it

### Locally

```bash
git clone https://github.com/saugat-77/darwin_event_finder.git
cd darwin_event_finder
pip install -r requirements.txt
# create .env as shown above
python3 agent.py
```

> Matching events are added to the calendar straight away.

### Automatically (GitHub Actions)

The workflow in [`.github/workflows/run_agent.yml`](.github/workflows/run_agent.yml):

- runs **every Wednesday at 8:00 am Darwin time** (`30 22 * * 2` UTC)
- can be started manually: **Actions → Darwin Event Finder → Run workflow**
- commits the updated `seen_events.json` back to the repo after each run

### Example output

Each run ends with a summary like this (the numbers are illustrative and vary from run to run):

```
Sources fetched: 3 | failed: 0 | Gemini failures: 0
Events discovered: 118
Events extracted (valid title + date): 96
Events matched (relevant + upcoming): 44
Events skipped: 74 {'not_relevant': 41, 'generic_listing': 18, 'expired': 9, ...}
Events added to Google Calendar: 41
```

---

## Customising

| Want to change… | Edit |
|---|---|
| What counts as "interesting" | `MY_INTERESTS` at the top of [`agent.py`](agent.py) (plain English, sent to Gemini) |
| Which websites are checked | `SOURCES` in `agent.py` |
| Reminder time | `REMINDER_MINUTES` (default 1440 = 1 day) |
| Default event length when no end time is given | `DEFAULT_DURATION` (default 2 hours) |
| Schedule | `cron:` line in the workflow file |

---

## Pausing or stopping

See **[HOW_TO_STOP.md](HOW_TO_STOP.md)** for pausing with `PAUSED=true`, disabling the
schedule, removing added events, and fully shutting the project down.

---

## Project structure

```
├── agent.py                     # the agent: fetch → Gemini → filter → dedupe → calendar
├── requirements.txt
├── seen_events.json             # memory of events already added (updated by the workflow)
├── HOW_TO_STOP.md               # pause / disable / shutdown guide
└── .github/workflows/
    └── run_agent.yml            # weekly schedule
```

---

## What's next

- **Ask before adding:** a weekly email with one-click *"Add to Google Calendar"* buttons,
  so I decide which events go in
