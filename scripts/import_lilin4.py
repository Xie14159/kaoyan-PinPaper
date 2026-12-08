# -*- coding: utf-8 -*-
"""把《27 李林四套卷·数二》按题裁成题干图，并生成拼好卷 metadata（不含答案/解析）。

用法：
    python scripts/import_lilin4.py            # 正式写入
    python scripts/import_lilin4.py --dry-run  # 只统计，不落盘

规则：
- 题号起点用行级正则识别；终点是「该题之后第一个灰色答案框顶部 -5pt」；
- 跨页题按页分段，3 倍渲染后纵向拼接（段间白边自动裁掉）；
- 输出 static/figs/ll4_<套号>-x<题内序号>.png；
- metadata 写到 题库资料/真题数学二/metadata/ll4_<套号>.json；
- answer / solution / options 一律留空，stem 写占位文本（有图时界面与 PDF 都不显示 stem）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import fitz
from PIL import Image, ImageFilter

PDF = Path(r"C:\Users\Xie\Downloads\【解析】27考研李林四套卷数二做题本.pdf")
ROOT = Path(r"D:\考研备考\考研数学\pinhaojuan system\kaoyan-PinPaper")
FIG_DIR = ROOT / "static" / "figs"
META_DIR = ROOT / "题库资料" / "真题数学二" / "metadata"

BOOK = "李林四套卷"
ID_BASE = 6200
ZOOM = 3
CLIP_X0, CLIP_X1 = 40.0, 555.0
TOP, BOTTOM = 40.0, 802.0
STEM_PLACEHOLDER = "（题干见下图）"

CH = {
    "第一章 函数、极限、连续": "第一章 函数、极限、连续",
    "第二章 一元函数微分学及其应用": "第二章 一元函数微分学及其应用",
    "第三章 一元函数积分学及其应用": "第三章 一元函数积分学及其应用",
    "第四章 多元函数微分学及其应用": "第四章 多元函数微分学及其应用",
    "第五章 二重积分": "第五章 二重积分",
    "第六章 微分方程及其应用": "第六章 微分方程及其应用",
    "第七章 行列式": "第七章 行列式",
    "第八章 矩阵": "第八章 矩阵",
    "第九章 向量": "第九章 向量",
    "第十章 线性方程组": "第十章 线性方程组",
    "第十一章 相似矩阵": "第十一章 相似矩阵",
    "第十二章 二次型": "第十二章 二次型",
}


# 人工逐题核定（关键词分类器只作初稿，88 条全部过了一遍）
CHAPTERS = {
    1: [1, 1, 4, 1, 3, 4, 6, 8, 11, 9, 1, 2, 3, 3, 3, 7, 1, 6, 4, 5, 1, 12],
    2: [1, 1, 6, 2, 3, 5, 2, 10, 9, 10, 2, 3, 1, 6, 3, 11, 1, 6, 4, 5, 2, 10],
    3: [1, 1, 2, 3, 2, 1, 4, 10, 9, 11, 1, 2, 2, 6, 3, 8, 4, 1, 3, 5, 6, 12],
    4: [1, 2, 1, 1, 1, 2, 1, 10, 11, 8, 3, 2, 4, 3, 5, 8, 4, 5, 2, 5, 2, 11],
}
NAMES = {
    i: k
    for i, k in enumerate(
        [
            "第一章 函数、极限、连续",
            "第二章 一元函数微分学及其应用",
            "第三章 一元函数积分学及其应用",
            "第四章 多元函数微分学及其应用",
            "第五章 二重积分",
            "第六章 微分方程及其应用",
            "第七章 行列式",
            "第八章 矩阵",
            "第九章 向量",
            "第十章 线性方程组",
            "第十一章 相似矩阵",
            "第十二章 二次型",
        ],
        start=1,
    )
}


def set_of(page: fitz.Page) -> int | None:
    m = re.search(r"第([一二三四])套", page.get_text("text")[:200])
    return "一二三四".index(m.group(1)) + 1 if m else None


def gray_box_tops(page: fitz.Page) -> list[float]:
    tops = [
        d["rect"].y0
        for d in page.get_drawings()
        if d.get("fill")
        and abs(d["fill"][0] - 0.95) < 0.02
        and d["rect"].width > 300
        and d["rect"].height > 30
    ]
    return sorted(tops)


def box_bottoms(page: fitz.Page) -> list[float]:
    bottoms = [
        d["rect"].y1
        for d in page.get_drawings()
        if d.get("fill")
        and abs(d["fill"][0] - 0.95) < 0.02
        and d["rect"].width > 300
        and d["rect"].height > 30
    ]
    return sorted(bottoms)


def find_starts(doc: fitz.Document) -> list[dict]:
    out = []
    for pi in range(doc.page_count):
        page = doc[pi]
        s = set_of(page)
        for blk in page.get_text("dict")["blocks"]:
            if blk.get("type") != 0:
                continue
            for ln in blk["lines"]:
                txt = "".join(sp["text"] for sp in ln["spans"]).strip()
                m = re.match(r"^(\d{1,2})\s*[.．]\s*", txt)
                x0, y0 = ln["bbox"][0], ln["bbox"][1]
                if m and x0 < 70 and 40 < y0 < 805:
                    out.append({"set": s, "n": int(m.group(1)), "page": pi + 1, "y": y0})
    return out


def ink_top_px(doc: fitz.Document, page_no: int, y0: float, y1: float) -> int | None:
    """渲染一小段，返回第一行墨迹的像素位置（无墨迹返回 None）。"""
    pix = doc[page_no - 1].get_pixmap(
        matrix=fitz.Matrix(ZOOM, ZOOM), clip=fitz.Rect(CLIP_X0, y0, CLIP_X1, y1)
    )
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
    bbox = img.point(lambda p: 255 if p < 250 else 0).getbbox()
    return bbox[1] if bbox else None


def segments_for(st: dict, doc: fitz.Document) -> list[tuple[int, float, float]]:
    pi = st["page"] - 1
    page = doc[pi]
    qy = st["y"]
    # 先贴着题号行上方 8pt 起裁；若渲染出来墨迹贴着上边缘（说明分式/积分号
    # 这种矢量图形被切了），再逐步向上扩，直到墨迹上方留出白边为止。
    # 上界是上一答案框的底边，避免把上一题解析的跨页溢出文字带进来。
    floor = max([b for b in box_bottoms(page) if b < qy - 1], default=TOP - 3.5) + 3.5
    y = max(TOP, floor, qy - 8)
    page_no = pi + 1
    segs = []
    while True:
        tops = [t for t in gray_box_tops(doc[page_no - 1]) if t > y + 2]
        end = (tops[0] - 0.8) if tops else BOTTOM
        if page_no == pi + 1 and y > TOP + 0.5:
            floor_y = max(TOP, floor)
            for _ in range(12):
                top_px = ink_top_px(doc, page_no, y, end)
                if top_px is None or top_px / ZOOM >= 2 or y <= floor_y + 0.5:
                    break
                y = max(floor_y, y - 5)
        segs.append((page_no, y, end))
        if tops:
            break
        page_no += 1
        y = TOP
        if page_no > doc.page_count:
            break
    return segs


def render_segment(doc: fitz.Document, page_no: int, y0: float, y1: float) -> Image.Image:
    pix = doc[page_no - 1].get_pixmap(
        matrix=fitz.Matrix(ZOOM, ZOOM), clip=fitz.Rect(CLIP_X0, y0, CLIP_X1, y1)
    )
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    # 原卷全页压了「公众号：风中羽小易」浅灰水印（固定色 170），会跟着裁图进题库
    img = _erase_watermark(img)
    gray = img.convert("L")
    mask = gray.point(lambda p: 255 if p < 250 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return img
    top = max(0, bbox[1] - 10)
    bottom = min(img.height, bbox[3] + 10)
    return img.crop((0, top, img.width, bottom))


def _erase_watermark(img: Image.Image) -> Image.Image:
    """抹掉原卷压在正文上的「公众号：风中羽小易」浅灰水印。

    水印是半透明图片章，灰度 170 上下、笔画边缘到 250；正文黑字与紧贴它的
    抗锯齿像素都 <150。做法：把「浅灰」且「远离任何黑字 3pt」的像素刷白，
    这样水印成片消失，而字形边缘的灰阶（保证不毛刺）保留。
    """
    import numpy as np

    a = np.array(img.convert("L"))
    dark = Image.fromarray(np.where(a < 150, 255, 0).astype("uint8"))
    near_text = np.array(dark.filter(ImageFilter.MaxFilter(9))) > 0
    a[(a >= 175) & (~near_text)] = 255
    a[(a >= 166) & (a <= 174)] = 255
    return Image.fromarray(a).convert("RGB")


def stitch(parts: list[Image.Image]) -> Image.Image:
    gap = 14
    w = parts[0].width
    h = sum(p.height for p in parts) + gap * (len(parts) - 1)
    canvas = Image.new("RGB", (w, h), "white")
    y = 0
    for p in parts:
        canvas.paste(p, (0, y))
        y += p.height + gap
    return canvas


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not PDF.exists():
        print(f"源文件不存在：{PDF}")
        return 2

    doc = fitz.open(str(PDF))
    starts = find_starts(doc)
    by_set: dict[int, list[dict]] = {}
    for st in starts:
        if st["set"] is None:
            continue
        by_set.setdefault(st["set"], []).append(st)

    problems = []
    for s in (1, 2, 3, 4):
        ns = sorted(x["n"] for x in by_set.get(s, []))
        if ns != list(range(1, 23)):
            problems.append(f"第{s}套题号异常：{ns}")
    if problems:
        print("；".join(problems))
        return 3

    FIG_DIR.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    for s in (1, 2, 3, 4):
        items = []
        for st in sorted(by_set[s], key=lambda x: x["n"]):
            n = st["n"]
            if n <= 10:
                qtype, seq = "选择题", n
            elif n <= 16:
                qtype, seq = "填空题", n - 10
            else:
                qtype, seq = "解答题", n - 16
            qid = f"{ID_BASE + s}-{'选' if n <= 10 else '填' if n <= 16 else '解'}-{seq:02d}"
            img_name = f"ll4_{ID_BASE + s}-x{n:02d}.png"
            segs = segments_for(st, doc)
            if not args.dry_run:
                canvas = stitch([render_segment(doc, pg, a, b) for pg, a, b in segs])
                canvas.save(FIG_DIR / img_name, optimize=True)
                total_bytes += (FIG_DIR / img_name).stat().st_size
            items.append(
                {
                    "id": qid,
                    "book": BOOK,
                    "year": "",
                    "question_type": qtype,
                    "chapter": NAMES[CHAPTERS[s][n - 1]],
                    "difficulty": "综合题" if qtype == "解答题" else "基础题",
                    "tags": [],
                    "stem": STEM_PLACEHOLDER,
                    "options": [],
                    "answer": "",
                    "solution": "",
                    "stem_img": f"figs/{img_name}",
                    "core_knowledge": [],
                    "recommend_weight": 3,
                }
            )
        path = META_DIR / f"ll4_{ID_BASE + s}.json"
        if not args.dry_run:
            path.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        pages = sorted({pg for st in by_set[s] for pg, _, _ in segments_for(st, doc)})
        print(f"第{s}套：{len(items)} 题，页 {pages[0]}–{pages[-1]}，metadata -> {path.name}")

    print(f"合计 {sum(len(v) for v in by_set.values())} 题；图片总大小 {total_bytes/1024/1024:.2f} MB" if not args.dry_run else "dry-run 完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
