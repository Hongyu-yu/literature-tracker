"""发送适合邮件客户端阅读的周报摘要，复用日报的 SMTP 与多收件人机制。"""

from html import escape
import json
import os
from typing import Any, Dict, Iterable, List
from urllib.parse import urlparse

from config import EMAIL_CONFIG
from daily_email import DEFAULT_SITE_BASE
from email_notifier import EmailNotifier
from focus_core import report_sort_key, research_focus_group, research_focus_label
from weekly_summary import default_week_start


def _safe_url(value: Any) -> str:
    url = str(value or "").strip()
    try:
        return escape(url, quote=True) if urlparse(url).scheme in ("http", "https") else "#"
    except Exception:
        return "#"


def _short_text(value: Any, limit: int = 200) -> str:
    compact = " ".join(str(value or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)].rstrip() + "…"


def _multiline(value: Any) -> str:
    return escape(str(value or "").strip()).replace("\n", "<br>")


def _article_key(article: Dict[str, Any]) -> str:
    return str(article.get("id") or article.get("link") or article.get("title") or article.get("title_zh") or "")


def _email_articles(summary: Dict[str, Any]) -> List[Dict[str, Any]]:
    articles: List[Dict[str, Any]] = []
    seen = set()
    groups: Iterable = (
        summary.get("both_articles") or [],
        summary.get("focus_articles") or [],
        summary.get("ferro_articles") or [],
        summary.get("ai_articles") or [],
        summary.get("all_articles") or summary.get("articles") or [],
    )
    for group in groups:
        for article in group:
            if not isinstance(article, dict):
                continue
            key = _article_key(article)
            if not key or key in seen:
                continue
            seen.add(key)
            articles.append(article)
    articles.sort(key=report_sort_key)
    try:
        total_max = max(1, int(os.environ.get("EMAIL_WEEKLY_TOTAL_MAX", "18")))
    except (TypeError, ValueError):
        total_max = 18
    groups = {group: [item for item in articles if research_focus_group(item) == group] for group in range(4)}
    core_max = (total_max * 4 + 8) // 9
    ai_max = total_max * 2 // 9
    magnetic_max = total_max - core_max - ai_max
    selected = groups[0][:core_max] + groups[1][:ai_max] + groups[2][:magnetic_max]
    if len(selected) < total_max:
        selected_ids = {id(item) for item in selected}
        selected.extend(item for item in articles if id(item) not in selected_ids)
    return selected[:total_max]


