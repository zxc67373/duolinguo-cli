"""学习统计查询（数据层）：临近遗忘、到期预报、近期记录。

纯查询/计算，不含渲染——渲染在 display.py。
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from . import srs


def forgetting_risk(
    conn: sqlite3.Connection, book_id: int, today: str, limit: int = 10
) -> list[dict]:
    """当前词书已学词按 FSRS 记忆概率升序取 TOP N（越前越危险）。"""
    rows = conn.execute(
        """
        SELECT w.word, w.meaning, p.last_reviewed_at, p.due_at,
               p.stability, p.interval_days
        FROM word_progress p JOIN words w ON w.id = p.word_id
        WHERE w.book_id = ? AND p.status != 'new'
        """,
        (book_id,),
    ).fetchall()
    today_d = date.fromisoformat(today)
    items = []
    for r in rows:
        last = (r["last_reviewed_at"] or "")[:10]
        elapsed = (today_d - date.fromisoformat(last)).days if last else 10**6
        stability = r["stability"] or float(r["interval_days"] or 1)
        due = r["due_at"] or ""
        items.append(
            {
                "word": r["word"],
                "meaning": r["meaning"],
                "retrievability": srs.retrievability(elapsed, stability),
                "overdue_days": max(0, (today_d - date.fromisoformat(due)).days)
                if due and due <= today
                else 0,
                "due_today": due == today,
            }
        )
    items.sort(key=lambda x: x["retrievability"])
    return items[:limit]


def due_forecast(conn: sqlite3.Connection, book_id: int, today: str) -> dict:
    """未来 7 天到期分布 + 逾期/今日到期统计（Anki 式预报）。"""
    today_d = date.fromisoformat(today)
    rows = conn.execute(
        """
        SELECT p.due_at FROM word_progress p
        JOIN words w ON w.id = p.word_id
        WHERE w.book_id = ? AND p.status != 'new' AND p.due_at != ''
        """,
        (book_id,),
    ).fetchall()
    days = {(today_d + timedelta(days=i)).isoformat(): 0 for i in range(1, 8)}
    overdue = today_due = 0
    for r in rows:
        d = r["due_at"]
        if d < today:
            overdue += 1
        elif d == today:
            today_due += 1
        elif d in days:
            days[d] += 1
    return {
        "overdue": overdue,
        "today": today_due,
        "days": [(k, v) for k, v in days.items() if v > 0],
    }


def recent_daily(conn: sqlite3.Connection, days: int = 14) -> list[dict]:
    """近 N 天每日统计（日期升序）。"""
    rows = conn.execute(
        "SELECT * FROM daily_stats ORDER BY date DESC LIMIT ?", (days,)
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def recent_accuracy(
    conn: sqlite3.Connection, limit: int = 30, min_samples: int = 10
) -> float | None:
    """最近 N 次作答的正确率（样本不足返回 None，供自适应难度判断）。"""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n, COALESCE(SUM(correct), 0) AS c
        FROM (SELECT correct FROM review_log ORDER BY id DESC LIMIT ?)
        """,
        (limit,),
    ).fetchone()
    n = row["n"] or 0
    if n < min_samples:
        return None
    return row["c"] / n
