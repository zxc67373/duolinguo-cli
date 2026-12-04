"""学习会话引擎：队列编排、答题交互循环、错词重练。"""

from __future__ import annotations

import random
import sqlite3
import sys
from dataclasses import dataclass, field

from . import config, db, display, gamify, quiz, srs, stats


class QuitSession(Exception):
    """用户输入 q 主动退出会话。"""


def robust_input(prompt: str = "") -> str:
    """多编码兼容的输入：按 UTF-8 → GB18030(GBK/GB2312) → Latin-1 兜底解码。

    默认 input() 按 locale（通常 UTF-8）解码，GBK 终端/输入法送来的
    中文标点（如全角 ？）会抛 UnicodeDecodeError。这里直接读原始字节
    依次尝试解码——全角标点解码后由 NFKC 归一化继续正常处理。
    EOF 时与原 input() 一致抛 EOFError。
    """
    if not hasattr(sys.stdin, "buffer"):
        return input(prompt)  # 非常规 stdin（如测试替身）退回默认
    print(prompt, end="", flush=True)
    try:
        raw = sys.stdin.buffer.readline()
    except (OSError, ValueError):
        return input("")
    if raw == b"":
        raise EOFError
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc).rstrip("\r\n")
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace").rstrip("\r\n")


def safe_input(input_fn):
    """包装输入函数：终端字节解码失败时提示重输而非崩溃（自定义 input_fn 的最后防线）。"""

    def wrapped(prompt):
        while True:
            try:
                return input_fn(prompt)
            except UnicodeDecodeError:
                display.console.print(
                    "[yellow]输入编码异常（终端解码失败），请重新输入[/]"
                )

    return wrapped


@dataclass
class SessionResult:
    """一次会话的结果汇总。"""

    book_slug: str
    book_name: str
    mode: str
    goal: int = 0
    goal_done: int = 0
    answered: int = 0
    correct: int = 0
    new_learned: int = 0
    reviews_done: int = 0
    retries: int = 0
    xp: int = 0
    goal_met_now: bool = False
    streak: int = 0
    unit: int = 1
    units_completed: list[int] = field(default_factory=list)
    quit_early: bool = False
    queued: int = 0
    types: list[str] = field(default_factory=list)  # 本批抽中的题型（2 种）


