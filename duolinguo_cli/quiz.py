"""出题与判分：题型抽样、选择题干扰项、拼写判分（纯函数）。"""

from __future__ import annotations

import random
import re
import unicodedata
from dataclasses import dataclass

MCQ_EN2ZH = "mcq_en2zh"  # 看英文选中文
MCQ_ZH2EN = "mcq_zh2en"  # 看中文选英文
SPELLING = "spelling"  # 拼写
CLOZE = "cloze"  # 例句填空（句中挖空，选词）

# 题型权重：四类题均衡（各 25%）；例句填空仅在词有例句时参与，缺例句自动重分配
WEIGHTS = {MCQ_EN2ZH: 0.25, MCQ_ZH2EN: 0.25, SPELLING: 0.25, CLOZE: 0.25}

DISTRACTOR_COUNT = 3  # 选择题干扰项数量

# 难度分档：识别题（易）vs 产出题（难），自适应配比用
EASY_TYPES = (MCQ_EN2ZH, MCQ_ZH2EN)
HARD_TYPES = (CLOZE, SPELLING)


def adaptive_type_weights(accuracy: float | None) -> dict[str, float]:
    """按近期正确率调题型权重（ZPD 自适应，样本不足时返回均衡权重）。

    - accuracy < 0.6（吃力）：偏识别题（英译中/中译英），少出拼写/填空
    - accuracy > 0.85（游刃有余）：偏产出题，推推进阶
    - accuracy 为 None（样本少）→ 均衡
    """
    weights = dict(WEIGHTS)
    if accuracy is None:
        return weights
    if accuracy < 0.6:
        boost = min(1.0, (0.6 - accuracy) * 2.0)
        for t in HARD_TYPES:
            weights[t] *= 1 - 0.6 * boost
        for t in EASY_TYPES:
            weights[t] *= 1 + 0.6 * boost
    elif accuracy > 0.85:
        boost = min(1.0, (accuracy - 0.85) * 5.0)
        for t in EASY_TYPES:
            weights[t] *= 1 - 0.5 * boost
        for t in HARD_TYPES:
            weights[t] *= 1 + 0.5 * boost
    return weights


def sample_type_pair(
    weights: dict[str, float], rng: random.Random | None = None
) -> list[str]:
    """按权重无放回抽 2 种题型（本批出题类型）。"""
    rng = rng or random
    types = list(weights)
    first = rng.choices(types, weights=[weights[t] for t in types], k=1)[0]
    rest = [t for t in types if t != first]
    second = rng.choices(rest, weights=[weights[t] for t in rest], k=1)[0]
    return [first, second]


@dataclass
class Question:
    """一道题的完整描述。"""

    qtype: str
    word: dict  # 目标词条 {id, word, phonetic, meaning, example, unit}
    prompt: str  # 题干
    answer: str  # 正确答案文本
    options: list[str] | None = None  # 选项（选择题）
    answer_index: int | None = None  # 正确选项下标（选择题）
    hint: str = ""  # 目标词音标（提示阶梯用）


def pick_qtype(
    is_new: bool,
    has_distractors: bool,
    has_example: bool = False,
    allowed: list[str] | None = None,
    rng: random.Random | None = None,
) -> str:
    """按权重抽题型（四类均衡；allowed 限定本批允许的题型子集）。

    词书太小（凑不齐干扰项）降级拼写；无例句不抽填空、权重自动重分配。
    """
    if not has_distractors:
        return SPELLING
    rng = rng or random
    weights = {
        t: w for t, w in WEIGHTS.items() if allowed is None or t in allowed
    }
    if not has_example:
        weights.pop(CLOZE, None)
    types = list(weights)
    return rng.choices(types, weights=[weights[t] for t in types], k=1)[0]


def pick_distractors(
    target: dict,
    candidates: list[dict],
    n: int = DISTRACTOR_COUNT,
    rng: random.Random | None = None,
) -> list[dict]:
    """从同词书选 n 个干扰项：排除自身与同释义项，优先同单元（关卡邻近）。"""
    rng = rng or random
    others = [c for c in candidates if c["id"] != target["id"]]
    distinct = [c for c in others if c["meaning"] != target["meaning"]]
    same_unit = [c for c in distinct if c["unit"] == target["unit"]]
    rest = [c for c in distinct if c["unit"] != target["unit"]]
    rng.shuffle(same_unit)
    rng.shuffle(rest)
    return (same_unit + rest)[:n]


def make_cloze_prompt(example: str, word: str) -> str | None:
    """填空题题面：挖空后的**纯英文**部分（翻译留给提示阶梯）。

    挖空落在中文部分（罕见）或句中无该词 → None（调用方降级）。
    """
    blanked = make_cloze(example, word)
    if not blanked:
        return None
    en = re.split(r"\s{2,}", blanked, maxsplit=1)[0].strip()
    if "______" not in en:
        return None
    return en


