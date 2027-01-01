"""Read-only Google Calendar access and selection for the desk display."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
import os
from pathlib import Path
import tempfile
import time

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2 import Http, HttpLib2Error
from oauthlib.oauth2 import OAuth2Error
from requests.exceptions import RequestException


SCOPES = ["https://www.googleapis.com/auth/calendar.events.readonly"]

# Resolved on the device from /ICONS/calendardots.gif; AWTRIX falls back to the
# icon-less layout if that file is ever removed.
CALENDAR_ICON = "calendardots"

SEPARATOR = " | "

MAX_LIFETIME_MS = 120_000


def save_token(path, credentials):
    """Atomically replace the token, never creating a world-readable copy."""
    path = Path(path)
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".token-", delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            output.write(credentials.to_json())
        os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot save Google Calendar token; check the token path and permissions") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_credentials(credentials_path, token_path, authorize=False):
    """Only explicit authorization may open a browser; cron only refreshes."""
    token_path = Path(token_path)
    if authorize:
        try:
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            credentials = flow.run_local_server(
                port=0, timeout_seconds=180, authorization_prompt_message="",
                success_message="Desk Mate Calendar authorized. You can close this tab.",
                access_type="offline", prompt="consent")
        except (OSError, ValueError, GoogleAuthError, OAuth2Error, RequestException) as exc:
            raise ValueError("Google Calendar authorization failed; check the Desktop OAuth client "
                             "JSON, consent settings, and network, then rerun --authorize on your Mac") from exc
    else:
        try:
            token_path.chmod(0o600)
            # Read the saved scopes, rather than assuming this token has our scope.
            credentials = Credentials.from_authorized_user_file(str(token_path))
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError("Google Calendar token is missing or invalid; run --authorize on your Mac "
                             "and transfer the token to the Pi") from exc
    if not credentials.has_scopes(SCOPES) or not credentials.refresh_token:
        raise ValueError("Google Calendar token needs read-only event access and offline refresh; "
                         "rerun --authorize on your Mac")
    if not credentials.valid:
        try:
            credentials.refresh(partial(Request(), timeout=10))
        except RefreshError as exc:
            raise ValueError("Google Calendar authorization expired or was revoked; "
                             "rerun --authorize on your Mac and transfer the new token to the Pi") from exc
        except (GoogleAuthError, RequestException, OSError) as exc:
            raise ValueError("Google Calendar token refresh failed; check network access and retry") from exc
        if not credentials.valid:
            raise ValueError("Google Calendar token refresh did not succeed; rerun --authorize")
        save_token(token_path, credentials)
    elif authorize:
        save_token(token_path, credentials)
    return credentials


def calendar_service(credentials):
    """Use bundled discovery and bounded network requests on the Pi."""
    http = AuthorizedHttp(credentials, http=Http(timeout=10))
    return build("calendar", "v3", http=http, cache_discovery=False, static_discovery=True)


def fetch_events(service, now):
    """Fetch the complete window of agenda fields; errors never yield partial results."""
    now = now.astimezone(timezone.utc)
    # Keep kind for empty pages and nextPageToken even when items is omitted.
    # Google caps Events.list pages at 2500 and may return fewer.
    query = {"calendarId": "primary", "timeMin": now.isoformat(),
             "timeMax": (now + timedelta(hours=24)).isoformat(),
             "singleEvents": True, "orderBy": "startTime", "showDeleted": False,
             "maxResults": 2500,
             "fields": "kind,nextPageToken,items(status,summary,start(date,dateTime),"
                       "end(dateTime),attendees(self,responseStatus))"}
    result = []
    seen_tokens = set()
    deadline = time.monotonic() + 45
    while True:
        try:
            page = service.events().list(**query).execute(num_retries=0)
        except RefreshError as exc:
            raise ValueError("Google Calendar authorization expired or was revoked; "
                             "rerun --authorize on your Mac and transfer the new token to the Pi") from exc
        except HttpError as exc:
            if exc.resp.status == 401:
                raise ValueError("Google Calendar HTTP 401; rerun --authorize on your Mac "
                                 "and transfer the new token to the Pi") from exc
            raise ValueError("Google Calendar HTTP %s; check API enablement, account access, "
                             "and quota, then retry" % exc.resp.status) from exc
        except (OSError, HttpLib2Error, GoogleAuthError, RequestException) as exc:
            raise ValueError("Google Calendar network request failed; check connectivity and retry") from exc
        except (ValueError, TypeError) as exc:
            raise ValueError("Google Calendar returned an invalid response; retry the fetch") from exc
        if time.monotonic() >= deadline:
            raise ValueError("Google Calendar fetch timed out; retry the fetch")
        if not isinstance(page, dict):
            raise ValueError("Google Calendar returned an invalid response; retry the fetch")
        # Google can omit an empty collection; an arbitrary empty object is
        # still an invalid response, not permission to remove the clock page.
        items = page.get("items", [] if page.get("kind") == "calendar#events" else None)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("Google Calendar returned an invalid response; retry the fetch")
        result.extend(items)
        token = page.get("nextPageToken")
        if not token:
            return result
        if not isinstance(token, str) or token in seen_tokens:
            raise ValueError("Google Calendar returned an invalid response; retry the fetch")
        seen_tokens.add(token)
        query["pageToken"] = token


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start: datetime
    end: datetime


def select_events(events, now, limit=3):
    """Order the agenda for the next 24 hours: ongoing first, then earliest start."""
    now = now.astimezone(timezone.utc)
    limit = max(1, int(limit))
    horizon = now + timedelta(hours=24)
    eligible = []
    for item in events:
        if item.get("status") == "cancelled":
            continue
        if any(attendee.get("self") is True and attendee.get("responseStatus") == "declined"
               for attendee in item.get("attendees", [])):
            continue
        if "date" in item.get("start", {}):
            continue
        try:
            start = datetime.fromisoformat(item["start"]["dateTime"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(item["end"]["dateTime"].replace("Z", "+00:00"))
            if start.utcoffset() is None or end.utcoffset() is None:
                raise ValueError("missing timezone")
            # UTC comparisons also handle the repeated hour at the end of DST.
            start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
            if end <= start:
                raise ValueError("invalid duration")
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError("Google Calendar returned an invalid timed event; retry the fetch") from exc
        if end > now and start < horizon:
            title = " ".join((item.get("summary") or "").split()) or "Untitled event"
            eligible.append(CalendarEvent(title, start, end))
    # Every ongoing event starts before every future event, so one sort suffices.
    eligible.sort(key=lambda value: value.start)
    return eligible[:limit]


def event_text(event, now, display_zone):
    """The local-time form for one upcoming event; unchanged across DST."""
    local = event.start.astimezone(display_zone)
    today = now.astimezone(display_zone).date()
    if local.date() == today:
        prefix = ""
    elif local.date() == today + timedelta(days=1):
        prefix = "Tomorrow "
    else:
        # A 24-hour UTC window can reach two local dates ahead when DST starts.
        prefix = local.strftime("%b ") + str(local.day) + " "
    clock = local.strftime("%I:%M %p").lstrip("0")
    return prefix + clock + " " + event.title


def event_payload(events, now, display_zone):
    """Render one scrolling agenda line and expire at the earliest shown transition."""
    now = now.astimezone(timezone.utc)
    if not events:
        raise ValueError("No eligible Calendar events to display; rerun to refresh")
    entries = []
    boundary = None
    underway = False
    for event in events:
        if event.end <= now:
            raise ValueError("Selected Calendar event ended during the fetch; rerun to refresh")
        if event.start <= now:
            # One status marker for the display, but every ongoing end still caps the
            # lifetime, so the soonest ending meeting wins.
            underway = True
            moment = event.end
        else:
            entries.append(event_text(event, now, display_zone))
            moment = event.start
        boundary = moment if boundary is None else min(boundary, moment)
    if underway:
        entries.insert(0, "meeting in progress")
    text = SEPARATOR.join(entries)
    lifetime_ms = int(min(MAX_LIFETIME_MS, (boundary - now).total_seconds() * 1000))
    if lifetime_ms < 1:
        raise ValueError("Selected Calendar event expires too soon; rerun to refresh")
    return {"text": text, "icon": CALENDAR_ICON, "repeat": 1,
            "scroll": {"mode": "wrap", "speed": 100, "direction": "left",
                       "entry": "offscreen", "whenFits": "scroll"},
            "lifetimeMs": lifetime_ms, "lifetimeExpiry": "remove"}
