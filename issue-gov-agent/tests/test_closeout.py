"""超时关闭：工作日、到期记录和关闭动作。不访问真实平台。"""

from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import issue_gov  # noqa: F401
import common.atomgit as atomgit
from common.errors import IssueProcessingError
from common.store import connect, initialize
import issue_gov.closeout.calendar as calendar
from issue_gov.closeout.calendar import CalendarUnavailable, add_working_days
from issue_gov.closeout.comment import close_notice
from issue_gov.closeout.execute import execute_claimed
from issue_gov.closeout.runner import run_once
from issue_gov.closeout.schedule import claim, retry_failed, sync_after_check
from issue_gov.content import issue_content_hash
from issue_gov.settings import Config
import issue_gov.worker as worker

SHANGHAI = ZoneInfo("Asia/Shanghai")
ISSUE = {"title": "[Bug] 崩溃", "body": "### 问题描述\n启动后退出", "state": "open"}


def _at(year, month, day, hour=10) -> float:
    return datetime(year, month, day, hour, tzinfo=SHANGHAI).timestamp()


class CalendarTests(unittest.TestCase):
    def test_counts_two_working_days_and_skips_the_weekend(self):
        due = datetime.fromtimestamp(add_working_days(_at(2026, 12, 3), 2), SHANGHAI)
        self.assertEqual(due.date().isoformat(), "2026-12-07")
        self.assertEqual(due.hour, 10)

    def test_weekend_start_does_not_count_until_a_workday(self):
        due = datetime.fromtimestamp(add_working_days(_at(2026, 12, 5), 2), SHANGHAI)
        self.assertEqual(due.date().isoformat(), "2026-12-08")

    def test_makeup_sunday_counts_and_holiday_friday_does_not(self):
        # 2026-01-02 是周五但放假；2026-01-04 是周日但调休上班。
        due = datetime.fromtimestamp(add_working_days(_at(2026, 1, 2), 2), SHANGHAI)
        self.assertEqual(due.date().isoformat(), "2026-01-05")

    def test_missing_year_does_not_guess(self):
        with self.assertRaises(CalendarUnavailable):
            add_working_days(_at(2027, 12, 31), 2)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Config("secret", "token", ("example/repo",), str(Path(temp.name) / "events.db"))
        initialize(self.config)
        self.now = _at(2026, 12, 3, 9)

    def _row(self):
        with connect(self.config) as db:
            return db.execute("SELECT * FROM issue_deadlines WHERE repository=? AND issue_number=?",
                              ("example/repo", 4)).fetchone()

    def test_failure_arms_and_same_body_keeps_the_due_time(self):
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "failed"}, self.now, 2)
        first = self._row()["due_at"]
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"status": "partial_match"}, self.now + 3600, 2)
        self.assertEqual(self._row()["due_at"], first)
        self.assertEqual(self._row()["state"], "armed")

    def test_new_body_resets_and_pass_cancels(self):
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "failed"}, self.now, 2)
            sync_after_check(db, "example/repo", 4, "hash-b", {"label_verdict": "failed"}, self.now + 86400, 2)
        self.assertEqual(self._row()["content_hash"], "hash-b")
        self.assertGreater(self._row()["due_at"], self._row()["failed_at"])
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-b", {"label_verdict": "passed"}, self.now + 90000, 2)
        self.assertEqual(self._row()["state"], "cancelled")

    def test_unchanged_summary_does_not_touch_a_deadline(self):
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "failed"}, self.now, 2)
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "unchanged"}, self.now + 10, 2)
        self.assertEqual(self._row()["state"], "armed")
        self.assertEqual(self._row()["failed_at"], self.now)

    def test_missing_calendar_marks_failed_without_a_due_time(self):
        def missing(_day):
            raise NotImplementedError("no available data for year 2099")

        with patch.object(calendar, "official_workday", missing), connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "failed"}, self.now, 2)
        row = self._row()
        self.assertEqual(row["state"], "failed")
        self.assertIsNone(row["due_at"])

    def test_claim_takes_one_row_and_expired_lease_can_be_taken_again(self):
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "failed"}, self.now, 2)
        due = self._row()["due_at"]
        self.assertIsNone(claim(self.config, due - 1, "early"))
        first = claim(self.config, due, "owner-a")
        self.assertEqual(first["owner"], "owner-a")
        self.assertIsNone(claim(self.config, due, "owner-b"))
        again = claim(self.config, first["lease_until"] + 1, "owner-b")
        self.assertEqual(again["owner"], "owner-b")

    def test_retry_recomputes_from_the_original_failure_time(self):
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, "hash-a", {"label_verdict": "failed"}, self.now, 2)
            db.execute("UPDATE issue_deadlines SET state='failed', attempts=5 WHERE issue_number=4")
        self.assertEqual(retry_failed(self.config), 1)
        self.assertEqual(self._row()["state"], "armed")
        self.assertEqual(self._row()["attempts"], 0)
        self.assertEqual(self._row()["failed_at"], self.now)


class ExecuteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Config("secret", "token", ("example/repo",), str(Path(temp.name) / "events.db"),
                             close_after_working_days=2)
        initialize(self.config)
        self.digest = issue_content_hash(ISSUE)
        self.now = _at(2026, 12, 3, 9)
        with connect(self.config) as db:
            sync_after_check(db, "example/repo", 4, self.digest, {"label_verdict": "failed"}, self.now, 2)
            db.execute("""INSERT INTO issue_checks
                          (repository, issue_number, content_hash, comment_marker, issue_updated_at)
                          VALUES ('example/repo', 4, ?, NULL, NULL)""", (self.digest,))
        self.due = self._deadline()["due_at"]

    def _deadline(self):
        with connect(self.config) as db:
            return db.execute("SELECT * FROM issue_deadlines WHERE issue_number=4").fetchone()

    def _client(self, issue=None, fail=None):
        current = dict(issue or ISSUE)
        comments = []

        def request(method, path, data=None):
            if fail is not None and method == "GET" and "/comments" not in path:
                raise fail
            if method == "GET" and "/comments" in path:
                return list(comments)
            if method == "GET":
                return dict(current)
            if method == "POST":
                comments.append({"id": 1, "body": data["body"]})
                return {}
            if method == "PATCH":
                current["state"] = "closed"
                request.patched = data
                return dict(current)
            raise AssertionError(method + " " + path)

        request.patched = None
        request.comments = comments
        client = atomgit.AtomGit("token", request_interval=0)
        client.request = request
        return client

    def test_close_posts_the_notice_then_closes(self):
        client = self._client()
        self.assertTrue(run_once(self.config, client, self.due))
        self.assertEqual(self._deadline()["state"], "closed")
        self.assertEqual(client.request.patched, {"state": "close"})
        body = client.request.comments[0]["body"]
        self.assertTrue(body.startswith(close_notice(2)))
        self.assertIn("<!-- issue-gov-close:", body)
        self.assertFalse(run_once(self.config, client, self.due + 10))

    def test_disabled_switch_does_not_claim(self):
        quiet = Config("secret", "token", ("example/repo",), self.config.database,
                       timeout_close_enabled=False)
        client = self._client()
        self.assertFalse(run_once(quiet, client, self.due))
        self.assertEqual(self._deadline()["state"], "armed")
        self.assertIsNone(client.request.patched)

    def test_running_check_defers_without_calling_the_platform(self):
        with connect(self.config) as db:
            db.execute("""INSERT INTO events(event_id, repository, issue_number, state, updated_at)
                          VALUES ('evt', 'example/repo', 4, 'running', 1)""")
        client = self._client()
        self.assertTrue(run_once(self.config, client, self.due))
        self.assertEqual(self._deadline()["state"], "armed")
        self.assertGreater(self._deadline()["due_at"], self.due)
        self.assertIsNone(client.request.patched)
        self.assertEqual(client.request.comments, [])

    def test_changed_body_cancels_without_closing(self):
        client = self._client({**ISSUE, "body": "已经改过"})
        self.assertTrue(run_once(self.config, client, self.due))
        self.assertEqual(self._deadline()["state"], "cancelled")
        self.assertIsNone(client.request.patched)
        self.assertEqual(client.request.comments, [])

    def test_already_closed_issue_does_not_get_another_comment(self):
        client = self._client({**ISSUE, "state": "closed"})
        run_once(self.config, client, self.due)
        self.assertEqual(self._deadline()["state"], "closed")
        self.assertEqual(client.request.comments, [])
        self.assertIsNone(client.request.patched)

    def test_rate_limit_waits_and_keeps_the_marker_slot(self):
        error = IssueProcessingError("AtomGit 请求被限流，HTTP 429", status_code=429, retry_after=9)
        client = self._client(fail=error)
        run_once(self.config, client, self.due)
        row = self._deadline()
        self.assertEqual(row["state"], "armed")
        self.assertEqual(row["attempts"], 1)
        with connect(self.config) as db:
            until = db.execute("SELECT until FROM api_cooldown WHERE name='atomgit'").fetchone()["until"]
        self.assertGreaterEqual(until, self.due + 9)

    def test_existing_marker_is_not_posted_twice(self):
        client = self._client()
        row = claim(self.config, self.due, "owner-a")
        with connect(self.config) as db:
            db.execute("UPDATE issue_deadlines SET comment_marker=? WHERE issue_number=4",
                       ("<!-- issue-gov-close:abc -->",))
        client.request.comments.append({"id": 7, "body": "提醒\n\n<!-- issue-gov-close:abc -->"})
        execute_claimed(self.config, client, dict(row) | {"comment_marker": "<!-- issue-gov-close:abc -->"}, self.due)
        self.assertEqual(len(client.request.comments), 1)
        self.assertEqual(self._deadline()["state"], "closed")

    def test_closed_issue_during_check_cancels_the_deadline(self):
        with patch.object(atomgit.AtomGit, "request", return_value={**ISSUE, "state": "closed"}):
            result = worker._process_issue(self.config, "example/repo", 4,
                                           client=atomgit.AtomGit("token", request_interval=0))
        self.assertEqual(result["comment_action"], "skipped_closed")
        self.assertEqual(self._deadline()["state"], "cancelled")


class SwitchTests(unittest.TestCase):
    def test_switch_defaults_to_enabled_and_rejects_other_values(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "repository.yml"
        path.write_text("example/repo: []\n", encoding="utf-8")
        base = {"WEBHOOK_SECRET": "secret", "ATOMGIT_TOKEN": "token", "LLM_API_KEY": "key",
                "LLM_BASE_URL": "https://models.example", "LLM_MODEL": "m"}
        with patch("issue_gov.settings.paths.repository_file", return_value=path):
            self.assertTrue(Config.from_env(base).timeout_close_enabled)
            self.assertEqual(Config.from_env(base).close_after_working_days, 2)
            self.assertFalse(Config.from_env({**base, "ISSUE_TIMEOUT_CLOSE_ENABLED": "0"}).timeout_close_enabled)
            with self.assertRaises(ValueError):
                Config.from_env({**base, "ISSUE_TIMEOUT_CLOSE_ENABLED": "开启"})
            with self.assertRaises(ValueError):
                Config.from_env({**base, "CLOSE_AFTER_WORKING_DAYS": "0"})
