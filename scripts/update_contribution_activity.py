from __future__ import annotations

import calendar
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageColor, ImageDraw, ImageFont


LOGIN = "oliolaDEV"
TOKEN_ENV = "PROFILE_ACTIVITY_READ_TOKEN"
PROFILE_TIMEZONE = ZoneInfo("Europe/Berlin")
API_ROOT = "https://api.github.com"
USER_AGENT = "oliolaDEV-profile-contribution-activity"
NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
PARTS = (("Morning", "06-12"), ("Daytime", "12-18"), ("Evening", "18-24"), ("Night", "00-06"))
PALETTES = {
    "dark": ("#111926", "#344256", "#eff5ff", "#aab9cd", "#19273a", "#41c5bb", "#1d2b3d"),
    "light": ("#f7fafc", "#bac8d6", "#172742", "#51647a", "#e5eef6", "#087d80", "#e2ebf4"),
}
SCALE = 2
PANEL_WIDTH = 354
PANEL_HEIGHT = 359
PANEL_GAP = 12
COLUMN_CENTERS = (76, 134, 192, 250, 312)


class ContributionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.heading_parts: list[str] = []
        self.cells: dict[str, date] = {}
        self.tooltips: dict[str, list[str]] = {}
        self.in_heading = False
        self.tooltip_target: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "h2" and attributes.get("id") == "js-contribution-activity-description":
            self.in_heading = True
        if tag == "td" and attributes.get("data-date"):
            cell_id = attributes.get("id")
            if cell_id:
                self.cells[cell_id] = date.fromisoformat(str(attributes["data-date"]))
        if tag == "tool-tip" and attributes.get("for") in self.cells:
            self.tooltip_target = str(attributes["for"])
            self.tooltips.setdefault(self.tooltip_target, [])

    def handle_endtag(self, tag: str) -> None:
        if tag == "h2":
            self.in_heading = False
        if tag == "tool-tip":
            self.tooltip_target = None

    def handle_data(self, data: str) -> None:
        if self.in_heading:
            self.heading_parts.append(data)
        if self.tooltip_target:
            self.tooltips[self.tooltip_target].append(data)

    def contribution_days(self) -> dict[date, int]:
        results: dict[date, int] = {}
        for cell_id, day in self.cells.items():
            tooltip = " ".join(self.tooltips.get(cell_id, [])).strip()
            match = re.search(r"\b(no|[\d,]+) contributions?\b", tooltip, re.IGNORECASE)
            if not match:
                raise RuntimeError(f"Could not read the public contribution count for {day}.")
            value = 0 if match.group(1).lower() == "no" else int(match.group(1).replace(",", ""))
            if day in results:
                raise RuntimeError(f"GitHub returned a duplicate contribution date: {day}.")
            results[day] = value
        return results


def request_bytes(url: str, headers: dict[str, str] | None = None, attempts: int = 4) -> bytes:
    for attempt in range(attempts):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read().decode("utf-8", errors="replace"))
                message = str(payload.get("message", ""))
            except json.JSONDecodeError:
                message = ""
            retry_after = error.headers.get("Retry-After")
            remaining = error.headers.get("X-RateLimit-Remaining")
            is_rate_limited = error.code == 429 or "rate limit" in message.lower()
            if is_rate_limited and retry_after and retry_after.isdigit():
                delay = int(retry_after)
            elif is_rate_limited and remaining == "0":
                reset_at = int(error.headers.get("X-RateLimit-Reset", "0"))
                delay = max(2, reset_at - int(time.time()) + 2)
            elif is_rate_limited:
                delay = 60 * (2**attempt)
            elif error.code in (500, 502, 503, 504):
                delay = min(5 * (2**attempt), 60)
            else:
                detail = f": {message}" if message else ""
                raise RuntimeError(f"GitHub returned HTTP {error.code} while reading activity data{detail}.") from None
            if attempt == attempts - 1:
                raise RuntimeError(f"GitHub kept rate limiting the activity update (HTTP {error.code}).") from None
            print(f"GitHub rate limit reached; retrying in {delay} seconds.", file=sys.stderr, flush=True)
            time.sleep(delay)
        except urllib.error.URLError as error:
            if attempt == attempts - 1:
                raise RuntimeError("Could not reach GitHub to update contribution activity.") from error
            time.sleep(2**attempt)
    raise RuntimeError("Could not complete the GitHub request.")


