"""
考研数学《880》智能拼好卷 & 错题标练系统
核心逻辑：先标记错题 -> 默认以错题本题源组卷重练 (亦可随时切换全书模考)
"""
from __future__ import annotations

import base64
import binascii
import datetime
import functools
import hashlib
import html
import io
import json
import os
import random
import re
import sys
import threading
import time
import uuid
from pathlib import Path

import streamlit as st

from core.bank_loader import BankLoader, parse_qid_tuple, parse_chapter_number
from core.models import (
    ChapterCategory,
    DifficultyLevel,
    PaperBundle,
    PaperItem,
    PaperMode,
    QuestionItem,
    QuestionType,
    SubjectType,
    MATH_1_CHAPTERS,
    MATH_2_CHAPTERS,
    MATH_3_CHAPTERS,
)
from core.paper_engine import EngineRequest, PaperEngine
from core.pdf_service import PDFEdition, PDFService
from core.services import get_pdf_service
from core.ai_tutor import AITutor
from core.ai_health import probe_key
from core.ai_solutions import ensure_solutions, needs_solution, get_ai_solution, stem_fingerprint
from core.state_manager import StateManager

# 日志基础设施：pythonw 后台运行无 stdout/stderr，统一写 logs/app.log（错误可见性）
import logging
_LOG_DIR = Path(__file__).resolve().parent / "logs"
if not logging.getLogger().handlers:
    try:
        _LOG_DIR.mkdir(exist_ok=True)
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=[logging.FileHandler(_LOG_DIR / "app.log", encoding="utf-8")],
        )
    except Exception:
        pass

logger = logging.getLogger("pinpaper.app")

# 题干图片 base64 解码缓存：同一 data 串只解一次（fragment 局部 rerun 时全部剩余题目
# 都会重新渲染，带图题每次都要 b64decode，缓存后从毫秒级降到微秒级）
@functools.lru_cache(maxsize=256)
def _b64decode_cached(data: str) -> bytes:
    return base64.b64decode(data)


# 题干里内联的 <img src="data:...base64,..."> 标签(loader 生成)
_INLINE_IMG_RE = re.compile(
    r'<img\s+src="data:(?P<mime>[^;]+);base64,(?P<data>[^"]+)"[^>]*>', re.S
)


# =========================================================================
# API 健康探测：后台线程 + fragment 轮询（探测绝不阻塞主脚本 rerun）
# 这是"点标错/做题后页面一直转圈"的主要修复：探测走网络、单次最多超时 8s，
# 若在主脚本同步等待，任何交互（含 on_click 回调触发的 rerun）都会卡住。
# key/base/model 变化时自动重探（避免换了 Key 仍显示旧结果）。
# =========================================================================
_bg_health: dict = {}          # _skey -> {"fp": str, "res": HealthResult|None}
_bg_health_probing: set = set()
_bg_health_lock = threading.Lock()


def _health_fp(k: str, b: str, m: str) -> str:
    _kh = hashlib.sha256((k or "").encode("utf-8")).hexdigest()[:12]
    return f"{_kh}|{b}|{m}"


def _bg_probe_worker(skey: str, api_key: str, base_url: str, model: str, force: bool = False) -> None:
    try:
        try:
            _res = probe_key(api_key, base_url, model, force=force)
        except Exception:
            _res = None
        with _bg_health_lock:
            _bg_health[skey] = {"fp": _health_fp(api_key, base_url, model), "res": _res}
    finally:
        # 无论异常类型（含 BaseException）都必须清理探测标记，否则该 skey 永久停摆
        with _bg_health_lock:
            _bg_health_probing.discard(skey)


def _start_bg_probe(skey: str, api_key: str, base_url: str, model: str, force: bool = False) -> None:
    with _bg_health_lock:
        if skey in _bg_health_probing:
            return
        _bg_health_probing.add(skey)
    threading.Thread(
        target=_bg_probe_worker, args=(skey, api_key, base_url, model, force), daemon=True
    ).start()


@st.fragment(run_every=30.0)
def render_health_panel(_targets) -> None:
    """API 状态面板：轮询后台探测结果，探测完成自动刷新；重检走后台不阻塞。"""
    for _label, _k, _b, _m in _targets:
        _skey = f"_health_{_label}"
        _cur_fp = _health_fp(_k, _b, _m)
        _ent = _bg_health.get(_skey)
        # 必须校验 fp：换 key 后、新探测未返回前，旧结果不得显示（防止"假绿"）
        _res = _ent.get("res") if (_ent and _ent.get("fp") == _cur_fp) else None
        _c1, _c2 = st.columns([4, 1])
        with _c1:
            if _res is None:
                st.caption(f"🔍 {_label}：检测中…")
            elif _res.ok:
                st.success(f"✅ {_label} 可用（{_res.latency_ms}ms）")
            elif _res.status == "auth":
                st.error(f"❌ {_label} 鉴权失败：{_res.detail}")
            elif _res.status == "model":
                st.error(f"❌ {_label} 模型无效：{_res.detail}")
            elif _res.status == "rate":
                st.warning(f"⚠️ {_label} 限流：{_res.detail}")
            else:
                st.warning(f"⚠️ {_label} 异常：{_res.detail}")
        with _c2:
            if st.button("重检", key=f"{_skey}_btn", help="强制重新探测该 Key"):
                with _bg_health_lock:
                    _bg_health.pop(_skey, None)
                _start_bg_probe(_skey, _k, _b, _m, force=True)
                st.rerun(scope="fragment")


def render_question_stem(q) -> None:
    """渲染题干:有原卷裁图(stem_img)时优先出图,否则退回文字题干。

    贾基85套卷是扫描版 PDF,正文里的分数/上下标/根号在文本层被拆成独立定位
    字形,转文本必然走形;故导入时逐题裁出原卷图片,保证与纸卷一致。
    """
    img = getattr(q, "stem_img", "")
    if img:
        # 走静态文件 URL:浏览器自己缓存,不再让 Streamlit 每帧把图片解码+编码后
        # 通过 websocket 重发(22 题一次 rerun 曾要 268ms+ 且随题量线性增长)。
        st.markdown(
            f'<img src="{img}" loading="lazy" decoding="async"'
            ' style="width:100%;height:auto;display:block;margin:2px 0 6px;">',
            unsafe_allow_html=True,
        )
        return
    render_stem(q.stem)
    # 文字题干 + 局部插图（曲线/几何示意图）：不替换题干，也不影响选项渲染
    fig = getattr(q, "stem_figure", "")
    if fig:
        st.markdown(
            '<div style="text-align:center;margin:4px 0 8px;">'
            f'<img src="{fig}" loading="lazy" decoding="async" onerror="this.remove()"'
            ' style="max-width:62%;max-height:330px;height:auto;"></div>',
            unsafe_allow_html=True,
        )


def render_stem(text: str) -> None:
    """渲染题干:文字段走 st.markdown,内联 base64 图片走 st.image。

    Streamlit 的 markdown 消毒器会剥掉 <img src> 里的 data: URI(显示成裂图),
    故把题干按 <img> 切开,图片用原生 st.image 解码渲染,文字段仍走 markdown
    (unsafe_allow_html 供公式/管道表格)。PDF 路径不经过这里,仍用内联 HTML。
    """
    if not text:
        return
    pos = 0
    for m in _INLINE_IMG_RE.finditer(text):
        pre = text[pos:m.start()]
        if pre.strip():
            st.markdown(pre, unsafe_allow_html=True)
        try:
            st.image(_b64decode_cached(m.group("data")))
        except (binascii.Error, ValueError):
            st.caption("（图片加载失败）")
        pos = m.end()
    rest = text[pos:]
    if rest.strip() or pos == 0:
        st.markdown(rest, unsafe_allow_html=True)


# ---- 880 解析分册页码指引 ----
# 《27版李林880 数二 解析分册》是扫描图片 PDF（354 页、0 文字层），既不能抽文本也不能
# 逐题对齐；但目录给出了「章 → 基础/综合/拓展题」的起始页，故退一步只做页码指引：
# 告诉用户"这题的答案在第 X 页、本节第 N 题、标号 (N)"，让他翻纸质/PDF 就能对上。
_ANS880_INDEX_FILE = Path(__file__).resolve().parent / "题库资料" / "880数学二"
_ANS880_VERIFIED_FILE = Path(__file__).resolve().parent / "user_data" / "verified_answers_880.json"