def example_lines(example: str) -> list[str]:
    """例句字段按行拆分（首行=主例句，其余=另例）。"""
    return [ln.strip() for ln in (example or "").split("\n") if ln.strip()]


def make_cloze(example: str, word: str) -> str | None:
    """把例句中的目标词挖空；句中无该词（屈折变化等）返回 None。

    多行例句时取第一句含目标词的行。
    """
    if not example or not word:
        return None
    lines = example_lines(example)
    pattern = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
    target_line = next((ln for ln in lines if pattern.search(ln)), None)
    if target_line is None:
        return None
    return pattern.sub("______", target_line, count=1)


def _blanked_examples(others: list[str], word: str) -> str:
    """另例提示：非英译中题型必须把目标词挖空（防答案泄露）。

    仅采用能挖出空的句子（屈折变化等挖不出的直接跳过）。
    """
    pattern = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
    blanked = [pattern.sub("______", ln, count=1) for ln in others if pattern.search(ln)]
    return "\n".join(f"另例：{b}" for b in blanked)


def hint_ladder(q: Question) -> list[str]:
    """渐进提示阶梯（按题型）：第 n 次按 ? 给第 n 级，用尽为止。

    - 英译中：①英文例句 → ②句子翻译 → ③其他例句（原句）→ ④首字母+长度
    - 中译英：①挖空句 → ②全部意思 → ③其他例句（挖空）→ ④音标 → ⑤首字母
      （音标约等于直接给出单词，放到最后两级，让上下文提示先起作用）
    - 拼写：①音标 → ②挖空句 → ③其他例句（挖空）→ ④首字母
    - 例句填空：①句子翻译 → ②释义 → ③音标 → ④其他例句（挖空）→ ⑤首字母
    缺例句/音标/另例时自动跳过；除英译中外任何一级都不含完整答案词。
    """
    w = q.word
    word = w["word"]
    phon = w.get("phonetic") or q.hint or ""
    example = w.get("example") or ""
    meaning = w.get("meaning", "")
    form = f"首字母 {word[0]}，共 {len(word)} 个字母：{word[0]}_{'_' * (len(word) - 1)}"

    lines = example_lines(example)
    primary = lines[0] if lines else ""
    others = lines[1:]
    parts = re.split(r"\s{2,}", primary, maxsplit=1) if primary else []
    sent_en = parts[0].strip() if parts else ""
    sent_zh = parts[1].strip() if len(parts) > 1 else ""
    blanked = make_cloze(example, word) or ""

    if q.qtype == MCQ_EN2ZH:
        # 题干本身含答案词（选的是中文释义），另例可给原句作语境
        more = "\n".join(f"另例：{ln}" for ln in others)
        ladder = []
        if sent_en:
            ladder.append(sent_en)
        if sent_zh:
            ladder.append(f"句子翻译：{sent_zh}")
        if more:
            ladder.append(more)
        # 多义词给「全部意思」（单义词=答案本身，给了就白送，跳过）
        if meaning and meaning != q.answer:
            ladder.append(f"全部意思：{meaning}")
        ladder.append(form)
        return ladder

    # 以下题型答案为单词 → 另例必须挖空
    more = _blanked_examples(others, word)
    if q.qtype == MCQ_ZH2EN:
        # 中译英是四选一识别题：音标≈直接出答案，放到倒数第二级
        ladder = []
        if blanked:
            ladder.append(blanked)
        if meaning:
            ladder.append(f"全部意思：{meaning}")
        if more:
            ladder.append(more)
        if phon:
            ladder.append(f"音标 {phon}")
        ladder.append(form)
        return ladder
    if q.qtype == SPELLING:
        ladder = []
        if phon:
            ladder.append(f"音标 {phon}")
        if blanked:
            ladder.append(blanked)
        if more:
            ladder.append(more)
        ladder.append(form)
        return ladder
    # CLOZE：题面纯英文 → 首级翻译，其后释义/音标/挖空另例/词形
    ladder = []
    if sent_zh:
        ladder.append(f"句子翻译：{sent_zh}")
    if meaning:
        ladder.append(f"释义：{meaning}")
    if phon:
        ladder.append(f"音标 {phon}")
    if more:
        ladder.append(more)
    ladder.append(form)
    return ladder


# 词性边界（零宽切分，兼容 "容忍a." 这类无空格粘连；a.=形容词老词性）
# (?<![A-Za-z]) 防止切进 "adv." 内部（否则 v. 被误认、留下 "ad" 残片）
_POS_SPLIT = re.compile(
    r"(?<![A-Za-z])(?=(?:adv|adj|abbr|prep|conj|pron|num|int|aux|art|vt|vi|ad|n|v|a)\.)"
)
# 纯词性段（"vi." / "vt. vi."）或裸词性字母残片（"ad"）
_POS_ONLY = re.compile(r"^(?:[a-z]{1,4}\.?\s*)+$")


