#!/usr/bin/env python3
"""Record the public repositories' adoption numbers on the `stats` branch.

Run daily by .github/workflows/stats.yml. GitHub shows most of these numbers
only as a current value (stars, forks) or only for the last 14 days (views and
clones), so nothing remembers yesterday unless something writes it down. This
script writes it down:

  history.csv          one row per day: stars, forks and watchers of each
                       public repository, and release asset downloads
  traffic.csv          one row per day of olano-ai/olano views and clones,
                       merged so each run keeps the 14 days GitHub reports;
                       written only when the STATS_TOKEN secret is set, since
                       the traffic API needs a token with Administration read
  latest.json          the newest numbers in one document
  badges/stars.json    shields.io endpoint badge: stars across the repositories
  badges/clones.json   shields.io endpoint badge: clone events of olano-ai/olano
                       recorded in traffic.csv since its first day
  charts/traffic.svg   cumulative clones and page views (light GitHub theme)
  charts/traffic-dark.svg
                       the same chart for GitHub's dark theme

Container image downloads are deliberately not recorded: the managed fleet's
own update pulls dominate them, so they say nothing about adoption.

A number that cannot be read on a given day is left blank, never guessed, and
never fails the run: a missing day is better than a wrong one.

Standard library only, so the workflow needs no install step.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

OWNER = "olano-ai"
REPOS = ("olano", "skills", "olano-agents")
BADGES = ("stars.json", "clones.json")
TRAFFIC_FIELDS = ("views", "unique_visitors", "clones", "unique_cloners")
CHART_LIGHT = "charts/traffic.svg"
CHART_DARK = "charts/traffic-dark.svg"


STATS_README = """# Olano adoption numbers

Written once a day by `.github/workflows/stats.yml` on `main`
(`.github/scripts/collect_stats.py`). Nothing else writes to this branch.

- `history.csv`: one row per day (UTC) with stars, forks and watchers of
  olano, skills and olano-agents, and release asset downloads. A blank cell
  means the number could not be read that day.
- `traffic.csv`: olano-ai/olano views and clones per day. GitHub keeps only 14
  days of these, so this file is the long-term record. Needs the STATS_TOKEN
  secret.
- `latest.json`: the newest row.
- `badges/*.json`: shields.io endpoint badges used by the README on `main`.
  `clones.json` is the running total of clone events in `traffic.csv`.
- `charts/traffic.svg` and `charts/traffic-dark.svg`: cumulative clones and
  page views since the first day recorded in `traffic.csv`.