@functools.lru_cache(maxsize=1)
def _ans880_index() -> dict:
    try:
        return json.loads((_ANS880_INDEX_FILE / "page_index.json").read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


@functools.lru_cache(maxsize=1)
def _ans880_verified() -> dict:
    try:
        return json.loads(_ANS880_VERIFIED_FILE.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def ans880_page_hint(q, with_answer: bool = True) -> str:
    """880 题：返回解析册页码指引；非 880 书或索引缺失时返回空串。

    优先用 OCR 回溯出来的逐题精确页（page_index.json 的 pages 字段，键为题目 id）；
    没有该题的记录时回退到"本节起始页"，仍能让人翻到附近。
    答案字母优先取人工校对值（verified_answers_880.json），其次 OCR 值。
    """
    if getattr(q, "book", "") != "880":
        return ""
    idx = _ans880_index()
    secs = idx.get("sections") or {}
    pages = idx.get("pages") or {}
    offset = int(idx.get("offset", 2) or 2)
    qid = str(getattr(q, "id", ""))
    parts = qid.split("-")
    if len(parts) != 4:
        return ""
    ch, sec, _typ, num = parts
    try:
        n = int(num)
    except ValueError:
        return ""
    # 答案字母：校对值优先，OCR 兜底
    verified = _ans880_verified()
    letter = verified.get(qid) or (idx.get("answers") or {}).get(qid)
    if letter in ("存疑", "未校对"):
        letter = None
    exact = pages.get(qid)
    if exact:
        tail = f" · 答案 **{letter}**" if (letter and with_answer) else ""
        return (
            f"📗《27版李林880 数二 解析分册》**第 {exact} 页**"
            f"（PDF 第 **{int(exact) + offset}** 页）· 页内找标号 **({n})**{tail}"
        )
    page = (secs.get(ch) or {}).get(sec)
    if not page:
        return ""
    return (
        f"📕 书中答案在《27版李林880 数二 解析分册》的 **{sec}题** 第 **{page}** 页起"
        f"（PDF 第 **{page + offset}** 页）· 本节第 {n} 题，正文标号 **({n})**"
    )


def diff_badge(q) -> str:
    """难度标签 HTML(基础/综合/拓展)。真题已由大模型逐题判定真实难度,同 880 正常显示。"""
    cls = "badge-basic" if q.difficulty == DifficultyLevel.BASIC else ("badge-adv" if q.difficulty == DifficultyLevel.ADVANCED else "badge-comp")
    return f'<span class="badge {cls}">[{q.difficulty.value}]</span>'


# =========================================================================
# 1. Page Configuration
# =========================================================================
st.set_page_config(
    page_title="考研拼好卷系统 · 智能组卷与错题攻坚平台",
    page_icon="📚",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 1.5 考研倒计时（侧边栏顶部原生 metric；右上角浮动胶囊已移除）
# =========================================================================
_EXAM_DATE = datetime.date(2026, 12, 19)
_EXAM_DELTA = (_EXAM_DATE - datetime.date.today()).days
if _EXAM_DELTA > 0:
    _CD_MAIN = "距 12.19 考研"
    _CD_NUM = f"{_EXAM_DELTA} 天"
elif _EXAM_DELTA == 0:
    _CD_MAIN = "今天就是 12.19"
    _CD_NUM = "冲！"
else:
    _CD_MAIN = "考研已结束"
    _CD_NUM = "感谢坚持"

# 1.6 侧边栏顶部原生倒计时（原生 metric 组件在任何浏览器都可见）
st.sidebar.metric(_CD_MAIN, _CD_NUM)

# 1.7 滚动性能：主区域内离屏元素跳过布局与绘制
#     题库一页 25 道题 ≈ 1 万个 DOM 节点、8500px 高，滚动时浏览器仍要为屏外内容
#     做布局/绘制的准备工作。content-visibility:auto 让屏外容器直接跳过这一步，
#     配合 contain-intrinsic-size 预留占位高度，避免滚动条长度跳动。
#     侧栏与页头保持原样（那里有固定定位与自动测量高度的组件）。
st.markdown(
    """
<style>
/* 卡片渲染隔离：把每张卡的布局与绘制限制在自己盒子内，滚动时浏览器
   不必为整页重算；不改变盒子尺寸，滚动条长度稳定。
   实测对比（题库 25 卡、4x CPU 节流 260 帧）：
   - contain: layout paint  → max 16.8ms，>50ms 帧 0
   - content-visibility:auto → 首次进入视口要现算布局，出现 1 帧 83ms，且预估高度
     让总高从 8554 涨到 9582（滚动条变长），故不采用。 */
[class*="st-key-qcard-"], [class*="st-key-dcard-"] {
    contain: layout paint;
}
</style>
""",
    unsafe_allow_html=True,
)

# 2. Global Singletons & Data Loader
# =========================================================================
@st.cache_resource(show_spinner="⚡ 正在初始化 880 题库与知识图谱引擎...")
def get_bank_loader(subject: SubjectType = SubjectType.MATH_1) -> BankLoader:
    loader = BankLoader(subject=subject)
    loader.load()
    return loader


_BANK_GEN = 0          # 每成功载入一份题库 +1，用于给派生缓存打"代"标记


@functools.lru_cache(maxsize=16)
def _cached_questions(subject_value: str) -> tuple:
    """缓存 BankLoader.load() 结果：全量 rerun 时侧边栏不再每次重新解析题库 JSON（~227ms）。
    题库为静态文件；新增/更新题库后重启服务即刷新缓存。返回 tuple 只读引用，安全。"""
    global _BANK_GEN
    _ld = get_bank_loader(SubjectType(subject_value))
    _qs = tuple(_ld.load())
    _BANK_GEN += 1
    return _qs


_IDS_CACHE: dict[tuple, frozenset] = {}


@functools.lru_cache(maxsize=8)
def _cached_proof_ids(subject_value: str) -> frozenset:
    """缓存：某科目题库里被判为证明题的题号集合（进程内不变，题库更新重启后刷新）。"""
    from core.question_utils import is_proof_question
    qs = _cached_questions(subject_value)
    return frozenset(q.id for q in qs if is_proof_question(q))


@functools.lru_cache(maxsize=8)
def _cached_capped_proof_ids(subject_value: str) -> frozenset:
    """缓存：需要限量/降权的高数证明题。线代、概率论证明题不进这个集合。"""
    from core.question_utils import is_proof_question
    qs = _cached_questions(subject_value)
    return frozenset(
        q.id for q in qs
        if is_proof_question(q) and q.category == ChapterCategory.ADVANCED_MATH
    )


def _ids_of(seq) -> frozenset:
    """题库题号集合（按内容指纹缓存）。

    一屏渲染里有多处 `{q.id for q in ...}`（到期统计、导入校验、重练范围等），
    每次全量 rerun 都要重新遍历 5000+ 题；题号集合在进程内是不变的，
    用「长度 + 首尾题号」作指纹做一层缓存，避免重复构造。
    """
    if not seq:
        return frozenset()
    # 指纹 = 题库代号 + 长度 + 首尾题号。代号在每次 BankLoader.load() 后自增，
    # 因此"题库被换掉但长度与首尾恰好相同"这种极端情况也会立刻失效重建。
    key = (_BANK_GEN, len(seq), seq[0].id, seq[-1].id)
    hit = _IDS_CACHE.get(key)
    if hit is None:
        hit = frozenset(q.id for q in seq)
        if len(_IDS_CACHE) > 32:      # 防极端情况下无限增长（题库正常只有 1–2 份）
            _IDS_CACHE.clear()
        _IDS_CACHE[key] = hit
    return hit



@st.cache_data(show_spinner=False)
def get_chapter_dist() -> dict:
    """真题章节分布模型 {科: {题型: {章名: 权重}}};文件缺失(如云端未提交)则返回空 → 特性静默不启用。"""
    p = Path(__file__).resolve().parent / "题库资料" / "真题章节分布.json"
    try:
        import json as _json
        return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


# 运行环境判定：Streamlit Community Cloud 把应用挂载在 /mount/src/... 目录
IS_CLOUD = str(Path(__file__).resolve()).startswith("/mount")

# 身份与错题存储策略：
# - 链接带 ?u= → 一律沿用（支持"转发自己的完整链接"实现跨设备同步）
# - 云端无 ?u= → 每访客随机 u，各存各的；但云端硬盘会被清空，错题仅靠 URL 持久化，
#   故必须提示用户务必保存链接，否则记录丢失
# - 本地无 ?u= → 用固定档案名，错题长期落在本地文件，重开 localhost 即在，无需记链接
if "u" in st.query_params:
    current_user_param = st.query_params["u"]
elif "user" in st.query_params:
    current_user_param = st.query_params["user"]
elif IS_CLOUD:
    current_user_param = uuid.uuid4().hex[:8]
    st.query_params["u"] = current_user_param
else:
    current_user_param = "local"
    st.query_params["u"] = current_user_param

if "current_user_id" not in st.session_state or st.session_state.current_user_id != current_user_param:
    st.session_state.current_user_id = current_user_param
    st.session_state.state_mgr = StateManager(username=current_user_param)

state_mgr: StateManager = st.session_state.state_mgr


# PDFService 构造约 2.7ms，实例无可变状态；用模块级单例复用，
# 不参与 st.cache_resource 的缓存语义（见 core/services.py 的说明）。
pdf_service = get_pdf_service()


# AI 配置本地持久化（API Key 不放 URL，只存本机文件）
AI_CONFIG_FILE = Path(__file__).resolve().parent / "user_data" / "ai_config.json"


_ai_cfg_mtime = -1.0


@functools.lru_cache(maxsize=1)
def _load_ai_config_impl(_mtime: float) -> dict:
    import json as _json
    return _json.loads(AI_CONFIG_FILE.read_text(encoding="utf-8"))


def load_ai_config() -> dict:
    global _ai_cfg_mtime
    try:
        _mt = AI_CONFIG_FILE.stat().st_mtime
        if _mt != _ai_cfg_mtime:
            _load_ai_config_impl.cache_clear()
            _ai_cfg_mtime = _mt
        return _load_ai_config_impl(_mt)
    except Exception:
        return {}


def save_ai_config(cfg: dict) -> None:
    try:
        import json as _json
        AI_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        AI_CONFIG_FILE.write_text(_json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# 拼卷配置本地持久化（刷新页面不丢）
PAPER_CONFIG_FILE = Path(__file__).resolve().parent / "user_data" / "paper_config.json"

# 每日错题「复盘临时题包」：按日期临时替换当天安排，不改错题本、不改艾宾浩斯曲线。
# 文件不存在=常规每日错题；disabled=true=已退出；date 不匹配=自动失效（跨日不会误用）。
DAILY_OVERRIDE_FILE = Path(__file__).resolve().parent / "user_data" / "daily_override.json"


def _load_daily_override() -> dict:
    """读取临时题包配置；损坏时返回空 dict，绝不阻断每日错题主流程。"""
    try:
        if not DAILY_OVERRIDE_FILE.exists():
            return {}
        _data = json.loads(DAILY_OVERRIDE_FILE.read_text(encoding="utf-8"))
        return _data if isinstance(_data, dict) else {}
    except Exception:
        logger.exception("读取每日错题临时题包失败: %s", DAILY_OVERRIDE_FILE)
        return {}


def _save_daily_override(data: dict) -> bool:
    """原子写临时题包配置，避免半截 JSON 让每日错题页面回退到常规选题。"""
    try:
        DAILY_OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _tmp = DAILY_OVERRIDE_FILE.with_name(DAILY_OVERRIDE_FILE.name + ".tmp")
        _tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(_tmp, DAILY_OVERRIDE_FILE)
        return True
    except Exception:
        logger.exception("保存每日错题临时题包失败: %s", DAILY_OVERRIDE_FILE)
        return False


def _daily_override_for_today(today_s: str, subject: str = "") -> dict:
    """返回今天生效的临时题包；disabled、日期不符、科目不符、空题号一律视为不生效。"""
    _d = _load_daily_override()
    if not _d or _d.get("disabled"):
        return {}
    if str(_d.get("date", "")) != today_s:
        return {}
    if subject and str(_d.get("subject", "")) not in ("", subject):
        return {}
    _ids = [str(x) for x in (_d.get("question_ids") or []) if isinstance(x, str) and x.strip()]
    if not _ids:
        return {}
    return {**_d, "question_ids": _ids}


def _disable_daily_override() -> bool:
    """退出临时题包：幂等置 disabled，并把当前配置追加到 history（同一次原子写）。"""
    _d = _load_daily_override()
    if not _d or _d.get("disabled"):
        return True
    _snap = {k: _d.get(k) for k in ("date", "title", "reason", "question_ids", "created_at", "reviewed_by")}
    _hist = _d.get("history")
    if not isinstance(_hist, list):
        _hist = []
    _hist.append(_snap)
    _d["history"] = _hist
    _d["disabled"] = True
    _d["disabled_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return _save_daily_override(_d)

# 全局配置 key（不随科目变化）
_GLOBAL_CONFIG_KEYS = [
    "p1_basic", "p1_comp", "p1_adv", "p1_tag",
    "custom_qc", "custom_qf", "custom_qs",
    "c_w_math", "c_w_linalg", "c_w_prob",
]
# 按科目区分的配置 key 前缀
_SUBJECT_CONFIG_PREFIXES = [
    "p1_wrong_ratio_", "p1_exclude_seen_", "p1_use_dist_",
    "p1_dist_strength_", "p1_mode_", "p1_chk_math_",
    "p1_chk_linalg_", "p1_chk_prob_",
]


_paper_cfg_mtime = -1.0


@functools.lru_cache(maxsize=1)
def _load_paper_config_impl(_mtime: float) -> dict:
    import json as _json
    return _json.loads(PAPER_CONFIG_FILE.read_text(encoding="utf-8"))


def load_paper_config() -> dict:
    global _paper_cfg_mtime
    try:
        _mt = PAPER_CONFIG_FILE.stat().st_mtime
        if _mt != _paper_cfg_mtime:
            _load_paper_config_impl.cache_clear()
            _paper_cfg_mtime = _mt
        return _load_paper_config_impl(_mt)
    except Exception:
        return {}


def save_paper_config() -> None:
    """把当前 session_state 里的拼卷配置收集落盘。"""
    try:
        import json as _json
        cfg = {}
        # 全局 key
        for k in _GLOBAL_CONFIG_KEYS:
            if k in st.session_state:
                cfg[k] = st.session_state[k]
        # 按科目 key（遍历 session_state，匹配前缀）
        for k, v in st.session_state.items():
            for prefix in _SUBJECT_CONFIG_PREFIXES:
                if k.startswith(prefix):
                    cfg[k] = v
                    break
        PAPER_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        PAPER_CONFIG_FILE.write_text(_json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# =========================================================================
# PDF 异步导出：唯一渲染源是 _gen_eb_pdf_worker → PDFService.render_pdf_bytes，
# 产物落在 _EB_PDF_DIR；下载与归档都只读这份文件，禁止再走 st.cache_data 二次渲染。
# =========================================================================
# 每日错题 PDF 异步后台生成：点按钮秒回，PDF 生成完自动出现下载按钮
# =========================================================================
_EB_PDF_DIR = Path(__file__).resolve().parent / "user_data" / ".eb_pdf_cache"
try:
    _EB_PDF_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
# 上次进程被杀留下的 .tmp 永远不会被 replace 成正式文件：启动时清掉 10 分钟前的残留，
# 避免它们占空间、也避免被误判成“正在生成”。
try:
    _now_ts = time.time()
    for _stale_tmp in _EB_PDF_DIR.glob("*.tmp"):
        try:
            # 本进程自己的 .tmp 不删：可能有另一个 worker 正在写（同进程多版式并发）
            if f".{os.getpid()}_" in _stale_tmp.name:
                continue
            if _now_ts - _stale_tmp.stat().st_mtime > 600:
                _stale_tmp.unlink()
        except Exception:
            pass
except Exception:
    pass
_eb_pdf_threads: dict = {}  # (sig, edition) -> thread，进程级防重复启动
_eb_pdf_started: dict = {}  # (sig, edition) -> 本轮启动时间戳，看门狗判超时用
_eb_pdf_gen: dict = {}  # (sig, edition) -> 代次；手动重生成 +1，旧线程落盘前自检作废
_eb_pdf_force_at: dict = {}  # (sig, edition) -> 上次手动强制重生成时间，防连点
_eb_pdf_threads_lock = threading.Lock()  # 保护 _eb_pdf_threads 的并发读写
_eb_pdf_retry_busy: set = set()  # 正在执行重试清理的 (sig, edition)，防多会话并发点击叠加


# 排版版本：题号对齐修复后，旧缓存 PDF 会与新代码产出的题序不一致，
# 文件名带版本号让旧缓存自动失配（旧文件随后台清理逻辑回收），避免用户拿到旧错版 PDF。
_EB_PDF_LAYOUT_VER = "L7"   # L7: 全站统一三种作答版式（做题本/紧凑版/真题版）+ 统一文件名，强制刷新旧缓存


def _eb_cache_key(sig: str) -> str:
    return f"{sig}__{_EB_PDF_LAYOUT_VER}"


def _eb_pdf_file(sig: str, edition: str) -> Path:
    return _EB_PDF_DIR / f"{_eb_cache_key(sig)}_{edition}.pdf"


_FITZ_STATE = {"checked": False, "ok": False}
_FITZ_LOCK = threading.Lock()


def _fitz_available() -> bool:
    """PyMuPDF 是否可用（进程内只探测一次，双检锁防多线程重复导入）。

    requirements.txt 早期漏登记 PyMuPDF：新机器按 requirements 装完就没有 fitz。
    旧实现在深度校验处 `except: return False`，会把**已经生成成功**的 PDF 一律判成坏文件，
    于是下载按钮永远不出现 —— 表现就是“一直卡在生成中”，重启服务、重启电脑都治不好。
    所以缺依赖时必须降级为更严格的头部/尾部结构校验，而不是否定产物本身。
    """
    if not _FITZ_STATE["checked"]:
        with _FITZ_LOCK:
            if not _FITZ_STATE["checked"]:
                _FITZ_STATE["checked"] = True
                try:
                    import fitz  # noqa: F401
                    _FITZ_STATE["ok"] = True
                except Exception as ex:
                    _FITZ_STATE["ok"] = False
                    print(f"[EB_PDF] PyMuPDF(fitz) 不可用，PDF 校验降级为结构检查: {ex}",
                          file=sys.stderr)
    return _FITZ_STATE["ok"]


def _eb_pdf_struct_ok(path: Path, size: int) -> bool:
    """不依赖 PyMuPDF 的结构校验：头部 + 尾部 + startxref 偏移量必须落在文件内。

    比“只看头尾”强一档：渲染中途被截断、但对齐到旧 EOF 的文件，
    startxref 偏移通常会越界，能被这里拦住（DS/Claude 一轮 P1）。
    尾部读 8KB：增量更新的 PDF 尾部可能有大段注释，4KB 会把 startxref 切出去。
    解析失败（非数字 token，如某些 xref stream 写法）时退化为“头尾成立即放行”，
    宁可放行也不误拒合法 PDF。
    """
    try:
        with path.open("rb") as f:
            if f.read(5) != b"%PDF-":
                return False
            f.seek(max(0, size - 8192))
            tail = f.read().rstrip()
        if not tail.endswith(b"%%EOF") or b"startxref" not in tail:
            return False
        _seg = tail.rsplit(b"startxref", 1)[-1].split()
        if _seg and _seg[0].isdigit():
            return int(_seg[0]) < size
        return True
    except Exception:
        return False


def _eb_pdf_is_complete(path: Path) -> bool:
    """完整 PDF：>1KB 且以 %PDF- 开头。worker 先写 .tmp 再原子 replace，正常不会出现半成品；
    这里再做一次防御，避免历史残留/异常退出留下 0 字节文件被下载或归档。"""
    try:
        if not path.exists():
            return False
        _sz = path.stat().st_size
        if _sz < 1024:
            return False
        if not _eb_pdf_struct_ok(path, _sz):
            return False
        if not _fitz_available():
            # 降级模式下把体积门槛抬高：真实单题 PDF 也 >100KB，
            # 8KB 以下基本是截断/空壳，不能放行给用户下载。
            return _sz >= 8 * 1024
        # 再做一次结构解析，拦掉“尾部有旧 EOF 的截断文件”
        import fitz
        try:
            with fitz.open(path) as _doc:
                return _doc.page_count > 0
        except Exception as _ex:
            # 文件能过结构校验，但 PyMuPDF 打不开：记录但不轻易判死
            print(f"[EB_PDF] PyMuPDF 解析失败（按结构校验放行）{path.name}: {_ex}", file=sys.stderr)
            return True
    except Exception:
        return False


def _eb_pdf_err_file(sig: str, edition: str) -> Path:
    return _EB_PDF_DIR / f"{_eb_cache_key(sig)}_{edition}.err"


# sig 族白名单：带这些前缀的 sig 各自独立成族；其余（每日错题/错题拼卷纯 md5）归默认族 ""。
# 用白名单前缀判定而非 split 首段，避免未来出现 rvdue_v2_<md5> 等多段前缀时被截断误判（DS 二轮 P1-1）。
_EB_SIG_FAMILIES = ("rvdue",)


def _eb_sig_family(sig: str) -> str:
    for _p in _EB_SIG_FAMILIES:
        if sig.startswith(_p + "_"):
            return _p
    return ""


def _eb_product_sig(sig: str, mode_str: str, preserve_order: bool,
                    q_items=None) -> str:
    """把影响 PDF 产物的参数并入缓存键，避免同题集跨入口/跨模式串味。
    只追加在 sig 尾部，不改 sig 前缀，_eb_sig_family 仍能识别 rvdue_ 等族。
    传入 q_items 时把每题 stem 指纹也并入：题干/配图修订后自动换新缓存文件，
    不会把上一版内容当成当前卷归档（DS 三轮 P0-2）。
    """
    _parts = [mode_str, "1" if preserve_order else "0"]
    if q_items is not None:
        for _q in q_items:
            try:
                _parts.append(f"{getattr(_q, 'id', '')}:{stem_fingerprint(_q)}")
            except Exception:
                # 指纹不可判定时不能用固定 "?"：否则不同内容可能得到同一缓存键，
                # 旧完整 PDF 会被误当成本轮产物。用一次性 nonce 强制走新路径重建。
                _parts.append(f"{getattr(_q, 'id', '')}:!{time.time_ns()}")
    tag = hashlib.md5("|".join(_parts).encode("utf-8")).hexdigest()[:6]
    return f"{sig}__m{tag}"


def _eb_effective_missing(qs) -> list:
    """真正还缺解析的题：题库缺答案/解析，且 AI 缓存里也没有有效解析。

    关键：ensure_solutions 只写缓存、不回写 QuestionItem，所以 AI 补全后
    q.answer/q.solution 仍是空；必须查缓存，否则解析版会永远被判为“缺解析”。
    """
    out = []
    for q in (qs or []):
        if not needs_solution(q):
            continue
        try:
            ent = get_ai_solution(q.id, stem_fingerprint(q))
        except Exception as _ex:
            print(f"[EB_PDF] AI 缓存读取失败 {q.id}: {_ex}", file=sys.stderr)
            ent = None
        if ent and (ent.get("solution") or "").strip():
            continue
        out.append(q)
    return out


def _gen_eb_pdf_worker(sig, q_items, paper_id, title, subject_str, edition_str,
                       preserve_order: bool = False,
                       mode_str: str = PaperMode.FULL_10_6_6.value,
                       gen: int = 0) -> None:
    """后台线程：纯函数渲染 PDF 写文件（不碰 st / session_state / cache_data）。

    成功后清理同 edition 其它 sig 的旧文件；失败写 .err 文件。
    `gen` 是本轮代次：手动“重新生成”会让代次 +1，旧线程落盘前发现代次过期就
    丢弃自己的产物与错误，绝不覆盖新一轮的结果（DS/Claude 一轮共同 P0）。
    """
    key = (sig, edition_str)

    def _gen_is_current() -> bool:
        with _eb_pdf_threads_lock:
            return _eb_pdf_gen.get(key, 0) == gen

    try:
        ed = PDFEdition(edition_str)
        sub = SubjectType(subject_str) if subject_str in [x.value for x in SubjectType] else SubjectType.MATH_1
        paper_mode = PaperMode(mode_str) if mode_str in [m.value for m in PaperMode] else PaperMode.FULL_10_6_6
        paper_item = PaperItem(title=title, paper_id=paper_id, subject=sub,
                               mode=paper_mode, questions=list(q_items),
                               preserve_order=preserve_order)
        pdf = PDFService().render_pdf_bytes(paper_item, edition=ed)
        target = _eb_pdf_file(sig, edition_str)
        # 用字符串拼接而不是 with_suffix：edition 若将来出现点号（如 a4.v2），with_suffix 会替换错段
        # .tmp 名带进程号+线程号：手动“重新生成”时允许旧线程仍在跑，两者不会互踩同一个临时文件
        tmp = target.parent / f"{target.name}.{os.getpid()}_{threading.get_ident()}.tmp"
        tmp.write_bytes(pdf)
        # 代次校验与 replace 必须在同一把锁内完成：否则 force 可以在“校验通过”和
        # “replace”之间把代次 +1 并删掉新产物，旧线程随后又把旧内容写回去。
        with _eb_pdf_threads_lock:
            if _eb_pdf_gen.get(key, 0) != gen:
                try:
                    tmp.unlink()
                except Exception:
                    pass
                return
            tmp.replace(target)
        # 代次已过期的线程连“清理旧文件”都不做：否则它可能把新代次刚生成的文件删掉
        if not _gen_is_current():
            return
        # 只清理同一 sig 族的旧文件：每日错题/错题拼卷 sig 无下划线（族=""，保持历史全局互清），
        # 到期真题 rvdue_ 前缀独立成族，避免多入口共用缓存目录时互相删除对方 PDF（DS 一轮 P1-1）。
        _fam = _eb_sig_family(sig)
        _suffix = "_" + edition_str + ".pdf"
        # 清理与"该 sig 是否仍活跃"在同一把锁下判定：跳过线程字典中仍存在的 (old_sig, edition) 键，
        # 避免删掉另一面板刚 replace 完成、尚未从线程字典清理的有效 PDF（DS 二轮 P1-2）。
        with _eb_pdf_threads_lock:
            for f in _EB_PDF_DIR.glob(f"*_{edition_str}.pdf"):
                if f.name == target.name:
                    continue
                if not f.name.endswith(_suffix):
                    continue
                _old_sig = f.name[: -len(_suffix)]
                # 文件名形如 <sig>__<排版版本>_<edition>.pdf：还原真实 sig 后，
                # 族判定与"仍活跃"判定才与 _eb_pdf_threads 的键一致（旧版无版本段也兼容）。
                _ver_tail = "__" + _EB_PDF_LAYOUT_VER
                if _old_sig.endswith(_ver_tail):
                    _old_sig = _old_sig[: -len(_ver_tail)]
                if _eb_sig_family(_old_sig) != _fam:
                    continue
                # 只跳过"仍在生成"的线程：线程跑完但尚未从字典 pop 的键不应阻挡旧文件回收，
                # 否则旧版 PDF 会长期滞留（DS/Claude 一轮共同指出）。
                # 键是 (纯 sig, edition)：当前 (sig, edition) 正是运行本函数的线程自己，
                # 它已完成 tmp.replace(target)，删同键的旧文件名是安全的；
                # 其它 edition 的同 sig 线程仍按 is_alive 保护（DS 二轮确认该分支等价写法）。
                if (_old_sig, edition_str) != (sig, edition_str):
                    _live = _eb_pdf_threads.get((_old_sig, edition_str))
                    if _live is not None and _live.is_alive():
                        continue
                # 竞态保护：存在同名 .tmp 说明该 sig 正在生成，跳过删除（字符串拼接，避免 edition 含点）
                if (f.parent / (f.name + ".tmp")).exists():
                    continue
                try:
                    f.unlink()
                except Exception:
                    pass
        err = _eb_pdf_err_file(sig, edition_str)
        if err.exists() and _gen_is_current():
            try:
                err.unlink()
            except Exception:
                pass
    except Exception as ex:
        # 代次过期说明这是上一轮的失败，不能污染新一轮的错误状态
        if not _gen_is_current():
            return
        try:
            _eb_pdf_err_file(sig, edition_str).write_text(str(ex), encoding="utf-8")
        except Exception as log_ex:
            print(f"[EB_PDF] 生成失败且无法写错误日志 {sig}/{edition_str}: {log_ex}", file=sys.stderr)


def _ensure_eb_pdf(sig, q_items, paper_id, title, subject_str, edition_str,
                   preserve_order: bool = False,
                   mode_str: str = PaperMode.FULL_10_6_6.value) -> bool:
    """确保后台生成线程已启动；返回 True 表示已就绪（文件存在）。"""
    if _eb_pdf_is_complete(_eb_pdf_file(sig, edition_str)):
        return True
    # 同一 (sig, edition) 只能有一个 worker；preserve_order 不同的调用方必须用不同 sig，
    # 否则会复用错误题序的旧文件（每日错题 sig 带 po1_ 前缀）。
    key = (sig, edition_str)
    with _eb_pdf_threads_lock:
        th = _eb_pdf_threads.get(key)
        if th is not None and not th.is_alive():
            _eb_pdf_threads.pop(key, None)  # 清理已结束线程，防字典无限增长
            _eb_pdf_started.pop(key, None)
            th = None
        if th is None:
            _eb_pdf_gen[key] = _eb_pdf_gen.get(key, 0) + 1
            gen = _eb_pdf_gen[key]
            th = threading.Thread(
                target=_gen_eb_pdf_worker,
                args=(sig, list(q_items), paper_id, title, subject_str, edition_str,
                      preserve_order, mode_str, gen),
                daemon=True,
            )
            _eb_pdf_threads[key] = th
            # started 必须在 start() 之前写：否则线程已进入调度、看门狗先读到 t0=None，
            # 会把“刚启动”当成“0 秒”反复重置计时（两轮审核共同指出的竞态）。
            _eb_pdf_started[key] = time.time()
            th.start()
    return False


_PDF_EDITION_META = {
    PDFEdition.WORKBOOK_A4.value: ("📝 A4 做题本", "A4做题本",
                                   "每题留大片演算区，适合纸笔重做"),
    PDFEdition.COMPACT_A4.value: ("🖨️ 紧凑版 A4", "紧凑版",
                                  "一页多题省纸，题头含题库题号，适合打印刷题"),
    PDFEdition.REAL_EXAM.value: ("📄 真题版", "真题版",
                                 "仿真卷面，每题下中等作答区"),
    PDFEdition.SOLUTION.value: ("📑 详细解析版", "详细解析",
                                "参考答案与分步解析"),
}
# 三种「作答版式」全站统一顺序：做题本（留白最多）→ 紧凑版（最省纸）→ 真题版（仿真）
_PDF_PRINT_EDITIONS = (
    PDFEdition.WORKBOOK_A4.value,
    PDFEdition.COMPACT_A4.value,
    PDFEdition.REAL_EXAM.value,
)


def _eb_panel_pending(sig: str, editions: tuple[str, ...]) -> bool:
    """还有未产出、也未报错的版式 → 需要轮询。"""
    for ed in editions:
        if _eb_pdf_is_complete(_eb_pdf_file(sig, ed)) or _eb_pdf_err_file(sig, ed).exists():
            continue
        return True
    return False


# 单版式超过这个时间仍无产物就判卡死：正常 5~10 秒出 PDF，留足冷启动余量。
_EB_STALL_SECONDS = 240.0
# 线程刚启动/刚结束的宽限：避免在“马上就好”的窗口里误写失败
_EB_THREAD_GRACE = 3.0
_EB_WATCHDOG_VER = "R3"  # 自愈轮询版本号：面板上可见，用来确认客户端跑的是新代码


def _eb_thread_alive(sig: str, edition: str) -> bool:
    with _eb_pdf_threads_lock:
        th = _eb_pdf_threads.get((sig, edition))
        return bool(th is not None and th.is_alive())


def _eb_elapsed(sig: str, edition: str) -> float:
    """该版式本轮已等待秒数；没有启动记录时返回 0。"""
    with _eb_pdf_threads_lock:
        t0 = _eb_pdf_started.get((sig, edition))
    return max(0.0, time.time() - t0) if t0 else 0.0


def _eb_pending_elapsed(sig: str, editions: tuple[str, ...]) -> int:
    return int(max([_eb_elapsed(sig, ed) for ed in editions] or [0.0]))


def _eb_write_err(sig: str, edition: str, msg: str, gen: int | None = None) -> None:
    """原子写 .err：先写唯一临时名再 replace，避免并发时读到半截文本。

    `gen` 非空时在同一把锁内校验代次：手动“重新生成”已把代次 +1 的情况下，
    旧看门狗不得把刚清掉的错误再写回来（DS 三轮指出的最后一条非产物写路径）。
    """
    key = (sig, edition)
    path = _eb_pdf_err_file(sig, edition)
    tmp = path.parent / f"{path.name}.{os.getpid()}_{threading.get_ident()}.tmp"
    try:
        tmp.write_text(msg, encoding="utf-8")
        with _eb_pdf_threads_lock:
            if gen is not None and _eb_pdf_gen.get(key, 0) != gen:
                try:
                    tmp.unlink()
                except Exception:
                    pass
                return
            tmp.replace(path)
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass


def _eb_check_stalled(sig: str, editions: tuple[str, ...]) -> None:
    """看门狗：产物/错误/线程都没进展时兜底写 .err，绝不允许页面永久转圈。

    旧实现只在主脚本里调 `_eb_poll_timeout`，而 3 秒轮询跑在 fragment 里；
    fragment 重跑**不会**重跑主脚本，于是超时判定永远不会被重新求值，
    页面可以无限显示“生成中”。现在由 fragment 在“补拉线程之后”调用本函数。

    调用前提：本函数只应在 `_ensure_eb_pdf()` 之后调用 —— 那时每个待生成版式
    要么有活线程、要么刚被重新拉起；因此“没有活线程且无产物无错误”就是真故障，
    必须报错而不是放过（DS/Claude 一轮共同指出：旧的“无启动记录即跳过”
    会与 `_ensure_eb_pdf` 清理死线程形成 起线程→秒退→跳过→再起 的活锁）。
    """
    for ed in editions:
        _pdf = _eb_pdf_file(sig, ed)
        _err = _eb_pdf_err_file(sig, ed)
        if _eb_pdf_is_complete(_pdf):
            # 产物已经完整：顺手清掉可能由上一轮误判留下的 .err，避免“有 PDF 还显示失败”
            if _err.exists():
                try:
                    _err.unlink()
                except Exception:
                    pass
            continue
        if _err.exists():
            continue
        # 单次加锁读全三元组，避免 TOCTOU（Claude 一轮 P0-1）
        with _eb_pdf_threads_lock:
            th = _eb_pdf_threads.get((sig, ed))
            t0 = _eb_pdf_started.get((sig, ed))
            _gen = _eb_pdf_gen.get((sig, ed), 0)
            alive = bool(th is not None and th.is_alive())
        if alive:
            waited = max(0.0, time.time() - t0) if t0 else 0.0
            if waited < _EB_STALL_SECONDS:
                continue
            msg = (f"生成超时（已等待 {int(waited)} 秒仍无产物），已停止等待。"
                   f"请点“🔄 重新生成”再试；反复失败多半是本机 Chrome/Edge 无头渲染被安全软件拦截。")
        else:
            # 宽限期：线程刚 start / 刚跑完、文件系统尚未可见的瞬间，is_alive 可能已 False。
            # 等满 3 秒再判死，避免把“马上就好”误写成失败（两轮审核共同指出的边界）。
            if t0 and time.time() - t0 < _EB_THREAD_GRACE:
                continue
            msg = ("后台生成线程已退出但没有产物（多为服务重启或渲染进程被杀）。"
                   "请点“🔄 重新生成”重试。")
        _eb_write_err(sig, ed, msg, _gen)


def _eb_force_regen(sig: str, editions: tuple[str, ...], cooldown: float = 10.0,
                    panel_level: bool = False) -> bool:
    """手动重来：摘除线程记录 + 删掉残留产物/错误，下一次 rerun 重新排队。

    Python 无法安全强杀线程，所以不强杀旧线程；改为**代次令牌**失效：
    每次排队 `_eb_pdf_gen[key] += 1`，旧 worker 落盘前发现自己代次过期就丢弃产物、
    也不再写 .err —— 否则旧线程可能把新线程刚生成的好文件覆盖掉，
    或把新一轮刚清掉的错误重新写出来（DS/Claude 一轮共同 P0）。
    代次 +1 与删文件必须在同一把锁内完成，否则“晚到的 unlink”会删掉新代次刚生成的产物。
    冷却默认按版式计；面板级按钮用 panel_level=True 走独立键，避免只重置一半版式。
    """
    now = time.time()
    acted = False
    with _eb_pdf_threads_lock:
        if panel_level:
            # 面板级：用 (sig, None) 作键，和任何 edition 字符串都不冲突
            _pkey = (sig, None)
            if now - _eb_pdf_force_at.get(_pkey, 0.0) < cooldown:
                return False
            _eb_pdf_force_at[_pkey] = now
        for ed in editions:
            ck = (sig, ed)
            if not panel_level:
                if now - _eb_pdf_force_at.get(ck, 0.0) < cooldown:
                    continue
            # 面板级也同步各版式时间戳，保持与单版式重试一致的冷却语义
            _eb_pdf_force_at[ck] = now
            _eb_pdf_threads.pop(ck, None)
            _eb_pdf_started.pop(ck, None)
            # 代次 +1：让仍在运行的旧 worker 落盘时自动作废
            _eb_pdf_gen[ck] = _eb_pdf_gen.get(ck, 0) + 1
            for _p in (_eb_pdf_err_file(sig, ed), _eb_pdf_file(sig, ed)):
                try:
                    _p.unlink()
                except Exception:
                    pass
            acted = True
    return acted


def render_eb_pdf_panel(sig: str, qs, paper_id: str, subject_str: str,
                        user_api_key: str, missing_qs=None, ai_ready_key: str = "",
                        title: str | None = None,
                        preserve_order: bool = False,
                        mode_str: str = PaperMode.FULL_10_6_6.value,
                        editions: tuple[str, ...] = _PDF_PRINT_EDITIONS,
                        key_prefix: str = "") -> None:
    """统一 PDF 导出面板（全站唯一导出入口）。

    三种作答版式同源、仅留白不同：A4 做题本 / 紧凑版 / 真题版；
    详细解析版需显式加入 editions（缺解析时先走 AI 补全）。
    就绪 → 下载按钮；生成中 → 仅挂一个轻量轮询 watcher；失败 → 错误 + 重试。
    """
    q_items = list(qs)
    if not q_items:
        st.info("当前没有可导出的题目。")
        return

    sig = _eb_product_sig(sig, mode_str, preserve_order, q_items)
    eds = tuple(dict.fromkeys(editions))
    title = title or f"错题复习 · {subject_str} · 共 {len(q_items)} 题"
    _kp = key_prefix or sig

    # 关键：AI 补全只写缓存、不回写 QuestionItem；这里按“题库 + AI 缓存”重算真正缺解析的题，
    # 否则用户补全成功后 rerun，missing_qs 仍非空，解析版永远不放行。
    missing_qs = _eb_effective_missing(missing_qs)

    # 详细解析版：只要还有缺解析，就不排生成队列，先让用户点 AI 补全。
    # 不再用 ai_ready 布尔位做闸门——父级 rerun 后会按实际 missing_qs 重算，避免"部分补全也放行"。
    _sol_ed = PDFEdition.SOLUTION.value
    _sol_blocked = bool(_sol_ed in eds and missing_qs)
    _gen_eds = tuple(ed for ed in eds if not (ed == _sol_ed and _sol_blocked))
    _print_n = len([ed for ed in eds if ed != _sol_ed])

    # 注意：这里**不能**先跑看门狗。首帧还没排队，看门狗会把“无活线程”判成故障；
    # 看门狗只在 fragment 里、`_ensure_eb_pdf()` 之后调用（那时一定有活线程或刚被拉起）。
    pending = _eb_panel_pending(sig, _gen_eds)

    if pending:
        # fragment 每 3 秒做三件事：①补齐/重拉后台线程 ②推进看门狗 ③全部就绪才整页重跑。
        # 旧版只判断“完成没有”，既不重拉线程也不推进超时，一旦线程丢失就是永久转圈。
        @st.fragment(run_every=3.0)
        def _eb_watch_pending():
            for _ed in _gen_eds:
                if _eb_pdf_is_complete(_eb_pdf_file(sig, _ed)) or _eb_pdf_err_file(sig, _ed).exists():
                    continue
                _ensure_eb_pdf(sig, q_items, paper_id, title, subject_str, _ed,
                               preserve_order, mode_str)
            _eb_check_stalled(sig, _gen_eds)
            if not _eb_panel_pending(sig, _gen_eds):
                st.rerun()
                return
            _waited = _eb_pending_elapsed(sig, _gen_eds)
            _wait_txt = f"已等待 {_waited} 秒" if _waited > 0 else "正在启动渲染"
            _slow = " · 比平时慢，可能被安全软件拦截，可点下方重新生成" if _waited >= 60 else ""
            st.caption(f"⏳ 正在后台生成 PDF…（{_wait_txt}{_slow}，完成后自动出现下载按钮 · 自愈轮询 {_EB_WATCHDOG_VER}）")

        _eb_watch_pending()
        if st.button("🔄 重新生成", use_container_width=True, key=f"eb_force_{_kp}",
                     help="卡住时点这里：清掉本轮残留并重新排队，不会改动你的错题记录。"):
            # 面板级冷却：三版一起重置，避免只重置一部分导致“点了没反应”
            if _eb_force_regen(sig, _gen_eds, panel_level=True):
                st.rerun()
            else:
                st.caption("刚重试过，请等 10 秒再点。")

    if _print_n:
        st.caption(f"共 {len(q_items)} 题 · {_print_n} 种作答版式同源，仅留白不同")
    else:
        st.caption(f"共 {len(q_items)} 题")

    for ed in eds:
        label, suffix, help_text = _PDF_EDITION_META.get(ed, ("📄 PDF", "试卷", ""))

        if ed == _sol_ed:
            if missing_qs:
                if user_api_key:
                    if st.button(
                        f"{label}（AI 补全解析）", use_container_width=True,
                        key=f"eb_sol_ai_{_kp}",
                        help="点击后 AI 名师补齐缺失答案解析（有缓存直接复用），完成后自动出下载按钮。",
                    ):
                        _bar_eb = st.progress(0.0, text=f"AI 名师正在生成 {len(missing_qs)} 道题的答案解析...")
                        def _cb_eb(done, total, qid, status):
                            if status == "generated":
                                _bar_eb.progress(done / total, text=f"AI 名师正在生成答案解析 ({done}/{total})：{qid}")
                            elif status == "cached":
                                _bar_eb.progress(done / total, text=f"复用已有 AI 解析缓存 ({done}/{total})...")
                            elif isinstance(status, str) and status.startswith("pdf_detail:"):
                                _bar_eb.progress(done / total, text=f"AI 解题失败，正在扫描解析 PDF 定位答案 ({done}/{total})：{qid}（{status[12:]}）")
                            elif status == "pdf":
                                _bar_eb.progress(done / total, text=f"AI 解题失败，正在扫描解析 PDF 定位答案 ({done}/{total})：{qid}")
                            elif status == "reviewing":
                                _bar_eb.progress(done / total, text=f"AI 阅卷专家正在独立审核答案 ({done}/{total})：{qid}")
                            elif status == "failed":
                                _bar_eb.progress(done / total, text=f"AI 解题失败且扫描版未命中 ({done}/{total})：{qid}")
                            elif status == "review_failed":
                                _bar_eb.progress(done / total, text=f"AI 审核失败，已标记未审核 ({done}/{total})：{qid}")
                        try:
                            # 传 missing_qs 而非全量：gen+cached 与 len(missing_qs) 同源可比
                            _gen_cnt, _cached_cnt = ensure_solutions(
                                missing_qs,
                                _build_solution_tutor(user_api_key, user_api_url, user_model_name),
                                progress_cb=_cb_eb,
                            )
                        except Exception:
                            _gen_cnt, _cached_cnt = 0, 0
                        if _gen_cnt + _cached_cnt >= len(missing_qs):
                            st.session_state[ai_ready_key] = True
                        else:
                            st.session_state[ai_ready_key] = False
                            st.warning(f"AI 补全完成 {_gen_cnt + _cached_cnt}/{len(missing_qs)} 道，其余生成失败，可再次点击重试。")
                        # 整页重跑：父级重算 missing_qs；只有真正补齐后解析版才会进生成队列
                        st.rerun()
                else:
                    st.info("未配置 API Key，AI 名师暂不可用。")
                continue

        ready = _ensure_eb_pdf(
            sig, q_items, paper_id, title, subject_str, ed, preserve_order, mode_str
        )
        if ready:
            st.download_button(
                label,
                data=_eb_pdf_file(sig, ed).read_bytes(),
                file_name=f"{paper_id}_{suffix}.pdf",
                mime="application/pdf",
                use_container_width=True,
                key=f"eb_down_{_kp}_{ed}",
                help=help_text,
            )
        elif _eb_pdf_err_file(sig, ed).exists():
            _msg = _eb_pdf_err_file(sig, ed).read_text(encoding="utf-8")[:300]
            st.error(f"{suffix} 生成失败：{_msg}")
            if st.button(f"🔄 重试生成{suffix}", use_container_width=True,
                         key=f"eb_retry_{_kp}_{ed}"):
                # 不再要求旧线程先退出：卡在无头浏览器里的线程可能几分钟才超时，
                # 旧实现会因此把用户挡在“上一轮仍运行，请稍后再点”的死胡同里。
                if _eb_force_regen(sig, (ed,)):
                    st.rerun()
                else:
                    st.caption("刚重试过，请等 10 秒再点。")
        else:
            st.caption(f"⏳ {suffix} 生成中…（生成完自动出现下载按钮）")


def _build_solution_tutor(user_api_key, user_api_url, user_model_name):
    """构造 AI 名师生成器：优先使用 ai_config.json 的 solution_*（Claude 中转），
    未配置时回退为侧边栏填写的配置（DeepSeek）。"""
    try:
        cfg = json.loads((Path(__file__).resolve().parent / "user_data" / "ai_config.json").read_text(encoding="utf-8"))
        if cfg.get("solution_api_key") and cfg.get("solution_base_url"):
            return AITutor(
                api_key=cfg["solution_api_key"],
                base_url=cfg["solution_base_url"],
                model=cfg.get("solution_model") or "claude-sonnet-4-5-20250929",
            )
    except Exception:
        pass
    return AITutor(api_key=user_api_key, base_url=user_api_url, model=user_model_name)


@st.cache_data(show_spinner="⚡ 正在生成纯净 HTML 试卷流...")
def get_cached_html(paper_id: str, title: str, q_ids: tuple[str, ...], edition_str: str = "real_exam", subject_str: str = "数学一") -> str:
    sub = SubjectType(subject_str) if subject_str in [s.value for s in SubjectType] else SubjectType.MATH_1
    sub_loader = get_bank_loader(sub)
    q_items = [sub_loader.questions_by_id[qid] for qid in q_ids if qid in sub_loader.questions_by_id]
    paper_item = PaperItem(
        title=title,
        paper_id=paper_id,
        subject=sub,
        mode=PaperMode.FULL_10_6_6,
        questions=q_items,
    )
    edition = PDFEdition(edition_str) if edition_str in [e.value for e in PDFEdition] else PDFEdition.REAL_EXAM
    return pdf_service.generate_html(paper_item, edition=edition)


# =========================================================================
# 3. Modern Clean Academic CSS Design System
# =========================================================================
def inject_modern_theme():
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;600;700&display=swap');

        /* Global Font and Base Styling */
        html, body, [class*="css"] {
            font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif !important;
            color: #1e293b;
        }

        /* Top Modern Hero Card */
        .app-hero {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 16px;
            padding: 20px 28px;
            margin-bottom: 24px;
            box-shadow: 0 4px 20px -2px rgba(15, 23, 42, 0.05);
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 20px;
        }
        .app-hero-main {
            display: flex;
            align-items: center;
            gap: 16px;
        }
        .app-hero-icon {
            width: 48px;
            height: 48px;
            background: linear-gradient(135deg, #eff6ff 0%, #dbeafe 100%);
            border: 1px solid #bfdbfe;
            border-radius: 12px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 24px;
            flex-shrink: 0;
        }
        .app-hero-title {
            font-size: 21px !important;   /* !important 压过 Streamlit 默认 h1 的 44px */
            font-weight: 800;
            color: #0f172a;
            letter-spacing: -0.02em;
            margin: 0;
            padding: 0;
            line-height: 1.3;
        }
        .app-hero-desc {
            font-size: 13px;
            color: #64748b;
            margin-top: 4px;
            font-weight: 500;
        }
        .app-hero-badge {
            background: #eff6ff;
            border: 1px solid #bfdbfe;
            color: #2563eb;
            padding: 8px 18px;
            border-radius: 9999px;
            font-size: 13px;
            font-weight: 700;
            white-space: nowrap;
            flex-shrink: 0;
            box-shadow: 0 2px 4px rgba(37, 99, 235, 0.06);
        }
        /* 手机窄屏:hero 竖向堆叠，标题独占整行不被挤成竖排 */
        @media (max-width: 640px) {
            .app-hero {
                flex-direction: column;
                align-items: flex-start;
                gap: 12px;
                padding: 16px 18px;
            }
            .app-hero-main {
                gap: 12px;
                width: 100%;
            }
            .app-hero-title {
                font-size: 18px !important;   /* 手机再收一号，确保七字一行 */
                white-space: nowrap;
            }
            .app-hero-desc {
                font-size: 12px;
            }
            .app-hero-badge {
                white-space: normal;   /* 徽章移到下方，允许自然换行 */
                align-self: flex-start;
            }
        }

        /* Modern Card Styling */
        .glass-card {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 14px;
            padding: 24px;
            margin-bottom: 20px;
            box-shadow: 0 2px 8px -2px rgba(15, 23, 42, 0.04);
            transition: all 0.2s ease;
        }

        /* Question Badges */
        .badge {
            display: inline-flex;
            align-items: center;
            padding: 3px 9px;
            border-radius: 6px;
            font-size: 11.5px;
            font-weight: 700;
            margin-right: 6px;
        }
        .badge-basic { background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; }
        .badge-comp { background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; }
        .badge-adv { background: #faf5ff; color: #7e22ce; border: 1px solid #e9d5ff; }
        .badge-ch { background: #f8fafc; color: #475569; border: 1px solid #e2e8f0; }
        .badge-tag { background: #fffbeb; color: #b45309; border: 1px solid #fde68a; }
        .badge-wrong { background: #fff1f2; color: #be123c; border: 1px solid #fecdd3; }

        /* Formula & Math Typography */
        .katex, .katex-display {
            font-size: 1.06em !important;
            color: #0f172a !important;
        }

        /* Pitfall & Solution Callout */
        .pitfall-callout {
            background: #fffbeb;
            border-left: 4px solid #f59e0b;
            padding: 14px 18px;
            border-radius: 0 10px 10px 0;
            margin: 12px 0;
            font-size: 13.5px;
            color: #92400e;
            border-top: 1px solid #fef3c7;
            border-right: 1px solid #fef3c7;
            border-bottom: 1px solid #fef3c7;
        }

        /* Radar Matrix Badges */
        .radar-pill {
            display: inline-block;
            padding: 5px 12px;
            border-radius: 8px;
            font-size: 12px;
            margin: 4px;
            font-weight: 600;
        }
        .radar-pill-done {
            background: #ecfdf5;
            color: #047857;
            border: 1px solid #a7f3d0;
        }
        .radar-pill-todo {
            background: #f8fafc;
            color: #64748b;
            border: 1px dashed #cbd5e1;
        }

        /* Streamlit Tab Styles */
        .stTabs [data-baseweb="tab-list"] {
            gap: 8px;
            border-bottom: 2px solid #e2e8f0;
            margin-bottom: 24px;
        }
        .stTabs [data-baseweb="tab"] {
            height: 46px;
            font-weight: 700;
            font-size: 14.5px;
            border-radius: 8px 8px 0 0;
            padding: 0 20px;
            color: #64748b;
        }
        .stTabs [aria-selected="true"] {
            color: #2563eb !important;
        }

        /* Metric Enhancement */
        [data-testid="stMetricValue"] {
            font-family: 'Plus Jakarta Sans', sans-serif !important;
            font-weight: 800 !important;
            color: #0f172a !important;
        }

        /* Question Card Container */
        [data-testid="stVerticalBlockBorderWrapper"] {
            border-radius: 12px !important;
            border-color: #e2e8f0 !important;
            background: #ffffff !important;
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03) !important;
            transition: all 0.2s ease !important;
            margin-bottom: 14px !important;
        }
        [data-testid="stVerticalBlockBorderWrapper"]:hover {
            border-color: #cbd5e1 !important;
            box-shadow: 0 4px 14px -2px rgba(15, 23, 42, 0.05) !important;
        }

        /* BaseWeb Select & Multiselect "No results" / "No options" localization */
        div[data-baseweb="menu"] li[aria-disabled="true"],
        div[data-baseweb="popover"] li[aria-disabled="true"],
        div[data-baseweb="menu"] div[aria-disabled="true"],
        div[data-baseweb="popover"] div[aria-disabled="true"] {
            font-size: 0 !important;
            min-height: 36px !important;
            display: flex !important;
            align-items: center !important;
        }
        div[data-baseweb="menu"] li[aria-disabled="true"]::after,
        div[data-baseweb="popover"] li[aria-disabled="true"]::after,
        div[data-baseweb="menu"] div[aria-disabled="true"]::after,
        div[data-baseweb="popover"] div[aria-disabled="true"]::after {
            content: "暂无匹配结果" !important;
            font-size: 13.5px !important;
            color: #94a3b8 !important;
            font-weight: 500 !important;
            padding: 6px 12px !important;
            display: block !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


inject_modern_theme()


# =========================================================================
# 4. Global Sidebar Controls (Book & Subject & Wrong Book & AI)
# =========================================================================
with st.sidebar:
    st.markdown("### 📚 考研拼好卷系统")

    # 关闭服务按钮
    if st.button("🔴 关闭服务", use_container_width=True, help="点击后停止后台运行的拼卷系统，浏览器页面将断开。"):
        import os
        st.warning("正在关闭服务...")
        try:
            os._exit(0)
        except Exception:
            pass
    st.markdown("---")

    # 1. 优先选择科目（通过 URL 参数 sub 持久化，刷新不丢）
    _subject_options = ["数学一", "数学二", "数学三", "自定义"]
    _default_sub = st.query_params.get("sub", "数学一")
    _subject_idx = _subject_options.index(_default_sub) if _default_sub in _subject_options else 0
    selected_subject_str = st.selectbox(
        "🎯 考研数学科目",
        options=_subject_options,
        index=_subject_idx,
        key="selected_subject_key",
    )
    if st.query_params.get("sub") != selected_subject_str:
        st.query_params["sub"] = selected_subject_str
    if selected_subject_str == "数学一":
        current_subject = SubjectType.MATH_1
    elif selected_subject_str == "数学二":
        current_subject = SubjectType.MATH_2
    elif selected_subject_str == "数学三":
        current_subject = SubjectType.MATH_3
    else:
        current_subject = SubjectType.CUSTOM

    # 先加载题库(含 880 + 真题),再据实际书籍渲染多选
    loader = get_bank_loader(current_subject if current_subject != SubjectType.CUSTOM else SubjectType.MATH_1)
    raw_questions = list(_cached_questions((current_subject if current_subject != SubjectType.CUSTOM else SubjectType.MATH_1).value))

    # 2. 选择参考书籍 (勾选，多选汇聚题库池)。选项来自题库实际书籍,880 置顶。
    # 勾选状态编码进网址 bk1/bk2/bk3(按科目)，下次打开自动恢复上次的选择，不写死默认 880。
    _books_present = {getattr(q, "book", "880") for q in raw_questions}
    available_books = (["880"] if "880" in _books_present else []) + sorted(_books_present - {"880"})
    _BOOK_URL_KEY = {SubjectType.MATH_1: "bk1", SubjectType.MATH_2: "bk2", SubjectType.MATH_3: "bk3"}
    _book_url_key = _BOOK_URL_KEY.get(
        current_subject if current_subject != SubjectType.CUSTOM else SubjectType.MATH_1
    )
    # 书籍↔短码:与位图参数同风格(8=880, z=真题, t=1000题);未知书名回退到名字首字符
    _BOOK_CODE = {"880": "8", "真题2010-2026": "z", "张宇1000题": "t"}

    def _book_to_code(name: str) -> str:
        return _BOOK_CODE.get(name) or (name[:1] if name else "?")

    _code_to_book = {_book_to_code(b): b for b in available_books}

    # 首次渲染本科目时,用网址里的勾选状态给各 checkbox 播种(之后由用户勾选主导)
    _bk_seed_flag = f"_bk_seeded_{current_subject.value}"
    if _bk_seed_flag not in st.session_state:
        st.session_state[_bk_seed_flag] = True
        _incoming_bk = st.query_params.get(_book_url_key) if _book_url_key else None
        if _incoming_bk is not None:
            # 网址有记录 → 严格按它恢复(空串 = 上次一本都没勾,也如实恢复)
            _restored = {_code_to_book[c] for c in _incoming_bk if c in _code_to_book}
            for b in available_books:
                st.session_state[f"bk_cb_{current_subject.value}_{b}"] = (b in _restored)
        else:
            # 无记录(全新访客)→ 全部勾上,让人一眼看到题库全貌
            for b in available_books:
                st.session_state[f"bk_cb_{current_subject.value}_{b}"] = True

    st.markdown("📚 **选择参考书籍**")
    # 侧栏宽度有限,竖排一行一本 —— 分列会把书名截断成「张宇1…」
    selected_books = []
    for _bk in available_books:
        if st.checkbox(_bk, key=f"bk_cb_{current_subject.value}_{_bk}"):
            selected_books.append(_bk)
    if not selected_books:
        st.caption("⚠️ 未勾选任何书籍，组卷与题库页将无题可用。")

    # 勾选状态写回网址(顺序按 available_books,保证同一组合编码稳定)
    if _book_url_key:
        _bk_code = "".join(_book_to_code(b) for b in available_books if b in selected_books)
        if st.query_params.get(_book_url_key) != _bk_code:
            st.query_params[_book_url_key] = _bk_code

    current_books_str = "、".join(selected_books) if selected_books else "未选择书籍"

    all_questions = [q for q in raw_questions if getattr(q, "book", "880") in selected_books]

    # 动态提炼章节结构，彻底避免写死任何固定参考书的章节划分与数量
    loaded_chapters = []
    seen_ch = set()
    for q in all_questions:
        if q.chapter and q.chapter not in seen_ch:
            seen_ch.add(q.chapter)
            loaded_chapters.append(q.chapter)
    default_target_chapters = set(loaded_chapters)

    # 科目变更监听与右侧试卷状态自动重置
    if "last_selected_subject" not in st.session_state:
        st.session_state.last_selected_subject = selected_subject_str
    elif st.session_state.last_selected_subject != selected_subject_str:
        st.session_state.last_selected_subject = selected_subject_str
        st.session_state.current_paper_p1 = None
        st.session_state.current_bundle_p1 = None

    # 根据当前科目自动挂载专属错题本（数一/数二/数三相互独立隔离）
    active_sub = current_subject if current_subject != SubjectType.CUSTOM else SubjectType.MATH_1
    state_mgr = StateManager(username=current_user_param, subject=active_sub)
    # 注入本科目题库里的证明题题号集合（每日错题/错题池降权用；错题本视图不经过此集合，不降权）
    try:
        state_mgr.set_proof_ids(
            _cached_proof_ids(active_sub.value),
            _cached_capped_proof_ids(active_sub.value),
        )
    except Exception as _e:
        import logging as _lg
        _lg.getLogger("pinpaper.app").warning("proof_ids 注入失败: %s", _e)

    # P1-7 使用日志：每次判分追加一行 logs/usage.jsonl（只记不改，失败静默）
    def _log_usage(qid: str, kind: str, src: str, stage=None, ms=None):
        try:
            import json as _ju, time as _tu
            os.makedirs("logs", exist_ok=True)
            rec = {"ts": _tu.strftime("%Y-%m-%dT%H:%M:%S"), "qid": qid,
                   "kind": kind, "src": src}
            if stage is not None:
                rec["stage"] = stage
            if ms is not None:
                rec["ms"] = ms
            with open(os.path.join("logs", "usage.jsonl"), "a", encoding="utf-8") as _f:
                _f.write(_ju.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # P0-4 统一判分入口：三处页面共用，只返回事实不碰 UI
    def apply_grade(qid: str, ok: bool, src: str) -> dict:
        """统一判分：pop _seen → 调 state_mgr → 返回事实 dict。
        UI 反馈（flash/rerun/列表移除）由各页面包装函数处理。
        src: "wrongbook" | "daily" | "review" | "exam"
        kind: "correct" | "wrong" | "missing" | "dup" | "save_fail"
        """
        assert src in {"wrongbook", "daily", "review", "exam"}, f"unknown src: {src!r}"
        import time as _t_ag
        _t0 = st.session_state.pop(f"_seen_{qid}", _t_ag.time())
        rec = state_mgr.wrong_questions.get(qid)
        if rec is None:
            _log_usage(qid, "missing", src, stage=None, ms=int((_t_ag.time() - _t0) * 1000))
            return {"qid": qid, "ok": ok, "src": src, "was_due": False,
                    "changed": False, "save_ok": False, "stage": None, "next": None, "left": None}
        was_due = _is_due_today(rec, state_mgr._today())
        prev_next = rec.next_review_at if rec else None
        facts = {"qid": qid, "ok": ok, "src": src, "was_due": was_due,
                 "changed": False, "save_ok": True, "stage": None, "next": None}

        if src == "daily":
            facts["save_ok"] = bool(state_mgr.finish_daily_review(qid, ok))
            facts["changed"] = facts["save_ok"]
        else:
            if ok:
                r = state_mgr.record_review_result(qid, correct=True)
                nxt = state_mgr.wrong_questions.get(qid)
                facts["changed"] = (r is True) or (nxt is not None and nxt.next_review_at != prev_next)
            else:
                _before_cnt = rec.wrong_count if rec else 0   # 必须在调用前取：increment 会原地改同一对象
                cnt = state_mgr.increment_wrong_count(qid)
                nxt = state_mgr.wrong_questions.get(qid)
                # 幂等重复时 increment 只返回当前 wrong_count 不推进，必须比较前后值才算"真变更"
                facts["changed"] = (cnt is not None and cnt > _before_cnt) or (nxt is not None and nxt.next_review_at != prev_next)

        rec2 = state_mgr.wrong_questions.get(qid)
        facts["stage"] = getattr(rec2, "review_stage", None)
        facts["next"] = getattr(rec2, "next_review_at", None)
        facts["left"] = state_mgr.get_due_wrong_count(valid_ids=_ids_of(raw_questions)) if (was_due and facts["changed"]) else None

        # 统一日志：只在真变更时记 correct/wrong；幂等重复记 dup（不灌周报判分次数）；
        # 落盘失败单记 save_fail，避免和"重复点击"混为一谈、掩盖真实故障
        if facts["changed"]:
            _log_usage(qid, "correct" if ok else "wrong", src,
                       stage=facts["stage"],
                       ms=int((_t_ag.time() - _t0) * 1000))
        elif not facts["save_ok"]:
            _log_usage(qid, "save_fail", src, stage=facts["stage"],
                       ms=int((_t_ag.time() - _t0) * 1000))
        else:
            _log_usage(qid, "dup", src, stage=facts["stage"],
                       ms=int((_t_ag.time() - _t0) * 1000))
        return facts


    # 状态不可信,所有写操作被 state_manager 拒绝;保存失败也记录 _last_save_error。
    # 两者都必须在 UI 顶部强提示用户,否则用户无感知地以为在正常刷题,实际进度
    # 不会保存(静默丢失红线)。
    if getattr(state_mgr, "_load_failed", False):
        st.error(
            "⚠️ 数据文件异常：已进入**只读保护模式**，本次操作不会保存！\n\n"
            "损坏/缺失的原始文件已被自动备份（同目录下 `.corrupt.*` 文件）。\n\n"
            "请先恢复备份：找到 `user_data/wrong_notebook_*.corrupt.*.json`，"
            "重命名为 `wrong_notebook_local_数学二.json` 后**重启系统**；"
            "或联系维护人员处理。恢复前请勿继续刷题，避免误以为进度已保存。"
        )
    elif getattr(state_mgr, "_last_save_error", ""):
        st.error(
            f"⚠️ 数据保存失败：{state_mgr._last_save_error}\n\n"
            "刚才的操作**可能没有写入磁盘**。请勿刷新/关闭页面，稍后重试；"
            "若反复失败，请检查磁盘空间与 `user_data` 目录权限。"
        )

    # URL 位图：每科目一个查询参数键，可在同一网址里并存三科错题状态
    URL_SUBJECT_KEY = {
        SubjectType.MATH_1: "d1",
        SubjectType.MATH_2: "d2",
        SubjectType.MATH_3: "d3",
    }
    url_data_key = URL_SUBJECT_KEY.get(active_sub)
    # seen 位图参数键(已抽过的题),与错题位图 d1/d2/d3 独立并存
    URL_SEEN_KEY = {SubjectType.MATH_1: "n1", SubjectType.MATH_2: "n2", SubjectType.MATH_3: "n3"}
    url_seen_key = URL_SEEN_KEY.get(active_sub)
    # 位图 canonical 列表锁定到具体书籍(880),独立于科目里是否还有别的书。
    # 880 的题号列表/顺序/签名恒定 → 880 旧 URL 永不失效(真题接入不影响)。
    URL_BITMAP_BOOK = "880"
    canonical_ids = loader.canonical_ids(book=URL_BITMAP_BOOK)
    # 真题(第二本书)独立位图参数,锚定真题自己的 canonical,与 880 的 d/n 完全隔离。
    ZHENTI_BOOK = "真题2010-2026"
    URL_ZHENTI_KEY = {SubjectType.MATH_1: "z1", SubjectType.MATH_2: "z2", SubjectType.MATH_3: "z3"}
    URL_ZHENTI_SEEN_KEY = {SubjectType.MATH_1: "zn1", SubjectType.MATH_2: "zn2", SubjectType.MATH_3: "zn3"}
    url_zhenti_key = URL_ZHENTI_KEY.get(active_sub)
    url_zhenti_seen_key = URL_ZHENTI_SEEN_KEY.get(active_sub)
    zhenti_canonical = loader.canonical_ids(book=ZHENTI_BOOK)
    # 张宇1000题(第三本书)独立位图参数 t/tn,锚定自己的 canonical,与 880 的 d/n、真题的 z/zn 全隔离。
    # 新参数名 → 旧链接没有 t/tn 即空集,880/真题 签名与恢复逻辑完全不受影响。
    BOOK_1000 = "张宇1000题"
    URL_1000_KEY = {SubjectType.MATH_1: "t1", SubjectType.MATH_2: "t2", SubjectType.MATH_3: "t3"}
    URL_1000_SEEN_KEY = {SubjectType.MATH_1: "tn1", SubjectType.MATH_2: "tn2", SubjectType.MATH_3: "tn3"}
    url_1000_key = URL_1000_KEY.get(active_sub)
    url_1000_seen_key = URL_1000_SEEN_KEY.get(active_sub)
    canonical_1000 = loader.canonical_ids(book=BOOK_1000)

    # 首次进入本科目且网址带错题码时，从 URL 恢复（无后端跨设备恢复）
    if url_data_key and current_subject != SubjectType.CUSTOM:
        restore_flag = f"_url_restored_{active_sub.value}"
        if restore_flag not in st.session_state:
            st.session_state[restore_flag] = True
            incoming_code = st.query_params.get(url_data_key)
            if incoming_code:
                n_restored, restore_status = state_mgr.apply_url_code(incoming_code, canonical_ids)
                if restore_status == "stale":
                    st.session_state["_url_restore_stale"] = active_sub.value
                elif restore_status == "conflict":
                    # DS 终审4 高危-1:URL 未覆盖本地独有错题,整体替换会静默丢失,已拒绝。
                    st.session_state["_url_restore_conflict"] = active_sub.value
                elif restore_status == "save_failed":
                    st.session_state["_url_restore_save_failed"] = active_sub.value
            # 真题错题码:merge=True 合并,不覆盖上面恢复的 880 错题(题号不撞)
            incoming_zt = st.query_params.get(url_zhenti_key) if url_zhenti_key else None
            if incoming_zt and zhenti_canonical:
                state_mgr.apply_url_code(incoming_zt, zhenti_canonical, merge=True)
            # 恢复"已抽过题"(seen)——与错题码独立,合并进本地累积集合
            incoming_seen = st.query_params.get(url_seen_key) if url_seen_key else None
            if incoming_seen:
                state_mgr.apply_seen_url_code(incoming_seen, canonical_ids)
            # 真题 seen(apply_seen 本就是并集合并,天然安全)
            incoming_zt_seen = st.query_params.get(url_zhenti_seen_key) if url_zhenti_seen_key else None
            if incoming_zt_seen and zhenti_canonical:
                state_mgr.apply_seen_url_code(incoming_zt_seen, zhenti_canonical)
            # 1000题错题码:同真题,merge=True 合并(题号与 880/真题 不撞)
            incoming_1k = st.query_params.get(url_1000_key) if url_1000_key else None
            if incoming_1k and canonical_1000:
                state_mgr.apply_url_code(incoming_1k, canonical_1000, merge=True)
            # 1000题 seen
            incoming_1k_seen = st.query_params.get(url_1000_seen_key) if url_1000_seen_key else None
            if incoming_1k_seen and canonical_1000:
                state_mgr.apply_seen_url_code(incoming_1k_seen, canonical_1000)

    # URL 试卷码：记住上次生成的是哪几道题（不含组卷配置），做完后跨设备查阅答案。
    # 每科目一个参数键 q1/q2/q3。当右侧无当前试卷时（首次进入 / 切科目回来）从 URL 恢复。
    PAPER_URL_KEY = {SubjectType.MATH_1: "q1", SubjectType.MATH_2: "q2", SubjectType.MATH_3: "q3"}
    paper_url_key = PAPER_URL_KEY.get(active_sub)
    if paper_url_key and current_subject != SubjectType.CUSTOM and not st.session_state.get("current_paper_p1"):
        # 优先从 URL 的 q 码恢复（跨设备）；无 q 码时回退到本地文件里"上次生成的卷"（本地重开）
        papers_qids: list[list[str]] = []
        pcode = st.query_params.get(paper_url_key)
        if pcode:
            decoded, pstatus = StateManager.decode_papers_code(pcode, canonical_ids)
            if pstatus == "ok" and decoded:
                papers_qids = decoded
        if not papers_qids and state_mgr.last_papers_qids:
            # 本地存档；过滤当前题库仍存在的题号，避免题库变动后错位
            valid = set(canonical_ids)
            papers_qids = [[q for q in p if q in valid] for p in state_mgr.last_papers_qids]
            papers_qids = [p for p in papers_qids if p]
        if papers_qids:
            def _rebuild_paper(qids: list[str], idx: int, total: int) -> PaperItem:
                qs = [loader.questions_by_id[q] for q in qids if q in loader.questions_by_id]
                label = f"（{chr(65 + idx)}卷）" if total > 1 else ""
                # 混合卷特征：22 题里至少 10 道模拟题 + 4 道真题解答题；
                # 只靠"有没有 year"会误判偶然混了一两道真题的普通卷。
                _sim_n = sum(1 for q in qs if not str(getattr(q, "year", "")).isdigit())
                _real_sol_n = sum(
                    1 for q in qs
                    if q.question_type == QuestionType.SOLUTION
                    and str(getattr(q, "year", "")).isdigit()
                )
                _is_mix = len(qs) == 22 and _sim_n >= 10 and _real_sol_n >= 4
                return PaperItem(
                    title=(
                        f"考研数学{active_sub.value} 全真模考（选填模拟 · 大题真题）{label}"
                        if _is_mix else f"上次生成的{active_sub.value}试卷{label}"
                    ),
                    paper_id=(
                        f"MIX-{active_sub.value}-RESTORED-{idx}" if _is_mix
                        else f"RESTORED-{active_sub.value}-{idx}"
                    ),
                    subject=active_sub,
                    mode=PaperMode.MIX_SIM_REAL if _is_mix else PaperMode.CUSTOM,
                    questions=qs,
                )
            built = [_rebuild_paper(q, i, len(papers_qids)) for i, q in enumerate(papers_qids) if q]
            if len(built) == 1:
                st.session_state.current_paper_p1 = built[0]
                st.session_state.current_bundle_p1 = None
            elif len(built) > 1:
                st.session_state.current_bundle_p1 = PaperBundle(
                    bundle_id=f"RESTORED-{active_sub.value}",
                    title=f"上次生成的{active_sub.value}联考套卷",
                    subject=active_sub,
                    papers=built,
                )
                st.session_state.current_paper_p1 = built[0]

    # 当前科目的活跃错题池与历史错题池计算
    active_wrong_ids = state_mgr.get_active_wrong_question_ids()
    all_wrong_ids = state_mgr.get_all_wrong_question_ids()
    subject_active_wrong_pool = [q for q in all_questions if q.id in active_wrong_ids]
    subject_wrong_pool = subject_active_wrong_pool
    subject_wrong_count = len(subject_active_wrong_pool)
    past_wrong_count = len([q for q in all_questions if q.id in all_wrong_ids and not state_mgr.is_in_active_pool(q.id)])
    repeated_wrong_count = sum(1 for q in subject_active_wrong_pool if state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)

    # 极速响应回调函数 (基于 on_click 单程更新，彻底消除双重刷新卡顿)
    def cb_toggle_wrong(qid: str):
        state_mgr.toggle_wrong_question(qid)

    def cb_remove_wrong(qid: str):
        state_mgr.remove_wrong_question(qid)

    def _is_due_today(rec, _td=None) -> bool:
        """公共判定：记录是否属于"今日到期"池（is_active 且 wrong_count>0 且到期日<=今天）。
        供做题回调与"移入历史错题"入口共用，避免口径重复定义。
        注意：本判定只负责"到期与否"，不校验题库成员资格（valid_ids）——
        与 get_due_wrong_count(valid_ids=...) 的"池成员"口径正交，二者分开是合理设计。"""
        if rec is None:
            return False
        _td = _td or state_mgr._today()
        return rec.is_active_in_pool and rec.wrong_count > 0 and state_mgr._due_date(rec, _td) <= _td

    def cb_archive_to_history(qid: str):
        # 移入历史=判定已掌握：is_active_in_pool 置 False → 同样使"今日到期"减 1，
        # 与做题做对入口的口径一致，补即时反馈避免用户困惑"数字怎么自己变了"。
        rec = state_mgr.wrong_questions.get(qid)
        if rec is None:
            st.toast("⚠️ 记录不存在")
            return
        _was_due = _is_due_today(rec)
        state_mgr.mark_solved_correctly(qid)
        if _was_due:
            _left = state_mgr.get_due_wrong_count(valid_ids=_ids_of(_pic_all))
            st.toast(f"✅ 已移入历史错题，今日到期剩余 {_left} 题")
        else:
            st.toast("✅ 已移入历史错题")

    def cb_reactivate_wrong(qid: str):
        state_mgr.reactivate_to_pool(qid)

    def cb_inc_wrong(qid: str, delta: int = 1):
        state_mgr.increment_wrong_count(qid, delta=delta)

    st.markdown("---")
    st.markdown("### 📕 错题本画像")
    st.caption("统计全量题库（880 + 真题 + 1000题）的错题，与「每日错题」模块口径一致；下方套卷与清单仍按当前勾选书籍统计。")
    # 画像统计统一采用全量题库口径(raw_questions, 含真题/1000题), 与"每日错题"模块一致;
    # 避免仅统计当前勾选书籍时, 真题错题的复习进度无法反映到画像数字上。
    _pic_all = raw_questions
    _pic_active_pool = [q for q in _pic_all if q.id in active_wrong_ids]
    _pic_active_count = len(_pic_active_pool)
    _pic_past_count = len(
        [q for q in _pic_all if q.id in all_wrong_ids and not state_mgr.is_in_active_pool(q.id)]
    )
    _pic_stubborn_count = sum(1 for q in _pic_active_pool if state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)
    sb_c1, sb_c2 = st.columns(2)
    with sb_c1:
        st.metric(
            label="🎯 待练错题",
            value=f"{_pic_active_count} 题",
        )
    with sb_c2:
        st.metric(
            label="🏆 历史错题",
            value=f"{_pic_past_count} 题",
        )

    st.metric(
        label="🔥 顽固错题",
        value=f"{_pic_stubborn_count} 题",
    )

    @st.fragment(run_every=30.0)
    def _render_due_metric():
        # 每 30 秒（run_every 轮询间隔）自动重算"今日到期"数：做完一题(无论做对/做错)该题被推到明天或更久，
        # 不再属于今日到期 → 数字自动减 1；跳过/没做只把 next_review_at 拉回今天，数字不变。
        _due_now = state_mgr.get_due_wrong_count(valid_ids=_ids_of(_pic_all))
        st.metric(
            label="⏰ 今日到期（艾宾浩斯）",
            value=f"{_due_now} 题",
            help="按 1/2/4/7/15/30 天抗遗忘曲线，今天该复习的错题数（全量题库口径，含真题与1000题）。",
        )
    _render_due_metric()

    if subject_wrong_count > 0 or past_wrong_count > 0:
        if st.button("🗑️ 清空所有错题记录", use_container_width=True):
            state_mgr.clear_all_wrong()
            st.success("已清空错题记录！")
            st.rerun()

    if st.session_state.get("_url_restore_stale") == active_sub.value:
        st.warning("⚠️ 网址中的错题码与当前题库版本不匹配（题库已更新），未自动恢复，以本地记录为准。")
    if st.session_state.get("_url_restore_conflict") == active_sub.value:
        st.warning(
            "⚠️ 网址中的错题码未包含你本地的全部错题（本机数据比链接更新），"
            "为避免静默丢失，**未用链接覆盖本地错题**，以本地记录为准。"
        )
    if st.session_state.get("_url_restore_save_failed") == active_sub.value:
        st.error("⚠️ 错题恢复未能写入磁盘（保存失败），本次恢复未持久化，请检查磁盘后重试。")

    if IS_CLOUD:
        st.markdown(
            "⚠️ **必须保存本页链接！** 你的错题记录**与上次生成的试卷**都已编码进当前网址（连同 AI 服务商 / 模型）。"
            "本服务运行在云端，**不保存你的数据**——一旦关闭页面又没存下这条链接，"
            "**错题记录和试卷将永久丢失且无法找回**。请立刻【收藏本页】或复制网址存好，换设备时打开它即可恢复。"
            "（API Key 出于安全不写入网址。）另建议定期用下方【导出错题本备份】再存一份 JSON。"
        )
    else:
        st.caption(
            "🔗 错题记录**与上次生成的试卷**已自动保存在本机文件，重开本页即在，无需记链接。"
            "该网址也编码了你的错题、试卷与 AI 配置，复制它可在其他设备恢复（API Key 不写入网址）。"
        )

    st.markdown("---")
    st.markdown("### 🤖 AI 名师答疑")

    preset_providers = {
        "DeepSeek": ("https://api.deepseek.com", "deepseek-chat"),
        "DeepSeek-R1": ("https://api.deepseek.com", "deepseek-reasoner"),
        "SiliconFlow": ("https://api.siliconflow.cn/v1", "deepseek-ai/DeepSeek-V3"),
        "OpenAI": ("https://api.openai.com/v1", "gpt-4o"),
        "通义千问": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
        "智谱清言": ("https://open.bigmodel.cn/api/paas/v4", "glm-4-flash"),
        "Ollama 本地": ("http://localhost:11434/v1", "llama3"),
        "自定义": ("", ""),
    }

    # 首次进入时用网址里保存的 Base URL / Model 作为初值（Key 永不进 URL）
    if "_ai_cfg_seeded" not in st.session_state:
        st.session_state["_ai_cfg_seeded"] = True
        st.session_state.setdefault("ai_base_url", st.query_params.get("au") or os.getenv("OPENAI_BASE_URL", "https://api.deepseek.com"))
        st.session_state.setdefault("ai_model", st.query_params.get("am") or "deepseek-chat")

    # 切换预设服务商时，自动带出其 Base URL 与 Model（自定义不覆盖已填内容）
    def _apply_provider_preset():
        url, model = preset_providers.get(st.session_state.get("ai_provider"), ("", ""))
        if url:
            st.session_state["ai_base_url"] = url
        if model:
            st.session_state["ai_model"] = model

    _provider_options = list(preset_providers.keys())
    _default_provider = st.query_params.get("ap", "DeepSeek")
    _provider_idx = _provider_options.index(_default_provider) if _default_provider in _provider_options else 0
    selected_provider = st.selectbox(
        "服务提供商",
        options=_provider_options,
        index=_provider_idx,
        key="ai_provider",
        on_change=_apply_provider_preset,
        help="选择预设提供商或选择自定义以连接任意兼容 OpenAI 规范的大模型 API。",
    )
    if st.query_params.get("ap") != selected_provider:
        st.query_params["ap"] = selected_provider

    user_api_url = st.text_input(
        "API Base URL",
        key="ai_base_url",
        help="大模型 API Base URL（例如 https://api.deepseek.com 或 https://api.openai.com/v1）。",
    )
    # 首次进入时从本地文件恢复 API Key（不写入 URL，仅存本机）
    if "_api_key_seeded" not in st.session_state:
        st.session_state["_api_key_seeded"] = True
        _saved_cfg = load_ai_config()
        _saved_key = _saved_cfg.get("api_key", "")
        _env_key = os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY", "")
        st.session_state["ai_api_key"] = _saved_key or _env_key

    user_api_key = st.text_input(
        "API Key",
        key="ai_api_key",
        type="password",
        help="API Key 保存在本机 user_data/ai_config.json，刷新页面不丢失；出于安全不写入网址。",
    )
    # API Key 变化时自动保存到本地文件
    if user_api_key:
        _cfg = load_ai_config()
        if _cfg.get("api_key", "") != user_api_key:
            _cfg["api_key"] = user_api_key
            save_ai_config(_cfg)
    user_model_name = st.text_input(
        "Model 模型名称",
        key="ai_model",
        help="调用的模型名称（例如 deepseek-chat, gpt-4o, qwen-plus 等）。",
    )

    # ===== 审核模型配置（DeepSeek 独立入口：AI 解析生成后独立审核，与答疑/生成 Key 相互独立）=====
    with st.container():
        st.markdown("#### 🔍 审核模型配置（AI 解析审核）")
        _rv_cfg0 = load_ai_config()
        if "_rv_seeded" not in st.session_state:
            st.session_state["_rv_seeded"] = True
            st.session_state.setdefault("rv_base_url", _rv_cfg0.get("review_base_url") or "https://api.deepseek.com")
            st.session_state.setdefault("rv_model", _rv_cfg0.get("review_model") or "deepseek-chat")
            if not st.session_state.get("rv_api_key"):
                st.session_state["rv_api_key"] = _rv_cfg0.get("review_api_key", "")
        _rv_url = st.text_input(
            "审核 API Base URL",
            key="rv_base_url",
            help="审核模型 API Base URL（默认 DeepSeek https://api.deepseek.com）。",
        )
        _rv_key = st.text_input(
            "审核 API Key",
            key="rv_api_key",
            type="password",
            help="审核模型 API Key，保存到 user_data/ai_config.json 的 review_api_key 字段，刷新不丢失。",
        )
        _rv_model = st.text_input(
            "审核 Model 模型名称",
            key="rv_model",
            help="审核调用的模型名称（例如 deepseek-chat）。",
        )
        # 审核配置变化时自动保存（与上方答疑 Key 同模式：非空才写，避免误清空）
        if _rv_key:
            _rc = load_ai_config()
            _rv_need = False
            if _rc.get("review_api_key", "") != _rv_key:
                _rc["review_api_key"] = _rv_key
                _rv_need = True
            if _rc.get("review_base_url", "") != (_rv_url or "").strip():
                _rc["review_base_url"] = (_rv_url or "").strip()
                _rv_need = True
            if _rc.get("review_model", "") != (_rv_model or "").strip():
                _rc["review_model"] = (_rv_model or "").strip()
                _rv_need = True
            if _rv_need:
                save_ai_config(_rc)

    # ===== API Key 健康检查（缓存加固配套：进入页面惰性探测，TTL 5 分钟防重复打；并行探测两个配置）=====
    # 只查在用配置：生成（solution_* Claude 中转）与审核（review_* DeepSeek）；双模型未配置时兜底查侧边栏 Key。
    # 结果存 session_state（跨 rerun 保留）+ ai_health 内部 TTL 缓存（跨调用去重），"重新检测"按钮 force 重探。
    with st.container():
        st.markdown("#### 🔑 API 状态")
        _health_cfg = load_ai_config()
        _health_targets = []
        if _health_cfg.get("solution_api_key") and _health_cfg.get("solution_base_url"):
            _health_targets.append(("生成模型 Claude", _health_cfg["solution_api_key"],
                                    _health_cfg["solution_base_url"],
                                    _health_cfg.get("solution_model") or "claude-sonnet-4-5-20250929"))
        if _health_cfg.get("review_api_key") and _health_cfg.get("review_base_url"):
            _health_targets.append(("审核模型 DeepSeek", _health_cfg["review_api_key"],
                                    _health_cfg["review_base_url"],
                                    _health_cfg.get("review_model") or "deepseek-chat"))
        if not _health_targets and user_api_key:
            _health_targets.append(("侧边栏 Key", user_api_key, user_api_url, user_model_name))

        # ===== 今日 AI 消耗（本地成本日志，0 API 开销）=====
        try:
            from pathlib import Path
            import datetime as _dt
            import json as _json
            _log_p = Path(__file__).resolve().parent / "user_data" / "ai_cost_log.json"
            if _log_p.exists():
                _log = _json.loads(_log_p.read_text(encoding="utf-8"))
                _today = _dt.date.today().strftime("%Y-%m-%d")
                _t = [e for e in _log if (e.get("ts") or "").startswith(_today)]
                if _t:
                    _req = len(_t)
                    _pt = sum(int(e.get("pt") or 0) for e in _t)
                    _ct = sum(int(e.get("ct") or 0) for e in _t)
                    _fail = sum(1 for e in _t if not e.get("ok"))
                    st.markdown(
                        f"#### 📊 今日 AI 消耗\\n"
                        f"`{_req}` 次请求 · 输入 `{_pt:,}` / 输出 `{_ct:,}` tokens"
                        + (f" · ⚠️ `{_fail}` 次失败" if _fail else "")
                    )
        except Exception:
            pass
        if not _health_targets:
            st.caption("未配置 API Key，AI 解析功能不可用。")
        else:
            # 后台探测：主脚本 0 等待（结果由 fragment 轮询自动显示，不阻塞任何 rerun；
            # key/base/model 变化时自动重探）
            for _label, _k, _b, _m in _health_targets:
                _skey = f"_health_{_label}"
                _ent = _bg_health.get(_skey)
                if _ent is None or _ent.get("fp") != _health_fp(_k, _b, _m):
                    # key/base/model 变化 → force 重探（绕过 ai_health TTL 缓存，防止旧指纹误命中）
                    _start_bg_probe(_skey, _k, _b, _m, force=(_ent is not None))
            render_health_panel(_health_targets)
        st.markdown("---")

        # P0-5: 最近错误日志（折叠显示）
        try:
            from core.safe import read_recent_errors
            _errs = read_recent_errors(3)
            if _errs:
                with st.expander(f"⚠️ 最近错误（{len(_errs)}）", expanded=False):
                    for _e in _errs:
                        st.code(_e[:500], language="text")
        except Exception:
            pass


# =========================================================================
# 5. Top Modern Hero Header
# =========================================================================
st.markdown(
    f"""
    <div class="app-hero">
        <div class="app-hero-main">
            <div class="app-hero-icon">📚</div>
            <div>
                <h1 class="app-hero-title">考研拼好卷系统</h1>
                <div class="app-hero-desc">跨题库精准拼卷 · 经典书目穿透 · 错题靶向攻坚 · 智能自适应组卷</div>
            </div>
        </div>
        <div class="app-hero-badge">
            📚 {current_books_str} · 🔥 {current_subject.value} · {len(loaded_chapters)} 章 · {len(all_questions)} 题
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)


# =========================================================================
# 6. Three Core Workspaces (Tabs)
# =========================================================================
# 惰性模块导航（替代 st.tabs）：st.tabs 每次全量 rerun 会执行全部 5 个 tab 内容，
# 导致刷新页面要渲染所有模块而卡顿。segmented_control + if/elif 只渲染激活模块，
# 其余模块点开才渲染 —— 首屏成本降到约 1/5。
_WS_OPTIONS = ["🎯 智能拼好卷", "🏷️ 题库逐题标错", "📕 我的错题本", "📈 全科考点雷达", "📅 每日错题", "🧭 复盘 · 薄弱章节"]
st.session_state.setdefault("active_ws", _WS_OPTIONS[0])
# 历史会话可能停留在已删除的模块（如旧的「🔍 答案校对」），
# 非法值会让 segmented_control 不匹配任何 elif 分支导致整页空白，这里强制回默认。
if st.session_state.get("active_ws") not in _WS_OPTIONS:
    st.session_state["active_ws"] = _WS_OPTIONS[0]
active_module = st.segmented_control(
    "模块导航",
    options=_WS_OPTIONS,
    key="active_ws",
    label_visibility="collapsed",
) or "🎯 智能拼好卷"  # 点击已选中项可能返回 None，兜底回默认模块，防页面空白


# -------------------------------------------------------------------------
# WORKSPACE 1: 智能拼好卷大厅 (核心组卷与刷题，默认以错题组卷)
# -------------------------------------------------------------------------
# -------------------------------------------------------------------------
# 章节归一：题库里混着「第15章 微分方程」「第8章 相似理论」
# 「第12章 一元函数积分学的应用(三)--物理应用」等旧命名，统一并到李林 880 的十二章。
# 关键词顺序敏感：二次型/相似要先于矩阵，积分学要先于微分学。
# -------------------------------------------------------------------------

_WB_CARD_CSS = """
<style>
.wb-hd{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 6px 0;}
.wb-pill{font-size:12px;line-height:1.7;padding:1px 9px;border-radius:999px;font-weight:600;white-space:nowrap;}
.wb-red{background:#fee2e2;color:#b91c1c;}
.wb-orange{background:#ffedd5;color:#c2410c;}
.wb-blue{background:#e0f2fe;color:#0369a1;}
.wb-grey{background:#f1f5f9;color:#475569;}
.wb-gold{background:#fef3c7;color:#92400e;}
.wb-qid{font-family:ui-monospace,Consolas,monospace;font-weight:700;font-size:15px;color:#0f172a;}
.wb-meta{font-size:13px;color:#64748b;}
.wb-kpi{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:8px 0 16px;}
.wb-kpi-card{background:#fff;border:1px solid #e6eaf0;border-radius:14px;padding:11px 14px;box-shadow:0 1px 2px rgba(16,24,40,.04);}
.wb-kpi-warm{border-left:3px solid #f59e0b;}
.wb-kpi-hot{border-left:3px solid #ef4444;}
.wb-kpi-cool{border-left:3px solid #10b981;}
.wb-kpi-k{font-size:12px;color:#64748b;font-weight:600;margin-bottom:2px;}
.wb-kpi-v{font-size:26px;font-weight:800;color:#0f172a;line-height:1.2;}
.wb-kpi-s{font-size:11px;color:#94a3b8;margin-top:2px;}
[class*="st-key-wbcard-"],[class*="st-key-dcard-"],[class*="st-key-rvcard-"]{background:#fff;
  border:1px solid #e9edf3;border-radius:14px;padding:14px 16px 6px 16px;margin:2px 0 12px 0;
  box-shadow:0 1px 2px rgba(16,24,40,.04);transition:box-shadow .16s ease,border-color .16s ease;}
[class*="st-key-wbcard-"]:hover,[class*="st-key-dcard-"]:hover,[class*="st-key-rvcard-"]:hover{
  box-shadow:0 6px 18px rgba(16,24,40,.08);border-color:#d5dde8;}
@media (max-width:900px){.wb-kpi{grid-template-columns:repeat(2,minmax(0,1fr));}}
</style>
"""
# 卡片/药丸/指标卡的样式必须全局注入：错题本、每日错题、复盘三处共用同一套类名。
st.markdown(_WB_CARD_CSS, unsafe_allow_html=True)

# ---- 方法簇索引（复盘用）：{qid: "03-积分-变限积分求导"}，由离线规则分类器生成 ----
_KP_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "题库资料", "真题数学二", "metadata", "_kp_index.json")

# 重点错题白名单：簇名 -> (单簇真题上限, 单簇非真题上限)
# 依据 2010-2026 数二真题频次 + 考纲梯队（DS+Claude 2026-11-14 三审定稿）。
# 唯一来源：选题（4100 段）与渲染分组排序（4548 段）都引用这一份，避免两处漂移。
_FOCUS_KP_CAP = {
    # 高数 · 极限
    "01-未定式与等价替换": (3, 2),
    "01-数列极限与单调有界": (3, 2),
    "01-连续与间断点": (2, 2),       # 真题 6 道，小题高频
    # 高数 · 一元微分（导数计算 + 单调/极值/凹凸/渐近线是真题 Top 频簇）
    "02-导数定义与可导性": (2, 2),
    "02-复合隐函数参数方程求导": (2, 2),
    "02-凹凸拐点与渐近线": (3, 2),
    "02-单调性与极值最值": (2, 2),
    # 高数 · 一元积分
    "03-定积分计算与对称性": (3, 2),
    "03-面积体积弧长旋转体": (3, 2),
    "03-反常积分敛散": (2, 2),
    "03-积分不等式与估值": (2, 2),   # 真题 7 道，多为比较大小/估值，非证明题
    "03-物理应用": (1, 1),          # 第三梯队：降级簇
    # 高数 · 多元微分（数二：偏导/全微分/复合隐函数/极值）
    "04-偏导与全微分": (2, 2),
    "04-复合与隐函数求导": (2, 2),
    "04-极值与条件极值": (2, 2),
    # 高数 · 二重积分
    "05-直角坐标计算": (3, 2),
    "05-极坐标换元": (3, 2),
    # 高数 · 微分方程
    "06-一阶方程": (2, 2),
    "06-二阶常系数": (3, 2),
    "06-几何与物理应用": (1, 1),     # 应用题降级簇
    # 线代
    "08-秩": (2, 2),
    "08-矩阵运算与幂": (2, 2),       # 矩阵幂/伴随，线代小题高频
    "08-初等变换与分块": (2, 2),     # 分块矩阵/初等变换，线代小题高频
    "09-相关性与秩": (2, 2),
    "10-通解结构": (2, 2),
    "11-特征值与特征向量": (2, 2),   # 真题 10 道，与相似对角化解题强相关
    "11-相似对角化": (3, 2),
    "12-正交变换化标准形": (2, 2),
    "12-标准形与规范形": (2, 2),
}

# 分类纠错（_kp_index.json 离线标签有误的题，逐题修正；None=明确排除）
_FOCUS_KP_FIX = {
    "2024-填-01": "02-曲率与曲率圆",     # 曲率圆，被误标"凹凸拐点与渐近线"
    "2019-选-06": "02-曲率与曲率圆",     # 曲率相等判定，同上
    "03-基础-填-11": "01-未定式与等价替换",  # 变限积分极限，本质是洛必达/等价替换
    "03-综合-填-01": "01-数列极限与单调有界",
    "03-综合-解-17": "01-数列极限与单调有界",
    "03-综合-解-18": "01-数列极限与单调有界",
    "2016-解-05": None,               # 二阶变系数微分方程（已知解求通解），非线代通解结构，退出重点
    "02-基础-填-16": None,            # 实为高阶导数题，但该簇真题 0 道，不进重点
    "02-综合-填-09": None,
    "10-综合-选-07": None,
    "10-综合-选-08": None,
    "2018-选-06": None,
}


@functools.lru_cache(maxsize=1)
def _kp_index_map() -> dict:
    try:
        with open(_KP_INDEX_FILE, encoding="utf-8") as _f:
            _d = json.load(_f)
        return _d if isinstance(_d, dict) else {}
    except Exception:
        return {}


# ---- 二级方法覆盖层：{qid: "一级簇::二级方法"}，只覆盖重点错题候选池 ----
# 生成流程：规则 v1 → 逐题人工核（103 道）→ DS/Claude 两轮逐行审核 + 争议题终审（全 pass）。
_KP_METHOD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "题库资料", "真题数学二", "metadata", "_kp_method_map.json")


@functools.lru_cache(maxsize=1)
def _kp_method_map() -> dict:
    try:
        with open(_KP_METHOD_FILE, encoding="utf-8") as _f:
            _d = json.load(_f)
        return _d if isinstance(_d, dict) else {}
    except Exception:
        return {}


# ---- 复盘「本轮」边界：只记一个时间戳，不动主状态文件 ----
_RV_CYCLE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "user_data", "review_cycle.json")


def _rv_cycle_get() -> dict:
    try:
        with open(_RV_CYCLE_FILE, encoding="utf-8") as _f:
            _d = json.load(_f)
        return _d if isinstance(_d, dict) else {}
    except Exception:
        return {}


def _rv_cycle_end() -> None:
    try:
        os.makedirs(os.path.dirname(_RV_CYCLE_FILE), exist_ok=True)
        with open(_RV_CYCLE_FILE, "w", encoding="utf-8") as _f:
            json.dump({"last_end": datetime.datetime.now().isoformat(timespec="seconds"),
                       "shown": []}, _f, ensure_ascii=False)
    except Exception as _e:
        st.warning(f"本轮标记写入失败：{_e}")

def _rv_cycle_mark(_qids) -> None:
    """记录本轮已经排过版的题，避免同一簇里前几道长期占位、后面的题饿死。"""
    _ids = [str(i) for i in _qids if i]
    if not _ids:
        return
    try:
        _d = _rv_cycle_get()
        _shown = list(_d.get("shown") or [])
        _add = [i for i in _ids if i not in set(_shown)]
        if not _add:
            return
        _d["shown"] = _shown + _add
        os.makedirs(os.path.dirname(_RV_CYCLE_FILE), exist_ok=True)
        with open(_RV_CYCLE_FILE, "w", encoding="utf-8") as _f:
            json.dump(_d, _f, ensure_ascii=False)
    except Exception:
        pass


_CH12_ORDER = [
    ("二次型", "第十二章 二次型"),
    ("相似", "第十一章 相似矩阵"),
    ("线性方程组", "第十章 线性方程组"),
    ("行列式", "第七章 行列式"),
    ("向量", "第九章 向量"),
    ("矩阵", "第八章 矩阵"),
    ("微分方程", "第六章 微分方程及其应用"),
    ("二重积分", "第五章 二重积分"),
    ("多元函数", "第四章 多元函数微分学及其应用"),
    ("积分学", "第三章 一元函数积分学及其应用"),
    ("积分", "第三章 一元函数积分学及其应用"),
    ("微分学", "第二章 一元函数微分学及其应用"),
    ("导数", "第二章 一元函数微分学及其应用"),
    ("极限", "第一章 函数、极限、连续"),
    ("连续", "第一章 函数、极限、连续"),
]
_CH12_ALL = [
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
]


def _norm_ch12(raw) -> str:
    _t = str(raw or "").strip()
    if not _t:
        return "未分类"
    for _kw, _std in _CH12_ORDER:
        if _kw in _t:
            return _std
    return _t


if active_module == "🎯 智能拼好卷":
    # 从本地文件恢复拼卷配置：每次渲染都 setdefault 注入文件值。
    # setdefault 只在 key 缺失时写入，不覆盖用户本次已调整的值；
    # 修复"仅 seed 一次"导致会话异常后配置永久停留在代码默认值的问题。
    _saved_paper_cfg = load_paper_config()
    for k, v in _saved_paper_cfg.items():
        st.session_state.setdefault(k, v)
    # "展开全部解析"常开:每次进入拼卷页强制展开(用户要求默认展示完整解析,不保留上次收起状态)
    st.session_state["p1_show_ans_cb"] = True

    st.markdown("#### 🎯 智能拼卷配置")

    # 1. 核心题源配置：错题占比滑块（错题 : 新题 混合，错题不足自动用新题补齐）
    src_col1, src_col2 = st.columns([2, 1])
    with src_col1:
        default_ratio = 70 if subject_wrong_count > 0 else 0
        # 通过 session_state 注入默认值，避免 slider 同时收到 value= 和 Session State 值
        # 触发 Streamlit 的 "created with a default value but also had its value set" 警告
        _ratio_key = f"p1_wrong_ratio_{current_subject.value}"
        st.session_state.setdefault(_ratio_key, default_ratio)
        wrong_ratio_pct = st.slider(
            "🎯 错题占比（其余用新题补足；错题不够时自动用新题补齐）",
            min_value=0, max_value=100, step=10,
            key=_ratio_key,
            help="0% = 全书模考（全新题）；100% = 尽量全用错题，不足部分用新题补齐；中间值按比例混合。",
        )
        wrong_ratio = wrong_ratio_pct / 100.0
    with src_col2:
        if wrong_ratio_pct > 0 and subject_wrong_count == 0:
            st.warning("⚠️ 当前错题池暂无题目，将全部用新题组卷。请前往【逐题标错】录入错题。")
        else:
            # 按书分别统计:每本书 总题数 · 已标错题数
            _wrong_ids_now = {q.id for q in subject_active_wrong_pool}
            _lines = []
            for _bk in selected_books:
                _tot = sum(1 for q in all_questions if getattr(q, "book", "880") == _bk)
                _wr = sum(1 for q in all_questions if getattr(q, "book", "880") == _bk and q.id in _wrong_ids_now)
                _lines.append(f"《{_bk}》{_tot} 题 · 已标错 {_wr} 题")
            st.caption(" ｜ ".join(_lines) if _lines else "未选择书籍")
        exclude_seen = st.checkbox(
            "🚫 避免重复抽题（抽过的新题不再抽）",
            value=True,
            key=f"p1_exclude_seen_{current_subject.value}",
            help="开启后组卷会跳过你之前抽到过的新题；抽完全书后自动重新允许。错题重练不受影响。",
        )
        _dist_all = get_chapter_dist()
        _has_dist = current_subject.value in _dist_all
        use_real_dist = st.checkbox(
            "📊 参考真题章节分布",
            value=_has_dist,
            disabled=not _has_dist,
            key=f"p1_use_dist_{current_subject.value}",
            help="按 2010-2026 真题各章考频加权:真题里考得多的章,组卷更易抽中(软偏好,保留随机性)。",
        ) if _has_dist else False
        real_dist_strength = 0.0
        if use_real_dist:
            real_dist_strength = st.slider(
                "真题分布强度", 0.0, 1.0, 0.6, 0.1,
                key=f"p1_dist_strength_{current_subject.value}",
                help="0=不参考(与关闭同) ~ 1=完全按真题考频。默认0.6适度偏向,避免过拟合。",
            )

    # 2. 规格与难度配置
    cfg_col1, cfg_col2, cfg_col3 = st.columns([1.5, 1.5, 1.5])
    with cfg_col1:
        mode_choice = st.radio(
            "拼卷规格",
            options=[
                PaperMode.FULL_10_6_6.value,
                PaperMode.MIX_SIM_REAL.value,
                PaperMode.SPRINT_5_3_3.value,
                PaperMode.BUNDLE_3_PAPERS.value,
                PaperMode.CUSTOM.value,
            ],
            index=0,
            key=f"p1_mode_{current_subject.value}",
        )
        current_mode = PaperMode(mode_choice)

        st.markdown("##### 按照真题大纲")
        if current_subject == SubjectType.MATH_2:
            cat_c1, cat_c2 = st.columns(2)
            with cat_c1:
                chk_math = st.checkbox("高等数学", value=True, key=f"p1_chk_math_{current_subject.value}")
            with cat_c2:
                chk_linalg = st.checkbox("线性代数", value=True, key=f"p1_chk_linalg_{current_subject.value}")
            chk_prob = False
        else:
            cat_c1, cat_c2, cat_c3 = st.columns(3)
            with cat_c1:
                chk_math = st.checkbox("高等数学", value=True, key=f"p1_chk_math_{current_subject.value}")
            with cat_c2:
                chk_linalg = st.checkbox("线性代数", value=True, key=f"p1_chk_linalg_{current_subject.value}")
            with cat_c3:
                chk_prob = st.checkbox("概率论", value=True, key=f"p1_chk_prob_{current_subject.value}")

        enabled_categories = set()
        if chk_math: enabled_categories.add(ChapterCategory.ADVANCED_MATH)
        if chk_linalg: enabled_categories.add(ChapterCategory.LINEAR_ALGEBRA)
        if chk_prob: enabled_categories.add(ChapterCategory.PROBABILITY)
        if not enabled_categories:
            enabled_categories = {ChapterCategory.ADVANCED_MATH, ChapterCategory.LINEAR_ALGEBRA} if current_subject == SubjectType.MATH_2 else {ChapterCategory.ADVANCED_MATH, ChapterCategory.LINEAR_ALGEBRA, ChapterCategory.PROBABILITY}

    with cfg_col2:
        st.markdown("##### ⚖️ 难度梯度倾向")
        w_basic = st.slider("基础题倾向", 0.0, 2.0, 1.0, 0.1, key="p1_basic")
        w_comp = st.slider("综合题倾向", 0.0, 2.0, 1.2, 0.1, key="p1_comp")
        w_adv = st.slider("拓展题倾向", 0.0, 2.0, 0.8, 0.1, key="p1_adv")
        diff_weights = {
            DifficultyLevel.BASIC: w_basic,
            DifficultyLevel.COMPREHENSIVE: w_comp,
            DifficultyLevel.ADVANCED: w_adv,
        }

    with cfg_col3:
        st.markdown("##### 🎯 专项考点标签")
        selected_tag = st.selectbox(
            "考点标签",
            options=["全部", "高频经典", "易错点", "计算量大", "综合压轴"],
            index=0,
            key="p1_tag",
        )
        custom_counts = {}
        custom_category_weights = {}
        mix_years: list[int] = []
        mix_wrong_n = 0
        if current_mode == PaperMode.CUSTOM:
            st.markdown("##### 自由题量配置")
            cc1, cc2, cc3 = st.columns(3)
            with cc1: custom_counts[QuestionType.CHOICE] = st.number_input("选择题数量", 0, 30, 10, key="custom_qc")
            with cc2: custom_counts[QuestionType.FILL_BLANK] = st.number_input("填空题数量", 0, 20, 6, key="custom_qf")
            with cc3: custom_counts[QuestionType.SOLUTION] = st.number_input("解答题数量", 0, 15, 6, key="custom_qs")

            st.markdown("##### 学科比例配置")
            if current_subject == SubjectType.MATH_2:
                rc1, rc2 = st.columns(2)
                with rc1: w_math = st.number_input("高等数学比例", min_value=0, max_value=100, value=78, step=1, key="c_w_math")
                with rc2: w_linalg = st.number_input("线性代数比例", min_value=0, max_value=100, value=22, step=1, key="c_w_linalg")
                custom_category_weights = {
                    ChapterCategory.ADVANCED_MATH: float(w_math),
                    ChapterCategory.LINEAR_ALGEBRA: float(w_linalg),
                }
            else:
                rc1, rc2, rc3 = st.columns(3)
                with rc1: w_math = st.number_input("高等数学比例", min_value=0, max_value=100, value=56, step=1, key="c_w_math")
                with rc2: w_linalg = st.number_input("线性代数比例", min_value=0, max_value=100, value=22, step=1, key="c_w_linalg")
                with rc3: w_prob = st.number_input("概率论比例", min_value=0, max_value=100, value=22, step=1, key="c_w_prob")
                custom_category_weights = {
                    ChapterCategory.ADVANCED_MATH: float(w_math),
                    ChapterCategory.LINEAR_ALGEBRA: float(w_linalg),
                    ChapterCategory.PROBABILITY: float(w_prob),
                }
        elif current_mode == PaperMode.MIX_SIM_REAL:
            st.markdown("##### 🧩 混合卷配置")
            _year_opts = sorted(
                {int(q.year) for q in raw_questions if str(getattr(q, "year", "")).isdigit()},
                reverse=True,
            )
            _default_years = [y for y in _year_opts if 2021 <= y <= 2026] or _year_opts[:6]
            mix_years = st.multiselect(
                "真题年份范围",
                options=_year_opts,
                default=_default_years,
                key=f"p1_mix_years_{current_subject.value}",
                help="解答题只从这些年份的真题里抽；选择/填空来自模拟题库，不受影响。",
            )
            mix_wrong_n = st.slider(
                "真题错题优先（道）", 0, 4, 2,
                key=f"p1_mix_wrong_{current_subject.value}",
                help="最多几道大题优先用错题本里的真题；错题可跨出上方年份范围。",
            )
            st.caption("题量固定 10 选择 + 6 填空 + 6 解答；选填取自《880》题库（章节口径与真题一致），解答按真题考频跨年抽取。本卷型强制覆盖全部大纲，上方学科勾选不生效。")

    # 自动保存当前拼卷配置到本地文件（每次 rerun 都存，用户改了什么都能记住）
    save_paper_config()

    # 3. 组卷触发按钮
    st.markdown("---")
    act_col1, act_col2 = st.columns([3, 1])
    with act_col1:
        button_title = f"🚀 立即生成 {current_subject.value} 试卷"
        start_assemble = st.button(button_title, type="primary", use_container_width=True, key=f"p1_gen_btn_{current_subject.value}")
    with act_col2:
        if st.button("🔄 重置覆盖轮次", use_container_width=True, key="p1_reset_cycle"):
            state_mgr.reset_coverage_cycle()
            st.success("已重置覆盖轮次！")
            st.rerun()

    # 整套真题卷:选年份 → 直接出该年完整原卷(绕过组卷引擎,按题号原序)
    _zhenti_qs = [q for q in raw_questions if getattr(q, "year", "")]
    if _zhenti_qs:
        with st.expander("📅 或:直接做整套历年真题卷", expanded=False):
            _years = sorted({q.year for q in _zhenti_qs})  # 2010 在最前
            zy1, zy2 = st.columns([2, 1])
            with zy1:
                pick_year = st.selectbox("选择年份", _years, index=0, key=f"p1_zhenti_year_{current_subject.value}")
            with zy2:
                gen_zhenti = st.button("📄 出这套真题", use_container_width=True, key=f"p1_zhenti_gen_{current_subject.value}")
            st.caption("整套真题按原卷题号顺序呈现(暂无答案解析,可用 AI 名师答疑)。")
            if gen_zhenti:
                year_qs = sorted([q for q in _zhenti_qs if q.year == pick_year], key=lambda q: parse_qid_tuple(q.id))
                paper = PaperItem(
                    title=f"{pick_year}年 {current_subject.value} 考研真题(原卷)",
                    paper_id=f"真题-{current_subject.value}-{pick_year}",
                    subject=current_subject,
                    mode=PaperMode.FULL_10_6_6,
                    questions=year_qs,
                    target_chapters={q.chapter for q in year_qs},
                )
                st.session_state.current_paper_p1 = paper
                st.session_state.current_bundle_p1 = None
                state_mgr.record_paper_generation(year_qs)
                state_mgr.set_last_papers([[q.id for q in year_qs]])
                st.rerun()

    _yase_qs = [q for q in raw_questions if getattr(q, "book", "") == "亚瑟50套"]
    if _yase_qs:
        _yase_idx_path = Path(__file__).resolve().parent / "题库资料" / "真题数学二" / "metadata" / "_yase_index.json"
        _yase_index = []
        if _yase_idx_path.exists():
            try:
                _yase_index = json.loads(_yase_idx_path.read_text(encoding="utf-8"))
            except Exception as _ex:
                logger.warning("亚瑟索引读取失败 %s: %s", _yase_idx_path, _ex)
                st.warning("⚠️ 亚瑟50套索引文件损坏，整卷出题暂不可用（逐题练习不受影响）。")
                _yase_index = []
        else:
            logger.warning("亚瑟索引缺失: %s", _yase_idx_path)
            st.warning("⚠️ 亚瑟50套索引文件缺失，整卷出题暂不可用（逐题练习不受影响）。")
        if _yase_index:
            with st.expander("📚 或:直接做整套亚瑟爱数学精编50套", expanded=False):
                st.caption("按原书目录顺序(卷一 → 卷五十)选一套直接出整卷(暂无答案解析,可用 AI 名师答疑)。")
                _ylabels = {f"卷{r['n']} · {r['title']}": r for r in _yase_index}
                _yc1, _yc2 = st.columns([3, 1])
                with _yc1:
                    _ychoice = st.selectbox(
                        "选择卷", list(_ylabels), index=0,
                        key=f"p1_yase_sel_{current_subject.value}",
                        label_visibility="collapsed",
                    )
                with _yc2:
                    _ygo = st.button(
                        "📄 出这套卷", use_container_width=True,
                        key=f"p1_yase_btn_{current_subject.value}",
                    )
                if _ygo:
                    _ypick = _ylabels[_ychoice]
                    _ynum = int(_ypick.get("n") or 0)
                    if not (1 <= _ynum <= 50):
                        st.error(f"⚠️ 卷号异常（{_ynum}），请在 _yase_index.json 中核对。")
                        st.stop()
                    _yprefix = str(5000 + _ynum)
                    _ypaper_qs = sorted(
                        [q for q in _yase_qs if q.id.split("-")[0] == _yprefix],
                        key=lambda q: parse_qid_tuple(q.id),
                    )
                    if _ypaper_qs and len(_ypaper_qs) != 22:
                        st.warning(f"⚠️ 亚瑟第{_ynum}套应有 22 题，实际 {len(_ypaper_qs)} 题，题库可能不完整。")
                    if _ypaper_qs:
                        paper = PaperItem(
                            title=f"亚瑟第{_ypick['n']}套 · {_ypick['title']}",
                            paper_id=f"亚瑟-{current_subject.value}-{_ypick['n']}",
                            subject=current_subject,
                            mode=PaperMode.FULL_10_6_6,
                            questions=_ypaper_qs,
                            target_chapters={q.chapter for q in _ypaper_qs},
                        )
                        st.session_state.current_paper_p1 = paper
                        st.session_state.current_bundle_p1 = None
                        state_mgr.record_paper_generation(_ypaper_qs)
                        state_mgr.set_last_papers([[q.id for q in _ypaper_qs]])
                        st.rerun()

    # 其它「整套模拟卷」类书目（超越10套 / 李林六套卷 / 李林四套卷）：按套号直接出整卷
    _SET_BOOKS = [
        ("超越10套", "📚 或:直接做整套合工大超越10套", 6000),
        ("李林六套卷", "📚 或:直接做整套李林冲刺6套卷", 6099),
        ("李林四套卷", "📚 或:直接做整套李林四套卷", 6200),
    ]
    for _set_book, _set_label, _set_base in _SET_BOOKS:
        _set_qs = [q for q in raw_questions if getattr(q, "book", "") == _set_book]
        if not _set_qs:
            continue
        _set_nums = sorted({int(q.id.split("-")[0]) - _set_base for q in _set_qs if q.id.split("-")[0].isdigit()})
        if not _set_nums:
            continue
        with st.expander(_set_label, expanded=False):
            _set_counts = {n: len([q for q in _set_qs if q.id.split("-")[0] == str(_set_base + n)]) for n in _set_nums}
            _set_opts = [f"第{n}套（{_set_counts[n]} 题）" for n in _set_nums]
            st.caption("按套号顺序选一套直接出整卷(暂无答案解析,可用 AI 名师答疑)。")
            _sc1, _sc2 = st.columns([3, 1])
            with _sc1:
                _set_pick = st.selectbox(
                    "选择套", _set_opts, index=0,
                    key=f"p1_set_sel_{_set_book}_{current_subject.value}",
                    label_visibility="collapsed",
                )
            with _sc2:
                _set_go = st.button(
                    "📄 出这套卷", use_container_width=True,
                    key=f"p1_set_btn_{_set_book}_{current_subject.value}",
                )
            if _set_go:
                _set_n = _set_nums[_set_opts.index(_set_pick)]
                _set_prefix = str(_set_base + _set_n)
                _set_paper_qs = sorted(
                    [q for q in _set_qs if q.id.split("-")[0] == _set_prefix],
                    key=lambda q: parse_qid_tuple(q.id),
                )
                if _set_paper_qs and len(_set_paper_qs) != 22:
                    st.warning(f"⚠️ {_set_book} 第{_set_n}套应有 22 题，实际 {len(_set_paper_qs)} 题。")
                if _set_paper_qs:
                    paper = PaperItem(
                        title=f"{_set_book} 第{_set_n}套",
                        paper_id=f"{_set_book}-{current_subject.value}-{_set_n}",
                        subject=current_subject,
                        mode=PaperMode.FULL_10_6_6,
                        questions=_set_paper_qs,
                        target_chapters={q.chapter for q in _set_paper_qs},
                    )
                    st.session_state.current_paper_p1 = paper
                    st.session_state.current_bundle_p1 = None
                    state_mgr.record_paper_generation(_set_paper_qs)
                    state_mgr.set_last_papers([[q.id for q in _set_paper_qs]])
                    st.rerun()

    # 仅在点击生成按钮时触发组卷
    if start_assemble:
        with st.spinner(f"⚡ 正在为您智能组装试卷..."):
            # 候选池始终是全书；错题以"优先池 + 占比"注入，错题不足时自动用新题补齐
            candidate_pool = all_questions
            effective_ratio = wrong_ratio if subject_wrong_count > 0 else 0.0
            wrong_id_set = {q.id for q in subject_wrong_pool}
            if effective_ratio >= 0.99:
                target_title = f"考研数学《880》{current_subject.value} 错题专项重练卷"
            elif effective_ratio > 0:
                target_title = f"考研数学《880》{current_subject.value} 错题强化卷（错题{wrong_ratio_pct}%）"
            else:
                target_title = f"考研数学《880》{current_subject.value} 智能拼好卷"

            # 真题章节分布软权重:按强度 s 在基线1.0与真题考频权重w之间插值 eff=1+s*(w-1)
            chapter_weights: dict = {}
            if use_real_dist and real_dist_strength > 0:
                s = real_dist_strength
                for qt, chw in _dist_all.get(current_subject.value, {}).items():
                    chapter_weights[qt] = {ch: max(0.05, 1.0 + s * (w - 1.0)) for ch, w in chw.items()}

            engine = PaperEngine(candidate_pool)
            _seed = random.randint(1000, 99999)
            _mix_ok = True
            if current_mode == PaperMode.MIX_SIM_REAL:
                # 选填=模拟池，解答=真题池；章节权重固定按历年真题考频（强度 1.0），
                # 不再叠加"未覆盖章节 3.5 倍"的历史覆盖加成，避免分布被轮次带偏。
                from core.mixed_paper import (
                    build_real_pool, build_sim_pool, load_mixed_seen,
                    pick_real_solutions, save_mixed_seen, solution_quota,
                )
                _mix_seen = load_mixed_seen(current_subject.value)
                _wrong_real = [
                    q for q in subject_wrong_pool
                    if str(getattr(q, "year", "")).isdigit()
                    and q.question_type == QuestionType.SOLUTION
                ]
                _real_pool = build_real_pool(
                    all_questions, mix_years,
                    include_ids={q.id for q in _wrong_real},
                )
                _quota = solution_quota(current_subject, None)
                _pick = pick_real_solutions(
                    _real_pool, _quota,
                    wrong_pool=_wrong_real,
                    seen_ids=_mix_seen,
                    chapter_weights=_dist_all.get(current_subject.value, {}).get("解答题", {}),
                    proof_ids=state_mgr._proof_ids,
                    rng=random.Random(_seed),
                    max_wrong=mix_wrong_n,
                )
                _sim_pool = build_sim_pool(
                    all_questions,
                    seen_ids=_mix_seen,
                    allowed_chapters={
                        QuestionType.CHOICE.value: set(
                            _dist_all.get(current_subject.value, {}).get(QuestionType.CHOICE.value, {})
                        ),
                        QuestionType.FILL_BLANK.value: set(
                            _dist_all.get(current_subject.value, {}).get(QuestionType.FILL_BLANK.value, {})
                        ),
                    },
                )
                _need_sol = sum(_quota.values())
                if len(_pick.questions) < _need_sol:
                    st.error(
                        f"真题大题不足：需要 {_need_sol} 道，只选到 {len(_pick.questions)} 道。"
                        "请放宽年份范围，或减少「真题错题优先」。"
                    )
                    _mix_ok = False
                else:
                    _mix_cw = {
                        qt: dict(chw)
                        for qt, chw in _dist_all.get(current_subject.value, {}).items()
                    }
                    target_title = f"考研数学{current_subject.value} 全真模考（选填模拟 · 大题真题）"
                    req = EngineRequest(
                        title=target_title,
                        subject=current_subject,
                        mode=current_mode,
                        target_chapters=default_target_chapters,
                        enabled_categories=None,
                        # 固定口径：不考虑难度滑杆与标签筛选，保证与真题风格一致
                        difficulty_weights={
                            DifficultyLevel.BASIC: 1.0,
                            DifficultyLevel.COMPREHENSIVE: 1.0,
                            DifficultyLevel.ADVANCED: 1.0,
                        },
                        tag_filter="全部",
                        seed=_seed,
                        historical_covered_chapters=set(),
                        historical_seen_question_ids=set(),
                        candidate_question_pool=_sim_pool,
                        pool_by_type={
                            QuestionType.CHOICE: _sim_pool,
                            QuestionType.FILL_BLANK: _sim_pool,
                            QuestionType.SOLUTION: _pick.questions,
                        },
                        priority_pool_ids=set(),
                        priority_ratio=0.0,
                        exclude_seen=False,
                        chapter_weights=_mix_cw,
                        proof_ids=state_mgr._proof_ids,
                    )
                    engine = PaperEngine(_sim_pool)
                    paper = engine.generate_single_paper(req)
                    paper.paper_id = f"MIX-{current_subject.value}-{_seed}"
                    paper.title = target_title
                    if paper.total_count != 22:
                        st.error(
                            f"组卷数量异常：{paper.total_count} 题（应为 22）。"
                            f"选填池 选择 {sum(1 for q in _sim_pool if q.question_type == QuestionType.CHOICE)} / "
                            f"填空 {sum(1 for q in _sim_pool if q.question_type == QuestionType.FILL_BLANK)}。"
                        )
                        _mix_ok = False
                    else:
                        st.session_state.current_paper_p1 = paper
                        st.session_state.current_bundle_p1 = None
                        save_mixed_seen(current_subject.value, [q.id for q in paper.questions])
                        state_mgr.set_last_papers([[q.id for q in paper.questions]])
                        st.toast(f"已生成：真题大题来自 {len(set(_pick.years))} 个年份"
                                 f"（错题 {_pick.wrong_used} 道）")
            if current_mode != PaperMode.MIX_SIM_REAL and _mix_ok:
                req = EngineRequest(
                    title=target_title,
                    subject=current_subject,
                    mode=current_mode,
                    target_chapters=default_target_chapters,
                    enabled_categories=enabled_categories,
                    category_weights=custom_category_weights,
                    type_counts=custom_counts,
                    difficulty_weights=diff_weights,
                    tag_filter=selected_tag,
                    seed=_seed,
                    historical_covered_chapters=state_mgr.historical_covered_chapters,
                    historical_seen_question_ids=state_mgr.historical_seen_ids,
                    candidate_question_pool=candidate_pool,
                    priority_pool_ids=wrong_id_set,
                    priority_ratio=effective_ratio,
                    exclude_seen=exclude_seen,
                    chapter_weights=chapter_weights,
                    proof_ids=state_mgr._proof_ids,
                )
            if current_mode != PaperMode.MIX_SIM_REAL and _mix_ok:
                if current_mode == PaperMode.BUNDLE_3_PAPERS:
                    bundle = engine.generate_bundle(req, bundle_size=3)
                    st.session_state.current_bundle_p1 = bundle
                    st.session_state.current_paper_p1 = bundle.papers[0]
                    for p in bundle.papers:
                        state_mgr.record_paper_generation(p.questions)
                    state_mgr.set_last_papers([[q.id for q in p.questions] for p in bundle.papers])
                else:
                    paper = engine.generate_single_paper(req)
                    st.session_state.current_paper_p1 = paper
                    st.session_state.current_bundle_p1 = None
                    state_mgr.record_paper_generation(paper.questions)
                    state_mgr.set_last_papers([[q.id for q in paper.questions]])

    # 渲染当前生成的试卷
    active_paper: PaperItem | None = st.session_state.get("current_paper_p1")
    active_bundle: PaperBundle | None = st.session_state.get("current_bundle_p1")

    if not active_paper:
        st.markdown(
            f"""
            <div class="glass-card" style="text-align:center; padding: 48px 24px; margin-top:20px; background: linear-gradient(135deg, #ffffff 0%, #f8fafc 100%);">
                <div style="font-size: 36px; margin-bottom: 12px;">🎯</div>
                <h3 style="color:#0f172a; font-size:18px; font-weight:800; margin-bottom:8px;">880 {current_subject.value} 拼卷大厅就绪</h3>
                <p style="color:#64748b; font-size:14px; max-width:640px; margin:0 auto 20px auto; line-height:1.6;">
                    系统默认从您标记的错题池中精准抽题重练。您也可以随时切换为全书模考。请调整上方规格后点击立即生成试卷。
                </p>
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        if active_bundle:
            st.markdown(f"##### 📦 {active_bundle.title}")
            bundle_labels = [f"📄 {p.title}" for p in active_bundle.papers]
            selected_b_idx = st.radio(
                "分卷切换：",
                options=list(range(len(bundle_labels))),
                format_func=lambda i: bundle_labels[i],
                horizontal=True,
                key=f"p1_bundle_tabs_{current_subject.value}",
            )
            active_paper = active_bundle.papers[selected_b_idx]

        ai_t = AITutor(api_key=user_api_key, base_url=user_api_url, model=user_model_name)

        st.markdown("---")
        top_bar_c1, top_bar_c2 = st.columns([3.5, 1.2])
        with top_bar_c1:
            st.markdown(f"### 📝 {active_paper.title}")
            st.caption(f"卷号: {active_paper.paper_id} · 共 {active_paper.total_count} 题 · 选择 {len(active_paper.choice_questions)} 空 {len(active_paper.fill_questions)} 答 {len(active_paper.solution_questions)}")
        with top_bar_c2:
            show_all_ans = st.checkbox("📖 展开全部解析", value=True, key="p1_show_ans_cb")

        # 立即展示完整题目列表（0 毫秒即时呈现，不阻塞等待后台 PDF 编译）
        sections = [
            ("一、选择题", active_paper.choice_questions),
            ("二、填空题", active_paper.fill_questions),
            ("三、解答题", active_paper.solution_questions),
        ]

        # ---- 分页 + 局部刷新：点标错等按钮只 rerun 当前页卡片区（毫秒~百毫秒级），
        # 不再全量渲染配置区 + 全部题目 + PDF 面板 + 侧边栏。分页控件在 fragment 外。 ----
        _pq_flat: list = []
        for _t, _ql in sections:
            for _q in _ql:
                _pq_flat.append((_t, _q))
        _pq_total = len(_pq_flat)
        _pq_page_size = _pq_total
        _pq_total_pages = 1
        _pq_page = 1
        _pq_start = 0
        if _pq_total > 25:
            _ps_sel = st.selectbox("每页展示题数", ["25 题 (极速流畅)", "50 题", "全部展示（较慢）"], index=0, key=f"p1_pagesize_{current_subject.value}")
            _pq_page_size = 25 if _ps_sel.startswith("25") else (50 if _ps_sel.startswith("50") else _pq_total)
            _pq_total_pages = max(1, (_pq_total + _pq_page_size - 1) // _pq_page_size)
            _pq_page = st.number_input(f"当前页码 (共 {_pq_total_pages} 页 · {_pq_total} 题)", min_value=1, max_value=_pq_total_pages, value=1, step=1, key=f"p1_page_{current_subject.value}")
            _pq_start = (_pq_page - 1) * _pq_page_size
        _pq_end = min(_pq_total, _pq_start + _pq_page_size)
        _pq_cur = _pq_flat[_pq_start:_pq_end]

        @st.fragment()
        def render_paper_cards():
            _prev_t = None
            _qi = _pq_start
            for _t, q in _pq_cur:
                if _t != _prev_t:
                    st.markdown(f"#### {_t}")
                    _prev_t = _t
                _qi += 1
                is_active = state_mgr.is_in_active_pool(q.id)
                is_temp_mastered = state_mgr.is_temporarily_mastered(q.id)
                w_cnt = state_mgr.get_wrong_count(q.id)
                diff_b = "badge-basic" if q.difficulty == DifficultyLevel.BASIC else ("badge-adv" if q.difficulty == DifficultyLevel.ADVANCED else "badge-comp")

                with st.container(border=True):
                    # Header row with integrated top-right toggle & count buttons
                    if is_active:
                        c_h1, c_h2, c_h3 = st.columns([3.8, 1.4, 0.6])
                        with c_h1:
                            card_header_html = (
                                f'<div style="display:flex; align-items:center; margin-top:2px;">'
                                f'<span style="font-weight:800; font-size:16px; color:#000000; margin-right:4px;">{_qi}.</span>'
                                f'</div>'
                            )
                            st.markdown(card_header_html, unsafe_allow_html=True)
                        with c_h2:
                            st.button(f"❌ 移入历史错题", key=f"p1_arch_{q.id}_{_qi}_{current_subject.value}", type="primary", use_container_width=True, help="做题已掌握？点击移入历史错题档案（保留做错次数，不再强制抽取）", on_click=cb_archive_to_history, args=(q.id,))
                        with c_h3:
                            st.button("➕1", key=f"p1_inc_{q.id}_{_qi}_{current_subject.value}", use_container_width=True, help="又做错了？点击做错次数+1", on_click=cb_inc_wrong, args=(q.id, 1))

                    elif is_temp_mastered:
                        c_h1, c_h2, c_h3 = st.columns([3.8, 1.4, 0.9])
                        with c_h1:
                            card_header_html = (
                                f'<div style="display:flex; align-items:center; margin-top:2px;">'
                                f'<span style="font-weight:800; font-size:16px; color:#000000; margin-right:4px;">{_qi}.</span>'
                                f'</div>'
                            )
                            st.markdown(card_header_html, unsafe_allow_html=True)
                        with c_h2:
                            st.button("🎯 放回待练池", key=f"p1_react_{q.id}_{_qi}_{current_subject.value}", type="primary", use_container_width=True, help="点击重新放回活跃错题池参与组卷抽题", on_click=cb_reactivate_wrong, args=(q.id,))
                        with c_h3:
                            st.button("🗑️ 彻底删除", key=f"p1_del_{q.id}_{_qi}_{current_subject.value}", use_container_width=True, help="彻底从错题记录中移除", on_click=cb_remove_wrong, args=(q.id,))

                    else:
                        c_h1, c_h2 = st.columns([4.4, 1.2])
                        with c_h1:
                            card_header_html = (
                                f'<div style="display:flex; align-items:center; margin-top:2px;">'
                                f'<span style="font-weight:800; font-size:16px; color:#000000; margin-right:4px;">{_qi}.</span>'
                                f'</div>'
                            )
                            st.markdown(card_header_html, unsafe_allow_html=True)
                        with c_h2:
                            st.button("○ 标为错题", key=f"p1_mark_{q.id}_{_qi}_{current_subject.value}", use_container_width=True, help="做错了？点击放入待练错题池", on_click=cb_toggle_wrong, args=(q.id,))

                    # Question Stem（内联图片走 st.image,文字/公式/表格走 markdown)
                    render_question_stem(q)

                    # Options
                    if q.options and not getattr(q, "stem_img", ""):
                        oc1, oc2 = st.columns(2)
                        for oi, opt in enumerate(q.options):
                            if oi % 2 == 0:
                                with oc1: st.markdown(opt)
                            else:
                                with oc2: st.markdown(opt)

                    # Solutions Callout (含书籍、难度、章节、ID、题目标签与做错统计)
                    if show_all_ans or st.checkbox(f"查看答案与解析", key=f"p1_ans_cb_{q.id}_{_qi}_{current_subject.value}"):
                        tags_html = "".join(f'<span class="badge badge-tag">#{t}</span>' for t in q.tags) if q.tags else ""
                        if is_active:
                            if w_cnt >= state_mgr.STUBBORN_THRESHOLD:
                                status_badge = f'<span class="badge" style="background:#fff1f2; color:#be123c; border:1px solid #fda4af; font-weight:700;">🔥 顽固错题 · 累计做错 {w_cnt} 次</span>'
                            else:
                                status_badge = f'<span class="badge badge-adv" style="font-weight:700;">🎯 待练错题 · 累计做错 {w_cnt} 次</span>'
                        elif is_temp_mastered:
                            status_badge = f'<span class="badge" style="background:#fef3c7; color:#92400e; border:1px solid #fcd34d; font-weight:700;">🏆 历史错题 · 历史做错 {w_cnt} 次</span>'
                        else:
                            status_badge = ''

                        meta_row = (
                            f'<div style="display:flex; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:8px;">'
                            f'<span class="badge badge-ch">《{getattr(q, "book", "880")}》</span>'
                            + diff_badge(q)
                            + f'<span class="badge badge-ch">{q.chapter}</span>'
                            f'<span style="font-size:11.5px; color:#64748b; font-family:monospace; margin-right:4px;">ID: {q.id}</span>'
                            f'{tags_html} {status_badge}'
                            f'</div>'
                        )

                        st.markdown(meta_row, unsafe_allow_html=True)

                        # 错因标签选择（已标错题目的卡片里显示）
                        if is_active:
                            st.caption("错因：")
                            _cur_etag = getattr(state_mgr.wrong_questions.get(q.id), "error_tag", "") or ""
                            _etags = list(state_mgr.TAG_PRIORITY.keys())
                            _et_cols = st.columns(len(_etags) + 1)
                            for _ei, _et in enumerate(_etags):
                                with _et_cols[_ei]:
                                    _is_sel = (_cur_etag == _et)
                                    _btn_label = f"✓ {_et}" if _is_sel else _et
                                    st.button(_btn_label, key=f"p1_etag_{q.id}_{_qi}_{_et}_{current_subject.value}",
                                              use_container_width=True,
                                              type="primary" if _is_sel else "secondary",
                                              on_click=lambda _q=q.id, _t=_et: state_mgr.set_error_tag(_q, _t))
                            with _et_cols[-1]:
                                if _cur_etag:
                                    st.button("清除错因", key=f"p1_etag_clr_{q.id}_{_qi}_{current_subject.value}",
                                              use_container_width=True,
                                              on_click=lambda _q=q.id: state_mgr.set_error_tag(_q, ""))

                        if q.answer: st.markdown(f"**【参考答案】**：`{q.answer}`")
                        if q.solution: st.markdown(f"**【详细解析】**：\n{q.solution}")

                    with st.expander("🤖 呼叫 AI 名师解答"):
                        if st.button("🚀 运行 AI 详细推导", key=f"p1_ai_btn_{q.id}_{_qi}_{current_subject.value}"):
                            # 缓存优先：已生成过解析（含详细解析 PDF 产物）→ 直接显示缓存，0 次 API
                            _cached_sol = ""
                            _cached_status = ""
                            try:
                                from core.ai_solutions import load_cache, stem_fingerprint
                                _ce = load_cache().get(q.id)
                                if _ce and (_ce.get("solution") or "").strip() and _ce.get("stem_fp") == stem_fingerprint(q):
                                    _cached_sol = _ce["solution"]
                                    _cached_status = _ce.get("review_status") or ""
                            except Exception:
                                _cached_sol = ""
                            if _cached_sol:
                                st.markdown(_cached_sol)
                                if _cached_status == "unchecked":
                                    st.caption("（来自本地缓存 · 未经审核校验 · 未消耗 API）")
                                elif _cached_status in ("verified", "fixed", "human"):
                                    st.caption("（来自本地缓存 · 已审核 · 未消耗 API）")
                                else:
                                    st.caption("（来自本地缓存 · 未消耗 API）")
                            else:
                                with st.spinner("AI 名师正在严密演算推导..."):
                                    box = st.empty()
                                    res_text = ""
                                    for chunk in ai_t.solve_question_stream(q):
                                        res_text += chunk
                                        box.markdown(res_text)
                                # 生成完成 → 写缓存（标 unchecked；下载解析 PDF 时复用解析、仅重审一次，不重复生成）
                                if (res_text or "").strip():
                                    try:
                                        from datetime import datetime
                                        from core.ai_solutions import load_cache, save_cache, _lock, stem_fingerprint
                                        with _lock:
                                            _c = load_cache()
                                            _e = _c.get(q.id)
                                            if _e is None:
                                                _e = {"answer": "", "solution": "", "review_status": "unchecked",
                                                      "stem_fp": stem_fingerprint(q)}
                                                _c[q.id] = _e
                                            if not (_e.get("solution") or "").strip():
                                                _e["solution"] = res_text
                                                _e["review_status"] = "unchecked"
                                                _e["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                                                save_cache(_c)
                                    except Exception:
                                        pass

        render_paper_cards()

        # 题目下方按需导出 PDF 专区
        st.markdown("---")
        st.markdown("### 📥 导出与归档试卷 PDF")

        q_ids_tuple = tuple(q.id for q in active_paper.questions)
        _is_mix = active_paper.mode == PaperMode.MIX_SIM_REAL
        _p1_missing = [] if _is_mix else _eb_effective_missing(active_paper.questions)
        _p1_sig = "paper_" + hashlib.md5(
            (active_paper.paper_id + "|" + active_paper.mode.value + "|" + "|".join(q_ids_tuple)).encode("utf-8")
        ).hexdigest()[:8]

        # 首屏性能红线:st.download_button 的 data= 是【急切求值】—— 只要 session 里存着试卷,
        # 每次冷缓存重跑都会当场渲 3 份 PDF(无头浏览器排版,实测 ≈18s),而 st.tabs 会执行完
        # 所有标签页,于是「逐题标错」等页面全被堵住。故改为:点「生成」后才渲染下载按钮。
        _pdf_ready_key = f"p1_pdf_ready_{active_paper.paper_id}"
        if not st.session_state.get(_pdf_ready_key):
            gc1, gc2 = st.columns([1.6, 2.4])
            with gc1:
                if st.button(
                    f"📦 生成 {3 if active_paper.mode == PaperMode.MIX_SIM_REAL else 4} 种版式 PDF",
                    type="primary",
                    use_container_width=True,
                    key=f"p1_pdf_gen_{active_paper.paper_id}",
                ):
                    st.session_state[_pdf_ready_key] = True
                    st.rerun()
            with gc2:
                st.caption("💡 三种作答版式同源，仅留白不同；生成约十几秒")
        else:
            render_eb_pdf_panel(
                sig=_p1_sig,
                qs=active_paper.questions,
                paper_id=active_paper.paper_id,
                subject_str=current_subject.value,
                user_api_key=user_api_key,
                missing_qs=_p1_missing,
                ai_ready_key=f"p1_ai_ready_{active_paper.paper_id}",
                title=active_paper.title,
                preserve_order=active_paper.preserve_order,
                mode_str=active_paper.mode.value,
                editions=(
                    PDFEdition.WORKBOOK_A4.value,
                    PDFEdition.COMPACT_A4.value,
                    PDFEdition.REAL_EXAM.value,
                ) if _is_mix else (
                    PDFEdition.WORKBOOK_A4.value,
                    PDFEdition.COMPACT_A4.value,
                    PDFEdition.REAL_EXAM.value,
                    PDFEdition.SOLUTION.value,
                ),
                key_prefix=f"p1_{active_paper.paper_id}",
            )
            if _is_mix:
                st.caption("💡 混合卷只出卷面（选填模拟 · 大题真题），不生成解析版。")

        tb4, _tb_pad = st.columns([1.6, 2.4])
        with tb4:
            # 归档写的是"服务器本地磁盘"：云端硬盘临时、多用户共用、用户也拿不到 → 仅本地部署有意义
            if IS_CLOUD:
                st.caption("💡 云端无本地归档，请用左侧下载按钮直接存到你的设备。")
            elif st.button("💾 归档到本地试卷库", use_container_width=True, key=f"p1_archive_btn_{active_paper.paper_id}"):
                # 归档只复用面板同一份磁盘产物，禁止二次渲染（否则同名文件可能内容不一致）
                _arch_eds = [
                    PDFEdition.WORKBOOK_A4.value,
                    PDFEdition.COMPACT_A4.value,
                    PDFEdition.REAL_EXAM.value,
                ]
                # 解析版只在“无缺解析”时归档：缺解析应先走面板 AI 补全，不能静默出残缺解析
                if not _is_mix and not _p1_missing:
                    _arch_eds.append(PDFEdition.SOLUTION.value)
                _arch_sig = _eb_product_sig(_p1_sig, active_paper.mode.value,
                                           active_paper.preserve_order,
                                           active_paper.questions)
                p_dir = Path("试卷库")
                p_dir.mkdir(exist_ok=True)
                _arch_ok, _arch_fail = [], []
                with st.spinner(f"正在等待并归档 {len(_arch_eds)} 种版式 PDF..."):
                    for _ed in _arch_eds:
                        _ensure_eb_pdf(
                            _arch_sig, active_paper.questions, active_paper.paper_id,
                            active_paper.title, current_subject.value, _ed,
                            active_paper.preserve_order, active_paper.mode.value,
                        )
                        _deadline = time.time() + 180
                        while (
                            not _eb_pdf_is_complete(_eb_pdf_file(_arch_sig, _ed))
                            and not _eb_pdf_err_file(_arch_sig, _ed).exists()
                            and time.time() < _deadline
                        ):
                            time.sleep(1.0)
                        if _eb_pdf_is_complete(_eb_pdf_file(_arch_sig, _ed)):
                            _suffix = _PDF_EDITION_META.get(_ed, ("", "试卷", ""))[1]
                            (p_dir / f"{active_paper.paper_id}_{_suffix}.pdf").write_bytes(
                                _eb_pdf_file(_arch_sig, _ed).read_bytes()
                            )
                            _arch_ok.append(_suffix)
                        else:
                            _arch_fail.append(_PDF_EDITION_META.get(_ed, ("", _ed, ""))[1])
                if _arch_fail:
                    st.error(f"归档完成 {len(_arch_ok)} 种，失败/超时：{'、'.join(_arch_fail)}。可在上方面板点重试后重新归档。")
                else:
                    st.success(f"✓ 已成功归档 {len(_arch_ok)} 种版式 PDF 至 `试卷库/` 文件夹：{'、'.join(_arch_ok)}！")


# -------------------------------------------------------------------------
# WORKSPACE 2: 题库逐题标错中枢
# -------------------------------------------------------------------------
elif active_module == "🏷️ 题库逐题标错":
    # 1. 顶部标错书籍选择 (让不同的书来标记)
    available_target_books = selected_books if selected_books else available_books
    m_top_c1, m_top_c2 = st.columns([1.5, 3.5])
    with m_top_c1:
        target_book = st.selectbox(
            "选择标错书籍",
            options=available_target_books,
            index=0,
            key=f"p2_target_book_{current_subject.value}",
            help="选择需要逐题打标错题的参考书籍",
        )
    with m_top_c2:
        st.caption(f"当前正在标错：《{target_book}》 · {current_subject.value}。在各章节中找到做错的题目并打标，系统会自动收录入错题池用于智能拼卷重练。")

    # 当前书籍对应的题目与真实章节划分
    book_questions = [q for q in raw_questions if getattr(q, "book", "880") == target_book]
    # 分组维度:真题按「年份」,880 等按「章节」。dim_of(q) 取该题的维度值。
    is_zhenti = any(getattr(q, "year", "") for q in book_questions)

    # 篇筛选:1000题分基础篇/强化篇/综合篇,且不同篇/线代概率间章号会重复,
    # 必须先选篇再选章,否则同名"第1章"会混装。仅当书籍带 pian 时显示。
    book_pians = []
    seen_p = set()
    for q in book_questions:
        p = getattr(q, "pian", "") or ""
        if p and p not in seen_p:
            seen_p.add(p)
            book_pians.append(p)
    PIAN_ORDER = {"基础篇": 0, "强化篇": 1, "提高篇": 1, "综合提高篇": 1, "综合篇": 2}
    book_pians.sort(key=lambda p: PIAN_ORDER.get(p, 9))
    target_pian = None
    if book_pians:
        target_pian = st.selectbox(
            "选择篇章",
            options=book_pians,
            index=0,
            key=f"p2_pian_select_{current_subject.value}_{target_book}",
            help="张宇1000题分基础篇/强化篇/综合篇,先选篇再选章节",
        )
        book_questions = [q for q in book_questions if (getattr(q, "pian", "") or "") == target_pian]

    dim_label = "选择年份" if is_zhenti else "选择章节"
    def dim_of(q):
        return (q.year if is_zhenti else q.chapter) or ""
    seen_dim = set()
    book_dims = []
    for q in book_questions:
        d = dim_of(q)
        if d and d not in seen_dim:
            seen_dim.add(d)
            book_dims.append(d)
    if is_zhenti:
        book_dims.sort()  # 年份旧→新,2010 在最前
    if not book_dims:
        book_dims = loaded_chapters

    # Filters —— 1000题:篇已表达难度分层,去掉冗余的「难度分层」下拉,只留 章/题型/状态。
    _has_pian = bool(book_pians)
    if _has_pian:
        target_diff = "全部"
        m_col1, m_col3, m_col4 = st.columns([1.8, 1, 1.2])
    else:
        m_col1, m_col2, m_col3, m_col4 = st.columns([1.8, 1, 1, 1.2])
    with m_col1:
        target_ch = st.selectbox(
            dim_label,
            options=book_dims,
            index=0,
            key=f"p2_ch_select_{current_subject.value}_{target_book}_{target_pian or ''}",
        )
    if not _has_pian:
        with m_col2:
            target_diff = st.selectbox("难度分层", options=["全部", "基础题", "综合题", "拓展题"], index=0, key=f"p2_diff_select_{current_subject.value}")
    with m_col3:
        target_type = st.selectbox("题型筛选", options=["全部", "选择题", "填空题", "解答题"], index=0, key=f"p2_type_select_{current_subject.value}")
    with m_col4:
        target_status = st.selectbox("错题状态", options=["全部题目", "🎯 仅看待练错题", "🏆 仅看历史错题", "🔥 仅看顽固错题", "⭐ 仅看所有曾错题", "✅ 仅看未错题"], index=0, key=f"p2_status_select_{current_subject.value}")

    # 本章多维统计指示条
    all_ch_qs = [q for q in book_questions if dim_of(q) == target_ch]
    ch_active_n = sum(1 for q in all_ch_qs if state_mgr.is_in_active_pool(q.id))
    ch_stubborn_n = sum(1 for q in all_ch_qs if state_mgr.is_in_active_pool(q.id) and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)
    ch_past_n = sum(1 for q in all_ch_qs if state_mgr.is_temporarily_mastered(q.id))

    ch_stats_html = (
        f'<div style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin:8px 0 12px 0; padding:8px 12px; background:#f8fafc; border-radius:8px; border:1px solid #e2e8f0;">'
        f'<span style="font-weight:700; color:#1e293b;">📖 《{target_book}》{target_ch} · 共 {len(all_ch_qs)} 题</span>'
        f'<span class="badge badge-adv" style="font-weight:700;">🎯 待练错题: {ch_active_n} 题</span>'
        f'<span class="badge" style="background:#fef3c7; color:#92400e; border:1px solid #fcd34d; font-weight:700;">🏆 历史错题: {ch_past_n} 题</span>'
        f'<span class="badge" style="background:#fff1f2; color:#be123c; border:1px solid #fda4af; font-weight:700;">🔥 顽固错题: {ch_stubborn_n} 题</span>'
        f'</div>'
    )
    st.markdown(ch_stats_html, unsafe_allow_html=True)

    # Filtered Questions (严格按 基础题 -> 综合题 -> 拓展题 排序)
    diff_order_list = (DifficultyLevel.BASIC, DifficultyLevel.COMPREHENSIVE, DifficultyLevel.ADVANCED)
    
    if target_status == "🎯 仅看待练错题":
        status_check = lambda q: state_mgr.is_in_active_pool(q.id)
    elif target_status == "🏆 仅看历史错题":
        status_check = lambda q: state_mgr.is_temporarily_mastered(q.id)
    elif target_status == "🔥 仅看顽固错题":
        status_check = lambda q: state_mgr.is_in_active_pool(q.id) and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD
    elif target_status == "⭐ 仅看所有曾错题":
        status_check = lambda q: state_mgr.is_wrong_marked(q.id)
    elif target_status == "✅ 仅看未错题":
        status_check = lambda q: not state_mgr.is_wrong_marked(q.id)
    else:
        status_check = lambda q: True

    ch_questions = [
        q for q in book_questions
        if dim_of(q) == target_ch
        and (target_diff == "全部" or target_diff in q.difficulty.value)
        and (target_type == "全部" or target_type == q.question_type.value)
        and status_check(q)
    ]
    if is_zhenti:
        # 真题按原卷题号序(题型→序号),不掺难度,避免同题型内基础/综合错位
        ch_questions.sort(key=lambda q: parse_qid_tuple(q.id))
    else:
        ch_questions.sort(key=lambda q: (
            diff_order_list.index(q.difficulty) if q.difficulty in diff_order_list else 9,
            (QuestionType.CHOICE, QuestionType.FILL_BLANK, QuestionType.SOLUTION).index(q.question_type) if q.question_type in (QuestionType.CHOICE, QuestionType.FILL_BLANK, QuestionType.SOLUTION) else 9,
            q.id,
        ))

    # 本章全部题目(不受上方难度/题型/状态筛选影响),用于批量标错的题号匹配
    chapter_all = [q for q in book_questions if dim_of(q) == target_ch]
    _SEC_SHORT = {DifficultyLevel.BASIC: "基础", DifficultyLevel.COMPREHENSIVE: "综合", DifficultyLevel.ADVANCED: "拓展"}
    _TYPE_SHORT = {QuestionType.CHOICE: "选", QuestionType.FILL_BLANK: "填", QuestionType.SOLUTION: "解"}
    _TYPE_LABEL = {"选": "选择", "填": "填空", "解": "解答"}
    _SEC_ICON = {"基础": "🟢 基础篇", "综合": "🔵 综合篇", "拓展": "🟣 拓展篇"}
    # 1000题(带篇):章内整体顺序编号,题号不分题型 → 单框;篇已在上方选。
    is_1000 = bool(book_pians)
    # (篇, 题型) 组合 → 题目。真题/1000题篇塌缩为空("")→ 每题型只一框、题号题型内连续。
    combos: dict[tuple[str, str], list] = {}
    for q in chapter_all:
        if is_1000:
            combos.setdefault(("", ""), []).append(q)   # 单桶:章内顺序号,不分题型
        else:
            sec_key = "" if is_zhenti else _SEC_SHORT.get(q.difficulty, "综合")
            combos.setdefault((sec_key, _TYPE_SHORT.get(q.question_type, "选")), []).append(q)

    def _resolve_ids(inputs: dict[tuple[str, str], str]) -> list[str]:
        """把各 (篇,题型) 框里的题号解析成精确题目 ID。序号取 ID 末段:
        880 四段 01-基础-选-03 → '03';真题三段 2010-选-01 → '01'(兼容不越界)。"""
        ids: list[str] = []
        for (sec, typ), text in inputs.items():
            present = {int(q.id.split("-")[-1]): q.id for q in combos.get((sec, typ), []) if q.id.split("-")[-1].isdigit()}
            for n in re.findall(r"\d+", text or ""):
                qid = present.get(int(n))
                if qid:
                    ids.append(qid)
        return ids

    # Quick Batch Marker Box & Export
    with st.expander("⚡ 批量标错与数据导出", expanded=True):
        if is_1000:
            _batch_hint = "刷完一章后，输入该章原书题号（章内整体顺序编号，不分题型），用逗号或空格隔开："
        elif is_zhenti:
            _batch_hint = "按 **题型** 分别输入该年真题题号（每个题型各自从 1 编号），用逗号或空格隔开："
        else:
            _batch_hint = "刷完一章后，按 **篇 × 题型** 分别输入原书题号（每个题型各自从 1 编号），用逗号或空格隔开："
        st.markdown(_batch_hint)
        batch_inputs: dict[tuple[str, str], str] = {}
        if is_1000:
            # 1000题:单框,章内整体顺序题号
            n_q = len(combos.get(("", ""), []))
            batch_inputs[("", "")] = st.text_input(
                f"题号（1-{n_q}）",
                placeholder="如: 1, 3, 5",
                key=f"p2_in_seq_{current_subject.value}_{target_book}_{target_pian or ''}_{target_ch}",
            )
        else:
            # 真题:单一空篇桶(每题型一框);880:三篇各一组
            _secs = [""] if is_zhenti else ["基础", "综合", "拓展"]
            for sec in _secs:
                sec_types = [t for t in ("选", "填", "解") if (sec, t) in combos]
                if not sec_types:
                    continue
                if not is_zhenti:  # 真题无篇分层,不显示篇标题
                    st.markdown(f"**{_SEC_ICON[sec]}**")
                cols = st.columns(len(sec_types))
                for col, typ in zip(cols, sec_types):
                    with col:
                        n_q = len(combos[(sec, typ)])
                        batch_inputs[(sec, typ)] = st.text_input(
                            f"{_TYPE_LABEL[typ]}题（1-{n_q}）",
                            placeholder="如: 1, 3, 5",
                            # key 含章节：切章节即换一组全新空框，不残留上一章敲的题号
                            key=f"p2_in_{sec}_{typ}_{current_subject.value}_{target_ch}",
                        )

        b_c1, b_c2, b_c3 = st.columns(3)
        with b_c1:
            if st.button("➕ 批量标记错题", type="primary", use_container_width=True, key=f"p2_batch_add_{current_subject.value}"):
                to_mark_ids = _resolve_ids(batch_inputs)
                if to_mark_ids:
                    state_mgr.batch_mark_wrong(to_mark_ids)
                    st.success(f"✓ 成功标记 {len(to_mark_ids)} 道错题！")
                    st.rerun()
                else:
                    st.warning("未匹配到有效题号，请检查输入的数字。")
        with b_c2:
            if st.button("🧹 批量移除错题", use_container_width=True, key=f"p2_batch_remove_{current_subject.value}"):
                to_unmark_ids = _resolve_ids(batch_inputs)
                if to_unmark_ids:
                    state_mgr.batch_unmark_wrong(to_unmark_ids)
                    st.success(f"✓ 成功移除 {len(to_unmark_ids)} 道题目！")
                    st.rerun()
        with b_c3:
            wrong_json = state_mgr.export_wrong_questions_json()
            st.download_button(
                f"📥 导出错题本备份",
                data=wrong_json.encode("utf-8"),
                file_name=f"我的880_{current_subject.value}_错题本备份.json",
                mime="application/json",
                use_container_width=True,
                key=f"p2_down_json_{current_subject.value}",
            )

        st.markdown("---")
        st.markdown("**📤 导入错题本备份**：上传此前导出的 JSON，跨设备 / 跨版本恢复错题（当前题库已不存在的题号会自动跳过）。")
        imp_c1, imp_c2 = st.columns([3, 1.4])
        with imp_c1:
            uploaded_backup = st.file_uploader(
                "选择错题本备份 JSON",
                type=["json"],
                key=f"p2_import_file_{current_subject.value}",
                label_visibility="collapsed",
            )
        with imp_c2:
            import_merge = st.checkbox("合并到现有", value=True, key=f"p2_import_merge_{current_subject.value}", help="勾选=与当前错题合并；取消=先清空再导入")
        if uploaded_backup is not None:
            if st.button("📤 确认导入", type="primary", use_container_width=True, key=f"p2_import_btn_{current_subject.value}"):
                try:
                    raw = uploaded_backup.getvalue().decode("utf-8")
                    valid_ids = _ids_of(raw_questions)
                    imported, skipped = state_mgr.import_wrong_questions_json(raw, valid_ids=valid_ids, merge=import_merge)
                    msg = f"✓ 成功导入 {imported} 道错题！"
                    if skipped:
                        msg += f" {skipped} 道因当前题库无此题号被跳过。"
                    st.success(msg)
                    st.rerun()
                except Exception as e:
                    st.error(f"导入失败：备份文件格式不正确（{e}）")

    # 分页控制器 (大幅减少组件渲染数量，消除 WebSocket 拥堵)
    total_q_count = len(ch_questions)
    if total_q_count > 25:
        pg_c1, pg_c2 = st.columns([1.5, 3.5])
        with pg_c1:
            page_size_str = st.selectbox("每页展示题数", ["25 题 (极速流畅)", "50 题", "全部展示（题多时较慢，建议分页）"], index=0, key=f"p2_pagesize_{current_subject.value}")
        
        if page_size_str.startswith("25"):
            page_size = 25
        elif page_size_str.startswith("50"):
            page_size = 50
        else:
            page_size = total_q_count

        total_pages = max(1, (total_q_count + page_size - 1) // page_size)
        with pg_c2:
            current_page = st.number_input(f"当前页码 (共 {total_pages} 页 · {total_q_count} 题)", min_value=1, max_value=total_pages, value=1, step=1, key=f"p2_page_{current_subject.value}")
        
        start_idx = (current_page - 1) * page_size
        end_idx = min(total_q_count, start_idx + page_size)
        display_questions = ch_questions[start_idx:end_idx]
    else:
        display_questions = ch_questions

    # Question Cards List in Chapter —— fragment 化：点「标为错题/移入历史/➕1」等按钮
    # 只局部刷新本卡片区（毫秒级），不再重跑整个脚本（其它 tab/侧边栏/URL 同步全部跳过）。
    # 筛选/分页控件在 fragment 外，改动时仍走全量 rerun 重建本区。
    @st.fragment()
    def render_marker_cards():
        # Question Cards List in Chapter (按 篇 -> 题型 分组展示,题号取 ID 第4段=原书题型内序号)
        st.markdown(f"#### 📖 {target_ch} · 共 {len(ch_questions)} 题")

        _SEC_ORDER =[(DifficultyLevel.BASIC, "🟢 基础篇"), (DifficultyLevel.COMPREHENSIVE, "🔵 综合篇"), (DifficultyLevel.ADVANCED, "🟣 拓展篇")]
        _TYPE_ORDER = [(QuestionType.CHOICE, "选择题"), (QuestionType.FILL_BLANK, "填空题"), (QuestionType.SOLUTION, "解答题")]

        def _seq_of(qid: str) -> int:
            parts = qid.split("-")
            # 序号取末段:880 四段取第4段,真题三段取第3段,均为题型内序号
            return int(parts[-1]) if parts and parts[-1].isdigit() else 0

        sections_to_show = []
        if is_zhenti:
            # 真题无篇分层,直接按题型分组(标题只显示题型)
            for qtype, type_label in _TYPE_ORDER:
                grp = [q for q in display_questions if q.question_type == qtype]
                if grp:
                    sections_to_show.append((f"📝 {type_label}", grp))
        else:
            for diff, sec_icon in _SEC_ORDER:
                for qtype, type_label in _TYPE_ORDER:
                    grp = [q for q in display_questions if q.difficulty == diff and q.question_type == qtype]
                    if grp:
                        sections_to_show.append((f"{sec_icon} · {type_label}", grp))

        for sec_title, sec_q_list in sections_to_show:
            # 总数/已标错取本章该组全量(chapter_all),不受分页与状态筛选影响。
            # 真题按题型全量(无篇);880 按 篇·题型 全量。
            diff0, qtype0 = sec_q_list[0].difficulty, sec_q_list[0].question_type
            if is_zhenti:
                full_group = [q for q in chapter_all if q.question_type == qtype0]
            else:
                full_group = [q for q in chapter_all if q.difficulty == diff0 and q.question_type == qtype0]
            sec_total = len(full_group)
            sec_wrong_n = sum(1 for q in full_group if state_mgr.is_wrong_marked(q.id))
            st.markdown(f"##### {sec_title} · 共 {sec_total} 题 · 已标错 {sec_wrong_n} 题")

            for q in sec_q_list:
                q_idx_in_sec = _seq_of(q.id)
                is_active = state_mgr.is_in_active_pool(q.id)
                is_temp_mastered = state_mgr.is_temporarily_mastered(q.id)
                w_cnt = state_mgr.get_wrong_count(q.id)
                diff_cls = "badge-basic" if q.difficulty == DifficultyLevel.BASIC else ("badge-adv" if q.difficulty == DifficultyLevel.ADVANCED else "badge-comp")

                with st.container(border=True, key=f"qcard-{q.id}"):
                    # Header Row with integrated top-right toggle & count buttons
                    if is_active:
                        th1, th2, th3 = st.columns([3.8, 1.4, 0.6])
                        with th1:
                            w2_header_html = (
                                f'<div style="display:flex; align-items:center; margin-top:2px;">'
                                f'<span style="font-weight:800; font-size:15px; color:#000000; margin-right:4px;">{q_idx_in_sec}.</span>'
                                f'</div>'
                            )
                            st.markdown(w2_header_html, unsafe_allow_html=True)
                        with th2:
                            st.button("❌ 移入历史错题", key=f"p2_arch_{q.id}_{current_subject.value}", type="primary", use_container_width=True, help="做题已掌握？点击移入历史错题档案（保留做错次数，不再强制抽取）", on_click=cb_archive_to_history, args=(q.id,))
                        with th3:
                            st.button("➕1", key=f"p2_inc_{q.id}_{current_subject.value}", use_container_width=True, help="又做错了？点击做错次数+1", on_click=cb_inc_wrong, args=(q.id, 1))

                    elif is_temp_mastered:
                        th1, th2, th3 = st.columns([3.8, 1.4, 0.9])
                        with th1:
                            w2_header_html = (
                                f'<div style="display:flex; align-items:center; margin-top:2px;">'
                                f'<span style="font-weight:800; font-size:15px; color:#000000; margin-right:4px;">{q_idx_in_sec}.</span>'
                                f'</div>'
                            )
                            st.markdown(w2_header_html, unsafe_allow_html=True)
                        with th2:
                            st.button("🎯 放回待练池", key=f"p2_react_{q.id}_{current_subject.value}", type="primary", use_container_width=True, help="点击重新放回活跃错题池参与组卷抽题", on_click=cb_reactivate_wrong, args=(q.id,))
                        with th3:
                            st.button("🗑️ 彻底删除", key=f"p2_del_{q.id}_{current_subject.value}", use_container_width=True, help="彻底从错题记录中移除", on_click=cb_remove_wrong, args=(q.id,))

                    else:
                        th1, th2 = st.columns([4.4, 1.2])
                        with th1:
                            w2_header_html = (
                                f'<div style="display:flex; align-items:center; margin-top:2px;">'
                                f'<span style="font-weight:800; font-size:15px; color:#000000; margin-right:4px;">{q_idx_in_sec}.</span>'
                                f'</div>'
                            )
                            st.markdown(w2_header_html, unsafe_allow_html=True)
                        with th2:
                            st.button("○ 标为错题", key=f"p2_toggle_{q.id}_{current_subject.value}", use_container_width=True, help="做错了？点击放入待练错题池", on_click=cb_toggle_wrong, args=(q.id,))

                    # 内联图片走 st.image,文字/公式/表格走 markdown
                    render_question_stem(q)
                    if q.options and not getattr(q, "stem_img", ""):
                        mc1, mc2 = st.columns(2)
                        for oi, opt in enumerate(q.options):
                            if oi % 2 == 0:
                                with mc1: st.markdown(opt)
                            else:
                                with mc2: st.markdown(opt)

                    with st.expander("查看答案与解析"):
                        tags_html = "".join(f'<span class="badge badge-tag">#{t}</span>' for t in q.tags) if q.tags else ""
                        if is_active:
                            if w_cnt >= state_mgr.STUBBORN_THRESHOLD:
                                status_badge = f'<span class="badge" style="background:#fff1f2; color:#be123c; border:1px solid #fda4af; font-weight:700;">🔥 顽固错题 · 累计做错 {w_cnt} 次</span>'
                            else:
                                status_badge = f'<span class="badge badge-adv" style="font-weight:700;">🎯 待练错题 · 累计做错 {w_cnt} 次</span>'
                        elif is_temp_mastered:
                            status_badge = f'<span class="badge" style="background:#fef3c7; color:#92400e; border:1px solid #fcd34d; font-weight:700;">🏆 历史错题 · 历史做错 {w_cnt} 次</span>'
                        else:
                            status_badge = ''

                        meta_tags_row = (
                            f'<div style="display:flex; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:8px;">'
                            f'<span class="badge badge-ch">《{getattr(q, "book", "880")}》</span>'
                            + diff_badge(q)
                            + f'<span class="badge badge-ch">{q.chapter}</span>'
                            f'<span class="badge badge-ch">{q.question_type.value}</span>'
                            f'<span style="font-size:11.5px; color:#64748b; font-family:monospace; margin-right:4px;">ID: {q.id}</span>'
                            f'{tags_html} {status_badge}'
                            f'</div>'
                        )
                        st.markdown(meta_tags_row, unsafe_allow_html=True)

                        # 错因标签选择（已标错题目的卡片里显示）
                        if is_active:
                            st.caption("错因：")
                            _cur_etag = getattr(state_mgr.wrong_questions.get(q.id), "error_tag", "") or ""
                            _etags = list(state_mgr.TAG_PRIORITY.keys())
                            _et_cols = st.columns(len(_etags) + 1)
                            for _ei, _et in enumerate(_etags):
                                with _et_cols[_ei]:
                                    _is_sel = (_cur_etag == _et)
                                    _btn_label = f"✓ {_et}" if _is_sel else _et
                                    st.button(_btn_label, key=f"p2_etag_{q.id}_{_et}_{current_subject.value}",
                                              use_container_width=True,
                                              type="primary" if _is_sel else "secondary",
                                              on_click=lambda _q=q.id, _t=_et: state_mgr.set_error_tag(_q, _t))
                            with _et_cols[-1]:
                                if _cur_etag:
                                    st.button("清除错因", key=f"p2_etag_clr_{q.id}_{current_subject.value}",
                                              use_container_width=True,
                                              on_click=lambda _q=q.id: state_mgr.set_error_tag(_q, ""))

                        if q.answer: st.markdown(f"**【参考答案】**：`{q.answer}`")
                        if q.solution: st.markdown(f"**【详细解析】**：\n{q.solution}")
                        if not q.answer:
                            _h880 = ans880_page_hint(q, with_answer=True)
                            if _h880:
                                st.caption(_h880)

    render_marker_cards()

    # ---- 底部翻页导航：一页显示所有题太卡时，切 25/50 分页逐页标错 ----
    if total_q_count > 25 and total_pages > 1:
        st.markdown("---")
        # 用 on_click 回调改页码：回调在按钮点击后、脚本 rerun 前执行，此时顶部 number_input
        # 尚未实例化，写其 key 安全；直接 if 分支写会在 widget 实例化后触发
        # StreamlitWidgetAlreadyInstantiatedError。
        _nav_key = f"p2_page_{current_subject.value}"
        # 权威总页数：非 widget key，每次 rerun 刷新，回调读取时永远最新
        _nav_total_key = f"p2_pages_total_{current_subject.value}"
        st.session_state[_nav_total_key] = total_pages

        def _nav_prev():
            _cur = int(st.session_state.get(_nav_key, 1))
            st.session_state[_nav_key] = max(1, _cur - 1)

        def _nav_next():
            _cur = int(st.session_state.get(_nav_key, 1))
            _t = int(st.session_state.get(_nav_total_key, total_pages))
            st.session_state[_nav_key] = min(_t, _cur + 1)

        nav1, nav2, nav3, nav4 = st.columns([1, 1, 2.2, 1.3])
        with nav1:
            st.button("⬅️ 上一页", key=f"p2_prev_{current_subject.value}", use_container_width=True,
                      disabled=(current_page <= 1), on_click=_nav_prev)
        with nav2:
            st.button("下一页 ➡️", key=f"p2_next_{current_subject.value}", use_container_width=True,
                      disabled=(current_page >= total_pages), on_click=_nav_next)
        with nav3:
            st.caption(f"第 {current_page} / {total_pages} 页 · 每页 {page_size} 题 · 共 {total_q_count} 题（顶部可改每页题数）")
        with nav4:
            if st.button("⬆️ 返回顶部筛选", key=f"p2_top_{current_subject.value}", use_container_width=True):
                st.session_state[f"p2_scroll_top_{current_subject.value}"] = True
                st.rerun()
        if st.session_state.get(f"p2_scroll_top_{current_subject.value}"):
            st.components.v1.html(
                "<script>setTimeout(function(){var el=window.parent.document.querySelector('section.main, section[data-testid=\"stMain\"], [data-testid=\"stMainBlockContainer\"]');if(el){el.scrollTo({top:0,behavior:'smooth'});}},120);</script>",
                height=0,
            )
            st.session_state[f"p2_scroll_top_{current_subject.value}"] = False


# -------------------------------------------------------------------------
# WORKSPACE 3: 我的错题本 (全科错题总览，看具体是哪几道)
# -------------------------------------------------------------------------
elif active_module == "📕 我的错题本":
    st.markdown(f"### 📕 {current_subject.value} 错题本 · 全科错题一览")

    # 全科所有曾错题(含已归档历史);按 待练/顽固/历史 分类
    # 用全量题库 raw_questions：错题本是"全科错题一览"，不能因为侧栏没勾某本书就把那本书的错题藏起来
    # （贾基85套卷/张宇1000题默认未勾选，用 all_questions 会导致它们的错题永远不显示、书籍筛选项也不出现）
    wb_all = [q for q in raw_questions if q.id in all_wrong_ids]

    def _wb_status(qid: str) -> str:
        """行标签用:最具体的状态 'stubborn' | 'active' | 'history' | ''。
        顽固是待练的子集(做错≥2),历史为已归档。"""
        if state_mgr.is_in_active_pool(qid):
            return "stubborn" if state_mgr.get_wrong_count(qid) >= state_mgr.STUBBORN_THRESHOLD else "active"
        if state_mgr.is_temporarily_mastered(qid):
            return "history"
        return ""

    # 概览语义与侧边栏画像一致:待练=全部活跃错题(含顽固);顽固=其中做错≥2的子集;历史=已归档
    wb_active_all = [q for q in wb_all if state_mgr.is_in_active_pool(q.id)]
    wb_stubborn = [q for q in wb_active_all if state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD]
    wb_history = [q for q in wb_all if state_mgr.is_temporarily_mastered(q.id)]

    _wb_today = state_mgr._today()

    def _wb_due_delta(qid):
        """距到期的天数：负=逾期，0=今天，正=未来；历史/无记录返回 None。"""
        rec = state_mgr.wrong_questions.get(qid)
        if rec is None or not state_mgr.is_in_active_pool(qid):
            return None
        try:
            return (state_mgr._due_date(rec, _wb_today) - _wb_today).days
        except Exception:
            return None


    _wb_due_today = sum(1 for _q in wb_active_all if _wb_due_delta(_q.id) == 0)
    _wb_overdue = sum(1 for _q in wb_active_all if (_wb_due_delta(_q.id) is not None and _wb_due_delta(_q.id) < 0))
    st.markdown(
        '<div class="wb-kpi">'
        f'<div class="wb-kpi-card"><div class="wb-kpi-k">🎯 待练错题</div>'
        f'<div class="wb-kpi-v">{len(wb_active_all)}</div><div class="wb-kpi-s">含顽固 {len(wb_stubborn)} 道</div></div>'
        f'<div class="wb-kpi-card wb-kpi-warm"><div class="wb-kpi-k">⏰ 待复习</div>'
        f'<div class="wb-kpi-v">{_wb_overdue + _wb_due_today}</div><div class="wb-kpi-s">逾期 {_wb_overdue} · 今日 {_wb_due_today}</div></div>'
        f'<div class="wb-kpi-card wb-kpi-hot"><div class="wb-kpi-k">🔥 顽固错题</div>'
        f'<div class="wb-kpi-v">{len(wb_stubborn)}</div><div class="wb-kpi-s">错≥2 次</div></div>'
        f'<div class="wb-kpi-card wb-kpi-cool"><div class="wb-kpi-k">🏆 历史错题</div>'
        f'<div class="wb-kpi-v">{len(wb_history)}</div><div class="wb-kpi-s">已归档</div></div>'
        '</div>',
        unsafe_allow_html=True,
    )

    if not wb_all:
        st.info("还没有标记任何错题。去『🏷️ 题库逐题标错』把做错的题录进来，这里就能看到全科错题清单。")
    else:
        # 导出错题本备份
        st.download_button(
            "📥 导出错题本备份 (JSON)",
            data=state_mgr.export_wrong_questions_json().encode("utf-8"),
            file_name=f"错题本_{current_subject.value}.json",
            mime="application/json",
            key=f"wb_export_{current_subject.value}",
        )

        # 筛选行:书籍 / 状态 / 章节 / 题型
        f0, f1, f2, f3 = st.columns(4)
        with f0:
            wb_books = ["全部"] + sorted({getattr(q, "book", "880") for q in raw_questions})
            wb_book_pick = st.selectbox("书籍", wb_books, index=0, key=f"wb_book_{current_subject.value}")
        with f1:
            wb_status_pick = st.selectbox(
                "状态", ["全部", "🎯 待练", "🔥 顽固", "🏆 历史"], index=0,
                key=f"wb_status_{current_subject.value}")
        with f2:
            wb_chs = ["全部"] + _CH12_ALL
            _wb_ch_key = f"wb_ch_{current_subject.value}"
            # 章节选项从「各书原始章名」换成了固定十二章，旧会话里可能存着已不存在的值，
            # 先清掉再建控件，避免 selectbox 拿到非法值。
            if st.session_state.get(_wb_ch_key) not in wb_chs:
                st.session_state[_wb_ch_key] = "全部"
            wb_ch_pick = st.selectbox(
                "章节（按李林 880 十二章）", wb_chs, index=0, key=_wb_ch_key)
        with f3:
            wb_type_pick = st.selectbox(
                "题型", ["全部", "选择题", "填空题", "解答题"], index=0,
                key=f"wb_type_{current_subject.value}")

        _STATUS_LABEL = {
            "active": ('🎯 待练错题', 'badge-adv'),
            "stubborn": ('🎯 待练 · 🔥 顽固', 'badge-wrong'),  # 顽固也是待练的一种
            "history": ('🏆 历史错题', 'badge-comp'),
        }

        # ===== 排序 / 分组 / 搜索 / 表格模式 =====

        def _wb_due_text(qid):
            d = _wb_due_delta(qid)
            if d is None:
                return "🏆 已归档"
            if d < 0:
                return f"⏰ 逾期 {-d} 天"
            if d == 0:
                return "🔔 今日到期"
            return f"⏳ 还剩 {d} 天"

        def _wb_due_cls(qid):
            d = _wb_due_delta(qid)
            if d is None:
                return "wb-gold"
            if d < 0:
                return "wb-red"
            if d == 0:
                return "wb-orange"
            if d <= 3:
                return "wb-blue"
            return "wb-grey"

        def _wb_type_text(q):
            return getattr(getattr(q, "question_type", None), "value", "") or ""

        _wb_kw = st.text_input(
            "🔍 搜索（题号 / 题干关键词，留空显示全部）",
            key=f"wb_kw_{current_subject.value}",
            placeholder="例：03-基础-选-10 / 极限 / 隐函数",
        ).strip()
        _wb_kw_low = _wb_kw.lower()

        def _wb_hit(q):
            if not _wb_kw_low:
                return True
            if _wb_kw_low in q.id.lower():
                return True
            return _wb_kw_low in (q.stem or "").replace("$", "").lower()

        # 应用筛选(待练=全部活跃含顽固;顽固=活跃且做错≥2 —— 与概览重叠语义一致)
        def _wb_pass(q):
            if wb_book_pick != "全部" and getattr(q, "book", "880") != wb_book_pick:
                return False
            active = state_mgr.is_in_active_pool(q.id)
            if wb_status_pick == "🎯 待练" and not active:
                return False
            if wb_status_pick == "🔥 顽固" and not (active and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD):
                return False
            if wb_status_pick == "🏆 历史" and not state_mgr.is_temporarily_mastered(q.id):
                return False
            if wb_ch_pick != "全部" and _norm_ch12(q.chapter) != wb_ch_pick:
                return False
            if wb_type_pick != "全部" and _wb_type_text(q) != wb_type_pick:
                return False
            return _wb_hit(q)


        shown = sorted([q for q in wb_all if _wb_pass(q)], key=lambda q: parse_qid_tuple(q.id))
        st.caption(f"共 {len(shown)} 道（按题号排序）" + (f" · 搜索「{_wb_kw}」" if _wb_kw else ""))

        # 2026-11-02 起：做题模式与错因编辑固定开启（用户要求默认打开、不再给关闭入口）
        if len(shown) > 60:
            st.caption(f"⚠️ 当前筛选 {len(shown)} 道较多，建议先按章节/题型缩小范围")

        # 卡片分批渲染：默认 40 道，防止一次画几百张卡；表格模式不分批。
        _wb_limit_key = f"wb_view_limit_{current_subject.value}"
        if _wb_limit_key not in st.session_state:
            st.session_state[_wb_limit_key] = 20
        elif wb_ch_pick != "全部" and st.session_state[_wb_limit_key] != 20:
            st.session_state[_wb_limit_key] = 20
        if wb_ch_pick == "全部" and len(shown) > st.session_state[_wb_limit_key]:
            shown_render = shown[: st.session_state[_wb_limit_key]]
        else:
            shown_render = shown

        with st.expander("📄 导出错题本 PDF（当前筛选 · 三种作答版式 + 详细解析）", expanded=False):
            # 导出【当前筛选结果】（书籍/状态/章节/题型 都生效）；题量选择属于"导出集合选择"，保留。
            if shown:
                _rp_c1, _rp_c2 = st.columns(2)
                with _rp_c1:
                    _rp_n = st.selectbox(
                        "本次导出题量", ["全部", "10", "15", "20", "30"], index=0,
                        key=f"wb_rp_n_{current_subject.value}",
                    )
                with _rp_c2:
                    _rp_shuffle = st.checkbox("打乱顺序", value=False, key=f"wb_rp_shuf_{current_subject.value}")
                _shown_qs = list(shown)
                if _rp_n != "全部":
                    _shown_qs = _shown_qs[:int(_rp_n)]
                if _rp_shuffle:
                    import random as _rnd_rp
                    _rnd_rp.Random(42).shuffle(_shown_qs)
                _wb_ids = tuple(q.id for q in _shown_qs)
                _wb_sig = hashlib.md5("|".join(_wb_ids).encode("utf-8")).hexdigest()[:8]
                _wb_pdf_id = f"错题本_{current_subject.value}_{len(_shown_qs)}题_{_wb_sig}"
                _wb_missing_now = [q for q in _shown_qs if not (q.answer and q.solution)]
                render_eb_pdf_panel(
                    sig=_wb_sig,
                    qs=_shown_qs,
                    paper_id=_wb_pdf_id,
                    subject_str=current_subject.value,
                    user_api_key=user_api_key,
                    missing_qs=_wb_missing_now,
                    ai_ready_key=f"wb_ai_ready_{current_subject.value}_{_wb_sig}",
                    title=f"错题本 · {current_subject.value} · 共 {len(_shown_qs)} 题",
                    editions=(
                        PDFEdition.WORKBOOK_A4.value,
                        PDFEdition.COMPACT_A4.value,
                        PDFEdition.REAL_EXAM.value,
                        PDFEdition.SOLUTION.value,
                    ),
                    key_prefix=f"wb_{_wb_sig}",
                )
            else:
                st.caption("当前筛选没有题目，无法导出。")

        def _do_wb_review(qid: str, correct: bool) -> None:
            f = apply_grade(qid, correct, "wrongbook")
            if not f["save_ok"]:
                st.session_state["wb_flash"] = ("warn", "这道题已不在错题本里，请刷新")
            elif f["changed"]:
                if f["was_due"] and f["left"] is not None:
                    st.session_state["wb_flash"] = (
                        "ok" if correct else "wrong",
                        f"已完成，今日到期剩余 {f['left']} 题" if correct else f"已记录（明日再练），今日到期剩余 {f['left']} 题",
                    )
                else:
                    st.session_state["wb_flash"] = (
                        "ok" if correct else "wrong",
                        f"已记录，下次复习：{f['next'] or '—'}" if correct else "已记录，明日再练",
                    )
            else:
                st.session_state["wb_flash"] = ("info", "今日已记录过此题，未重复计入")
            st.session_state["wb_feedback"] = {
                "qid": qid, "ok": bool(correct), "stage": f["stage"],
                "next": f["next"], "left": f["left"],
            }
            _rc = st.session_state.setdefault("wb_recent", [])
            _rc.append((qid, bool(correct)))
            del _rc[:-5]
            # 仅重跑错题本卡片 fragment，避免整页重跑导致卡顿
            st.rerun(scope="fragment")

        @st.fragment()
        def render_wrongbook_cards():
            # 消费上次操作反馈（rerun 后显示，避免丢 toast）
            _flash = st.session_state.pop("wb_flash", None)
            _fb = st.session_state.pop("wb_feedback", None)   # 常驻横幅：必须无条件取出，否则无 flash 时会 NameError
            if _flash:
                _fk, _fmsg = _flash
                if _fk == "ok":
                    st.toast(f"✅ {_fmsg}")
                elif _fk == "wrong":
                    st.toast(f"❌ {_fmsg}")
                elif _fk == "info":
                    st.toast(f"✓ {_fmsg}")
                else:
                    st.toast(f"⚠️ {_fmsg}")
            if _fb:
                _bits = [f"**{_fb['qid']}**", ("做对了" if _fb["ok"] else "又错了一次")]
                if _fb.get("stage") is not None:
                    _bits.append(f"阶段 {_fb['stage']}")
                if _fb.get("next"):
                    _bits.append(f"下次复习 {_fb['next']}")
                if _fb.get("left") is not None:
                    _bits.append(f"今日还剩 {_fb['left']} 道")
                _line = " · ".join(_bits)
                if _fb["ok"]:
                    st.success(f"✅ 已记录：{_line}")
                else:
                    st.error(f"❌ 已记录：{_line}")
            _recent = st.session_state.get("wb_recent") or []
            if _recent:
                st.caption("最近判过：" + " ｜ ".join(
                    f"{'✅' if _ok else '❌'} {_q}" for _q, _ok in list(reversed(_recent))[:5]))
            _wb_cur = tuple(q for q in shown_render if state_mgr.is_in_active_pool(q.id) or state_mgr.is_temporarily_mastered(q.id))
            if not _wb_cur:
                # 书是固定列出的（全量题库四本），空态要分清两种情况：
                # ①这本书一条错题都没有 → 给"怎么才会有错题"的指引
                # ②这本书有错题、但被状态/章节/题型筛掉了 → 提示调整筛选，别让用户以为错题丢了
                if wb_book_pick == "全部":
                    st.info("当前筛选下没有错题。")
                else:
                    _wb_book_total = sum(1 for q in wb_all if getattr(q, "book", "880") == wb_book_pick)
                    if _wb_book_total:
                        st.info(
                            f"「{wb_book_pick}」共有 {_wb_book_total} 条错题，但都不符合当前的"
                            f"状态 / 章节 / 题型筛选，调整筛选即可看到。"
                        )
                    else:
                        st.info(f"「{wb_book_pick}」这本书目前还没有错题。")
            def _wb_render_card(q):
                """卡片：默认展开（题干/选项/答案/按钮直接可见），点「收起」只折叠这一张。"""
                # 每道题一个浅色卡片容器（CSS 见 _WB_CARD_CSS 的 .st-key-wbcard-）
                with st.container(border=False, key=f"wbcard-{q.id}"):
                    stt = _wb_status(q.id)
                    w_cnt = state_mgr.get_wrong_count(q.id)
                    label, _ = _STATUS_LABEL.get(stt, ('', ''))
                    _pills = f'<span class="wb-pill {_wb_due_cls(q.id)}">{html.escape(_wb_due_text(q.id))}</span>'
                    if label:
                        _pills += f'<span class="wb-pill wb-grey">{html.escape(label)}</span>'
                    _head = (
                        '<div class="wb-hd">' + _pills +
                        f'<span class="wb-qid">{html.escape(str(q.id))}</span>' +
                        f'<span class="wb-meta">{html.escape(str(q.chapter))} · '
                        f'{html.escape(_wb_type_text(q))} · 做错 {w_cnt} 次</span>'
                        '</div>'
                    )
                    _closed_key = f"wb_closed_{current_subject.value}"
                    _closed = st.session_state.setdefault(_closed_key, set())
                    _is_open = q.id not in _closed
                    _hc1, _hc2 = st.columns([9, 1.5])
                    with _hc1:
                        st.markdown(_head, unsafe_allow_html=True)
                    with _hc2:
                        if st.button(
                            "收起 ▲" if _is_open else "展开 ▼",
                            key=f"wb_tog_{q.id}", use_container_width=True,
                        ):
                            if _is_open:
                                _closed.add(q.id)
                            else:
                                _closed.discard(q.id)
                            st.session_state[_closed_key] = _closed
                            st.rerun(scope="fragment")
                    if not _is_open:
                        return
                    render_question_stem(q)
                    if q.options and not getattr(q, "stem_img", ""):
                        oc1, oc2 = st.columns(2)
                        for oi, opt in enumerate(q.options):
                            (oc1 if oi % 2 == 0 else oc2).markdown(opt)
                    # 答案/解析直接平铺，不再折叠（错题本是"看懂了再练"，不是考场）
                    if q.answer:
                        st.markdown(f"**【参考答案】**：`{q.answer}`")
                    if q.solution:
                        st.markdown(f"**【详细解析】**：\n{q.solution}")
                    if not q.answer:
                        _h880 = ans880_page_hint(q, with_answer=False)
                        if _h880:
                            st.caption(_h880)
                    b1, b2, b3, b4 = st.columns(4)
                    import time as _t_wb_render
                    st.session_state.setdefault(f"_seen_{q.id}", _t_wb_render.time())
                    if stt in ("active", "stubborn"):
                            with b1:
                                if st.button("✅ 做对", type="primary", key=f"wb_ok_{q.id}", use_container_width=True,
                                             help="本次做对，推进艾宾浩斯复习间隔"):
                                    _do_wb_review(q.id, correct=True)
                            with b2:
                                if st.button("❌ 又错", key=f"wb_again_{q.id}", use_container_width=True,
                                             help="本次做错，纳入复习：明天再练"):
                                    _do_wb_review(q.id, correct=False)
                            with b3:
                                st.button("🏆 归为历史", key=f"wb_arch_{q.id}", use_container_width=True,
                                          help="已掌握，移出待练池、归档为历史错题", on_click=cb_archive_to_history, args=(q.id,))
                            with b4:
                                st.button("🗑️ 删除", key=f"wb_del_{q.id}", use_container_width=True,
                                          help="彻底从错题记录中移除", on_click=cb_remove_wrong, args=(q.id,))
                    elif stt == "history":
                        with b1:
                            st.button("🎯 放回待练", key=f"wb_react_{q.id}", type="primary", use_container_width=True,
                                      help="重新放回活跃错题池参与组卷", on_click=cb_reactivate_wrong, args=(q.id,))

                    _tags = list(state_mgr.TAG_PRIORITY.keys())
                    _cur_tag = getattr(state_mgr.wrong_questions.get(q.id), "error_tag", "概念模糊")
                    _tk = f"wbtag_{q.id}"
                    if st.session_state.get(_tk) not in _tags:
                        st.session_state[_tk] = _cur_tag if _cur_tag in _tags else _tags[0]

                    def _apply_tag(_qid=q.id, _key=_tk):
                        state_mgr.set_error_tag(_qid, st.session_state.get(_key, ""))

                    st.selectbox(
                        "错因（决定每日错题优先权重）",
                        _tags,
                        key=_tk,
                        on_change=_apply_tag,
                        help="方法不会=最该重做；计算失误=只需重算一遍；其他=不影响权重",
                    )


            # ---------- 分组 ----------
            def _wb_qnum(_qid):
                _t = _qid.rsplit("-", 1)[-1]
                return int(_t) if _t.isdigit() else 0

            _wb_groups = []
            def _wb_group_of(_q):
                """分组键：(kind, key)。真题按年份；亚瑟50套按套号；其余返回 None（走平铺）。"""
                _yy = str(getattr(_q, "year", "") or "")
                if _yy:
                    return ("year", _yy)
                if (getattr(_q, "book", "") or "") == "亚瑟50套":
                    _head = _q.id.split("-")[0]
                    if _head.isdigit():
                        return ("paper", _head)
                return None

            _wb_gkeys = [_wb_group_of(q) for q in shown]
            _wb_grouped = bool(shown) and all(k is not None for k in _wb_gkeys)
            if _wb_grouped:
                # 分组视图：真题按年份（新→旧）、亚瑟50套按套号（小→大），
                # 只渲染「当前选中那一组」的卡片，其余组完全不执行渲染。
                _gbuckets = {}
                for _q, _k in zip(shown, _wb_gkeys):
                    _gbuckets.setdefault(_k, []).append(_q)

                def _glabel(_k):
                    if _k[0] == "year":
                        return f"📄 {_k[1]} 年真题错题"
                    _n = int(_k[1]) - 5000 if int(_k[1]) > 5000 else int(_k[1])
                    return f"📄 第{_n}套"

                def _gorder(_k):
                    if _k[0] == "year":
                        return (0, -int(_k[1]) if str(_k[1]).isdigit() else 0, _k[1])
                    return (1, int(_k[1]), _k[1])

                _groups = [
                    (_k, _glabel(_k), sorted(_gbuckets[_k], key=lambda x: _wb_qnum(x.id)))
                    for _k in sorted(_gbuckets, key=_gorder)
                ]
                _ykey = f"wb_grp_pick_{current_subject.value}"
                _gids = [_k for _k, _, _ in _groups]
                if st.session_state.get(_ykey) not in _gids:
                    st.session_state[_ykey] = _gids[0]
                st.caption("选择要看的年份 / 套卷（只加载选中的那一项，其余不渲染）")
                _ycols = st.columns(6)
                for _iy, (_k, _klab, _kqs) in enumerate(_groups):
                    with _ycols[_iy % 6]:
                        _btxt = _klab.replace("📄 ", "")
                        if st.button(
                            f"{_btxt}（{len(_kqs)}）",
                            key=f"wb_gbtn_{current_subject.value}_{_k[0]}_{_k[1]}",
                            type=("primary" if st.session_state[_ykey] == _k else "secondary"),
                            use_container_width=True,
                        ):
                            st.session_state[_ykey] = _k
                            st.rerun(scope="fragment")
                _picked_g = st.session_state[_ykey]
                _pqs = next((_qs for _k, _, _qs in _groups if _k == _picked_g), [])
                # 标题里的名称与道数一律由 _pqs 反推，保证「标题说哪一组」和「下面列的是哪一组」永远一致
                _plab = f"{_glabel(_picked_g)} · {len(_pqs)} 道（按题号）"
                st.markdown(f"**{_plab}**")
                for q in _pqs:
                    _wb_render_card(q)
            else:
                # 平铺（多本书混排）：按预算分批，底部「显示更多」继续加载
                _wb_budget = st.session_state[_wb_limit_key]
                _flat = shown[:_wb_budget]
                for q in _flat:
                    _wb_render_card(q)
                if len(_flat) < len(shown):
                    if st.button(
                        f"⬇️ 显示更多（还剩 {len(shown) - len(_flat)} 道）",
                        key=f"wb_more_{current_subject.value}", use_container_width=True,
                    ):
                        st.session_state[_wb_limit_key] += 20
                        st.rerun(scope="fragment")



        render_wrongbook_cards()
# -------------------------------------------------------------------------
# WORKSPACE 4: 全科考点覆盖与错题画像 (进度雷达)
# -------------------------------------------------------------------------
elif active_module == "📈 全科考点雷达":
    st.markdown(f"### 📈 {current_books_str} · {current_subject.value} 考点覆盖与错题画像")

    cov_chapters = state_mgr.historical_covered_chapters & default_target_chapters
    total_target_n = max(1, len(default_target_chapters))
    cov_ratio_val = len(cov_chapters) / total_target_n

    # Top Metrics Grid
    c_m1, c_m2, c_m3, c_m4 = st.columns(4)
    with c_m1: st.metric("🎯 待练错题", f"{subject_wrong_count} 题")
    with c_m2: st.metric("🏆 历史错题", f"{past_wrong_count} 题")
    with c_m3: st.metric("🔥 顽固错题", f"{repeated_wrong_count} 题")
    with c_m4: st.metric("📊 考点覆盖率", f"{cov_ratio_val * 100:.1f}%")

    st.markdown(
        f"""
        <div class="glass-card" style="background:linear-gradient(135deg, #f0fdf4 0%, #ffffff 100%); border:1px solid #bbf7d0; margin-top:12px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
                <span style="font-size:15px; font-weight:800; color:#166534;">🎯 章节覆盖进度</span>
                <span style="font-size:16px; font-weight:900; color:#059669;">{cov_ratio_val * 100:.1f}% · {len(cov_chapters)} / {total_target_n} 章节</span>
            </div>
        """,
        unsafe_allow_html=True,
    )
    st.progress(min(1.0, cov_ratio_val))

    # Badge Pill Matrix
    p_html = []
    for ch in loaded_chapters:
        is_c = ch in cov_chapters
        ch_wrong_n = sum(1 for q in subject_wrong_pool if q.chapter == ch)
        ch_stubb_n = sum(1 for q in subject_wrong_pool if q.chapter == ch and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)
        cls_name = "radar-pill-done" if is_c else "radar-pill-todo"
        sym = "✓ " if is_c else "○ "
        wrong_str = ""
        if ch_wrong_n > 0:
            stubb_str = f" · 🔥{ch_stubb_n}" if ch_stubb_n > 0 else ""
            wrong_str = f" · 错{ch_wrong_n}{stubb_str}"
        p_html.append(f'<span class="radar-pill {cls_name}">{sym}{ch}{wrong_str}</span>')

    st.markdown("".join(p_html) + "</div>", unsafe_allow_html=True)

    # 顽固错题重点攻坚清单
    stubborn_qs = [q for q in subject_active_wrong_pool if state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD]
    stubborn_qs.sort(key=lambda q: state_mgr.get_wrong_count(q.id), reverse=True)
    if stubborn_qs:
        with st.expander(f"🔥 本科目共 {len(stubborn_qs)} 道高频顽固错题重点攻坚清单", expanded=True):
            for sq in stubborn_qs:
                cnt = state_mgr.get_wrong_count(sq.id)
                tags_s = " ".join(f"#{t}" for t in sq.tags[:2])
                sq_row_html = (
                    f'<div style="display:flex; justify-content:space-between; align-items:center; padding:6px 10px; margin-bottom:6px; background:#fff1f2; border:1px solid #fda4af; border-radius:6px;">'
                    f'<div>'
                    f'<span style="font-weight:800; color:#be123c; font-family:monospace; margin-right:8px;">{sq.id}</span>'
                    f'<span style="font-size:12px; color:#475569; margin-right:8px;">[{sq.chapter}] [{sq.difficulty.value}]</span>'
                    f'<span style="font-size:11.5px; color:#64748b;">{tags_s}</span>'
                    f'</div>'
                    f'<span class="badge" style="background:#be123c; color:#ffffff; font-weight:800;">做错 {cnt} 次</span>'
                    f'</div>'
                )
                st.markdown(sq_row_html, unsafe_allow_html=True)

    # Category Breakdowns
    s_c1, s_c2, s_c3 = st.columns(3)
    with s_c1:
        st.markdown("##### 📐 高等数学")
        adv_chs = [c for c in loaded_chapters if any(q.chapter == c and q.category == ChapterCategory.ADVANCED_MATH for q in all_questions)]
        adv_cov = [c for c in adv_chs if c in cov_chapters]
        st.markdown(f"**覆盖进度**：`{len(adv_cov)} / {len(adv_chs)}` 章节")
        for ch in adv_chs:
            ch_w = sum(1 for q in subject_wrong_pool if q.chapter == ch)
            ch_st = sum(1 for q in subject_wrong_pool if q.chapter == ch and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)
            st_text = f" · 🔥顽固{ch_st}" if ch_st > 0 else ""
            w_tag = f" <span style='color:#e11d48; font-size:12px;'>[错{ch_w}题{st_text}]</span>" if ch_w > 0 else ""
            st.markdown(f"{'✅' if ch in cov_chapters else '⏳'} {ch}{w_tag}", unsafe_allow_html=True)

    with s_c2:
        st.markdown("##### 🔢 线性代数")
        lin_chs = [c for c in loaded_chapters if any(q.chapter == c and q.category == ChapterCategory.LINEAR_ALGEBRA for q in all_questions)]
        lin_cov = [c for c in lin_chs if c in cov_chapters]
        st.markdown(f"**覆盖进度**：`{len(lin_cov)} / {len(lin_chs)}` 章节")
        for ch in lin_chs:
            ch_w = sum(1 for q in subject_wrong_pool if q.chapter == ch)
            ch_st = sum(1 for q in subject_wrong_pool if q.chapter == ch and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)
            st_text = f" · 🔥顽固{ch_st}" if ch_st > 0 else ""
            w_tag = f" <span style='color:#e11d48; font-size:12px;'>[错{ch_w}题{st_text}]</span>" if ch_w > 0 else ""
            st.markdown(f"{'✅' if ch in cov_chapters else '⏳'} {ch}{w_tag}", unsafe_allow_html=True)

    with s_c3:
        st.markdown("##### 🎲 概率论与数理统计")
        prob_chs = [c for c in loaded_chapters if any(q.chapter == c and q.category == ChapterCategory.PROBABILITY for q in all_questions)]
        if not prob_chs:
            st.info("本科目不考概率统计")
        else:
            prob_cov = [c for c in prob_chs if c in cov_chapters]
            st.markdown(f"**覆盖进度**：`{len(prob_cov)} / {len(prob_chs)}` 章节")
            for ch in prob_chs:
                ch_w = sum(1 for q in subject_wrong_pool if q.chapter == ch)
                ch_st = sum(1 for q in subject_wrong_pool if q.chapter == ch and state_mgr.get_wrong_count(q.id) >= state_mgr.STUBBORN_THRESHOLD)
                st_text = f" · 🔥顽固{ch_st}" if ch_st > 0 else ""
                w_tag = f" <span style='color:#e11d48; font-size:12px;'>[错{ch_w}题{st_text}]</span>" if ch_w > 0 else ""
                st.markdown(f"{'✅' if ch in cov_chapters else '⏳'} {ch}{w_tag}", unsafe_allow_html=True)


# =========================================================================

# -------------------------------------------------------------------------
# WORKSPACE 5: 每日错题（艾宾浩斯抗遗忘独立模块）
# -------------------------------------------------------------------------
elif active_module == "📅 每日错题":
    st.markdown("### 📅 每日错题 · 艾宾浩斯抗遗忘")
    st.caption("到期优先、逾期越久越靠前；高数证明题每日最多 1 道，线代证明题正常保留；做对间隔翻倍、做错隔天回炉。")
    _q_by_id2 = {q.id: q for q in raw_questions}  # 全量题库(含真题):每日错题需展示跨书籍的真题错题,不能用当前书籍过滤后的 all_questions
    # P1-8 配额与剩余天数挂钩（纯显示，active_count 与题库求交）
    from datetime import date as _date_p18
    _EXAM_DATE = _date_p18(2026, 12, 19)
    _days_left = (_EXAM_DATE - _date_p18.today()).days
    _valid_ids = set(_q_by_id2.keys())
    _active_count = len([q for q in state_mgr.wrong_questions if q in _valid_ids and state_mgr.is_in_active_pool(q)])
    _EB_DAILY = 11  # 每日安排道数（2026-10-27 用户定为 11 道）
    if _days_left <= 0:
        st.markdown(
            f'<div style="background:#fef3c7;border:1px solid #f59e0b;border-radius:10px;'
            f'padding:8px 14px;margin:4px 0 10px 0;font-size:13px;color:#92400e;">'
            f'📅 初试已结束（{_EXAM_DATE.isoformat()}）</div>',
            unsafe_allow_html=True,
        )
    else:
        _daily_needed = _active_count / _days_left
        _need_red = _daily_needed > _EB_DAILY
        _need_color = "#ef4444" if _need_red else ("#f59e0b" if _daily_needed > _EB_DAILY * 0.7 else "#10b981")
        st.markdown(
            f'<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;'
            f'padding:8px 14px;margin:4px 0 10px 0;font-size:13px;color:#475569;">'
            f'📅 距初试 <b>{_days_left}</b> 天 · 待复习 <b>{_active_count}</b> 道 · '
            f'日均需练 <b>{_daily_needed:.1f}</b> 道/天（配额 {_EB_DAILY}）'
            f'<span style="color:{_need_color};font-weight:600;">{" ⚠️ 超配额" if _need_red else ""}</span>'
            f'</div>',
            unsafe_allow_html=True,
        )
    st.markdown("---")
    _eb_list_key = f"eb_list_{current_subject.value}"
    # 今日已处理集合（做对/又错/没做都计入）：防止重新 select 或"再开 11 道"把当天已处理题拉回
    # (DS终审13高危-3)key 带日期后缀:session_state 里的 processed 不得跨天累积,
    # 否则用户页面常驻过夜后,第二天该复习的题会被昨天的陈旧 processed 挡住
    from datetime import datetime as _dt_eb
    _eb_today_s = _dt_eb.now().strftime("%Y-%m-%d")
    _eb_processed_key = f"eb_processed_{current_subject.value}_{_eb_today_s}"
    # 清理旧版无日期后缀的 key(升级兼容,避免 session 残留)(DS终审14建议)
    st.session_state.pop(f"eb_processed_{current_subject.value}", None)
    _eb_processed = set(state_mgr.get_processed_today()) | set(st.session_state.get(_eb_processed_key, ()))  # 持久化(刷新不失效) + 会话级

    # 今日安排持久化：每天首次进入自动选一批并记录；刷新后恢复同一份安排（减去已处理），不再自动生成新题
    # 考点覆盖：qid -> 章节 映射，选题按章节轮转，11 道尽量覆盖不同考点
    # 考点覆盖：qid -> 章节 映射（无 chapter 的题回退到 qid 前缀作伪章节，防止全部落入空桶稀释覆盖）
    _eb_chapter_map = {qid: (_q_by_id2[qid].chapter or qid.split("-")[0] or "其他") for qid in _q_by_id2}
    # 复盘临时题包：按日期覆盖当天安排，优先级高于常规 get_assigned_today。
    # 仅当题号在当前题库且仍在 active 错题池时启用；缺题逐条提示，绝不静默少题。
    _eb_override = _daily_override_for_today(_eb_today_s, current_subject.value)
    _eb_override_active = False
    _eb_assigned = state_mgr.get_assigned_today()
    if _eb_override:
        _ov_all = list(_eb_override["question_ids"])
        _ov_ids = [q for q in _ov_all if q in _q_by_id2 and state_mgr.is_in_active_pool(q)]
        _ov_missing = [q for q in _ov_all if q not in _q_by_id2 or not state_mgr.is_in_active_pool(q)]
        if _ov_ids:
            _eb_override_active = True
            _eb_assigned = _ov_ids
            st.markdown(
                '<div style="background:#f3e8ff;border:1px solid #a855f7;border-radius:10px;'
                'padding:10px 14px;margin:4px 0 10px 0;font-size:13px;color:#6b21a8;">'
                f'📌 <b>{html.escape(str(_eb_override.get("title", "复盘临时题包")))}</b><br>'
                f'{html.escape(str(_eb_override.get("reason", "")))}<br>'
                f'共 {len(_ov_ids)} 道 · 审核：{html.escape(str(_eb_override.get("reviewed_by", "")))} · '
                '不改错题本，判分照常写入艾宾浩斯；退出后恢复常规每日错题。'
                '</div>',
                unsafe_allow_html=True,
            )
            if _ov_missing:
                st.warning("临时题包有题号不在 active 错题池，已跳过：" + "、".join(_ov_missing))
            if st.button("退出临时题包（恢复常规每日错题）", key=f"eb_ov_exit_{current_subject.value}",
                         use_container_width=True):
                if _disable_daily_override():
                    st.session_state[_eb_list_key] = []
                    st.rerun()
                else:
                    st.error("退出临时题包失败：配置写入失败，请检查 user_data 目录权限后重试。")
        else:
            st.warning("临时题包的题号都不在当前 active 错题池，已回退常规每日错题。")
    if not _eb_assigned:
        # 循环补选:过滤掉"不在当前加载题库/已处理"后不足11道就继续从池子补选,直到凑满11道或池子空。
        # 修复:原逻辑 select 一次就过滤,若其中有道不在加载题库就会少推(如9道)。
        _picked = []
        _excl = set(_eb_processed)
        # 今日已经处理过的高数证明题也占当天配额；循环补选时每轮把已选高数证明题带上，避免二次调用
        # 各自从 0 计数、一天累积出多道高数证明题。get_processed_today() 只返回当天记录。
        _proof_base = sum(1 for q in _eb_processed if state_mgr.is_capped_proof_id(q))
        while len(_picked) < _EB_DAILY:
            _batch = state_mgr.select_daily_wrong(
                target=_EB_DAILY + 1,
                exclude_ids=_excl,
                chapter_of=_eb_chapter_map,
                proof_used=_proof_base + sum(1 for q in _picked if state_mgr.is_capped_proof_id(q)),
            )
            _batch = [q for q in _batch if q in _q_by_id2 and q not in _eb_processed and q not in _picked]
            if not _batch:
                break
            for q in _batch:
                if len(_picked) < _EB_DAILY:
                    _picked.append(q)
                    _excl.add(q)
            # 只要还没凑满11道就继续补选;_batch为空(池子真空)才停。
            # 旧bug:过滤后不足10就break,导致连续每天少1道。
        _eb_assigned = _picked
        if _eb_assigned:
            state_mgr.mark_assigned_today(_eb_assigned)
    # (DS终审13高危-1)过滤已归档/已删除题:用户安排后去错题本归档,今日安排不得再渲染
    # (否则幽灵卡片+点"又错了"会撤销归档,违背"移入历史错题"意图)
    _eb_ids = tuple(q for q in _eb_assigned if q in _q_by_id2 and q not in _eb_processed and state_mgr.is_in_active_pool(q))
    # 统一题号：按学科分块(高数在前/线代在后),块内按题型分组(选择→填空→解答),
    # 保证做题本/解析版/网页三处题号一致
    def _eb_order(_qid):
        # 真题复盘模式：当日安排全部为真题(YYYY-题号)时按年份+题号递推排序
        # (2026-10-14 真题错题专项日)。混入其他题库题后 all() 为假,自动回退原排序,不影响常规每日错题。
        if _eb_assigned and all(q.split("-")[0].isdigit() and 1987 <= int(q.split("-")[0]) <= 2030 for q in _eb_assigned):
            return (0, _qid)
        _qq = _q_by_id2[_qid]
        # 学科分块:高数0 → 线代1 → 概率论2 → 未知9(显式分支,避免概率论被else误归线代块)
        if _qq.category == ChapterCategory.ADVANCED_MATH:
            _subj_rank = 0
        elif _qq.category == ChapterCategory.LINEAR_ALGEBRA:
            _subj_rank = 1
        elif _qq.category == ChapterCategory.PROBABILITY:
            _subj_rank = 2
        else:
            _subj_rank = 9
        _type_rank = (QuestionType.CHOICE, QuestionType.FILL_BLANK, QuestionType.SOLUTION).index(_qq.question_type) if _qq.question_type in (QuestionType.CHOICE, QuestionType.FILL_BLANK, QuestionType.SOLUTION) else 9
        return (_subj_rank, _type_rank)
    # 复盘临时题包按配置文件顺序渲染（单选→填空→解答）；常规每日错题仍按学科+题型排序。
    if not _eb_override_active:
        _eb_ids = tuple(sorted(_eb_ids, key=_eb_order))
    st.session_state[_eb_list_key] = list(_eb_ids)
    # 再开 11 道：显式追加到今日安排（刷新后仍保留），不触发自动重新安排
    if st.button(f"➕ 今天做完了，再开 {_EB_DAILY} 道错题", use_container_width=True,
                 key=f"eb_more_{current_subject.value}",
                 disabled=_eb_override_active,
                 help="复盘临时题包不支持再开；如需加练，先点上方『退出临时题包』恢复常规每日错题。"
                 if _eb_override_active else None):
        # 追加批次也走同一套 due→stubborn→newbie + 章节轮转，并带上当天已用高数证明题配额；
        # 线代证明题不占配额。不能再用旧的“按加入时间/错次手工排序”，否则每追加一批就可能多塞高数证明题。
        _proof_used_today = sum(1 for q in _eb_assigned if state_mgr.is_capped_proof_id(q))
        _extra = state_mgr.select_daily_wrong(
            target=_EB_DAILY,
            exclude_ids=set(_eb_processed) | set(_eb_assigned),
            chapter_of=_eb_chapter_map,
            proof_used=_proof_used_today,
        )
        _extra = [q for q in _extra if q in _q_by_id2 and q not in _eb_processed and state_mgr.is_in_active_pool(q)]
        if _extra:
            state_mgr.mark_assigned_today(_extra)
            _eb_assigned = state_mgr.get_assigned_today()
            # (DS终审13高危-1)与首次进入一致:过滤已归档/已删除题
            _eb_ids = tuple(q for q in _eb_assigned if q in _q_by_id2 and q not in _eb_processed and state_mgr.is_in_active_pool(q))
            # 与首次进入共用 _eb_order:学科分块(高数→线代)+题型分组(选择→填空→解答),
            # 保证"再开 11 道"后题号顺序与做题本/解析版一致(DS 审查问题8)
            _eb_ids = tuple(sorted(_eb_ids, key=_eb_order))
            st.session_state[_eb_list_key] = list(_eb_ids)
            st.rerun()
        else:
            st.info("错题本里暂时没有更多可练的题目了。")

    if not _eb_ids:
        st.info(f"今日安排已清空 🎉 点上方『再开 {_EB_DAILY} 道』可继续加练；今天处理过的错题明天会自动排进复习队列。")
    else:
        _eb_qs = [_q_by_id2[qid] for qid in _eb_ids]
        _clr_a, _clr_b = st.columns([4, 1])
        with _clr_b:
            if st.button("🗑️ 清空今日", use_container_width=True, key=f"eb_clear_{current_subject.value}",
                         help=f"今天剩下的题顺延到明天（明天到期自动再推，刷新不失效）；想接着做请点上方『再开 {_EB_DAILY} 道』。"):
                state_mgr.postpone_review(list(_eb_ids), days=1)
                state_mgr.mark_processed_today(list(_eb_ids))
                _eb_pl = set(st.session_state.get(_eb_processed_key, ()))
                _eb_pl.update(_eb_ids)
                st.session_state[_eb_processed_key] = list(_eb_pl)
                st.session_state[_eb_list_key] = []
                st.rerun()

        # ---- PDF 导出（异步后台生成 + 文件缓存：点按钮秒回，PDF 生成完自动出现下载按钮） ----
        # 每日错题的题号顺序就是最终题序：sig 必须对顺序敏感，且带 po1_ 前缀，
        # 避免与其它模块同题集、或旧版顺序无关缓存互相复用。
        _eb_sig = "po1_" + hashlib.md5("|".join(_eb_ids).encode("utf-8")).hexdigest()[:8]
        _eb_pdf_id = f"今日错题_{current_subject.value}_{_eb_sig}"
        _eb_missing = [q for q in _eb_qs if needs_solution(q)]
        render_eb_pdf_panel(
            sig=_eb_sig,
            qs=_eb_qs,
            paper_id=_eb_pdf_id,
            subject_str=current_subject.value,
            user_api_key=user_api_key,
            missing_qs=_eb_missing,
            ai_ready_key=f"eb_ai_ready_{current_subject.value}_{_eb_sig}",
            preserve_order=True,
            editions=(
                PDFEdition.WORKBOOK_A4.value,
                PDFEdition.COMPACT_A4.value,
                PDFEdition.REAL_EXAM.value,
                PDFEdition.SOLUTION.value,
            ),
            key_prefix=f"daily_{_eb_sig}",
        )

        # ---- 题目卡片（智能拼好卷风格：题号 + 题干 + 选项 + 反馈按钮） ----
        # fragment 化：点「做对/又错/没做」只局部刷新本卡片区（毫秒级），不再全量 rerun 整脚本
        # （其它 tab / 侧边栏 / URL 同步 / PDF 面板全部跳过）。列表从 session_state 实时读，
        # 处理过的题移除后 fragment 自动重渲染；空列表时显示清空提示。
        @st.fragment()
        def render_eb_cards():
            # 防御：_q_by_id2 是 fragment 闭包捕获的静态题库快照（session 内题库不变），
            # 过滤掉快照中不存在的 id，避免"再开 11 道/切科目"等全量 rerun 路径引入新 id 时 KeyError。
            def _eb_finish(_qid: str, _ok: bool) -> None:
                """on_click 回调：调 apply_grade 统一判分，本函数处理列表移除和错误反馈。"""
                f = apply_grade(_qid, _ok, "daily")
                if not f["save_ok"]:
                    st.session_state["_eb_save_error"] = f"保存失败：{_qid} 未记录，请检查磁盘/权限后重试"
                    return
                _eb_lst = list(st.session_state.get(_eb_list_key, ()))
                if _qid in _eb_lst:
                    _eb_lst.remove(_qid)
                st.session_state[_eb_list_key] = _eb_lst
                _eb_pl = set(st.session_state.get(_eb_processed_key, ()))
                _eb_pl.add(_qid)
                st.session_state[_eb_processed_key] = list(_eb_pl)

            def _eb_skip(_qid: str) -> None:
                """没做：今天不再推，明天继续推。
                (流畅度优化)skip_daily_review 一次保存"没做"+今日已处理,点击一次只写一次盘;
                (DS终审13高危-2)保存失败不移除,提示重试。"""
                _ok1 = state_mgr.skip_daily_review(_qid)
                if not _ok1:
                    st.session_state["_eb_save_error"] = f"保存失败：{_qid} 未记录，请检查磁盘/权限后重试"
                    return
                _eb_lst = list(st.session_state.get(_eb_list_key, ()))
                if _qid in _eb_lst:
                    _eb_lst.remove(_qid)
                st.session_state[_eb_list_key] = _eb_lst
                _eb_pl = set(st.session_state.get(_eb_processed_key, ()))
                _eb_pl.add(_qid)
                st.session_state[_eb_processed_key] = list(_eb_pl)

            if "_eb_save_error" in st.session_state:
                st.error(st.session_state.pop("_eb_save_error"))
            # (DS终审13高危-1/低危-2)过滤已归档/已删除题:卡片不渲染幽灵题
            _ids = tuple(qid for qid in st.session_state.get(_eb_list_key, ())
                         if qid in _q_by_id2 and state_mgr.is_in_active_pool(qid))
            if not _ids:
                st.info(f"今日安排已清空 🎉 点上方『再开 {_EB_DAILY} 道』可继续加练；今天处理过的错题明天会自动排进复习队列。")
                return
            st.caption(f"今日安排 {len(_ids)} 道：到期优先、逾期越久越靠前。")
            # ---- 分页(前端渲染量优化,DS/Claude性能审查首选): 每页12道,页码按钮仅触发fragment rerun ----
            # 专项日(如36道真题)不再一次性渲染全部卡片,避免 KaTeX+DOM 重建导致的卡顿;
            # 同一页面同一批次,不违背"一次看到36道"需求;页码状态存 session_state,跨rerun稳定。
            _eb_page_size = 12
            _eb_n_pages = max(1, (len(_ids) + _eb_page_size - 1) // _eb_page_size)
            _eb_page_key = f"{_eb_list_key}_pg"
            _eb_page = min(max(1, st.session_state.get(_eb_page_key, 1)), _eb_n_pages)

            def _eb_goto(_pg: int) -> None:
                st.session_state[_eb_page_key] = int(_pg)

            if _eb_n_pages > 1:
                if _eb_n_pages <= 8:
                    _pg_cols = st.columns(_eb_n_pages)
                    for _pi in range(1, _eb_n_pages + 1):
                        with _pg_cols[_pi - 1]:
                            st.button(str(_pi), key=f"{_eb_page_key}_b{_pi}",
                                      type="primary" if _pi == _eb_page else "secondary",
                                      use_container_width=True, on_click=_eb_goto, args=(_pi,))
                else:
                    _pc1, _pc2, _pc3 = st.columns([1, 3, 1])
                    with _pc1:
                        st.button("‹ 上一页", use_container_width=True, disabled=(_eb_page <= 1),
                                  on_click=_eb_goto, args=(_eb_page - 1,))
                    with _pc3:
                        st.button("下一页 ›", use_container_width=True, disabled=(_eb_page >= _eb_n_pages),
                                  on_click=_eb_goto, args=(_eb_page + 1,))
                st.caption(f"今日专项 {len(_ids)} 道 · 第 {_eb_page}/{_eb_n_pages} 页")
            _eb_view = _ids[(_eb_page - 1) * _eb_page_size: _eb_page * _eb_page_size]
            def _eb_due_pill(_qid: str) -> str:
                """到期状态药丸：逾期红 / 今日橙 / 3 天内蓝 / 更远灰 / 已归档金。"""
                _rec = state_mgr.wrong_questions.get(_qid)
                if _rec is None or not state_mgr.is_in_active_pool(_qid):
                    return '<span class="wb-pill wb-gold">🏆 已归档</span>'
                try:
                    _d = (state_mgr._due_date(_rec, state_mgr._today()) - state_mgr._today()).days
                except Exception:
                    return ''
                if _d < 0:
                    return f'<span class="wb-pill wb-red">⏰ 逾期 {-_d} 天</span>'
                if _d == 0:
                    return '<span class="wb-pill wb-orange">🔔 今日到期</span>'
                if _d <= 3:
                    return f'<span class="wb-pill wb-blue">⏳ 还剩 {_d} 天</span>'
                return f'<span class="wb-pill wb-grey">⏳ 还剩 {_d} 天</span>'

            for _i2, _qid2 in enumerate(_eb_view, (_eb_page - 1) * _eb_page_size + 1):
                _q2 = _q_by_id2[_qid2]
                _r2 = state_mgr.wrong_questions.get(_qid2)
                with st.container(border=False, key=f"dcard-{_qid2}"):
                    _head2 = (
                        '<div class="wb-hd">' + _eb_due_pill(_qid2) +
                        f'<span class="wb-pill wb-grey">错 {_r2.wrong_count if _r2 else 1} 次</span>' +
                        f'<span class="wb-qid">{_i2}. {html.escape(str(_qid2))}</span>' +
                        f'<span class="wb-meta">{html.escape(str(_q2.chapter))} · '
                        f'{html.escape(str(getattr(getattr(_q2, "question_type", None), "value", "") or ""))} · '
                        f'阶段 {_r2.review_stage if _r2 else 0}/5 · '
                        f'{html.escape(str(getattr(_r2, "error_tag", "") or "概念模糊"))}</span>'
                        '</div>'
                    )
                    st.markdown(_head2, unsafe_allow_html=True)
                    render_question_stem(_q2)
                    if _q2.options and not getattr(_q2, "stem_img", ""):
                        _oc1, _oc2 = st.columns(2)
                        for _oi, _opt in enumerate(_q2.options):
                            (_oc1 if _oi % 2 == 0 else _oc2).markdown(_opt)
                    if _q2.answer:                                                            # 2026-10-31 参考答案常驻显示
                        st.markdown(f"**【参考答案】**：`{_q2.answer}`")
                    else:
                        _h880 = ans880_page_hint(_q2, with_answer=False)
                        if _h880:
                            st.caption(_h880)
                    if _q2.solution:
                        with st.expander("📖 查看详细解析", expanded=False):                   # 解析默认折叠，避免页面过长
                            st.markdown(f"**【详细解析】**：\n{_q2.solution}")
                    elif _q2.answer:
                        with st.expander("📖 查看详细解析", expanded=False):
                            st.caption("（暂无解析，下载详细解析版 PDF 时由 AI 名师补全）")
                    _ec1, _ec2, _ec3, _ec4 = st.columns(4)
                    import time as _t_eb_render
                    st.session_state.setdefault(f"_seen_{_qid2}", _t_eb_render.time())
                    with _ec1:
                        st.button("✅ 做对了", key=f"eb_ok_{_qid2}", use_container_width=True,
                                  on_click=_eb_finish, args=(_qid2, True))
                    with _ec2:
                        st.button("❌ 又错了", key=f"eb_no_{_qid2}", use_container_width=True,
                                  on_click=_eb_finish, args=(_qid2, False))
                    with _ec3:
                        st.button("⏭️ 没做", key=f"eb_skip_{_qid2}", use_container_width=True,
                                  help="今天没做这道题：今天不再推，明天会继续推给你。",
                                  on_click=_eb_skip, args=(_qid2,))
                    with _ec4:
                        st.button("🏆 已掌握", key=f"eb_arch_{_qid2}", use_container_width=True,
                                  help="已完全掌握，移入历史错题，不再每日推送",
                                  on_click=cb_archive_to_history, args=(_qid2,))

                    _etags = list(state_mgr.TAG_PRIORITY.keys())
                    _etk = f"ebtag_{current_subject.value}_{_qid2}"
                    _ecur = getattr(state_mgr.wrong_questions.get(_qid2), "error_tag", "概念模糊")
                    if st.session_state.get(_etk) not in _etags:
                        st.session_state[_etk] = _ecur if _ecur in _etags else _etags[0]

                    def _eb_apply_tag(_q=_qid2, _k=_etk):
                        state_mgr.set_error_tag(_q, st.session_state.get(_k, ""))

                    st.selectbox("错因（这次错在哪）", _etags, key=_etk, on_change=_eb_apply_tag,
                                 help="方法不会 20 / 概念模糊 15 / 审题错误 10 / 计算失误 8 / 其他 0。做对时不会改动它。")

        render_eb_cards()
elif active_module == "🧭 复盘 · 薄弱章节":
    st.markdown("### 🧭 复盘 · 按薄弱章节专项练")
    st.caption("按真题错题的分布排轻重：真题错得越多的章节排越前。先练该章的真题错题，再补同章节其它书的错题；在这里判分同样写入艾宾浩斯曲线，和「每日错题」共用一套进度。")

    _q_by_id3 = {q.id: q for q in raw_questions}

    # 章名归一直接用错题本那份统一映射（模块级 _norm_ch12），
    # 不再本地维护第二份关键词表，避免两处口径漂移、改一处漏另一处。
    _rv_norm_chapter = _norm_ch12

    def _rv_is_zhenti(_q) -> bool:
        # 真题判定优先看 year（真题有年份、其它书为空），比匹配书名稳，书名带空格/改版本号都不会漏
        if str(getattr(_q, "year", "") or "").strip():
            return True
        return str(getattr(_q, "book", "") or "").startswith("真题")

    # 「做完即消」：本页今天处理过的题记在这里，当天不再出现在卡片列表里（跨天自动失效）
    _rv_today_s = state_mgr._today().isoformat()
    # 持久化：刷新页面不丢今日进度，存到 user_data/rv_progress.json
    import json as _rv_json, os as _rv_os
    _rv_prog_path = _rv_os.path.join(_rv_os.path.dirname(_rv_os.path.abspath(__file__)), "user_data", "rv_progress.json")
    # 只在本次会话首次进入（或跨天）时从磁盘加载一次。
    # 之前每次 rerun 都用磁盘覆盖 session：一旦 save 失败（磁盘没写入），
    # 下一次 rerun 会用旧磁盘数据把本页刚判的分抹掉，用户看到"判分消失"。
    _rv_loaded_s = st.session_state.get("_rv_prog_loaded_date")
    if _rv_os.path.exists(_rv_prog_path) and _rv_loaded_s != _rv_today_s:
        try:
            with open(_rv_prog_path, encoding="utf-8") as _f:
                _rv_prog = _rv_json.load(_f)
            if _rv_prog.get("date") == _rv_today_s:
                # 首次加载：磁盘是本页状态的起点
                st.session_state["rv_done"] = dict(_rv_prog.get("done", {}))
                st.session_state["rv_graded"] = dict(_rv_prog.get("graded", {}))
        except Exception as _e:
            st.warning(f"rv_progress.json读取失败: {_e}")
        st.session_state["_rv_prog_loaded_date"] = _rv_today_s
    if not isinstance(st.session_state.get("rv_done"), dict):
        st.session_state["rv_done"] = {}
    if not isinstance(st.session_state.get("rv_graded"), dict):
        st.session_state["rv_graded"] = {}
    _rv_done = st.session_state["rv_done"]
    for _k in [k for k, v in _rv_done.items() if v != _rv_today_s]:
        _rv_done.pop(_k, None)
    _rv_done_today = set(_rv_done.keys())
    # 清理跨天的旧记录，防止无限增长
    st.session_state["rv_graded"] = {
        k: v for k, v in st.session_state["rv_graded"].items()
        if isinstance(v, dict) and v.get("date") == _rv_today_s
    }
    # 持久化保存函数（原子写，实时取日期防止跨零点写错）
    def _rv_save():
        try:
            _today_now = state_mgr._today().isoformat()
            if _today_now != _rv_today_s:
                st.warning("日期已变更，请刷新页面")
                return None, None
            _done_now = {k: v for k, v in st.session_state.get("rv_done", {}).items()
                         if v == _today_now}
            _graded_now = {k: v for k, v in st.session_state.get("rv_graded", {}).items()
                           if isinstance(v, dict) and v.get("date") == _today_now}
            _rv_os.makedirs(_rv_os.path.dirname(_rv_prog_path), exist_ok=True)
            _tmp = _rv_prog_path + ".tmp"
            with open(_tmp, "w", encoding="utf-8") as _f:
                _rv_json.dump({"date": _today_now, "done": _done_now, "graded": _graded_now},
                              _f, ensure_ascii=False)
            _rv_os.replace(_tmp, _rv_prog_path)
            return len(_done_now), len(_graded_now)
        except Exception as _e:
            st.warning(f"rv_save失败: {_e} | path={_rv_prog_path}")
            return None, None

    _rv_stats = {}
    _rv_total = 0
    for _qid3 in list(state_mgr.wrong_questions.keys()):
        if not state_mgr.is_in_active_pool(_qid3):   # 已归档/已掌握的题不再进复盘池
            continue
        _q3 = _q_by_id3.get(_qid3)
        if _q3 is None:
            continue
        _rv_total += 1
        _ch3 = _rv_norm_chapter(_q3.chapter)
        _bucket3 = _rv_stats.setdefault(_ch3, {"z": [], "o": []})
        (_bucket3["z"] if _rv_is_zhenti(_q3) else _bucket3["o"]).append(_qid3)

    # 章内排序：错次多的排前面（真题组 / 其它书组各自排，不混排——"真题优先"是硬规则）；
    # 错次相同按"最久没复习"排，避免刚做过的题又占着第一屏；
    # 同错次同复习时间时，证明题次级排后（2026-11-11 DS终审：复盘模块降权）。
    def _rv_sort_key(_qid4):
        _rec4 = state_mgr.wrong_questions.get(_qid4)
        _wc4 = -(int(getattr(_rec4, "wrong_count", 0) or 0))
        _is_proof4 = 1 if _qid4 in state_mgr._proof_ids else 0
        return (_wc4, _is_proof4, str(getattr(_rec4, "last_reviewed_at", "") or ""), str(_qid4))

    for _b4 in _rv_stats.values():
        _b4["z"].sort(key=_rv_sort_key)
        _b4["o"].sort(key=_rv_sort_key)

    if not _rv_stats:
        st.info("错题池现在是空的 —— 先去「🎯 智能拼好卷」或「📅 每日错题」做题，做错的题会自动汇到这里。")
    else:
        _rv_z_total = sum(len(_v3["z"]) for _v3 in _rv_stats.values())
        # 排序：真题错题数 desc → 总错题数 desc → 章节名，保证"真题错得多"的章节一定在上
        def _rv_left_z(_b) -> int:
            """今天还剩几道真题没做；已清空的章要沉到榜尾，否则点进去只剩一句"今天处理完了"。"""
            return sum(1 for i in _b["z"] if i not in _rv_done_today)

        def _rv_left_o(_b) -> int:
            # 今天还剩多少道「同章节其它书」错题（已判过的会从 _b["o"] 里消失，这里只兜底）
            return len([q for q in _b["o"] if q not in _rv_done_today])

        def _rv_left_all(_b) -> int:
            # 这一章今天是否真的做干净了：真题 + 同类都必须为空
            return _rv_left_z(_b) + _rv_left_o(_b)

        _rv_rank = sorted(
            _rv_stats.items(),
            key=lambda kv: (
                _rv_left_all(kv[1]) == 0,
                -_rv_left_all(kv[1]),
                -(len(kv[1]["z"]) + len(kv[1]["o"])),
                kv[0],
            ),
        )

        # ------------------------------------------------------------------
        # 顶部看板（纯 HTML，避免 st.metric 的四个大方块把页面撑太长）
        # ------------------------------------------------------------------
        # KPI 的"最薄弱"始终按总量算，不受当天清理状态影响，否则做完一章它就会跳走
        _top_full, _top_bucket = max(
            _rv_stats.items(), key=lambda kv: (len(kv[1]["z"]), len(kv[1]["o"]))
        )
        _top_ch = _top_full.split(" ", 1)[-1]
        _top_n = len(_top_bucket["z"])
        _top_pct = (_top_n / _rv_z_total * 100.0) if _rv_z_total else 0.0

        def _rv_kpi(_label, _value, _unit, _accent, _sub=""):
            _sub_html = (
                '<div style="font-size:11px;color:#94a3b8;margin-top:2px;">' + _sub + "</div>"
                if _sub else ""
            )
            return (
                '<div style="background:#fff;border:1px solid #e6ebf2;border-radius:14px;'
                'padding:12px 16px;box-shadow:0 1px 2px rgba(15,23,42,.04);">'
                '<div style="font-size:12px;color:#64748b;letter-spacing:.3px;">' + _label + "</div>"
                '<div style="margin-top:4px;font-size:26px;font-weight:800;line-height:1.1;color:'
                + _accent + ';">' + str(_value)
                + '<span style="font-size:12px;font-weight:600;color:#94a3b8;margin-left:3px;">'
                + _unit + "</span></div>" + _sub_html + "</div>"
            )

        # 看板单独 fragment 化：判分卡片的 fragment 只刷新卡片区，
        # 顶部 KPI 不在同一 fragment 里，原本要等下一次整页 rerun 才更新。
        # run_every 是轮询间隔而非「判分后触发」：判分完成后最多等 run_every 秒才刷新，
        # 真正的即时刷新需要判分结束后主动触发 KPI 区域，另作改动。
        @st.fragment(run_every=3.0)
        def _rv_kpi_board():
            # 今日已做 = 去重后的并集。rv_done 和 rv_graded 在判分时会同时写入
            # 同一道题，直接相加会把一道题算两次（12 道会显示成 24 道）。
            _done_now = {k for k, v in st.session_state.get("rv_done", {}).items()
                         if v == _rv_today_s}
            _graded_now = {k for k, v in st.session_state.get("rv_graded", {}).items()
                           if isinstance(v, dict) and v.get("date") == _rv_today_s}
            _today_done_n = len(_done_now | _graded_now)
            st.markdown(
                '<div style="display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:10px 0 6px;">'
                + _rv_kpi("今日已做", _today_done_n, "题", "#16a34a")
                + _rv_kpi("错题池", _rv_total, "题", "#0f172a")
                + _rv_kpi("其中真题", _rv_z_total, "题", "#dc2626")
                + _rv_kpi("涉及章节", len(_rv_stats), "个", "#0f172a")
                + _rv_kpi("最薄弱", _top_n, "道真题错", "#dc2626", html.escape(_top_ch) + " · 占 " + f"{_top_pct:.1f}%")
                + "</div>",
                unsafe_allow_html=True,
            )

        _rv_kpi_board()

        # 预初始化视图产物：任何视图分支未赋值时，公共尾部的 PDF 面板守卫也不会 NameError（DS 一轮 P1-0）
        _rv_z_ids: list = []
        _rv_o_ids: list = []
        _rv_pick: str = ""

        # 视图切换：按章节（默认） vs 按最近真题 vs 到期真题 vs 重点错题 vs 错题拼卷
        _rv_view = st.radio(
            "复盘视图",
            ["按章节", "按最近真题", "到期真题", "重点错题", "错题拼卷"],
            horizontal=True,
            key=f"rv_view_{current_subject.value}",
            label_visibility="collapsed",
        )

        if _rv_view == "按最近真题":
            # 跨章节收集所有真题错题，按错题加入时间降序排列（最近做的卷排最前）
            _all_z_qids = []
            for _ch_b in _rv_stats.values():
                _all_z_qids.extend(_ch_b["z"])
            _all_z_qids = list(dict.fromkeys(_all_z_qids))  # 去重
            _all_z_qids = [i for i in _all_z_qids if i not in _rv_done_today and _q_by_id3.get(i) is not None]
            def _rv_added_key(_qid_a):
                # 按错题加入时间降序（最近做的排最前），同时间按错次降序
                _rec_a = state_mgr.wrong_questions.get(_qid_a)
                _added = str(getattr(_rec_a, "added_at", "") or "")
                _wc = int(getattr(_rec_a, "wrong_count", 0) or 0)
                return (_added, _wc, str(_qid_a))
            _all_z_qids.sort(key=_rv_added_key, reverse=True)
            _rv_z_ids = _all_z_qids
            _rv_o_ids = []
            _rv_pick = "按最近真题"
        elif _rv_view == "到期真题":
            # 到期真题：只显示真题错题，按艾宾浩斯逾期天数排序（越久越紧急）
            _all_z_qids = []
            for _ch_b in _rv_stats.values():
                _all_z_qids.extend(_ch_b["z"])
            _all_z_qids = list(dict.fromkeys(_all_z_qids))
            _today_d = state_mgr._today()
            _due_z = []
            for _qid_d in _all_z_qids:
                if _qid_d in _rv_done_today:
                    continue
                _rec_d = state_mgr.wrong_questions.get(_qid_d)
                if not _rec_d:
                    continue
                _due = state_mgr._due_date(_rec_d, _today_d)
                if _due is None:
                    continue
                _days_overdue = (_today_d - _due).days  # >=0 表示到期或逾期
                if _days_overdue < 0:
                    continue  # 还没到期，不进"到期真题"视图
                _due_z.append((_qid_d, _days_overdue, _rec_d.wrong_count))
            # 按逾期天数降序：逾期越久越靠前，今日到期(0)排最后
            _due_z.sort(key=lambda x: (-x[1], -x[2], str(x[0])))
            _rv_z_ids = [q for q, _, _ in _due_z]
            _rv_o_ids = []
            # 统计逾期情况（全部都是到期或逾期的）
            _n_overdue_3 = sum(1 for _, d, _ in _due_z if d > 3)
            _n_overdue_13 = sum(1 for _, d, _ in _due_z if 1 <= d <= 3)
            _n_today = sum(1 for _, d, _ in _due_z if d == 0)
            if _rv_z_ids:
                st.caption(
                    f"共 **{len(_rv_z_ids)}** 道到期真题错题："
                    f"🔴 逾期>3天 {_n_overdue_3} · "
                    f"🟠 逾期1-3天 {_n_overdue_13} · "
                    f"🟡 今日到期 {_n_today}"
                )
            else:
                st.info("🎉 当前没有到期的真题错题，可以去「按章节」看看其他章节。")
            _rv_pick = "到期真题"
        elif _rv_view == "重点错题":
            # 跨章节按方法簇聚合：同一考点在不同题上都错过，就是"典型薄弱点"。
            # 重点错题视图规则（DS+Claude 2026-11-14 三审定稿，真题考点导向）：
            #   - 排除证明题（用户会做但写不完整，不占重点练习时间）
            #   - 真题阈值 wc>=1：真题错一次就是没掌握，真题重复率低，信息量远高于同错次的书题
            #   - 非真题阈值 wc>=2：书题同质化高，错一次噪声大
            #   - 白名单 = 数二真题高频簇（见 _FOCUS_KP_CAP），每簇配额控制单簇题海
            #   - 总量 60 道上限，超量先裁非真题，保证真题优先
            _all_z_f = []
            _all_o_f = []
            for _ch_bf in _rv_stats.values():
                _all_z_f.extend(_ch_bf["z"])
                _all_o_f.extend(_ch_bf["o"])
            _all_z_f = [i for i in dict.fromkeys(_all_z_f) if i not in _rv_done_today and _q_by_id3.get(i) is not None]
            _all_o_f = [i for i in dict.fromkeys(_all_o_f) if i not in _rv_done_today and _q_by_id3.get(i) is not None]
            # z/o 互斥
            _all_o_f = [i for i in _all_o_f if i not in set(_all_z_f)]
            # 重点错题视图：排除证明题
            _all_z_f = [i for i in _all_z_f if i not in state_mgr._proof_ids]
            _all_o_f = [i for i in _all_o_f if i not in state_mgr._proof_ids]

            # 分层阈值：真题 wc>=1，非真题 wc>=2
            def _focl_pass(_qid_f, _is_z: bool):
                _rec_f = state_mgr.wrong_questions.get(_qid_f)
                _wc_f = int(getattr(_rec_f, "wrong_count", 0) or 0)
                return _wc_f >= 1 if _is_z else _wc_f >= 2
            _all_z_f = [i for i in _all_z_f if _focl_pass(i, True)]
            _all_o_f = [i for i in _all_o_f if _focl_pass(i, False)]

            # 分类纠错 + 簇归属（先查逐题修正，再查二级方法覆盖层，最后查 kp_index）
            _kp_map = _kp_index_map()
            _kp_methods = _kp_method_map()

            def _kp_of(_qf):
                if _qf in _FOCUS_KP_FIX:
                    return _FOCUS_KP_FIX[_qf]
                # 二级方法覆盖层的题都经过人工逐题核，一级簇以覆盖层为准
                _mf = _kp_methods.get(_qf)
                if _mf and "::" in _mf:
                    return _mf.split("::")[0]
                # 曲率题（2024-填-01、2019-选-06）已在 _FOCUS_KP_FIX 显式改判，
                # 不再做全局关键词兜底：题干顺带提"曲率"的综合题容易被误杀（DS/Claude 复核）。
                return _kp_map.get(_qf) or f"{str(_qf).split('-')[0]}-综合与其他"

            _qid_to_kp = {}
            _qid_to_method = {}
            for _qf in _all_z_f + _all_o_f:
                _kf = _kp_of(_qf)
                if _kf and _kf in _FOCUS_KP_CAP:
                    _qid_to_kp[_qf] = _kf
                    _mf = _kp_methods.get(_qf) or ""
                    if _mf.split("::")[0] == _kf and "::" in _mf:
                        _qid_to_method[_qf] = _mf
                    else:
                        _qid_to_method[_qf] = f"{_kf}::综合"

            # 每簇配额：真题/非真题分别按错次降序取前 N（_rv_sort_key 首项是 -错次）
            _sel = []
            for _kf, (_zcap, _ocap) in _FOCUS_KP_CAP.items():
                _zp = sorted([i for i in _all_z_f if _qid_to_kp.get(i) == _kf], key=_rv_sort_key)
                _op = sorted([i for i in _all_o_f if _qid_to_kp.get(i) == _kf], key=_rv_sort_key)
                _sel.extend(_zp[:_zcap])
                _sel.extend(_op[:_ocap])

            # 总量闸门：60 道；超量先裁非真题里错次最低的，真题不裁
            # 总量闸门：65 道上限；超量先裁非真题。
            # 极端情况（真题候选本身 >=65）才按错次截断真题，属兜底而非常态。
            _FOCUS_TOTAL_CAP = 65
            if len(_sel) > _FOCUS_TOTAL_CAP:
                _z_keep = [i for i in _sel if i in set(_all_z_f)]
                _o_keep = sorted([i for i in _sel if i not in set(_all_z_f)],
                                 key=_rv_sort_key)
                _o_room = _FOCUS_TOTAL_CAP - len(_z_keep)
                if _o_room > 0:
                    _sel = _z_keep + _o_keep[:_o_room]
                else:
                    _sel = sorted(_z_keep, key=_rv_sort_key)[:_FOCUS_TOTAL_CAP]

            _sel_set = set(_sel)
            _all_z_f = sorted([i for i in _all_z_f if i in _sel_set], key=_rv_sort_key)
            _all_o_f = sorted([i for i in _all_o_f if i in _sel_set], key=_rv_sort_key)
            _n_q_total = len(_all_z_f) + len(_all_o_f)
            _n_clusters = len({_qid_to_kp[i] for i in _sel if i in _qid_to_kp})
            _n_methods = len({_qid_to_method[i] for i in _sel if i in _qid_to_method})

            if _n_q_total:
                st.caption(
                    f"🎯 重点错题：真题考点导向聚合 **{_n_clusters}** 个考点、"
                    f"**{_n_methods}** 个二级方法、**{_n_q_total}** 道（真题 {len(_all_z_f)} 道）；"
                    f"已排除证明题；真题错一次即入池，非真题需错两次。"
                )
            else:
                st.info("🎉 当前没有跨题反复出错的考点。")
            _rv_z_ids = _all_z_f
            _rv_o_ids = _all_o_f
            _rv_pick = "重点错题"
        else:
            # ------------------------------------------------------------------
            # 章节排行（横向条形图，比纯 markdown 表格好读）
            # ------------------------------------------------------------------
            _bar_rows = []
            for _ri3, (_rch3, _rv3) in enumerate(_rv_rank, 1):
                _rz3, _ro3 = len(_rv3["z"]), len(_rv3["o"])
                _rz_left3 = _rv_left_z(_rv3)
                _cleared3 = _rv_left_all(_rv3) == 0
                _pct3 = (_rz3 / _rv_z_total * 100.0) if _rv_z_total else 0.0
                if _cleared3:
                    _bg, _fg = "#f1f5f9", "#94a3b8"
                    _bar_color = "#cbd5e1"
                    _name_style = "color:#94a3b8;"
                else:
                    if _ri3 == 1:
                        _bg, _fg = "#ef4444", "#ffffff"
                    elif _ri3 == 2:
                        _bg, _fg = "#f97316", "#ffffff"
                    elif _ri3 == 3:
                        _bg, _fg = "#f59e0b", "#ffffff"
                    else:
                        _bg, _fg = "#eef2f7", "#64748b"
                    _bar_color = "#dc2626" if _ri3 == 1 else ("#f97316" if _ri3 <= 3 else "#94a3b8")
                    _name_style = "font-weight:700;color:#0f172a;" if _ri3 <= 3 else "color:#334155;"
                _bar_rows.append(
                    '<tr>'
                    '<td style="width:34px;padding:6px 0;">'
                    '<span style="display:inline-block;min-width:22px;text-align:center;border-radius:7px;'
                    'padding:2px 0;font-size:11px;font-weight:700;background:' + _bg + ';color:' + _fg + ';">'
                    + str(_ri3) + "</span></td>"
                    '<td style="padding:6px 8px 6px 0;' + _name_style + '">' + html.escape(_rch3)
                    + ('<span style="font-size:11px;color:#94a3b8;margin-left:6px;">✓ 今日已清</span>'
                       if _cleared3 else "") + "</td>"
                    '<td style="width:88px;padding:6px 8px;text-align:right;white-space:nowrap;">'
                    '<span style="font-weight:800;color:' + _bar_color + ';">' + str(_rz3) + "</span>"
                    '<span style="font-size:11px;color:#94a3b8;"> 道</span></td>'
                    '<td style="width:150px;padding:6px 8px;">'
                    '<div style="display:flex;align-items:center;gap:6px;">'
                    '<div style="flex:1;height:7px;background:#eef2f7;border-radius:999px;overflow:hidden;">'
                    '<div style="width:' + f"{max(_pct3, 2.0):.1f}" + '%;height:100%;background:' + _bar_color
                    + ';border-radius:999px;"></div></div>'
                    '<span style="font-size:11px;color:#64748b;min-width:34px;text-align:right;">'
                    + f"{_pct3:.1f}%" + "</span></div></td>"
                    '<td style="width:74px;padding:6px 0 6px 8px;text-align:right;font-size:12px;color:#94a3b8;">'
                    + (str(_ro3) + " 道" if _ro3 else "—") + "</td>"
                    "</tr>"
                )

            st.markdown(
                '<div style="margin:14px 0 4px;display:flex;align-items:baseline;gap:8px;">'
                '<span style="font-size:14px;font-weight:800;color:#0f172a;">章节排行</span>'
                '<span style="font-size:11px;color:#94a3b8;">按真题错题数排序 · 占比 = 该章真题错 ÷ 全部真题错</span>'
                "</div>",
                unsafe_allow_html=True,
            )
            st.markdown(
                '<div style="background:#fff;border:1px solid #e6ebf2;border-radius:14px;padding:8px 16px;">'
                '<table style="width:100%;border-collapse:collapse;font-size:13px;">'
                '<tr style="color:#94a3b8;font-size:11px;letter-spacing:.3px;">'
                '<th style="text-align:left;padding:4px 0;font-weight:600;">#</th>'
                '<th style="text-align:left;padding:4px 8px 4px 0;font-weight:600;">章节</th>'
                '<th style="text-align:right;padding:4px 8px;font-weight:600;">真题错</th>'
                '<th style="text-align:left;padding:4px 8px;font-weight:600;">占比</th>'
                '<th style="text-align:right;padding:4px 0 4px 8px;font-weight:600;">其它书</th>'
                "</tr>" + "".join(_bar_rows) + "</table></div>",
                unsafe_allow_html=True,
            )

            _rv_labels = []
            for _ri5, (_rch5, _rv5) in enumerate(_rv_rank, 1):
                _lz5 = sum(1 for i in _rv5["z"] if i not in _rv_done_today)
                _lo5 = sum(1 for i in _rv5["o"] if i not in _rv_done_today)
                _mark5 = " · 今日已清" if (_lz5 + len([q for q in _rv5["o"] if q not in _rv_done_today])) == 0 else ""
                _rv_labels.append(f"{_ri5}. {_rch5}（剩真题 {_lz5} / 剩其它 {_lo5}）{_mark5}")
            _rv_pick = st.selectbox(
                "选择章节（选定后下面出该章卡片）",
                _rv_labels,
                key=f"rv_chapter_{current_subject.value}",
            )
            _rv_sel = _rv_rank[_rv_labels.index(_rv_pick)][1]
            # 今天在本页已经判过分的题直接从列表里摘掉（做完一道消一道）
            _rv_z_ids = [i for i in _rv_sel["z"] if i not in _rv_done_today]
            _rv_o_ids = [i for i in _rv_sel["o"] if i not in _rv_done_today]
            _RV_Z_CAP, _RV_O_CAP = 8, 3   # 真题最多 8 道、其它书最多 3 道，其余收进「展开更多」

        @st.fragment()
        def render_rv_cards(_z_in, _o_in, _ch_key, flat_mode: bool = False,
                            flat_page_size: int | None = None) -> None:
            # 必须在 fragment 内部再过滤一次：模块级的 _rv_z_ids 是上一次整页渲染时的快照，
            # 判分后只重跑 fragment，若不在此处重算，卡片就不会消失。
            # 且只认"今天"的标记，避免页面跨零点点后把昨天的记录当成今天的过滤条件。
            _rv_today_in = state_mgr._today().isoformat()
            _rv_done_now = {
                k for k, v in st.session_state.get("rv_done", {}).items() if v == _rv_today_in
            }
            _ch_norm = _ch_key.split("（")[0].split(". ", 1)[-1].strip()
            _pg_key = f"rv_page_{_ch_norm}_{_rv_today_in}"  # 与分页段落共用，判分后要把页码拨回第一页
            _z_ids = [i for i in _z_in if i not in _rv_done_now]
            _o_ids = [i for i in _o_in if i not in _rv_done_now]
            _rv_flash = st.session_state.pop("rv_flash", None)
            if st.session_state.pop("_rv_saved", False):
                st.toast("💾 进度已保存", icon="✅")
            if _rv_flash:
                _rv_kind, _rv_msg = _rv_flash
                st.toast(_rv_msg, icon="✅" if _rv_kind == "ok" else "❌")

            # 实时剩余计数（判分后立即更新，比章节选择器里的快照更准）
            _lz_now = sum(1 for i in _z_in if i not in _rv_done_now)
            _lo_now = sum(1 for i in _o_in if i not in _rv_done_now)
            _rv_scope_label = "本视图" if _ch_norm in ("重点错题", "到期真题") else "本章节"
            st.caption(f"{_rv_scope_label}剩余：**{_lz_now}** 道真题 / **{_lo_now}** 道其它书（实时）")

            def _rv_grade(_qid, _ok: bool) -> None:
                f = apply_grade(_qid, _ok, "review")
                if not f["save_ok"]:
                    st.session_state["rv_flash"] = ("warn", "这道题已不在错题本里，请刷新")
                elif f["changed"]:
                    if f["was_due"] and f["left"] is not None:
                        st.session_state["rv_flash"] = (
                            "ok" if _ok else "wrong",
                            f"已完成，今日到期剩余 {f['left']} 题" if _ok else "已记录（明日再练），复习阶段已回退",
                        )
                    else:
                        st.session_state["rv_flash"] = (
                            "ok" if _ok else "wrong",
                            "已记录，复习间隔已推进" if _ok else "已记录（明日再练），复习阶段已回退",
                        )
                else:
                    st.session_state["rv_flash"] = ("info", "今日已记录过此题，未重复计入")
                st.session_state.setdefault("rv_graded", {})[_qid] = {
                    "result": "ok" if _ok else "wrong",
                    "date": state_mgr._today().isoformat(),
                }
                # 「做完即消」：卡片渲染的过滤只认 rv_done，这里必须同步写入，
                # 否则点完按钮只是变灰、卡片原地不动，用户会以为点击没生效。
                _done_written = bool(f.get("save_ok"))
                if _done_written:
                    st.session_state.setdefault("rv_done", {})[_qid] = state_mgr._today().isoformat()
                _d, _g = _rv_save()
                if _d is None and _done_written:
                    # 落盘失败就回滚，避免卡片假消失、刷新后又回来
                    st.session_state.get("rv_done", {}).pop(_qid, None)
                if _d is not None:
                    try:
                        _rv_cycle_mark([_qid])
                    except Exception as _ce:
                        st.warning(f"cycle_mark失败: {_ce}")
                    st.session_state["_rv_saved"] = True
                else:
                    st.session_state["_rv_save_failed"] = True
                try:
                    st.rerun(scope="fragment")
                except Exception:
                    st.rerun()

            def _rv_due_pill(_qid: str) -> str:
                """到期状态药丸（与错题本/每日错题同一套配色）。"""
                _rec = state_mgr.wrong_questions.get(_qid)
                if _rec is None or not state_mgr.is_in_active_pool(_qid):
                    return '<span class="wb-pill wb-gold">🏆 已归档</span>'
                try:
                    _d = (state_mgr._due_date(_rec, state_mgr._today()) - state_mgr._today()).days
                except Exception:
                    return ''
                if _d < 0:
                    return f'<span class="wb-pill wb-red">⏰ 逾期 {-_d} 天</span>'
                if _d == 0:
                    return '<span class="wb-pill wb-orange">🔔 今日到期</span>'
                if _d <= 3:
                    return f'<span class="wb-pill wb-blue">⏳ 还剩 {_d} 天</span>'
                return f'<span class="wb-pill wb-grey">⏳ 还剩 {_d} 天</span>'

            def _rv_card(_idx, _qid, _tag) -> None:
                _q3 = _q_by_id3.get(_qid)
                if _q3 is None:
                    return
                _rec3 = state_mgr.wrong_questions.get(_qid)
                _g_raw = st.session_state.get("rv_graded", {}).get(_qid)
                _graded = (_g_raw.get("result")
                           if isinstance(_g_raw, dict)
                           and _g_raw.get("result") in ("ok", "wrong")
                           and _g_raw.get("date") == _rv_today_in
                           else None)
                # P0-4: 跨模块幂等——如果数据库里 last_reviewed_at 已是今天，说明在每日错题/错题本已判过
                if not _graded and _rec3 and str(getattr(_rec3, "last_reviewed_at", ""))[:10] == _rv_today_in:
                    _graded = "today_done"  # 今日已判过，隐藏按钮；对错未知，不能显示"已做对"
                with st.container(border=False, key=f"rvcard-{_qid}"):
                    _head3 = (
                        '<div class="wb-hd">' + _rv_due_pill(_qid) +
                        f'<span class="wb-pill wb-grey">{html.escape(str(_tag))}</span>' +
                        f'<span class="wb-qid">{_idx}. {html.escape(str(_qid))}</span>' +
                        f'<span class="wb-meta">{html.escape(str(getattr(_q3, "book", "") or ""))} · '
                        f'错 {_rec3.wrong_count if _rec3 else 1} 次 · '
                        f'阶段 {_rec3.review_stage if _rec3 else 0}/5</span>' +
                        (f'<span class="wb-pill wb-green">✅ 已做对</span>' if _graded == "ok" else
                         f'<span class="wb-pill wb-red">❌ 又错了</span>' if _graded == "wrong" else
                         f'<span class="wb-pill wb-grey">今日已处理</span>' if _graded == "today_done" else '') +
                        '</div>'
                    )
                    st.markdown(_head3, unsafe_allow_html=True)
                    render_question_stem(_q3)
                    if _q3.options and not getattr(_q3, "stem_img", ""):
                        _roc1, _roc2 = st.columns(2)
                        for _roi, _ropt in enumerate(_q3.options):
                            (_roc1 if _roi % 2 == 0 else _roc2).markdown(_ropt)
                    if _q3.answer:
                        st.markdown(f"**【参考答案】**：`{_q3.answer}`")
                    else:
                        _h880rv = ans880_page_hint(_q3, with_answer=False)
                        if _h880rv:
                            st.caption(_h880rv)
                    if _q3.solution:
                        with st.expander("📖 查看详细解析", expanded=False):
                            st.markdown(f"**【详细解析】**：\n{_q3.solution}")
                    if not _graded:
                        _rbc1, _rbc2, _rbc3 = st.columns(3)
                        import time as _t_rv_render
                        st.session_state.setdefault(f"_seen_{_qid}", _t_rv_render.time())
                        with _rbc1:
                            st.button("✅ 做对了", key=f"rv_ok_{_qid}", use_container_width=True,
                                      on_click=_rv_grade, args=(_qid, True))
                        with _rbc2:
                            st.button("❌ 又错了", key=f"rv_no_{_qid}", use_container_width=True,
                                      on_click=_rv_grade, args=(_qid, False))
                        with _rbc3:
                            st.button("🏆 已掌握", key=f"rv_arch_{_qid}", use_container_width=True,
                                      help="已完全掌握，移入历史错题",
                                      on_click=cb_archive_to_history, args=(_qid,))

                        _rtags = list(state_mgr.TAG_PRIORITY.keys())
                        _rtk = f"rvtag_{current_subject.value}_{_qid}"
                        _rcur = getattr(state_mgr.wrong_questions.get(_qid), "error_tag", "概念模糊")
                        if st.session_state.get(_rtk) not in _rtags:
                            st.session_state[_rtk] = _rcur if _rcur in _rtags else _rtags[0]

                        def _rv_apply_tag(_q=_qid, _k=_rtk):
                            state_mgr.set_error_tag(_q, st.session_state.get(_k, ""))

                        st.selectbox("错因（这次错在哪）", _rtags, key=_rtk, on_change=_rv_apply_tag,
                                 help="方法不会 20 / 概念模糊 15 / 审题错误 10 / 计算失误 8 / 其他 0。做对时不会改动它。")

            _graded_today = sum(1 for g in st.session_state.get("rv_graded", {}).values()
                                if isinstance(g, dict) and g.get("date") == _rv_today_in)
            if _graded_today:
                st.caption(
                    f"今日累计已判分 **{_graded_today}** 道；"
                    "判分后卡片自动从当前列表撤下，剩余数看上方实时计数。"
                )
            else:
                st.caption("做完一道就少一道；判分后自动从当前列表撤下。")

            # ---- 方法簇精选（C 方案）：每簇最多 3 道 = 本轮新错 1 + 历史同类 2 ----
            _kp_idx = _kp_index_map()
            _kp_methods_r = _kp_method_map()
            _since = str(_rv_cycle_get().get("last_end") or "")

            def _rv_kp(_qid: str) -> str:
                # 重点错题视图用二级方法分组；其余视图仍按一级簇分组
                if _ch_norm == "重点错题":
                    # 逐题纠错优先级最高：None 表示明确排除，不能被覆盖层拉回
                    if _FOCUS_KP_FIX.get(_qid, "__keep__") is None:
                        return "__excluded__"
                    _m = _kp_methods_r.get(_qid)
                    if _m and "::" in _m:
                        return _m
                _k = _kp_idx.get(_qid)
                return _k if _k else f"{str(_qid).split('-')[0]}-综合与其他"

            def _rv_is_new(_qid: str) -> bool:
                if not _since:
                    return False
                _rec = state_mgr.wrong_questions.get(_qid)
                return str(getattr(_rec, "added_at", "") or "") > _since

            if flat_mode:
                # 平铺视图：不做方法簇分组，直接按输入顺序渲染。
                #   按最近真题：输入已按加入时间降序，不分页。
                #   到期真题：输入已按逾期天数降序（4139 段算好），每页固定道数，
                #             逾期最久→今日到期，卡片自带逾期药丸，序号即紧急程度排名。
                _flat_ids = [i for i in list(_z_ids) + list(_o_ids) if i not in _rv_done_now]
                if not _flat_ids:
                    if _ch_norm == "到期真题":
                        st.success("到期的真题今天都处理完了。可以去「按章节」继续，或者明天再来。")
                    else:
                        st.success("最近真题错题今天都处理完了。换个视图，或者明天再来。")
                elif flat_page_size:
                    _npp = max(1, int(flat_page_size))
                    # 总数/页数/编号一律基于过滤完今日已做后的 _flat_ids，判分后自动收缩
                    _pages = max(1, (len(_flat_ids) + _npp - 1) // _npp)
                    _pg = int(st.session_state.get(_pg_key, 0) or 0)
                    _pg = max(0, min(_pg, _pages - 1))
                    st.session_state[_pg_key] = _pg
                    _flat_seg = _flat_ids[_pg * _npp:(_pg + 1) * _npp]
                    st.markdown(
                        f"#### 第 {_pg + 1}/{_pages} 页 · 共 {len(_flat_ids)} 道到期真题"
                    )
                    st.caption("按逾期天数从多到少排列：逾期最久的在最前，今日到期在最后。"
                               "做完一道就少一道，判分后自动重排。")
                    for _off_flat, _qid_flat in enumerate(_flat_seg, start=_pg * _npp + 1):
                        _q_flat = _q_by_id3.get(_qid_flat)
                        if _q_flat is None:
                            continue
                        _yr_flat = getattr(_q_flat, "year", "") or ""
                        _ch_flat = _norm_ch12(getattr(_q_flat, "chapter", "") or "")
                        _tag_flat = f"{_yr_flat}真题 · {_ch_flat}" if _yr_flat else _ch_flat
                        _rv_card(_off_flat, _qid_flat, _tag_flat)
                    if _pages > 1:
                        _pc1, _pc2, _pc3 = st.columns([1, 2, 1])
                        with _pc1:
                            if st.button("⬅ 上一页", key=f"rv_prev_flat_{_ch_norm}",
                                         use_container_width=True, disabled=_pg <= 0):
                                st.session_state[_pg_key] = _pg - 1
                                st.rerun(scope="fragment")
                        with _pc3:
                            if st.button("下一页 ➡", key=f"rv_next_flat_{_ch_norm}",
                                         use_container_width=True, disabled=_pg >= _pages - 1):
                                st.session_state[_pg_key] = _pg + 1
                                st.rerun(scope="fragment")
                        with _pc2:
                            st.caption(f"每页 {_npp} 道，按逾期天数排序。")
                else:
                    st.caption(f"共 {len(_flat_ids)} 道真题错题，按年份从近到远排列。")
                    _idx = 0
                    for _qid_flat in _flat_ids:
                        _q_flat = _q_by_id3.get(_qid_flat)
                        if _q_flat is None:
                            continue
                        _idx += 1
                        _yr_flat = getattr(_q_flat, "year", "") or ""
                        _ch_flat = _norm_ch12(getattr(_q_flat, "chapter", "") or "")
                        _tag_flat = f"{_yr_flat}真题 · {_ch_flat}" if _yr_flat else _ch_flat
                        _rv_card(_idx, _qid_flat, _tag_flat)
            else:
                _buckets = {}
                for _qid in list(_z_ids) + list(_o_ids):
                    _bk = _rv_kp(_qid)
                    if _bk == "__excluded__":
                        continue
                    _buckets.setdefault(_bk, []).append(_qid)

                # 单题二级组并回一级簇：当前错题池里某二级方法只命中 1 道时，
                # 不再单独成组，并入同名一级簇，避免大量“只有 1 道题的方法组”。
                _merged_buckets = {}
                for _bk, _qids_b in _buckets.items():
                    if "::" in _bk and len(_qids_b) == 1:
                        _l1_bk = _bk.split("::", 1)[0]
                        _merged_buckets.setdefault(_l1_bk, []).extend(_qids_b)
                    else:
                        _merged_buckets.setdefault(_bk, []).extend(_qids_b)
                _buckets = _merged_buckets

                _rv_shown = set(_rv_cycle_get().get("shown") or [])
                _rv_groups = []
                for _kname, _qids_k in _buckets.items():
                    # 本轮已经排过版的排到后面：错次再多，也不能一直霸占每簇的前两个位置
                    _sorted_k = sorted(_qids_k, key=lambda i: ((i in _rv_shown),) + _rv_sort_key(i))
                    _new_k = [i for i in _sorted_k if _rv_is_new(i)]
                    _is_zt = lambda i: _rv_is_zhenti(_q_by_id3.get(i))
                    _zt_k = [i for i in _sorted_k if _is_zt(i)]
                    _ob_k = [i for i in _sorted_k if not _is_zt(i)]
                    _target = 3 if _new_k else 2
                    _take = []
                    # ① 本轮新错优先 1 道（不限书目）
                    if _new_k:
                        _take.append(_new_k[0])
                    # ② 真题 1 道（若①已是真题则不重复占位）
                    if not any(_is_zt(i) for i in _take):
                        _rest_zt = [i for i in _zt_k if i not in _take]
                        if _rest_zt:
                            _take.append(_rest_zt[0])
                    # ③ 其它书 1 道（880 / 亚瑟 / 张宇），真题不足时由 ④ 补齐
                    _rest_ob = [i for i in _ob_k if i not in _take]
                    if len(_take) < _target and _rest_ob:
                        _take.append(_rest_ob[0])
                    # ④ 仍不满（该簇没有这类题）就从剩余里按排序补
                    for _x in _sorted_k:
                        if len(_take) >= _target:
                            break
                        if _x not in _take:
                            _take.append(_x)
                    _take = _take[:_target]
                    if not _take:
                        continue
                    # 显示顺序：新错 → 真题 → 其它书
                    _take.sort(key=lambda i: (0 if i in _new_k else 1, 0 if _is_zt(i) else 1))
                    _rv_groups.append((_kname, _take, len(_qids_k)))

                if not _rv_groups:
                    st.success("这一章的错题今天都处理完了。换一章继续，或者明天再来。")
                else:
                    if _ch_norm == "重点错题":
                        # 与 4100 段共用同一份白名单，避免两处定义漂移
                        _CORE_KP = set(_FOCUS_KP_CAP)
                        _LOW_KP = {"03-反常积分敛散", "03-物理应用", "06-几何与物理应用"}
                        def _rv_group_sort_key(_g):
                            _gname = _g[0]
                            _g1 = _gname.split("::")[0]
                            if _g1 in _LOW_KP:
                                _tier = 2
                            elif _g1 in _CORE_KP:
                                _tier = 0
                            else:
                                _tier = 1
                            _n_new = sum(1 for i in _g[1] if _rv_is_new(i))
                            return (_tier, -_n_new, -_g[2], _gname)
                        _rv_groups.sort(key=_rv_group_sort_key)
                    else:
                        _rv_groups.sort(key=lambda g: (-sum(1 for i in g[1] if _rv_is_new(i)), -g[2], g[0]))
                    _gpp = 5                      # 每页 5 个方法组（≈8 道）
                    _pages = max(1, (len(_rv_groups) + _gpp - 1) // _gpp)
                    _pg = int(st.session_state.get(_pg_key, 0) or 0)
                    _pg = max(0, min(_pg, _pages - 1))
                    st.session_state[_pg_key] = _pg
                    _gseg = _rv_groups[_pg * _gpp:(_pg + 1) * _gpp]
                    _total = sum(len(g[1]) for g in _rv_groups)
                    _n_new = sum(1 for g in _rv_groups for i in g[1] if _rv_is_new(i))
                    if _ch_norm == "重点错题":
                        _title_mid = f"重点精选 {_total} 道"
                    else:
                        _title_mid = f"全章精选 {_total} 道"
                    st.markdown(
                        f"#### 第 {_pg + 1}/{_pages} 页 · 本页 {len(_gseg)} 组 / "
                        f"{_title_mid}（同来源共 {sum(len(v) for v in _buckets.values())} 道）"
                    )
                    if _ch_norm == "重点错题":
                        st.caption("按二级方法聚合，已排除证明题；每组取错次最高的题，无需按轮次标记。")
                    elif _since:
                        st.caption(f"本轮自 {_since.replace('T', ' ')} 起，新错题 {_n_new} 道已排在各簇最前；"
                                   f"没设本轮时按「错次多」排。")
                    else:
                        st.caption("按错次多排序；新错题会自动排在各簇最前。")
                    _idx = 0
                    for _kname, _take, _pool in _gseg:
                        _new_n = sum(1 for i in _take if _rv_is_new(i))
                        if "::" in _kname:
                            _l1s, _, _l2s = _kname.partition("::")
                            _kp_short = _l1s.split("-", 1)[-1]
                            # 二级名与一级名相同（如"极坐标换元::极坐标换元"）只显示一次
                            if _l2s and _l2s != "综合" and _l2s != _kp_short:
                                _kp_short = f"{_kp_short} · {_l2s}"
                        else:
                            _kp_short = _kname.split("-", 1)[-1]
                        st.markdown(
                            "<div class='wb-hd' style='margin:16px 0 4px;'>"
                            f"<span class='wb-pill wb-blue'>🔹 {html.escape(_kp_short)}</span>"
                            f"<span class='wb-meta'>本组 {len(_take)} 道（新 {_new_n} · 旧 {len(_take) - _new_n}）"
                            f" · 同组共 {_pool} 道</span></div>",
                            unsafe_allow_html=True,
                        )
                        for _qid in _take:
                            _idx += 1
                            _rv_card(_idx, _qid,
                                     "真题" if _rv_is_zhenti(_q_by_id3.get(_qid)) else "同类")
                    if _pages > 1:
                        _pc1, _pc2, _pc3 = st.columns([1, 2, 1])
                        with _pc1:
                            if st.button("⬅ 上一页", key=f"rv_prev_{_ch_norm}", use_container_width=True,
                                         disabled=_pg <= 0):
                                st.session_state[_pg_key] = _pg - 1
                                st.rerun(scope="fragment")
                        with _pc3:
                            if st.button("下一页 ➡", key=f"rv_next_{_ch_norm}", use_container_width=True,
                                         disabled=_pg >= _pages - 1):
                                st.session_state[_pg_key] = _pg + 1
                                st.rerun(scope="fragment")
                        with _pc2:
                            st.caption(f"共 {len(_rv_groups)} 个方法组；一组一类方法，做完一组再换下一组。")

        # ---- 🎯 错题拼卷：成套模拟 + 限时 + 出分 + 回写记忆曲线 ----
        if _rv_view == "错题拼卷":
            import time as _time_exam
            import json as _json_exam
            from datetime import datetime as _dt_exam
            _exam_state_key = f"exam_state_{current_subject.value}"
            _exam_hist_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "user_data", "exam_history.json"
            )

            def _exam_load_history():
                try:
                    with open(_exam_hist_path, "r", encoding="utf-8") as f:
                        _d = _json_exam.load(f)
                    return _d if isinstance(_d, list) else []
                except FileNotFoundError:
                    return []
                except Exception as _e:
                    # 不能静默返回 []：否则下一次 append 会直接覆盖写，历史永久丢失。
                    # 先把损坏文件改名留档，再空hist继续。
                    _bak = f"{_exam_hist_path}.corrupt.{int(_time_exam.time())}"
                    try:
                        os.replace(_exam_hist_path, _bak)
                    except Exception:
                        pass
                    st.warning(f"exam_history.json 读取失败，已备份为 {os.path.basename(_bak)}：{_e}")
                    return []

            def _exam_save_history(rec):
                hist = _exam_load_history()
                hist.append(rec)
                try:
                    _tmp = _exam_hist_path + ".tmp"
                    with open(_tmp, "w", encoding="utf-8") as f:
                        _json_exam.dump(hist, f, ensure_ascii=False, indent=2)
                    os.replace(_tmp, _exam_hist_path)   # 原子替换，避免写一半崩溃损坏历史
                except Exception as _e:
                    st.warning(f"历史记录保存失败: {_e}")

            def _exam_gen_paper():
                """按数二真题分布抽题：选择(7高数+3线代)+填空(5高数+1线代)+解答(5高数+1线代)，按wrong_count降序。"""
                pool = [
                    (qid, rec) for qid, rec in state_mgr.wrong_questions.items()
                    if rec.is_active_in_pool and rec.wrong_count > 0 and qid in _q_by_id3
                ]
                buckets = {}
                for qid, rec in pool:
                    q = _q_by_id3[qid]
                    cat = q.category if hasattr(q, "category") else ChapterCategory.ADVANCED_MATH
                    subj = "math" if cat == ChapterCategory.ADVANCED_MATH else ("linalg" if cat == ChapterCategory.LINEAR_ALGEBRA else "other")
                    key = (q.question_type, subj)
                    buckets.setdefault(key, []).append((qid, rec.wrong_count))
                for k in buckets:
                    buckets[k].sort(key=lambda x: -x[1])
                quota = [
                    (QuestionType.CHOICE, "math", 7),
                    (QuestionType.CHOICE, "linalg", 3),
                    (QuestionType.FILL_BLANK, "math", 5),
                    (QuestionType.FILL_BLANK, "linalg", 1),
                    (QuestionType.SOLUTION, "math", 5),
                    (QuestionType.SOLUTION, "linalg", 1),
                ]
                picked = []
                avail = {}
                for qt, subj, n in quota:
                    lst = buckets.get((qt, subj), [])
                    avail[f"{qt.value}_{subj}"] = len(lst)
                    picked.extend([q for q, _ in lst[:n]])
                return picked, avail

            def _exam_normalize_choice(s):
                """选择题答案归一化：取首字母A/B/C/D。"""
                s = (s or "").strip().upper()
                for ch in s:
                    if ch in "ABCD":
                        return ch
                return s

            def _exam_already_reviewed_today(qid):
                """检查这道题今天是否已在每日错题中复习过（避免重复推进记忆曲线）。"""
                rec = state_mgr.wrong_questions.get(qid)
                if not rec:
                    return False
                last = str(getattr(rec, "last_reviewed_at", "") or "")
                today_s = _dt_exam.now().strftime("%Y-%m-%d")
                return last.startswith(today_s)

            _exam = st.session_state.get(_exam_state_key, {})
            _exam_phase = _exam.get("phase", "idle")

            # ---- 待机界面 ----
            if _exam_phase == "idle":
                st.markdown("#### 错题拼卷 · 限时成套模拟")
                st.caption("从错题池抽题组成150分模拟卷，180分钟限时，交卷后自动判分并回写记忆曲线。本卷为错题重组卷，分数仅反映错题掌握情况，非模考分。")
                _picked, _avail = _exam_gen_paper()
                _cm = _avail.get("选择_math", 0)
                _cl = _avail.get("选择_linalg", 0)
                _fm = _avail.get("填空_math", 0)
                _fl = _avail.get("填空_linalg", 0)
                _sm = _avail.get("解答_math", 0)
                _sl = _avail.get("解答_linalg", 0)
                st.info(
                    f"按数二真题分布组卷：选择(高数7+线代3)、填空(高数5+线代1)、解答(高数5+线代1)\n\n"
                    f"当前可用：选择 高数{_cm}/线代{_cl} · 填空 高数{_fm}/线代{_fl} · 解答 高数{_sm}/线代{_sl}"
                )
                if st.button("📝 开始拼卷（180分钟限时）", type="primary", use_container_width=True):
                    if len(_picked) < 3:
                        st.error("错题池题目太少，无法组卷。")
                    else:
                        st.session_state[_exam_state_key] = {
                            "phase": "exam",
                            "qids": _picked,
                            "start": _time_exam.time(),
                            "answers": {},
                            "current": 0,
                        }
                        st.rerun()

                # 待机时的组卷预览题号，供下方常驻的「导出做题本」区块复用
                st.session_state["_exam_preview_qids"] = list(_picked)

                _hist = [h for h in _exam_load_history() if h.get("subject", "") == current_subject.value]
                if _hist:
                    st.markdown("---")
                    st.markdown("##### 历史成绩")
                    for h in reversed(_hist[-10:]):
                        _subj = h.get("subject", "")
                        st.caption(f"{h.get('date','')} · {_subj} · {h.get('total',0)}分 · 用时{h.get('mins',0)}分钟")

            # ---- 考试界面 ----
            elif _exam_phase == "exam":
                _qids = list(_exam["qids"])
                _start = _exam["start"]
                _elapsed = _time_exam.time() - _start
                _remaining = max(0, 180 * 60 - _elapsed)
                _mins = int(_remaining // 60)
                _secs = int(_remaining % 60)
                _cur = min(_exam.get("current", 0), len(_qids) - 1)

                st.markdown(
                    f'<div style="background:#f1f5f9;border-radius:8px;padding:10px 16px;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;">'
                    f'<span style="font-size:20px;font-weight:800;color:#0f172a;">⏰ {_mins:02d}:{_secs:02d}</span>'
                    f'<span style="color:#64748b;font-size:13px;">第 {_cur+1}/{len(_qids)} 题 · 满分150</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
                if _remaining <= 0:
                    st.warning("时间到！自动交卷。")
                    st.session_state[_exam_state_key]["phase"] = "grading"
                    st.rerun()

                # 题号导航
                _nav_cols = st.columns(min(len(_qids), 11))
                for _ni, _nqid in enumerate(_qids):
                    with _nav_cols[_ni % len(_nav_cols)]:
                        _done = _nqid in st.session_state[_exam_state_key].get("answers", {})
                        if st.button(f"{_ni+1}", key=f"exam_nav_{_ni}",
                                     type="primary" if _ni == _cur else "secondary",
                                     use_container_width=True):
                            st.session_state[_exam_state_key]["current"] = _ni
                            st.rerun()

                _cur_qid = _qids[_cur]
                if _cur_qid not in _q_by_id3:
                    st.error("题目已失效，请重新组卷。")
                    st.session_state.pop(_exam_state_key, None)
                    st.stop()
                _cur_q = _q_by_id3[_cur_qid]
                st.markdown(f"**第 {_cur+1} 题**（{_cur_q.question_type.value}）")
                render_question_stem(_cur_q)
                if _cur_q.options and not getattr(_cur_q, "stem_img", ""):
                    for _oi, _opt in enumerate(_cur_q.options):
                        st.markdown(_opt)

                # 统一流程：三类题型都在纸上作答，交卷后逐题自评（不再手输选项字母）
                st.info("✍️ 请在草稿纸上作答，交卷后对照参考答案逐题自评（选择 / 填空 / 解答同一套流程）。")

                _b1, _b2, _b3 = st.columns([1, 1, 2])
                with _b1:
                    if _cur > 0:
                        if st.button("← 上一题", use_container_width=True):
                            st.session_state[_exam_state_key]["current"] = _cur - 1
                            st.rerun()
                with _b2:
                    if _cur < len(_qids) - 1:
                        if st.button("下一题 →", use_container_width=True):
                            st.session_state[_exam_state_key]["current"] = _cur + 1
                            st.rerun()
                with _b3:
                    if st.button("📤 交卷", type="primary", use_container_width=True):
                        st.session_state[_exam_state_key]["phase"] = "grading"
                        st.rerun()

            # ---- 判分界面 ----
            elif _exam_phase == "grading":
                _qids = [q for q in _exam["qids"] if q in _q_by_id3]
                if not _qids:
                    st.error("题目数据失效，请重新组卷。")
                    st.session_state.pop(_exam_state_key, None)
                    st.stop()
                _start = _exam["start"]
                _total_mins = int((_time_exam.time() - _start) // 60)
                st.markdown("#### 📋 判分 · 逐题自评")
                st.caption("选择题、填空题、解答题统一自评：对照参考答案选「对 / 半对 / 错」。分数由自评结果累计，同时写回记忆曲线。")

                _sol_qs = [q for q in _qids if _q_by_id3[q].question_type == QuestionType.SOLUTION]
                _sol_count = len(_sol_qs)
                _sol_per = 70 // _sol_count if _sol_count else 0

                for _gi, _qid in enumerate(_qids):
                    _q = _q_by_id3[_qid]
                    with st.container(border=True):
                        st.markdown(f"**{_gi+1}.** {_q.question_type.value} · {html.escape(str(_q.chapter or ''))}")
                        render_question_stem(_q)
                        if _q.options and not getattr(_q, "stem_img", ""):
                            for _oi, _opt in enumerate(_q.options):
                                st.markdown(_opt)
                        if _q.question_type == QuestionType.SOLUTION:
                            st.markdown(f"参考答案：`{getattr(_q, 'answer', '') or '（见解析）'}`")
                            if _q.solution:
                                with st.expander("查看解析"):
                                    st.markdown(_q.solution)
                            st.radio(
                                f"自评第{_gi+1}题", ["对（满分）", "半对（半分）", "错（0分）"],
                                key=f"self_{_qid}", horizontal=True, index=2
                            )
                        elif _q.question_type == QuestionType.FILL_BLANK:
                            st.markdown(f"参考答案：`{getattr(_q, 'answer', '') or '—'}`")
                            st.radio(
                                f"自评第{_gi+1}题", ["对（5分）", "错（0分）"],
                                key=f"self_{_qid}", horizontal=True, index=1
                            )
                        else:
                            # 选择题：与填空/解答同一套自评
                            st.markdown(f"参考答案：`{getattr(_q, 'answer', '') or '—'}`")
                            st.radio(
                                f"自评第{_gi+1}题", ["对（5分）", "错（0分）"],
                                key=f"self_{_qid}", horizontal=True, index=1
                            )

                if st.button("✅ 确认判分并出分", type="primary", use_container_width=True):
                    _choice_score = 0
                    _fill_score = 0
                    _sol_score = 0
                    for _qid in _qids:
                        _q = _q_by_id3[_qid]
                        if _q.question_type == QuestionType.CHOICE:
                            _cv = st.session_state.get(f"self_{_qid}", "错（0分）")
                            if _cv.startswith("对"):
                                _choice_score += 5
                        elif _q.question_type == QuestionType.FILL_BLANK:
                            _fv = st.session_state.get(f"self_{_qid}", "错（0分）")
                            if _fv.startswith("对"):
                                _fill_score += 5
                        elif _q.question_type == QuestionType.SOLUTION:
                            _sv = st.session_state.get(f"self_{_qid}", "错（0分）")
                            if _sv.startswith("对"):
                                _sol_score += _sol_per
                            elif _sv.startswith("半对"):
                                _sol_score += _sol_per // 2
                    _total = _choice_score + _fill_score + _sol_score

                    # 批量回写记忆曲线（跳过今天已在每日错题复习过的题）
                    _skipped = 0
                    _failed_qids = []
                    for _qid in _qids:
                        _q = _q_by_id3[_qid]
                        _sv = st.session_state.get(f"self_{_qid}", "错（0分）")
                        _correct = _sv.startswith("对")
                        if _exam_already_reviewed_today(_qid):
                            _skipped += 1
                            continue
                        try:
                            _f = apply_grade(_qid, _correct, "exam")
                            if not _f["save_ok"]:
                                _failed_qids.append(_qid)
                        except Exception as _e:
                            _failed_qids.append(_qid)
                    if _skipped:
                        st.info(f"（{_skipped}道题今天已在每日错题复习过，跳过回写避免重复推进记忆曲线）")
                    if _failed_qids:
                        st.warning(f"{len(_failed_qids)} 题未写入（{', '.join(_failed_qids[:10])}），请刷新后重试")

                    _exam_save_history({
                        "subject": current_subject.value,
                        "date": _dt_exam.now().strftime("%Y-%m-%d %H:%M"),
                        "total": _total,
                        "mins": _total_mins,
                        "choice_score": _choice_score,
                        "fill_score": _fill_score,
                        "sol_score": _sol_score,
                        "count": len(_qids),
                    })
                    st.session_state[_exam_state_key] = {
                        "phase": "done",
                        "total": _total,
                        "choice_score": _choice_score,
                        "fill_score": _fill_score,
                        "sol_score": _sol_score,
                        "mins": _total_mins,
                        "count": len(_qids),
                    }
                    st.rerun()

            # ---- 出分界面 ----
            elif _exam_phase == "done":
                st.markdown("#### 🎉 拼卷完成")
                _total = _exam.get("total", 0)
                _color = "#16a34a" if _total >= 100 else ("#f59e0b" if _total >= 70 else "#dc2626")
                st.markdown(
                    f'<div style="text-align:center;padding:30px;background:#f8fafc;border-radius:12px;margin:20px 0;">'
                    f'<div style="font-size:48px;font-weight:900;color:{_color};">{_total}<span style="font-size:20px;color:#64748b;">/150</span></div>'
                    f'<div style="color:#64748b;margin-top:8px;">用时 {_exam.get("mins",0)} 分钟 · {_exam.get("count",0)} 题</div>'
                    f'<div style="margin-top:16px;display:flex;justify-content:center;gap:24px;">'
                    f'<span>选择 {_exam.get("choice_score",0)}/50</span>'
                    f'<span>填空 {_exam.get("fill_score",0)}/30</span>'
                    f'<span>解答 {_exam.get("sol_score",0)}/70</span>'
                    f'</div></div>',
                    unsafe_allow_html=True,
                )
                st.caption("本卷为错题重组卷，分数仅反映错题掌握情况，非模考分。对错结果已回写艾宾浩斯记忆曲线。")
                if st.button("🔄 再拼一套", use_container_width=True):
                    st.session_state.pop(_exam_state_key, None)
                    st.rerun()

            # ---- A4 做题本导出（待机与考试中都常驻；生成完自动出现下载按钮） ----
            if _exam_phase in ("idle", "exam"):
                _exp_qids = (
                    list(_exam.get("qids", []))
                    if _exam_phase == "exam"
                    else list(st.session_state.get("_exam_preview_qids", []))
                )
                _exp_qs = [_q_by_id3[q] for q in _exp_qids if q in _q_by_id3]
                if len(_exp_qs) >= 3:
                    # sig/paper_id 必须与实际渲染的题对象同源：题库缺失的 id 不参与签名，
                    # 否则会出现“标题声称 N 题、PDF 只有 M 题”且 sig 不变（DS 七轮 P0）。
                    _exp_qids = [q.id for q in _exp_qs]
                    _exp_sig = hashlib.md5("|".join(sorted(_exp_qids)).encode("utf-8")).hexdigest()[:8]
                    _exp_pdf_id = f"错题拼卷_{current_subject.value}_{len(_exp_qs)}题_{_exp_sig}"
                    _exp_title = f"错题拼卷 · {current_subject.value} · 共 {len(_exp_qs)} 题"
                    st.markdown("---")
                    st.markdown("##### 📕 导出错题拼卷（三种作答版式）")
                    render_eb_pdf_panel(
                        sig=_exp_sig,
                        qs=_exp_qs,
                        paper_id=_exp_pdf_id,
                        subject_str=current_subject.value,
                        user_api_key=user_api_key,
                        title=_exp_title,
                        editions=(
                            PDFEdition.WORKBOOK_A4.value,
                            PDFEdition.COMPACT_A4.value,
                            PDFEdition.REAL_EXAM.value,
                        ),
                        key_prefix=f"exam_{_exp_sig}",
                    )

        # ---- 到期真题：复用每日错题的 A4 做题本/紧凑版/解析版异步导出（2026-11-28） ----
        # 导出范围=当前视图全部到期真题（_rv_z_ids，已按逾期天数降序），不受每页 10 道分页限制；
        # sig 加 rvdue_ 前缀，避免与每日错题/错题拼卷同题集合时缓存文件名碰撞、PDF 内标题串味。
        if _rv_view == "到期真题" and _rv_z_ids:
            _due_qs = [_q_by_id3[q] for q in _rv_z_ids if q in _q_by_id3]
            if _due_qs:
                if len(_due_qs) < len(_rv_z_ids):
                    st.warning(f"有 {len(_rv_z_ids) - len(_due_qs)} 道到期真题不在当前题库，已跳过导出。")
                _due_qids = [q.id for q in _due_qs]
                _due_sig = "rvdue_" + hashlib.md5("|".join(sorted(_due_qids)).encode("utf-8")).hexdigest()[:8]
                _due_pdf_id = f"到期真题_{current_subject.value}_{_due_sig}"
                st.markdown("---")
                st.markdown("##### 📕 导出到期真题（三种作答版式）")
                st.caption(f"共 {len(_due_qs)} 道到期真题（含全部页码，按逾期天数从多到少排序）；三版式同源，仅留白不同，生成完自动出现下载按钮。判分后如需更新导出集合，请刷新页面。")
                render_eb_pdf_panel(
                    sig=_due_sig,
                    qs=_due_qs,
                    paper_id=_due_pdf_id,
                    subject_str=current_subject.value,
                    user_api_key=user_api_key,
                    title=f"到期真题复习 · {current_subject.value} · 共 {len(_due_qs)} 题",
                    editions=(
                        PDFEdition.WORKBOOK_A4.value,
                        PDFEdition.COMPACT_A4.value,
                        PDFEdition.REAL_EXAM.value,
                    ),
                    key_prefix=f"due_{_due_sig}",
                )

        _rv_ch_key = "重点错题" if _rv_view == "重点错题" else _rv_pick
        render_rv_cards(_rv_z_ids, _rv_o_ids, _rv_ch_key,
                        flat_mode=(_rv_view in ("按最近真题", "到期真题")),
                        flat_page_size=(10 if _rv_view == "到期真题" else None))

# 7. URL 错题码同步（把当前科目错题状态写回网址，保持链接可跨设备恢复）
# =========================================================================
if url_data_key and current_subject != SubjectType.CUSTOM:
    latest_code = state_mgr.to_url_code(canonical_ids)
    # 仅在真正变化时写入，避免无谓 rerun
    if st.query_params.get(url_data_key) != latest_code:
        st.query_params[url_data_key] = latest_code
    # seen 码(已抽过题)写回 n1/n2/n3,与错题码独立
    if url_seen_key:
        seen_code = state_mgr.seen_to_url_code(canonical_ids)
        if st.query_params.get(url_seen_key) != seen_code:
            st.query_params[url_seen_key] = seen_code
    # 真题错题/seen 码写回 z1/zn1 等(锚定真题 canonical,与 880 的 d/n 独立)
    if url_zhenti_key and zhenti_canonical:
        zt_code = state_mgr.to_url_code(zhenti_canonical)
        if st.query_params.get(url_zhenti_key) != zt_code:
            st.query_params[url_zhenti_key] = zt_code
    if url_zhenti_seen_key and zhenti_canonical:
        zt_seen_code = state_mgr.seen_to_url_code(zhenti_canonical)
        if st.query_params.get(url_zhenti_seen_key) != zt_seen_code:
            st.query_params[url_zhenti_seen_key] = zt_seen_code
    if url_1000_key and canonical_1000:
        k_code = state_mgr.to_url_code(canonical_1000)
        if st.query_params.get(url_1000_key) != k_code:
            st.query_params[url_1000_key] = k_code
    if url_1000_seen_key and canonical_1000:
        k_seen_code = state_mgr.seen_to_url_code(canonical_1000)
        if st.query_params.get(url_1000_seen_key) != k_seen_code:
            st.query_params[url_1000_seen_key] = k_seen_code

# 试卷码同步：把当前生成的试卷题号写回网址（q1/q2/q3），做完后可凭链接查阅答案
if paper_url_key and current_subject != SubjectType.CUSTOM:
    _cur_bundle = st.session_state.get("current_bundle_p1")
    _cur_paper = st.session_state.get("current_paper_p1")
    _papers_qids = None
    if _cur_bundle:
        _papers_qids = [[q.id for q in p.questions] for p in _cur_bundle.papers]
    elif _cur_paper:
        _papers_qids = [[q.id for q in _cur_paper.questions]]
    if _papers_qids:
        _pcode = StateManager.encode_papers_code(_papers_qids, canonical_ids)
        if st.query_params.get(paper_url_key) != _pcode:
            st.query_params[paper_url_key] = _pcode

# AI 配置同步：仅 Base URL 与 Model 进网址，API Key 严禁写入
_ai_url = st.session_state.get("ai_base_url", "")
_ai_model = st.session_state.get("ai_model", "")
if _ai_url and st.query_params.get("au") != _ai_url:
    st.query_params["au"] = _ai_url
if _ai_model and st.query_params.get("am") != _ai_model:
    st.query_params["am"] = _ai_model


# =========================================================================
# 8. Academic Footer
# =========================================================================
st.markdown(
    f"""
    <div style="text-align:center; color:#94a3b8; font-size:12px; margin-top:50px; padding:24px 0; border-top:1px solid #e2e8f0;">
        考研拼好卷系统 · 当前书籍: {current_books_str} · 当前科目: {current_subject.value} · {len(loaded_chapters)} 章 · {len(all_questions)} 题
    </div>
    """,
    unsafe_allow_html=True,
)
