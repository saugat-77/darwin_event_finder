MY_INTERESTS = """
- Live music and concerts (jazz, blues, rock, local bands, orchestral)
- Food festivals, night markets and food/drink tastings
- Outdoor cinema and film screenings
- Aboriginal and Torres Strait Islander art, culture and exhibitions
- Arts festivals, theatre and comedy
- Science, technology, arts and nature talks or workshops
- Major community festivals and celebrations
- Sporting events (marathons,soccer, cricket)
"""

"""
Darwin Event Finder
-------------------
Scrapes Darwin event listings (via Jina Reader), uses Gemini to extract and
filter events against MY_INTERESTS, and adds new matches to Google Calendar.

Environment variables:
    GEMINI_API_KEY               Gemini API key (required)
    GOOGLE_SERVICE_ACCOUNT_JSON  Full service account JSON (required)
    GOOGLE_CALENDAR_ID           Destination calendar ID (required)
    GEMINI_MODEL                 Optional preferred model, tried first
    GEMINI_FALLBACK_MODELS       Optional comma-separated fallback list
                                 (default: DEFAULT_GEMINI_MODELS below)
    LOG_LEVEL                    Optional logging level (default INFO)
    PAUSED                       Optional; "true" makes every run exit immediately
                                 without doing anything until set back to "false"
"""

import hashlib
import json
import logging
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Optional, Union
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from pydantic import BaseModel, Field, ValidationError

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().with_name(".env"))
except ImportError:
    pass  # python-dotenv not installed; rely on real environment variables

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

SOURCES = [
    "https://www.darwin.nt.gov.au/community/things-to-do/whats-on",
    "https://northernterritory.com/darwin-and-surrounds/events",
    "https://www.visittopend.com.au/events",
]

DARWIN_TZ = ZoneInfo("Australia/Darwin")
CALENDAR_TIMEZONE = "Australia/Darwin"
# Tried in this order. If a model is overloaded (503), rate limited (429) or retired (404),
# the next one is used. If all fail, the API is asked which Flash models exist right now.
DEFAULT_GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
]
ATTEMPTS_PER_MODEL = 2


def gemini_model_chain() -> list[str]:
    primary = os.getenv("GEMINI_MODEL", "").strip()
    fallbacks_env = os.getenv("GEMINI_FALLBACK_MODELS", "").strip()
    fallbacks = [m.strip() for m in fallbacks_env.split(",")] if fallbacks_env else DEFAULT_GEMINI_MODELS
    chain = []
    for m in [primary, *fallbacks]:
        if m and m not in chain:
            chain.append(m)
    return chain
CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar.events"]

SEEN_EVENTS_FILE = Path(__file__).resolve().with_name("seen_events.json")
DEFAULT_DURATION = timedelta(hours=2)
REMINDER_MINUTES = 1440

JINA_PREFIX = "https://r.jina.ai/"
HTTP_TIMEOUT = 90
MAX_PAGE_CHARS = 120_000
MAX_RETRIES = 3

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s %(message)s",
)
log = logging.getLogger("darwin-event-finder")


# --------------------------------------------------------------------------- #
# Gemini structured output schema
# --------------------------------------------------------------------------- #

class ExtractedEvent(BaseModel):
    title: str = Field(description="Event name exactly as listed.")
    start_date: Optional[str] = Field(description="First date, YYYY-MM-DD, or null if unknown.")
    start_time: Optional[str] = Field(description="Start time, 24-hour HH:MM, or null if not stated.")
    end_date: Optional[str] = Field(description="Last date for multi-day events, YYYY-MM-DD, or null.")
    end_time: Optional[str] = Field(description="End time, 24-hour HH:MM, or null if not stated.")
    venue: Optional[str] = Field(description="Venue or location, or null.")
    description: Optional[str] = Field(description="One or two plain sentences, max 300 characters.")
    event_url: Optional[str] = Field(description="Link to the event's own detail page, or null.")
    is_generic_listing: bool = Field(
        description="True for business ads, opening hours, permanent attractions, daily tours "
        "or listings without a specific dated occurrence."
    )
    is_relevant: bool = Field(description="True only if the event genuinely matches the user's interests.")
    relevance_reason: str = Field(description="Short reason for the relevance decision.")


