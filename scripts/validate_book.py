import json, glob, sys
from pathlib import Path
from core.models import MATH_2_CHAPTERS, MATH_1_CHAPTERS, MATH_3_CHAPTERS

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("题库资料")
ONLY_BOOK = sys.argv[2] if len(sys.argv) > 2 else ""
CH = set(MATH_2_CHAPTERS)          # 换科目时改这里
TYPES = {"选择题", "填空题", "解答题"}
DIFFS = {"基础题", "综合题", "拓展题"}
seen, problems = {}, []

for f in glob.glob(str(ROOT / "**" / "metadata" / "*.json"), recursive=True):
    if Path(f).name.startswith("_"):
        continue
    # utf-8-sig：题库里有几份历史文件带 BOM；考点索引不是题目，按 book 字段过滤
    data = json.loads(Path(f).read_text(encoding="utf-8-sig"))
    if not isinstance(data, list):
        problems.append(f"{f}: 顶层不是数组"); continue
    data = [it for it in data if isinstance(it, dict) and it.get("book")]
    if ONLY_BOOK:
        data = [it for it in data if it.get("book") == ONLY_BOOK]
    if not data:
        continue
    for it in data:
        qid = it.get("id", "")
        if qid in seen:
            problems.append(f"重复 id: {qid} ({f})")
        seen[qid] = f
        for k in ("id", "book", "stem", "question_type", "chapter", "difficulty"):
            if not it.get(k):
                problems.append(f"{qid}: 缺字段 {k}")
        if it.get("chapter") not in CH:
            problems.append(f"{qid}: 章名不在表内 -> {it.get('chapter')}")
        if it.get("question_type") not in TYPES:
            problems.append(f"{qid}: 题型非法 -> {it.get('question_type')}")
        if it.get("difficulty") not in DIFFS:
            problems.append(f"{qid}: 难度非法 -> {it.get('difficulty')}")
        img = it.get("stem_img")
        if img and not (Path("static") / img).exists():
            problems.append(f"{qid}: 题图不存在 -> static/{img}")

print(f"题数 {len(seen)}，问题 {len(problems)}")
print("\n".join(problems[:50]) if problems else "全部通过")
sys.exit(1 if problems else 0)
