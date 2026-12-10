"""transit arrivals on an Inky pHAT e-ink display."""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import itertools
import json
import time
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont

class Stop(NamedTuple):
    line: str
    direction: str   # N/S/E/W
    agency: str      # 511 agency code; SF = Muni, BA = BART, etc. Full list:
                     # https://api.511.org/transit/operators?api_key=KEY&format=json
                     # (endpoint docs: https://511.org/open-data/transit)
    stop_code: str   # from 511's /transit/stops and /transit/patterns


# Stops are listed in a JSON file (default stops.json, kept out of git); see
# example.json. Each entry has line, direction, agency and stop_code, plus an
# optional name for your own reference.
STOPS_FILE = "stops.json"

# 511 allows 60 requests an hour and each stop is one request, so every stop
# adds a minute to the refresh interval: 6 stops refresh every 6 minutes.
SECONDS_PER_STOP = 60
# A stop whose requests keep failing shows "no data" once its last good
# predictions are this old.
STALE_AFTER = dt.timedelta(minutes=15)
TIMEZONE = ZoneInfo("America/Los_Angeles")
MAX_TIMES = 3   # arrival times shown per row

# Decoration for the space right of the times. See assets/LICENSE.md.
PICTURE = Path(__file__).parent / "assets" / "cable-car.png"

# The Inky pHAT is 250x122 (SSD1608) or 212x104 (older). Used for --preview;
# on the Pi the size comes from the display.
PREVIEW_SIZE = (250, 122)

API_URL = "https://api.511.org/transit/StopMonitoring"

# --- data -----------------------------------------------------------------


class Row(NamedTuple):
    line: str
    direction: str
    times: list[str] | None   # formatted arrival times; None = no data


def load_api_key(path="apikey"):
    with open(path) as f:
        key = f.read().strip()
    # Accept a pasted "api_key=..." line as well as the bare key.
    return key.split("=", 1)[-1].strip()


def load_stops(path=STOPS_FILE):
    with open(path) as f:
        entries = json.load(f)
    stops = []
    for i, e in enumerate(entries):
        try:
            stops.append(Stop(str(e["line"]), e["direction"], e["agency"],
                              str(e["stop_code"])))
        except (KeyError, TypeError):
            raise SystemExit(f"{path}: stop {i + 1} needs line, direction, "
                             "agency and stop_code") from None
    if not stops:
        raise SystemExit(f"{path}: no stops listed")
    return stops


def fetch_arrivals(api_key, stop):
    """Predicted arrival times (aware datetimes, sorted) of stop.line at stop."""
    resp = requests.get(
        API_URL,
        params={"api_key": api_key, "agency": stop.agency,
                "stopCode": stop.stop_code, "format": "json"},
        timeout=15,
    )
    resp.raise_for_status()
    # 511 prefixes its JSON with a UTF-8 BOM, which breaks resp.json().
    data = json.loads(resp.content.decode("utf-8-sig"))

    # A single delivery sometimes comes back as an object, not a list.
    delivery = data["ServiceDelivery"]["StopMonitoringDelivery"]
    if isinstance(delivery, list):
        delivery = delivery[0]

    times = []
    for visit in delivery.get("MonitoredStopVisit", []):
        journey = visit["MonitoredVehicleJourney"]
        if journey.get("LineRef") != stop.line:
            continue
        call = journey["MonitoredCall"]
        when = (call.get("ExpectedArrivalTime") or call.get("ExpectedDepartureTime")
                or call.get("AimedArrivalTime"))
        if when:
            times.append(dt.datetime.fromisoformat(when.replace("Z", "+00:00")))
    return sorted(times)


def clock(t):
    return t.astimezone(TIMEZONE).strftime("%-I:%M")


class Board:
    """Turns fetched predictions into screen rows, riding out failed requests.

    A stop whose request fails keeps its last good predictions (minus the
    ones that have passed) for up to STALE_AFTER, then shows "no data".
    """

    def __init__(self, api_key, stops):
        self.api_key = api_key
        self.stops = stops
        self.last_good = {}   # stop -> (arrival times, when fetched)

    def refresh(self, now):
        rows = []
        for stop in self.stops:
            try:
                self.last_good[stop] = (fetch_arrivals(self.api_key, stop), now)
            except Exception as e:   # any failure: fall back to the last good data
                print(f"{stop.line} {stop.direction}: {e}")
            times, fetched_at = self.last_good.get(stop, (None, None))
            if times is None or now - fetched_at > STALE_AFTER:
                shown = None
            else:
                shown = [clock(t) for t in times if t >= now][:MAX_TIMES]
            rows.append(Row(stop.line, stop.direction, shown))
        return rows

# --- drawing --------------------------------------------------------------

# Indexes into the Inky palette. ACCENT is red or yellow depending on the hat.
WHITE, BLACK, ACCENT = 0, 1, 2
# Only used when saving the preview PNG; the Inky reads the indexes.
PREVIEW_PALETTE = [255, 255, 255, 0, 0, 0, 200, 0, 0]

TITLE = "transit tracker"
HEADER_H = 17
MARGIN = 4


@functools.cache
def load_font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    try:
        return ImageFont.truetype(name, size)
    except OSError:
        return ImageFont.load_default(size=size)


@functools.cache
def load_picture(path):
    return Image.open(path).convert("L")


