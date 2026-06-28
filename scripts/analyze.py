#!/usr/bin/env python3.14
"""Analyze r/golang engagement by UTC posting windows, then render Berlin labels."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


BERLIN = ZoneInfo("Europe/Berlin")
UTC_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def utc_week_hour(timestamp_utc: int) -> tuple[int, int, int]:
    days = timestamp_utc // 86_400
    hour = (timestamp_utc // 3_600) % 24
    weekday = (days + 3) % 7
    hour_of_week = weekday * 24 + hour
    return weekday, hour, hour_of_week


def pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 2 or len(xs) != len(ys):
        return None
    mean_x = statistics.fmean(xs)
    mean_y = statistics.fmean(ys)
    dx = [x - mean_x for x in xs]
    dy = [y - mean_y for y in ys]
    denom_x = sum(x * x for x in dx)
    denom_y = sum(y * y for y in dy)
    if denom_x == 0 or denom_y == 0:
        return None
    return sum(x * y for x, y in zip(dx, dy, strict=True)) / math.sqrt(denom_x * denom_y)


def eta_squared(groups: dict[int, list[float]]) -> float | None:
    values = [value for group in groups.values() for value in group]
    if len(values) < 2:
        return None
    grand_mean = statistics.fmean(values)
    total = sum((value - grand_mean) ** 2 for value in values)
    if total == 0:
        return None
    between = 0.0
    for group in groups.values():
        if not group:
            continue
        group_mean = statistics.fmean(group)
        between += len(group) * (group_mean - grand_mean) ** 2
    return between / total


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * p
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def row_stats(rows: Iterable[dict[str, int]]) -> dict[str, float | int]:
    items = list(rows)
    upvotes = [item["upvote_count"] for item in items]
    comments = [item["comment_count"] for item in items]
    engagement = [up + comment for up, comment in zip(upvotes, comments, strict=True)]
    return {
        "posts": len(items),
        "mean_engagement": statistics.fmean(engagement) if engagement else 0.0,
        "median_engagement": statistics.median(engagement) if engagement else 0.0,
        "p75_engagement": percentile(engagement, 0.75),
        "mean_upvotes": statistics.fmean(upvotes) if upvotes else 0.0,
        "median_upvotes": statistics.median(upvotes) if upvotes else 0.0,
        "mean_comments": statistics.fmean(comments) if comments else 0.0,
        "median_comments": statistics.median(comments) if comments else 0.0,
        "total_upvotes": sum(upvotes),
        "total_comments": sum(comments),
    }


def load_posts(conn: sqlite3.Connection, exclude_stickied: bool = False) -> list[dict[str, int]]:
    where = "WHERE is_stickied = 0" if exclude_stickied else ""
    rows = conn.execute(
        f"""
        SELECT id, timestamp_utc, upvote_count, comment_count, score, is_stickied
        FROM posts
        {where}
        ORDER BY timestamp_utc
        """
    ).fetchall()
    posts: list[dict[str, int]] = []
    for row in rows:
        weekday, hour, hour_of_week = utc_week_hour(int(row["timestamp_utc"]))
        posts.append(
            {
                "timestamp_utc": int(row["timestamp_utc"]),
                "upvote_count": int(row["upvote_count"]),
                "comment_count": int(row["comment_count"]),
                "score": int(row["score"]),
                "is_stickied": int(row["is_stickied"]),
                "utc_weekday": weekday,
                "utc_hour": hour,
                "utc_hour_of_week": hour_of_week,
            }
        )
    return posts


def best_windows(posts: list[dict[str, int]], width_hours: int, min_posts: int) -> list[dict[str, object]]:
    by_hour: dict[int, list[dict[str, int]]] = defaultdict(list)
    for post in posts:
        by_hour[post["utc_hour_of_week"]].append(post)

    rows: list[dict[str, object]] = []
    for start_hour in range(168):
        bucket: list[dict[str, int]] = []
        for offset in range(width_hours):
            bucket.extend(by_hour[(start_hour + offset) % 168])
        if len(bucket) < min_posts:
            continue
        weekday = start_hour // 24
        hour = start_hour % 24
        rows.append(
            {
                "utc_start_hour_of_week": start_hour,
                "utc_weekday": weekday,
                "utc_hour": hour,
                "width_hours": width_hours,
                **row_stats(bucket),
            }
        )
    return sorted(
        rows,
        key=lambda row: (
            row["mean_engagement"],
            row["mean_upvotes"],
            row["mean_comments"],
            row["posts"],
        ),
        reverse=True,
    )


def best_windows_by_metric(
    posts: list[dict[str, int]],
    width_hours: int,
    min_posts: int,
    metric: str,
) -> list[dict[str, object]]:
    rows = best_windows(posts, width_hours, min_posts)
    return sorted(rows, key=lambda row: (row[metric], row["posts"]), reverse=True)


def fmt_time(dt: datetime) -> str:
    return f"{UTC_WEEKDAYS[dt.weekday()]} {dt:%H:%M}"


def render_window(start_hour_of_week: int, width_hours: int) -> dict[str, str]:
    utc_monday = datetime(2026, 1, 5, tzinfo=UTC)
    utc_start = utc_monday + timedelta(hours=start_hour_of_week)
    utc_end = utc_start + timedelta(hours=width_hours)

    cet_start = utc_start.astimezone(BERLIN)
    cet_end = utc_end.astimezone(BERLIN)

    summer_monday = datetime(2026, 7, 6, tzinfo=UTC)
    summer_start = summer_monday + timedelta(hours=start_hour_of_week)
    summer_end = summer_start + timedelta(hours=width_hours)
    cest_start = summer_start.astimezone(BERLIN)
    cest_end = summer_end.astimezone(BERLIN)

    return {
        "utc": f"{fmt_time(utc_start)}-{utc_end:%H:%M}",
        "berlin_cet": f"{fmt_time(cet_start)}-{cet_end:%H:%M}",
        "berlin_cest": f"{fmt_time(cest_start)}-{cest_end:%H:%M}",
    }


def add_labels(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    labelled = []
    for row in rows:
        labels = render_window(int(row["utc_start_hour_of_week"]), int(row["width_hours"]))
        labelled.append({**row, **labels})
    return labelled


def correlations(posts: list[dict[str, int]]) -> dict[str, object]:
    minute_of_week = [((post["timestamp_utc"] // 60) + 4320) % 10080 for post in posts]
    angle = [2 * math.pi * minute / 10080 for minute in minute_of_week]
    sin_time = [math.sin(value) for value in angle]
    cos_time = [math.cos(value) for value in angle]

    by_hour_upvotes: dict[int, list[float]] = defaultdict(list)
    by_hour_comments: dict[int, list[float]] = defaultdict(list)
    by_hour_engagement: dict[int, list[float]] = defaultdict(list)
    upvotes: list[float] = []
    comments: list[float] = []
    engagement: list[float] = []
    for post in posts:
        hour = post["utc_hour_of_week"]
        upvote = float(post["upvote_count"])
        comment = float(post["comment_count"])
        engage = upvote + comment
        by_hour_upvotes[hour].append(upvote)
        by_hour_comments[hour].append(comment)
        by_hour_engagement[hour].append(engage)
        upvotes.append(upvote)
        comments.append(comment)
        engagement.append(engage)

    def circular(metric: list[float]) -> dict[str, float | None]:
        sin_r = pearson(sin_time, metric)
        cos_r = pearson(cos_time, metric)
        if sin_r is None or cos_r is None:
            multiple_r = None
        else:
            multiple_r = math.sqrt(min(1.0, sin_r * sin_r + cos_r * cos_r))
        return {
            "pearson_sin": sin_r,
            "pearson_cos": cos_r,
            "circular_multiple_r": multiple_r,
        }

    return {
        "method": (
            "All time variables are UTC. eta_squared is variance explained by "
            "UTC hour-of-week buckets. circular_multiple_r uses sin/cos encoding "
            "of UTC minute-of-week."
        ),
        "upvotes": {
            "eta_squared_hour_of_week": eta_squared(by_hour_upvotes),
            **circular(upvotes),
        },
        "comments": {
            "eta_squared_hour_of_week": eta_squared(by_hour_comments),
            **circular(comments),
        },
        "engagement": {
            "eta_squared_hour_of_week": eta_squared(by_hour_engagement),
            **circular(engagement),
        },
    }


def summarize(db: Path) -> dict[str, object]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        posts = load_posts(conn)
        nonstickied_posts = load_posts(conn, exclude_stickied=True)
        coverage = conn.execute(
            """
            SELECT
                count(*) AS posts,
                min(timestamp_utc) AS first_ts,
                max(timestamp_utc) AS last_ts,
                sum(upvote_count) AS total_upvotes,
                sum(comment_count) AS total_comments
            FROM posts
            """
        ).fetchone()
    finally:
        conn.close()

    if not posts:
        raise SystemExit("no posts in archive")

    min_two_hour = max(60, int(len(posts) / 84 * 0.25))
    min_three_hour = max(90, int(len(posts) / 56 * 0.25))
    min_four_hour = max(120, int(len(posts) / 42 * 0.25))

    windows = {
        "two_hour": add_labels(best_windows(posts, 2, min_two_hour)[:15]),
        "three_hour": add_labels(best_windows(posts, 3, min_three_hour)[:15]),
        "four_hour": add_labels(best_windows(posts, 4, min_four_hour)[:15]),
        "two_hour_by_upvotes": add_labels(
            best_windows_by_metric(posts, 2, min_two_hour, "mean_upvotes")[:10]
        ),
        "two_hour_by_comments": add_labels(
            best_windows_by_metric(posts, 2, min_two_hour, "mean_comments")[:10]
        ),
        "nonstickied_two_hour": add_labels(
            best_windows(nonstickied_posts, 2, max(60, int(len(nonstickied_posts) / 84 * 0.25)))[:10]
        ),
    }

    first = datetime.fromtimestamp(int(coverage["first_ts"]), UTC)
    last = datetime.fromtimestamp(int(coverage["last_ts"]), UTC)
    return {
        "timezone_policy": "All calculations are UTC; Berlin labels are rendered only after ranking.",
        "metric": "engagement = upvote_count + comment_count",
        "coverage": {
            "posts": int(coverage["posts"]),
            "first_post_utc": first.isoformat().replace("+00:00", "Z"),
            "last_post_utc": last.isoformat().replace("+00:00", "Z"),
            "span_days": round((last - first).total_seconds() / 86400, 2),
            "total_upvotes": int(coverage["total_upvotes"] or 0),
            "total_comments": int(coverage["total_comments"] or 0),
            "minimum_two_hour_window_posts": min_two_hour,
            "minimum_three_hour_window_posts": min_three_hour,
            "minimum_four_hour_window_posts": min_four_hour,
        },
        "best_windows": windows,
        "correlation": correlations(posts),
    }


def fmt_float(value: object) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.3f}"


def markdown_table(rows: list[dict[str, object]], limit: int = 10) -> str:
    lines = [
        "| Rank | UTC window | Berlin CET | Berlin CEST | Posts | Avg engagement | Avg upvotes | Avg comments |",
        "| ---: | --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for idx, row in enumerate(rows[:limit], 1):
        lines.append(
            "| "
            + " | ".join(
                [
                    str(idx),
                    str(row["utc"]),
                    str(row["berlin_cet"]),
                    str(row["berlin_cest"]),
                    str(row["posts"]),
                    fmt_float(row["mean_engagement"]),
                    fmt_float(row["mean_upvotes"]),
                    fmt_float(row["mean_comments"]),
                ]
            )
            + " |"
        )
    return "\n".join(lines)


def markdown_report(summary: dict[str, object]) -> str:
    coverage = summary["coverage"]
    best = summary["best_windows"]["two_hour"][0]
    upvote_best = summary["best_windows"]["two_hour_by_upvotes"][0]
    comment_best = summary["best_windows"]["two_hour_by_comments"][0]
    corr = summary["correlation"]
    lines = [
        "# r/golang Posting-Time Analysis",
        "",
        f"Timezone policy: {summary['timezone_policy']}",
        f"Metric: `{summary['metric']}`",
        "",
        "## Coverage",
        "",
        f"- Posts: {coverage['posts']}",
        f"- First post UTC: {coverage['first_post_utc']}",
        f"- Last post UTC: {coverage['last_post_utc']}",
        f"- Span: {coverage['span_days']} days",
        f"- Total upvotes: {coverage['total_upvotes']}",
        f"- Total comments: {coverage['total_comments']}",
        "",
        "## Recommendation",
        "",
        (
            f"Best two-hour engagement window: **{best['utc']} UTC** "
            f"(**{best['berlin_cet']} Berlin/CET**, **{best['berlin_cest']} Berlin/CEST**), "
            f"with {fmt_float(best['mean_engagement'])} average engagement "
            f"({fmt_float(best['mean_upvotes'])} upvotes + {fmt_float(best['mean_comments'])} comments) "
            f"over {best['posts']} posts."
        ),
        "",
        (
            f"Best two-hour upvote window: **{upvote_best['utc']} UTC** "
            f"({upvote_best['berlin_cet']} CET / {upvote_best['berlin_cest']} CEST)."
        ),
        (
            f"Best two-hour comment window: **{comment_best['utc']} UTC** "
            f"({comment_best['berlin_cet']} CET / {comment_best['berlin_cest']} CEST)."
        ),
        "",
        "## Top Two-Hour Windows",
        "",
        markdown_table(summary["best_windows"]["two_hour"]),
        "",
        "## Top Three-Hour Windows",
        "",
        markdown_table(summary["best_windows"]["three_hour"]),
        "",
        "## Top Two-Hour Windows By Upvotes",
        "",
        markdown_table(summary["best_windows"]["two_hour_by_upvotes"]),
        "",
        "## Top Two-Hour Windows By Comments",
        "",
        markdown_table(summary["best_windows"]["two_hour_by_comments"]),
        "",
        "## Correlation",
        "",
        (
            "UTC hour-of-week explains "
            f"{fmt_float(float(corr['engagement']['eta_squared_hour_of_week']) * 100)}% "
            "of engagement variance, "
            f"{fmt_float(float(corr['upvotes']['eta_squared_hour_of_week']) * 100)}% "
            "of upvote variance, and "
            f"{fmt_float(float(corr['comments']['eta_squared_hour_of_week']) * 100)}% "
            "of comment variance."
        ),
        (
            "Circular time correlation R values: "
            f"engagement={fmt_float(corr['engagement']['circular_multiple_r'])}, "
            f"upvotes={fmt_float(corr['upvotes']['circular_multiple_r'])}, "
            f"comments={fmt_float(corr['comments']['circular_multiple_r'])}."
        ),
        "",
        "## Non-Stickied Sensitivity",
        "",
        markdown_table(summary["best_windows"]["nonstickied_two_hour"]),
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/rgolang.sqlite"))
    parser.add_argument("--json", type=Path, default=Path("reports/analysis.json"))
    parser.add_argument("--markdown", type=Path, default=Path("reports/analysis.md"))
    args = parser.parse_args()

    summary = summarize(args.db)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.markdown.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    args.markdown.write_text(markdown_report(summary), encoding="utf-8")
    print(json.dumps(summary["coverage"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
