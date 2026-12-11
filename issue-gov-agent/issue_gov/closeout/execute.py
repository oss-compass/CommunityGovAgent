"""领取到期记录后核对正文，用检查同一令牌发提醒并关闭 Issue。"""

import logging
import math
import secrets

from common.errors import IssueProcessingError
from common.store import connect
from issue_gov.closeout.comment import close_notice
from issue_gov.closeout.schedule import (
    ensure_marker,
    finish,
    held,
    note_cooldown,
    note_failure,
    release,
)
from issue_gov.content import issue_content_hash

LOG = logging.getLogger("issue-gov-close")
DEFER_SECONDS = 300
RETRY_DELAY = 5


def execute_claimed(config, client, row: dict, now: float) -> None:
    """处理一条已领取的到期记录。平台失败写回该行，不进入分析队列。"""
    try:
        _perform(config, client, row, now)
    except IssueProcessingError as exc:
        _fail(config, row, exc, now)
    except Exception:
        LOG.exception("超时关闭出现内部错误：仓库=%s，Issue=#%s", row["repository"], row["issue_number"])
        _fail(config, row, IssueProcessingError("关闭程序发生内部错误"), now)


def _perform(config, client, row: dict, now: float) -> None:
    repository, number = row["repository"], int(row["issue_number"])
    owner, digest = row["owner"], row["content_hash"]
    with connect(config) as db:
        cooldown = _cooldown_until(db, now)
        if cooldown is not None:
            release(db, repository, number, owner, digest,
                    due_at=max(float(row["due_at"] or now), cooldown), now=now, reason="平台限流，稍后关闭")
            return
        if _analysis_pending(db, repository, number):
            release(db, repository, number, owner, digest, due_at=now + DEFER_SECONDS,
                    now=now, reason="检查任务仍在进行")
            return
        if not held(db, repository, number, owner, digest):
            return
    if repository not in config.repositories:
        _stop(config, repository, number, owner, digest, "cancelled", now, "仓库已不在接入列表中")
        return
    path = f"/repos/{repository}/issues/{number}"
    issue = _read_issue(client, path)
    if issue is None:
        _stop(config, repository, number, owner, digest, "cancelled", now, "编号不是可关闭的 Issue")
        return
    if issue.get("state") == "closed":
        _stop(config, repository, number, owner, digest, "closed", now, None)
        LOG.info("Issue 已处于关闭状态：仓库=%s，Issue=#%s", repository, number)
        return
    if issue_content_hash(issue) != digest or not _check_matches(config, repository, number, digest):
        _stop(config, repository, number, owner, digest, "cancelled", now, "正文已变化，未关闭")
        return
    marker = _marker(config, repository, number, owner, digest, now)
    if marker is None:
        return
    notice = close_notice(config.close_after_working_days) + "\n\n" + marker
    if not client.has_comment(repository, number, marker):
        client.create_comment(repository, number, notice)
    latest = _read_issue(client, path)
    if latest is None:
        _stop(config, repository, number, owner, digest, "cancelled", now, "编号不是可关闭的 Issue")
        return
    if latest.get("state") == "closed":
        _stop(config, repository, number, owner, digest, "closed", now, None)
        return
    if issue_content_hash(latest) != digest:
        _stop(config, repository, number, owner, digest, "cancelled", now, "正文已变化，未关闭")
        return
    with connect(config) as db:
        if not held(db, repository, number, owner, digest):
            return
    client.request("PATCH", path, {"state": "close"})
    _stop(config, repository, number, owner, digest, "closed", now, None)
    LOG.info("已自动关闭：仓库=%s，Issue=#%s", repository, number)


def _read_issue(client, path: str) -> dict | None:
    """读取 Issue。不是 Issue 时返回 None。平台 404 交给失败处理并取消记录。"""
    issue = client.request("GET", path)
    if not isinstance(issue, dict) or "pull_request" in issue:
        return None
    return issue


def _check_matches(config, repository: str, number: int, digest: str) -> bool:
    with connect(config) as db:
        checked = db.execute("""SELECT content_hash FROM issue_checks
                                WHERE repository=? AND issue_number=?""",
                             (repository, number)).fetchone()
    return checked is not None and checked["content_hash"] == digest


def _marker(config, repository: str, number: int, owner: str, digest: str, now: float) -> str | None:
    marker = f"<!-- issue-gov-close:{secrets.token_hex(24)} -->"
    with connect(config) as db:
        return ensure_marker(db, repository, number, owner, digest, marker, now)


def _analysis_pending(db, repository: str, number: int) -> bool:
    active = db.execute("""SELECT 1 FROM events WHERE repository=? AND issue_number=?
                           AND state IN ('queued', 'dispatching', 'running') LIMIT 1""",
                        (repository, number)).fetchone()
    if active is not None:
        return True
    pending = db.execute("""SELECT 1 FROM pending_comments WHERE repository=? AND issue_number=?""",
                         (repository, number)).fetchone()
    return pending is not None


def _cooldown_until(db, now: float) -> float | None:
    row = db.execute("SELECT until FROM api_cooldown WHERE name='atomgit'").fetchone()
    if row is not None and row["until"] > now:
        return float(row["until"])
    return None


def _stop(config, repository: str, number: int, owner: str, digest: str, state: str,
          now: float, reason: str | None) -> None:
    with connect(config) as db:
        finish(db, repository, number, owner, digest, state, now, reason)


def _fail(config, row: dict, exc: IssueProcessingError, now: float) -> None:
    if exc.status_code == 404 and not exc.retryable:
        _stop(config, row["repository"], int(row["issue_number"]), row["owner"], row["content_hash"],
              "cancelled", now, "Issue 不存在")
        LOG.info("Issue 不存在，取消关闭：仓库=%s，Issue=#%s", row["repository"], row["issue_number"])
        return
    delay = RETRY_DELAY
    if exc.status_code == 429:
        delay = max(delay, math.ceil(exc.retry_after))
    terminal = not exc.retryable
    with connect(config) as db:
        if exc.status_code == 429:
            note_cooldown(db, now + delay)
        note_failure(db, row["repository"], int(row["issue_number"]), row["owner"], row["content_hash"],
                     now=now, due_at=now + delay, reason=str(exc), terminal=terminal)
    LOG.warning("超时关闭未完成：仓库=%s，Issue=#%s，原因=%s", row["repository"], row["issue_number"], exc)