def senses_of(meaning: str) -> list[str]:
    """把合并释义拆成义项列表。

    分层策略（全库 5.7 万词审计后的结构）：
    ① 按词性边界分段（「vt.… a.… vi.」各成段，含无空格粘连）
    ② 段内按编号「1. 2.」切；单编号义项保留已去编号的结果（不回退原文）
    ③ 段内再按分号、「||」短语边界细切
    ④ 丢弃纯词性残片（如孤零零的 "vi."）
    """
    if not meaning:
        return []
    out: list[str] = []
    for section in _POS_SPLIT.split(meaning):
        section = section.strip()
        if not section:
            continue
        parts = [p.strip() for p in re.split(r"\s*\d+\.\s*", section) if p.strip()]
        # 孤立词性前缀（"n." / "vt."）并入其后第一段
        if len(parts) >= 2 and re.fullmatch(r"[a-zA-Z]{1,4}\.?", parts[0]):
            parts[1] = f"{parts[0]} {parts[1]}"
            parts = parts[1:]
        # 编号没切出变化（本无编号）→ 退分号
        if not parts or (len(parts) == 1 and parts[0] == section):
            parts = [p.strip() for p in re.split(r"[;；]", section) if len(p.strip()) >= 2] or [
                section
            ]
        finer: list[str] = []
        for p in parts:
            finer.extend(
                seg.strip() for seg in re.split(r"\s*\|\|\s*", p) if seg.strip()
            )
        for seg in finer:
            if _POS_ONLY.fullmatch(seg):
                continue  # 丢弃 "vi." 之类纯词性残片
            out.append(seg)
    if not out:
        return [meaning]
    return out


def _pick_sense(meaning: str, rng: random.Random) -> str:
    """随机取一个义项（单词义时即整串）。"""
    senses = senses_of(meaning)
    return rng.choice(senses) if len(senses) > 1 else senses[0]


def build_question(
    target: dict,
    candidates: list[dict],
    qtype: str,
    rng: random.Random | None = None,
) -> Question:
    """构造一道题。例句填空造不出/干扰项不足 3 个时自动降级。"""
    rng = rng or random
    word_text = target["word"]
    phonetic = target.get("phonetic", "")
    meaning = target["meaning"]
    example = target.get("example", "")

    if qtype == CLOZE:
        blanked = make_cloze_prompt(example, word_text)
        if blanked:
            distractors = pick_distractors(target, candidates, rng=rng)
            if len(distractors) >= DISTRACTOR_COUNT:
                options = [d["word"] for d in distractors] + [word_text]
                rng.shuffle(options)
                return Question(
                    qtype=CLOZE,
                    word=dict(target),
                    prompt=blanked,
                    answer=word_text,
                    options=options,
                    answer_index=options.index(word_text),
                    hint=phonetic,
                )
        qtype = MCQ_EN2ZH  # 造不出填空 → 降级英译中（再判断干扰项）

    if qtype in (MCQ_EN2ZH, MCQ_ZH2EN):
        distractors = pick_distractors(target, candidates, rng=rng)
        if len(distractors) >= DISTRACTOR_COUNT:
            if qtype == MCQ_EN2ZH:
                # 正确项=完整释义（一次性给出该词所有意思），干扰项同样为各词全义
                prompt = f"{word_text}  {phonetic}".strip()
                answer = meaning
                options = [d["meaning"] for d in distractors] + [meaning]
            else:
                # 题干用单个义项；若义项里含目标词（如短语 "admit of"）则挖空防泄题
                sense = _pick_sense(meaning, rng)
                prompt = re.sub(
                    rf"\b{re.escape(word_text)}\b", "______", sense, flags=re.IGNORECASE
                )
                answer = word_text
                options = [d["word"] for d in distractors] + [word_text]
            rng.shuffle(options)
            return Question(
                qtype=qtype,
                word=dict(target),
                prompt=prompt,
                answer=answer,
                options=options,
                answer_index=options.index(answer),
                hint=phonetic,
            )
        qtype = SPELLING  # 凑不齐干扰项，降级

    return Question(
        qtype=SPELLING,
        word=dict(target),
        prompt=meaning,
        answer=word_text,
        options=None,
        answer_index=None,
        hint=phonetic,
    )


def normalize(text: str) -> str:
    """判分/输入归一化：全角→半角（NFKC，兼容中文输入法）、转小写、去全部空白。

    连字符/撇号保持敏感（well-known ≠ wellknown）。
    """
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).lower())


def grade_spelling(user_input: str, answer: str) -> bool:
    """拼写判分：忽略大小写、全半角与空白；空输入视为放弃（判错）。"""
    if not user_input.strip():
        return False
    return normalize(user_input) == normalize(answer)
