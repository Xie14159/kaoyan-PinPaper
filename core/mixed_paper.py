# -*- coding: utf-8 -*-
"""「模拟选填 + 真题大题」全真模考的选题辅助。

设计（经 DS/Claude 评审收敛）：
- 不新建第二套组卷引擎：10 选择 + 6 填空仍由 PaperEngine 的标准槽位产出，
  只通过 EngineRequest.pool_by_type 把「解答题」的来源换成真题池。
- 真题大题在这里「预选」成恰好 6 道（数二 5 高数 + 1 线代；数一/三 4+1+1），
  再做跨年份去重、真题错题优先、证明题限 1 道，最后交给引擎按槽位消费。
- 选填排除扫描版整题裁图（stem_img），因为裁图里印着原卷题号，
  混排后会与卷面 1~22 的连续编号冲突。
"""
from __future__ import annotations

import json
import random
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from core.models import (
    ChapterCategory,
    PaperMode,
    QuestionItem,
    QuestionType,
    SubjectType,
)
from core.paper_engine import get_standard_slots
from core.question_utils import is_proof_question

# 「必须依赖外部插图」的强特征：仅这些词意味着卷面另有一张图。
# 不含「图形/曲线/区域」——它们是数学对象，题干通常已把方程给全，不是缺图。
FIG_REF_RE = re.compile(r"如图|图中|图示|图所示|右图|左图|下图|上图")
# 题库在图片文件缺失时会写入「(图见原书)」，这类题同样不能进打印卷。
MISSING_MARK_RE = re.compile(r"图?见原书")

_MIX_SEEN_PATH = Path(__file__).resolve().parent.parent / "user_data" / "mixed_seen.json"


# --------------------------------------------------------------------------
# 缺图审计
# --------------------------------------------------------------------------
def needs_figure(q: QuestionItem) -> bool:
    """题干引用了外部插图，但题库没有对应图片。"""
    if q.stem_img or q.stem_img_path or getattr(q, "stem_figure", "") or getattr(q, "stem_figure_path", ""):
        return False
    stem = q.stem or ""
    return bool(FIG_REF_RE.search(stem) or MISSING_MARK_RE.search(stem))


def audit_missing_figures(questions: Iterable[QuestionItem]) -> list[dict]:
    """返回缺图清单（供自检/界面提示）。只统计真题，模拟卷另有 stem_img 机制。"""
    rows: list[dict] = []
    for q in questions:
        if not getattr(q, "year", ""):
            continue
        if needs_figure(q):
            rows.append({
                "id": q.id,
                "year": q.year,
                "type": q.question_type.value,
                "chapter": q.chapter,
            })
    return rows


# --------------------------------------------------------------------------
# 分池
# --------------------------------------------------------------------------
def build_sim_pool(
    all_questions: Sequence[QuestionItem],
    seen_ids: Iterable[str] = (),
    min_keep: int = 200,
    allowed_chapters: dict[str, set[str]] | None = None,
) -> list[QuestionItem]:
    """选填池：非真题 + 纯文字题 + 无「图见原书」占位。

    allowed_chapters: {题型: 允许的章节名集合}，用真题章节分布口径过滤。
    880 的章节名与分布文件完全一致；张宇1000题用的是另一套编号/命名，
    混进来会让"按真题考频加权"失效（权重全部落到默认 1.0），故默认按此过滤。

    seen_ids 里的题优先剔除；剔完仍充足才真正丢弃，否则软回退（模考不能开天窗）。
    """
    base = [
        q for q in all_questions
        if not getattr(q, "year", "")
        and not getattr(q, "stem_img", "")
        and not getattr(q, "stem_img_path", "")
        and q.question_type in (QuestionType.CHOICE, QuestionType.FILL_BLANK)
        and not MISSING_MARK_RE.search(q.stem or "")
        and (
            allowed_chapters is None
            or q.chapter in allowed_chapters.get(q.question_type.value, set())
        )
    ]
    seen = set(seen_ids)
    fresh = [q for q in base if q.id not in seen]
    return fresh if len(fresh) >= min_keep else base


def build_real_pool(
    all_questions: Sequence[QuestionItem],
    years: Iterable[int],
    include_ids: Iterable[str] = (),
    skip_missing_figure: bool = True,
) -> list[QuestionItem]:
    """真题大题池：指定年份内的解答题；include_ids 内的题不受年份限制（真题错题）。"""
    years_set = {int(y) for y in years}
    inc = set(include_ids)
    out: list[QuestionItem] = []
    for q in all_questions:
        y = getattr(q, "year", "")
        if not y or q.question_type != QuestionType.SOLUTION:
            continue
        try:
            yv = int(y)
        except (TypeError, ValueError):
            continue
        if yv not in years_set and q.id not in inc:
            continue
        if skip_missing_figure and needs_figure(q):
            continue
        out.append(q)
    return out


def solution_quota(
    subject: SubjectType,
    enabled_categories: set[ChapterCategory] | None = None,
) -> dict[ChapterCategory, int]:
    """解答题学科配额直接复用标准槽位，避免另写一套（数二 5+1，数一/三 4+1+1）。"""
    slots = get_standard_slots(subject, PaperMode.FULL_10_6_6, enabled_categories)
    return dict(Counter(s.category for s in slots if s.question_type == QuestionType.SOLUTION))


