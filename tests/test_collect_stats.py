"""Daily stats collection: clones badge and cumulative traffic chart.

`.github/scripts/collect_stats.py` writes the README badge and chart from
`traffic.csv` on the stats branch. The clones badge is the running total of
clone events, never a sum of daily unique cloners. A missing STATS_TOKEN or a
failed traffic fetch must still rebuild those files from the stored CSV and
must not wipe recorded days.
"""

from __future__ import annotations

import csv
import datetime as dt
import importlib.util
import json
import re
import urllib.error
from pathlib import Path
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "collect_stats.py"

SAMPLE_CSV = """date,views,unique_visitors,clones,unique_cloners
2026-12-15,2,2,152,25
2026-12-16,7,4,141,68
2026-12-17,7,7,62,23
"""


def _load():
    spec = importlib.util.spec_from_file_location("collect_stats", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stats = _load()


def _write_traffic(path: Path, body: str = SAMPLE_CSV) -> None:
    path.write_text(body)


def _without_font(svg: str) -> str:
    return re.sub(r"base64,[^)]*", "", svg)


def test_clones_total_sums_clone_events_not_unique_cloners(tmp_path: Path) -> None:
    csv_path = tmp_path / "traffic.csv"
    _write_traffic(csv_path)
    assert stats.clones_total(csv_path) == 152 + 141 + 62
    unique_sum = 25 + 68 + 23
    assert stats.clones_total(csv_path) != unique_sum


def test_clones_total_skips_blank_days_and_returns_none_when_empty(tmp_path: Path) -> None:
    csv_path = tmp_path / "traffic.csv"
    _write_traffic(
        csv_path,
        "date,views,unique_visitors,clones,unique_cloners\n"
        "2026-12-15,2,2,,25\n"
        "2026-12-16,7,4,10,3\n",
    )
    assert stats.clones_total(csv_path) == 10
    empty = tmp_path / "empty.csv"
    empty.write_text("date,views,unique_visitors,clones,unique_cloners\n")
    assert stats.clones_total(empty) is None
    assert stats.clones_total(tmp_path / "missing.csv") is None


def test_cumulative_series_is_running_total_from_first_day(tmp_path: Path) -> None:
    csv_path = tmp_path / "traffic.csv"
    _write_traffic(csv_path)
    days = stats.traffic_days(csv_path)
    assert stats.cumulative_series(days, "clones") == [
        ("2026-12-15", 152),
        ("2026-12-16", 293),
        ("2026-12-17", 355),
    ]
    assert stats.cumulative_series(days, "views") == [
        ("2026-12-15", 2),
        ("2026-12-16", 9),
        ("2026-12-17", 16),
    ]


def test_cumulative_series_holds_on_a_blank_day(tmp_path: Path) -> None:
    csv_path = tmp_path / "traffic.csv"
    _write_traffic(
        csv_path,
        "date,views,unique_visitors,clones,unique_cloners\n"
        "2026-12-15,2,2,5,1\n"
        "2026-12-16,,, ,\n"
        "2026-12-17,3,1,4,2\n",
    )
    days = stats.traffic_days(csv_path)
    assert stats.cumulative_series(days, "clones") == [
        ("2026-12-15", 5),
        ("2026-12-16", 5),
        ("2026-12-17", 9),
    ]


def test_publish_writes_clones_badge_and_cumulative_charts(tmp_path: Path) -> None:
    _write_traffic(tmp_path / "traffic.csv")
    stats.publish_traffic_outputs(tmp_path)

    badge = json.loads((tmp_path / "badges" / "clones.json").read_text())
    assert badge["label"] == "clones"
    assert badge["message"] == "355"
    assert badge["color"] == "ff6a3d"
    assert badge["labelColor"] == "15151a"
    dumped = json.dumps(badge).lower()
    assert "download" not in dumped
    assert "install" not in dumped
    assert "user" not in dumped

    svg = (tmp_path / "charts" / "traffic.svg").read_text()
    ElementTree.fromstring(svg)
    assert "olano-ai/olano: 355 from 2026-12-15 to 2026-12-17" in svg
    assert ">olano-ai/olano: 355 total<" in svg
    assert "views" not in _without_font(svg).lower()
    assert ">Dec 15<" in svg and ">Dec 17<" in svg
    assert "116" not in _without_font(svg)  # summed unique cloners
    assert "data:font/woff2;base64," in svg  # an <img> SVG cannot fetch a font


def test_publish_removes_the_retired_dark_chart(tmp_path: Path) -> None:
    _write_traffic(tmp_path / "traffic.csv")
    (tmp_path / "charts").mkdir()
    (tmp_path / "charts" / "traffic-dark.svg").write_text("<svg/>")
    stats.publish_traffic_outputs(tmp_path)
    assert [p.name for p in (tmp_path / "charts").iterdir()] == ["traffic.svg"]


def test_chart_line_never_falls_between_days() -> None:
    points = [(0.0, 90.0), (10.0, 80.0), (20.0, 80.0), (30.0, 5.0), (40.0, 4.0)]
    path = stats._smooth_path(points)
    ys = [float(pair.split(",")[1]) for pair in re.findall(r"[\d.]+,[\d.]+", path)]
    assert ys == sorted(ys, reverse=True)


@pytest.mark.parametrize("peak", [1, 7, 9, 248, 1524, 98_765])
def test_y_axis_has_a_readable_number_of_ticks(peak: int) -> None:
    assert 1 <= peak // stats._tick_step(peak) <= 8


@pytest.mark.parametrize("span", [0, 1, 13, 90, 400, 3000])
def test_x_axis_labels_the_last_day_and_stays_uncrowded(span: int) -> None:
    first = dt.date(2026, 12, 15)
    last = first + dt.timedelta(days=span)
    ticks = stats._x_ticks(first, last)
    assert ticks[-1][0] == last
    assert 1 <= len(ticks) <= 7


def test_publish_keeps_existing_outputs_when_traffic_csv_is_missing(tmp_path: Path) -> None:
    badges = tmp_path / "badges"
    charts = tmp_path / "charts"
    badges.mkdir()
    charts.mkdir()
    (badges / "clones.json").write_text('{"label": "clones", "message": "9"}\n')
    (charts / "traffic.svg").write_text("<svg>kept</svg>\n")

    stats.publish_traffic_outputs(tmp_path)

    assert json.loads((badges / "clones.json").read_text())["message"] == "9"
    assert (charts / "traffic.svg").read_text() == "<svg>kept</svg>\n"


def _stub_repo_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        stats,
        "repo_numbers",
        lambda token: {
            "olano_stars": 1,
            "olano_forks": 0,
            "olano_watchers": 0,
            "skills_stars": 0,
            "skills_forks": 0,
            "skills_watchers": 0,
            "olano-agents_stars": 0,
            "olano-agents_forks": 0,
            "olano-agents_watchers": 0,
        },
    )
    monkeypatch.setattr(stats, "release_downloads", lambda token: 0)


