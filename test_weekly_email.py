import json
import os
import tempfile
from email import message_from_string
from email.header import decode_header, make_header
from unittest import mock

import weekly_email


def _config():
    return {
        "recipients": ["one@example.com", "two@example.com"],
        "smtp_server": "smtp.qq.com",
        "smtp_port": 465,
        "sender_email": "sender@qq.com",
        "sender_password": "test-secret",
    }


def test_send_weekly_email_uses_existing_html_and_all_recipients():
    root = tempfile.mkdtemp()
    path = os.path.join(root, "weekly.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write('<html><head><link href="../style.css"></head><body>本周磁性进展</body></html>')
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    with mock.patch.object(weekly_email, "EMAIL_CONFIG", _config()), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp) as smtp_ssl:
        assert weekly_email.send_weekly_email("2026-12-14", html_path=path, site_base="https://example.test")
    assert smtp_ssl.call_count == 1
    assert smtp.sendmail.call_count == 2
    for call, recipient in zip(smtp.sendmail.call_args_list, _config()["recipients"]):
        assert call.args[1] == recipient
        message = call.args[2]
        parsed = message_from_string(message)
        assert str(make_header(decode_header(parsed["Subject"]))) == "🔬 文献追踪周报 · 2026-12-14"
        html_part = next(part for part in parsed.walk() if part.get_content_type() == "text/html")
        body = html_part.get_payload(decode=True).decode(html_part.get_content_charset())
        assert "本周磁性进展" in body
        assert 'href="https://example.test/style.css"' in body