class ExtractionResult(BaseModel):
    events: list[ExtractedEvent]


SYSTEM_PROMPT = (
    "You extract structured event data from scraped web pages listing events in Darwin, "
    "Northern Territory, Australia, and judge each event's relevance to a user's interests. "
    "Never invent details: use null for anything not stated on the page."
)

PROMPT_TEMPLATE = """Today in Darwin is {today_long} ({today_iso}). All times are Darwin local time \
(ACST, UTC+09:30) unless the page clearly states otherwise.

USER INTERESTS:
{interests}

INSTRUCTIONS:
1. Extract every distinct event listed on the page. Ignore navigation, footers, cookie banners and site chrome.
2. Dates: YYYY-MM-DD. If the year is missing, use the next occurrence on or after today. For a date
   range, start_date is the first date and end_date the last. If the date is vague ("ongoing",
   "every day", "check website"), set start_date to null.
3. Times: 24-hour HH:MM. Only fill them if stated; never guess.
4. If an event repeats on several listed dates, return only the next upcoming occurrence.
5. event_url: the link to the event's own detail page as it appears in the page (relative is fine).
6. is_generic_listing = true for business advertisements, venue/attraction opening hours, permanent
   attractions, tours that run daily, "things to do" articles, or anything without a specific dated occurrence.
7. is_relevant = true only if the event genuinely matches at least one interest by meaning, not merely
   by a shared keyword. Be strict.

PAGE SOURCE: {source_url}
PAGE CONTENT (markdown):
<<<
{content}
>>>
"""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def normalize(text: Optional[str]) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def parse_time(value: Optional[str]) -> Optional[dtime]:
    if not value:
        return None
    value = value.strip().upper().replace(".", ":")
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    return None


def source_name(url: str) -> str:
    return urlparse(url).netloc.removeprefix("www.")


def make_fingerprint(title: str, start: Union[date, datetime], venue: Optional[str]) -> str:
    key = "|".join([normalize(title), start.isoformat(), normalize(venue)])
    # Hex digest is valid as a Google Calendar event ID (base32hex charset, 5-1024 chars).
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass
class CandidateEvent:
    title: str
    start: Union[date, datetime]
    end: Union[date, datetime]  # exclusive end date for all-day events
    all_day: bool
    expired: bool
    venue: Optional[str]
    description: Optional[str]
    event_url: Optional[str]
    source_url: str
    fingerprint: str

    @property
    def start_date(self) -> date:
        return self.start.date() if isinstance(self.start, datetime) else self.start


@dataclass
class Stats:
    sources_fetched: int = 0
    sources_failed: int = 0
    gemini_failures: int = 0
    discovered: int = 0
    extracted: int = 0
    matched: int = 0
    added: int = 0
    failed: int = 0
    skipped: Counter = field(default_factory=Counter)

    def skip(self, reason: str) -> None:
        self.skipped[reason] += 1

    def report(self) -> None:
        log.info("=" * 60)
        log.info("Sources fetched: %d | failed: %d | Gemini failures: %d",
                 self.sources_fetched, self.sources_failed, self.gemini_failures)
        log.info("Events discovered: %d", self.discovered)
        log.info("Events extracted (valid title + date): %d", self.extracted)
        log.info("Events matched (relevant + upcoming): %d", self.matched)
        log.info("Events skipped: %d %s", sum(self.skipped.values()), dict(self.skipped))
        log.info("Events added to Google Calendar: %d", self.added)
        log.info("Calendar insert failures: %d", self.failed)
        log.info("=" * 60)