def test_missing_stats_token_still_publishes_from_stored_traffic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_traffic(tmp_path / "traffic.csv")
    original = (tmp_path / "traffic.csv").read_text()
    _stub_repo_reads(monkeypatch)
    monkeypatch.delenv("STATS_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["collect_stats.py", "--out", str(tmp_path)])

    assert stats.main() == 0
    assert (tmp_path / "traffic.csv").read_text() == original
    badge = json.loads((tmp_path / "badges" / "clones.json").read_text())
    assert badge["label"] == "clones"
    assert badge["message"] == "355"
    assert (tmp_path / "charts" / "traffic.svg").exists()
    assert "olano-ai/olano: 355 from" in (tmp_path / "charts" / "traffic.svg").read_text()


def test_failed_traffic_fetch_keeps_csv_and_still_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_traffic(tmp_path / "traffic.csv")
    original = (tmp_path / "traffic.csv").read_text()
    _stub_repo_reads(monkeypatch)
    monkeypatch.setenv("STATS_TOKEN", "token")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["collect_stats.py", "--out", str(tmp_path)])

    def boom(token: str, repo: str) -> dict[str, dict[str, int]]:
        raise urllib.error.URLError("traffic down")

    monkeypatch.setattr(stats, "traffic_rows", boom)

    assert stats.main() == 0
    assert (tmp_path / "traffic.csv").read_text() == original
    with (tmp_path / "traffic.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["date"] for row in rows] == ["2026-12-15", "2026-12-16", "2026-12-17"]
    badge = json.loads((tmp_path / "badges" / "clones.json").read_text())
    assert badge["message"] == "355"
    chart = (tmp_path / "charts" / "traffic.svg").read_text()
    assert "olano-ai/olano: 355 from 2026-12-15" in chart


def test_stale_badge_cleanup_keeps_clones_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_traffic(tmp_path / "traffic.csv")
    badges = tmp_path / "badges"
    badges.mkdir()
    (badges / "old.json").write_text("{}\n")
    _stub_repo_reads(monkeypatch)
    monkeypatch.delenv("STATS_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["collect_stats.py", "--out", str(tmp_path)])

    assert stats.main() == 0
    assert (badges / "clones.json").exists()
    assert (badges / "stars.json").exists()
    assert not (badges / "old.json").exists()


def test_other_repos_get_their_own_folder_and_fail_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_repo_reads(monkeypatch)
    monkeypatch.setenv("STATS_TOKEN", "token")
    monkeypatch.setattr("sys.argv", ["collect_stats.py", "--out", str(tmp_path)])

    def rows(token: str, repo: str) -> dict[str, dict[str, int]]:
        if repo == "mcp-douyin":
            raise urllib.error.URLError("not covered by the token")
        clones = 5 if repo == "olano" else 547
        return {"2026-12-28": {"clones": clones, "unique_cloners": 1}}

    monkeypatch.setattr(stats, "traffic_rows", rows)

    assert stats.main() == 0
    assert json.loads((tmp_path / "badges" / "clones.json").read_text())["message"] == "5"
    folder = tmp_path / "mcp-singapore"
    assert json.loads((folder / "badges" / "clones.json").read_text())["message"] == "547"
    assert ">olano-ai/mcp-singapore: 547 total<" in (folder / "charts" / "traffic.svg").read_text()
    assert not (tmp_path / "mcp-douyin" / "charts").exists()
