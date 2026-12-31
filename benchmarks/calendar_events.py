"""Measure the committed fetch and select functions against a loopback fixture."""

import gzip
import json
import random
import socket
import statistics
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from googleapiclient.discovery import build
from httplib2 import Http

from google_calendar import fetch_events, select_events

NOW = datetime(2026, 12, 31, 14, tzinfo=timezone.utc)
FIELDS = ("kind,nextPageToken,items(status,summary,start(date,dateTime),"
          "end(dateTime),attendees(self,responseStatus))")


def fixtures():
    rng = random.Random(3000)
    words = ["".join(rng.choices("abcdefghijklmnopqrstuvwxyz", k=7)) for _ in range(4096)]
    lean, expansive = [], []
    for index in range(3000):
        invitee = {"self": True, "responseStatus": "declined" if index == 0 else "accepted"}
        event = {
            "kind": "calendar#event", "id": str(index), "status": "confirmed",
            "summary": f"Event {index}",
            "start": {"dateTime": "2026-12-31T15:00:00+00:00"},
            "end": {"dateTime": "2026-12-31T16:00:00+00:00"},
        }
        lean.append({**event, "attendees": [{**invitee, "email": "self@example.com"}]})
        expansive.append({
            **event, "description": " ".join(rng.choices(words, k=350)),
            "location": " ".join(rng.choices(words, k=4)),
            "htmlLink": f"https://example.com/{index}",
            "attendees": [
                {"email": f"guest{guest}@example.com", "responseStatus": "accepted"}
                for guest in range(12)
            ] + [{"email": "self@example.com", **invitee}],
        })
    return lean, expansive


def project(event):
    return {
        "status": event["status"], "summary": event["summary"],
        "start": {key: value for key, value in event["start"].items() if key in ("date", "dateTime")},
        "end": {"dateTime": event["end"]["dateTime"]},
        "attendees": [
            {key: value for key, value in attendee.items() if key in ("self", "responseStatus")}
            for attendee in event["attendees"]
        ],
    }


class CalendarFixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        start = int(query.get("pageToken", ["0"])[0])
        size = int(query.get("maxResults", ["250"])[0])
        self.server.requests += 1
        time.sleep(self.server.rtt)
        if self.server.drop and start:
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return

        items = self.server.events[start:start + size]
        if "fields" in query:
            if query["fields"] != [FIELDS] or size != 2500:
                self.send_error(400)
                return
            items = [project(event) for event in items]
        page = {"kind": "calendar#events", "items": items}
        if start + size < len(self.server.events):
            page["nextPageToken"] = str(start + size)
        raw = json.dumps(page, separators=(",", ":")).encode()
        data = gzip.compress(raw, compresslevel=4, mtime=0)
        self.server.raw += len(raw)
        self.server.wire += len(data)
        if self.server.rate:
            time.sleep(len(data) / self.server.rate)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def trial(events, rtt, rate, drop, repeats):
    expected = select_events(events, NOW)
    with ThreadingHTTPServer(("127.0.0.1", 0), CalendarFixture) as server:
        server.events, server.rtt, server.rate, server.drop = events, rtt, rate, drop
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        service = build(
            "calendar", "v3", http=Http(timeout=10, proxy_info=None),
            cache_discovery=False, static_discovery=True,
            client_options={"api_endpoint": f"http://127.0.0.1:{server.server_port}/"},
        )
        timings = []
        try:
            for _ in range(repeats):
                server.requests = server.raw = server.wire = 0
                started = time.perf_counter()
                try:
                    fetched = fetch_events(service, NOW)
                except ValueError as exc:
                    if not drop or "network request failed" not in str(exc):
                        raise
                    assert server.requests >= 2 and server.wire > 0
                else:
                    assert not drop and len(fetched) == len(events)
                    assert select_events(fetched, NOW) == expected
                timings.append(time.perf_counter() - started)
        finally:
            service.close()
            server.shutdown()
            thread.join()
        return statistics.median(timings), server.requests, server.raw, server.wire


def main():
    lean, expansive = fixtures()
    print("fixture,network,seconds,requests,json_bytes,gzip_bytes", flush=True)
    for name, events in (
        ("ordinary-lean", lean[:20]), ("ordinary-expansive", expansive[:20]),
        ("huge-lean", lean), ("huge-expansive", expansive),
    ):
        for network, rtt, rate in (("fast", 0.012, 0), ("slow", 0.090, 475000)):
            result = trial(events, rtt, rate, False, 5 if len(events) == 20 else 3)
            print("%s,%s,%.5f,%d,%d,%d" % (name, network, *result), flush=True)
    result = trial(expansive, 0.050, 0, True, 3)
    print("drop-second-page,fast,%.5f,%d,%d,%d" % result, flush=True)


if __name__ == "__main__":
    main()