def build_candidate(ev: ExtractedEvent, source_url: str, now: datetime) -> tuple[Optional[CandidateEvent], Optional[str]]:
    title = " ".join((ev.title or "").split())
    if len(title) < 3 or normalize(title) in {"event", "events", "tbc", "tba", "untitled"}:
        return None, "missing_title"

    start_d = parse_date(ev.start_date)
    if not start_d:
        return None, "missing_start_date"

    start_t = parse_time(ev.start_time)
    end_d = parse_date(ev.end_date)
    end_t = parse_time(ev.end_time)

    if start_t:
        start = datetime.combine(start_d, start_t, tzinfo=DARWIN_TZ)
        end = None
        if end_t:
            end = datetime.combine(end_d or start_d, end_t, tzinfo=DARWIN_TZ)
            if end <= start and not end_d:
                end += timedelta(days=1)  # finishes after midnight
            if end <= start:
                end = None
        end = end or start + DEFAULT_DURATION
        all_day = False
        expired = end <= now
    else:
        last_day = end_d if end_d and end_d >= start_d else start_d
        start, end = start_d, last_day + timedelta(days=1)
        all_day = True
        expired = last_day < now.date()

    event_url = None
    if ev.event_url and not ev.event_url.strip().lower().startswith(("mailto:", "tel:", "javascript:")):
        candidate_url = urljoin(source_url, ev.event_url.strip())
        if urlparse(candidate_url).scheme in ("http", "https"):
            event_url = candidate_url

    venue = " ".join(ev.venue.split()) if ev.venue else None
    return CandidateEvent(
        title=title,
        start=start,
        end=end,
        all_day=all_day,
        expired=expired,
        venue=venue,
        description=(ev.description or "").strip() or None,
        event_url=event_url,
        source_url=source_url,
        fingerprint=make_fingerprint(title, start, venue),
    ), None


# --------------------------------------------------------------------------- #
# Seen events store
# --------------------------------------------------------------------------- #