def draw_header(draw, width, updated_at):
    """The title, the time of the last change and a black-and-accent rule."""
    mid = HEADER_H // 2
    draw.text((MARGIN, mid), TITLE, anchor="lm",
              font=load_font(11, bold=True), fill=BLACK)
    draw.text((width - MARGIN, mid), clock(updated_at), anchor="rm",
              font=load_font(10), fill=BLACK)
    draw.line((MARGIN, HEADER_H - 1, width - MARGIN, HEADER_H - 1), fill=BLACK)
    draw.line((MARGIN, HEADER_H, width - MARGIN, HEADER_H), fill=ACCENT)


def draw_badge(draw, line, cx, cy, size):
    """Muni-style line badge: a circle for Metro letters, a rounded tab for buses."""
    r = size // 2
    box = (cx - r, cy - r, cx + r, cy + r)
    if line.isalpha():
        draw.ellipse(box, fill=ACCENT)
    else:
        draw.rounded_rectangle(box, radius=4, fill=ACCENT)
    draw.text((cx, cy + 1), line, anchor="mm",
              font=load_font(size - 9, bold=True), fill=WHITE)


def draw_dotted(draw, x0, x1, y):
    for x in range(int(x0), int(x1), 3):
        draw.point((x, y), fill=BLACK)


def draw_picture(img, path, box, color=BLACK):
    """Fit a grayscale picture into box, bottom-centred, in a single ink color."""
    x0, y0, x1, y1 = box
    if x1 - x0 < 30:
        return
    pic = load_picture(path)
    scale = min((x1 - x0) / pic.width, (y1 - y0) / pic.height)
    pic = pic.resize((int(pic.width * scale), int(pic.height * scale)), Image.LANCZOS)
    mask = pic.point(lambda v: 255 if v < 128 else 0, "1")   # dark pixels = ink
    img.paste(color, (x0 + (x1 - x0 - pic.width) // 2, y1 - pic.height), mask)


def render(rows, size, updated_at):
    """One group per line: a badge, then one row of arrival times per direction."""
    w, h = size
    img = Image.new("P", size, WHITE)
    img.putpalette(PREVIEW_PALETTE)
    draw = ImageDraw.Draw(img)
    draw_header(draw, w, updated_at)

    groups = [(line, list(rs)) for line, rs in itertools.groupby(rows, lambda r: r.line)]

    # Layout, with a tighter variant for the 212x104 screen.
    small = h < 115
    body_top = HEADER_H + 2
    group_h = (h - body_top) / len(groups)
    badge = min(26, int(group_h) - 6)
    dir_x = MARGIN + badge + 8           # direction letter column
    dir_font = load_font(10 if small else 11, bold=True)
    next_font = load_font(11 if small else 12, bold=True)
    time_font = load_font(11 if small else 12)
    # Times are right-aligned in columns wide enough for the widest one, so
    # "9:57" and "10:08" line up on the colon instead of colliding.
    gap = 4 if small else 6
    first_w = next_font.getlength("12:59")
    time_w = time_font.getlength("12:59") + gap
    times_x = dir_x + 14                 # left edge of the first time column
    times_end = round(times_x + first_w + (MAX_TIMES - 1) * time_w)

    for g, (line, group) in enumerate(groups):
        top = body_top + g * group_h
        if g:
            draw_dotted(draw, MARGIN, times_end, round(top))
        draw_badge(draw, line, MARGIN + badge // 2, round(top + group_h / 2), badge)

        row_h = group_h / len(group)
        for r, row in enumerate(group):
            y = round(top + row_h * (r + 0.5))
            draw.text((dir_x + 5, y), row.direction, anchor="mm",
                      font=dir_font, fill=ACCENT)
            if not row.times:
                text = "no data" if row.times is None else "—"
                draw.text((times_x, y), text, anchor="lm", font=time_font, fill=BLACK)
            for j, t in enumerate(row.times or []):
                right = times_x + first_w + j * time_w
                draw.text((right, y), t, anchor="rm",
                          font=next_font if j == 0 else time_font, fill=BLACK)

    draw_picture(img, PICTURE, (times_end + 10, HEADER_H + 6, w - 6, h - 6))
    return img

# --- display --------------------------------------------------------------


def init_display():
    from inky.auto import auto   # imported here so --preview works off the Pi
    display = auto()
    display.set_border(display.WHITE)
    return display


def show(display, img):
    display.set_image(img)
    display.show()

# --- main -----------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true",
                        help="write preview.png once instead of drawing to the Inky")
    parser.add_argument("--once", action="store_true", help="draw once and exit")
    parser.add_argument("--stops", default=STOPS_FILE,
                        help=f"JSON file listing the stops (default {STOPS_FILE})")
    args = parser.parse_args()

    stops = load_stops(args.stops)
    board = Board(load_api_key(), stops)

    if args.preview:
        now = dt.datetime.now(dt.timezone.utc)
        render(board.refresh(now), PREVIEW_SIZE, now).convert("RGB").save("preview.png")
        print("wrote preview.png")
        return

    display = init_display()
    size = (display.WIDTH, display.HEIGHT)
    shown = None
    while True:
        now = dt.datetime.now(dt.timezone.utc)
        rows = board.refresh(now)
        # Redraw only on a visible change, so the header time is when the
        # arrivals last changed, not when they were last checked.
        if rows != shown:
            show(display, render(rows, size, now))
            shown = rows
        if args.once:
            break
        time.sleep(SECONDS_PER_STOP * len(stops))


if __name__ == "__main__":
    main()
