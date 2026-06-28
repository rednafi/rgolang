# rgolang

SQLite archive and posting-time analysis for r/golang.

This repository stores r/golang submissions in a lean analytics table and keeps
the full source record in JSON for auditability. The daily workflow runs the
same local idempotent script documented below, fills the gap from the last saved
timestamp to the current UTC time, refreshes the analysis reports, and commits
any changed archive files back to the repository.

## Latest Archive Status

- Archive current through: `2026-06-27T23:15:43Z`
- Source: `https://arctic-shift.photon-reddit.com/api/posts/search`
- Subreddit: `r/golang`
- Fetch window used by last run: `2026-06-27T23:15:44+00:00` to `2026-06-28T01:26:52.664979+00:00`
- Requests in last run: `1`
- Posts fetched in last run: `0`
- Raw JSONL rows appended in last run: `0`
- Invalid raw JSONL lines cleaned in last run: `0`
- SQLite rows upserted in last run: `0`
- Total SQLite posts: `80714`
- First post UTC: `2016-06-28T08:32:10Z`
- Last post UTC: `2026-06-27T23:15:43Z`
- Total upvotes: `1135210`
- Total comments: `664837`
- Total engagement: `1800047`
- SQLite size: `357224448` bytes
- Raw JSONL size: `261915011` bytes

## SQLite Schema

`posts` intentionally has no more than 10 columns. Fields needed for the core
analysis are flattened; the rest of the Reddit/archive payload is stored in
`serialized_full_post`.

- `id`
- `timestamp_utc`
- `author`
- `title`
- `upvote_count`
- `comment_count`
- `score`
- `is_stickied`
- `permalink`
- `serialized_full_post`

## Indexes

Indexes are created idempotently for timestamp scans, UTC hour/week grouping,
minute-of-week rolling windows, upvotes, comments, score, and engagement
(`upvote_count + comment_count`).

- `posts_author_idx`
- `posts_comment_count_idx`
- `posts_engagement_idx`
- `posts_nonstickied_utc_weekday_hour_idx`
- `posts_score_idx`
- `posts_timestamp_utc_idx`
- `posts_upvote_count_idx`
- `posts_utc_hour_idx`
- `posts_utc_minute_of_week_idx`
- `posts_utc_weekday_hour_idx`

## Files

- `data/rgolang.sqlite`: SQLite archive, committed intentionally.
- `data/raw/posts.jsonl`: raw post records used to seed and audit the archive.
- `reports/analysis.md`: rendered posting-time analysis.
- `reports/analysis.json`: machine-readable analysis summary.
- `sql/analysis.sql`: reference SQL for the UTC-first query shapes.

## Idempotent Local Update

```sh
python3.14 scripts/update_archive.py \
  --db data/rgolang.sqlite \
  --raw data/raw/posts.jsonl \
  --readme README.md \
  --start 2016-06-28T00:00:00Z
```

The updater reads the max `timestamp_utc` already in SQLite, backs up by a
the configured overlap window, fetches through the current UTC time, atomically
merges unseen IDs into raw JSONL, and upserts SQLite by primary key. With the
default `--overlap-days 0`, an already-current archive performs no data writes.

## Analysis

```sh
python3.14 scripts/analyze.py \
  --db data/rgolang.sqlite \
  --json reports/analysis.json \
  --markdown reports/analysis.md
```

The analysis ranks posting windows in UTC first. Berlin time labels are rendered
only after the UTC windows have been ranked.