def load_seen(path: Path = SEEN_EVENTS_FILE) -> dict:
    if not path.exists():
        return {"events": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        if isinstance(data, dict) and isinstance(data.get("events"), dict):
            return data
        if isinstance(data, dict) and not data:
            return {"events": {}}
        raise ValueError("unexpected structure")
    except (json.JSONDecodeError, ValueError) as exc:
        backup = path.with_suffix(".corrupt.json")
        path.replace(backup)
        log.error("seen_events.json is malformed (%s); backed up to %s. Google Calendar "
                  "checks will still prevent duplicates.", exc, backup.name)
        return {"events": {}}


def save_seen(data: dict, path: Path = SEEN_EVENTS_FILE) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# Scraping
# --------------------------------------------------------------------------- #

def fetch_markdown(url: str) -> Optional[str]:
    headers = {"Accept": "text/plain", "User-Agent": "darwin-event-finder/1.0"}
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(JINA_PREFIX + url, headers=headers, timeout=HTTP_TIMEOUT)
            if resp.status_code == 200 and resp.text.strip():
                text = resp.text
                if len(text) > MAX_PAGE_CHARS:
                    log.warning("Truncating %s from %d to %d chars", url, len(text), MAX_PAGE_CHARS)
                    text = text[:MAX_PAGE_CHARS]
                log.info("Fetched %s (%d chars)", url, len(text))
                return text
            log.warning("Fetch %s attempt %d: HTTP %d", url, attempt, resp.status_code)
        except requests.RequestException as exc:
            log.warning("Fetch %s attempt %d failed: %s", url, attempt, exc)
        if attempt < MAX_RETRIES:
            time.sleep(2 ** attempt)
    log.error("Giving up on %s after %d attempts", url, MAX_RETRIES)
    return None


# --------------------------------------------------------------------------- #
# Gemini extraction
# --------------------------------------------------------------------------- #

class GeminiUnavailable(Exception):
    pass


class GeminiExtractor:
    def __init__(self) -> None:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise GeminiUnavailable("GEMINI_API_KEY is not set")
        try:
            from google import genai
            from google.genai import errors, types
        except ImportError as exc:
            raise GeminiUnavailable(f"google-genai is not installed: {exc}") from exc
        self.errors = errors
        self.types = types
        self.client = genai.Client(api_key=api_key)
        self.models = gemini_model_chain()
        self.dead: set[str] = set()  # models that returned 404 (retired / not found) this run
        self.discovered = False
        log.info("Gemini models (in order of preference): %s", ", ".join(self.models))

    def _discover_models(self) -> list[str]:
        """Last resort: ask the API which Flash models exist right now, newest first."""
        try:
            found = []
            for m in self.client.models.list():
                name = (m.name or "").removeprefix("models/")
                actions = getattr(m, "supported_actions", None) or ["generateContent"]
                if ("flash" in name and "generateContent" in actions
                        and not any(x in name for x in ("image", "preview", "tts", "live", "embed", "audio"))):
                    found.append(name)
        except Exception as exc:
            log.warning("Could not list Gemini models: %s", exc)
            return []

        def sort_key(name: str):
            m = re.search(r"gemini-(\d+)(?:\.(\d+))?", name)
            version = (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
            return (version, "lite" not in name)

        new = [n for n in sorted(found, key=sort_key, reverse=True) if n not in self.models]
        if new:
            log.info("Discovered extra Gemini models to try: %s", ", ".join(new))
        return new

    def _candidate_models(self):
        for model in list(self.models):
            if model not in self.dead:
                yield model
        if not self.discovered:
            self.discovered = True
            new = self._discover_models()
            self.models += new
            yield from new

    def extract(self, source_url: str, content: str) -> Optional[list[ExtractedEvent]]:
        """Return extracted events, or None if this page could not be processed."""
        now = datetime.now(DARWIN_TZ)
        prompt = PROMPT_TEMPLATE.format(
            today_long=now.strftime("%A %d %B %Y"),
            today_iso=now.date().isoformat(),
            interests=MY_INTERESTS.strip(),
            source_url=source_url,
            content=content,
        )
        config = self.types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=ExtractionResult,
            temperature=0.1,
        )
        tried = []
        for model in self._candidate_models():
            tried.append(model)
            events = self._try_model(model, source_url, prompt, config)
            if events is not None:
                if model != self.models[0]:
                    log.info("Used fallback model %s for %s", model, source_url)
                return events
            if model not in self.dead:
                log.warning("Model %s unavailable for %s; falling back to the next model", model, source_url)

        if self.models and all(m in self.dead for m in self.models):
            raise GeminiUnavailable(f"none of the Gemini models exist any more: {', '.join(self.models)}")
        log.error("Gemini failed for %s with every model tried (%s)", source_url, ", ".join(tried))
        return None

    def _try_model(self, model: str, source_url: str, prompt: str, config) -> Optional[list[ExtractedEvent]]:
        """Return events, or None to move on to the next model. Raises GeminiUnavailable on bad credentials."""
        for attempt in range(1, ATTEMPTS_PER_MODEL + 1):
            try:
                resp = self.client.models.generate_content(model=model, contents=prompt, config=config)
                return self._parse(resp)
            except self.errors.ClientError as exc:
                code = getattr(exc, "code", None)
                if code in (401, 403) or (code == 400 and "api key" in str(exc).lower()):
                    raise GeminiUnavailable(f"Gemini rejected the API key ({code}): {exc}") from exc
                if code == 404:
                    log.warning("Model %s not found or retired: %s", model, exc)
                    self.dead.add(model)
                    return None
                if code == 429:
                    log.warning("Model %s rate limited for %s (attempt %d)", model, source_url, attempt)
                else:
                    log.warning("Model %s client error %s for %s: %s", model, code, source_url, exc)
                    return None
            except self.errors.ServerError as exc:
                log.warning("Model %s server error for %s (attempt %d): %s", model, source_url, attempt, exc)
            except (ValueError, ValidationError) as exc:
                log.warning("Model %s gave a malformed response for %s (attempt %d): %s", model, source_url, attempt, exc)
            except Exception as exc:  # network errors etc.
                log.warning("Model %s call failed for %s (attempt %d): %s", model, source_url, attempt, exc)
            if attempt < ATTEMPTS_PER_MODEL:
                time.sleep(5 * attempt)
        return None

    @staticmethod
    def _parse(resp) -> list[ExtractedEvent]:
        if isinstance(getattr(resp, "parsed", None), ExtractionResult):
            return resp.parsed.events
        text = getattr(resp, "text", None)
        if not text:
            raise ValueError("empty response from Gemini")
        data = json.loads(text)  # JSONDecodeError is a ValueError
        items = data.get("events", []) if isinstance(data, dict) else []
        events = []
        for item in items:
            try:
                events.append(ExtractedEvent.model_validate(item))
            except ValidationError as exc:
                log.debug("Dropping malformed event item: %s", exc)
        return events


# --------------------------------------------------------------------------- #
# Google Calendar
# --------------------------------------------------------------------------- #

class CalendarUnavailable(Exception):
    pass


class CalendarClient:
    def __init__(self) -> None:
        raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        self.calendar_id = os.getenv("GOOGLE_CALENDAR_ID", "").strip()
        if not raw:
            raise CalendarUnavailable("GOOGLE_SERVICE_ACCOUNT_JSON is not set")
        if not self.calendar_id:
            raise CalendarUnavailable("GOOGLE_CALENDAR_ID is not set")
        try:
            info = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CalendarUnavailable(f"GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON: {exc}") from exc

        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError

        self.HttpError = HttpError
        try:
            creds = service_account.Credentials.from_service_account_info(info, scopes=CALENDAR_SCOPES)
            self.service = build("calendar", "v3", credentials=creds, cache_discovery=False)
            self.service.events().list(calendarId=self.calendar_id, maxResults=1).execute()
        except HttpError as exc:
            raise CalendarUnavailable(
                f"Cannot access calendar (HTTP {self._status(exc)}). Is it shared with "
                f"{info.get('client_email')} with 'Make changes to events'?"
            ) from exc
        except Exception as exc:
            raise CalendarUnavailable(f"Google Calendar authentication failed: {exc}") from exc
        log.info("Connected to Google Calendar as %s", info.get("client_email"))

    @staticmethod
    def _status(exc) -> Optional[int]:
        return getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)

    def find_existing(self, cand: CandidateEvent) -> Optional[str]:
        """Return a reason string if the event already exists in the calendar."""
        events = self.service.events()
        try:
            existing = events.get(calendarId=self.calendar_id, eventId=cand.fingerprint).execute()
            return f"same id (status={existing.get('status')})"
        except self.HttpError as exc:
            if self._status(exc) not in (404, 410):
                log.warning("Calendar id lookup failed for '%s': %s", cand.title, exc)

        try:
            res = events.list(
                calendarId=self.calendar_id,
                privateExtendedProperty=f"fingerprint={cand.fingerprint}",
                maxResults=1,
            ).execute()
            if res.get("items"):
                return "same fingerprint"

            day_start = datetime.combine(cand.start_date, dtime(0), tzinfo=DARWIN_TZ)
            res = events.list(
                calendarId=self.calendar_id,
                timeMin=day_start.isoformat(),
                timeMax=(day_start + timedelta(days=1)).isoformat(),
                singleEvents=True,
                maxResults=250,
            ).execute()
            title_key = normalize(cand.title)
            for item in res.get("items", []):
                if normalize(item.get("summary")) == title_key:
                    return "same title on same day"
        except self.HttpError as exc:
            log.warning("Calendar duplicate search failed for '%s': %s", cand.title, exc)
        return None

    def insert(self, cand: CandidateEvent) -> Optional[dict]:
        """Create the event. Returns the created event, None if it already exists; raises on failure."""
        lines = []
        if cand.description:
            lines += [cand.description, ""]
        if cand.event_url:
            lines.append(f"Event page: {cand.event_url}")
        lines.append(f"Source: {cand.source_url}")
        lines += ["", "Added by Darwin Event Finder"]

        if cand.all_day:
            start = {"date": cand.start.isoformat(), "timeZone": CALENDAR_TIMEZONE}
            end = {"date": cand.end.isoformat(), "timeZone": CALENDAR_TIMEZONE}
        else:
            start = {"dateTime": cand.start.isoformat(), "timeZone": CALENDAR_TIMEZONE}
            end = {"dateTime": cand.end.isoformat(), "timeZone": CALENDAR_TIMEZONE}

        body = {
            "id": cand.fingerprint,
            "summary": cand.title,
            "description": "\n".join(lines),
            "start": start,
            "end": end,
            "transparency": "transparent",
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": REMINDER_MINUTES}]},
            "source": {"title": source_name(cand.source_url), "url": cand.event_url or cand.source_url},
            "extendedProperties": {"private": {"fingerprint": cand.fingerprint, "createdBy": "darwin-event-finder"}},
        }
        if cand.venue:
            body["location"] = cand.venue

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return self.service.events().insert(calendarId=self.calendar_id, body=body).execute()
            except self.HttpError as exc:
                status = self._status(exc)
                if status == 409:
                    return None
                if status in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                    log.warning("Calendar insert retry %d for '%s' (HTTP %s)", attempt, cand.title, status)
                    time.sleep(2 ** attempt)
                    continue
                raise
        return None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def is_paused() -> bool:
    return os.getenv("PAUSED", "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    now = datetime.now(DARWIN_TZ)
    if is_paused():
        log.info("Darwin Event Finder is PAUSED (PAUSED=%s). Nothing fetched, nothing added. "
                 "Set PAUSED=false to resume.", os.getenv("PAUSED"))
        return 0
    log.info("Darwin Event Finder starting at %s", now.isoformat(timespec="seconds"))
    stats = Stats()
    seen = load_seen()
    log.info("Loaded %d previously added events", len(seen["events"]))

    try:
        extractor = GeminiExtractor()
    except GeminiUnavailable as exc:
        log.error("Gemini unavailable: %s. Aborting; no changes made.", exc)
        return 1
    try:
        calendar = CalendarClient()
    except CalendarUnavailable as exc:
        log.error("Google Calendar unavailable: %s. Aborting; no changes made.", exc)
        return 1

    candidates: list[CandidateEvent] = []
    run_keys: set[tuple[str, str]] = set()
    gemini_ok = False

    for source_url in SOURCES:
        content = fetch_markdown(source_url)
        if content is None:
            stats.sources_failed += 1
            continue
        stats.sources_fetched += 1

        try:
            events = extractor.extract(source_url, content)
        except GeminiUnavailable as exc:
            log.error("Gemini unavailable: %s. Stopping extraction.", exc)
            stats.gemini_failures += 1
            break
        if events is None:
            stats.gemini_failures += 1
            continue
        gemini_ok = True
        stats.discovered += len(events)
        log.info("%s: %d events discovered", source_name(source_url), len(events))

        for ev in events:
            cand, reason = build_candidate(ev, source_url, now)
            if reason:
                stats.skip(reason)
                continue
            stats.extracted += 1
            if ev.is_generic_listing:
                stats.skip("generic_listing")
            elif not ev.is_relevant:
                stats.skip("not_relevant")
            elif cand.expired:
                stats.skip("expired")
            else:
                key = (normalize(cand.title), cand.start_date.isoformat())
                stats.matched += 1
                if key in run_keys:
                    stats.skip("duplicate_in_run")
                    continue
                run_keys.add(key)
                log.info("Match: %s (%s) - %s", cand.title, cand.start.isoformat(), ev.relevance_reason)
                candidates.append(cand)

    for cand in candidates:
        if cand.fingerprint in seen["events"]:
            stats.skip("already_seen")
            continue
        existing = calendar.find_existing(cand)
        if existing:
            log.info("Already in calendar (%s): %s", existing, cand.title)
            stats.skip("already_in_calendar")
            continue
        try:
            created = calendar.insert(cand)
        except Exception as exc:
            log.error("Failed to add '%s': %s", cand.title, exc)
            stats.failed += 1
            continue
        if created is None:
            log.info("Already in calendar (id conflict): %s", cand.title)
            stats.skip("already_in_calendar")
            continue
        if not created.get("id"):
            log.error("Calendar did not confirm creation of '%s'", cand.title)
            stats.failed += 1
            continue

        seen["events"][cand.fingerprint] = {
            "title": cand.title,
            "start": cand.start.isoformat(),
            "venue": cand.venue,
            "event_url": cand.event_url,
            "source_url": cand.source_url,
            "calendar_event_id": created["id"],
            "added_at": datetime.now(DARWIN_TZ).isoformat(timespec="seconds"),
        }
        save_seen(seen)  # persist immediately so a crash can't lose confirmed inserts
        stats.added += 1
        log.info("Added: %s (%s)", cand.title, created.get("htmlLink", created["id"]))

    stats.report()

    if stats.sources_fetched == 0:
        log.error("No sources could be fetched.")
        return 1
    if not gemini_ok:
        log.error("Gemini could not process any source.")
        return 1
    return 1 if stats.failed else 0


if __name__ == "__main__":
    sys.exit(main())