# --------------------------------------------------------------------------
# 真题大题预选
# --------------------------------------------------------------------------
@dataclass(slots=True)
class RealPick:
    questions: list[QuestionItem]
    wrong_used: int = 0
    years: list[str] = None  # type: ignore[assignment]


def pick_real_solutions(
    pool: Sequence[QuestionItem],
    quota: dict[ChapterCategory, int],
    wrong_pool: Sequence[QuestionItem] = (),
    seen_ids: Iterable[str] = (),
    chapter_weights: dict[str, float] | None = None,
    proof_ids: Iterable[str] = (),
    rng: random.Random | None = None,
    max_wrong: int = 2,
    max_proof: int = 1,
) -> RealPick:
    """按学科配额预选真题大题：错题优先 + 跨年份 + 证明题限流。

    年份分散是硬约束：优先从未用年份里抽，抽不到才放宽（年份池 < 6 时）。
    """
    rng = rng or random.Random()
    by_id = {q.id: q for q in pool}
    seen = set(seen_ids)
    ch_w = chapter_weights or {}
    proofs = set(proof_ids)

    chosen: list[QuestionItem] = []
    chosen_ids: set[str] = set()
    used_years: set[str] = set()
    chapter_use: Counter[str] = Counter()
    proof_n = 0

    def _take(q: QuestionItem) -> None:
        nonlocal proof_n
        chosen.append(q)
        chosen_ids.add(q.id)
        used_years.add(str(q.year))
        chapter_use[q.chapter] += 1
        if is_proof_question(q) or q.id in proofs:
            proof_n += 1

    def _room(cat: ChapterCategory) -> int:
        used = sum(1 for q in chosen if q.category == cat)
        return max(0, int(quota.get(cat, 0)) - used)

    # 1) 真题错题优先（可能是 2010-2020 的老卷，不受年份范围限制）
    #    错题池按题库顺序排，直接取前 N 道会年年都是同两道老题；
    #    这里先打乱再按"近年优先 + 随机抖动"排序，并尽量让错题落在不同年份。
    wrong_used = 0
    wrong_cands = [
        q for q in wrong_pool
        if q.id in by_id and q.id not in chosen_ids and _room(q.category) > 0
        and not (
            (is_proof_question(q) or q.id in proofs) and proof_n >= max_proof
        )
    ]
    # 上一卷用过的错题先让位，够数就完全不重复；不够再放回来
    _fresh_wrong = [q for q in wrong_cands if q.id not in seen]
    if len(_fresh_wrong) >= max_wrong:
        wrong_cands = _fresh_wrong
    rng.shuffle(wrong_cands)
    wrong_cands.sort(key=lambda q: -(int(q.year) if str(q.year).isdigit() else 0) + rng.random() * 5.0)
    for q in wrong_cands:
        if wrong_used >= max_wrong:
            break
        if q.id in chosen_ids:
            continue
        if _room(q.category) <= 0:
            continue
        # 还有别的年份可选时，别把两道错题塞进同一年
        if str(q.year) in used_years and any(
            str(o.year) not in used_years for o in wrong_cands if o.id not in chosen_ids
        ):
            continue
        _take(by_id[q.id])
        wrong_used += 1

    # 2) 按稀缺度补：概率(每年1道) → 线代(每年1道) → 高数
    order = [ChapterCategory.PROBABILITY, ChapterCategory.LINEAR_ALGEBRA, ChapterCategory.ADVANCED_MATH]
    for cat in order:
        need = _room(cat)
        while need > 0:
            cands = [
                q for q in pool
                if q.category == cat and q.id not in chosen_ids
            ]
            if not cands:
                break
            fresh = [q for q in cands if str(q.year) not in used_years]
            src = fresh if fresh else cands
            weights: list[float] = []
            for q in src:
                w = float(ch_w.get(q.chapter, 1.0))
                if str(q.year) in used_years:
                    w *= 0.35
                if q.id in seen:
                    w *= 0.30
                w /= 1.0 + 1.5 * chapter_use[q.chapter]
                if (is_proof_question(q) or q.id in proofs) and proof_n >= max_proof:
                    w *= 0.02
                weights.append(max(w, 1e-6))
            q = rng.choices(src, weights=weights, k=1)[0]
            _take(q)
            need -= 1

    return RealPick(
        questions=chosen,
        wrong_used=wrong_used,
        years=[str(q.year) for q in chosen],
    )


# --------------------------------------------------------------------------
# 跨卷去重（独立文件，不污染常规 historical_seen）
# --------------------------------------------------------------------------
def load_mixed_seen(subject: str) -> set[str]:
    try:
        data = json.loads(_MIX_SEEN_PATH.read_text(encoding="utf-8"))
    except Exception:
        return set()
    return set(data.get(subject) or [])


def save_mixed_seen(subject: str, ids: Iterable[str], keep_last: int = 120) -> None:
    """只保留最近若干条，避免文件无限增长；旧的允许自然重复。"""
    try:
        data = json.loads(_MIX_SEEN_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    merged = list(data.get(subject) or [])
    for i in ids:
        if i not in merged:
            merged.append(i)
    data[subject] = merged[-keep_last:]
    try:
        _MIX_SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MIX_SEEN_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_MIX_SEEN_PATH)
    except OSError:
        pass