def compose_queue(
    conn: sqlite3.Connection,
    book_id: int,
    today: str,
    count: int,
    mode: str = config.MODE_LEARN,
    rng: random.Random | None = None,
) -> list[tuple[sqlite3.Row, bool]]:
    """编排学习队列，返回 [(词条行, 是否新词), ...]。

    - learn：到期复习优先占一半核心名额，新词补足；核心预算预留约 1/4 给
      「历史召回」——学过但今天没碰过的词（错题优先），到期再久也随机重现；
      核心没用满时召回补足，召回池耗尽再用剩余到期/新词补；
    - review：只要到期复习词；
    - wrong：错题本专项重练（按错次降序）。
    """
    if mode == config.MODE_REVIEW:
        due = db.fetch_due(conn, book_id, today, count)
        return [(row, False) for row in due]
    if mode == config.MODE_WRONG:
        return [(row, False) for row in db.fetch_wrong_words(conn, book_id, count)]

    rng = rng or random.Random()

    # 历史召回池（今天之前学过/答过的词），错题在前
    priority, rest = db.fetch_recall_candidates(conn, book_id, today)
    rng.shuffle(priority)
    rng.shuffle(rest)
    history = priority + rest
    recall_quota = min(count // 4, len(history))
    core = count - recall_quota

    # 核心：到期 + 新词（原有逻辑，预算 core）
    due = db.fetch_due(conn, book_id, today, count)
    due_part = due[: core // 2]
    need = core - len(due_part)
    new = db.fetch_new(conn, book_id, need)
    extra_due = due[len(due_part) : len(due_part) + max(0, need - len(new))]
    picked = list(due_part + extra_due)

    queue: list[tuple[sqlite3.Row, bool]] = [(row, False) for row in picked]
    queue += [(row, True) for row in new]
    have = {r["id"] for r in picked} | {r["id"] for r in new}

    # 历史召回补足（优先错题，长期随机重现）
    for r in history:
        if len(queue) >= count:
            break
        if r["id"] not in have:
            queue.append((r, False))
            have.add(r["id"])

    # 仍不足（召回池也空）→ 剩余到期、新词兜底
    if len(queue) < count:
        for r in due:
            if len(queue) >= count:
                break
            if r["id"] not in have:
                queue.append((r, False))
                have.add(r["id"])
    if len(queue) < count:
        # 多取一些并过滤已在队列的（避免取回首词就停）
        for r in db.fetch_new(conn, book_id, count):
            if len(queue) >= count:
                break
            if r["id"] not in have:
                queue.append((r, True))
                have.add(r["id"])
    return queue


def _all_words(conn: sqlite3.Connection, book_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM words WHERE book_id = ? ORDER BY unit, id", (book_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def _ask(q: quiz.Question, input_fn) -> tuple[bool, str, int]:
    """向用户提问，返回 (是否答对, 作答原文, 用过的提示级数)。q 退出抛 QuitSession。

    - `?`（半/全角均可）：所有题型通用的渐进提示，按题型阶梯逐级给，不直接给答案
    - 拼写答错当场订正：显示答案，必须重新输入正确才放行
    """
    hint_level = 0
    while True:
        if q.qtype == quiz.SPELLING:
            raw = input_fn("拼写这个单词（? 提示 / q 退出）: ")
        else:
            raw = input_fn("选择 1-4（? 提示 / q 退出）: ")
        text = raw.strip()
        key = quiz.normalize(text)  # 全角→半角等归一化，兼容中文输入法

        if key == "q":
            raise QuitSession

        if key == "?":
            hint_level += 1
            display.print_hint(q, hint_level)
            continue

        if q.qtype == quiz.SPELLING:
            ok = quiz.grade_spelling(text, q.answer)
            if not ok:
                _correct_spelling(q, input_fn)
            return ok, text, hint_level

        # 选择题：输 1-4，或直接输入选项原文（如拼出目标单词）也算选中
        idx = None
        if q.options is not None:
            if key in ("1", "2", "3", "4"):
                idx = int(key) - 1
            else:
                idx = _match_option_text(q, key)
        if idx is None or idx >= len(q.options or []):
            display.console.print("[yellow]请输入 1-4，或直接输入选项内容[/]")
            continue
        return idx == q.answer_index, q.options[idx], hint_level


def _match_option_text(q: quiz.Question, key: str) -> int | None:
    """按选项原文匹配（归一化后全等）：直接拼出/输入选项内容时命中其下标。"""
    if not q.options:
        return None
    for i, opt in enumerate(q.options):
        if quiz.normalize(opt) == key:
            return i
    return None


def _correct_spelling(q: quiz.Question, input_fn) -> None:
    """拼写订正：显示答案后反复要求输入，输入正确才返回。"""
    display.print_correction_begin(q)
    while True:
        raw = input_fn(f"重新输入 {q.answer}: ")
        text = raw.strip()
        if quiz.normalize(text) == "q":
            raise QuitSession
        if not text:
            continue  # 空输入不算，重新显示提示
        if quiz.grade_spelling(text, q.answer):
            display.print_correction_ok()
            return
        display.print_correction_retry()


def _apply_answer(
    conn: sqlite3.Connection,
    word_id: int,
    correct: bool,
    qtype: str,
    response: str,
    today: str,
    rating: int | None = None,
) -> None:
    """推进 SRS 状态并落库（进度 + 答题日志）。rating 显式传 Hard/Good/Easy。"""
    prog = db.get_progress(conn, word_id)
    state = srs.WordState.from_row(prog) if prog else srs.WordState()
    state = srs.schedule(state, correct, today, rating=rating)
    db.upsert_progress(
        conn,
        word_id,
        status=state.status,
        ease=state.ease,
        interval_days=state.interval_days,
        reps=state.reps,
        lapses=state.lapses,
        due_at=state.due_at,
        last_reviewed_at=db.now_str(),
        stability=state.stability,
        difficulty=state.difficulty,
    )
    db.add_review_log(conn, word_id, db.now_str(), qtype, correct, response)


def run_session(
    conn: sqlite3.Connection,
    book: sqlite3.Row,
    *,
    count: int = config.DEFAULT_SESSION_COUNT,
    mode: str = config.MODE_LEARN,
    goal: int | None = None,
    input_fn=robust_input,
    rng: random.Random | None = None,
) -> SessionResult:
    """跑一次完整学习会话，返回 SessionResult（进度实时落库）。"""
    rng = rng or random.Random()
    input_fn = safe_input(input_fn)
    today = db.today_str()

    if goal is not None:
        db.set_setting(conn, "daily_goal", str(goal))
        conn.commit()

    db.reevaluate_today_goal(conn, today, gamify.get_goal(conn))  # 目标改动自愈

    result = SessionResult(
        book_slug=book["slug"], book_name=book["name"], mode=mode, goal=gamify.get_goal(conn)
    )
    # 本批题型：按近期正确率自适应抽 2 种（ZPD——吃力偏识别题、游刃有余偏产出题）
    accuracy = stats.recent_accuracy(conn)
    chosen_types = quiz.sample_type_pair(quiz.adaptive_type_weights(accuracy), rng)
    result.types = chosen_types

    queue = compose_queue(conn, book["id"], today, count, mode, rng=rng)
    if not queue:
        display.print_no_content(mode)
        result.streak = gamify.calc_streak(conn, today)
        result.goal_done = gamify.words_done_today(conn, today)
        return result

    result.queued = len(queue)
    # 会话内打乱：复习词与新词混合出题，不按块状顺序
    rng.shuffle(queue)
    result.unit = gamify.current_unit(conn, book["id"])
    display.print_header(
        book_name=book["name"],
        unit=result.unit,
        streak=gamify.calc_streak(conn, today),
        xp_total=db.total_xp(conn),
        done=gamify.words_done_today(conn, today),
        goal=result.goal,
    )
    labels = "、".join(display.QTYPE_LABELS.get(t, t) for t in chosen_types)
    display.console.print(f"[dim]本批题型：{labels}[/]")

    all_words = _all_words(conn, book["id"])
    has_distractors = len(all_words) >= 4
    wrong_words: list[dict] = []

    try:
        for idx, (row, is_new) in enumerate(queue, start=1):
            target = dict(row)
            qtype = quiz.pick_qtype(
                is_new,
                has_distractors,
                has_example=bool(target.get("example")),
                allowed=chosen_types,
                rng=rng,
            )
            q = quiz.build_question(target, all_words, qtype, rng=rng)
            display.print_question(idx, len(queue), q)
            correct, response, hints_used = _ask(q, input_fn)

            # 提示感知评分：用过提示答对 → FSRS Hard（间隔比 Good 短）
            rating = (srs.HARD if hints_used else srs.GOOD) if correct else None
            _apply_answer(
                conn, target["id"], correct, q.qtype, response, today, rating=rating
            )
            xp = gamify.xp_for(q.qtype, correct)
            gamify.record_answer(conn, today, is_new=is_new, correct=correct, xp=xp)

            will_retry = not correct
            if will_retry:
                wrong_words.append(target)

            # 关卡完成判定（该词是关卡最后一个未学词时触发）
            unit = target["unit"]
            unit_done = False
            if gamify.unit_completed(conn, book["id"], unit):
                if gamify.award_unit_bonus(conn, today, book["id"], unit):
                    xp += config.XP_UNIT_BONUS
                    result.units_completed.append(unit)
                    unit_done = True

            # 每日目标首达奖励
            if gamify.check_goal(conn, today, result.goal):
                xp += config.XP_GOAL_BONUS
                result.goal_met_now = True

            conn.commit()
            result.answered += 1
            if correct:
                result.correct += 1
            if is_new:
                result.new_learned += 1
            else:
                result.reviews_done += 1
            result.xp += xp
            # 拼写答错的反馈已由订正流程给出（显示答案→重输→✓），不重复报错
            if correct or q.qtype != quiz.SPELLING:
                display.print_feedback(correct, xp, q, will_retry=will_retry)
            if unit_done:
                display.console.print(
                    f"[bold green]🏆 关卡 {unit} 完成！+{config.XP_UNIT_BONUS} XP[/]"
                )
    except QuitSession:
        result.quit_early = True

    # 错词重练：每词一次，强制拼写题
    if not result.quit_early and wrong_words:
        seen: set[int] = set()
        retry_list: list[dict] = []
        for w in wrong_words:
            if w["id"] not in seen:
                seen.add(w["id"])
                retry_list.append(w)
        for n, target in enumerate(retry_list, start=1):
            q = quiz.build_question(target, all_words, quiz.SPELLING, rng=rng)
            display.console.print(f"\n[bold magenta]订正 {n}/{len(retry_list)}[/]")
            display.print_question(result.answered + 1, result.answered + len(retry_list), q)
            try:
                correct, response, hints_used = _ask(q, input_fn)
            except QuitSession:
                result.quit_early = True
                break
            rating = (srs.HARD if hints_used else srs.GOOD) if correct else None
            _apply_answer(
                conn, target["id"], correct, q.qtype, response, today, rating=rating
            )
            xp = gamify.xp_for(q.qtype, correct)
            gamify.record_retry(conn, today, correct=correct, xp=xp)
            conn.commit()
            result.answered += 1
            result.retries += 1
            if correct:
                result.correct += 1
            result.xp += xp
            if correct or q.qtype != quiz.SPELLING:
                display.print_feedback(correct, xp, q, will_retry=False)

    result.goal_done = gamify.words_done_today(conn, today)
    result.streak = gamify.calc_streak(conn, today)
    result.unit = gamify.current_unit(conn, book["id"])
    display.print_summary(result)
    return result


def run_until_goal(
    conn: sqlite3.Connection,
    book: sqlite3.Row,
    *,
    mode: str = config.MODE_LEARN,
    input_fn=robust_input,
    rng: random.Random | None = None,
) -> SessionResult | None:
    """连续出题直到达成每日目标：达标 / 无题可出 / q 退出才停。

    - 每批最多 DEFAULT_SESSION_COUNT 题；未达标时下一批按剩余量出题
    - 已达标后再调用仍会加练一批（返回该批结果）
    返回最后一批的 SessionResult（无书结果为 None 由调用方处理）。
    """
    last: SessionResult | None = None
    while True:
        today = db.today_str()
        goal = gamify.get_goal(conn)
        done = gamify.words_done_today(conn, today)
        remaining = goal - done
        count = (
            min(config.DEFAULT_SESSION_COUNT, remaining)
            if remaining > 0
            else config.DEFAULT_SESSION_COUNT
        )
        last = run_session(
            conn, book, mode=mode, count=count, input_fn=input_fn, rng=rng
        )
        if last.quit_early:
            break  # 用户主动退出，不再继续
        done = gamify.words_done_today(conn, db.today_str())
        if done >= gamify.get_goal(conn):
            break  # 目标达成
        if last.queued == 0:
            break  # 没题可出（词书学完 / 无到期词 / 无错题）
        display.console.print(
            f"[dim]目标还差 {gamify.get_goal(conn) - done} 词，继续下一批…[/]"
        )
    return last