def fetch_calendar(end: date) -> tuple[dict[date, int], int, date, date]:
    url = f"https://github.com/users/{LOGIN}/contributions"
    document = request_bytes(url, {"Accept": "text/html", "Cache-Control": "no-cache"}).decode("utf-8", errors="replace")
    parser = ContributionParser()
    parser.feed(document)
    days = parser.contribution_days()
    if not days:
        raise RuntimeError("GitHub returned an incomplete public contribution calendar.")
    start = min(days)
    calendar_end = max(days)
    expected_start = end - timedelta(days=365)
    if calendar_end != end or not expected_start - timedelta(days=6) <= start <= expected_start:
        raise RuntimeError("GitHub returned an incomplete public contribution calendar.")
    expected_dates = {start + timedelta(days=offset) for offset in range((calendar_end - start).days + 1)}
    if set(days) != expected_dates:
        raise RuntimeError("GitHub returned an incomplete public contribution calendar.")
    heading = html.unescape(" ".join(parser.heading_parts))
    total_match = re.search(r"([\d,]+)\s+contributions?", heading, re.IGNORECASE)
    if not total_match:
        raise RuntimeError("Could not read the total from GitHub's public contribution calendar.")
    total = int(total_match.group(1).replace(",", ""))
    if sum(days.values()) != total:
        raise RuntimeError("The public contribution calendar total does not match its daily counts.")
    return days, total, start, calendar_end


def month_ranges(start: date, end: date) -> list[tuple[date, date]]:
    ranges: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        last_day = calendar.monthrange(cursor.year, cursor.month)[1]
        range_end = min(date(cursor.year, cursor.month, last_day), end)
        ranges.append((cursor, range_end))
        cursor = range_end + timedelta(days=1)
    return ranges


def search_request(first: date, last: date, page: int, token: str) -> dict:
    time.sleep(4)
    query = f"author:{LOGIN} author-date:{first.isoformat()}..{last.isoformat()}"
    params = urllib.parse.urlencode({"q": query, "per_page": 100, "page": page})
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    response = request_bytes(f"{API_ROOT}/search/commits?{params}", headers)
    try:
        return json.loads(response)
    except json.JSONDecodeError as error:
        raise RuntimeError("GitHub returned an unreadable commit search response.") from error


