#!/usr/bin/env python3.14
"""Fetch r/golang submissions and maintain a raw JSONL + SQLite archive."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


API_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
SUBREDDIT = "golang"
PAGE_LIMIT = 100
DEFAULT_START = "2016-06-28T00:00:00Z"
DEFAULT_OVERLAP_DAYS = 0
DEFAULT_BACKFILL_YEARS = 10

POST_COLUMNS = [
    "id",
    "timestamp_utc",
    "author",
    "title",
    "upvote_count",
    "comment_count",
    "score",
    "is_stickied",
    "permalink",
    "serialized_full_post",
]


def parse_utc(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def api_datetime(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds")


def fetch_page(after: datetime, before: datetime, attempt: int = 1) -> list[dict[str, Any]]:
    params = {
        "subreddit": SUBREDDIT,
        "after": api_datetime(after),
        "before": api_datetime(before),
        "limit": str(PAGE_LIMIT),
        "sort": "asc",
    }
    url = API_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "rgolang-archive/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read())
    except Exception as exc:
        if attempt <= 5:
            time.sleep(1.5 * attempt)
            return fetch_page(after, before, attempt + 1)
        raise RuntimeError(f"failed to fetch after={after.isoformat()}: {exc}") from exc

    if payload.get("error"):
        raise RuntimeError(f"archive API error after={after.isoformat()}: {payload['error']}")
    return payload.get("data") or []


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS posts (
            id TEXT PRIMARY KEY,
            timestamp_utc INTEGER NOT NULL,
            author TEXT,
            title TEXT NOT NULL,
            upvote_count INTEGER NOT NULL,
            comment_count INTEGER NOT NULL,
            score INTEGER NOT NULL,
            is_stickied INTEGER NOT NULL DEFAULT 0,
            permalink TEXT,
            serialized_full_post TEXT NOT NULL CHECK (json_valid(serialized_full_post))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS posts_timestamp_utc_idx ON posts(timestamp_utc)")
    conn.execute("CREATE INDEX IF NOT EXISTS posts_author_idx ON posts(author)")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS posts_utc_hour_idx
        ON posts ((CAST(timestamp_utc / 3600 AS INTEGER) % 24))
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS posts_utc_weekday_hour_idx
        ON posts (
            ((CAST(timestamp_utc / 86400 AS INTEGER) + 3) % 7),
            (CAST(timestamp_utc / 3600 AS INTEGER) % 24)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS posts_utc_minute_of_week_idx
        ON posts (((CAST(timestamp_utc / 60 AS INTEGER) + 4320) % 10080))
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS posts_engagement_idx
        ON posts ((upvote_count + comment_count), upvote_count, comment_count)
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS posts_upvote_count_idx ON posts(upvote_count)")
    conn.execute("CREATE INDEX IF NOT EXISTS posts_comment_count_idx ON posts(comment_count)")
    conn.execute("CREATE INDEX IF NOT EXISTS posts_score_idx ON posts(score)")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS posts_nonstickied_utc_weekday_hour_idx
        ON posts (
            ((CAST(timestamp_utc / 86400 AS INTEGER) + 3) % 7),
            (CAST(timestamp_utc / 3600 AS INTEGER) % 24),
            (upvote_count + comment_count)
        )
        WHERE is_stickied = 0
        """
    )
    return conn


