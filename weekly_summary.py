#!/usr/bin/env python3
"""
周报生成器 - 每周总结Nature/Science系列的磁性/铁电工作
"""

import os
import sys
import json
import re
import requests
import html
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional, Tuple
from ai_summarizer import build_provider
from author_utils import authors_label as format_authors_label
from abstract_scraper import AbstractScraper
from text_normalizer import normalize_articles_inplace, normalize_text, strip_announce_prefix
from ai_breaker import with_breaker
from link_utils import normalize_link
from research_context import byline_parts, card_sections
from focus_core import report_sort_key
from translator import translate_text
from zh_enricher import needs_abstract_zh, needs_title_zh
from concurrent.futures import ThreadPoolExecutor, as_completed
from weekly_page_enhancer import enhance_weekly_archive
from weekly_prompts import _build_analyze_prompt
from cross_relevance import (
    _primary_profile, cross_sort_key, effective_cross_score, effective_me_score,
    enrich_cross_relevance, is_cross_item, is_strongly_relevant, rule_cross_tier,
    strong_min_score,
)
import time
import threading

try:
    from config import AI_CONFIG as DEFAULT_AI_CONFIG
except ImportError:
    DEFAULT_AI_CONFIG = {}


# 全站的 pub_date 都是北京日历日（rss_fetcher 按 UTC+8 落库），而 GitHub runner 的
# 本地时间是 UTC。周报页脚、index.json 时间戳、默认周窗口统一用北京时间，否则
# 页面上的「更新时间」会比正文里的日期整整早 8 小时（看起来像跑失败了），
# 跨零点时甚至和自己的 week_end 差一天。
BEIJING_TZ = timezone(timedelta(hours=8))


class WeekOutsideDataWindow(RuntimeError):
    """请求的这一周完全不在留存数据窗口内。

    和「本周没有符合条件的文献」是两回事：前者再跑多少次也不可能生成，
    后者只是这周确实没有值得收录的论文。
    """


def _safe_text(value) -> str:
    return html.escape(normalize_text(value or ""), quote=True)


def _safe_multiline(value) -> str:
    return _safe_text(value).replace("\n", "<br/>")


def _safe_url(value) -> str:
    url = str(value or "").strip()
    if not url:
        return "#"
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            return "#"
    except Exception:
        return "#"
    return html.escape(url, quote=True)


def _safe_id(value) -> str:
    raw = str(value or "")
    cleaned = "".join(c if (c.isalnum() or c in "-_") else "_" for c in raw)
    return cleaned or "x"


# ---------------------------------------------------------------- 卡片公用件
# 三个区块（核心方向 / 与你方向相关 / 主列表）此前各写各的元信息，
# 结果核心区块连作者、日期、摘要折叠都没有，与日报差了一大截。
# 这里抽成公用件，三处共用，改一次三处一起变。

_ABSTRACT_TEASER_CHARS = 220


def _weekly_meta_chips(item: Dict, extra: Optional[List[str]] = None) -> str:
    """「作者：A、B、C。期刊，日期（入库）」一行文字 + 标签（范例版式，与日报卡片一致）。"""
    bp = byline_parts(item)
    journal = str(item.get('journal') or '').strip()
    if journal:
        # 显示规范期刊名，而不是原始 feed 标题：
        # 'Wiley: Advanced Science: Table of Contents' → 'Advanced Science'。
        canonical = WeeklySummarizer._canonical_journal(journal) or journal
        bp["source"] = bp["source"].replace(journal, canonical, 1) if bp["source"] else canonical
    segs = []
    if bp["authors"]:
        segs.append(f"<span class='weekly-byline-authors'>作者：{_safe_text(bp['authors'])}。</span>")
    src = "，".join(x for x in (bp["source"], bp["date"] or str(item.get('date') or '')) if x)
    if bp["fetched"]:
        src += f"（{bp['fetched']}）"
    if src:
        segs.append(f"<span class='weekly-byline-source'>{_safe_text(src)}</span>")
    byline = f"<div class='weekly-byline'>{''.join(segs)}</div>" if segs else ""
    chips = "".join(extra or [])
    return byline + (f"<div class='weekly-chip-row'>{chips}</div>" if chips else "")


def _weekly_relevance_html(item: Dict) -> str:
    """相关度：两枚紧凑徽标（交叉分 / 画像分），与日报卡片同一套样式与口径。
    两者含义不同，合成一个数会把信息抹掉。"""
    cross = effective_cross_score(item)
    me = effective_me_score(item)

    def meter(label: str, value: float, cls: str) -> str:
        value = max(0.0, min(10.0, value))
        text = f"{value:.1f}".rstrip("0").rstrip(".")
        return (f"<span class='weekly-relevance {cls}' aria-label='{label} {text} / 10' title='{label} {text} / 10'>"
                f"<span>{label}</span>"
                f"<span class='weekly-relevance-track'><i class='weekly-relevance-bar {cls}' "
                f"style='width:{value * 10:.1f}%'></i></span>"
                f"<strong>{text}</strong></span>")

    return (f"<div class='weekly-relevance-row'>{meter('AI×科学交叉', cross, 'is-cross')}"
            f"{meter('方向匹配', me, 'is-me')}</div>")


# 日报 AI 已经为每篇写好的字段：周报直接复用（按链接对上），不再为同一篇论文花第二次 AI。
_DAILY_REUSE_FIELDS = (
    "headline_zh", "title_zh", "abstract_zh", "abstract_zh_full", "summary",
    "related_work", "implication", "me_reason", "cross_reason", "cross_score", "me_score",
    "fetch_time",
)


_ARXIV_VERSION_RE = re.compile(r"(arxiv\.org/(?:abs|pdf)/[^/?#]+?)v\d+$")


def _paper_key(link: str) -> str:
    """同一篇在日报与索引里的链接可能差 http/https、末尾斜杠、arXiv 版本号。"""
    s = normalize_link(link).strip().lower().rstrip("/")
    s = s.replace("http://", "https://", 1)
    return _ARXIV_VERSION_RE.sub(r"\1", s)


def _merge_daily_fields(articles: List[Dict], week_start: str, week_end: str,
                        data_dir: str = "data") -> int:
    """把 data/daily_summary_<日>.json 里同一篇论文的 AI 字段补进周报条目（只补空字段）。

    周报从 index.json 取文，那里没有编辑式标题、导读、关联与启发 —— 这些只在日报 AI
    产出的 sidecar 里。日报按抓取日归档，比 pub_date 晚一两天很常见，所以窗口往后多看 3 天。
    返回补到字段的条目数。fail-soft：sidecar 缺失/损坏直接跳过。
    """
    try:
        start = datetime.strptime(week_start, "%Y-%m-%d")
        end = datetime.strptime(week_end, "%Y-%m-%d") + timedelta(days=3)
    except (TypeError, ValueError):
        return 0
    by_link: Dict[str, Dict] = {}
    day = start
    while day <= end:
        path = os.path.join(data_dir, f"daily_summary_{day.strftime('%Y-%m-%d')}.json")
        day += timedelta(days=1)
        try:
            with open(path, "r", encoding="utf-8") as f:
                rows = (json.load(f) or {}).get("full_list") or []
        except Exception:
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("link"):
                by_link.setdefault(_paper_key(row["link"]), row)
    merged = 0
    for a in articles or []:
        if not isinstance(a, dict) or not a.get("link"):
            continue
        row = by_link.get(_paper_key(a["link"]))
        if not row:
            continue
        changed = False
        for key in _DAILY_REUSE_FIELDS:
            value = row.get(key)
            if value in (None, "", []) or a.get(key) not in (None, "", []):
                continue
            a[key] = value
            changed = True
        merged += changed
    return merged


def _weekly_full_cards_limit() -> int:
    """每个专题最多多少篇完整卡片（env WEEKLY_FULL_CARDS，默认 40；0 = 不限）。"""
    try:
        value = int(os.environ.get("WEEKLY_FULL_CARDS", "40"))
    except (TypeError, ValueError):
        value = 40
    return value if value > 0 else 10 ** 9


def _weekly_lede_html(item: Dict) -> str:
    """💡 导读：日报 AI 写的导读（周报复用）→ 周报逐篇 AI 解读 → focus_summary。"""
    lede = card_sections(item)["lede"]
    return f"<p class='weekly-lede'><strong>💡 导读：</strong>{_safe_text(lede)}</p>" if lede else ""


def _weekly_relation_html(item: Dict) -> str:
    """「🔗 与我们工作的关联与启发」：关联 + 启发，由已有字段组合（与日报、邮件同一套取法）。"""
    sec = card_sections(item)
    parts = []
    if sec["relation"]:
        parts.append(f"<p><strong>关联：</strong>{_safe_text(sec['relation'])}</p>")
    if sec["inspiration"]:
        parts.append(f"<p><strong>启发：</strong>{_safe_text(sec['inspiration'])}</p>")
    if not parts:
        return ""
    return (f"<div class='weekly-relation'><div class='weekly-relation-head'>🔗 与我们工作的关联与启发</div>"
            f"{''.join(parts)}</div>")


# 旧名保留给外部引用；内容已并入 _weekly_relation_html
_weekly_reason_html = _weekly_relation_html


def _weekly_abstract_html(item: Dict, anchor: str) -> Tuple[str, str, str]:
    """摘要三件套 → (摘录, 展开按钮, 完整摘要块)。

    中英文都渲染，并统一剥掉 arXiv 的 RSS 公告前缀 —— 实测 index.json 里
    3344 处英文摘要、144 处中译摘要以 "arXiv:xxxx Announce Type: new Abstract:"
    （及其中译"公告类型：新提交。"）开头，此前会被当成正文原样显示。
    """
    zh = strip_announce_prefix(item.get('abstract_zh_full') or item.get('abstract_zh') or '')
    en = strip_announce_prefix(item.get('abstract') or '')
    if not (zh or en):
        return "", "", ""
    teaser_src = zh or en
    teaser = teaser_src[:_ABSTRACT_TEASER_CHARS].rstrip()
    if len(teaser_src) > _ABSTRACT_TEASER_CHARS:
        teaser += "…"
    label = "📄 摘要（中文翻译）：" if zh else "📄 摘要："
    teaser_html = f"<p class='weekly-abstract-teaser'><strong>{label}</strong>{_safe_text(teaser)}</p>"
    blocks = []
    if zh:
        blocks.append("<div class='weekly-abstract-block'><div class='weekly-abstract-label'>中文摘要</div>"
                      f"<p>{_safe_multiline(zh)}</p></div>")
    if en:
        blocks.append("<div class='weekly-abstract-block'><div class='weekly-abstract-label'>English Abstract</div>"
                      f"<p class='weekly-abstract-en'>{_safe_multiline(en)}</p></div>")
    toggle = (f"<button class='toggle-abstract-btn' "
              f"onclick=\"toggleAbstract('{anchor}', this)\">📖 查看完整摘要</button>")
    full = (f"<div class='weekly-paper-abstract' id='{anchor}-abstract' style='display:none;'>"
            f"{''.join(blocks)}</div>")
    return teaser_html, toggle, full


def _weekly_titles(item: Dict) -> Tuple[str, str]:
    """(展示标题, 原题 HTML)。编辑式标题 headline_zh 优先，其次中文译名，最后英文原题。"""
    headline = card_sections(item)["headline"]
    zh = str(item.get('title_zh') or '').strip()
    en = str(item.get('title_en') or item.get('title') or '').strip()
    if not zh:
        # core_items 的 'title' 字段构造时已是"中文优先"，但可能等于英文
        cand = str(item.get('title') or '').strip()
        zh = cand if cand and cand.casefold() != en.casefold() else ""
    display = headline or zh or en or '未命名文献'
    sub = (f"<div class='weekly-paper-title-en'>原题：{_safe_text(en)}</div>"
           if en and display.casefold() != en.casefold() else "")
    return _safe_text(display), sub


def render_core_weekly_section(summary: Dict) -> str:
    import html as _html
    def _t(s: str) -> str:
        return _html.escape(str(s or ""), quote=True)
    def _u(url: str) -> str:
        url = (url or "").strip()
        if not url:
            return "#"
        if not (url.startswith("http://") or url.startswith("https://")):
            return "#"
        return _html.escape(url, quote=True)

    items = summary.get('core_items') or []
    if not items:
        return ""
    note = summary.get('core_weekly_note') or ""
    cards = []
    for i, it in enumerate(items, 1):
        link = (it.get('link') or '').strip() or '#'
        display_title, title_en_html = _weekly_titles(it)
        anchor = f"core-{i:02d}"
        teaser_html, toggle_html, abstract_html = _weekly_abstract_html(it, anchor)
        meta_html = _weekly_meta_chips(
            it, extra=["<span class='weekly-chip weekly-chip-core'>🎯 核心</span>"])
        cards.append(f"""
        <li class="weekly-core-card" id="{anchor}" data-bookmark-key="{_t(link)}">
          <div class="weekly-core-number">{i:02d}</div>
          <div class="weekly-core-body">
            <div class="weekly-core-title-zh">{display_title}</div>
            {title_en_html}
            <div class="weekly-core-meta">{meta_html}</div>
            {_weekly_relevance_html(it)}
            {_weekly_lede_html(it)}
            {teaser_html}
            {_weekly_relation_html(it)}
            <div class="weekly-core-actions">{toggle_html}<a href="{_u(link)}" target="_blank" rel="noopener noreferrer">阅读原文 ↗</a></div>
            {abstract_html}
          </div>
        </li>
        """)
    note_html = f"<p class='weekly-core-note'>{_t(note)}</p>" if note else ""
    return f"""
    <section id="core-focus" class="weekly-section weekly-core-section">
      <div class="weekly-section-head"><span class="weekly-section-index">🎯</span><h2 class="weekly-section-title">本周核心方向（ML × ferro / 凝聚态）</h2><span class="weekly-core-count">{len(items)} 篇</span></div>
      {note_html}
      <ol class="weekly-core-list">{''.join(cards)}</ol>
    </section>
    """