def test_send_weekly_email_uses_readable_email_template_when_summary_exists():
    root = tempfile.mkdtemp()
    path = os.path.join(root, "weekly.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write('<html><head><script>bad()</script></head><body>网页导航不应进入邮件</body></html>')
    summary = {
        "week_start": "2026-12-14",
        "week_end": "2026-12-20",
        "overview": "本周关注机器学习势与磁性材料。",
        "trends": "等变模型持续发展。",
        "outlook": "关注多尺度模拟。",
        "all_articles": [{"id": "p1"}],
        "both_articles": [{
            "id": "p1",
            "title": "Neural potential for magnetic materials",
            "title_zh": "面向磁性材料的神经网络势",
            "journal": "Nature",
            "pub_date": "2026-12-15",
            "link": "https://example.test/paper",
            "ai_analysis": "提出可迁移的磁性体系势能面模型。",
            "cross_reason": "与机器学习势和磁性研究直接相关。",
        }],
        "ferro_articles": [],
        "ai_articles": [],
    }
    with open(os.path.join(root, "weekly.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False)
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    with mock.patch.object(weekly_email, "EMAIL_CONFIG", _config()), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp):
        assert weekly_email.send_weekly_email("2026-12-14", html_path=path, site_base="https://example.test")
    message = message_from_string(smtp.sendmail.call_args.args[2])
    html_part = next(part for part in message.walk() if part.get_content_type() == "text/html")
    body = html_part.get_payload(decode=True).decode(html_part.get_content_charset())
    assert "本周速览" in body and "重点论文" in body
    assert "面向磁性材料的神经网络势" in body
    assert "研究关联" in body and "与机器学习势和磁性研究直接相关" in body
    assert "max-width:640px" in body and 'role="presentation"' in body
    assert "https://example.test/weekly/2026-12-14.html" in body
    assert "<script" not in body and "网页导航不应进入邮件" not in body


def test_weekly_email_lists_selected_articles_as_compact_directory():
    articles = [{
        "id": f"p{i}", "title_zh": f"文献 {i}", "title": f"Paper {i}",
        "journal": "Nature", "link": f"https://example.test/p{i}",
    } for i in range(6)]
    summary = {"week_start": "2026-12-14", "week_end": "2026-12-20", "all_articles": articles}
    with mock.patch.dict(os.environ, {"EMAIL_WEEKLY_MAX_ITEMS": "2"}):
        html = weekly_email.build_weekly_email_html(summary, "https://example.test")
    assert "更多重点文献 · 6 篇" in html
    assert "精选 6 篇" in html
    for i in range(6):
        assert f"文献 {i}" in html


def test_weekly_email_total_cap_prioritizes_ai_potentials_and_electronic_structure():
    articles = [{
        "id": f"ordinary-{i}", "title": f"General physics paper {i}",
        "journal": "Nature", "link": f"https://example.test/o{i}",
    } for i in range(30)]
    articles.extend([
        {"id": "potential", "title": "Machine learning interatomic potential for alloys",
         "journal": "arXiv", "link": "https://example.test/potential"},
        {"id": "hamiltonian", "title": "Equivariant neural network for electronic Hamiltonians",
         "journal": "arXiv", "link": "https://example.test/hamiltonian"},
    ])
    summary = {"week_start": "2026-12-14", "week_end": "2026-12-20", "all_articles": articles}
    with mock.patch.dict(os.environ, {"EMAIL_WEEKLY_TOTAL_MAX": "6", "EMAIL_WEEKLY_MAX_ITEMS": "2"}):
        html = weekly_email.build_weekly_email_html(summary, "https://example.test")
    assert "AI 原子势" in html and "AI 电子结构" in html
    assert html.index("Machine learning interatomic potential") < html.index("General physics paper 0")
    assert "General physics paper 29" not in html


def test_weekly_email_reserves_room_for_other_ai_and_magnetic_papers():
    core = [{"id": f"c{i}", "title": f"Machine learning potential {i}", "link": f"https://e/c{i}"} for i in range(20)]
    other_ai = [{"id": f"a{i}", "title": f"Machine learning for catalytic adsorption {i}", "link": f"https://e/a{i}"} for i in range(10)]
    magnetic = [{"id": f"m{i}", "title": f"Antiferromagnetic order {i}", "link": f"https://e/m{i}"} for i in range(10)]
    summary = {"week_start": "2026-12-14", "all_articles": core + other_ai + magnetic}
    selected = weekly_email._email_articles(summary)
    cards = weekly_email._card_articles(selected, 6)
    assert [sum(weekly_email.research_focus_group(item) == group for item in selected) for group in range(3)] == [8, 4, 6]
    assert [sum(weekly_email.research_focus_group(item) == group for item in cards) for group in range(3)] == [4, 1, 1]


def test_weekly_email_compact_directory_respects_html_byte_budget():
    articles = [{
        "id": f"p{i}", "title_zh": f"磁性材料与机器学习文献 {i} " + "长标题" * 12,
        "title": f"Paper {i}", "journal": "Nature Physics",
        "link": f"https://example.test/p{i}",
    } for i in range(200)]
    summary = {"week_start": "2026-12-14", "week_end": "2026-12-20", "all_articles": articles}
    with mock.patch.dict(os.environ, {"EMAIL_WEEKLY_MAX_ITEMS": "2", "EMAIL_WEEKLY_TOTAL_MAX": "100",
                                      "EMAIL_MAX_HTML_BYTES": "20000"}):
        html = weekly_email.build_weekly_email_html(summary, "https://example.test")
    assert len(html.encode("utf-8")) <= 20000
    assert "为控制邮件体积" in html and "其余" in html
    assert "磁性材料与机器学习文献 0" in html
    assert "磁性材料与机器学习文献 199" not in html


def test_default_week_start_matches_weekly_generator():
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, "docs", "weekly"))
    with open(os.path.join(root, "docs", "weekly", "2026-12-07.html"), "w", encoding="utf-8") as f:
        f.write("<html><body>上周完整周报</body></html>")
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    cwd = os.getcwd()
    try:
        os.chdir(root)
        with mock.patch.object(weekly_email, "EMAIL_CONFIG", _config()), \
             mock.patch.object(weekly_email, "default_week_start", return_value="2026-12-07"), \
             mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp):
            assert weekly_email.send_weekly_email()
    finally:
        os.chdir(cwd)
    assert smtp.sendmail.call_count == 2
    message = message_from_string(smtp.sendmail.call_args.args[2])
    assert str(make_header(decode_header(message["Subject"]))) == "🔬 文献追踪周报 · 2026-12-07"


def test_send_weekly_email_missing_report_is_soft():
    with mock.patch.object(weekly_email, "EMAIL_CONFIG", _config()), \
         mock.patch("email_notifier.smtplib.SMTP_SSL") as smtp_ssl:
        assert weekly_email.send_weekly_email("2026-12-14", html_path="/missing/weekly.html") is False
    smtp_ssl.assert_not_called()