def validate_schema(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA table_info(posts)").fetchall()
    if not rows:
        return
    columns = [row[1] for row in rows]
    if columns != POST_COLUMNS:
        raise RuntimeError(
            "posts table schema does not match this version. "
            "Move the old database aside and rebuild it from data/raw/posts.jsonl."
        )


def db_max_timestamp(conn: sqlite3.Connection) -> int | None:
    value = conn.execute("SELECT max(timestamp_utc) FROM posts").fetchone()[0]
    return int(value) if value is not None else None


def default_backfill_start(end: datetime) -> datetime:
    try:
        return end.replace(year=end.year - DEFAULT_BACKFILL_YEARS)
    except ValueError:
        return end.replace(year=end.year - DEFAULT_BACKFILL_YEARS, month=2, day=28)


def choose_fetch_start(
    requested_start: datetime | None,
    end: datetime,
    max_timestamp: int | None,
    overlap_days: int,
) -> datetime:
    backfill_start = requested_start if requested_start is not None else default_backfill_start(end)
    if max_timestamp is None:
        return backfill_start

    if overlap_days > 0:
        timestamp = max(
            int(backfill_start.timestamp()),
            max_timestamp - (overlap_days * 86_400),
        )
    else:
        timestamp = max_timestamp + 1
    return max(backfill_start, datetime.fromtimestamp(timestamp, UTC))


def load_raw_records(raw_path: Path) -> tuple[dict[str, dict[str, Any]], int]:
    records: dict[str, dict[str, Any]] = {}
    invalid_lines = 0
    if not raw_path.exists():
        return records, invalid_lines
    with raw_path.open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                post = json.loads(line)
            except json.JSONDecodeError:
                invalid_lines += 1
                continue
            post_id = post.get("id")
            if post_id:
                records[post_id] = post
    return records, invalid_lines


def normalize(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "timestamp_utc": int(item.get("created_utc") or 0),
        "author": item.get("author"),
        "title": item.get("title") or "",
        "upvote_count": int(item.get("ups") or 0),
        "comment_count": int(item.get("num_comments") or 0),
        "score": int(item.get("score") or 0),
        "is_stickied": 1 if item.get("stickied") else 0,
        "permalink": item.get("permalink"),
        "serialized_full_post": json.dumps(
            item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ),
    }


def upsert_posts(conn: sqlite3.Connection, posts: Iterable[dict[str, Any]]) -> int:
    rows = list(posts)
    if not rows:
        return 0

    columns = ", ".join(POST_COLUMNS)
    values = ", ".join(f":{column}" for column in POST_COLUMNS)
    updates = ", ".join(
        f"{column}=excluded.{column}" for column in POST_COLUMNS if column != "id"
    )
    conn.executemany(
        f"""
        INSERT INTO posts ({columns})
        VALUES ({values})
        ON CONFLICT(id) DO UPDATE SET {updates}
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def write_raw_records(raw_path: Path, records: dict[str, dict[str, Any]]) -> None:
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = raw_path.with_suffix(raw_path.suffix + ".tmp")
    ordered = sorted(
        records.values(),
        key=lambda item: (int(item.get("created_utc") or 0), str(item.get("id") or "")),
    )
    with tmp_path.open("w", encoding="utf-8") as f:
        for post in ordered:
            f.write(json.dumps(post, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    tmp_path.replace(raw_path)


def merge_raw_records(raw_path: Path, posts: Iterable[dict[str, Any]]) -> tuple[int, int]:
    records, invalid_lines = load_raw_records(raw_path)
    inserted = 0
    for post in posts:
        post_id = post.get("id")
        if not post_id or post_id in records:
            continue
        records[post_id] = post
        inserted += 1

    if inserted or invalid_lines:
        write_raw_records(raw_path, records)
    return inserted, invalid_lines


def import_raw(conn: sqlite3.Connection, raw_path: Path, batch_size: int) -> int:
    total = 0
    batch: list[dict[str, Any]] = []
    with raw_path.open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            batch.append(normalize(json.loads(line)))
            if len(batch) >= batch_size:
                total += upsert_posts(conn, batch)
                batch.clear()
    total += upsert_posts(conn, batch)
    compact_database(conn)
    return total


def update_archive(
    conn: sqlite3.Connection,
    raw_path: Path,
    start: datetime,
    end: datetime,
    batch_size: int,
) -> dict[str, Any]:
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    seen_this_run: set[str] = set()
    cursor = start
    fetched = raw_appended = raw_invalid_lines = upserted = requests = 0
    fetched_posts: list[dict[str, Any]] = []
    batch_rows: list[dict[str, Any]] = []
    last_report = time.monotonic()

    while cursor < end:
        page = fetch_page(cursor, end)
        requests += 1
        if not page:
            break

        max_ts = max(int(item.get("created_utc") or 0) for item in page)
        for item in page:
            post_id = item.get("id")
            timestamp = int(item.get("created_utc") or 0)
            if not post_id or post_id in seen_this_run:
                continue
            if not (int(start.timestamp()) <= timestamp < int(end.timestamp())):
                continue

            seen_this_run.add(post_id)
            fetched += 1
            fetched_posts.append(item)
            batch_rows.append(normalize(item))
            if len(batch_rows) >= batch_size:
                upserted += upsert_posts(conn, batch_rows)
                batch_rows.clear()

        cursor = datetime.fromtimestamp(
            max(max_ts + 1, int(cursor.timestamp()) + 1),
            UTC,
        )

        now = time.monotonic()
        if now - last_report >= 10:
            print(
                f"progress fetched={fetched} upserted={upserted} "
                f"requests={requests} cursor={cursor.isoformat()}",
                file=sys.stderr,
                flush=True,
            )
            last_report = now

    upserted += upsert_posts(conn, batch_rows)
    raw_appended, raw_invalid_lines = merge_raw_records(raw_path, fetched_posts)
    if upserted or raw_appended or raw_invalid_lines:
        compact_database(conn)
    return {
        "source": API_URL,
        "subreddit": SUBREDDIT,
        "start_utc": start.isoformat(),
        "end_utc": end.isoformat(),
        "requests": requests,
        "fetched": fetched,
        "raw_appended": raw_appended,
        "raw_invalid_lines_removed": raw_invalid_lines,
        "db_upserted": upserted,
        "db_rows": conn.execute("SELECT count(*) FROM posts").fetchone()[0],
    }


def compact_database(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("VACUUM")


def iso_utc(ts: int | None) -> str:
    if ts is None:
        return "n/a"
    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def db_stats(conn: sqlite3.Connection, db_path: Path, raw_path: Path) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT
            count(*) AS posts,
            min(timestamp_utc) AS first_ts,
            max(timestamp_utc) AS last_ts,
            sum(upvote_count) AS total_upvotes,
            sum(comment_count) AS total_comments,
            sum(upvote_count + comment_count) AS total_engagement
        FROM posts
        """
    ).fetchone()
    indexes = [
        item[1]
        for item in conn.execute("PRAGMA index_list(posts)").fetchall()
        if item[1].startswith("posts_")
    ]
    columns = [item[1] for item in conn.execute("PRAGMA table_info(posts)").fetchall()]
    return {
        "posts": int(row[0] or 0),
        "first_post_utc": iso_utc(row[1]),
        "last_post_utc": iso_utc(row[2]),
        "total_upvotes": int(row[3] or 0),
        "total_comments": int(row[4] or 0),
        "total_engagement": int(row[5] or 0),
        "db_size_bytes": db_path.stat().st_size if db_path.exists() else 0,
        "raw_size_bytes": raw_path.stat().st_size if raw_path.exists() else 0,
        "columns": columns,
        "indexes": sorted(indexes),
    }


def render_readme(
    readme_path: Path,
    conn: sqlite3.Connection,
    db_path: Path,
    raw_path: Path,
    result: dict[str, Any],
) -> None:
    stats = db_stats(conn, db_path, raw_path)
    schema_rows = "\n".join(f"- `{column}`" for column in stats["columns"])
    index_rows = "\n".join(f"- `{index}`" for index in stats["indexes"])
    readme = f"""# rgolang

SQLite archive and posting-time analysis for r/golang.

This repository stores r/golang submissions in a lean analytics table and keeps
the full source record in JSON for auditability. The daily workflow runs the
same local idempotent script documented below, fills the gap from the last saved
timestamp to the current UTC time, refreshes the analysis reports, and commits
any changed archive files back to the repository.

## Latest Archive Status

- Archive current through: `{stats["last_post_utc"]}`
- Source: `{API_URL}`
- Subreddit: `r/{SUBREDDIT}`
- Fetch window used by last run: `{result.get("start_utc", "n/a")}` to `{result.get("end_utc", "n/a")}`
- Requests in last run: `{result.get("requests", 0)}`
- Posts fetched in last run: `{result.get("fetched", 0)}`
- Raw JSONL rows appended in last run: `{result.get("raw_appended", 0)}`
- Invalid raw JSONL lines cleaned in last run: `{result.get("raw_invalid_lines_removed", 0)}`
- SQLite rows upserted in last run: `{result.get("db_upserted", 0)}`
- Total SQLite posts: `{stats["posts"]}`
- First post UTC: `{stats["first_post_utc"]}`
- Last post UTC: `{stats["last_post_utc"]}`
- Total upvotes: `{stats["total_upvotes"]}`
- Total comments: `{stats["total_comments"]}`
- Total engagement: `{stats["total_engagement"]}`
- SQLite size: `{stats["db_size_bytes"]}` bytes
- Raw JSONL size: `{stats["raw_size_bytes"]}` bytes

## SQLite Schema

`posts` intentionally has no more than 10 columns. Fields needed for the core
analysis are flattened; the rest of the Reddit/archive payload is stored in
`serialized_full_post`.

{schema_rows}

## Indexes

Indexes are created idempotently for timestamp scans, UTC hour/week grouping,
minute-of-week rolling windows, upvotes, comments, score, and engagement
(`upvote_count + comment_count`).

{index_rows}

## Files

- `data/rgolang.sqlite`: SQLite archive, committed intentionally.
- `data/raw/posts.jsonl`: raw post records used to seed and audit the archive.
- `reports/analysis.md`: rendered posting-time analysis.
- `reports/analysis.json`: machine-readable analysis summary.
- `sql/analysis.sql`: reference SQL for the UTC-first query shapes.

## Idempotent Local Update

```sh
python3.14 scripts/update_archive.py \\
  --db data/rgolang.sqlite \\
  --raw data/raw/posts.jsonl \\
  --readme README.md \\
  --start 2016-06-28T00:00:00Z
```

The updater reads the max `timestamp_utc` already in SQLite, applies the
configured overlap window, fetches through the current UTC time, atomically
merges unseen IDs into raw JSONL, and upserts SQLite by primary key. With the
default `--overlap-days 0`, an already-current archive performs no data writes.
If SQLite is missing or empty, it backfills from `--start`; when `--start` is
omitted, it backfills the last 10 years from the run end time.

## Analysis

```sh
python3.14 scripts/analyze.py \\
  --db data/rgolang.sqlite \\
  --json reports/analysis.json \\
  --markdown reports/analysis.md
```

The analysis ranks posting windows in UTC first. Berlin time labels are rendered
only after the UTC windows have been ranked.
"""
    readme_path.write_text(readme, encoding="utf-8")


def readme_needs_refresh(readme_path: Path, result: dict[str, Any]) -> bool:
    if result["db_upserted"] or result["raw_appended"]:
        return True
    if not readme_path.exists():
        return True
    text = readme_path.read_text(encoding="utf-8")
    return "Last successful script run" in text


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/rgolang.sqlite"))
    parser.add_argument("--raw", type=Path, default=Path("data/raw/posts.jsonl"))
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    parser.add_argument(
        "--start",
        default=DEFAULT_START,
        help=(
            "Initial backfill start when SQLite is missing or empty. "
            "Existing databases use max(timestamp_utc)+1 unless --overlap-days is set."
        ),
    )
    parser.add_argument("--end")
    parser.add_argument(
        "--overlap-days",
        type=int,
        default=DEFAULT_OVERLAP_DAYS,
        help="Optional overlap for refreshing recent posts. Default 0 keeps data updates strict gap-fill.",
    )
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--import-raw-only", action="store_true")
    args = parser.parse_args()

    conn = connect(args.db)
    try:
        validate_schema(conn)
        if args.import_raw_only:
            imported = import_raw(conn, args.raw, args.batch_size)
            result = {
                "imported": imported,
                "requests": 0,
                "fetched": imported,
                "raw_appended": 0,
                "raw_invalid_lines_removed": 0,
                "db_upserted": imported,
                "start_utc": "raw-import",
                "end_utc": "raw-import",
                "db": str(args.db),
                "raw": str(args.raw),
            }
            render_readme(args.readme, conn, args.db, args.raw, result)
            print(json.dumps(result))
            return 0

        requested_start = parse_utc(args.start) if args.start else None
        end = parse_utc(args.end) if args.end else datetime.now(UTC)
        max_timestamp = db_max_timestamp(conn)
        start = choose_fetch_start(requested_start, end, max_timestamp, args.overlap_days)

        if start >= end:
            result = {
                "source": API_URL,
                "subreddit": SUBREDDIT,
                "start_utc": start.isoformat(),
                "end_utc": end.isoformat(),
                "requests": 0,
                "fetched": 0,
                "raw_appended": 0,
                "raw_invalid_lines_removed": 0,
                "db_upserted": 0,
                "db_rows": conn.execute("SELECT count(*) FROM posts").fetchone()[0],
            }
        else:
            result = update_archive(conn, args.raw, start, end, args.batch_size)
        result["db"] = str(args.db)
        result["raw"] = str(args.raw)
        if readme_needs_refresh(args.readme, result):
            render_readme(args.readme, conn, args.db, args.raw, result)
        print(json.dumps(result, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
