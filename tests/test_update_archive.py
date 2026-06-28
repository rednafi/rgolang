from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import scripts.update_archive as updater


def post(post_id: str, ts: int, ups: int = 1, comments: int = 0) -> dict[str, object]:
    return {
        "id": post_id,
        "created_utc": ts,
        "author": f"user_{post_id}",
        "title": f"title {post_id}",
        "ups": ups,
        "num_comments": comments,
        "score": ups,
        "stickied": False,
        "permalink": f"/r/golang/comments/{post_id}/x/",
    }


def fake_fetcher(pages: list[list[dict[str, object]]]):
    calls = {"count": 0}

    def fake_fetch_page(after: datetime, before: datetime, attempt: int = 1) -> list[dict[str, object]]:
        index = calls["count"]
        calls["count"] += 1
        if index >= len(pages):
            return []
        return pages[index]

    return fake_fetch_page


def read_raw_ids(raw_path: Path) -> list[str]:
    return [json.loads(line)["id"] for line in raw_path.read_text().splitlines() if line.strip()]


class UpdateArchiveTests(unittest.TestCase):
    def test_missing_db_backfills_from_requested_start(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "archive.sqlite"
            raw_path = root / "posts.jsonl"
            start = datetime(2020, 1, 1, tzinfo=UTC)
            end = datetime(2020, 1, 2, tzinfo=UTC)

            with patch.object(
                updater,
                "fetch_page",
                fake_fetcher([[post("a", 1577836801), post("b", 1577840400)], []]),
            ):
                conn = updater.connect(db_path)
                try:
                    updater.validate_schema(conn)
                    chosen = updater.choose_fetch_start(start, end, updater.db_max_timestamp(conn), 0)
                    result = updater.update_archive(conn, raw_path, chosen, end, 100)
                    rows = conn.execute("SELECT id, timestamp_utc FROM posts ORDER BY timestamp_utc").fetchall()
                finally:
                    conn.close()

            self.assertEqual(chosen, start)
            self.assertEqual(result["fetched"], 2)
            self.assertEqual(result["raw_appended"], 2)
            self.assertEqual(result["db_upserted"], 2)
            self.assertEqual([tuple(row) for row in rows], [("a", 1577836801), ("b", 1577840400)])
            self.assertEqual(read_raw_ids(raw_path), ["a", "b"])

    def test_existing_db_fetches_delta_only(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "archive.sqlite"
            raw_path = root / "posts.jsonl"
            start = datetime(2020, 1, 1, tzinfo=UTC)
            end = datetime(2020, 1, 3, tzinfo=UTC)
            conn = updater.connect(db_path)
            try:
                updater.upsert_posts(conn, [updater.normalize(post("old", 1577836801))])
                updater.merge_raw_records(raw_path, [post("old", 1577836801)])
                with patch.object(updater, "fetch_page", fake_fetcher([[post("new", 1577923200)], []])):
                    chosen = updater.choose_fetch_start(start, end, updater.db_max_timestamp(conn), 0)
                    result = updater.update_archive(conn, raw_path, chosen, end, 100)
                rows = conn.execute("SELECT id FROM posts ORDER BY timestamp_utc").fetchall()
            finally:
                conn.close()

            self.assertEqual(chosen, datetime.fromtimestamp(1577836802, UTC))
            self.assertEqual(result["fetched"], 1)
            self.assertEqual(result["raw_appended"], 1)
            self.assertEqual([row[0] for row in rows], ["old", "new"])
            self.assertEqual(read_raw_ids(raw_path), ["old", "new"])

    def test_repeated_run_is_no_op_when_no_gap(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "archive.sqlite"
            raw_path = root / "posts.jsonl"
            conn = updater.connect(db_path)
            try:
                updater.upsert_posts(conn, [updater.normalize(post("a", 1577836801))])
                updater.merge_raw_records(raw_path, [post("a", 1577836801)])
            finally:
                conn.close()

            before_db = db_path.read_bytes()
            before_raw = raw_path.read_bytes()

            conn = updater.connect(db_path)
            try:
                before_db = db_path.read_bytes()
                before_raw = raw_path.read_bytes()

                end = datetime.fromtimestamp(1577836801, UTC)
                start = updater.choose_fetch_start(
                    datetime(2020, 1, 1, tzinfo=UTC),
                    end,
                    updater.db_max_timestamp(conn),
                    0,
                )
                self.assertGreaterEqual(start, end)
                if start < end:
                    with patch.object(updater, "fetch_page", fake_fetcher([])):
                        updater.update_archive(conn, raw_path, start, end, 100)
            finally:
                conn.close()

            self.assertEqual(db_path.read_bytes(), before_db)
            self.assertEqual(raw_path.read_bytes(), before_raw)

    def test_raw_merge_dedupes_and_cleans_invalid_lines(self) -> None:
        with TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / "posts.jsonl"
            raw_path.write_text(
                json.dumps(post("a", 10), separators=(",", ":")) + "\nnot-json\n",
                encoding="utf-8",
            )

            inserted, invalid = updater.merge_raw_records(
                raw_path,
                [post("a", 10), post("b", 20), post("b", 20)],
            )

            self.assertEqual(inserted, 1)
            self.assertEqual(invalid, 1)
            self.assertEqual(read_raw_ids(raw_path), ["a", "b"])

    def test_schema_has_exactly_ten_columns(self) -> None:
        with TemporaryDirectory() as tmp:
            conn = updater.connect(Path(tmp) / "archive.sqlite")
            try:
                columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()]
                indexes = {row[1] for row in conn.execute("PRAGMA index_list(posts)").fetchall()}
            finally:
                conn.close()

        self.assertEqual(columns, updater.POST_COLUMNS)
        self.assertEqual(len(columns), 10)
        self.assertIn("posts_timestamp_utc_idx", indexes)
        self.assertIn("posts_utc_weekday_hour_idx", indexes)
        self.assertIn("posts_utc_minute_of_week_idx", indexes)
        self.assertIn("posts_engagement_idx", indexes)

    def test_default_backfill_start_is_last_ten_years(self) -> None:
        end = datetime(2026, 6, 28, tzinfo=UTC)
        self.assertEqual(updater.default_backfill_start(end), datetime(2016, 6, 28, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