def render_focus_weekly_section(articles: List[Dict]) -> str:
    """「🎯 与你方向相关」周报区块：汇总当周 focus_score 命中的文章，按分数降序，
    卡片含 简单总结 / 与我们工作的关系 / 进一步工作建议 三行（空字段跳过）。
    无匹配文章（旧数据无 focus 字段）时返回空串，区块整体隐藏。"""
    import html as _html
    def _t(s: str) -> str:
        return _html.escape(str(s or ""), quote=True)
    def _u(url: str) -> str:
        url = (url or "").strip()
        if not url:
            return "#"
        if not (url.startswith("http://") or url.startswith("https://")):
            return "#"
        return _html.escape(url, quote=True)

    # 入选口径：老的 focus_score（五人团队画像分）命中，或 AI 明确给出的
    # me_score（本人画像分）过线。刻意不用 effective_me_score —— 它带规则兜底，
    # 几乎每条都会有个非零分，用它做入选会把整个区块撑爆。
    def _explicit_me(a) -> Optional[float]:
        raw = a.get('me_score')
        if isinstance(raw, bool) or raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    threshold = strong_min_score()
    items = [
        a for a in (articles or [])
        if isinstance(a, dict) and (a.get('focus_score') or (_explicit_me(a) or 0) >= threshold)
    ]
    if not items:
        return ""

    def _score(a) -> float:
        me = _explicit_me(a)
        try:
            fs = float(a.get('focus_score') or 0)
        except (TypeError, ValueError):
            fs = 0.0
        return max(fs, me or 0.0)

    items = sorted(items, key=_score, reverse=True)
    cards = []
    for i, it in enumerate(items, 1):
        link = (it.get('link') or '').strip() or '#'
        # 此前是 简单总结 / 与我们工作的关系 / 进一步工作建议 三段；现在与日报一致收成两段，
        # focus_summary → 「这项工作做了什么」，focus_relation → 「与我们的关系」
        deep = _weekly_relation_html(it)
        display_title, title_en_html = _weekly_titles(it)
        anchor = f"focus-{i:02d}"
        teaser_html, toggle_html, abstract_html = _weekly_abstract_html(it, anchor)
        # focus_score 是本区块的入选与排序依据，必须露出来，否则顺序看着没来由。
        # 标签用「画像分」而不是「相关度」：下面两条进度条已经叫 AI×科学交叉 /
        # 方向匹配，同名不同义会让人以为是同一个数。
        extra = []
        if it.get('focus_score'):
            extra.append(f"<span class='weekly-chip weekly-chip-focus'>🎯 画像分 {_t(it.get('focus_score'))}</span>")
        meta_html = _weekly_meta_chips(it, extra=extra)
        cards.append(f"""
        <li class="weekly-focus-card" id="{anchor}" data-bookmark-key="{_t(link)}">
          <div class="weekly-focus-number">{i:02d}</div>
          <div class="weekly-focus-body">
            <div class="weekly-focus-title"><a class="weekly-focus-link" href="{_u(link)}" target="_blank" rel="noopener noreferrer">{display_title}</a></div>
            {title_en_html}
            <div class="weekly-focus-meta">{meta_html}</div>
            {_weekly_relevance_html(it)}
            {_weekly_lede_html(it)}
            {teaser_html}
            {deep}
            <div class="weekly-core-actions">{toggle_html}<a href="{_u(link)}" target="_blank" rel="noopener noreferrer">阅读原文 ↗</a></div>
            {abstract_html}
          </div>
        </li>
        """)
    return f"""
    <section id="focus-interest" class="weekly-section weekly-focus-section">
      <div class="weekly-section-head"><span class="weekly-section-index">🎯</span><h2 class="weekly-section-title">与你方向相关</h2><span class="weekly-focus-count">{len(items)} 篇</span></div>
      <ol class="weekly-focus-list">{''.join(cards)}</ol>
    </section>
    """


