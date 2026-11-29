#!/usr/bin/env python3
"""Fare scraper for fk-flight-finder.

Prices round-trip fares on Google Flights for a fixed route list and POSTs them
to the FlightKlub backend. Runs nightly on the Bangalore droplet; see README.

Two rules that the previous attempt got wrong, both deliberate here:

  1. EVERY priced date pair is kept, not just the cheapest. The loop pays for
     all of them either way, and throwing the rest away is what made future
     months look empty — a search for "Dubai in November" had nothing to find.
  2. An empty result set NEVER overwrites stored fares. A blocked scrape should
     look like stale prices, not like no flights.

No browser. fast-flights builds a protobuf query and parses the response, which
is both lighter and harder to detect than driving Chromium. Only add a browser
fallback if this path starts failing consistently.

Usage:
    python3 scrape.py                       # every origin
    python3 scrape.py --origins bangalore   # one origin
    python3 scrape.py --dry-run --limit 2   # price, print, write nothing
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

try:
    import fast_flights as ff
except ImportError:
    sys.exit("fast-flights is not installed. Run: ./.venv/bin/pip install fast-flights")

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_env_file() -> None:
    """Read .env beside this script into the environment.

    Done here rather than relying on the caller so a cron line cannot quietly
    run without the ingest secret and then fail at the last step of a 2.5 hour
    pass. Real environment variables always win, so overriding one for a single
    run still works. No dependency: python-dotenv is not worth installing for
    six keys.
    """
    path = os.path.join(HERE, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key and key not in os.environ:
                os.environ[key] = value.strip().strip("\"'")


_load_env_file()

# ── Configuration ────────────────────────────────────────────────────────────
API_BASE = os.environ.get("API_BASE", "https://www.trripah.com")
SECRET = os.environ.get("FARE_INGEST_SECRET", "")

# Months ahead, counting the current one. 4 gives five months of coverage,
# which is what puts November and December on the page in September.
MONTHS_AHEAD = int(os.environ.get("SCRAPE_MONTHS", "3"))  # this month plus 3 more: what the website's Flight deals shows

# Trip lengths, in nights. Every value here multiplies the request count, so
# this is the most expensive dial in the file.
#
# 5 leads because it is the default the board offers and the one most people
# search. 3 to 7 are all sampled so the trip-length control can show every
# length from a long weekend to a full week (4 and 6 were added later because
# people asked for them). Only PRIMARY_NIGHTS is sampled on every departure
# day, so each extra length adds one pair per route per month, not two.
NIGHTS_LIST = sorted({
    int(n) for n in os.environ.get("SCRAPE_NIGHTS", "3,4,5,6,7").split(",") if n.strip()
})

# The length the board defaults to, and the only one sampled on every departure
# day. Pricing every length on every date would multiply the requests per route
# and lengthen a pass (passes run continuously and take about 20 hours). The
# other lengths get only the cheapest dates instead, so 5 nights keeps the date
# breadth people actually browse and 3, 4, 6 and 7 still exist in every month.
PRIMARY_NIGHTS = int(os.environ.get("SCRAPE_PRIMARY_NIGHTS", "5"))

# Every sampled departure date gets every trip length in NIGHTS_LIST, so a date never shows only 5 nights. Set
# SCRAPE_ALL_LENGTHS=0 to go back to the cheaper rule above (alternate lengths on the first day of the month only).
ALL_LENGTHS = os.environ.get("SCRAPE_ALL_LENGTHS", "1") != "0"

# Extra departures this many days from today (default: 4 and 10), so the current month always has fares for the
# next fortnight even after its early days have passed. Empty turns it off.
NEAR_DAYS = [int(n) for n in os.environ.get("SCRAPE_NEAR_DAYS", "4,10").split(",") if n.strip() and int(n) > 0]

# Departure days sampled per month. 28 is deliberate: a 28 Sep -> 3 Oct trip is
# an ordinary September holiday and often the cheaper one, and a mid-month-only
# sample never sees it.
SAMPLE_DAYS = [int(d) for d in os.environ.get("SCRAPE_DAYS", "15").split(",") if d.strip()]

# Seconds between requests, jittered. Do NOT lower this to go faster — a burst
# is what earns an IP a CAPTCHA. The droplet's own IP works unproxied today
# precisely because the traffic shape is slow and steady.
DELAY = float(os.environ.get("SCRAPE_DELAY", "5"))

MAX_STOPS = int(os.environ.get("SCRAPE_MAX_STOPS", "2"))

# A second, non-stop-only query per date pair. It was added when the capped
# page seemed to hide direct flights; the real cause was the unread "best
# flights" block (see _parse_page). The 5-6 Oct 2026 run over five origins,
# both blocks read, logged nonstop_cheaper=0: the extra query never once beat
# the capped page. Off by default, which halves a pass. SCRAPE_NONSTOP_QUERY=1
# brings it back.
NONSTOP_QUERY = os.environ.get("SCRAPE_NONSTOP_QUERY", "0") == "1"

# Fraction taken off every scraped price before it is stored. The protobuf
# endpoint never returns Google's cheapest tier, which a person sees in a
# browser on a home connection; measured gaps ran 9.6-12.4% (browser_scrape.py,
# 18 Sep 2026). On 8 Oct 2026 the owner chose a flat 10% cut; on 24 Nov 2026 it
# was reduced to 5%, so stored prices sit closer to what travellers see. The raw figure is kept beside it as
# scrapedPrice, so the cut can be re-measured or undone. 0 turns it off.
PRICE_ADJUST = float(os.environ.get("SCRAPE_PRICE_ADJUST", "0.05"))

# Optional rotating proxies, comma-separated. Empty means direct from the
# droplet IP, which is the verified-working default.
PROXY_URLS = [p.strip() for p in os.environ.get("PROXY_URLS", "").split(",") if p.strip()]


# Date pairs in a row with nothing priced before a route is written off for the
# rest of the pass, and before the non-stop query is dropped for it. Three is
# enough to span more than one month of departures, so a route that only
# flies some days is not mistaken for one that never does.
DEAD_AFTER = int(os.environ.get("SCRAPE_DEAD_AFTER", "3"))

# Routes with no real service. PNQ<->BOM is a 150km hop; all 17 requests per
# pass came back empty. Kept here rather than in routes.json because that file
# is generated.
SKIP_ROUTES = {("PNQ", "BOM"), ("BOM", "PNQ")}

# A request that has not answered in this long is hung, not slow. The library
# sets no timeout of its own, and one hung socket used to stall the whole pass
# until the 20h stuck-warning in run.sh — hours of silence for one request.
# Enforced inside the HTTP client (primp), not with SIGALRM: a Python signal
# handler only runs once the native call returns, so it could never interrupt
# the hung request it was meant for.
REQUEST_TIMEOUT = int(os.environ.get("SCRAPE_REQUEST_TIMEOUT", "75"))

# Circuit breaker. Consecutive responses we could not read at all are the
# signature of a block or a payload change, not of empty routes. Past
# BREAKER_PAUSE the pass cools down and tries again; a second run of
# BREAKER_PAUSE before it has recovered stops the pass and leaves the stored
# fares alone. Hammering through a CAPTCHA wall is how an IP gets burned for
# days, and a pass of garbage is worse than no pass.
#
# BREAKER_RECOVER readable responses after a cooldown clear it. Without that, a
# blip hours later in a 15h pass was judged against one cooldown long healed,
# and aborted the whole pass.
BREAKER_PAUSE = int(os.environ.get("SCRAPE_BREAKER_PAUSE", "8"))
BREAKER_RECOVER = int(os.environ.get("SCRAPE_BREAKER_RECOVER", "50"))
BREAKER_COOLDOWN = int(os.environ.get("SCRAPE_BREAKER_COOLDOWN", "1200"))

# A round trip outside this range is a parse error, not a fare. The floor is
# below the cheapest real domestic return; the ceiling is above any economy
# long-haul return we price.
MIN_PRICE = 1500
MAX_PRICE = 400_000

# Requests actually sent to Google this pass, printed at the end so the health
# baselines in the README can be compared against a number, not a feeling.
STATS = {"requests": 0, "skipped_dead": 0, "skipped_nonstop": 0, "unreadable": 0, "empty": 0,
         "timeouts": 0, "rejected_prices": 0, "failed": 0, "captcha": 0,
         "nonstop_cheaper": 0, "unanswered": 0, "empty_retried": 0, "empty_recovered": 0}

# Share of an origin's queries that may fail outright (timeout or unreadable,
# after the retry) before its fares are withheld. The backend replaces an
# origin's fares wholesale, so posting a pass that was half blocked would drop
# every destination the block hid. Stale prices beat missing ones. The breaker
# only catches failures in a row; this catches a block that comes and goes.
ORIGIN_MAX_FAIL = float(os.environ.get("SCRAPE_ORIGIN_MAX_FAIL", "0.15"))

# POST attempts and the wait before each retry. Only network errors and 5xx are
# retried; a 4xx is the backend refusing the payload and will refuse it again.
POST_RETRY_WAITS = (30, 120)
BREAKER = {"streak": 0, "tripped": False, "healthy": 0}


def _breaker_ok() -> None:
    """A readable response: the streak ends, and enough of them heal a trip."""
    BREAKER["streak"] = 0
    BREAKER["healthy"] += 1
    if BREAKER["healthy"] >= BREAKER_RECOVER:
        BREAKER["tripped"] = False


def _breaker_bad() -> None:
    BREAKER["streak"] += 1
    BREAKER["healthy"] = 0


def breaker_check() -> None:
    """Between date pairs: cool down on the first wall, stop on the second."""
    if BREAKER["streak"] < BREAKER_PAUSE:
        return
    if BREAKER["tripped"]:
        print(f"   ! {BREAKER['streak']} unreadable responses in a row after a cooldown: "
              "Google is blocking us or the payload changed. Stopping, stored fares untouched.", flush=True)
        raise Blocked()
    BREAKER["tripped"] = True
    print(f"   ! {BREAKER['streak']} unreadable responses in a row: cooling down "
          f"{BREAKER_COOLDOWN // 60} min before trying again", flush=True)
    time.sleep(BREAKER_COOLDOWN)
    BREAKER["streak"] = 0


# primp's own timeout error; older builds lack the class, and then a timeout
# surfaces as an ordinary exception and is handled as unreadable.
try:
    from primp import TimeoutError as _HttpTimeout
except ImportError:  # pragma: no cover
    class _HttpTimeout(Exception):  # type: ignore[no-redef]
        pass


def _is_captcha(html: str) -> bool:
    """Google's "unusual traffic" interstitial, served in place of the results.

    Seen live on 5 Oct 2026: a 3.6KB page with a reCAPTCHA form, no data block.
    It parses as unreadable either way; naming it in the log is what tells an
    operator to slow down rather than to go looking for a payload change.
    """
    return "captcha-form" in html or "detected unusual traffic" in html


def _fetch_html(query: Any, proxy: str | None) -> str:
    """The library's own fetch, plus the timeout it does not set.

    Impersonation mirrors fast_flights.fetcher.fetch_flights_html (3.1.0);
    keep the two in step if the library is upgraded.
    """
    from fast_flights.fetcher import URL
    from primp import Client

    client = Client(
        impersonate="chrome_145",
        impersonate_os="macos",
        referer=True,
        proxy=proxy,
        cookie_store=True,
        timeout=REQUEST_TIMEOUT,
    )
    return client.get(URL, params=query.params()).text


class Unanswered(ValueError):
    """A results page sent before Google had results: not "no flights"."""


# A complete answer, results or none, has a payload of 31-32 slots. Seen live
# on the droplet, 5 Oct 2026: HYD->MUC 15-20 Jan 2027, up to 2 stops, came
# back with 24 slots and no results — a route with plenty of one-stops.
# Three of those in a row marked the route dead and it lost January and
# February. A short payload with no results is "not answered", never "empty".
COMPLETE_PAYLOAD_MIN = 28


class SearchFailed(Exception):
    """The request itself failed (timeout, dropped connection, CAPTCHA, unreadable page). Says nothing about the route."""


class Blocked(Exception):
    """Too many unreadable responses in a row; the pass should stop."""


@dataclass(frozen=True)
class Place:
    slug: str
    code: str
    city: str
    country: str = ""

    def as_json(self) -> dict[str, str]:
        return {"slug": self.slug, "code": self.code, "city": self.city, "country": self.country}


def load_routes() -> tuple[list[Place], list[Place]]:
    with open(os.path.join(HERE, "routes.json"), encoding="utf-8") as fh:
        data = json.load(fh)
    origins = [Place(o["slug"], o["code"], o.get("city", o["slug"]), "India") for o in data["origins"]]
    dests = [Place(d["slug"], d["code"], d.get("city", d["slug"]), d.get("country", "")) for d in data["destinations"]]
    return origins, dests


def sample_dates() -> list[tuple[str, str]]:
    """Departure/return pairs, from the current month forward.

    Starts at the current month rather than next: on the 15th there is still
    most of a month left to sell, and the near weeks convert best.
    """
    today = date.today()
    out: list[tuple[str, str]] = []
    for i in range(0, MONTHS_AHEAD + 1):
        year_offset, month_index = divmod(today.month - 1 + i, 12)
        for day in SAMPLE_DAYS:
            try:
                dep = date(today.year + year_offset, month_index + 1, day)
            except ValueError:
                continue  # e.g. 30 February
            # Three days' notice; sooner is rarely bookable at a sane fare.
            if dep <= today + timedelta(days=3):
                continue
            for nights in NIGHTS_LIST:
                # Alternates are sampled on the first departure day of the
                # month only; see PRIMARY_NIGHTS.
                if not ALL_LENGTHS and nights != PRIMARY_NIGHTS and day != SAMPLE_DAYS[0]:
                    continue
                out.append((dep.isoformat(), (dep + timedelta(days=nights)).isoformat()))
    for days in NEAR_DAYS:
        near = today + timedelta(days=days)
        for nights in NIGHTS_LIST:
            out.append((near.isoformat(), (near + timedelta(days=nights)).isoformat()))
    return sorted(set(out))


# --- Two-step search -----------------------------------------------------------------------------------------------
# One Google request prices one exact date pair, so "the cheapest day of the month" cannot be read off a calendar
# (Google gated its price-graph RPC in Aug 2026). Instead of trying every day, the search is done in two steps:
#   1. price the primary trip length on a few dates spread through each month (weekly steps);
#   2. in each month, take the cheapest of those dates and price every other trip length on that same day.
# That finds a much better monthly low than a fixed day, stores several real dates per month, and still gives every
# month all of 3 to 7 nights on its best date. SCRAPE_MODE=grid goes back to the fixed-day grid above.
SEARCH_MODE = os.environ.get("SCRAPE_MODE", "adaptive")

# Step one takes one departure per week of each month, and each week on a DIFFERENT weekday (Monday is 0). Dates a
# fixed seven days apart would all fall on one weekday, and the weekday is the biggest thing that moves a fare:
# a month of Fridays can never show that Tuesdays are cheaper. Tue, Thu, Sat, Mon covers the useful spread.
COARSE_WEEKDAYS = [int(d) for d in os.environ.get("SCRAPE_COARSE_WEEKDAYS", "1,3,5,0").split(",") if d.strip()]


# Sample the first month twice as densely (see coarse_dates). Set to 0 for the old four dates a month everywhere.
FIRST_MONTH_EXTRA = os.environ.get("SCRAPE_FIRST_MONTH_EXTRA", "1") == "1"

# With this few days left in the month the website hides that month's dates, so the scraper does not spend requests on it.
SKIP_MONTH_DAYS = int(os.environ.get("SCRAPE_SKIP_MONTH_DAYS", "6"))


def month_nearly_over(today: date) -> bool:
    """True when the current month has SKIP_MONTH_DAYS days or fewer left, counting today."""
    last = (date(today.year + today.month // 12, today.month % 12 + 1, 1) - timedelta(days=1)).day
    return last - today.day + 1 <= SKIP_MONTH_DAYS


def coarse_weekdays(today: date) -> list[int]:
    """The weekday used for each week of the month, shifted by one each day so that over a week every weekday is sampled.

    A fixed Tue/Thu/Sat/Mon never sees Wed, Fri or Sun, and ties each weekday to one week of the month. Shifting by the
    day number keeps the spread within a pass (four different weekdays) and covers all seven across a week of passes.
    """
    shift = today.toordinal() % 7
    return [(d + shift) % 7 for d in COARSE_WEEKDAYS]


def coarse_dates(today: date | None = None) -> list[str]:
    """Step-one departure dates: week k of every month on COARSE_WEEKDAYS[k], plus the NEAR_DAYS dates."""
    today = today or date.today()
    out: set[date] = set()
    skip_now = month_nearly_over(today)
    first = True
    for i in range(0, MONTHS_AHEAD + 1):
        if i == 0 and skip_now:
            continue
        year_offset, month_index = divmod(today.month - 1 + i, 12)
        year, month = today.year + year_offset, month_index + 1
        # The first month is the one the site lists the best three dates for, so it is sampled twice as densely:
        # a second weekday in every week (three days on from the first), giving the best three of about eight dates
        # rather than of four. The other months only need their cheapest date.
        weekdays = coarse_weekdays(today)
        picks = [(w, wd) for w, wd in enumerate(weekdays)]
        if first and FIRST_MONTH_EXTRA:
            picks += [(w, (wd + 3) % 7) for w, wd in enumerate(weekdays)]
        first = False
        for week, weekday in picks:
            week_start = date(year, month, 1 + 7 * week)  # the 1st, 8th, 15th, 22nd: always inside the month
            dep = week_start + timedelta(days=(weekday - week_start.weekday()) % 7)
            if dep.month != month or dep <= today + timedelta(days=3):
                continue
            out.add(dep)
    for days in NEAR_DAYS:
        near = today + timedelta(days=days)
        if skip_now and (near.year, near.month) == (today.year, today.month):
            continue
        out.add(near)
    return sorted(d.isoformat() for d in out)


def _return_date(dep: str, nights: int) -> str:
    return (date.fromisoformat(dep) + timedelta(days=nights)).isoformat()


# How many dates of the first month are priced at the other trip lengths (3, 4, 6, 7 nights). Each extra date costs
# one request per length. 1 gives the old behaviour (one date per month); 3 gives the site its "best three dates".
TOP_DATES = max(1, int(os.environ.get("SCRAPE_TOP_DATES", "3")))


def scrape_destination(origin: Place, dest: Place, dates: list[str], state: "RouteState | None" = None,
                       search: Any = None, pause: Any = None) -> list[tuple[str, str, dict[str, Any]]]:
    """Both steps for one route. Returns (departure, return, fare) for every date pair that priced.

    `search` and `pause` can be swapped out, which is how the tests run this without a network.
    """
    search = search or scrape_route
    pause = pause or (lambda: time.sleep(DELAY + random.uniform(0, DELAY * 0.4)))
    state = state or RouteState()
    found: list[tuple[str, str, dict[str, Any]]] = []
    priced: dict[str, list[tuple[int, str]]] = {}  # month -> [(price, date)] for the primary trip length

    for n, dep in enumerate(dates):
        state.next_departure(dep)
        if state.dead:
            STATS["skipped_dead"] += len(dates) - n
            print(f"   {dest.code} — no fares on {DEAD_AFTER} departure dates running, skipping {len(dates) - n} more", flush=True)
            return found
        ret = _return_date(dep, PRIMARY_NIGHTS)
        fare = search(origin, dest, dep, ret, state)
        breaker_check()
        pause()
        if fare:
            found.append((dep, ret, fare))
            priced.setdefault(dep[:7], []).append((fare["price"], dep))

    # Step two. A fresh state per call, already marked as priced, so a length that happens to have no flights on the
    # best day neither writes the route off nor counts toward its empty streak.
    # Every month gets its cheapest date priced at the other trip lengths. The FIRST month (the one the site lists the
    # "best three dates" for) gets its TOP_DATES cheapest, so a 3, 4, 6 or 7 night card has three dates and not one.
    # This assumes the cheap dates for 5 nights are also the cheap ones for the other lengths, which is a good
    # approximation (the fare depends mostly on the departure date) but not exact.
    for i, month in enumerate(sorted(priced)):
        for _, dep in sorted(priced[month])[: TOP_DATES if i == 0 else 1]:
            for nights in NIGHTS_LIST:
                if nights == PRIMARY_NIGHTS:
                    continue
                fine = RouteState()
                fine.ever_priced = True
                ret = _return_date(dep, nights)
                fare = search(origin, dest, dep, ret, fine)
                breaker_check()
                pause()
                if fare:
                    found.append((dep, ret, fare))
    return found


# --- Empty spells ----------------------------------------------------------------------------------------------------
# On 22 Nov 2026 both droplets spent about an hour answering "no flights" to routes that plainly fly (BLR to RUH,
# NBO and so on): 40 of the first 52 routes were written off, then found fares when asked again later. A pass that
# keeps going through such a spell burns its requests and then pays for a second full search of every route. So when
# a route looks dead, a canary (a route that always has flights) is asked first. If the canary is empty too, the
# empties are Google's, not the route's: wait, then ask again, and only write a route off when the canary is healthy.
CANARY_DEST = os.environ.get("SCRAPE_CANARY", "dubai")
WAVE_PAUSE = int(os.environ.get("SCRAPE_WAVE_PAUSE", "600"))  # seconds between canary checks while Google is empty
WAVE_MAX = int(os.environ.get("SCRAPE_WAVE_MAX", "9"))  # at most this many waits per dead route (about 90 minutes)


def google_is_answering(origin: Place, dests: list[Place], dates: list[str], search: Any = None, pause: Any = None) -> bool:
    """True when a busy route prices on one of two dates; two empties in a row mean Google is in an empty spell."""
    search = search or scrape_route
    pause = pause or (lambda: time.sleep(DELAY + random.uniform(0, DELAY * 0.4)))
    canary = next((d for d in dests if d.slug == CANARY_DEST and d.code != origin.code), None) \
        or next((d for d in dests if d.code != origin.code), None)
    if canary is None or not dates:
        return True
    for dep in (dates[len(dates) // 3], dates[(2 * len(dates)) // 3]):
        fare = search(origin, canary, dep, _return_date(dep, PRIMARY_NIGHTS), RouteState())
        breaker_check()
        pause()
        if fare:
            return True
    return False


def estimate_requests(routes: int, dates: list[str]) -> int:
    """Upper bound: every coarse date asked, every month priced and refined."""
    months = len({d[:7] for d in dates})
    other = len(NIGHTS_LIST) - 1
    return routes * (len(dates) + (months + TOP_DATES - 1) * other)


def _proxy_for(attempt: int) -> str | None:
    if not PROXY_URLS:
        return None
    return PROXY_URLS[attempt % len(PROXY_URLS)]


def _sum_duration(segments: list[Any]) -> int | None:
    total = 0
    seen = False
    for seg in segments:
        minutes = getattr(seg, "duration", None)
        if isinstance(minutes, (int, float)) and minutes > 0:
            total += int(minutes)
            seen = True
    return total if seen else None


def _seg_time(segment: Any, which: str) -> str | None:
    """Local clock time of one leg's departure or arrival, as "HH:MM".

    The library hands back SimpleDatetime(date=(y, m, d), time=(hh, mm)), so
    the tuple is read directly — str() on it yields the dataclass repr, which
    is the trap the leg-date bug fell into.
    """
    raw = getattr(segment, which, None)
    if raw is None:
        return None
    parts = getattr(raw, "time", None)
    if isinstance(parts, (tuple, list)) and len(parts) >= 2:
        try:
            return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str):  # the tolerant path already yields a string
        return raw
    return None


def _seg_aircraft(segment: Any) -> str | None:
    plane = getattr(segment, "plane_type", None)
    return plane if isinstance(plane, str) and plane.strip() else None


def _seg_airports(segment: Any) -> tuple[str | None, str | None]:
    """(from, to) IATA codes for one leg, from either parse path."""
    frm = getattr(segment, "from_airport", None)
    to = getattr(segment, "to_airport", None)
    frm = getattr(frm, "code", frm)
    to = getattr(to, "code", to)
    return (frm or None, to or None)


def _split_legs(
    segments: list[Any], origin_code: str, dest_code: str
) -> tuple[list[Any], list[Any]]:
    """Outbound and inbound legs of a round trip.

    Splitting on departure date — what this did before — loses any connection
    that departs on the next calendar day. A BLR-BAH-DXB itinerary whose second
    leg leaves after midnight kept only BLR-BAH, so the fare was published as a
    non-stop of the first leg's duration: Gulf Air "Direct" on 2026-12-28, a
    route Gulf Air only flies via Bahrain. Walking the legs in order and cutting
    where the itinerary first reaches the destination is true whatever the clock
    does.

    When the legs never reach the destination the shape is not what we think it
    is, so return nothing rather than guess: stops and duration then come back
    None and the page omits the claim instead of printing a wrong one.
    """
    out: list[Any] = []
    inbound: list[Any] = []
    arrived = False
    for seg in segments:
        _, to = _seg_airports(seg)
        if not arrived:
            out.append(seg)
            if to and to == dest_code:
                arrived = True
        else:
            inbound.append(seg)
            if to and to == origin_code:
                break
    if not arrived:
        return [], []
    return out, inbound


# ── Page parse ───────────────────────────────────────────────────────────────
# Our own parser, used for every page (see _parse_page for the block the
# library never reads). The history of why it exists at all:
#
# fast_flights.parser.parse_js does `price = k[1][0][1]` for every itinerary in
# the response. Google sometimes returns an itinerary with an empty price block
# (`k[1][0] == []`) — an option it will show but not price. That single entry
# raises IndexError, which aborts the parse and throws away EVERY result in the
# response, including the priced ones.
#
# Measured on the 18 Sep 2026 pass: 31 of 225 requests failed this way, and the
# losses were not small. BLR->DEL on 2026-11-15 carried 37 itineraries, 36 of
# them priced, and returned nothing at all. BLR->KIX on 2026-10-28 had 6, five
# priced, and returned nothing.
#
# So this parses the payload itself and skips the unpriced entries instead of
# discarding the page. Field indices mirror the library's own parser; if Google
# changes the payload shape both will break together and the error will say so.

def _clock(raw: Any) -> str | None:
    """"HH:MM" from the raw time the payload carries, or None.

    Google drops zero components: [None, 20] is 00:20 and [2] is 02:00. Both
    used to come back None, so any flight leaving between midnight and 1am, or
    on the hour, lost its time.
    """
    if not isinstance(raw, (tuple, list)) or not raw:
        return None
    hh, mm = (list(raw) + [None, None])[:2]
    try:
        return f"{int(hh or 0):02d}:{int(mm or 0):02d}"
    except (TypeError, ValueError):
        return None


class _Seg:
    __slots__ = ("departure", "arrival", "duration", "from_airport", "to_airport", "plane_type")

    def __init__(
        self,
        departure: str,
        duration: Any,
        from_airport: str | None,
        to_airport: str | None,
        arrival: str | None = None,
        plane_type: str | None = None,
    ) -> None:
        self.departure = departure
        self.arrival = arrival
        self.duration = duration
        self.from_airport = from_airport
        self.to_airport = to_airport
        self.plane_type = plane_type


class _Itinerary:
    __slots__ = ("price", "flights", "airlines", "baggage_links", "insight")

    def __init__(self, price: int, flights: list[_Seg], airlines: list[str], baggage_links: dict[str, str] | None = None,
                 insight: dict[str, Any] | None = None) -> None:
        self.price = price
        self.flights = flights
        self.airlines = airlines
        # Airline name -> that airline's own baggage page. Google's data carries these links, not the allowance
        # itself: the weights and fees per fare are not in the response we read.
        self.baggage_links = baggage_links or {}
        # Google's own "usual price" for this exact trip (same for every itinerary on the page); see _insight.
        self.insight = insight


_IST = 19800  # seconds: Google stamps its daily price points at midnight Indian time


def _insight(payload: Any) -> dict[str, Any] | None:
    """Google's price insight for the trip on this page, from payload slot 5. Costs no request: it is on every page.

    Slot 5 holds, as [None, rupees] pairs: [1] the cheapest fare on the page, [2] the TYPICAL price for this trip, [3] the
    difference between them, [4] and [5] the low and high ends of the typical range. Its [10] is the trip's PRICE HISTORY:
    one [timestamp_ms, price] point a day for about the last 60 days, ending on the day the page was read. These are Google's
    figures for the same stop limit we asked for, so they compare like with like with the price we store.

    Returns {"typical", "low", "high", "history": {"start": "YYYY-MM-DD", "prices": [..]} | None} or None when the slot is
    missing or not in this shape. Never raises: an unfamiliar page just has no insight.
    """
    try:
        slot = payload[5] if len(payload) > 5 else None
        if not isinstance(slot, list) or len(slot) < 6:
            return None

        def rupees(i: int) -> int | None:
            x = slot[i]
            if isinstance(x, list) and len(x) > 1 and isinstance(x[1], (int, float)) and not isinstance(x[1], bool):
                return int(round(x[1]))
            return None

        typical, low, high = rupees(2), rupees(4), rupees(5)
        if typical is None or low is None or high is None or not (0 < low <= typical <= high):
            return None
        out: dict[str, Any] = {"typical": typical, "low": low, "high": high, "history": None}
        for item in slot[6:]:
            series = item[0] if isinstance(item, list) and item and isinstance(item[0], list) else None
            if not series or not isinstance(series[0], list) or len(series[0]) != 2:
                continue
            pts = [(int(a // 1000) + _IST) // 86400 for a, b in series if isinstance(a, (int, float)) and isinstance(b, (int, float))]
            prices = [int(b) for a, b in series if isinstance(a, (int, float)) and isinstance(b, (int, float))]
            if len(pts) >= 7 and len(pts) == len(prices) and all(b - a == 1 for a, b in zip(pts, pts[1:])):
                out["history"] = {"start": date.fromordinal(date(1970, 1, 1).toordinal() + pts[0]).isoformat(), "prices": prices}
            break
        return out
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _baggage_links(payload: Any) -> dict[str, str]:
    """Airline name -> baggage page, from payload[11]: [[code, name, url], ...]. Anything odd gives an empty map."""
    try:
        block = payload[11] if len(payload) > 11 else None
        return {
            str(row[1]): str(row[2])
            for row in (block or [])
            if isinstance(row, list) and len(row) >= 3 and isinstance(row[2], str) and row[2].startswith("http")
        }
    except (TypeError, IndexError):
        return {}


def _parse_page(html: str) -> list[_Itinerary]:
    """Every priced itinerary on a results page.

    This is the parser, not a fallback. The library's reads only payload[3]
    ("other flights"). When Google splits the list, payload[2] ("best
    flights") holds the rest — and on BLR->KUL 15-18 Nov, 5 Oct 2026, it held
    every non-stop, AirAsia at 29,828 included, while payload[3] held only the
    connections from 38,690 up. Reading one block is what published 61,372
    via Saigon on a route flown non-stop for half that.

    Also skips unpriced itineraries instead of failing the page (the library
    raises on one, losing every priced result with it), and returns [] for a
    page Google answered with no flights. Raises ValueError for a page with no
    data block at all, which is a block, not an answer.
    """
    from selectolax.lexbor import LexborHTMLParser

    node = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if node is None:
        # Not "no flights": the page has no data block at all. Raise so the
        # caller can tell this apart from a route that is genuinely empty.
        raise ValueError("no data block in response")
    raw = node.text().split("data:", 1)[1].rsplit(",", 1)[0]
    if raw.endswith("errorHasStatus: true"):
        return []
    payload = json.loads(raw)

    # A search with nothing to show (e.g. non-stop only on a route nobody
    # flies direct) sends both blocks as null. That is an answer — no flights
    # — not a broken page; the library crashes on it with TypeError, and it
    # used to be counted as unreadable, as if Google had blocked us.
    items: list[Any] = []
    for slot in (2, 3):
        block = payload[slot] if len(payload) > slot else None
        if block and block[0]:
            items.extend(block[0])
    if not items:
        if len(payload) < COMPLETE_PAYLOAD_MIN:
            raise Unanswered(f"no results in a {len(payload)}-slot payload")
        return []

    baggage_links = _baggage_links(payload)
    insight = _insight(payload)
    out: list[_Itinerary] = []
    for entry in items:
        try:
            box = entry[1]
            if not box or not isinstance(box[0], list) or len(box[0]) < 2:
                continue  # the unpriced itinerary that breaks the library
            price = box[0][1]
            if not isinstance(price, (int, float)) or price <= 0:
                continue
            flight = entry[0]
            segs: list[_Seg] = []
            for sf in flight[2]:
                segs.append(
                    _Seg(
                        departure=_clock(sf[8]),
                        arrival=_clock(sf[10]),
                        duration=sf[11],
                        from_airport=sf[3],  # indices mirror the library parser
                        to_airport=sf[6],
                        plane_type=sf[17] if len(sf) > 17 else None,
                    )
                )
            out.append(_Itinerary(int(round(price)), segs, list(flight[1] or []), baggage_links, insight))
        except (IndexError, TypeError, ValueError):
            continue  # one malformed itinerary must not cost the rest
    return out


def _describe(segments: list[Any]) -> list[dict[str, Any]]:
    """Each leg as a plain dict, in order.

    The site only ever showed a stop count and a total duration, which is
    enough to sort by but not enough to decide on: "1 stop" says nothing about
    whether the connection is in Bahrain at 3am. The payload already carries
    departure and arrival times, both airport codes and the aircraft on every
    leg, so they are kept rather than thrown away.

    Flight numbers and terminals are not here because Google does not send
    them on this endpoint — neither is recoverable, so neither is promised.
    """
    out: list[dict[str, Any]] = []
    for seg in segments:
        frm, to = _seg_airports(seg)
        out.append({
            "from": frm,
            "to": to,
            "departTime": _seg_time(seg, "departure"),
            "arriveTime": _seg_time(seg, "arrival"),
            "durationMinutes": getattr(seg, "duration", None) if isinstance(getattr(seg, "duration", None), int) else None,
            "aircraft": _seg_aircraft(seg),
        })
    return out


class RouteState:
    """What one route has taught us so far this pass.

    A route with no flights costs two requests per date pair for nothing, and a
    route with no non-stop service costs one. After DEAD_AFTER consecutive
    departure DATES with nothing the pass stops asking. Backing off a route
    Google is not answering is also the polite behaviour when the cause is a
    block rather than an empty route.

    Misses are counted per departure date, not per date pair. The pairs are
    sorted, so the first three are 3, 5 and 7 nights from the same day; a
    per-pair count wrote a route off after one departure, which kills every
    international route that does not fly on the 15th of this month.

    Days Google did not answer (Unanswered) count only for a route that has
    not priced this pass. The 5-6 Oct run had PNQ->RUN/MXP/KIX/FCO and HYD->RUN
    answer with a short page on every date of every month — Google's way of
    saying there is nothing on the route — and, never counted, they cost ~40
    requests each per pass. A route that has priced keeps the protection: a
    run of short pages there is Google, not the route (HYD->MUC, Jan 2027).
    """

    def __init__(self) -> None:
        self.empty_streak = 0
        self.silent_streak = 0
        self.nonstop_misses = 0
        self._dep: str | None = None
        self._dep_priced = False
        self._dep_nonstop = False
        self._dep_nonstop_asked = False
        self._dep_answered = False
        self._dep_failed = False
        self.ever_priced = False

    @property
    def dead(self) -> bool:
        if self.empty_streak >= DEAD_AFTER:
            return True
        return not self.ever_priced and self.empty_streak + self.silent_streak >= DEAD_AFTER

    @property
    def nonstop_dead(self) -> bool:
        return self.nonstop_misses >= DEAD_AFTER

    def record(self, dep: str, priced: bool, nonstop: bool, nonstop_asked: bool, answered: bool = True, failed: bool = False) -> None:
        """Note one date pair's outcome; streaks move when the departure day changes.

        A pair Google did not answer says nothing about the route: a day made
        only of those neither breaks nor extends the empty streak.
        """
        self.next_departure(dep)
        self._dep = dep
        self._dep_answered |= answered or priced
        self._dep_failed |= failed
        self._dep_priced |= priced
        self.ever_priced |= priced
        self._dep_nonstop |= nonstop
        self._dep_nonstop_asked |= nonstop_asked

    def _close_day(self) -> None:
        if self._dep is None:
            return
        if self._dep_priced:
            self.empty_streak = self.silent_streak = 0
        elif self._dep_answered:
            self.empty_streak += 1
        elif self._dep_failed:
            pass  # every request that day failed (timeout, CAPTCHA, unreadable): nothing learned about the route
        else:
            self.silent_streak += 1
        if self._dep_nonstop_asked:
            self.nonstop_misses = 0 if self._dep_nonstop else self.nonstop_misses + 1
        self._dep_priced = self._dep_nonstop = self._dep_nonstop_asked = self._dep_answered = self._dep_failed = False

    def next_departure(self, dep: str) -> None:
        """Called before pricing a pair, so a day's misses count before the dead check."""
        if self._dep is not None and dep != self._dep:
            self._close_day()
            self._dep = None


# Extra asks for an empty page on a route that has already priced this pass (see scrape_route).
EMPTY_RETRIES = int(os.environ.get("SCRAPE_EMPTY_RETRIES", "3"))

# Strictness of the fares we accept.
#   SCRAPE_HIDE_SELF_TRANSFER  (default ON)  leave out itineraries that are separate tickets or self-transfers. The cheapest
#       fare must be something one booking can buy. Measured 27 Nov 2026 (6 asks each, repeatable): BLR->DPS 49,136 became
#       51,810 (+5.4%) and BOM->DXB 35,932 became 36,629 (+1.9%); the cheaper fares were separate-ticket itineraries. It did
#       not change how often Google answers empty (same rate with and without). Set to 0 to go back.
#   SCRAPE_EXCLUDE_BASIC       (default off)  leave out basic-economy fares. Made no difference on the five routes tested.
HIDE_SELF_TRANSFER = os.environ.get("SCRAPE_HIDE_SELF_TRANSFER", "1") == "1"
EXCLUDE_BASIC = os.environ.get("SCRAPE_EXCLUDE_BASIC", "0") == "1"


def build_query(origin: Place, dest: Place, dep: str, ret: str, max_stops: int,
                hide_self_transfer: bool | None = None, exclude_basic: bool | None = None) -> Any:
    """The Google Flights query for one round trip. The two strictness flags default to the environment settings."""
    return ff.create_query(
        flights=[
            ff.FlightQuery(date=dep, from_airport=origin.code, to_airport=dest.code),
            ff.FlightQuery(date=ret, from_airport=dest.code, to_airport=origin.code),
        ],
        trip="round-trip",
        seat="economy",
        passengers=ff.Passengers(adults=1),
        currency="INR",
        language="en-US",
        max_stops=max_stops,
        hide_separate_and_self_transfer=HIDE_SELF_TRANSFER if hide_self_transfer is None else hide_self_transfer,
        exclude_basic_economy=EXCLUDE_BASIC if exclude_basic is None else exclude_basic,
    )


def _search(origin: Place, dest: Place, dep: str, ret: str, max_stops: int) -> list[Any] | None:
    """Priced itineraries Google returns for one date pair at one stop cap.

    [] means Google answered: no flights. None means it sent an early page (see
    Unanswered). SearchFailed is raised when the request itself failed (a
    timeout, a dropped connection, a CAPTCHA, an unreadable page). Neither may
    be read as an empty route. Before 27 Nov 2026 those failures returned [],
    so a failing request counted as "no flights" and three in a row wrote the
    route off.
    """
    STATS["requests"] += 1
    query = build_query(origin, dest, dep, ret, max_stops)

    # One retry. Failures here are mostly transient — a timeout, a dropped
    # connection, a page Google served in a shape nobody can read — and the
    # same query usually succeeds moments later. A pair that fails twice is
    # skipped rather than retried harder; hammering a failing route is how an
    # IP starts collecting CAPTCHAs.
    results: list[Any] = []
    for attempt in (0, 1):
        last = attempt == 1
        try:
            html = _fetch_html(query, _proxy_for(attempt))
        except _HttpTimeout:
            STATS["timeouts"] += 1
            _breaker_bad()
            if last:
                STATS["failed"] += 1
                print(f"      ! {origin.code}->{dest.code} {dep}: no answer in {REQUEST_TIMEOUT}s", flush=True)
                raise SearchFailed
            time.sleep(DELAY)
            continue
        except Exception as exc:  # noqa: BLE001 — one dead route must not end the run
            _breaker_bad()
            if last:
                STATS["unreadable"] += 1
                STATS["failed"] += 1
                print(f"      ! {origin.code}->{dest.code} {dep}: fetch failed ({type(exc).__name__})", flush=True)
                raise SearchFailed
            time.sleep(DELAY)
            continue

        if _is_captcha(html):
            STATS["captcha"] += 1
            _breaker_bad()
            if last:
                STATS["unreadable"] += 1
                STATS["failed"] += 1
                print(f"      ! {origin.code}->{dest.code} {dep}: CAPTCHA (Google is rate-limiting this IP)", flush=True)
                raise SearchFailed
            time.sleep(DELAY)
            continue

        try:
            results = _parse_page(html)
        except Unanswered as exc:
            _breaker_ok()  # a readable page, just an early one; not a block
            if last:
                STATS["unanswered"] += 1
                stops = "non-stop" if max_stops == 0 else f"up to {max_stops} stops"
                print(f"      ? {origin.code}->{dest.code} {dep}: unanswered ({stops}; {exc}); skipping, "
                      "not counting it as no flights", flush=True)
                return None
            time.sleep(DELAY)
            continue
        except Exception as exc:  # noqa: BLE001
            # "unreadable": a page with no usable data block, the one that
            # signals a block or a payload change. Worth one retry.
            _breaker_bad()
            if last:
                STATS["unreadable"] += 1
                STATS["failed"] += 1
                print(f"      ! {origin.code}->{dest.code} {dep}: unreadable ({type(exc).__name__})", flush=True)
                raise SearchFailed
            time.sleep(DELAY)
            continue
        _breaker_ok()
        if not results:
            # "empty": the page parsed and held no priced flight — an ordinary
            # route with no service. Asking again will not change it.
            STATS["empty"] += 1
            stops = "non-stop" if max_stops == 0 else f"up to {max_stops} stops"
            print(f"      - {origin.code}->{dest.code} {dep}: no flights ({stops})", flush=True)
            return []
        break

    priced = [r for r in results if isinstance(getattr(r, "price", None), (int, float)) and r.price > 0]
    sane = [r for r in priced if MIN_PRICE <= r.price <= MAX_PRICE]
    if len(sane) != len(priced):
        STATS["rejected_prices"] += len(priced) - len(sane)
        print(f"      ! {origin.code}->{dest.code} {dep}: dropped {len(priced) - len(sane)} "
              f"price(s) outside INR {MIN_PRICE:,}-{MAX_PRICE:,}", flush=True)
    return sane


def scrape_route(origin: Place, dest: Place, dep: str, ret: str, state: RouteState | None = None) -> dict[str, Any] | None:
    """Cheapest round-trip for one date pair, or None when there is nothing.

    One capped query by default. History: on 30 Sep 2026 BLR->KUL 15-18 Nov
    published 61,372 via Saigon while AirAsia flew it non-stop for ~30,000. A
    second, non-stop-only query was added to surface direct flights; the real
    cause turned out to be the "best flights" block nobody read (_parse_page).
    With it read, the capped page carries the non-stops too, and the extra
    query never beat it (nonstop_cheaper=0 over five origins, 5-6 Oct), so it
    is off unless SCRAPE_NONSTOP_QUERY=1.
    """
    state = state or RouteState()
    priced: list[Any] = []
    first = True
    nonstop_found = False
    nonstop_asked = False
    answered = False
    failed = False
    capped_empty = False
    cheapest: dict[int, int] = {}
    for cap in (sorted({0, MAX_STOPS}) if NONSTOP_QUERY else [MAX_STOPS]):
        if cap == 0 and state.nonstop_dead and MAX_STOPS != 0:
            STATS["skipped_nonstop"] += 1
            continue
        if not first:
            time.sleep(DELAY + random.uniform(0, DELAY * 0.4))
        first = False
        try:
            got = _search(origin, dest, dep, ret, cap)
        except SearchFailed:
            failed = True
            continue  # the request failed: no evidence either way
        if got is None:
            continue  # not answered: no evidence either way
        answered = True
        if cap == 0:
            nonstop_asked = True
            nonstop_found = bool(got)
        elif not got:
            capped_empty = True
        if got:
            cheapest[cap] = min(r.price for r in got)
        priced.extend(got)
    # Google sometimes sends a complete-looking page with no results for a
    # route that plainly has them — BLR->DEL and DEL->MAA, busy trunk routes,
    # came back "no flights (up to 2 stops)" on whole departure days in the 5-6
    # Oct passes. The page itself cannot be told from a real empty answer; the
    # context can. When the non-stop query found flights that same day, or the
    # route has priced earlier this pass, ask the capped query once more.
    # Without the non-stop query there is no same-day evidence, so every empty
    # capped answer gets one retry; a route with no service still dies after
    # DEAD_AFTER days, at one extra request per pair.
    if capped_empty and (nonstop_found or state.ever_priced or not NONSTOP_QUERY):
        # Live test, 27 Nov 2026: the same query on a route with fares answered price, price, price, empty, empty. An
        # empty page is a coin toss on such routes, not a verdict, and in a full pass only about half of the retried
        # empties come back priced. A route that has priced this pass is known to have service, so it gets up to
        # EMPTY_RETRIES more asks; a route that has never priced keeps the single retry (a real empty route would
        # just burn the extra requests).
        for _ in range(EMPTY_RETRIES if state.ever_priced else 1):
            STATS["empty_retried"] += 1
            time.sleep(DELAY * 2 + random.uniform(0, DELAY))
            try:
                again = _search(origin, dest, dep, ret, MAX_STOPS)
            except SearchFailed:
                failed, again = True, None
            if again:
                STATS["empty_recovered"] += 1
                print(f"      + {origin.code}->{dest.code} {dep}: capped query empty, then "
                      f"{len(again)} priced on retry", flush=True)
                answered = True
                cheapest[MAX_STOPS] = min(r.price for r in again)
                priced.extend(again)
                break
    # The non-stop query exists because the capped page seemed to hide direct
    # flights. With both result blocks read it should not: the capped page's
    # "best flights" carried every non-stop on BLR->KUL. Count the pairs where
    # the extra query still found something cheaper. A full pass with this at
    # zero means SCRAPE_MAX_STOPS's sibling query can go, halving the pass.
    if 0 in cheapest and MAX_STOPS in cheapest and MAX_STOPS != 0 and cheapest[0] < cheapest[MAX_STOPS]:
        STATS["nonstop_cheaper"] += 1
        print(f"      * {origin.code}->{dest.code} {dep}: non-stop query found INR {cheapest[0]:,}, "
              f"capped page only {cheapest[MAX_STOPS]:,}", flush=True)
    state.record(dep, bool(priced), nonstop_found, nonstop_asked and MAX_STOPS != 0, answered, failed)
    if not priced:
        return None
    best = min(priced, key=lambda r: r.price)

    segments = list(getattr(best, "flights", []) or [])
    out_segs, in_segs = _split_legs(segments, origin.code, dest.code)
    airlines = list(getattr(best, "airlines", []) or [])

    return {
        "price": int(round(best.price)),
        "outLegs": _describe(out_segs),
        "inLegs": _describe(in_segs),
        "outStops": max(len(out_segs) - 1, 0) if out_segs else None,
        "inStops": max(len(in_segs) - 1, 0) if in_segs else None,
        "outDuration": _sum_duration(out_segs),
        "inDuration": _sum_duration(in_segs),
        "airline": (airlines[0] if airlines else None) or "Multiple airlines",
        "baggage": [
            {"airline": name, "url": getattr(best, "baggage_links", {}).get(name)}
            for name in airlines
            if getattr(best, "baggage_links", {}).get(name)
        ],
        "insight": getattr(best, "insight", None),
    }


def adjusted_price(scraped: int) -> int:
    """The price that is stored and shown: the scraped price less PRICE_ADJUST."""
    return int(round(scraped * (1 - PRICE_ADJUST)))


def to_fare(origin: Place, dest: Place, dep: str, ret: str, fare: dict[str, Any], retrieved_at: str) -> dict[str, Any]:
    # The price is deliberately not part of the id: the same trip keeps the same id when its fare moves.
    ident = hashlib.sha1(f"gf|{origin.code}|{dest.code}|{dep}|{ret}".encode()).hexdigest()[:16]
    nights = (date.fromisoformat(ret) - date.fromisoformat(dep)).days
    deep_link = (
        "https://www.google.com/travel/flights?q="
        f"Flights%20to%20{dest.code}%20from%20{origin.code}%20on%20{dep}%20through%20{ret}"
    )
    return {
        "id": ident,
        "originSlug": origin.slug,
        "destinationSlug": dest.slug,
        "origin": origin.as_json(),
        "destination": dest.as_json(),
        "departureDate": dep,
        "returnDate": ret,
        "departureMonth": dep[:7],
        "nights": nights,
        "price": adjusted_price(fare["price"]),
        "scrapedPrice": fare["price"],
        "priceAdjustment": PRICE_ADJUST,
        "currency": "INR",
        # Unknown stays null rather than becoming 0. Defaulting to zero is how
        # "we could not read the legs" turned into "Direct" on the page, which
        # is a claim about someone's itinerary we had no basis for.
        "outbound": {
            "from": origin.code, "to": dest.code, "date": dep,
            "stops": fare["outStops"],
            "durationMinutes": fare["outDuration"],
            "legs": fare.get("outLegs") or [],
            "airlineName": fare["airline"],
        },
        "inbound": {
            "from": dest.code, "to": origin.code, "date": ret,
            "stops": fare["inStops"],
            "durationMinutes": fare["inDuration"],
            "legs": fare.get("inLegs") or [],
            "airlineName": fare["airline"],
        },
        "deepLink": deep_link,
        # Each airline's own baggage page, as Google lists it. The allowance itself is not in the data.
        "baggage": fare.get("baggage") or [],
        # Google's typical price, its typical range and about 60 days of this trip's daily price, all in Google's own
        # (unadjusted) rupees, so compare them with scrapedPrice, not with price.
        **({"insight": fare["insight"]} if fare.get("insight") else {}),
        "source": "google_flights",
        "retrievedAt": retrieved_at,
    }


# Progress report for the admin screen. Best effort: it never raises and never holds the scrape up for long, so a
# website outage cannot slow or stop scraping. One report a minute at most, plus one at each city boundary.
HOST = os.environ.get("SCRAPE_HOST") or socket.gethostname()
_HB = {"last": 0.0, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def heartbeat(body: dict[str, Any], dry_run: bool = False, force: bool = False) -> None:
    now = time.time()
    if dry_run or not SECRET or (not force and now - _HB["last"] < 60):
        return
    _HB["last"] = now
    payload = {"host": HOST, "passStartedAt": _HB["started"], **body}
    try:
        request = urllib.request.Request(
            f"{API_BASE}/api/scraper-status", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "x-fare-secret": SECRET}, method="POST")
        urllib.request.urlopen(request, timeout=8).close()
    except Exception:  # noqa: BLE001
        pass


def post_fares(origin_slug: str, fares: list[dict[str, Any]], dry_run: bool) -> bool:
    if dry_run:
        print(f"   [dry-run] would POST {len(fares)} fares for {origin_slug}", flush=True)
        return True
    if not SECRET:
        print("   ! FARE_INGEST_SECRET is not set; refusing to POST", flush=True)
        return False

    body = json.dumps({"originSlug": origin_slug, "fares": fares}).encode()
    request = urllib.request.Request(
        f"{API_BASE}/api/flight-fares",
        data=body,
        headers={"Content-Type": "application/json", "x-fare-secret": SECRET},
        method="POST",
    )
    for attempt, wait in enumerate((0, *POST_RETRY_WAITS)):
        if wait:
            print(f"   retrying POST in {wait}s", flush=True)
            time.sleep(wait)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return 200 <= response.status < 300
        except urllib.error.HTTPError as exc:
            print(f"   ! POST failed: HTTP {exc.code} {exc.read()[:160].decode(errors='replace')}", flush=True)
            if exc.code < 500:
                return False  # refused, not broken: sending it again changes nothing
        except Exception as exc:  # noqa: BLE001
            print(f"   ! POST failed: {type(exc).__name__}", flush=True)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origins", nargs="*", help="Origin slugs; default is all.")
    parser.add_argument("--dry-run", action="store_true", help="Price and print without writing.")
    parser.add_argument("--limit", type=int, default=0, help="Stop after N destinations per origin.")
    args = parser.parse_args()

    all_origins, dests = load_routes()
    # SCRAPE_ORIGINS lets one droplet take only some cities, so two droplets can share a pass.
    wanted = args.origins or [o.strip() for o in os.environ.get("SCRAPE_ORIGINS", "").split(",") if o.strip()]
    origins = [o for o in all_origins if not wanted or o.slug in wanted]
    if not origins:
        print(f"No matching origins. Known: {', '.join(o.slug for o in all_origins)}", file=sys.stderr)
        return 2

    adaptive = SEARCH_MODE != "grid"
    if adaptive:
        date_pairs = [(d, _return_date(d, PRIMARY_NIGHTS)) for d in coarse_dates()]
        months = sorted({dep[:7] for dep, _ in date_pairs})
        routes = len(origins) * max(0, len(dests) - 1)
        print(f"{len(origins)} origins x {len(dests)} destinations, two-step search: "
              f"{len(date_pairs)} dates at {PRIMARY_NIGHTS} nights, then {', '.join(str(n) for n in NIGHTS_LIST if n != PRIMARY_NIGHTS)} nights on each month's cheapest date")
        print(f"months: {', '.join(months)}")
        print(f"~{estimate_requests(routes, [d for d, _ in date_pairs])} requests at most, ~{DELAY}s apart"
              f"{' via ' + str(len(PROXY_URLS)) + ' proxies' if PROXY_URLS else ' direct'}\n", flush=True)
    else:
        date_pairs = sample_dates()
        months = sorted({dep[:7] for dep, _ in date_pairs})
        print(f"{len(origins)} origins x {len(dests)} destinations x {len(date_pairs)} date pairs "
              f"(trip lengths: {', '.join(str(n) for n in NIGHTS_LIST)} nights)")
        print(f"months: {', '.join(months)}")
        print(f"~{len(origins) * len(dests) * len(date_pairs)} requests, ~{DELAY}s apart"
              f"{' via ' + str(len(PROXY_URLS)) + ' proxies' if PROXY_URLS else ' direct'}\n", flush=True)

    started = time.time()
    report: dict[str, Any] = {"startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "origins": {}, "blocked": False}
    try:
        _run_origins(origins, dests, date_pairs, args, report)
        heartbeat({"state": "idle", "cities": [o.slug for o in origins], "city": None, "done": 0, "total": 0, "destination": None}, args.dry_run, force=True)
    except Blocked:
        report["blocked"] = True
    report["seconds"] = int(time.time() - started)
    report["stats"] = dict(STATS)
    try:
        with open(os.path.join(HERE, "last_pass.json"), "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    except OSError:
        pass
    print(f"done in {report['seconds']}s | requests={STATS['requests']} "
          f"skipped_dead_routes={STATS['skipped_dead']} skipped_nonstop={STATS['skipped_nonstop']} "
          f"unreadable={STATS['unreadable']} empty={STATS['empty']} timeouts={STATS['timeouts']} "
          f"rejected_prices={STATS['rejected_prices']} failed={STATS['failed']} captcha={STATS['captcha']} "
          f"nonstop_cheaper={STATS['nonstop_cheaper']} unanswered={STATS['unanswered']} "
          f"empty_retried={STATS['empty_retried']} empty_recovered={STATS['empty_recovered']}" + (" BLOCKED" if report["blocked"] else ""))
    return 3 if report["blocked"] else 0


def _run_origins(origins: list[Place], dests: list[Place], date_pairs: list[tuple[str, str]],
                 args: argparse.Namespace, report: dict[str, Any]) -> None:
    for origin in origins:
        print(f"[{origin.slug}] {origin.code}", flush=True)
        fares: list[dict[str, Any]] = []
        held: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        sent_before, failed_before = STATS["requests"], STATS["failed"]
        targets = [d for d in dests if d.code != origin.code and (origin.code, d.code) not in SKIP_ROUTES]
        if args.limit:
            targets = targets[: args.limit]

        def record(dest: Place, found: list[tuple[str, str, dict[str, Any]]]) -> None:
            if found:
                retrieved = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                for dep, ret, fare in found:
                    fares.append(to_fare(origin, dest, dep, ret, fare, retrieved))
                cheapest = min(found, key=lambda f: f[2]["price"])
                got = sorted({dep[:7] for dep, _, _ in found})
                print(f"   {dest.code} {len(found)} fares over {', '.join(got)} "
                      f"| cheapest {cheapest[0]} INR {cheapest[2]['price']:,}", flush=True)
            else:
                print(f"   {dest.code} — nothing", flush=True)

        second_chance: list[Place] = []
        pass_cities = [o.slug for o in origins]
        beat = {"state": "running", "cities": pass_cities, "city": origin.slug, "total": len(targets), "failed": 0}
        heartbeat({**beat, "done": 0, "destination": None}, args.dry_run, force=True)
        for i, dest in enumerate(targets):
            heartbeat({**beat, "done": i, "destination": dest.code, "requests": STATS["requests"], "failed": STATS["failed"]}, args.dry_run)
            found: list[tuple[str, str, dict[str, Any]]] = []
            state = RouteState()
            if SEARCH_MODE != "grid":
                found = scrape_destination(origin, dest, [dep for dep, _ in date_pairs], state)
                if state.dead:
                    # Is this route dead, or is Google in an empty spell? Ask the canary; while it is empty, wait.
                    waited = 0
                    while waited < WAVE_MAX and not google_is_answering(origin, dests, [dep for dep, _ in date_pairs]):
                        waited += 1
                        print(f"   Google is answering 'no flights' to a busy route too: waiting {WAVE_PAUSE // 60} min "
                              f"({waited}/{WAVE_MAX}) before judging {dest.code}", flush=True)
                        time.sleep(WAVE_PAUSE)
                    if waited:
                        state = RouteState()
                        found = scrape_destination(origin, dest, [dep for dep, _ in date_pairs], state)
                    # Still dead with a healthy canary: asked once more at the end of the city, then written off.
                    if state.dead:
                        second_chance.append(dest)
                        held[dest.code] = found
                        continue
                date_pairs_for_loop: list[tuple[str, str]] = []
            else:
                date_pairs_for_loop = date_pairs
            for n, (dep, ret) in enumerate(date_pairs_for_loop):
                state.next_departure(dep)
                if state.dead:
                    left = len(date_pairs) - n
                    STATS["skipped_dead"] += left
                    print(f"   {dest.code} — no fares on {DEAD_AFTER} departure dates running, skipping {left} more", flush=True)
                    break
                fare = scrape_route(origin, dest, dep, ret, state)
                breaker_check()
                time.sleep(DELAY + random.uniform(0, DELAY * 0.4))
                if fare:
                    found.append((dep, ret, fare))
            record(dest, found)

        for dest in second_chance:
            print(f"   {dest.code} — asking again, it was written off earlier", flush=True)
            again = scrape_destination(origin, dest, [dep for dep, _ in date_pairs], RouteState())
            record(dest, again if len(again) > len(held[dest.code]) else held[dest.code])

        sent = STATS["requests"] - sent_before
        failed = STATS["failed"] - failed_before
        if sent and failed / sent > ORIGIN_MAX_FAIL:
            report["origins"][origin.slug] = {"fares": len(fares), "stored": False, "withheld": True,
                                              "failed": failed, "requests": sent}
            print(f"   -> {failed} of {sent} queries failed ({failed / sent:.0%}, limit {ORIGIN_MAX_FAIL:.0%}): "
                  "withholding this origin, stored fares untouched\n", flush=True)
        elif fares:
            ok = post_fares(origin.slug, fares, args.dry_run)
            report["origins"][origin.slug] = {"fares": len(fares), "stored": ok}
            print(f"   -> {len(fares)} fares, stored={ok}\n", flush=True)
            heartbeat({**beat, "state": "running", "done": len(targets), "destination": None, "lastStored": {"city": origin.slug, "fares": len(fares), "ok": ok}}, args.dry_run, force=True)
        else:
            # Leaves the previous fares in place. An outage must look like stale
            # prices, never like no flights.
            print("   -> nothing usable; leaving stored fares alone\n", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())


# Deploy check 2: pushing this file copies it to both droplets.