def collect_commit_range(first: date, last: date, token: str, depth: int = 0) -> list[dict]:
    if depth > 16:
        raise RuntimeError("Could not split commit search results into complete date ranges.")
    first_page = search_request(first, last, 1, token)
    total = int(first_page.get("total_count", 0))
    if total > 1000 or first_page.get("incomplete_results"):
        if first == last:
            raise RuntimeError(f"GitHub could not return complete commit results for {first}.")
        midpoint = first + timedelta(days=(last - first).days // 2)
        return collect_commit_range(first, midpoint, token, depth + 1) + collect_commit_range(
            midpoint + timedelta(days=1), last, token, depth + 1
        )

    commits = list(first_page.get("items", []))
    page_count = (total + 99) // 100
    for page in range(2, page_count + 1):
        commits.extend(search_request(first, last, page, token).get("items", []))
    if len(commits) != total:
        if first == last:
            raise RuntimeError(f"GitHub returned incomplete commit results for {first}.")
        midpoint = first + timedelta(days=(last - first).days // 2)
        return collect_commit_range(first, midpoint, token, depth + 1) + collect_commit_range(
            midpoint + timedelta(days=1), last, token, depth + 1
        )
    return commits


def fetch_commit_stats(start: date, end: date, token: str) -> dict:
    query_start = start - timedelta(days=1)
    query_end = end + timedelta(days=1)
    results: list[dict] = []
    for first, last in month_ranges(query_start, query_end):
        results.extend(collect_commit_range(first, last, token))

    weekdays = [0] * 7
    dayparts = [[0] * len(PARTS) for _ in NAMES]
    seen: set[str] = set()
    for item in results:
        sha = str(item.get("sha", ""))
        author_date = item.get("commit", {}).get("author", {}).get("date")
        if not sha or not author_date or sha in seen:
            continue
        committed_at = datetime.fromisoformat(author_date.replace("Z", "+00:00")).astimezone(PROFILE_TIMEZONE)
        commit_day = committed_at.date()
        if not start <= commit_day <= end:
            continue
        seen.add(sha)
        weekdays[commit_day.weekday()] += 1
        hour = committed_at.hour
        part = 3 if hour < 6 else 0 if hour < 12 else 1 if hour < 18 else 2
        dayparts[commit_day.weekday()][part] += 1

    return {"weekdays": weekdays, "dayparts": dayparts, "commits": len(seen)}


def font_path(bold: bool) -> Path:
    candidates = (
        [Path("C:/Windows/Fonts/segoeuib.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]
        if bold
        else [Path("C:/Windows/Fonts/segoeui.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise RuntimeError("A supported system font was not found for the activity image.")


def date_label(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def shift_month(day: date, offset: int) -> date:
    month_index = day.year * 12 + day.month - 1 + offset
    year, month = divmod(month_index, 12)
    return date(year, month + 1, 1)


def month_labels(last: date) -> list[str]:
    firsts = [shift_month(last.replace(day=1), -12), shift_month(last.replace(day=1), -8),
              shift_month(last.replace(day=1), -5), shift_month(last.replace(day=1), -2)]
    lasts = [shift_month(last.replace(day=1), -9), shift_month(last.replace(day=1), -6),
             shift_month(last.replace(day=1), -3), last.replace(day=1)]
    return [f"{first:%b}-{end:%b}" for first, end in zip(firsts, lasts)]


def build_contribution_rows(days: dict[date, int], last: date) -> list[list[int]]:
    rows = [[0] * 4 for _ in NAMES]
    for day, count in days.items():
        month_age = (last.year - day.year) * 12 + last.month - day.month
        bucket = max(0, 3 - month_age // 3)
        rows[day.weekday()][bucket] += count
    return rows


def luminance(color: tuple[int, int, int]) -> float:
    channels = [value / 255 for value in color]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    return sum(channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def draw_panel(palette: tuple[str, ...], title: str, count_label: str, note: str,
               labels: list[tuple[str, str]], rows: list[list[int]]) -> Image.Image:
    bg, border, fg, muted, low, high, total_fill = palette
    image = Image.new("RGBA", (PANEL_WIDTH * SCALE, PANEL_HEIGHT * SCALE))
    draw = ImageDraw.Draw(image)
    maximum = max((value for row in rows for value in row), default=0) or 1
    low_rgb, high_rgb = map(ImageColor.getrgb, (low, high))

    def box(x: int, y: int, width: int, height: int, radius: int, fill: str | tuple[int, int, int], outline=None) -> None:
        draw.rounded_rectangle(((x * SCALE, y * SCALE), ((x + width) * SCALE, (y + height) * SCALE)),
                               radius * SCALE, fill=fill, outline=outline, width=SCALE)

    def text(x: int, y: int, value: str | int, size: int, fill: str, bold: bool = False,
             anchor: str = "mm") -> None:
        draw.text((x * SCALE, y * SCALE), str(value), fill=fill, anchor=anchor,
                  font=ImageFont.truetype(str(font_path(bold)), size * SCALE))

    def rule(y: int) -> None:
        draw.line((15 * SCALE, y * SCALE, 339 * SCALE, y * SCALE), fill=border, width=SCALE)

    box(1, 1, PANEL_WIDTH - 2, PANEL_HEIGHT - 2, 13, bg, border)
    text(15, 22, title, 15, fg, True, "lm")
    text(15, 48, count_label, 23, fg, True, "lm")
    text(15, 71, note, 11, muted, anchor="lm")
    rule(87)
    text(15, 108, "Day", 12, fg, True, "lm")
    for x, (label, hours) in zip(COLUMN_CENTERS, [*labels, ("Total", "")]):
        text(x, 101 if hours else 108, label, 12, fg, True)
        if hours:
            text(x, 116, hours, 10, muted)

    for row_index, (name, row) in enumerate(zip(NAMES, rows)):
        y = 129 + 28 * row_index
        text(15, y + 11, name, 13, fg, True, "lm")
        for x, count in zip(COLUMN_CENTERS, row):
            fraction = (count / maximum) ** 0.85 if count else 0
            fill = tuple(round(a + (b - a) * fraction) for a, b in zip(low_rgb, high_rgb))
            ink = "#0b1525" if (luminance(fill) + 0.05) / (luminance((11, 21, 37)) + 0.05) >= 4.5 else "#ffffff"
            box(x - 25, y, 50, 22, 5, fill)
            text(x, y + 11, count, 13, ink, True)
        box(COLUMN_CENTERS[-1] - 25, y, 50, 22, 5, total_fill)
        text(COLUMN_CENTERS[-1], y + 11, sum(row), 13, fg, True)

    rule(326)
    text(15, 342, "Total", 13, fg, True, "lm")
    subtotals = [sum(column) for column in zip(*rows)]
    for x, count in zip(COLUMN_CENTERS, [*subtotals, sum(subtotals)]):
        text(x, 342, f"{count:,}", 14, fg, True)
    return image


def render_images(repo: Path, start: date, end: date, contributions: dict[date, int],
                  contribution_total: int, commits: dict) -> str:
    assets = repo / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    contribution_rows = build_contribution_rows(contributions, end)
    if sum(map(sum, contribution_rows)) != contribution_total:
        raise RuntimeError("The monthly contribution chart does not match the calendar total.")
    if list(map(sum, commits["dayparts"])) != commits["weekdays"]:
        raise RuntimeError("The commit chart weekday totals do not match its time-of-day data.")
    if sum(commits["weekdays"]) != commits["commits"]:
        raise RuntimeError("The commit chart total does not match its weekday counts.")

    for theme, palette in PALETTES.items():
        left = draw_panel(palette, "Contributions by month", f"{contribution_total:,} contributions",
                          f"{date_label(start)} to {date_label(end)}",
                          [(label, "") for label in month_labels(end)], contribution_rows)
        right = draw_panel(palette, "Commits by time of day", f"{commits['commits']:,} commits",
                           f"{date_label(start)} to {date_label(end)} · Berlin local time",
                           list(PARTS), commits["dayparts"])
        desktop = Image.new("RGBA", ((2 * PANEL_WIDTH + PANEL_GAP) * SCALE, PANEL_HEIGHT * SCALE))
        desktop.paste(left, (0, 0))
        desktop.paste(right, ((PANEL_WIDTH + PANEL_GAP) * SCALE, 0))
        mobile = Image.new("RGBA", (PANEL_WIDTH * SCALE, (2 * PANEL_HEIGHT + PANEL_GAP) * SCALE))
        mobile.paste(left, (0, 0))
        mobile.paste(right, (0, (PANEL_HEIGHT + PANEL_GAP) * SCALE))
        desktop.save(assets / f"activity-overview-desktop-{theme}.png", optimize=True)
        mobile.save(assets / f"activity-overview-mobile-{theme}.png", optimize=True)

    fingerprint_data = {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "contributions": sorted((day.isoformat(), value) for day, value in contributions.items()),
        "commits": commits,
    }
    return hashlib.sha256(json.dumps(fingerprint_data, separators=(",", ":")).encode()).hexdigest()[:12]


def update_readme(repo: Path, fingerprint: str, start: date, end: date, contribution_total: int,
                  commit_total: int) -> None:
    readme = repo / "README.md"
    content = readme.read_text(encoding="utf-8")
    heading = "## Contribution Activity"
    if content.count(heading) != 1:
        raise RuntimeError("Could not identify one Contribution Activity section in README.md.")
    prefix = content.split(heading, 1)[0]
    alt = (f"Two panels. Left: {contribution_total:,} GitHub contributions by weekday and month. "
           f"Right: {commit_total:,} commits by weekday and time of day in Berlin local time "
           "(Morning 06-12, Daytime 12-18, Evening 18-24, Night 00-06).")
    replacement = [
        heading,
        "",
        "<picture>",
        f'  <source media="(max-width: 767px) and (prefers-color-scheme: dark)" srcset="./assets/activity-overview-mobile-dark.png?v={fingerprint}">',
        f'  <source media="(max-width: 767px)" srcset="./assets/activity-overview-mobile-light.png?v={fingerprint}">',
        f'  <source media="(prefers-color-scheme: dark)" srcset="./assets/activity-overview-desktop-dark.png?v={fingerprint}">',
        f'  <img src="./assets/activity-overview-desktop-light.png?v={fingerprint}" width="720" alt="{alt}">',
        "</picture>",
        "",
        "[Live GitHub contribution calendar](https://github.com/oliolaDEV#js-contribution-activity-description)",
        "",
    ]
    readme.write_text(prefix + "\n".join(replacement), encoding="utf-8", newline=os.linesep)


def main() -> int:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        raise RuntimeError(
            f"Missing {TOKEN_ENV}. Add a fine-grained, read-only token as a repository Actions secret "
            "to include commits from private repositories."
        )

    repo = Path(__file__).resolve().parents[1]
    end = datetime.now(timezone.utc).date()
    contributions, contribution_total, start, end = fetch_calendar(end)
    commits = fetch_commit_stats(start, end, token)
    fingerprint = render_images(repo, start, end, contributions, contribution_total, commits)
    update_readme(repo, fingerprint, start, end, contribution_total, commits["commits"])
    print(f"Updated {contribution_total:,} public contributions and {commits['commits']:,} commits.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