class WeeklySummarizer:
    """周报生成器"""
    
    # 顶刊列表 - 精确匹配，避免误匹配
    TOP_JOURNALS = [
        # Nature 系列
        'Nature',
        'Nature Materials',
        'Nature Physics',
        'Nature Chemistry',
        'Nature Communications',
        'Nature Nanotechnology',
        'Nature Electronics',
        'Nature Energy',
        'Nat. Mater.',
        'Nat. Phys.',
        'Nat. Chem.',
        'Nat. Commun.',
        'Nat. Nanotechnol.',
        'Nat. Electron.',
        'Nat. Energy',
        # Science 系列（注意：只包含正刊，不包含 ScienceDirect）
        'Science',
        'Science Advances',
        'Sci. Adv.',
        # 其他顶刊
        'Physical Review Letters',
        'Phys. Rev. Lett.',
        'PRL',
        # PRX：此前漏在名单外，PRX 上的工作(语料里 68 篇)一篇都进不了周报。
        # 刻意不加裸词 'PRX' —— 比对是子串匹配，那会把 'PRX Energy'(语料里 5 篇)
        # 这类兄弟刊一并放进来，而这里只想加正刊。
        'Physical Review X',
        'Phys. Rev. X',
        'Advanced Materials',
        'Adv. Mater.'
        ,
        # arXiv（允许非常相关的预印本出现在周报）
        'arXiv'
    ]

    # RSS feed 标题常常带厂商前缀和栏目后缀，例如
    # 'Wiley: Advanced Materials: Table of Contents'、'AAAS: Science: Table of Contents'。
    # 直接拿原始 feed 标题去比对 TOP_JOURNALS 会把 Adv. Mater./Science Advances/Science
    # 整批漏掉（历史上整周 0 篇非预印本顶刊），因此比对前先归一化。
    JOURNAL_FEED_PREFIXES = ('Wiley:', 'AAAS:', 'APS:', 'ACS:', 'IOP:', 'RSC:')
    JOURNAL_FEED_SUFFIXES = (
        'Table of Contents', 'Current Issue', 'Latest Articles',
        'Accepted Articles', 'EarlyView',
    )

    @classmethod
    def _canonical_journal(cls, journal: str) -> str:
        """把 RSS feed 标题归一化成真正的期刊名（去掉厂商前缀与栏目后缀）。

        'Wiley: Advanced Materials: Table of Contents' -> 'Advanced Materials'
        'AAAS: Science: Table of Contents'             -> 'Science'
        归一化结果为空时原样返回，绝不把期刊名洗成空串。
        """
        raw = str(journal or '').strip()
        if not raw:
            return ''
        name = raw
        for prefix in cls.JOURNAL_FEED_PREFIXES:
            if name.lower().startswith(prefix.lower()):
                name = name[len(prefix):].strip()
                break
        # 少数 feed 会叠加两层栏目后缀，最多剥三次即可收敛
        for _ in range(3):
            stripped = name
            for suffix in cls.JOURNAL_FEED_SUFFIXES:
                if stripped.lower().endswith(suffix.lower()):
                    stripped = stripped[: -len(suffix)].strip().strip(':-–—').strip()
            if stripped == name:
                break
            name = stripped
        return name or raw

    # 磁性/铁电关键词
    FERRO_KEYWORDS = [
        'ferroelectric', 'ferromagnet', 'multiferroic', 'piezoelectric',
        'antiferroelectric', 'antiferromagnet', 'magnetoelectric',
        'polarization', 'magnetization', 'domain wall', 'skyrmion',
        'spin', 'magnetic', 'ferroic', 'perovskite',
        '铁电', '铁磁', '多铁', '压电', '反铁电', '反铁磁', '磁电',
        '极化', '磁化', '畴壁', '斯格明子', '自旋', '磁性', '铁性'
    ]
    
    # AI/机器学习关键词（使用更精确的匹配，避免误匹配神经科学内容）
    AI_KEYWORDS = [
        'machine learning', 'deep learning', 'neural network', 'artificial intelligence',
        'graph neural network', 'graph neural', 'transformer', 'gnn', 'mlip', 'ml potential', 
        'machine-learn', 'ai-driven', 'data-driven', 'convolutional neural', 'recurrent neural',
        'reinforcement learning', 'generative model', 'diffusion model', 
        'large language model', 'llm', 'transformer model', 'attention mechanism',
        '机器学习', '深度学习', '神经网络', '人工智能', '生成式', '卷积神经网络', '循环神经网络'
    ]

    # 本次运行中 AI 相关性判断失败的次数（网关抖动/限流时用于打醒目日志）
    _judge_failures = 0

    def __init__(self, api_key: str = None, provider: str = None, model: str = None):
        """初始化周报生成器"""
        api_key = (
            (api_key or "").strip()
            or (os.environ.get("AI_API_KEY") or "").strip()
            or (os.environ.get("KIMI_API_KEY") or "").strip()
            or (os.environ.get("GEMINI_API_KEY") or "").strip()
            or (DEFAULT_AI_CONFIG.get("api_key") if isinstance(DEFAULT_AI_CONFIG, dict) else "")  # type: ignore[arg-type]
        )
        provider = (
            (provider or "").strip()
            or (os.environ.get("AI_PROVIDER") or "").strip()
            or (DEFAULT_AI_CONFIG.get("provider") if isinstance(DEFAULT_AI_CONFIG, dict) else "gemini")  # type: ignore[arg-type]
            or "gemini"
        )
        model = (
            (model or "").strip()
            or (os.environ.get("AI_MODEL") or "").strip()
            or (DEFAULT_AI_CONFIG.get("model") if isinstance(DEFAULT_AI_CONFIG, dict) else "")  # type: ignore[arg-type]
        ) or None
        
        if api_key:
            # 套熔断：网关整体挂掉时，1300+ 次逐篇判定每次都要等完整重试，
            # 09-07/14/21 连续三周在 240 分钟上限被取消（见 ai_breaker 模块说明）。
            self.provider = with_breaker(build_provider(provider, api_key, model=model))
            self.provider_name = provider
        else:
            self.provider = None
            self.provider_name = None
            print("⚠️ 未配置AI API密钥，将使用基础模板")
        
        # 初始化摘要爬取器
        self.abstract_scraper = AbstractScraper()

        # AI 判断失败计数（每次生成周报前重置）
        self._judge_failures = 0
        self._judge_lock = threading.Lock()

    def _loose_matches_ferro_keywords(self, text: str) -> bool:
        """宽松的关键词匹配（第一步筛选，获取更多候选）"""
        text_lower = text.lower()
        
        # 宽松的关键词列表（包含更多可能相关的词）
        loose_keywords = [
            # 核心关键词
            'ferroelectric', 'ferromagnet', 'multiferroic', 'piezoelectric',
            'antiferroelectric', 'antiferromagnet', 'magnetoelectric',
            'domain wall', 'skyrmion', 'ferroic', 'perovskite', 'ferro',
            '铁电', '铁磁', '多铁', '压电', '反铁电', '反铁磁', '磁电',
            '畴壁', '斯格明子', '铁性',
            # 扩展关键词（更宽松）
            'polarization', 'magnetization', 'spin', 'magnetic', 'magnet',
            '极化', '磁化', '自旋', '磁性', '磁',
            # 相关物理概念
            'spintronic', 'topological', 'hall effect',
            '自旋电子', '拓扑', '霍尔效应',
            # 'quantum'/'量子' 曾是裸词，实测四周语料里有 941 篇**只**靠它过这一层，
            # 其中 298 篇是量子计算/量子信息（QRAM 路由器、量子线路、量子引力…），
            # 与本仓库的凝聚态方向无关，却要各花一次 AI 判定。改成只认凝聚态语义的复合词。
            'quantum material', 'quantum hall', 'quantum spin', 'quantum critical',
            'quantum phase transition', 'quantum geometry', 'quantum metric',
            'quantum dot', 'quantum well', 'quantum confinement', 'quantum transport',
            'quantum oscillation', 'quantum fluctuation', 'quantum anomalous',
            'quantum ferroelectric', 'quantum paraelectric', 'quantum magnet',
            'quantum monte carlo', 'quantum many-body', 'quantum matter',
            '量子材料', '量子霍尔', '量子自旋', '量子临界', '量子相变', '量子几何',
            '量子点', '量子阱', '量子输运', '量子涨落', '量子铁电', '量子多体',
            # exciton 本来就不在这张表里，此前全靠裸 quantum 兜住；收紧后要显式补上，
            # 否则激子类凝聚态工作会被这次改动误伤。
            'exciton', '激子',
            # 材料相关
            '2d material', 'van der waals', 'heterostructure',
            '二维材料', '范德华', '异质结'
        ]
        
        # 简单匹配：只要包含关键词就认为可能相关
        for keyword in loose_keywords:
            if keyword.lower() in text_lower:
                return True
        
        return False
    
    def _matches_ferro_keywords(self, text: str) -> bool:
        """⚠️ 实际是宽松匹配（直接转发 _loose_matches_ferro_keywords）- 保留用于其他场景。

        仅可用于第一步召回，不要拿它当最终分类器：宽松词表里有 topological/spin/magnet
        等通用词，用来分类会把几乎所有凝聚态文章判成「相关」。
        （'quantum' 已于 2026-09-02 从裸词收紧为凝聚态复合词，见词表内注释。）
        """
        return self._loose_matches_ferro_keywords(text)

    def _loose_matches_ai_keywords(self, text: str) -> bool:
        """宽松的AI关键词匹配（第一步筛选，获取更多候选）"""
        text_lower = text.lower()
        
        # 宽松的关键词列表（包含更多可能相关的词）
        loose_keywords = [
            # 核心关键词
            'learning', 'artificial intelligence',
            'network', 'neural', 'transformer', 'gnn',
            'mlip', 'ml potential', 'machine-learn', 'ai-driven', 'data-driven',
            'convolutional neural', 'recurrent neural', 'reinforcement learning',
            'generative model', 'diffusion model', 'large language model', 'llm',
            'transformer model', 'attention mechanism',
            '机器学习', '深度学习', '神经网络', '人工智能', '生成式',
            '卷积神经网络', '循环神经网络',
            # 扩展关键词（更宽松）
            'neural network', 'neural', 'network', 'learning', 'model',
            'algorithm', 'prediction', 'classification', 'optimization',
            '神经网络', '学习', '模型', '算法', '预测', '分类', '优化',
                # AI在科学中的应用
            # 去掉 'quantum'：它根本不是 AI 词，放在这张表里等于任何带 quantum 的
            # 论文都算"可能与 AI 相关"。计算类召回由 dft/molecular 承担。
            'ml potential', 'mlip', 'dft', 'molecular',
            '材料发现', '性质预测', '分子设计'
        ]
        
        # 简单匹配：只要包含关键词就认为可能相关
        for keyword in loose_keywords:
            if keyword.lower() in text_lower:
                return True
        
        return False
    
    def _matches_ai_keywords(self, text: str) -> bool:
        """⚠️ 实际是宽松匹配（直接转发 _loose_matches_ai_keywords）- 保留用于其他场景。

        仅可用于第一步召回，不要拿它当最终分类器：宽松词表里有 model/network/learning/
        algorithm 等通用词，用来分类会把几乎所有文章判成「AI 相关」。
        （'quantum' 已于 2026-09-02 移出本表——它根本不是 AI 词。）
        """
        return self._loose_matches_ai_keywords(text)

    def _note_judge_failure(self):
        """AI 判断失败计数。判断现在跑在 ThreadPoolExecutor 里，+= 不是原子操作，必须加锁。"""
        lock = getattr(self, "_judge_lock", None)
        if lock is None:
            self._judge_failures += 1
            return
        with lock:
            self._judge_failures += 1

    def _strict_matches_ai_keywords(self, text: str) -> bool:
        """严格AI关键词匹配（AI_KEYWORDS 词表），AI 判断不可用时的降级兜底。"""
        text_lower = (text or '').lower()
        return any(keyword.lower() in text_lower for keyword in self.AI_KEYWORDS)
    
    def _ai_judge_ai_relevance(self, text: str) -> bool:
        """使用AI判断文本是否与AI/机器学习相关（用于边缘情况）"""
        if not self.provider:
            return False
        
        try:
            prompt = f"""请判断以下文献摘要是否与AI/机器学习、材料科学中的AI应用、AI驱动的物理/化学研究相关。

判断标准：
1. 明确使用机器学习、深度学习、神经网络等方法
2. AI在材料科学、物理、化学中的应用（如MLIP、材料发现、性质预测）
3. 数据驱动的科学研究方法
4. 排除：纯神经科学、生物学中的神经网络（除非明确是AI方法）

摘要：
{text[:1000]}

请只回答"是"或"否"，不要其他内容："""
            
            response = self.provider.call_api(prompt)
            return '是' in response or 'yes' in response.lower()
        except Exception as e:
            # 不能把「调用失败」当成「判定为否」：网关抖动时会把整周的 AI 文献静默清空。
            # 降级到严格关键词词表——真正写了 machine learning / 神经网络 的文章一定保留，
            # 只有仅靠宽松词命中的边缘候选才落选，且失败必定打日志。
            self._note_judge_failure()
            fallback = self._strict_matches_ai_keywords(text)
            print(f"    ⚠️ AI判断失败(AI相关性): {e}，降级为严格关键词判断 → {'保留' if fallback else '排除'}")
            return fallback
    
    def _ai_judge_ferro_relevance(self, text: str) -> bool:
        """使用AI判断文本是否与铁性材料相关（用于排除明显不相关的）"""
        if not self.provider:
            return True  # 如果没有AI，默认保留（宽松策略）
        
        try:
            prompt = f"""请判断以下文献是否与铁性材料（铁电、铁磁、多铁、压电等）相关。

判断标准（必须满足至少一条）：
1. 研究铁电、铁磁、多铁、压电材料及其性质
2. 研究极化、磁化、畴壁、斯格明子等铁性物理现象
3. 研究磁电耦合、自旋电子学、拓扑磁性
4. 研究铁性材料的应用（如存储、传感器等）

排除标准（如果符合以下情况，则不是铁性相关）：
- 纯磁性应用（如MRI、磁共振成像）但不涉及材料研究
- 生物磁性（如生物体内的磁性）但不涉及材料研究
- 仅提到"磁"但指的是磁场、磁力等，不涉及铁性材料
- 仅提到"电"但指的是电子、电路等，不涉及铁性材料

文献内容：
{text[:1500]}

请只回答"是"或"否"，不要其他内容："""
            
            response = self.provider.call_api(prompt)
            result = '是' in response or 'yes' in response.lower()
            if not result:
                print(f"    🤖 AI判断：不相关（铁性）")
            return result
        except Exception as e:
            self._note_judge_failure()
            print(f"    ⚠️ AI判断失败(铁性): {e}，默认保留")
            return True  # 如果AI判断失败，默认保留（宽松策略）
    
    def _weekly_max_keep(self) -> int:
        try:
            return max(1, int(os.environ.get("WEEKLY_MAX_KEEP", "36")))
        except (TypeError, ValueError):
            return 36

    def _weekly_analysis_batch(self, articles: List[Dict]):
        """选取本轮需要新分析的论文，复用已有结果并限制新增 API 调用数。"""
        reused = [article for article in articles if article.get('ai_analysis')]
        pending = [article for article in articles if not article.get('ai_analysis')]
        try:
            budget = max(0, int(os.environ.get("AI_WEEKLY_ANALYSIS_MAX", "8")))
        except (TypeError, ValueError):
            budget = 8
        selected = pending[:budget]
        return selected, len(pending) - len(selected), len(reused)

    def _analyze_single_article(self, article: Dict) -> str:
        """为单篇文章生成AI简要分析"""
        if not self.provider:
            return ""
        
        try:
            title = article.get('title_zh') or article.get('title', '')
            abstract = article.get('abstract_zh') or article.get('abstract', '')
            journal = article.get('journal', '')
            
            if not abstract:
                return ""
            
            prompt = _build_analyze_prompt(title, journal, abstract)
            
            response = self.provider.call_api(prompt)
            # 清理响应，移除可能的引号、JSON格式或格式
            analysis = response.strip()
            # 移除JSON格式
            if analysis.startswith('{'):
                try:
                    data = json.loads(analysis)
                    # 尝试提取analysis字段
                    if 'analysis' in data:
                        analysis = data['analysis']
                    elif 'summary' in data:
                        analysis = data['summary']
                    else:
                        # 如果无法解析，使用原始响应
                        analysis = response.strip()
                except Exception:
                    analysis = response.strip()
            # 移除引号
            analysis = analysis.strip('"').strip("'").strip()
            # 移除可能的markdown格式
            if analysis.startswith('```'):
                lines = analysis.split('\n')
                analysis = '\n'.join([l for l in lines if not l.startswith('```')])
            return analysis[:130]  # 限制长度(≤100字留余量)
            
        except Exception as e:
            print(f"⚠️ 文章分析失败: {e}")
            return ""
    
    def filter_articles(self, articles: List[Dict], start_date: str, end_date: str, category: str = 'all') -> List[Dict]:
        """
        筛选符合条件的文献
        
        Args:
            articles: 文献列表
            start_date: 开始日期
            end_date: 结束日期
            category: 'all' | 'ferro' | 'ai' - 筛选类别
        """
        filtered = []
        pending = []   # [article, text, is_ferro_candidate, is_ai_candidate, is_top_journal]
        
        # 排除关键词（这些不是真正的期刊）
        # 注意：'table of contents'/'toc' 已移除——它们只是 feed 标题的栏目后缀，
        # 会把 'Wiley: Advanced Materials: Table of Contents' 这类真顶刊整批误杀；
        # 栏目后缀改由 _canonical_journal 剥离，顶刊列表仍然是唯一的准入闸门。
        EXCLUDE_KEYWORDS = [
            'sciencedirect', 'springer',
            'editor', 'suggestion', 'news', 'highlight'
        ]

        skipped_journal = 0

        for article in articles:
            # 检查日期范围
            pub_date = article.get('pub_date', '')
            if not (start_date <= pub_date <= end_date):
                continue
            
            # 检查期刊 - 精确匹配，避免误匹配
            journal = article.get('journal', '')
            if not journal:
                continue
            
            journal_lower = journal.lower()

            # 排除非期刊内容（对原始 feed 标题判断，保证 ScienceDirect 等仍被拦住）
            if any(exclude in journal_lower for exclude in EXCLUDE_KEYWORDS):
                skipped_journal += 1
                continue

            # 归一化后再比对顶刊列表（去掉 'Wiley: '、': Table of Contents' 等 feed 修饰）
            journal_clean = self._canonical_journal(journal)
            journal_clean_lower = journal_clean.lower()

            # 精确匹配顶刊列表
            is_top_journal = False
            for top_journal in self.TOP_JOURNALS:
                top_lower = top_journal.lower()

                # 精确匹配
                if journal_clean == top_journal:
                    is_top_journal = True
                    break

                # 包含匹配（但要小心处理）
                if top_lower in journal_clean_lower:
                    # 特殊处理 Science：必须是 "Science" 或 "Science Advances"，不能是 "ScienceDirect"
                    if top_lower == 'science':
                        if journal_clean_lower == 'science' or journal_clean_lower.startswith('science advances') or journal_clean_lower.startswith('sci. adv'):
                            is_top_journal = True
                            break
                        else:
                            continue
                    else:
                        is_top_journal = True
                        break

            # 两级门槛（2026-09-02 用户决定）：
            #   顶刊    —— 「相关即可」，沿用下面原有的宽松关键词 + AI 二元判定；
            #   非顶刊  —— 必须「与 Hongyu Yu 强相关」，即交叉强度与个人画像分双双过线。
            # 非顶刊不在这里丢弃：强相关判定需要先给它们打分（见循环之后那段），
            # 在这里 continue 掉就等于永远拿不到分。

            # 第一步：宽松的关键词筛选（获取更多候选）
            text = ' '.join([
                article.get('title', ''),
                article.get('title_zh', ''),
                article.get('abstract', ''),
                article.get('abstract_zh', '')
            ])
            
            # 宽松匹配
            is_ferro_candidate = False
            is_ai_candidate = False
            
            if category == 'ferro':
                is_ferro_candidate = self._loose_matches_ferro_keywords(text)
            elif category == 'ai':
                is_ai_candidate = self._loose_matches_ai_keywords(text)
            else:  # 'all'
                is_ferro_candidate = self._loose_matches_ferro_keywords(text)
                is_ai_candidate = self._loose_matches_ai_keywords(text)
            
            # 如果宽松匹配失败，直接跳过
            if not (is_ferro_candidate or is_ai_candidate):
                continue
            
            # 第二步的 AI 判断挪到循环外并发执行（见下），这里只登记候选
            pending.append([article, text, is_ferro_candidate, is_ai_candidate, bool(is_top_journal)])

        pending.sort(key=lambda row: report_sort_key(row[0]))
        try:
            candidate_max = max(1, int(os.environ.get("WEEKLY_CANDIDATE_MAX", "24")))
        except (TypeError, ValueError):
            candidate_max = 24
        if len(pending) > candidate_max:
            print(f"    ⏭️ [{category}] 候选按研究优先级保留 {candidate_max}/{len(pending)} 篇")
            pending = pending[:candidate_max]

        # 非顶刊的强相关闸门。放在这里而不是上面的循环里，是因为判定要用
        # cross_score / me_score，而这两个分要先花 AI 调用算出来。
        # 只给非顶刊候选打分（顶刊本来就放行，不必为它花钱）：实测 2026-08-24~08-30
        # 那一周非顶刊候选 300 篇，batch 8 ≈ 38 次调用，相对周报本身 ~1300 次判定可忽略。
        nontop_rows = [row for row in pending if not row[4]]
        if nontop_rows and not _primary_profile()[1]:
            # 没有个人画像 → me 分恒为 0 → 非顶刊一篇都进不来（等于回到"只收顶刊"）。
            # 这是安全的失败方向，但必须让人看见，不能静默少掉半份周报。
            print(f"    ⚠️ [{category}] data/focus_interests.json 缺 primary 画像，"
                  f"{len(nontop_rows)} 篇非顶刊候选一律不放行（回到只收顶刊的老行为）")
        if nontop_rows:
            try:
                budget = max(0, int(os.environ.get("AI_CROSS_WEEKLY_MAX", "12")))
            except (TypeError, ValueError):
                budget = 12
            if self.provider is not None and budget > 0:
                try:
                    scored = enrich_cross_relevance(
                        [row[0] for row in nontop_rows], provider=self.provider, max_items=budget
                    )
                    print(f"    🤖 [{category}] 非顶刊强相关打分 {scored}/{len(nontop_rows)} 篇")
                except Exception as exc:
                    # fail-soft：打分挂了就退回规则兜底（更严，不会放水）
                    print(f"    ⚠️ [{category}] 非顶刊打分失败，退回规则判定: {exc}")
            kept_rows, dropped_nontop = [], 0
            for row in pending:
                if row[4] or is_strongly_relevant(row[0]):
                    kept_rows.append(row)
                else:
                    dropped_nontop += 1
            if dropped_nontop:
                print(f"    ⏭️ [{category}] 非顶刊未达强相关门槛，过滤 {dropped_nontop} 篇")
                skipped_journal += dropped_nontop
            pending = kept_rows

        # 第二步：使用AI排除明显不相关的文章
        # 注意：只在有足够文本内容时才使用AI判断（避免对标题等短文本误判）
        # 并发执行：这里每篇文章一次往返，实测单周 1315 次串行调用 ≈ 110 分钟纯等待，
        # 是 weekly workflow 逼近 240 分钟 timeout 的主因（曾被取消过）。
        # 用与 _analyze_single_article 相同的 3 线程池，行为完全不变，只是不再串行。
        jobs = []
        skipped_obvious = 0
        for row in pending:
            article, text, is_ferro_candidate, is_ai_candidate, _is_top = row
            if not (self.provider and len(text.strip()) > 100):
                continue
            if is_ferro_candidate and category in ['ferro', 'all']:
                jobs.append((row, 2, self._ai_judge_ferro_relevance, text))
            if is_ai_candidate and category in ['ai', 'all']:
                # 标题里明写着 machine learning / neural network / equivariant 之类
                # （rule_cross_tier == 0）的论文，再花一次往返问"这是不是 AI 相关"
                # 是纯浪费——答案不可能是否。单周 1315 次判定串行约 110 分钟，
                # 是 weekly 逼近 240 分钟 timeout 的主因。
                if rule_cross_tier(article) == 0:
                    skipped_obvious += 1
                    continue
                jobs.append((row, 3, self._ai_judge_ai_relevance, text))
        if skipped_obvious:
            print(f"    ⏭️ [{category}] {skipped_obvious} 篇标题级 AI×科学交叉，跳过 AI 判定")
        try:
            judge_budget = max(0, int(os.environ.get("AI_WEEKLY_RELEVANCE_MAX", "8")))
        except (TypeError, ValueError):
            judge_budget = 8
        if len(jobs) > judge_budget:
            skipped_by_budget = len(jobs) - judge_budget
            jobs.sort(key=lambda job: cross_sort_key(job[0][0]))
            jobs = jobs[:judge_budget]
            print(f"    ⏭️ [{category}] 相关性判断预算 {judge_budget} 次，"
                  f"{skipped_by_budget} 篇保留关键词判定，不调用 AI")
        if jobs:
            print(f"    🤖 [{category}] AI 相关性判断 {len(jobs)} 次（3 线程并发）")
            with ThreadPoolExecutor(max_workers=3) as executor:
                futures = {executor.submit(fn, txt): (row, slot) for row, slot, fn, txt in jobs}
                for fut in as_completed(futures):
                    row, slot = futures[fut]
                    try:
                        keep = fut.result()
                    except Exception as e:
                        # 与 _ai_judge_* 内部同样的原则：判断失败绝不等于「判为否」
                        self._note_judge_failure()
                        print(f"    ⚠️ AI判断线程异常: {e}，保留该文献")
                        keep = True
                    if not keep:
                        row[slot] = False

        # 根据最终判断结果添加文章。
        # category == 'all' 此前是 ferro OR ai：任何一侧命中就收，于是纯物理（笼目
        # 超导、电荷密度波）与纯 AI 论文都能靠单侧进周报。改为交叉优先：交叉论文排在
        # 前面，单侧命中的仍然保留（不丢内容），由 cross_sort_key 排到后面。
        cross_hits, single_side = [], []
        for article, text, is_ferro_candidate, is_ai_candidate, _is_top in pending:
            if category == 'ferro' and not is_ferro_candidate:
                continue
            if category == 'ai' and not is_ai_candidate:
                continue
            if category == 'all' and not (is_ferro_candidate or is_ai_candidate):
                continue
            (cross_hits if is_cross_item(article) else single_side).append(article)
        cross_hits.sort(key=cross_sort_key)
        single_side.sort(key=cross_sort_key)
        filtered = cross_hits + single_side
        if cross_hits or single_side:
            print(f"    🤖 [{category}] AI×科学交叉 {len(cross_hits)} 篇，单侧命中 {len(single_side)} 篇")

        if skipped_journal:
            print(f"    ⏭️ [{category}] 期刊闸门过滤 {skipped_journal} 篇（非期刊来源或不在顶刊列表）")

        return filtered
    
    @staticmethod
    def _article_key(article: Dict) -> str:
        """文章唯一键：id > link > title，用于跨列表比对（与合并去重口径一致）。"""
        if not isinstance(article, dict):
            return ''
        return str(article.get('id') or article.get('link') or article.get('title') or '')

    def _collect_focus_articles(self, articles: List[Dict], start_date: str, end_date: str) -> List[Dict]:
        """收集当周 focus_score 命中的文章，按相关度降序。

        🎯 与你方向相关 是个性化区块，日报（generate_daily_pages）不做任何期刊闸门，
        周报如果沿用顶刊白名单，PRB / npj / MLST 上被 focus_filter 标记的论文
        会在周报里凭空消失（实测 58 篇里丢 19 篇）。这里直接从原始文献池按周窗口取，
        不经过 filter_articles 的期刊/关键词闸门。
        """
        picked: List[Dict] = []
        seen = set()
        for article in articles or []:
            if not isinstance(article, dict) or not article.get('focus_score'):
                continue
            pub_date = article.get('pub_date') or ''
            if not (start_date <= pub_date <= end_date):
                continue
            key = self._article_key(article)
            if key:
                if key in seen:
                    continue
                seen.add(key)
            picked.append(article)

        picked.sort(key=report_sort_key)
        try:
            focus_max = max(0, int(os.environ.get("WEEKLY_FOCUS_MAX", "12")))
        except (TypeError, ValueError):
            focus_max = 12
        return picked[:focus_max]

    def _split_by_category(self, all_articles: List[Dict], ferro_articles: List[Dict],
                           ai_articles: List[Dict]) -> tuple:
        """按 ferro/ai 命中集合把文章分成 (ferro_only, ai_only, both)，并写回 is_ferro/is_ai。

        以对象身份 + id/link/title 键双重比对；两边字段都为空时不再互相误命中。
        """
        ferro_ids = {id(a) for a in ferro_articles or []}
        ai_ids = {id(a) for a in ai_articles or []}
        ferro_keys = {self._article_key(a) for a in ferro_articles or []} - {''}
        ai_keys = {self._article_key(a) for a in ai_articles or []} - {''}

        ferro_only: List[Dict] = []
        ai_only: List[Dict] = []
        both: List[Dict] = []
        for article in all_articles or []:
            key = self._article_key(article)
            is_ferro = id(article) in ferro_ids or (bool(key) and key in ferro_keys)
            is_ai = id(article) in ai_ids or (bool(key) and key in ai_keys)
            article['is_ferro'] = is_ferro
            article['is_ai'] = is_ai
            if is_ferro and is_ai:
                both.append(article)
            elif is_ferro:
                ferro_only.append(article)
            elif is_ai:
                ai_only.append(article)
        return ferro_only, ai_only, both

    def generate_weekly_summary(self, articles: List[Dict], week_start: str) -> Dict:
        """生成周报"""
        # 计算周结束日期
        start_date = datetime.strptime(week_start, '%Y-%m-%d')
        end_date = start_date + timedelta(days=6)
        week_end = end_date.strftime('%Y-%m-%d')

        self._judge_failures = 0

        # 分别筛选铁性和AI文献
        ferro_articles = self.filter_articles(articles, week_start, week_end, 'ferro')
        ai_articles = self.filter_articles(articles, week_start, week_end, 'ai')

        # 🎯 focus 命中的文章不受顶刊闸门约束（与日报口径一致），单独收集
        focus_articles = self._collect_focus_articles(articles, week_start, week_end)

        if self._judge_failures:
            print(f"⚠️ 本周共有 {self._judge_failures} 次AI相关性判断失败（已降级为关键词判断），分类结果可能不完整")

        # 合并去重，并识别交叉研究
        all_articles = []
        seen_ids = set()
        ferro_set = set()
        ai_set = set()
        
        # 先建立集合以便快速查找
        for article in ferro_articles:
            article_id = article.get('id') or article.get('link', '')
            ferro_set.add(article_id)
        
        for article in ai_articles:
            article_id = article.get('id') or article.get('link', '')
            ai_set.add(article_id)
        
        # 合并所有文章
        for article in ferro_articles + ai_articles:
            article_id = article.get('id') or article.get('link', '')
            if article_id not in seen_ids:
                all_articles.append(article)
                seen_ids.add(article_id)

        all_articles.sort(key=report_sort_key)
        weekly_max = self._weekly_max_keep()
        if len(all_articles) > weekly_max:
            print(f"🎯 周报按研究优先级保留 {weekly_max}/{len(all_articles)} 篇")
            all_articles = all_articles[:weekly_max]
            selected_ids = {id(article) for article in all_articles}
            ferro_articles = [article for article in ferro_articles if id(article) in selected_ids]
            ai_articles = [article for article in ai_articles if id(article) in selected_ids]

        if not all_articles:
            empty = self._empty_summary(week_start, week_end)
            empty['focus_articles'] = focus_articles
            return empty

        n_reused = _merge_daily_fields(all_articles + focus_articles, week_start, week_end)
        if n_reused:
            print(f"♻️ 复用日报 AI 字段（编辑式标题/导读/关联与启发）: {n_reused} 篇")

        # 增强摘要：为所有文章爬取完整摘要并翻译（并行处理）
        print(f"\n📄 正在增强 {len(all_articles)} 篇文章的摘要...")
        
        def enhance_single_article(article_data):
            """增强单篇文章的摘要"""
            i, article = article_data
            link = article.get('link', '')
            current_abstract = article.get('abstract', '')
            enhanced = False
            # 中文标题同样要保证：fetch 阶段 AI 翻译失败时 title_zh 为空，周报卡片整块变英文。
            # translate_text 在 AI 不可用时自动降级机翻（见 translator 模块说明）。
            if needs_title_zh(article) and (article.get('title') or '').strip():
                try:
                    article['title_zh'] = translate_text(article['title'])
                except Exception:
                    pass
            
            # 检查是否需要爬取摘要
            if not self.abstract_scraper.is_abstract_valid(current_abstract) and link:
                new_abstract, status = self.abstract_scraper.scrape_abstract(link)
                if new_abstract:
                    article['abstract'] = new_abstract
                    # 翻译摘要
                    try:
                        article['abstract_zh'] = translate_text(new_abstract)
                    except Exception as e:
                        article['abstract_zh'] = ""
                    enhanced = True
                    return (i, True, len(new_abstract), None)
                # 抓不到完整摘要时，手上这段（Nature 系 RSS 的简介）照样要有中文：
                # 此前直接 return，这些论文在周报上永远只有英文。
                if current_abstract and needs_abstract_zh(article):
                    try:
                        article['abstract_zh'] = translate_text(current_abstract)
                    except Exception:
                        article['abstract_zh'] = ""
                return (i, False, 0, status)
            elif current_abstract and needs_abstract_zh(article):
                # 如果有摘要但没有翻译，进行翻译
                try:
                    article['abstract_zh'] = translate_text(current_abstract)
                except Exception as e:
                    article['abstract_zh'] = ""
            return (i, False, 0, None)
        
        # 并行处理摘要增强（最多5个线程）
        enhanced_count = 0
        # 「与你方向相关」区块用的是 _collect_focus_articles 直接从原始列表挑出的对象，
        # 与 filter_articles 产出的副本不是同一批 dict —— 不一起补中文的话，AI 不可用的周
        # 这个区块（恰恰是最相关的那几十篇）全是英文摘要。
        seen_obj = {id(a) for a in all_articles}
        enhance_targets = all_articles + [a for a in focus_articles if id(a) not in seen_obj]
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = {executor.submit(enhance_single_article, (i+1, article)): article
                      for i, article in enumerate(enhance_targets)}
            
            for future in as_completed(futures):
                try:
                    i, enhanced, length, status = future.result()
                    if enhanced:
                        enhanced_count += 1
                        print(f"  [{i}/{len(enhance_targets)}] ✅ 成功获取摘要 ({length} 字符)")
                    elif status:
                        print(f"  [{i}/{len(enhance_targets)}] ⚠️ 无法获取摘要: {status}")
                except Exception as e:
                    print(f"  ⚠️ 处理失败: {e}")
        
        if enhanced_count > 0:
            print(f"📊 共增强 {enhanced_count} 篇文章的摘要")
        
        # 并行处理AI分析（如果启用）。已有分析直接复用，新增调用受订阅预算约束。
        skip_ai = os.environ.get('SKIP_AI_ANALYSIS', '').lower() == '1'
        if self.provider and not skip_ai:
            analysis_targets, skipped_analysis, reused_count = self._weekly_analysis_batch(all_articles)
            print(f"\n🤖 周报共 {len(all_articles)} 篇：复用已有分析 {reused_count} 篇，"
                  f"本轮最多新分析 {len(analysis_targets)} 篇...")
            if skipped_analysis:
                print(f"⏭️ 逐篇分析预算已满，{skipped_analysis} 篇保留摘要，不调用 AI")

            def analyze_article(article_data):
                """分析单篇文章"""
                idx, article = article_data
                try:
                    analysis = self._analyze_single_article(article)
                    if analysis:
                        article['ai_analysis'] = analysis
                        return (idx, True, None)
                    return (idx, False, "无分析结果")
                except Exception as e:
                    return (idx, False, str(e))

            # 并行处理（最多3个线程，避免API限流）
            analyzed_count = reused_count
            with ThreadPoolExecutor(max_workers=3) as executor:
                futures = {executor.submit(analyze_article, (i+1, article)): article
                           for i, article in enumerate(analysis_targets)}

                for future in as_completed(futures):
                    try:
                        idx, success, error = future.result()
                        if success:
                            analyzed_count += 1
                            if analyzed_count % 5 == 0:
                                print(f"  ✅ 已分析 {analyzed_count}/{reused_count + len(analysis_targets)} 篇")
                        elif error:
                            print(f"  [{idx}] ⚠️ 分析失败: {error}")
                    except Exception as e:
                        print(f"  ⚠️ 处理失败: {e}")

            print(f"📊 共完成 {analyzed_count} 篇文章的AI分析")
        
        # 按期刊分组
        by_journal = {}
        for article in all_articles:
            journal = article.get('journal', '其他')
            if journal not in by_journal:
                by_journal[journal] = []
            by_journal[journal].append(article)
        
        # 使用AI生成总结（如果可用）
        summary = None
        if self.provider:
            try:
                summary = self._generate_ai_summary(all_articles, ferro_articles, ai_articles,
                                                   week_start, week_end, by_journal)
            except Exception as e:
                print(f"❌ AI生成失败: {e}")
        if summary is None:
            summary = self._fallback_summary(all_articles, ferro_articles, ai_articles,
                                             week_start, week_end, by_journal)

        # focus 区块用未过闸门的当周命中列表渲染（见 _collect_focus_articles）
        summary['focus_articles'] = focus_articles
        if focus_articles:
            print(f"🎯 与你方向相关：{len(focus_articles)} 篇（不受顶刊闸门约束）")
        return summary
    
    def _generate_ai_summary(self, all_articles: List[Dict], ferro_articles: List[Dict],
                            ai_articles: List[Dict], week_start: str, week_end: str,
                            by_journal: Dict) -> Dict:
        """使用AI生成周报 — index-based，不在 prompt 里传 URL 防止被改写。"""

        # 构建 index→article 映射；prompt 仅输入序号 / 期刊 / 标题 / 摘要，不输 URL。
        articles_text = []
        prompt_articles = all_articles[:24]
        for i, article in enumerate(prompt_articles, 1):
            title = article.get('title_zh') or article.get('title', '')
            journal = article.get('journal', '')
            abstract = (article.get('abstract_zh') or article.get('abstract', ''))[:300]

            tags = []
            if article in ferro_articles:
                tags.append('铁电/磁性')
            if article in ai_articles:
                tags.append('AI/ML')
            tag_str = f"[{'/'.join(tags)}]" if tags else "[其他]"

            articles_text.append(
                f"[{i}] {tag_str}【{journal}】{title}\n    摘要: {abstract}"
            )

        articles_str = '\n'.join(articles_text)

        prompt = (
            f"你是一位资深凝聚态物理/材料科学研究员。下面是 {week_start} 至 {week_end} 这一周"
            f"重点文献。以下给出按研究优先级选出的 {len(prompt_articles)}/{len(all_articles)} 篇。"
            f"本周其中磁性/铁电 {len(ferro_articles)} 篇、AI/ML {len(ai_articles)} 篇。"
            "优先总结 AI 原子势、AI 电子结构，其次是其他 AI for Physics/Materials/Chemistry 与磁性凝聚态。\n\n"
            f"【文献列表】(格式: [序号] [类型]【期刊】标题 / 摘要)\n{articles_str}\n\n"
            # ⚠️ 只索要页面真正会渲染的三段（overview / trends / outlook）。
            # 历史上还要过 article_summaries（每篇一句，实测一周 366 条）、highlights、
            # by_topic，程序解析完整整齐齐地丢掉——没有任何渲染路径读它们，
            # 却挤占 AI_MAX_TOKENS，把排在 JSON 末尾、真正上页面的 trends/outlook 截断。
            "【写作硬性要求】\n"
            "1. 全部中文。禁止 '本研究/具有重要意义/取得进展/为…提供新思路/重要科学意义' 等套话；"
            "必须写出具体材料体系（如 BaTiO3、BiFeO3、CrI3、MoTe2）、方法（DFT、GGA+U、MLIP、中子衍射等）、"
            "或关键数值/结论。若原文没有，可留空，不得编造。\n"
            "2. 不要在输出中填任何 URL。\n"
            "3. 长度约束：overview 3-4 句；trends 4-5 句；outlook 2-3 句。\n"
            "4. 三段都必须写满，不得省略 outlook。\n\n"
            "【输出格式】只输出 JSON，不要 markdown 标记：\n"
            "{\n"
            '  "overview": "...",\n'
            '  "trends": "...",\n'
            '  "outlook": "..."\n'
            "}\n"
        )

        response = self.provider.call_api(prompt)

        try:
            from ai_summarizer import AISummarizer as _AS
            data = _AS._load_json_lenient(response, context="weekly summary")
        except Exception:
            # Fallback: find outermost JSON object span
            import re
            m = re.search(r'\{[\s\S]*\}', response)
            if not m:
                raise ValueError("无法解析周报 JSON")
            data = json.loads(m.group())
        if not isinstance(data, dict):
            raise ValueError("周报 JSON 根不是对象")

        def _clamp(t: str, n: int) -> str:
            t = (t or "").strip()
            return t if len(t) <= n else t[: n - 1].rstrip() + "…"

        # 给每篇文章添加类型标记，并计算统计
        ferro_only, ai_only, both = self._split_by_category(all_articles, ferro_articles, ai_articles)

        # ---- Core-focus: ML × ferro/凝聚态 ----
        try:
            from config import CORE_FOCUS_CONFIG
        except Exception:
            CORE_FOCUS_CONFIG = {"enabled": True, "weekly_max_items": 6, "min_score": 0.60}

        core_items_enriched: List[Dict] = []
        weekly_note = ""
        if CORE_FOCUS_CONFIG.get("enabled", True):
            from focus_core import is_core_focus as _icf, core_score as _cs
            min_s = float(CORE_FOCUS_CONFIG.get("min_score", 0.60))
            core_items_raw = [a for a in all_articles if _icf(a) and _cs(a) >= min_s]
            core_items_raw.sort(key=lambda x: -_cs(x))
            core_items_raw = core_items_raw[: int(CORE_FOCUS_CONFIG.get("weekly_max_items", 6))]

            core_deep: Dict[str, Dict[str, str]] = {}
            if core_items_raw:
                weekly_note, core_deep = self._generate_core_weekly(core_items_raw, week_start, week_end)

            for a in core_items_raw:
                link = a.get("link") or ""
                info = core_deep.get(link, {})
                # 这里过去只留了标题/期刊/中文摘要，作者、日期、英文摘要、各类相关度
                # 全在构造时就被丢掉了 —— 渲染层想显示也无从显示，核心区块因此比
                # 日报卡片少了一大半信息。按渲染需要补齐。
                core_items_enriched.append({
                    "title": a.get("title_zh") or a.get("title", ""),
                    "title_zh": a.get("title_zh", ""),
                    "headline_zh": a.get("headline_zh", ""),
                    "summary": a.get("summary", ""),
                    "ai_analysis": a.get("ai_analysis", ""),
                    "fetch_time": a.get("fetch_time", ""),
                    "arxiv_category": a.get("arxiv_category", ""),
                    "title_en": a.get("title", ""),
                    "link": a.get("link", ""),
                    "journal": a.get("journal", ""),
                    "authors": a.get("authors"),
                    "pub_date": a.get("pub_date") or a.get("date", ""),
                    "abstract": a.get("abstract", ""),
                    "abstract_zh": a.get("abstract_zh", ""),
                    "abstract_zh_full": a.get("abstract_zh_full", ""),
                    "method_point": info.get("method_point", ""),
                    "related_work": info.get("related_work", "") or a.get("related_work", ""),
                    "implication": info.get("implication", "") or a.get("implication", ""),
                    "core_score": _cs(a),
                    "cross_score": a.get("cross_score"),
                    "cross_reason": a.get("cross_reason", ""),
                    "me_score": a.get("me_score"),
                    "me_reason": a.get("me_reason", ""),
                    "focus_score": a.get("focus_score"),
                    "focus_relation": a.get("focus_relation", ""),
                })

        return {
            'week_start': week_start,
            'week_end': week_end,
            'total': len(all_articles),
            'ferro_count': len(ferro_articles),
            'ai_count': len(ai_articles),
            'both_count': len(both),
            'overview': _clamp(data.get('overview', ''), 400),
            'by_journal': by_journal,
            'trends': _clamp(data.get('trends', ''), 600),
            'outlook': _clamp(data.get('outlook', ''), 300),
            'all_articles': all_articles,
            'ferro_articles': ferro_only,
            'ai_articles': ai_only,
            'both_articles': both,
            'core_items': core_items_enriched,
            'core_weekly_note': weekly_note,
            'generated_by': getattr(self, 'provider_name', None) or 'ai'
        }

    def _generate_core_weekly(
        self,
        core_items: List[Dict],
        week_start: str,
        week_end: str,
    ) -> tuple:
        """对核心关注论文批量产出 direction_weekly_note + 三深度字段。

        Returns: (note_str, {link -> {method_point, related_work, implication}})
        """
        if not core_items or not self.provider:
            return "", {}

        lines = []
        for i, it in enumerate(core_items, 1):
            title = it.get('title') or ''
            title_zh = it.get('title_zh') or ''
            abstract = (it.get('abstract_zh') or it.get('abstract') or '')[:400]
            journal = it.get('journal', '')
            lines.append(f"[{i}] 中文: {title_zh}\n    EN: {title}\n    期刊: {journal}\n    摘要: {abstract}")
        articles_str = "\n".join(lines)

        prompt = (
            f"你是深耕 ML × 铁电/磁性/凝聚态方向的资深研究员。下面是 {week_start} 至 {week_end} "
            f"这一周 {len(core_items)} 篇属于该方向的核心论文。\n\n"
            f"【文献列表】\n{articles_str}\n\n"
            "请给出两部分输出：\n"
            "A. weekly_direction_note（6-8 句中文）：回顾本周 ML × ferro/凝聚态方向的实质进展，"
            "按 '新材料 / 新方法 / 新现象' 三条主线展开，必须点名具体材料、方法与关键数值或结论。"
            "禁止 '整体来看/具有重要意义/为…提供新思路' 之类套话。\n"
            "B. items：每篇三字段（全中文，每条 2~3 句）：\n"
            "   1) method_point ≤150 字：具体技术路线（架构/训练策略/关键参数或计算设置）\n"
            "   2) related_work ≤150 字：与已知方法/体系/方向的呼应及异同\n"
            "   3) implication ≤150 字：具体可执行的启发与借鉴点\n\n"
            "只输出 JSON：\n"
            "{\n"
            '  "weekly_direction_note": "...",\n'
            '  "items": [{"index": 1, "method_point": "...", "related_work": "...", "implication": "..."}]\n'
            "}\n"
        )

        try:
            response = self.provider.call_api(prompt)
            from ai_summarizer import AISummarizer as _AS
            data = _AS._load_json_lenient(response, context="weekly core deep")
        except Exception as e:
            print(f"⚠️ _generate_core_weekly failed: {e}")
            return "", {}

        if not isinstance(data, dict):
            return "", {}

        def _c(s, n):
            s = (s or "").strip()
            return s if len(s) <= n else s[: n - 1].rstrip() + "…"

        deep: Dict[str, Dict[str, str]] = {}
        for entry in data.get("items", []) or []:
            if not isinstance(entry, dict):
                continue
            try:
                idx = int(entry.get("index"))
            except Exception:
                continue
            if not (1 <= idx <= len(core_items)):
                continue
            link = core_items[idx - 1].get("link") or ""
            if not link:
                continue
            deep[link] = {
                "method_point": _c(entry.get("method_point", ""), 200),
                "related_work": _c(entry.get("related_work", ""), 200),
                "implication": _c(entry.get("implication", ""), 200),
            }
        note = _c(data.get("weekly_direction_note", ""), 800)
        return note, deep

    def _fallback_summary(self, all_articles: List[Dict], ferro_articles: List[Dict],
                         ai_articles: List[Dict], week_start: str, week_end: str, 
                         by_journal: Dict) -> Dict:
        """降级周报（无AI）- 展示已入选文献"""
        
        sorted_articles = sorted(all_articles, key=report_sort_key)
        
        # 统计期刊分布
        journal_stats = {j: len(arts) for j, arts in by_journal.items()}
        journal_list = ', '.join([f"{j}({n}篇)" for j, n in sorted(journal_stats.items(), key=lambda x: -x[1])[:5]])
        
        # 分类文献 + 打上 is_ferro/is_ai 标记
        # 注意：这里必须按 ferro_articles / ai_articles 的实际命中集合分桶，
        # 不能再用 _matches_*_keywords（那两个其实是宽松词表，quantum/model/network 都算命中，
        # 会把几乎所有文章判成「交叉研究」，导致 both_count 反超 ferro_count/ai_count）。
        ferro_only, ai_only, both = self._split_by_category(sorted_articles, ferro_articles, ai_articles)

        return {
            'week_start': week_start,
            'week_end': week_end,
            'total': len(all_articles),
            'ferro_count': len(ferro_articles),
            'ai_count': len(ai_articles),
            'both_count': len(both),
            'overview': f"本周({week_start}至{week_end})共收录{len(all_articles)}篇相关文献，其中磁性/铁电相关{len(ferro_articles)}篇，AI/机器学习相关{len(ai_articles)}篇，交叉研究{len(both)}篇。主要发表在{journal_list}。",
            'trends': '（AI分析暂不可用）',
            'ferro_articles': ferro_only,
            'ai_articles': ai_only,
            'both_articles': both,
            'by_journal': by_journal,
            'all_articles': sorted_articles,
            'generated_by': 'fallback'
        }
    
    def _empty_summary(self, week_start: str, week_end: str) -> Dict:
        """空周报"""
        return {
            'week_start': week_start,
            'week_end': week_end,
            'total': 0,
            'overview': f"本周({week_start}至{week_end})暂无符合条件的文献。",
            'by_journal': {},
            'trends': '',
            'outlook': '',
            'articles': [],
            'generated_by': 'empty'
        }
    
    def save_summary_html(self, summary: Dict, output_dir: str = 'docs/weekly') -> str:
        # 保存完整网页，并写入邮件专用摘要数据，避免把网页导航和脚本直接塞进邮箱。
        week_start = str(summary['week_start'])
        week_end = str(summary.get('week_end') or '')
        os.makedirs(output_dir, exist_ok=True)

        filepath = os.path.join(output_dir, f"{week_start}.html")

        def shorten_text(value, limit: int = 160) -> str:
            compact = ' '.join(str(value or '').split())
            if len(compact) <= limit:
                return compact
            return compact[: max(0, limit - 1)].rstrip() + '…'

        def article_key(article: Dict, fallback: str) -> str:
            raw = article.get('link') or article.get('id') or article.get('title_zh') or article.get('title') or fallback
            return str(raw)

        def article_anchor(article: Dict, fallback: str) -> str:
            raw = article.get('id') or article.get('link') or article.get('title_zh') or article.get('title') or fallback
            raw_str = str(raw)
            if raw_str.startswith('article-'):
                raw_str = raw_str[8:]
            return f"article-{_safe_id(raw_str)}"

        def authors_label(article: Dict) -> str:
            return format_authors_label(article.get('authors'), max_names=4)

        def article_teaser(article: Dict, limit: int = 180) -> str:
            for key in ('ai_analysis', 'abstract_zh', 'abstract', 'title_zh', 'title'):
                value = str(article.get(key) or '').strip()
                if value:
                    return shorten_text(value, limit)
            return ''

        both_articles = list(summary.get('both_articles') or [])
        ferro_articles = list(summary.get('ferro_articles') or [])
        ai_articles = list(summary.get('ai_articles') or [])
        all_articles = list(summary.get('all_articles') or summary.get('articles') or [])

        if not all_articles:
            deduped = []
            seen_all = set()
            for index, article in enumerate(both_articles + ferro_articles + ai_articles, 1):
                key = article_key(article, f'all-{index}')
                if key in seen_all:
                    continue
                seen_all.add(key)
                deduped.append(article)
            all_articles = deduped

        # focus 区块优先用 summary['focus_articles']（未过顶刊闸门的当周命中，见
        # _collect_focus_articles）；旧的 summary 字典没有该键时回退到 all_articles 推导。
        focus_articles = [
            a for a in (summary.get('focus_articles') or [])
            if isinstance(a, dict) and a.get('focus_score')
        ]
        if not focus_articles:
            focus_articles = [a for a in all_articles if isinstance(a, dict) and a.get('focus_score')]

        if not week_end and week_start:
            try:
                week_end = (datetime.strptime(week_start, '%Y-%m-%d') + timedelta(days=6)).strftime('%Y-%m-%d')
            except Exception:
                week_end = ''

        displayed_keys = set()
        for index, article in enumerate(both_articles + ferro_articles + ai_articles, 1):
            displayed_keys.add(article_key(article, f'display-{index}'))

        other_articles = []
        seen_other = set()
        for index, article in enumerate(all_articles, 1):
            key = article_key(article, f'other-{index}')
            if key in displayed_keys or key in seen_other:
                continue
            seen_other.add(key)
            other_articles.append(article)

        raw_by_journal = summary.get('by_journal') or {}
        by_journal = {}
        if isinstance(raw_by_journal, dict) and raw_by_journal:
            has_article_lists = any(isinstance(value, list) for value in raw_by_journal.values())
            if has_article_lists:
                by_journal = raw_by_journal

        if not by_journal:
            for article in all_articles:
                journal = str(article.get('journal') or '其他来源').strip() or '其他来源'
                by_journal.setdefault(journal, []).append(article)

        def journal_item_count(value) -> int:
            if isinstance(value, list):
                return len(value)
            if isinstance(value, tuple):
                return len(value)
            try:
                return int(value)
            except Exception:
                return len(value or [])

        journal_items = sorted(by_journal.items(), key=lambda item: (-journal_item_count(item[1]), str(item[0])))
        journal_count = len(journal_items)
        arxiv_count = sum(
            1
            for article in all_articles
            if 'arxiv' in str(article.get('journal') or '').lower() or 'arxiv' in str(article.get('link') or '').lower()
        )
        top_journal_text = '、'.join(
            f"{str(journal).strip() or '其他来源'} {journal_item_count(items)}篇"
            for journal, items in journal_items[:4]
        )

        hero_quote_raw = (
            str(summary.get('trends') or '').strip()
            or str(summary.get('outlook') or '').strip()
            or str(summary.get('overview') or '').strip()
            or '覆盖 AI × 物理 / 化学 / 材料交叉研究的一周重点，并保留全文速览入口。'
        )
        hero_quote = _safe_text(shorten_text(hero_quote_raw, 180))
        # AI 没跑成的周，这里是「（AI分析暂不可用）」之类的占位句 —— 不值得占一整块
        hero_quote_html = ('' if (summary.get('generated_by') == 'fallback' or '暂不可用' in hero_quote_raw)
                           else f'<blockquote class="weekly-report-quote">{hero_quote}</blockquote>')


        def render_overview_bucket(title: str, icon: str, articles: List[Dict], tone_class: str, limit: int = 4) -> str:
            if not articles:
                return ''
            item_html = []
            for idx, article in enumerate(articles[:limit], 1):
                journal = _safe_text(str(article.get('journal') or '来源').strip() or '来源')
                teaser = _safe_text(article_teaser(article, 82))
                anchor = article_anchor(article, f'{tone_class}-{idx}')
                item_html.append(
                    f'<li class="weekly-digest-item"><a href="#{anchor}"><span class="weekly-digest-journal">[{journal}]</span>{teaser}</a></li>'
                )
            more_html = ''
            if len(articles) > limit:
                more_html = f'<div class="weekly-digest-more">+ {len(articles) - limit} 篇继续下拉查看</div>'
            title_html = _safe_text(title)
            icon_html = _safe_text(icon)
            return f'''
            <div class="weekly-digest-card {tone_class}">
                <div class="weekly-digest-title"><span>{icon_html} {title_html}</span><span>{len(articles)} 篇</span></div>
                <ul class="weekly-digest-list">{''.join(item_html)}</ul>
                {more_html}
            </div>
            '''

        def render_compact_rows(articles: List[Dict], tone_class: str, start: int) -> str:
            """超出完整卡片上限的部分：一行一篇（中文标题 · 期刊 · 交叉分），收在折叠块里。"""
            rows = []
            for idx, article in enumerate(articles, start):
                anchor = article_anchor(article, f'{tone_class}-{idx}')
                title, _ = _weekly_titles(article)
                raw_journal = str(article.get('journal') or '')
                journal = _safe_text(WeeklySummarizer._canonical_journal(raw_journal) or raw_journal)
                score = f"{effective_cross_score(article):.1f}".rstrip('0').rstrip('.')
                key = _safe_text((article.get('link') or '').strip())
                rows.append(
                    f'<li class="weekly-compact-row" id="{anchor}" data-bookmark-key="{key}">'
                    f'<span class="weekly-compact-num">{idx:02d}</span>'
                    f'<a href="{_safe_url(article.get("link"))}" target="_blank" rel="noopener noreferrer">{title}</a>'
                    f'<span class="weekly-compact-meta">{journal} · 交叉 {score}</span></li>')
            return ''.join(rows)

        def render_article_cards(articles: List[Dict], tone_class: str) -> str:
            if not articles:
                return '<div class="insight-empty">本栏目本周暂无相关文献。</div>'

            # 每个专题只给前 N 篇完整卡片，其余折叠成标题清单：AI 判定不可用的周（判定失败
            # 默认保留）一份周报有 1000+ 张卡片、5 MB，根本读不完。只改展示，不改选文。
            full_limit = _weekly_full_cards_limit()
            articles = sorted(articles, key=report_sort_key)
            rest = articles[full_limit:]
            articles = articles[:full_limit]
            cards = []
            for idx, article in enumerate(articles, 1):
                raw_link = str(article.get('link') or '#').strip()
                link = _safe_url(raw_link)
                anchor = article_anchor(article, f'{tone_class}-{idx}')

                # 标题/元信息/摘要三件套改用与核心区块、focus 区块共用的公用件，
                # 顺带统一剥掉 arXiv RSS 的公告前缀。
                title, title_en_block = _weekly_titles(article)
                extra_chips = []
                if article.get('is_ferro'):
                    extra_chips.append('<span class="weekly-chip weekly-chip-ferro">⚡ 磁性/铁电</span>')
                if article.get('is_ai'):
                    extra_chips.append('<span class="weekly-chip weekly-chip-ai">🤖 AI/机器学习</span>')
                meta_html = _weekly_meta_chips(article, extra=extra_chips)

                # AI 解读（ai_analysis）并入「与我们研究方向的关系」的「这项工作做了什么」；
                # 没有 AI 解读时不再另起一块「核心摘录」—— 它就是摘要摘录本身，与下面重复。
                teaser_html, toggle_html, abstract_html = _weekly_abstract_html(article, anchor)

                cards.append(f'''
                <article class="weekly-paper-card {tone_class}" id="{anchor}" data-bookmark-key="{_safe_text((article.get('link') or '').strip())}">
                    <div class="weekly-paper-head">
                        <span class="weekly-paper-number">{idx:02d}</span>
                        <div class="weekly-paper-titles">
                            <h3 class="weekly-paper-title-zh"><a href="{link}" target="_blank" rel="noopener noreferrer">{title}</a></h3>
                            {title_en_block}
                        </div>
                    </div>
                    <div class="weekly-paper-meta">{meta_html}</div>
                    {_weekly_relevance_html(article)}
                    {_weekly_lede_html(article)}
                    {teaser_html}
                    {_weekly_relation_html(article)}
                    <div class="weekly-paper-actions">
                        {toggle_html}
                        <a class="insight-btn insight-btn-secondary" href="{link}" target="_blank" rel="noopener noreferrer">阅读原文 ↗</a>
                    </div>
                    {abstract_html}
                </article>
                ''')
            more = ''
            if rest:
                more = (f'<details class="weekly-compact-more"><summary>其余 {len(rest)} 篇（标题清单）</summary>'
                        f'<ol class="weekly-compact-list">{render_compact_rows(rest, tone_class, len(articles) + 1)}</ol>'
                        f'</details>')
            return f'<div class="weekly-paper-list">{"".join(cards)}</div>{more}'

        def render_journal_stats() -> str:
            if not journal_items:
                return '<div class="insight-empty">暂无期刊统计。</div>'
            items_html = []
            for journal, items in journal_items:
                count = journal_item_count(items)
                items_html.append(
                    f'<div class="weekly-journal-item"><div class="weekly-journal-name">{_safe_text(str(journal) or "其他来源")}</div><div class="weekly-journal-count">{count} 篇</div></div>'
                )
            return f'<div class="weekly-journal-list">{"".join(items_html)}</div>'

        overview_cards = [
            f'''
            <div class="weekly-summary-card">
                <div class="weekly-summary-title">整体概览</div>
                <p>{_safe_multiline(summary.get('overview', '本周暂无周报概览。'))}</p>
            </div>
            '''
        ]

        secondary_title = '趋势观察'
        secondary_text = str(summary.get('trends') or '').strip()
        if not secondary_text:
            secondary_title = '来源分布'
            secondary_text = f'本周主要来源包括：{top_journal_text}。' if top_journal_text else '本周来源结构将在新数据写入后自动更新。'
        overview_cards.append(
            f'''
            <div class="weekly-summary-card">
                <div class="weekly-summary-title">{_safe_text(secondary_title)}</div>
                <p>{_safe_multiline(secondary_text)}</p>
            </div>
            '''
        )

        outlook_text = str(summary.get('outlook') or '').strip()
        if outlook_text:
            overview_cards.append(
                f'''
                <div class="weekly-summary-card">
                    <div class="weekly-summary-title">后续展望</div>
                    <p>{_safe_multiline(outlook_text)}</p>
                </div>
                '''
            )
        else:
            overview_cards.append(
                '''
                <div class="weekly-summary-card">
                    <div class="weekly-summary-title">阅读提示</div>
                    <p>先看交叉研究，再按磁性/铁电与 AI 专题分区深读；所有卡片均保留中英标题、期刊、作者与摘要入口。</p>
                </div>
                '''
            )

        digest_cards = [
            render_overview_bucket('交叉研究', '🔀', both_articles, 'cross'),
            render_overview_bucket('磁性/铁电', '⚡', ferro_articles, 'ferro'),
            render_overview_bucket('AI / 机器学习', '🤖', ai_articles, 'ai'),
            render_overview_bucket('其他相关文献', '🧩', other_articles, 'other', limit=3),
        ]
        digest_cards = [card for card in digest_cards if card]
        overview_body = f'<div class="weekly-summary-grid">{"".join(overview_cards)}</div>'
        if digest_cards:
            overview_body += f'<div class="weekly-digest-grid">{"".join(digest_cards)}</div>'

        sections = []
        toc_links = []
        section_counter = {'value': 1}

        def add_section(section_id: str, title: str, subtitle: str, body_html: str, count_text: str = '') -> None:
            number = section_counter['value']
            num_text = f'{number:02d}'
            title_html = _safe_text(title)
            subtitle_html = _safe_text(subtitle)
            count_block = f'<span class="weekly-toc-meta">{_safe_text(count_text)}</span>' if count_text else f'<span class="weekly-toc-meta">{num_text}</span>'
            sections.append(f'''
            <section id="{section_id}" class="insight-panel weekly-report-section">
                <div class="weekly-section-head">
                    <span class="weekly-section-index">{num_text}</span>
                    <div class="weekly-section-copy">
                        <h2 class="insight-panel-title">{title_html}</h2>
                        <p class="insight-panel-subtitle">{subtitle_html}</p>
                    </div>
                </div>
                {body_html}
            </section>
            ''')
            toc_links.append(f'<a class="weekly-toc-link" href="#{section_id}"><span>{title_html}</span>{count_block}</a>')
            section_counter['value'] += 1

        add_section(
            'overview',
            '本周总览',
            '先把握一周的主线，再进入交叉重点与专题全文速览。',
            overview_body,
            f'{len(all_articles)} 篇文献' if all_articles else '总览',
        )

        if both_articles:
            add_section(
                'cross',
                '交叉研究',
                '优先覆盖 AI × 物理 / 化学 / 材料的直接交叉工作。',
                render_article_cards(both_articles, 'cross'),
                f'{len(both_articles)} 篇',
            )
        if ferro_articles:
            add_section(
                'ferro',
                '磁性 / 铁电专题',
                '聚焦自旋、铁电、多铁与相关功能材料研究。',
                render_article_cards(ferro_articles, 'ferro'),
                f'{len(ferro_articles)} 篇',
            )
        if ai_articles:
            add_section(
                'ai',
                'AI / 机器学习专题',
                '覆盖模型、方法与 AI for Science 应用工作。',
                render_article_cards(ai_articles, 'ai'),
                f'{len(ai_articles)} 篇',
            )
        if other_articles:
            add_section(
                'other',
                '其他相关文献',
                '补充未落入前三个专题但仍与本周主题相关的工作。',
                render_article_cards(other_articles, 'other'),
                f'{len(other_articles)} 篇',
            )
        if journal_items:
            add_section(
                'journals',
                '期刊分布',
                '按来源快速判断本周成果主要集中在哪些期刊或预印本平台。',
                render_journal_stats(),
                f'{journal_count} 个来源',
            )

        sidebar_facts = [
            ('交叉研究', len(both_articles)),
            ('磁性/铁电', len(ferro_articles)),
            ('AI/机器学习', len(ai_articles)),
        ]
        if other_articles:
            sidebar_facts.append(('其他相关', len(other_articles)))
        sidebar_stats_html = ''.join(
            f'<div class="weekly-sidebar-fact"><span>{_safe_text(label)}</span><strong>{value}</strong></div>'
            for label, value in sidebar_facts
        )

        generated_by = _safe_text(summary.get('generated_by', 'AI'))
        # runner 是 UTC，而页面上其它日期（week_start/week_end/pub_date）都是北京日历日；
        # 不带时区地写 datetime.now() 会让刚跑完的周报显示成 8 小时前
        generated_at = datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M')
        section_count = max(section_counter['value'] - 1, 1)

        html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AI × Science 周报 - {week_start} 至 {week_end}</title>
    <link rel="stylesheet" href="../style.css">
    <link rel="stylesheet" href="../bookmarks.css">
    <script defer src="../exports.js"></script>
    <script defer src="../bookmarks.js"></script>
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="default">
    <meta name="apple-mobile-web-app-title" content="文献追踪">
    <meta name="theme-color" content="#f59e0b">
    <style>
        body {{
            background: linear-gradient(180deg, rgba(99, 102, 241, 0.08) 0%, rgba(248, 250, 252, 0.85) 240px), var(--bg-primary);
        }}

        .weekly-report-main {{
            min-width: 0;
        }}

        .weekly-report-hero {{
            position: relative;
            overflow: hidden;
        }}

        .weekly-report-hero::after {{
            content: '';
            position: absolute;
            inset: auto -80px -110px auto;
            width: 240px;
            height: 240px;
            border-radius: 50%;
            background: radial-gradient(circle, rgba(99, 102, 241, 0.22), transparent 70%);
            pointer-events: none;
        }}

        .weekly-report-quote {{
            margin: 18px 0 0;
            padding: 16px 18px;
            border-left: 4px solid var(--accent-primary);
            border-radius: 16px;
            background: rgba(99, 102, 241, 0.08);
            color: var(--text-secondary);
            line-height: 1.8;
        }}

        .weekly-hero-actions {{
            margin-top: 18px;
        }}

        .weekly-report-section + .weekly-report-section {{
            margin-top: 20px;
        }}

        .weekly-section-head {{
            display: flex;
            gap: 14px;
            align-items: flex-start;
            margin-bottom: 18px;
        }}

        .weekly-section-copy {{
            min-width: 0;
        }}

        .weekly-section-copy .insight-panel-title {{
            margin-bottom: 6px;
        }}

        .weekly-section-index {{
            width: 42px;
            height: 42px;
            border-radius: 14px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-weight: 800;
            color: white;
            background: var(--gradient-accent);
            box-shadow: var(--shadow-sm);
            flex-shrink: 0;
        }}

        .weekly-summary-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
            gap: 16px;
        }}

        .weekly-summary-card,
        .weekly-digest-card,
        .weekly-paper-card,
        .weekly-journal-item,
        .weekly-sidebar-fact,
        .weekly-toc-link {{
            background: linear-gradient(180deg, rgba(255, 255, 255, 0.98), rgba(244, 247, 255, 0.96));
            border: 1px solid var(--border-color);
            box-shadow: var(--shadow-sm);
        }}

        [data-theme="dark"] .weekly-summary-card,
        [data-theme="dark"] .weekly-digest-card,
        [data-theme="dark"] .weekly-paper-card,
        [data-theme="dark"] .weekly-journal-item,
        [data-theme="dark"] .weekly-sidebar-fact,
        [data-theme="dark"] .weekly-toc-link {{
            background: linear-gradient(180deg, rgba(30, 41, 59, 0.96), rgba(15, 23, 42, 0.92));
        }}

        .weekly-summary-card {{
            padding: 18px 20px;
            border-radius: 20px;
            line-height: 1.8;
        }}

        .weekly-summary-title {{
            font-size: 0.9rem;
            font-weight: 800;
            letter-spacing: 0.04em;
            text-transform: uppercase;
            color: var(--accent-primary);
            margin-bottom: 10px;
        }}

        .weekly-digest-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
            gap: 16px;
            margin-top: 18px;
        }}

        .weekly-digest-card {{
            padding: 18px;
            border-radius: 20px;
        }}

        .weekly-digest-card.cross {{
            border-top: 3px solid #8b5cf6;
        }}

        .weekly-digest-card.ferro {{
            border-top: 3px solid #f59e0b;
        }}

        .weekly-digest-card.ai {{
            border-top: 3px solid #10b981;
        }}

        .weekly-digest-card.other {{
            border-top: 3px solid #64748b;
        }}

        .weekly-digest-title {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            font-weight: 700;
            margin-bottom: 12px;
        }}

        .weekly-digest-list {{
            list-style: none;
            padding: 0;
            margin: 0;
            display: grid;
            gap: 10px;
        }}

        .weekly-digest-item a {{
            color: var(--text-primary);
            text-decoration: none;
            line-height: 1.7;
        }}

        .weekly-digest-item a:hover {{
            color: var(--accent-primary);
        }}

        .weekly-digest-journal {{
            color: var(--accent-primary);
            font-weight: 700;
            margin-right: 8px;
        }}

        .weekly-digest-more {{
            margin-top: 12px;
            color: var(--text-muted);
            font-size: 0.92rem;
        }}

        .weekly-paper-list {{
            display: grid;
            gap: 16px;
        }}

        .weekly-paper-card {{
            border-radius: 22px;
            padding: 20px;
            position: relative;
            overflow: hidden;
            transition: transform var(--transition-fast), box-shadow var(--transition-fast), border-color var(--transition-fast);
        }}

        .weekly-paper-card::before {{
            content: '';
            position: absolute;
            top: 0;
            left: 0;
            width: 4px;
            height: 100%;
            background: var(--gradient-accent);
            opacity: 0;
            transition: opacity var(--transition-fast);
        }}

        .weekly-paper-card.cross::before {{
            background: linear-gradient(180deg, #8b5cf6 0%, #6366f1 100%);
        }}

        .weekly-paper-card.ferro::before {{
            background: linear-gradient(180deg, #f59e0b 0%, #d97706 100%);
        }}

        .weekly-paper-card.ai::before {{
            background: linear-gradient(180deg, #10b981 0%, #059669 100%);
        }}

        .weekly-paper-card.other::before {{
            background: linear-gradient(180deg, #64748b 0%, #334155 100%);
        }}

        .weekly-paper-card:hover {{
            transform: translateY(-3px);
            box-shadow: var(--shadow-lg);
            border-color: var(--accent-primary);
        }}

        .weekly-paper-card:hover::before {{
            opacity: 1;
        }}

        .weekly-paper-head {{
            display: flex;
            align-items: flex-start;
            gap: 16px;
        }}

        .weekly-paper-number {{
            width: 42px;
            height: 42px;
            border-radius: 14px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            flex-shrink: 0;
            font-weight: 800;
            color: white;
            background: var(--gradient-accent);
            box-shadow: var(--shadow-sm);
        }}

        .weekly-paper-titles {{
            min-width: 0;
        }}

        .weekly-paper-title-zh {{
            margin: 0;
            font-size: 1.14rem;
            line-height: 1.6;
        }}

        .weekly-paper-title-zh a {{
            color: var(--text-primary);
            text-decoration: none;
        }}

        .weekly-paper-title-zh a:hover {{
            color: var(--accent-primary);
        }}

        .weekly-paper-title-en {{
            margin-top: 8px;
            color: var(--text-secondary);
            font-size: 0.96rem;
            line-height: 1.7;
        }}

        .weekly-paper-meta {{
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
            margin-top: 14px;
        }}

        .weekly-chip {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 7px 12px;
            border-radius: 999px;
            font-size: 0.88rem;
            color: var(--text-secondary);
            background: rgba(99, 102, 241, 0.08);
        }}

        .weekly-chip-authors {{
            background: rgba(16, 185, 129, 0.08);
        }}

        .weekly-chip-journal {{
            background: rgba(99, 102, 241, 0.12);
        }}

        .weekly-chip-ferro {{
            color: #92400e;
            background: rgba(245, 158, 11, 0.16);
        }}

        .weekly-chip-ai {{
            color: #065f46;
            background: rgba(16, 185, 129, 0.16);
        }}

        [data-theme="dark"] .weekly-chip-ferro {{
            color: #fcd34d;
            background: rgba(245, 158, 11, 0.18);
        }}

        [data-theme="dark"] .weekly-chip-ai {{
            color: #6ee7b7;
            background: rgba(16, 185, 129, 0.18);
        }}

        .weekly-paper-summary {{
            margin-top: 14px;
            line-height: 1.85;
            color: var(--text-primary);
        }}

        .weekly-paper-summary strong {{
            color: var(--accent-primary);
        }}

        .weekly-paper-preview {{
            margin-top: 12px;
            color: var(--text-secondary);
            line-height: 1.8;
        }}

        .weekly-paper-actions {{
            display: flex;
            flex-wrap: wrap;
            gap: 12px;
            margin-top: 16px;
        }}

        .toggle-abstract-btn {{
            appearance: none;
            border: none;
            border-radius: 14px;
            padding: 10px 16px;
            background: var(--gradient-accent);
            color: white;
            font-weight: 600;
            cursor: pointer;
            box-shadow: var(--shadow-sm);
            transition: transform var(--transition-fast), box-shadow var(--transition-fast);
        }}

        .toggle-abstract-btn:hover {{
            transform: translateY(-2px);
        }}

        .weekly-paper-abstract {{
            margin-top: 16px;
            padding-top: 16px;
            border-top: 1px solid var(--border-color);
            display: grid;
            gap: 14px;
        }}

        .weekly-abstract-block {{
            line-height: 1.8;
        }}

        .weekly-abstract-label {{
            font-size: 0.9rem;
            font-weight: 800;
            color: var(--accent-primary);
            margin-bottom: 6px;
        }}

        .weekly-abstract-en {{
            color: var(--text-secondary);
            font-style: italic;
        }}

        .weekly-journal-list {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
            gap: 14px;
        }}

        .weekly-journal-item {{
            padding: 16px 18px;
            border-radius: 18px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 14px;
        }}

        .weekly-journal-name {{
            font-weight: 700;
        }}

        .weekly-journal-count {{
            display: inline-flex;
            align-items: center;
            justify-content: center;
            min-width: 78px;
            padding: 8px 12px;
            border-radius: 999px;
            background: var(--gradient-accent);
            color: white;
            font-weight: 700;
        }}

        .weekly-report-sidebar {{
            position: sticky;
            top: 24px;
        }}

        .weekly-toc-list,
        .weekly-sidebar-stats {{
            display: grid;
            gap: 10px;
        }}

        .weekly-toc-link {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            padding: 12px 14px;
            border-radius: 16px;
            color: var(--text-primary);
            text-decoration: none;
        }}

        .weekly-toc-link:hover {{
            color: var(--accent-primary);
            border-color: rgba(99, 102, 241, 0.22);
        }}

        .weekly-toc-meta {{
            color: var(--text-muted);
            font-size: 0.88rem;
            white-space: nowrap;
        }}

        .weekly-sidebar-block + .weekly-sidebar-block {{
            margin-top: 18px;
        }}

        .weekly-sidebar-heading {{
            font-size: 0.9rem;
            font-weight: 800;
            letter-spacing: 0.04em;
            text-transform: uppercase;
            color: var(--text-muted);
            margin-bottom: 10px;
        }}

        .weekly-sidebar-fact {{
            padding: 12px 14px;
            border-radius: 16px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
        }}

        .weekly-sidebar-fact strong {{
            font-size: 1.05rem;
        }}

        .weekly-report-footer {{
            margin-top: 22px;
            padding: 18px 0 0;
            border-top: 1px solid var(--border-color);
            color: var(--text-muted);
            font-size: 0.94rem;
            line-height: 1.8;
        }}

        @media (max-width: 980px) {{
            .weekly-report-sidebar {{
                position: static;
            }}
        }}

        @media (max-width: 720px) {{
            .weekly-section-head,
            .weekly-paper-head {{
                flex-direction: column;
            }}

            .weekly-paper-actions {{
                flex-direction: column;
                align-items: stretch;
            }}

            .toggle-abstract-btn,
            .weekly-paper-actions .insight-btn {{
                width: 100%;
                justify-content: center;
            }}

            .weekly-journal-item {{
                align-items: flex-start;
                flex-direction: column;
            }}
        }}

        /* ---- Core focus (ML × ferro/凝聚态) ---- */
        .weekly-core-section {{ border-radius:22px; padding:22px; margin-bottom:26px; background:linear-gradient(135deg,rgba(253,244,215,0.55),rgba(255,248,230,0.88)); border:1.5px solid rgba(245,158,11,0.45); box-shadow:0 4px 18px rgba(245,158,11,0.08); }}
        .weekly-core-section .weekly-section-title {{ color:#b45309; }}
        .weekly-core-count {{ margin-left:auto; padding:6px 12px; border-radius:999px; background:rgba(245,158,11,0.15); color:#b45309; font-weight:700; font-size:.9rem; }}
        .weekly-core-note {{ margin:12px 0 18px; padding:14px 16px; border-radius:14px; background:rgba(255,255,255,.7); border-left:3px solid #f59e0b; line-height:1.8; }}
        .weekly-core-list {{ list-style:none; margin:0; padding:0; }}
        .weekly-core-card {{ display:grid; grid-template-columns:auto minmax(0,1fr); gap:14px; padding:18px; border-radius:18px; background:rgba(255,255,255,0.95); border:1px solid rgba(245,158,11,0.25); border-left:3px solid #f59e0b; }}
        .weekly-core-card + .weekly-core-card {{ margin-top:14px; }}
        .weekly-core-number {{ width:40px; height:40px; display:inline-flex; align-items:center; justify-content:center; border-radius:14px; font-weight:800; color:white; background:linear-gradient(135deg,#f59e0b,#fbbf24); }}
        .weekly-core-title-zh {{ font-size:1.08rem; font-weight:700; line-height:1.5; margin-bottom:4px; }}
        .weekly-core-title-en {{ color:#64748b; font-size:.92rem; line-height:1.6; }}
        .weekly-core-meta {{ display:flex; flex-wrap:wrap; gap:8px; margin:10px 0; }}
        .weekly-chip {{ padding:6px 10px; border-radius:999px; background:rgba(99,102,241,.08); font-size:.88rem; color:#475569; }}
        .weekly-chip-core {{ background:rgba(245,158,11,.18); color:#b45309; font-weight:600; }}
        .weekly-core-deep {{ margin-top:10px; padding:12px 14px; border-radius:12px; background:rgba(245,158,11,.06); border:1px dashed rgba(245,158,11,.35); line-height:1.75; }}
        .weekly-core-deep p + p {{ margin-top:6px; }}
        @media (max-width:720px){{ .weekly-core-card{{ grid-template-columns:1fr; }} }}

        /* ---- Focus interest (与你方向相关) ---- */
        .weekly-focus-section {{ border-radius:22px; padding:22px; margin-bottom:26px; background:linear-gradient(135deg,rgba(224,231,255,0.55),rgba(238,242,255,0.88)); border:1.5px solid rgba(99,102,241,0.4); box-shadow:0 4px 18px rgba(99,102,241,0.08); }}
        .weekly-focus-section .weekly-section-title {{ color:var(--accent-primary); }}
        .weekly-focus-count {{ margin-left:auto; padding:6px 12px; border-radius:999px; background:rgba(99,102,241,0.14); color:var(--accent-primary); font-weight:700; font-size:.9rem; }}
        .weekly-focus-list {{ list-style:none; margin:0; padding:0; }}
        .weekly-focus-card {{ display:grid; grid-template-columns:auto minmax(0,1fr); gap:14px; padding:18px; border-radius:18px; background:rgba(255,255,255,0.95); border:1px solid rgba(99,102,241,0.22); border-left:3px solid var(--accent-primary); }}
        .weekly-focus-card + .weekly-focus-card {{ margin-top:14px; }}
        .weekly-focus-number {{ width:40px; height:40px; display:inline-flex; align-items:center; justify-content:center; border-radius:14px; font-weight:800; color:white; background:linear-gradient(135deg,#6366f1,#818cf8); }}
        .weekly-focus-title {{ font-size:1.08rem; font-weight:700; line-height:1.5; margin-bottom:4px; }}
        .weekly-focus-link {{ color:inherit; text-decoration:none; }}
        .weekly-focus-link:hover {{ color:var(--accent-primary); }}
        .weekly-focus-meta {{ display:flex; flex-wrap:wrap; gap:8px; margin:10px 0; }}
        .weekly-chip-focus {{ background:rgba(99,102,241,.16); color:var(--accent-primary); font-weight:600; }}
        /* 三个区块共用的卡片件（核心方向 / 与你方向相关 / 主列表） */
        /* 相关度：两枚紧凑徽标（与日报同一套样式） */
        .weekly-relevance-row {{ display:flex; flex-wrap:wrap; gap:8px; margin:0 0 8px; }}
        .weekly-relevance {{ display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:999px;
            background:rgba(148,163,184,.10); color:var(--text-secondary); font-size:.78rem; white-space:nowrap; }}
        .weekly-relevance strong {{ color:var(--text-primary); font-variant-numeric:tabular-nums; }}
        .weekly-relevance-track {{ display:inline-block; width:52px; height:6px; overflow:hidden; border-radius:999px; background:rgba(99,102,241,.14); }}
        .weekly-relevance-bar {{ display:block; height:100%; border-radius:inherit; }}
        .weekly-relevance-bar.is-cross {{ background:linear-gradient(90deg,#6366f1,#22d3ee); }}
        .weekly-relevance-bar.is-me {{ background:linear-gradient(90deg,#f59e0b,#ef4444); }}
        .weekly-abstract-teaser {{ margin:10px 0 0; line-height:1.75; color:var(--text-secondary); font-size:.9rem; }}
        .weekly-why {{ margin:10px 0 0; padding:10px 12px; border-radius:10px; line-height:1.7;
            background:rgba(99,102,241,.07); border-left:3px solid var(--accent-primary); font-size:.88rem; }}
        .weekly-core-card .weekly-paper-title-en,
        .weekly-focus-card .weekly-paper-title-en {{ margin:2px 0 6px; color:var(--text-secondary);
            font-size:.82rem; line-height:1.5; }}
        /* 超出完整卡片上限的部分：标题清单 */
        .weekly-compact-more {{ margin-top:14px; border:1px solid var(--border-color); border-radius:16px; padding:12px 16px; background:rgba(255,255,255,.6); }}
        .weekly-compact-more > summary {{ cursor:pointer; font-weight:600; color:var(--accent-primary); }}
        .weekly-compact-list {{ list-style:none; margin:10px 0 0; padding:0; display:grid; gap:4px; }}
        .weekly-compact-row {{ display:flex; gap:10px; align-items:baseline; padding:6px 4px; border-bottom:1px dashed rgba(148,163,184,.25); font-size:.92rem; line-height:1.55; }}
        .weekly-compact-row a {{ color:var(--text-primary); text-decoration:none; flex:1; min-width:0; }}
        .weekly-compact-row a:hover {{ color:var(--accent-primary); }}
        .weekly-compact-num {{ color:var(--text-muted); font-variant-numeric:tabular-nums; font-size:.8rem; }}
        .weekly-compact-meta {{ color:var(--text-muted); font-size:.8rem; white-space:nowrap; }}
        [data-theme="dark"] .weekly-compact-more {{ background:rgba(30,41,59,.6); }}
        .weekly-core-actions, .weekly-paper-actions {{ display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-top:10px; }}
        .weekly-report-hero #weekly-enhancement-top-nav {{ display:none; }}
        @media (max-width:720px){{ .weekly-compact-meta {{ display:none; }} }}
        /* 「与我们研究方向的关系」：最多两段，与日报一致 */
        .weekly-relation {{ margin:10px 0 0; padding:12px 14px; border-radius:14px; background:rgba(99,102,241,.06);
            border-left:3px solid var(--accent-primary); line-height:1.75; font-size:.93rem; }}
        .weekly-core-meta, .weekly-focus-meta, .weekly-paper-meta {{ display:block; }}
        .weekly-byline {{ color:var(--text-muted); font-size:.85rem; line-height:1.6; margin:6px 0 4px; }}
        .weekly-byline-authors {{ color:var(--text-secondary); }}
        .weekly-chip-row {{ display:flex; flex-wrap:wrap; gap:6px; margin:4px 0 6px; }}
        .weekly-lede {{ margin:8px 0 0; line-height:1.8; color:var(--text-primary); }}
        .weekly-lede strong {{ color:#b45309; }}
        [data-theme="dark"] .weekly-lede strong {{ color:#fbbf24; }}
        .weekly-relation-head {{ font-weight:700; color:var(--accent-primary); font-size:.86rem; margin-bottom:4px; }}
        .weekly-relation p {{ margin:0; }}
        .weekly-relation p + p {{ margin-top:6px; }}
        .weekly-relation strong {{ color:var(--text-primary); }}
        [data-theme="dark"] .weekly-relation {{ background:rgba(99,102,241,.14); }}
        [data-theme="dark"] .weekly-relevance {{ background:rgba(148,163,184,.16); }}
        .weekly-focus-deep {{ margin-top:10px; padding:12px 14px; border-radius:12px; background:rgba(99,102,241,.06); border:1px dashed rgba(99,102,241,.32); line-height:1.75; }}
        .weekly-focus-deep p + p {{ margin-top:6px; }}
        @media (max-width:720px){{ .weekly-focus-card{{ grid-template-columns:1fr; }} }}
    </style>
</head>
<body>
    <div class="insight-shell">
        <div class="insight-topbar">
            <div class="insight-topbar-left">
                <a href="../index.html" class="insight-back-link">← 返回主页</a>
                <span class="insight-mini-chip">AI × Science Weekly</span>
            </div>
            <div class="insight-topbar-right">
                <span class="insight-mini-chip">{_safe_text(week_start)} → {_safe_text(week_end)}</span>
                <button class="theme-toggle" id="themeToggle" onclick="toggleTheme()" title="切换主题">🌙</button>
            </div>
        </div>

        <div class="insight-layout">
            <main class="weekly-report-main">
                <section class="insight-page-hero weekly-report-hero">
                    <div class="insight-kicker">AI 科学周报</div>
                    <h1 class="insight-title">AI × Science 周报 {_safe_text(week_start)} → {_safe_text(week_end)}</h1>
                    <p class="insight-subtitle">一周内 AI × 物理 / 化学 / 材料交叉文献：核心方向、与你相关、专题速览与期刊分布。</p>
                    {hero_quote_html}
                    <div class="insight-stat-grid">
                        <div class="insight-stat">
                            <div class="insight-stat-label">收录文献</div>
                            <div class="insight-stat-value">{len(all_articles)}</div>
                        </div>
                        <div class="insight-stat">
                            <div class="insight-stat-label">交叉研究</div>
                            <div class="insight-stat-value">{len(both_articles)}</div>
                        </div>
                        <div class="insight-stat">
                            <div class="insight-stat-label">期刊 / 来源</div>
                            <div class="insight-stat-value">{journal_count}</div>
                        </div>
                        <div class="insight-stat">
                            <div class="insight-stat-label">arXiv / 预印本</div>
                            <div class="insight-stat-value">{arxiv_count}</div>
                        </div>
                    </div>
                    <div class="insight-action-row weekly-hero-actions">
                        <a class="insight-btn insight-btn-primary" href="./index.html">周报归档</a>
                        <a class="insight-btn insight-btn-secondary" href="../daily/">查看日报</a>
                    </div>
                </section>

                <nav class="weekly-toc-sticky" aria-label="移动目录">
                  {'<a href="#core-focus">核心方向</a>' if summary.get('core_items') else ''}
                  {'<a href="#focus-interest">与你相关</a>' if focus_articles else ''}
                  <a href="#overview">本周总览</a>
                  {'<a href="#cross">交叉研究</a>' if both_articles else ''}
                  {'<a href="#ferro">磁性/铁电</a>' if ferro_articles else ''}
                  {'<a href="#ai">AI专题</a>' if ai_articles else ''}
                  {'<a href="#journals">期刊分布</a>' if journal_items else ''}
                </nav>

                {render_core_weekly_section(summary)}
                {render_focus_weekly_section(focus_articles)}
                {''.join(sections)}

                <div class="weekly-report-footer">
                    本页由文献追踪系统自动生成，保留中英标题、期刊、作者与摘要入口，便于按周追踪 AI × 物理 / 化学 / 材料交叉研究。<br>
                    生成方式：{generated_by} ｜ 更新时间：{generated_at}（北京时间）
                </div>
            </main>

            <aside class="insight-sidebar-card weekly-report-sidebar">
                <h3 class="insight-sidebar-title">快速导航</h3>
                <div class="weekly-toc-list">{''.join(toc_links)}</div>

                <div class="weekly-sidebar-block">
                    <div class="weekly-sidebar-heading">本页分区</div>
                    <div class="weekly-sidebar-stats">{sidebar_stats_html}</div>
                </div>

                <div class="weekly-sidebar-block">
                    <div class="weekly-sidebar-heading">阅读建议</div>
                    <ul class="insight-note-list">
                        <li class="insight-note-item">先读本周总览，再看交叉研究，最后按磁性/铁电与 AI 分区深挖。</li>
                        <li class="insight-note-item">期刊分布适合快速判断本周成果主要来自顶刊还是预印本平台。</li>
                        <li class="insight-note-item">若需要长期追踪某条研究线，可回到归档页连续浏览多周内容。</li>
                    </ul>
                </div>
            </aside>
        </div>
    </div>

    <script>
        const THEME_KEY = 'literature_theme';

        function initTheme() {{
            const theme = localStorage.getItem(THEME_KEY) || 'light';
            document.documentElement.setAttribute('data-theme', theme);
            updateThemeButton();
        }}

        function toggleTheme() {{
            const current = document.documentElement.getAttribute('data-theme') || 'light';
            const next = current === 'light' ? 'dark' : 'light';
            localStorage.setItem(THEME_KEY, next);
            document.documentElement.setAttribute('data-theme', next);
            updateThemeButton();
        }}

        function updateThemeButton() {{
            const btn = document.getElementById('themeToggle');
            const theme = document.documentElement.getAttribute('data-theme') || 'light';
            if (btn) btn.textContent = theme === 'light' ? '🌙' : '☀️';
        }}

        function toggleAbstract(articleId, button) {{
            const abstractDiv = document.getElementById(articleId + '-abstract');
            if (!abstractDiv) return;
            const trigger = button || window.event?.target;
            const isHidden = abstractDiv.style.display === 'none' || !abstractDiv.style.display;
            abstractDiv.style.display = isHidden ? 'grid' : 'none';
            if (trigger) {{
                trigger.textContent = isHidden ? '📖 收起摘要' : '📖 查看完整摘要';
            }}
        }}

        initTheme();
    </script>
</body>
</html>'''

        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(html)

        email_summary_path = os.path.splitext(filepath)[0] + '.json'
        try:
            with open(email_summary_path, 'w', encoding='utf-8') as f:
                json.dump(summary, f, ensure_ascii=False, indent=2)
        except (OSError, TypeError) as exc:
            print(f"⚠️ 周报邮件摘要保存失败: {email_summary_path}: {exc}")

        print(f"✅ 周报已保存: {filepath}")

        self._update_weekly_index(output_dir)

        return filepath

    def _update_weekly_index(self, weekly_dir: str = 'docs/weekly'):
        """更新周报索引（根据 weekly_dir 下已有 HTML 重写 index.json）"""
        n = _write_weekly_index_file(weekly_dir)
        print(f"✅ 周报索引已更新: {n} 个周报")
        enhanced = enhance_weekly_archive(os.path.join(weekly_dir, 'index.json'))
        print(f"🧭 Enhanced weekly navigation/TOC for {enhanced} page(s)")


def _write_weekly_index_file(weekly_dir: str = 'docs/weekly') -> int:
    """
    根据 weekly_dir 下已有 YYYY-MM-DD.html 文件重写 index.json。
    返回写入的周报条数。不依赖 WeeklySummarizer 实例，供 sync_weekly_index 使用。
    """
    import glob
    index_file = os.path.join(weekly_dir, 'index.json')
    weekly_files = glob.glob(os.path.join(weekly_dir, '????-??-??.html'))
    weeklies = []
    for f in sorted(weekly_files, reverse=True):
        filename = os.path.basename(f)
        date_str = filename.replace('.html', '')
        try:
            date_obj = datetime.strptime(date_str, '%Y-%m-%d')
            end_date = date_obj + timedelta(days=6)
            weeklies.append({
                'week_start': date_str,
                'week_end': end_date.strftime('%Y-%m-%d'),
                'file': filename
            })
        except ValueError:
            continue
    os.makedirs(weekly_dir, exist_ok=True)
    with open(index_file, 'w', encoding='utf-8') as f:
        # 带时区写时间戳：裸 datetime.now() 在 runner 上是 UTC，和周报里的北京日历日差 8 小时
        json.dump({'weeklies': weeklies, 'updated': datetime.now(BEIJING_TZ).isoformat()},
                  f, ensure_ascii=False, indent=2)
    return len(weeklies)


def default_week_start(now: datetime = None) -> str:
    """默认周窗口 = 上一个**已完成**的周（周一~周日），按北京日历日计算。

    以前默认取「本周一」，周窗口的最后一天正好是任务运行当天：fetch.yml 当天的文献
    还没入库（00:00 UTC 起跑、要跑几个小时），而周报页此后不会再重新生成，
    当周最后一两天的文献就永久缺席（实测某周漏掉 4 篇 PRL + 1 篇 Nature Reviews Physics）。
    改成上一个已完成周后，整段窗口在生成前都已抓完。

    时区：pub_date 存的是北京日历日（rss_fetcher 按 UTC+8 落库），runner 却是 UTC，
    裸 datetime.now() 在北京时间 00:00-08:00 之间会算错一天。
    """
    now = now or datetime.now(BEIJING_TZ)
    monday = now - timedelta(days=now.weekday() + 7)
    return monday.strftime('%Y-%m-%d')


def _load_article_list(path: str) -> List[Dict]:
    """读取一个文献列表文件：index.json 的 {'articles': [...]} 或 ai_relevant.json 的裸数组。

    读不到/格式不对只记一条日志并返回空列表——这里只是取数，绝不能因为某个数据源
    坏掉就让整个周报挂掉。归一化留给调用方，只对真正进周报的那批做。
    """
    if not os.path.exists(path):
        return []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print(f"⚠️ 读取 {path} 失败({type(e).__name__}: {e})，跳过该数据源")
        return []
    if isinstance(data, dict):
        data = data.get('articles') or []
    if not isinstance(data, list):
        print(f"⚠️ {path} 顶层既不是数组也不是 {{'articles': [...]}}，跳过该数据源")
        return []
    return [a for a in data if isinstance(a, dict)]


def _articles_in_window(articles: List[Dict], start_date: str, end_date: str) -> List[Dict]:
    return [a for a in articles if start_date <= (a.get('pub_date') or '') <= end_date]


def _date_span(articles: List[Dict]) -> str:
    dates = [a.get('pub_date') for a in articles if a.get('pub_date')]
    return f"{min(dates)}~{max(dates)}" if dates else "空"


def generate_weekly_summary(week_start: str = None, api_key: str = None,
                            strict_window: bool = False) -> Optional[str]:
    """
    便捷函数：生成周报

    Args:
        week_start: 周开始日期 (YYYY-MM-DD)，默认为上一个已完成周的周一
        api_key: API密钥
        strict_window: 该周连一篇原始文献都没有（整周在留存数据窗口之外）时抛
            WeekOutsideDataWindow，让回填脚本能用退出码区分「这周没有值得收录的论文」
            和「这周根本没有数据、再跑也不可能生成」。默认 False（保持 fail-soft）。

    Returns:
        输出文件路径
    """
    # 确定周开始日期
    if not week_start:
        week_start = default_week_start()
    week_end = (datetime.strptime(week_start, '%Y-%m-%d') + timedelta(days=6)).strftime('%Y-%m-%d')

    # 加载文献数据
    index_path = 'data/index.json'
    articles = _load_article_list(index_path)
    if not articles and not os.path.exists(index_path):
        print(f"⚠️ 未找到 {index_path}，改用长期库")

    # 是否退回到了 data/ai_relevant.json：那是个**更小**的池子（run_optimized_sync 只把
    # 通过 AI4S 与相关性闸门的条目追加进去，且写在 zh/focus 富化之前），实测同一周
    # index.json 1224 篇原始 / 45 篇带 focus_score，ai_relevant.json 只有 922 / 0。
    # 用它重生成会得到一份更薄、且 🎯 区块为空的页面。
    used_fallback = False

    in_window = _articles_in_window(articles, week_start, week_end)
    if not in_window:
        # index.json 被 run_optimized_sync 截断到最新 5000 篇（实测只覆盖约 30 天），
        # 回填历史周时窗口内一篇都取不到，旧代码只会打一句「📭 没有符合条件的文献」，
        # 于是整轮回填全绿、一个页面都没生成，操作者以为归档已经补齐。
        # data/ai_relevant.json 是长期库（run_optimized_sync 就地累加，不截断），回退到它。
        relevant = _load_article_list('data/ai_relevant.json')
        extra = _articles_in_window(relevant, week_start, week_end)
        if extra:
            print(f"♻️ {index_path} 不含 {week_start}~{week_end} 的文献（现覆盖 {_date_span(articles)}），"
                  f"回退到长期库 data/ai_relevant.json，补入 {len(extra)} 篇候选")
            # index.json 在该窗口内是 0 篇，不可能与 extra 重复，直接拼接
            articles = articles + extra
            in_window = extra
            used_fallback = True
        else:
            msg = (f"❌ {week_start}~{week_end} 完全在留存数据窗口之外："
                   f"{index_path} 覆盖 {_date_span(articles)}、"
                   f"data/ai_relevant.json 覆盖 {_date_span(relevant)}，该周一篇原始文献都没有。"
                   f"这不是「本周没有符合条件的文献」——再跑多少次也不可能生成，"
                   f"需要先把原始数据补回来。")
            print(msg)
            if strict_window:
                raise WeekOutsideDataWindow(msg)
            return None

    # 只对真正进入本周窗口的这批做 LaTeX/符号归一化：窗口外的条目一条都不会被渲染，
    # 而 ai_relevant.json 有 1.6 万条，全量归一化白等十几秒
    normalize_articles_inplace(in_window)

    # 生成周报
    summarizer = WeeklySummarizer(api_key)
    summary = summarizer.generate_weekly_summary(articles, week_start)

    if summary['total'] == 0:
        print(f"📭 {week_start}~{week_end} 窗口内有 {len(in_window)} 篇原始文献，"
              f"但没有一篇通过顶刊闸门/关键词/AI 判断，本周不出页面")
        return None

    # 降级重生成绝不能覆盖已有的好页面。backfill-weekly.yml 默认区间覆盖 15 个**已存在**
    # 的周页并且会 git add docs/weekly 强推 main —— 没有这道闸，一次例行回填就会把
    # 2026-03-16(665KB) 这类完整页面换成明显更薄的版本。
    if used_fallback:
        existing = os.path.join('docs/weekly', f"{week_start}.html")
        if os.path.exists(existing):
            print(f"⏭️ {week_start} 页面已存在，且本周数据来自降级来源(ai_relevant.json)，"
                  f"保留现有页面不覆盖。确需重建请先删除 {existing}")
            return None

    return summarizer.save_summary_html(summary)


def sync_weekly_index(weekly_dir: str = 'docs/weekly') -> int:
    """
    根据 docs/weekly 下已有 HTML 文件刷新 index.json，确保周报列表页与文件一致。
    不依赖 API 或 WeeklySummarizer 实例，可在 CI 或本地安全调用。
    返回写入的周报条数。
    """
    n = _write_weekly_index_file(weekly_dir)
    try:
        print(f"✅ 周报索引已同步: {n} 个周报")
    except UnicodeEncodeError:
        print(f"[OK] weekly index synced: {n} entries")
    return n


def main(argv: List[str] = None) -> int:
    """CLI 入口，返回进程退出码。

    退出码 3 = 请求的这一周完全没有原始数据（见 WeekOutsideDataWindow）。
    只有显式指定周（回填）时才会返回 3：定时任务不带参数，绝不能因此变红——
    否则会连带跳过 commit/push 与 deploy 这两步。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    week_start = argv[0] if argv else None
    exit_code = 0
    try:
        generate_weekly_summary(week_start, strict_window=bool(week_start))
    except WeekOutsideDataWindow:
        exit_code = 3
    finally:
        # 每次运行结束都刷新索引，确保周报列表页能显示所有已存在的 HTML（含本次新生成的）
        sync_weekly_index()
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
