-- UTC-first query shapes used by scripts/analyze.py.
-- Berlin labels are rendered only after the UTC windows are ranked.

-- Hour-of-week buckets. Monday=0, Sunday=6.
WITH base AS (
    SELECT
        ((CAST(timestamp_utc / 86400 AS INTEGER) + 3) % 7) AS utc_weekday,
        (CAST(timestamp_utc / 3600 AS INTEGER) % 24) AS utc_hour,
        upvote_count,
        comment_count,
        upvote_count + comment_count AS engagement
    FROM posts
)
SELECT
    utc_weekday,
    utc_hour,
    count(*) AS posts,
    avg(upvote_count) AS avg_upvotes,
    avg(comment_count) AS avg_comments,
    avg(engagement) AS avg_engagement
FROM base
GROUP BY utc_weekday, utc_hour
ORDER BY avg_engagement DESC;

-- Minute-of-week expression for rolling-window analysis.
-- Monday 00:00 UTC is 0; Sunday 23:59 UTC is 10079.
SELECT
    ((CAST(timestamp_utc / 60 AS INTEGER) + 4320) % 10080) AS utc_minute_of_week,
    upvote_count,
    comment_count,
    upvote_count + comment_count AS engagement
FROM posts;