"""


def _fetch(url: str, token: str | None = None, accept: str = "application/vnd.github+json") -> str:
    headers = {"Accept": accept, "User-Agent": "olano-stats"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace")


def _api(path: str, token: str | None) -> object:
    return json.loads(_fetch(f"https://api.github.com{path}", token))


def _warn(message: str) -> None:
    print(f"::warning::{message}", file=sys.stderr)


def repo_numbers(token: str | None) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for repo in REPOS:
        try:
            data = _api(f"/repos/{OWNER}/{repo}", token)
            assert isinstance(data, dict)
            out[f"{repo}_stars"] = int(data["stargazers_count"])
            out[f"{repo}_forks"] = int(data["forks_count"])
            out[f"{repo}_watchers"] = int(data["subscribers_count"])
        except (urllib.error.URLError, KeyError, ValueError, AssertionError) as exc:
            _warn(f"{repo}: repository numbers unavailable ({exc})")
            for key in ("stars", "forks", "watchers"):
                out[f"{repo}_{key}"] = None
    return out


def release_downloads(token: str | None) -> int | None:
    total = 0
    try:
        page = 1
        while True:
            releases = _api(f"/repos/{OWNER}/olano/releases?per_page=100&page={page}", token)
            assert isinstance(releases, list)
            if not releases:
                return total
            total += sum(
                int(asset.get("download_count", 0))
                for release in releases
                for asset in release.get("assets", [])
            )
            page += 1
    except (urllib.error.URLError, ValueError, AssertionError) as exc:
        _warn(f"release downloads unavailable ({exc})")
        return None


def traffic_rows(token: str) -> dict[str, dict[str, int]]:
    """Per-day views and clones for the last 14 days, keyed by date."""
    rows: dict[str, dict[str, int]] = {}
    views = _api(f"/repos/{OWNER}/olano/traffic/views", token)
    clones = _api(f"/repos/{OWNER}/olano/traffic/clones", token)
    assert isinstance(views, dict) and isinstance(clones, dict)
    for day in views.get("views", []):
        row = rows.setdefault(day["timestamp"][:10], {})
        row["views"] = int(day["count"])
        row["unique_visitors"] = int(day["uniques"])
    for day in clones.get("clones", []):
        row = rows.setdefault(day["timestamp"][:10], {})
        row["clones"] = int(day["count"])
        row["unique_cloners"] = int(day["uniques"])
    return rows


def compact(number: int) -> str:
    for size, suffix in ((1_000_000, "M"), (1_000, "k")):
        if number >= size:
            text = f"{number / size:.1f}".rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    return str(number)


def _read_csv(path: Path) -> tuple[list[str], dict[str, dict[str, str]]]:
    if not path.exists():
        return [], {}
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), {row["date"]: row for row in reader}


def _write_csv(path: Path, fields: list[str], rows: dict[str, dict[str, object]]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for date in sorted(rows):
            writer.writerow({k: ("" if v is None else v) for k, v in rows[date].items()})


def merge_daily(path: Path, new_rows: dict[str, dict[str, object]], fields: list[str]) -> None:
    """Upsert rows by date. The columns are exactly `fields`, so a number this
    script stops collecting leaves the file rather than lingering as blanks."""
    _, rows = _read_csv(path)
    merged: dict[str, dict[str, object]] = {date: dict(row) for date, row in rows.items()}
    for date, row in new_rows.items():
        merged.setdefault(date, {"date": date}).update(row)
    _write_csv(path, ["date"] + [f for f in fields if f != "date"], merged)


def write_badge(
    path: Path,
    label: str,
    value: int | None,
    logo: str,
    *,
    color: str = "blue",
    label_color: str | None = None,
) -> None:
    if value is None:
        return  # keep yesterday's badge rather than publish a wrong number
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schemaVersion": 1,
        "label": label,
        "message": compact(value),
        "color": color,
        "namedLogo": logo,
        "cacheSeconds": 3600,
    }
    if label_color:
        payload["labelColor"] = label_color
    path.write_text(json.dumps(payload, indent=2) + "\n")


def _parse_count(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return int(text)


def traffic_days(path: Path) -> list[dict[str, object]]:
    """Rows from traffic.csv, oldest first. Blank cells stay None."""
    _, rows = _read_csv(path)
    days: list[dict[str, object]] = []
    for date in sorted(rows):
        row = rows[date]
        days.append(
            {
                "date": date,
                "views": _parse_count(row.get("views")),
                "clones": _parse_count(row.get("clones")),
            }
        )
    return days


def clones_total(path: Path) -> int | None:
    """Sum of recorded daily clone events. Unique cloners are not summed."""
    total = 0
    seen = False
    for day in traffic_days(path):
        clones = day["clones"]
        if isinstance(clones, int):
            total += clones
            seen = True
    return total if seen else None


def cumulative_series(days: list[dict[str, object]], key: str) -> list[tuple[str, int]]:
    """Running total of `key` from the first recorded day.

    A blank day does not add a guessed increment: the running total holds
    until the next recorded value.
    """
    series: list[tuple[str, int]] = []
    running = 0
    seen = False
    for day in days:
        value = day[key]
        if isinstance(value, int):
            running += value
            seen = True
        if seen:
            series.append((str(day["date"]), running))
    return series


def _nice_ceiling(value: int) -> int:
    if value <= 0:
        return 1
    magnitude = 10 ** (len(str(value)) - 1)
    for step in (1, 2, 2.5, 3, 4, 5, 10):
        ceiling = int(step * magnitude)
        if ceiling >= value:
            return max(ceiling, 1)
    return 10 * magnitude


def _xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _short_date(iso: str) -> str:
    parsed = dt.date.fromisoformat(iso)
    return parsed.strftime("%d %b")


def _x_label_indexes(count: int) -> list[int]:
    if count <= 1:
        return [0] if count else []
    target = min(count, 7 if count > 8 else count)
    indexes = [round(i * (count - 1) / (target - 1)) for i in range(target)]
    unique: list[int] = []
    for index in indexes:
        if not unique or unique[-1] != index:
            unique.append(index)
    if len(unique) >= 2 and unique[-1] - unique[-2] == 1 and len(unique) > 2:
        unique.pop(-2)
    return unique


def render_traffic_chart(
    days: list[dict[str, object]],
    *,
    dark: bool,
) -> str | None:
    """Static SVG of cumulative clones and page views, two panels."""
    clones = cumulative_series(days, "clones")
    views = cumulative_series(days, "views")
    if not clones and not views:
        return None

    dates = [str(day["date"]) for day in days]
    first = dates[0]
    last = dates[-1]
    clones_end = clones[-1][1] if clones else 0
    views_end = views[-1][1] if views else 0

    if dark:
        bg, panel_fill, grid, text, muted, border = (
            "#15151a",
            "#1c1c22",
            "#2c2c34",
            "#f2f2f4",
            "#9a9aa3",
            "#2c2c34",
        )
        views_color = "#7eb6ff"
    else:
        bg, panel_fill, grid, text, muted, border = (
            "#ffffff",
            "#f7f7f8",
            "#e6e6ea",
            "#15151a",
            "#5c5c66",
            "#e6e6ea",
        )
        views_color = "#2b6cb0"
    clones_color = "#ff6a3d"

    width, height = 880, 492
    left, right = 68, 28
    plot_w = width - left - right
    panel_top = (96, 286)
    panel_h = 128
    n = max(len(dates), 1)

    def x_at(index: int) -> float:
        if n == 1:
            return left + plot_w / 2
        return left + (index / (n - 1)) * plot_w

    date_index = {date: i for i, date in enumerate(dates)}

    def panel(
        series: list[tuple[str, int]],
        top: float,
        title: str,
        color: str,
        end_value: int,
    ) -> str:
        peak = max((value for _, value in series), default=1)
        ceiling = _nice_ceiling(peak)
        if peak / ceiling > 0.92:
            ceiling = _nice_ceiling(int(peak * 1.2) + 1)
        parts = [
            f'<rect x="{left - 16}" y="{top - 36}" width="{plot_w + 32}" '
            f'height="{panel_h + 52}" rx="10" fill="{panel_fill}" stroke="{border}"/>',
            f'<text x="{left}" y="{top - 14}" fill="{text}" font-size="13" '
            f'font-weight="600">{_xml(title)}</text>',
            f'<text x="{left + plot_w}" y="{top - 14}" fill="{muted}" font-size="12" '
            f'text-anchor="end">{_xml(compact(end_value))} total</text>',
        ]
        for tick in range(5):
            value = round(ceiling * tick / 4)
            y = top + panel_h - (value / ceiling) * panel_h
            parts.append(
                f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" '
                f'stroke="{grid}" stroke-width="1"/>'
            )
            parts.append(
                f'<text x="{left - 8}" y="{y + 4:.1f}" fill="{muted}" font-size="11" '
                f'text-anchor="end">{_xml(compact(value) if value >= 1000 else str(value))}</text>'
            )
        if series:
            points = []
            for date, value in series:
                x = x_at(date_index[date])
                y = top + panel_h - (value / ceiling) * panel_h
                points.append((x, y))
            line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
            area = (
                f"{points[0][0]:.1f},{top + panel_h:.1f} "
                + line
                + f" {points[-1][0]:.1f},{top + panel_h:.1f}"
            )
            parts.append(f'<polygon points="{area}" fill="{color}" fill-opacity="0.16"/>')
            parts.append(
                f'<polyline points="{line}" fill="none" stroke="{color}" '
                f'stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>'
            )
            for x, y in points:
                parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="{color}"/>')
        return "\n  ".join(parts)

    labels = []
    for index in _x_label_indexes(len(dates)):
        x = x_at(index)
        labels.append(
            f'<text x="{x:.1f}" y="{panel_top[1] + panel_h + 28}" fill="{muted}" '
            f'font-size="11" text-anchor="middle">{_xml(_short_date(dates[index]))}</text>'
        )

    subtitle = (
        f"Running totals since {_short_date(first)} {first[:4]}, the first recorded day. "
        f"Through {_short_date(last)} {last[:4]}."
    )
    note = (
        "Clone events and page views recorded by GitHub for olano-ai/olano. "
        "These are not unique people."
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Cumulative clones and page views since {first}">
  <rect width="{width}" height="{height}" rx="12" fill="{bg}" stroke="{border}"/>
  <text x="{left - 12}" y="32" fill="{text}" font-size="18" font-weight="700" font-family="Segoe UI, Helvetica, Arial, sans-serif">Clones and page views</text>
  <text x="{left - 12}" y="54" fill="{muted}" font-size="12" font-family="Segoe UI, Helvetica, Arial, sans-serif">{_xml(subtitle)}</text>
  <g font-family="Segoe UI, Helvetica, Arial, sans-serif">
  {panel(clones, panel_top[0], "Cumulative clones", clones_color, clones_end)}
  {panel(views, panel_top[1], "Cumulative page views", views_color, views_end)}
  {"".join(labels)}
  <text x="{left - 12}" y="{height - 16}" fill="{muted}" font-size="11">{_xml(note)}</text>
  </g>
</svg>
"""


