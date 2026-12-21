"""Rich daily-report email adapter with per-day delivery deduplication."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import json
import os
import re
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

from config import EMAIL_CONFIG
from email_notifier import EmailNotifier
from focus_core import classify_taxonomy, report_sort_key, research_focus_group, research_focus_label
from focus_filter import is_magnetic
from cross_relevance import effective_cross_score, is_cross_item
from link_utils import normalize_link
from research_context import byline_parts, card_sections, pick_summary
from text_normalizer import strip_announce_prefix

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


DEFAULT_SITE_BASE = "https://hongyu-yu.github.io/literature-tracker"

_DOI_RE = re.compile(r"(10\.\d{4,9}/[^\s\"'<>?#]+)")

# 信息图五要素里可当邮件亮点用的中文字段（按优先级）
_APS_HIGHLIGHT_KEYS = ("关键结果", "研究问题")


def _doi_key(link: Any) -> str:
    """同一篇论文在不同数据源里链接形态不同：APS 侧只有裸 doi(→ https://doi.org/10.1103/x)，
    RSS 侧是 http://link.aps.org/doi/10.1103/x，按原串比对永远不相等 → 同一篇会出现两张卡片。
    含 DOI 的链接一律折算成 doi:<小写 doi> 作为去重键，其余原样返回。
    规则与 generate_daily_pages._dedup_key 保持一致（那边是页面侧的同一份去重）。"""
    s = str(link or "").strip()
    if not s:
        return ""
    m = _DOI_RE.search(s)
    return f"doi:{m.group(1).rstrip('/.').lower()}" if m else s


def _safe_url(value: Any) -> str:
    url = str(value or "").strip()
    try:
        return escape(url, quote=True) if urlparse(url).scheme in ("http", "https") else "#"
    except Exception:
        return "#"


def _items(summary: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = summary.get("daily_articles") or summary.get("full_list") or summary.get("summaries") or []
    items = [item for item in raw if isinstance(item, dict)]
    return sorted(items, key=lambda item: (report_sort_key(item), item.get("_tier", 2)))


def _split_sections(items: List[Dict[str, Any]], item_max: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """AI 交叉与目标领域的全文精读进入主区；无交叉日不提升普通论文。"""
    main, other = [], []
    for item in items:
        targeted_deep = item.get("_tier") == 0 and research_focus_group(item) <= 2
        (main if targeted_deep or is_cross_item(item) else other).append(item)
    return main, other, False


def _image_url(item: Dict[str, Any], site_base: str) -> str:
    poster = item.get("poster") if isinstance(item.get("poster"), dict) else {}
    image = str(item.get("image") or poster.get("image") or "").strip()
    if not image:
        return ""
    if image.startswith(("http://", "https://")):
        return _safe_url(image)
    path = image.removeprefix("docs/").lstrip("/")
    return _safe_url(f"{site_base.rstrip('/')}/{path}")


def _short_text(value: Any, limit: int = 160) -> str:
    compact = " ".join(str(value or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)].rstrip() + "…"


def _compact_list(items: List[Dict[str, Any]], color: str) -> str:
    rows = []
    for item in items:
        title = _short_text(item.get("title_zh") or item.get("title") or item.get("title_en") or "未命名文献", 110)
        journal = _short_text(item.get("journal") or "", 45)
        journal_html = f'<span style="color:#64748b;font-size:12px"> · {escape(journal)}</span>' if journal else ""
        rows.append(
            '<li style="margin:0;padding:6px 0;border-bottom:1px solid #edf2f7;line-height:1.6">'
            f'<a href="{_safe_url(item.get("link"))}" style="color:{color};text-decoration:none">{escape(title)}</a>'
            f'{journal_html}</li>'
        )
    return f'<ul style="list-style:none;padding:0;margin:0;font-size:13px">{"".join(rows)}</ul>'


def build_daily_email_html(summary: Dict[str, Any], day_str: str, site_base: str) -> Tuple[str, str]:
    subject = f"📚 每日文献日报 · {day_str}"
    site_base = (site_base or DEFAULT_SITE_BASE).rstrip("/")
    daily_url = _safe_url(f"{site_base}/daily/{day_str}.html")
    items = _items(summary or {})
    try:
        poster_max = max(0, int(os.environ.get("EMAIL_POSTER_MAX", "2")))
    except (TypeError, ValueError):
        poster_max = 2
    try:
        item_max = max(1, int(os.environ.get("EMAIL_MAX_ITEMS", "6")))
    except (TypeError, ValueError):
        item_max = 6
    try:
        magnetic_max = max(0, int(os.environ.get("EMAIL_MAGNETIC_MAX", "6")))
    except (TypeError, ValueError):
        magnetic_max = 6
    try:
        ai_compact_max = max(0, int(os.environ.get("EMAIL_AI_COMPACT_MAX", "6")))
        magnetic_compact_max = max(0, int(os.environ.get("EMAIL_MAGNETIC_COMPACT_MAX", "6")))
        other_max = max(0, int(os.environ.get("EMAIL_OTHER_MAX", "4")))
    except (TypeError, ValueError):
        ai_compact_max, magnetic_compact_max, other_max = 6, 6, 4
    main_items, other_items, promoted = _split_sections(items, item_max)
    magnetic_items = [item for item in other_items if is_magnetic(item)]
    magnetic_ids = {id(item) for item in magnetic_items}
    other_items = [item for item in other_items if id(item) not in magnetic_ids]

    cards = []
    posters = 0
    for number, item in enumerate(main_items[:item_max], 1):
        sec = card_sections(item)
        title_en = str(item.get("title_en") or item.get("title") or "").strip()
        main_title = sec["headline"] or str(item.get("title_zh") or "").strip() or title_en or "未命名文献"
        title = escape(main_title)
        orig_html = (f'<p style="color:#64748b;font-size:12px;line-height:1.6;margin:4px 0 0">原题：{escape(title_en)}</p>'
                     if title_en and title_en.casefold() != main_title.casefold() else "")
        bp = byline_parts(item)
        src = "，".join(x for x in (bp["source"], bp["date"]) if x) + (f'（{bp["fetched"]}）' if bp["fetched"] else "")
        byline = "".join(x for x in ((f'作者：{bp["authors"]}。' if bp["authors"] else ""), src) if x)
        byline_html = (f'<p style="color:#64748b;font-size:12px;line-height:1.65;margin:8px 0 0">{escape(byline)}</p>'
                       if byline else "")
        full_zh = strip_announce_prefix(item.get("abstract_zh_full") or item.get("abstract_zh") or "")
        if not _CJK_RE.search(full_zh):
            full_zh = ""
        lede = sec["lede"] or ("" if full_zh else pick_summary(item))
        link = _safe_url(item.get("link"))
        category = escape(classify_taxonomy(item))
        focus_label = escape(research_focus_label(item))
        score = effective_cross_score(item)
        image = _image_url(item, site_base)
        image_html = ""
        if image and posters < poster_max:
            posters += 1
            image_html = (f'<a href="{link}" style="display:block;margin:14px 0">'
                          f'<img src="{image}" width="560" alt="{title} 海报" '
                          'style="display:block;width:100%;max-width:560px;height:auto;border-radius:10px;border:1px solid #e2e8f0"></a>')
        lede_html = (f'<div style="line-height:1.8;margin:14px 0 0;padding:12px 14px;background:#fffbeb;border-left:3px solid #f59e0b;border-radius:0 8px 8px 0;font-size:14px">'
                     f'<strong style="color:#b45309">💡 导读</strong><br>{escape(lede)}</div>') if lede else ""
        abstract_html = (f'<div style="line-height:1.85;color:#475569;font-size:14px;margin:12px 0 0">'
                         f'<strong style="color:#334155">📄 摘要（中文翻译）</strong><br>{escape(full_zh)}</div>') if full_zh else ""
        rel_rows = []
        if sec["relation"]:
            rel_rows.append(f'<div><strong>关联：</strong>{escape(sec["relation"])}</div>')
        if sec["inspiration"]:
            rel_rows.append(f'<div style="margin-top:6px"><strong>启发：</strong>{escape(sec["inspiration"])}</div>')
        reason_html = (
            '<div style="line-height:1.8;color:#3730a3;background:#eef2ff;padding:12px 14px;'
            'border-radius:8px;margin:12px 0 0;font-size:14px"><div style="font-weight:700;margin-bottom:5px">'
            f'🔗 与我们工作的关联与启发</div>{"".join(rel_rows)}</div>'
        ) if rel_rows else ""
        cards.append(
            '<div style="border:1px solid #e2e8f0;border-radius:12px;padding:18px;margin:0 0 16px;background:#ffffff">'
            '<div style="margin:0 0 10px">'
            f'<span style="display:inline-block;background:#4338ca;color:#ffffff;border-radius:6px;padding:3px 8px;font-size:12px;font-weight:700;margin-right:6px">{number:02d}</span>'
            f'<span style="color:#4f46e5;font-weight:700;font-size:12px">{focus_label} · 相关度 {score:.0f}/10 · {category}</span></div>'
            f'<h2 style="font-size:18px;line-height:1.55;color:#0f172a;margin:0">{title}</h2>{orig_html}{byline_html}{image_html}'
            f'{lede_html}{abstract_html}{reason_html}'
            f'<p style="margin:16px 0 0"><a href="{link}" style="color:#4338ca;font-weight:700;text-decoration:none">阅读原文 →</a></p></div>'
        )
    empty_text = "今日暂无目标方向文献。" if not items else "今日暂无 AI 重点论文，磁性与其他文献见下方目录。"
    content = "".join(cards) if cards else f'<p style="padding:20px;color:#64748b">{empty_text}</p>'
    if cards:
        content = ('<h2 style="font-size:17px;color:#0f172a;margin:26px 0 12px;padding-bottom:8px;border-bottom:2px solid #e0e7ff">'
                   'AI for Physics / Materials / Chemistry 重点</h2>'
                   '<p style="color:#4f46e5;font-size:12px;margin:-4px 0 12px">AI 原子势与 AI 电子结构优先</p>') + content
    main_rest_all = main_items[item_max:]
    main_rest = main_rest_all[:ai_compact_max]
    if main_rest:
        hidden = len(main_rest_all) - len(main_rest)
        note = f"再展示 {len(main_rest)} 篇标题与期刊" + (f"；其余 {hidden} 篇见完整日报。" if hidden else "。")
        content += (
            '<div style="margin-top:20px;border-top:1px solid #e2e8f0;padding-top:16px">'
            f'<h3 style="font-size:15px;color:#334155;margin:0 0 5px">更多 AI 交叉文献（{len(main_rest_all)} 篇）</h3>'
            f'<p style="color:#64748b;font-size:12px;margin:0 0 8px">{note}</p>'
            f'{_compact_list(main_rest, "#4338ca")}</div>'
        )

    # 非 AI 磁性文献独立展示，标题下补一句中文导读，便于不点链接也能判断价值。
    magnetic_html = ""
    if magnetic_items:
        rows = []
        for it in magnetic_items[:magnetic_max]:
            title = escape(str(it.get("title_zh") or it.get("title") or it.get("title_en") or "未命名文献"))
            journal = escape(str(it.get("journal") or "期刊信息待补"))
            teaser = _short_text(it.get("one_sentence_summary") or pick_summary(it), 140)
            teaser_html = f'<p style="color:#57534e;font-size:13px;line-height:1.7;margin:5px 0 0">{escape(teaser)}</p>' if teaser else ""
            rows.append(
                '<div style="padding:11px 0;border-bottom:1px solid #fed7aa">'
                f'<a href="{_safe_url(it.get("link"))}" style="color:#7c2d12;font-size:14px;font-weight:700;line-height:1.6;text-decoration:none">{title}</a>'
                f'<p style="color:#9a3412;font-size:12px;margin:3px 0 0">{journal}</p>{teaser_html}</div>'
            )
        magnetic_rest_all = magnetic_items[magnetic_max:]
        magnetic_rest = magnetic_rest_all[:magnetic_compact_max]
        compact = ""
        if magnetic_rest:
            hidden = len(magnetic_rest_all) - len(magnetic_rest)
            note = f"更多磁性文献（{len(magnetic_rest_all)} 篇）" + (f"，其余 {hidden} 篇见完整日报" if hidden else "")
            compact = (
                f'<p style="color:#9a3412;font-size:12px;margin:12px 0 5px">{note}</p>'
                f'{_compact_list(magnetic_rest, "#7c2d12")}'
            )
        magnetic_html = (
            '<div style="border:1px solid #fed7aa;background:#fff7ed;border-radius:12px;margin-top:26px;padding:16px 18px">'
            f'<h3 style="font-size:17px;color:#7c2d12;margin:0 0 4px">🧲 磁性重要文献（非 AI） · {len(magnetic_items)} 篇</h3>'
            '<p style="color:#9a3412;font-size:12px;margin:0 0 6px">优先展示磁性、自旋与磁电研究；重点条目附一句话导读。</p>'
            f'{"".join(rows)}{compact}</div>'
        )

    other_html = ""
    if other_items and other_max:
        visible_other = other_items[:other_max]
        other_html = (
            '<div style="border-top:1px solid #e2e8f0;margin-top:26px;padding-top:18px">'
            f'<h3 style="font-size:16px;color:#334155;margin:0 0 6px">其他相关文献 · 展示 {len(visible_other)}/{len(other_items)} 篇</h3>'
            '<p style="color:#64748b;font-size:12px;margin:0 0 10px">仅保留少量标题目录，其余请见完整日报。</p>'
            f'{_compact_list(visible_other, "#334155")}</div>'
        )

    overview_raw = str((summary or {}).get("overview") or f"今日收录 {len(items)} 篇重点文献。")
    if (summary or {}).get("generated_by") == "fallback":
        # AI 没跑成的日子 overview 是 fallback_summary 的固定句子（每天一字不差），不如直说
        overview_raw = "AI 摘要服务今日不可用，中文标题与摘要为机器翻译。"
    overview = escape(overview_raw)
    n_cross = len(main_items)
    tally = (f"共 {len(items)} 篇，今日没有 AI×科学交叉方向的文献"
             if promoted or not main_items else
             f"共 {len(items)} 篇，其中 AI×物理/材料/化学交叉 {n_cross} 篇")
    if magnetic_items:
        tally += f"，非 AI 磁性 {len(magnetic_items)} 篇"
    html = (
        '<!doctype html><html lang="zh-CN"><body style="margin:0;padding:0;background:#f1f5f9;color:#1e293b;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'Microsoft YaHei\',Arial,sans-serif">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;background:#f1f5f9"><tr>'
        '<td align="center" style="padding:20px 10px">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;max-width:640px;border-collapse:separate;border-spacing:0">'
        '<tr><td style="background:#4338ca;color:#ffffff;padding:24px 22px;border-radius:16px 16px 0 0">'
        '<div style="font-size:11px;letter-spacing:1.6px;color:#c7d2fe;font-weight:700">LITERATURE DAILY</div>'
        f'<h1 style="font-size:24px;line-height:1.4;margin:7px 0 4px">📚 每日文献日报</h1>'
        f'<div style="font-size:14px;color:#e0e7ff">{escape(day_str)}</div></td></tr>'
        '<tr><td style="background:#ffffff;padding:20px 18px;border-radius:0 0 16px 16px">'
        '<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px">'
        '<div style="font-size:12px;color:#4f46e5;font-weight:700;margin-bottom:6px">今日速览</div>'
        f'<p style="font-size:14px;line-height:1.8;margin:0">{overview}</p>'
        f'<p style="font-size:12px;line-height:1.7;color:#64748b;margin:8px 0 0">{tally}</p></div>'
        f'{content}{magnetic_html}{other_html}'
        '<div style="text-align:center;border-top:1px solid #e2e8f0;margin-top:28px;padding-top:22px">'
        f'<a href="{daily_url}" style="display:inline-block;background:#4338ca;color:#ffffff;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:700;font-size:14px">查看完整图文日报</a>'
        '<p style="color:#64748b;font-size:12px;line-height:1.6;margin:14px 0 0">邮件聚焦 AI 原子势、AI 电子结构与磁性凝聚态；其余文献请进入完整日报查看。</p>'
        '</div></td></tr></table></td></tr></table></body></html>'
    )
    return subject, html


def _aps_highlight(poster: Dict[str, Any]) -> str:
    """APS 记录没有 one_sentence_summary/abstract_zh，pick_summary 只能退回英文 abstract，
    而 APS 的 abstract 以 'Author(s): …' 作者串开头，截断后基本只剩人名。
    信息图五要素里已经有现成的中文结论，直接拿来当亮点。"""
    elements = poster.get("elements") if isinstance(poster.get("elements"), dict) else {}
    for key in _APS_HIGHLIGHT_KEYS:
        text = " ".join(str(elements.get(key) or "").split())
        if text:
            return text if len(text) <= 160 else text[:160].rstrip() + "…"
    return ""


def _merge_aps_items(items: List[Dict[str, Any]], day_str: str) -> List[Dict[str, Any]]:
    """把 data/aps_<date>.json 的 APS 全文精读并进邮件条目——即页面 build_unified_items 里的 tier0。
    这些是当天分析最深、几乎唯一带信息图的论文，但它们不在 sidecar 的 full_list 里，
    此前邮件一篇都看不到，连标题栏的「共 N 篇」都少算。
    文件缺失/损坏 → 原样返回，邮件照发（只发常规列表）。"""
    path = os.path.join("data", f"aps_{day_str}.json")
    if not os.path.exists(path):
        return items
    try:
        with open(path, encoding="utf-8") as f:
            records = json.load(f)
        if not isinstance(records, list):
            raise ValueError(f"期望 list，实际是 {type(records).__name__}")
    except Exception as exc:
        print(f"⚠️ APS 精读并入邮件失败({path})，本次只发常规列表: {exc}")
        return items
    indexed: Dict[str, Dict[str, Any]] = {}
    for item in items:
        key = _doi_key(item.get("link"))
        if key:
            indexed.setdefault(key, item)
    added: List[Dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        poster = record.get("poster") if isinstance(record.get("poster"), dict) else {}
        image = record.get("image") or poster.get("image")
        if not (record.get("deep_analysis") or image):
            continue  # 无富化 → 跳过（与页面一致；APS 不在 full_list，不会丢可展示内容）
        link = normalize_link(str(record.get("link") or record.get("doi") or "").strip())
        key = _doi_key(link)
        target = indexed.get(key) if key else None
        if target is None:
            # RSS 侧没有这一篇：整条并入，标题/摘要/海报都取自 APS 记录
            target = dict(record)
            target["link"] = link
            added.append(target)
            if key:
                indexed[key] = target
        target["_tier"] = 0
        # 下面一律只补空缺，绝不覆盖 full_list 里已经富化好的中文内容
        if image and not target.get("image"):
            target["image"] = image
        if poster.get("title_zh") and not target.get("title_zh"):
            target["title_zh"] = poster["title_zh"]
        if not any(str(target.get(k) or "").strip()
                   for k in ("one_sentence_summary", "abstract_zh", "abstract_zh_full")):
            highlight = _aps_highlight(poster)
            if highlight:
                target["one_sentence_summary"] = highlight
    if added:
        print(f"📖 APS 全文精读并入日报邮件: {len(added)} 篇")
    return added + items


def _with_enrichment(summary: Dict[str, Any], day_str: str) -> Dict[str, Any]:
    copied = dict(summary or {})
    key = "daily_articles" if copied.get("daily_articles") else "full_list" if copied.get("full_list") else "summaries"
    items = [dict(item) for item in copied.get(key, []) if isinstance(item, dict)]
    try:
        with open(os.path.join("data", f"arxiv_core_{day_str}.json"), encoding="utf-8") as f:
            records = json.load(f)
        if isinstance(records, dict):
            records = records.get("items", [])
        enrich = {normalize_link(str(record.get("link") or "")): record for record in records if isinstance(record, dict)}
        for item in items:
            record = enrich.get(normalize_link(str(item.get("link") or "")), {})
            poster = record.get("poster") if isinstance(record.get("poster"), dict) else {}
            image = record.get("image") or poster.get("image")
            if image and not item.get("image"):
                item["image"] = image
    except Exception:
        pass
    copied[key] = _merge_aps_items(items, day_str)
    return copied


def send_daily_email(summary: Dict[str, Any], day_str: str, *, sent_path: str = "data/email_sent.json",
                     site_base: str | None = None) -> bool:
    if str(os.environ.get("EMAIL_ENABLED", "1")).strip().lower() in ("0", "false", "no", "off"):
        print("⏭️ 每日邮件已关闭(EMAIL_ENABLED=0)")
        return False
    config = EMAIL_CONFIG or {}
    if not str(config.get("sender_email") or "").strip() or not str(config.get("sender_password") or "").strip():
        print("⏭️ 每日邮件跳过：未配置 EMAIL_SENDER/EMAIL_PASSWORD")
        return False
    recipients = config.get("recipients") or ([config["recipient"]] if config.get("recipient") else [])
    recipients = [str(x).strip() for x in recipients if str(x or "").strip()]
    if not recipients:
        print("⏭️ 每日邮件跳过：未配置收件人(EMAIL_RECIPIENTS)")
        return False
    try:
        with open(sent_path, encoding="utf-8") as f:
            sent = json.load(f)
        if not isinstance(sent, dict):
            sent = {}
    except Exception:
        sent = {}
    # 防重标记按收件人粒度记录：{day: {recipient: iso}}。
    # 兼容旧的扁平格式 {day: iso}——那时只有单个收件人，视为该收件人已发。
    day_marker = sent.get(day_str)
    if isinstance(day_marker, dict):
        already = set(day_marker)
    elif day_marker:
        already = set(recipients[:1])
    else:
        already = set()
    pending = [addr for addr in recipients if addr not in already]
    if not pending:
        print(f"⏭️ 每日邮件已发送过: {day_str} ({len(already)} 个收件人)")
        return True
    summary = _with_enrichment(summary, day_str)
    subject, html = build_daily_email_html(summary, day_str, site_base or os.environ.get("SITE_BASE_URL") or DEFAULT_SITE_BASE)
    notifier = EmailNotifier(
        smtp_server=config.get("smtp_server") or "smtp.qq.com",
        smtp_port=int(config.get("smtp_port") or 465),
        sender_email=config.get("sender_email") or "",
        sender_password=config.get("sender_password") or "",
    )
    delivered = notifier.send_html_multi(pending, subject, html)
    if not delivered:
        return False
    failed = [addr for addr in pending if addr not in delivered]
    if failed:
        # 未标记的地址下次运行会被重新纳入 pending，实现按收件人补发
        print(f"⚠️ {len(failed)} 个收件人未送达，下次运行将补发: {', '.join(failed)}")
    try:
        os.makedirs(os.path.dirname(sent_path) or ".", exist_ok=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        marker = dict(day_marker) if isinstance(day_marker, dict) else {}
        if day_marker and not isinstance(day_marker, dict):
            marker[recipients[0]] = day_marker  # 迁移旧的扁平格式
        for addr in delivered:
            marker[addr] = now_iso
        sent[day_str] = marker
        with open(sent_path, "w", encoding="utf-8") as f:
            json.dump(sent, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        print(f"⚠️ 邮件已发送但防重标记写入失败: {exc}")
    return True
