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
  charts/traffic.svg   cumulative clones, drawn to match the
                       star-history.com chart the README shows above it
  <repo>/...           the same traffic.csv, badges/clones.json and
                       charts/traffic.svg for each repository in OTHER_REPOS,
                       used by that repository's own README

Container image downloads are deliberately not recorded: the managed fleet's
own update pulls dominate them, so they say nothing about adoption.

A number that cannot be read on a given day is left blank, never guessed, and
never fails the run: a missing day is better than a wrong one.

Standard library only, so the workflow needs no install step.
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import itertools
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

OWNER = "olano-ai"
REPOS = ("olano", "skills", "olano-agents")
# Public repositories whose READMEs show a clones badge and chart from this branch.
OTHER_REPOS = (
    "mcp-singapore",
    "mcp-douyin",
    "athena",
    "sales-studio",
    "skills",
    "olano-agents",
    "examples",
)
BADGES = ("stars.json", "clones.json")
TRAFFIC_FIELDS = ("views", "unique_visitors", "clones", "unique_cloners")
CHART = "charts/traffic.svg"
CHART_FONT = Path(__file__).parent / "fonts" / "PatrickHand-latin.woff2"  # OFL, licence beside it
CHART_W, CHART_H = 800, 533  # the size of the star-history.com chart
PAPER, INK = "#ffffff", "#15151a"
CLONES_COLOR = "#dd4528"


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
- `charts/traffic.svg`: cumulative clones since the first day recorded in `traffic.csv`.
- `mcp-singapore/`, `mcp-douyin/`, `athena/`, `sales-studio/`, `skills/`,
  `olano-agents/`, `examples/`: the same `traffic.csv`, clones badge and clones
  chart for those repositories, used by their READMEs. STATS_TOKEN must cover
  them too.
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


def traffic_rows(token: str, repo: str) -> dict[str, dict[str, int]]:
    """Per-day views and clones for the last 14 days, keyed by date."""
    rows: dict[str, dict[str, int]] = {}
    views = _api(f"/repos/{OWNER}/{repo}/traffic/views", token)
    clones = _api(f"/repos/{OWNER}/{repo}/traffic/clones", token)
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


def record_traffic(folder: Path, token: str, repo: str) -> None:
    """Merge one repository's last 14 days into its traffic.csv.

    A failure is a warning, so one repository never costs another its day.
    """
    try:
        days = traffic_rows(token, repo)
    except (urllib.error.URLError, KeyError, ValueError, AssertionError) as exc:
        _warn(
            f"{repo}: traffic unavailable ({exc}); "
            f"check that STATS_TOKEN can read Administration on {OWNER}/{repo}"
        )
        return
    folder.mkdir(parents=True, exist_ok=True)
    merge_daily(
        folder / "traffic.csv",
        {date: {"date": date, **values} for date, values in days.items()},
        list(TRAFFIC_FIELDS),
    )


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


def _tick_step(peak: int) -> int:
    """Largest-first round step that gives the y axis four to eight ticks."""
    magnitude = 1
    while True:
        for factor in (1, 2, 5):
            if peak / (factor * magnitude) <= 8:
                return factor * magnitude
        magnitude *= 10