def publish_traffic_outputs(out: Path) -> None:
    """Write the clones badge and cumulative chart from stored traffic.csv.

    A missing or empty file leaves yesterday's badge and chart in place.
    Unique visitor and unique cloner columns are never summed.
    """
    path = out / "traffic.csv"
    days = traffic_days(path)
    write_badge(
        out / "badges" / "clones.json",
        "clones",
        clones_total(path),
        "github",
        color="ff6a3d",
        label_color="15151a",
    )
    light = render_traffic_chart(days, dark=False)
    dark = render_traffic_chart(days, dark=True)
    if light is None or dark is None:
        return
    charts = out / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    (out / CHART_LIGHT).write_text(light)
    (out / CHART_DARK).write_text(dark)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="checkout of the stats branch")
    args = parser.parse_args()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    token = os.environ.get("GITHUB_TOKEN") or None
    traffic_token = os.environ.get("STATS_TOKEN") or None
    today = dt.datetime.now(dt.UTC).date().isoformat()

    row: dict[str, object] = {"date": today}
    row.update(repo_numbers(token))
    row["release_downloads"] = release_downloads(token)
    stars = [row[f"{repo}_stars"] for repo in REPOS]
    known_stars = [s for s in stars if isinstance(s, int)]
    row["stars_total"] = sum(known_stars) if known_stars else None

    fields = list(row)
    merge_daily(out / "history.csv", {today: row}, fields)

    if traffic_token:
        try:
            days = traffic_rows(traffic_token)
            merge_daily(
                out / "traffic.csv",
                {date: {"date": date, **values} for date, values in days.items()},
                list(TRAFFIC_FIELDS),
            )
        except (urllib.error.URLError, KeyError, ValueError, AssertionError) as exc:
            _warn(f"traffic unavailable ({exc}); check that STATS_TOKEN can read Administration")
    else:
        print("STATS_TOKEN not set: skipping views and clones.")

    (out / "README.md").write_text(STATS_README)
    (out / "latest.json").write_text(json.dumps(row, indent=2) + "\n")
    for stale in (out / "badges").glob("*.json"):
        if stale.name not in BADGES:
            stale.unlink()  # a badge this script no longer writes
    write_badge(out / "badges" / "stars.json", "stars", row["stars_total"], "github")  # type: ignore[arg-type]
    publish_traffic_outputs(out)

    print(json.dumps(row, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