def _card_articles(articles: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    groups = {group: [item for item in articles if research_focus_group(item) == group] for group in range(4)}
    core_max = (limit * 2 + 1) // 3
    magnetic_max = 1 if limit >= 4 and groups[2] else 0
    ai_max = limit - core_max - magnetic_max
    cards = groups[0][:core_max] + groups[1][:ai_max] + groups[2][:magnetic_max]
    if len(cards) < limit:
        card_ids = {id(item) for item in cards}
        cards.extend(item for item in articles if id(item) not in card_ids)
    return cards[:limit]


def build_weekly_email_html(summary: Dict[str, Any], site_base: str) -> str:
    week_start = str(summary.get("week_start") or "")
    week_end = str(summary.get("week_end") or week_start)
    site_base = (site_base or DEFAULT_SITE_BASE).rstrip("/")
    weekly_url = _safe_url(f"{site_base}/weekly/{week_start}.html")
    all_articles = summary.get("all_articles") or summary.get("articles") or []
    articles = _email_articles(summary)
    try:
        item_max = max(1, int(os.environ.get("EMAIL_WEEKLY_MAX_ITEMS", "6")))
    except (TypeError, ValueError):
        item_max = 6

    cards = []
    card_articles = _card_articles(articles, item_max)
    for number, article in enumerate(card_articles, 1):
        title_en = str(article.get("title_en") or article.get("title") or "").strip()
        title_zh = str(article.get("title_zh") or article.get("headline_zh") or "").strip()
        title = escape(title_zh or title_en or "未命名文献")
        original = (f'<p style="color:#64748b;font-size:12px;line-height:1.6;margin:4px 0 0">{escape(title_en)}</p>'
                    if title_en and title_en.casefold() != title_zh.casefold() and title_zh else "")
        journal = escape(str(article.get("journal") or "来源待补"))
        pub_date = escape(str(article.get("pub_date") or ""))
        meta = " · ".join(x for x in (journal, pub_date) if x)
        focus_label = escape(research_focus_label(article))
        teaser = _short_text(
            article.get("ai_analysis") or article.get("one_sentence_summary")
            or article.get("abstract_zh") or article.get("abstract") or article.get("summary"),
            220,
        )
        relation = _short_text(article.get("focus_relation") or article.get("cross_reason"), 150)
        teaser_html = (f'<p style="color:#475569;font-size:14px;line-height:1.8;margin:10px 0 0">{escape(teaser)}</p>'
                       if teaser else "")
        relation_html = (f'<div style="background:#eef2ff;color:#3730a3;border-radius:8px;padding:10px 12px;'
                         f'font-size:13px;line-height:1.75;margin-top:10px"><strong>研究关联：</strong>{escape(relation)}</div>'
                         if relation else "")
        cards.append(
            '<div style="border:1px solid #e2e8f0;border-radius:12px;padding:16px;margin:0 0 12px;background:#ffffff">'
            '<div style="margin-bottom:8px">'
            f'<span style="display:inline-block;background:#4338ca;color:#ffffff;border-radius:6px;padding:3px 8px;font-size:12px;font-weight:700;margin-right:7px">{number:02d}</span>'
            f'<span style="color:#4f46e5;font-size:12px;font-weight:700">{focus_label}</span>'
            f'<span style="color:#64748b;font-size:12px"> · {meta}</span></div>'
            f'<a href="{_safe_url(article.get("link"))}" style="color:#0f172a;font-size:16px;font-weight:700;line-height:1.6;text-decoration:none">{title}</a>'
            f'{original}{teaser_html}{relation_html}'
            f'<p style="margin:12px 0 0"><a href="{_safe_url(article.get("link"))}" style="color:#4338ca;font-size:13px;font-weight:700;text-decoration:none">阅读论文 →</a></p></div>'
        )
    if not cards:
        cards.append('<p style="color:#64748b;line-height:1.8">本周暂无可展示的文献，完整说明请查看周报页面。</p>')

    insights = []
    for label, key, color in (("本周概览", "overview", "#4f46e5"), ("研究趋势", "trends", "#0f766e"), ("后续展望", "outlook", "#b45309")):
        text = summary.get(key)
        if not text:
            continue
        insights.append(
            f'<div style="margin:0 0 10px;padding:12px 14px;background:#f8fafc;border-left:3px solid {color};border-radius:0 8px 8px 0">'
            f'<div style="font-size:12px;font-weight:700;color:{color};margin-bottom:5px">{label}</div>'
            f'<p style="font-size:14px;line-height:1.85;color:#334155;margin:0">{_multiline(text)}</p></div>'
        )
    if not insights:
        insights.append('<p style="color:#64748b">本周概览暂未生成，请查看完整周报。</p>')

    compact_rows = []
    card_ids = {id(article) for article in card_articles}
    for article in (item for item in articles if id(item) not in card_ids):
        title = _short_text(article.get("title_zh") or article.get("title") or article.get("title_en") or "未命名文献", 70)
        journal = _short_text(article.get("journal") or "", 22)
        journal_html = f' · {escape(journal)}' if journal else ""
        label = escape(research_focus_label(article))
        compact_rows.append(
            '<li style="margin:3px 0">'
            f'<span style="color:#4f46e5">[{label}]</span> '
            f'<a href="{_safe_url(article.get("link"))}">{escape(title)}</a>{journal_html}</li>'
        )
    try:
        max_html_bytes = max(20000, int(os.environ.get("EMAIL_MAX_HTML_BYTES", "90000")))
    except (TypeError, ValueError):
        max_html_bytes = 90000
    stats = (
        ("收录文献", len(all_articles)),
        ("交叉研究", len(summary.get("both_articles") or [])),
        ("磁性 / 铁电", len(summary.get("ferro_articles") or [])),
        ("AI 专题", len(summary.get("ai_articles") or [])),
    )
    cells = []
    for label, value in stats:
        cells.append(
            f'<td width="50%" style="width:50%;padding:6px"><div style="background:#f8fafc;border-radius:8px;padding:12px;text-align:center">'
            f'<div style="font-size:20px;font-weight:700;color:#4338ca">{value}</div>'
            f'<div style="font-size:12px;color:#64748b;margin-top:3px">{label}</div></div></td>'
        )
    stat_rows = f'<tr>{"".join(cells[:2])}</tr><tr>{"".join(cells[2:])}</tr>'

    def render(rows):
        hidden = len(compact_rows) - len(rows)
        directory = ""
        if compact_rows:
            if hidden:
                note = f"为控制邮件体积，其余 {hidden} 篇请见完整周报。"
            else:
                note = f"精选 {len(articles)} 篇；前 {min(item_max, len(articles))} 篇附解读，其余为紧凑标题目录。"
            directory = (
                '<div style="margin-top:22px;border-top:1px solid #e2e8f0;padding-top:16px">'
                f'<h2 style="font-size:16px;color:#0f172a;margin:0 0 5px">更多重点文献 · {len(articles)} 篇</h2>'
                f'<p style="color:#64748b;font-size:12px;line-height:1.7;margin:0 0 8px">{note}</p>'
                f'<ol start="{item_max + 1}" style="padding-left:24px;margin:0;font-size:12px;line-height:1.55;color:#334155">{"".join(rows)}</ol></div>'
            )
        return (
            '<!doctype html><html lang="zh-CN"><body style="margin:0;padding:0;background:#f1f5f9;color:#1e293b;'
            'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'Microsoft YaHei\',Arial,sans-serif">'
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;background:#f1f5f9"><tr>'
            '<td align="center" style="padding:20px 10px"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" '
            'style="width:100%;max-width:640px;border-collapse:separate;border-spacing:0">'
            '<tr><td style="background:#4338ca;color:#ffffff;padding:24px 22px;border-radius:16px 16px 0 0">'
            '<div style="font-size:11px;letter-spacing:1.6px;color:#c7d2fe;font-weight:700">AI × SCIENCE WEEKLY</div>'
            '<h1 style="font-size:24px;line-height:1.4;margin:7px 0 4px">文献追踪周报</h1>'
            f'<div style="font-size:14px;color:#e0e7ff">{escape(week_start)} 至 {escape(week_end)}</div></td></tr>'
            '<tr><td style="background:#ffffff;padding:18px;border-radius:0 0 16px 16px">'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="border-collapse:separate;border-spacing:0;margin-bottom:18px">{stat_rows}</table>'
            '<h2 style="font-size:17px;color:#0f172a;margin:20px 0 12px">本周速览</h2>'
            f'{"".join(insights)}'
            '<h2 style="font-size:17px;color:#0f172a;margin:26px 0 4px;padding-bottom:8px;border-bottom:2px solid #e0e7ff">本周重点论文</h2>'
            '<p style="color:#4f46e5;font-size:12px;margin:0 0 12px">AI 原子势 / AI 电子结构优先，其次是 AI4Science 与磁性凝聚态</p>'
            f'{"".join(cards)}{directory}'
            '<div style="text-align:center;border-top:1px solid #e2e8f0;margin-top:24px;padding-top:22px">'
            f'<a href="{weekly_url}" style="display:inline-block;background:#4338ca;color:#ffffff;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:700;font-size:14px">查看完整周报</a>'
            '<p style="color:#64748b;font-size:12px;line-height:1.7;margin:14px 0 0">完整周报包含全部分区、作者信息与中英文摘要。</p>'
            '</div></td></tr></table></td></tr></table></body></html>'
        )

    visible_rows = compact_rows
    while True:
        html = render(visible_rows)
        size = len(html.encode("utf-8"))
        if size <= max_html_bytes or not visible_rows:
            return html
        sample = visible_rows[:50]
        average_row_bytes = max(1, sum(len(row.encode("utf-8")) for row in sample) // len(sample))
        drop = max(1, (size - max_html_bytes) // average_row_bytes + 1)
        visible_rows = visible_rows[:-drop] if drop < len(visible_rows) else []


def send_weekly_email(week_start: str | None = None, *, html_path: str | None = None,
                      site_base: str | None = None) -> bool:
    if str(os.environ.get("EMAIL_ENABLED", "1")).strip().lower() in ("0", "false", "no", "off"):
        print("⏭️ 每周邮件已关闭(EMAIL_ENABLED=0)")
        return False
    week_start = week_start or default_week_start()
    html_path = html_path or os.path.join("docs", "weekly", f"{week_start}.html")
    config = EMAIL_CONFIG or {}
    recipients = config.get("recipients") or ([config["recipient"]] if config.get("recipient") else [])
    recipients = [str(x).strip() for x in recipients if str(x or "").strip()]
    if not recipients:
        print("⏭️ 每周邮件跳过：未配置收件人(EMAIL_RECIPIENTS)")
        return False

    site_base = (site_base or os.environ.get("SITE_BASE_URL") or DEFAULT_SITE_BASE).rstrip("/")
    summary_path = os.path.splitext(html_path)[0] + ".json"
    try:
        with open(summary_path, encoding="utf-8") as f:
            summary = json.load(f)
        if not isinstance(summary, dict):
            raise ValueError("周报摘要不是 JSON 对象")
        html = build_weekly_email_html(summary, site_base)
    except (OSError, ValueError) as exc:
        print(f"⚠️ 周报邮件摘要不可用，回退完整 HTML: {summary_path}: {exc}")
        try:
            with open(html_path, encoding="utf-8") as f:
                html = f.read()
        except OSError as html_exc:
            print(f"⚠️ 每周邮件跳过：{html_path}: {html_exc}")
            return False
        html = html.replace('href="../', f'href="{site_base}/').replace('src="../', f'src="{site_base}/')

    notifier = EmailNotifier(
        smtp_server=config.get("smtp_server") or "smtp.qq.com",
        smtp_port=int(config.get("smtp_port") or 465),
        sender_email=config.get("sender_email") or "",
        sender_password=config.get("sender_password") or "",
    )
    delivered = notifier.send_html_multi(recipients, f"🔬 文献追踪周报 · {week_start}", html)
    return bool(delivered)


if __name__ == "__main__":
    import sys
    raise SystemExit(0 if send_weekly_email(sys.argv[1] if len(sys.argv) > 1 else None) else 1)