def _x_ticks(first: dt.date, last: dt.date) -> list[tuple[dt.date, str]]:
    """At most seven evenly spaced dates, with their labels."""
    span = (last - first).days
    if span == 0:
        return [(first, first.strftime("%b %d"))]
    step = next((s for s in (1, 2, 3, 7, 14, 28, 56, 91, 182) if span / s <= 6), 0)
    step = step or -(-span // 6)
    label = "%b %d" if span <= 300 else "%b %Y"
    offsets = range(span % step, span + 1, step)  # the last day is always labeled
    days = [first + dt.timedelta(days=offset) for offset in offsets]
    return [(day, day.strftime(label)) for day in days]


def _smooth_path(points: list[tuple[float, float]]) -> str:
    """SVG path through every point, curved but never overshooting.

    Monotone cubic interpolation, so a running total never appears to fall.
    """
    path = f"M{points[0][0]:.1f},{points[0][1]:.1f}"
    if len(points) == 1:
        return path
    widths = [b[0] - a[0] for a, b in itertools.pairwise(points)]
    slopes = [(b[1] - a[1]) / w for a, b, w in zip(points, points[1:], widths, strict=False)]
    tangents = [slopes[0]]
    for before, after in itertools.pairwise(slopes):
        flat = before * after <= 0
        tangents.append(0.0 if flat else 2 * before * after / (before + after))
    tangents.append(slopes[-1])
    for i, width in enumerate(widths):
        (x0, y0), (x1, y1) = points[i], points[i + 1]
        third = width / 3
        path += (
            f"C{x0 + third:.1f},{y0 + tangents[i] * third:.1f} "
            f"{x1 - third:.1f},{y1 - tangents[i + 1] * third:.1f} {x1:.1f},{y1:.1f}"
        )
    return path


def _chart_body(series: list[tuple[str, int]], repo: str) -> str:
    """One chart in the style of the star-history.com chart above it in the README."""
    left, right, plot_top, plot_bottom = 100, CHART_W - 48, 62, CHART_H - 76
    plot_w, plot_h = right - left, plot_bottom - plot_top
    first, last = (dt.date.fromisoformat(series[i][0]) for i in (0, -1))
    span = (last - first).days
    total = series[-1][1]
    peak = max(total, 1)

    def x_at(day: dt.date) -> float:
        return left + ((day - first).days / span if span else 0.5) * plot_w

    def y_at(value: int) -> float:
        return plot_bottom - value / (peak * 1.04) * plot_h

    parts = [
        f'<text x="{CHART_W / 2:.0f}" y="36" font-size="28" text-anchor="middle">Clones</text>'
    ]
    step = _tick_step(peak)
    for value in range(step, peak + 1, step):
        y = y_at(value)
        parts.append(f'<path d="M{left - 6},{y:.1f}H{left}" stroke="{INK}" stroke-width="2"/>')
        parts.append(
            f'<text x="{left - 12}" y="{y + 7:.1f}" text-anchor="end">{compact(value)}</text>'
        )
    for day, label in _x_ticks(first, last):
        x = x_at(day)
        parts.append(f'<path d="M{x:.1f},{plot_bottom}v6" stroke="{INK}" stroke-width="2"/>')
        parts.append(
            f'<text x="{x:.1f}" y="{plot_bottom + 28}" text-anchor="middle">{label}</text>'
        )
    middle = (plot_top + plot_bottom) / 2
    parts += [
        f'<text transform="translate(30,{middle:.0f}) rotate(-90)" '
        f'text-anchor="middle">Total clones</text>',
        f'<text x="{left + plot_w / 2:.0f}" y="{plot_bottom + 58}" text-anchor="middle">Date</text>',
        f'<path d="M{left},{plot_top}V{plot_bottom}H{right}" fill="none" stroke="{INK}" '
        f'stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>',
    ]
    points = [(x_at(dt.date.fromisoformat(date)), y_at(value)) for date, value in series]
    if len(points) == 1:
        parts.append(
            f'<circle cx="{points[0][0]:.1f}" cy="{points[0][1]:.1f}" r="4" fill="{CLONES_COLOR}"/>'
        )
    else:
        parts.append(
            f'<path d="{_smooth_path(points)}" fill="none" stroke="{CLONES_COLOR}" stroke-width="3.5" '
            f'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    legend = f"{OWNER}/{repo}: {total:,} total"
    parts += [
        f'<rect x="{left + 10}" y="{plot_top + 4}" width="{54 + 7.7 * len(legend):.0f}" '
        f'height="38" rx="6" fill="{PAPER}" stroke="{INK}" stroke-width="2"/>',
        f'<rect x="{left + 22}" y="{plot_top + 18}" width="10" height="10" rx="2" fill="{CLONES_COLOR}"/>',
        f'<text x="{left + 42}" y="{plot_top + 30}">{legend}</text>',
    ]
    return "\n  ".join(parts)


def render_clones_chart(days: list[dict[str, object]], repo: str) -> str | None:
    """Static SVG of the running total of clones."""
    series = cumulative_series(days, "clones")
    if not series:
        return None
    summary = f"{series[-1][1]:,} from {series[0][0]} to {series[-1][0]}"
    # An SVG shown through <img> cannot load a font by URL, so it carries its own.
    font = base64.b64encode(CHART_FONT.read_bytes()).decode()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{CHART_W}" height="{CHART_H}" viewBox="0 0 {CHART_W} {CHART_H}" role="img" aria-label="Total clones of {OWNER}/{repo}: {summary}">
  <style>@font-face{{font-family:"Patrick Hand";src:url(data:font/woff2;base64,{font}) format("woff2")}}</style>
  <rect width="{CHART_W}" height="{CHART_H}" fill="{PAPER}"/>
  <g font-family="'Patrick Hand', 'Comic Sans MS', cursive" font-size="21" fill="{INK}">
  {_chart_body(series, repo)}
  </g>
</svg>
"""


def publish_traffic_outputs(out: Path, repo: str = "olano") -> None:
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
    chart = render_clones_chart(days, repo)
    if chart is None:
        return
    path = out / CHART
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(chart)
    for stale in path.parent.glob("*.svg"):
        if stale != path:
            stale.unlink()  # a chart this script no longer writes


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

    # olano keeps the top level of the branch; every other repository has a folder.
    traffic_dirs = {"olano": out} | {repo: out / repo for repo in OTHER_REPOS}
    if traffic_token:
        for repo, folder in traffic_dirs.items():
            record_traffic(folder, traffic_token, repo)
    else:
        print("STATS_TOKEN not set: skipping views and clones.")

    (out / "README.md").write_text(STATS_README)
    (out / "latest.json").write_text(json.dumps(row, indent=2) + "\n")
    for stale in (out / "badges").glob("*.json"):
        if stale.name not in BADGES:
            stale.unlink()  # a badge this script no longer writes
    write_badge(out / "badges" / "stars.json", "stars", row["stars_total"], "github")  # type: ignore[arg-type]
    for repo, folder in traffic_dirs.items():
        publish_traffic_outputs(folder, repo)

    print(json.dumps(row, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
