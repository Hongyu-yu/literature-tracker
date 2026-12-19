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
