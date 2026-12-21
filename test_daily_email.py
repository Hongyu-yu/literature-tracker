import json
import os
import tempfile
from unittest import mock

import daily_email


DAY = "2026-08-21"
SITE = "https://hongyu-yu.github.io/literature-tracker"


def _summary():
    return {
        "overview": "今日重点关注电子结构。",
        "full_list": [{
            "title": "Neural network potential",
            "title_zh": "神经网络势",
            "abstract": "A faithful English abstract.",
            "one_sentence_summary": "该工作构建神经网络势。",
            "link": "https://arxiv.org/abs/1234.5678",
            "journal": "arXiv", "focus_score": 9,
            "image": "images/posters/ax123.webp",
        }],
    }


def test_build_daily_email_html_contains_highlight_links_poster_and_subject():
    subject, html = daily_email.build_daily_email_html(_summary(), DAY, SITE)
    assert subject == f"📚 每日文献日报 · {DAY}"
    # 2026-09-24 起按单篇范例版式：「亮点」改名「导读」
    assert "💡 导读" in html and "该工作构建神经网络势" in html
    assert f'{SITE}/daily/{DAY}.html' in html
    assert f'{SITE}/images/posters/ax123.webp' in html
    assert "今日速览" in html and 'role="presentation"' in html
    assert "max-width:640px" in html and "AI for Physics / Materials / Chemistry 重点" in html
    assert "AI 原子势" in html
    # 芯片从恒定的 P1/P2/P3（实测线上每张卡片都是 P1，零信息量）换成交叉相关度
    assert "<img" in html and "相关度" in html
    assert "P1 ·" not in html
    assert "信息不足" not in html


def test_build_daily_email_html_empty_summary_is_graceful():
    subject, html = daily_email.build_daily_email_html({}, DAY, SITE)
    assert DAY in subject and "今日暂无目标方向文献" in html


def _config(**over):
    base = {
        "recipients": ["594836947@qq.com"], "smtp_server": "smtp.qq.com", "smtp_port": 465,
        "sender_email": "sender@qq.com", "sender_password": "test-secret", "mode": "digest",
    }
    base.update(over)
    return base


def test_send_daily_email_uses_smtp_and_prevents_duplicate():
    root = tempfile.mkdtemp()
    sent_path = os.path.join(root, "email_sent.json")
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    with mock.patch.object(daily_email, "EMAIL_CONFIG", _config()), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp) as smtp_ssl:
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path, site_base=SITE)
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path, site_base=SITE)
    assert smtp_ssl.call_count == 1
    smtp.login.assert_called_once_with("sender@qq.com", "test-secret")
    assert smtp.sendmail.call_count == 1
    marker = json.load(open(sent_path, encoding="utf-8"))
    assert marker[DAY] == {"594836947@qq.com": mock.ANY}
    sent_message = smtp.sendmail.call_args.args[2]
    assert "test-secret" not in sent_message


def test_send_daily_email_sends_one_message_per_recipient_over_one_connection():
    root = tempfile.mkdtemp()
    sent_path = os.path.join(root, "email_sent.json")
    people = ["594836947@qq.com", "a@example.com", "b@example.com"]
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    with mock.patch.object(daily_email, "EMAIL_CONFIG", _config(recipients=people)), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp) as smtp_ssl:
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path, site_base=SITE)
    # 一次连接、登录一次，但每人各一封
    assert smtp_ssl.call_count == 1
    smtp.login.assert_called_once_with("sender@qq.com", "test-secret")
    assert smtp.sendmail.call_count == len(people)
    # 每封的 To 只含收件人自己，彼此不可见
    for call, addr in zip(smtp.sendmail.call_args_list, people):
        assert call.args[1] == addr
        to_line = [ln for ln in call.args[2].splitlines() if ln.startswith("To:")]
        assert to_line == [f"To: {addr}"]
        for other in people:
            if other != addr:
                assert other not in call.args[2]
    assert json.load(open(sent_path, encoding="utf-8"))[DAY].keys() == set(people)


def test_send_daily_email_retries_only_the_recipients_that_failed():
    root = tempfile.mkdtemp()
    sent_path = os.path.join(root, "email_sent.json")
    people = ["ok@example.com", "flaky@example.com"]
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.sendmail.side_effect = [None, OSError("mailbox busy")]
    with mock.patch.object(daily_email, "EMAIL_CONFIG", _config(recipients=people)), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp):
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path, site_base=SITE)
    # 只有成功的那个被标记
    assert list(json.load(open(sent_path, encoding="utf-8"))[DAY]) == ["ok@example.com"]

    smtp2 = mock.MagicMock()
    smtp2.__enter__.return_value = smtp2
    with mock.patch.object(daily_email, "EMAIL_CONFIG", _config(recipients=people)), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp2):
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path, site_base=SITE)
    # 下次只补发失败的那个，不重复打扰已收到的人
    assert smtp2.sendmail.call_count == 1
    assert smtp2.sendmail.call_args.args[1] == "flaky@example.com"
    assert json.load(open(sent_path, encoding="utf-8"))[DAY].keys() == set(people)


def test_send_daily_email_accepts_legacy_flat_marker_and_singular_recipient():
    root = tempfile.mkdtemp()
    sent_path = os.path.join(root, "email_sent.json")
    with open(sent_path, "w", encoding="utf-8") as f:
        json.dump({DAY: "2026-08-21T00:00:00+00:00"}, f)  # 旧的扁平格式
    smtp = mock.MagicMock()
    smtp.__enter__.return_value = smtp
    # 旧配置只有单数 recipient，也应能工作
    legacy = {k: v for k, v in _config().items() if k != "recipients"}
    legacy["recipient"] = "594836947@qq.com"
    with mock.patch.object(daily_email, "EMAIL_CONFIG", legacy), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", return_value=smtp) as smtp_ssl:
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path, site_base=SITE)
    smtp_ssl.assert_not_called()  # 旧标记已覆盖该收件人，不重复发送


def test_send_daily_email_missing_credentials_and_smtp_failure_are_soft():
    root = tempfile.mkdtemp()
    sent_path = os.path.join(root, "email_sent.json")
    missing = _config(sender_email="", sender_password="")
    with mock.patch.object(daily_email, "EMAIL_CONFIG", missing), \
         mock.patch("email_notifier.smtplib.SMTP_SSL") as smtp_ssl:
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path) is False
        smtp_ssl.assert_not_called()
    failing = _config(sender_password="secret")
    with mock.patch.object(daily_email, "EMAIL_CONFIG", failing), \
         mock.patch("email_notifier.smtplib.SMTP_SSL", side_effect=OSError("offline")):
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path) is False
    assert not os.path.exists(sent_path)


def test_send_daily_email_without_recipients_is_soft():
    root = tempfile.mkdtemp()
    sent_path = os.path.join(root, "email_sent.json")
    with mock.patch.object(daily_email, "EMAIL_CONFIG", _config(recipients=[])), \
         mock.patch("email_notifier.smtplib.SMTP_SSL") as smtp_ssl:
        assert daily_email.send_daily_email(_summary(), DAY, sent_path=sent_path) is False
        smtp_ssl.assert_not_called()


def _aps_record(**over):
    """一条真实形状的 APS 全文精读记录：只有裸 doi（没有 link），标题是英文，
    中文内容全在 poster.elements 里，abstract 以 'Author(s): …' 作者串开头。"""
    rec = {
        "title": "Anyon Superfluidity of Excitons in Quantum Hall Bilayers",
        "doi": "10.1103/xs7g-dmn8",
        "journal": "PRX",
        "abstract": "Author(s): Zhaoyu Han, Taige Wang, and Ashvin Vishwanath"
                    "Theoretical analysis of magnetic quantum Hall bilayers reveals topological criticality. " * 3,
        "deep_analysis": "## 第一部分：核心概览\n\n量子霍尔双层中的电中性任意子激子……",
        "poster": {
            "image": "images/posters/0ff1462bfa696401.webp",
            "elements": {"研究问题": "在量子霍尔双层体系中会形成什么基态。",
                         "关键结果": "任意子激子可形成超流。"},
        },
    }
    rec.update(over)
    return rec


def _write_aps(root, records, day=DAY):
    os.makedirs(os.path.join(root, "data"), exist_ok=True)
    with open(os.path.join(root, "data", f"aps_{day}.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False)


def test_daily_email_includes_aps_deep_read_papers_and_counts_them():
    # data/aps_<date>.json 里的全文精读是当天分析最深、带信息图的论文，但不在 sidecar 的
    # full_list 里；邮件此前只读 sidecar，于是这些论文一篇都不出现，「共 N 篇」也少算。
    root = tempfile.mkdtemp()
    _write_aps(root, [_aps_record()])
    cwd = os.getcwd()
    try:
        os.chdir(root)
        _, html = daily_email.build_daily_email_html(
            daily_email._with_enrichment(_summary(), DAY), DAY, SITE)
        # 文件坏掉不能把邮件带崩：只发常规列表
        with open(os.path.join("data", f"aps_{DAY}.json"), "w", encoding="utf-8") as f:
            f.write("{ not json")
        _, soft_html = daily_email.build_daily_email_html(
            daily_email._with_enrichment(_summary(), DAY), DAY, SITE)
    finally:
        os.chdir(cwd)
    assert "Anyon Superfluidity" in html
    assert "共 2 篇" in html
    assert f"{SITE}/images/posters/0ff1462bfa696401.webp" in html
    assert "https://doi.org/10.1103/xs7g-dmn8" in html  # 裸 doi → 可点的原文链接，不是 "#"
    assert "任意子激子可形成超流" in html  # 亮点取中文五要素
    assert "Author(s)" not in html        # 而不是被截断的英文作者串
    assert "神经网络势" in soft_html and "共 1 篇" in soft_html


def test_aps_paper_already_in_full_list_is_not_duplicated_and_keeps_chinese():
    # 同一篇在两侧的链接形态不同（APS 裸 doi vs RSS 的 link.aps.org/doi/...，还带大小写差异），
    # 按原串比对会变成两张卡片；合并时也不许拿 APS 的英文内容盖掉已有的中文富化。
    root = tempfile.mkdtemp()
    _write_aps(root, [_aps_record()])
    summary = {
        "overview": "今日重点关注电子结构。",
        "full_list": [{
            "title_en": "Anyon Superfluidity of Excitons in Quantum Hall Bilayers",
            "title_zh": "量子霍尔双层中激子的任意子超流",
            "one_sentence_summary": "RSS侧已有的中文一句话总结。",
            "link": "http://link.aps.org/doi/10.1103/XS7G-DMN8",
            "journal": "PRX", "focus_score": 7,
            "abstract": "Magnetic quantum Hall bilayers exhibit topological criticality.",
        }],
    }
    cwd = os.getcwd()
    try:
        os.chdir(root)
        _, html = daily_email.build_daily_email_html(
            daily_email._with_enrichment(summary, DAY), DAY, SITE)
    finally:
        os.chdir(cwd)
    assert "共 1 篇" in html and html.count("阅读原文") == 1
    assert "量子霍尔双层中激子的任意子超流" in html   # 已有中文标题保留
    assert "RSS侧已有的中文一句话总结" in html        # 已有中文亮点不被 APS 覆盖
    assert f"{SITE}/images/posters/0ff1462bfa696401.webp" in html  # 但海报被补了进来


def test_aps_tier0_items_sort_ahead_of_plain_items_of_equal_priority():
    # 排序键必须和页面 build_unified_items 一致，否则 _tier 标记等于没打：
    # sorted() 会按 focus_score 把只有元数据的 APS 条目压到普通条目后面。
    common = {"title": "Machine learning interatomic potential for ferroelectrics",
              "abstract": "Same text so the priority/core scores tie."}
    plain = dict(common, link="https://arxiv.org/abs/1", focus_score=9)
    aps = dict(common, link="https://doi.org/10.1103/a", focus_score=1, _tier=0)
    ordered = daily_email._items({"full_list": [plain, aps]})
    assert [item["link"] for item in ordered] == ["https://doi.org/10.1103/a", "https://arxiv.org/abs/1"]


def test_generate_deep_workflow_enables_single_daily_email_path():
    workflow = open(".github/workflows/generate-deep.yml", encoding="utf-8").read()
    assert "--rerender-only --days 4 --send-email" in workflow
    assert "EMAIL_SENDER: ${{ secrets.EMAIL_SENDER }}" in workflow
    assert "EMAIL_PASSWORD: ${{ secrets.EMAIL_PASSWORD }}" in workflow


# ---------------------------------------------------------------- 交叉分区

def _cross_item(**over):
    item = {
        "title": "Machine learning interatomic potential for ferroelectric perovskites",
        "title_zh": "面向铁电钙钛矿的机器学习原子间势",
        "one_sentence_summary": "该工作构建等变神经网络势。",
        "link": "https://arxiv.org/abs/2601.00001",
        "journal": "arXiv", "arxiv_category": "cond-mat",
    }
    item.update(over)
    return item


def _pure_physics_item(**over):
    item = {
        "title": "Topological pairing density wave in a kagome superconductor",
        "title_zh": "笼目超导体中的拓扑配对密度波",
        "one_sentence_summary": "报道笼目金属中的电荷序与超导。",
        "link": "https://arxiv.org/abs/2601.00002",
        "journal": "Phys. Rev. B",
    }
    item.update(over)
    return item


def test_pure_physics_goes_to_the_compact_other_list_not_the_cards():
    """纯物理不进主区卡片，但也绝不丢——压成底部标题清单。

    2026-09-01 那封真实邮件的 12 张卡片里有 8 张是笼目超导/电荷密度波/手性超导，
    全都不含机器学习成分。
    """
    summary = {"overview": "概览", "full_list": [_cross_item(), _pure_physics_item()]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    assert "其他相关文献 · 展示 1/1 篇" in html
    # 纯物理仍在页面上（标题清单），但不占卡片
    assert "笼目超导体中的拓扑配对密度波" in html
    assert html.count("阅读原文") == 1
    assert "交叉 1 篇" in html and "共 2 篇" in html


def test_non_ai_magnetic_papers_have_a_dedicated_email_section():
    magnetic = _pure_physics_item(
        title="Antiferromagnetic order in a van der Waals crystal",
        title_zh="范德华晶体中的反铁磁有序",
        journal="Nature Physics",
        link="https://arxiv.org/abs/2601.00010",
        one_sentence_summary="揭示范德华反铁磁体中的长程有序。",
    )
    summary = {"overview": "概览", "full_list": [_cross_item(), magnetic, _pure_physics_item()]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    assert "🧲 磁性重要文献（非 AI）" in html
    assert "非 AI 磁性 1 篇" in html
    magnetic_section = html.split("🧲 磁性重要文献（非 AI）", 1)[1].split("其他相关文献", 1)[0]
    assert "范德华晶体中的反铁磁有序" in magnetic_section
    assert "Nature Physics" in magnetic_section
    assert "揭示范德华反铁磁体中的长程有序" in magnetic_section
    assert "笼目超导体中的拓扑配对密度波" not in magnetic_section


def test_cards_explain_why_each_paper_is_relevant():
    summary = {"overview": "概览", "full_list": [
        _cross_item(cross_reason="等变神经网络势用于铁电钙钛矿的极化翻转模拟"),
    ]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    # 「为什么相关」并入「与我们工作的关联与启发」的「关联」一行
    assert "与我们工作的关联与启发" in html and "关联：" in html
    assert "等变神经网络势用于铁电钙钛矿的极化翻转模拟" in html


def test_reason_falls_back_to_focus_relation():
    """cross_reason 缺失时退回 focus_relation —— 该字段一直存在且质量很好，从没露过面。"""
    summary = {"overview": "概览", "full_list": [
        _cross_item(focus_relation="与团队的机器学习势与自旋哈密顿量方向直接相关。"),
    ]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    assert "与团队的机器学习势与自旋哈密顿量方向直接相关。" in html


def test_no_crossover_day_keeps_compact_links_without_promoting_them():
    """无 AI 交叉时保留紧凑目录，不把普通论文包装成重点卡片。"""
    summary = {"overview": "概览", "full_list": [_pure_physics_item(), _pure_physics_item(
        title="Charge order in AV3Sb5", title_zh="AV₃Sb₅ 中的电荷序",
        link="https://arxiv.org/abs/2601.00003")]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    assert "今日没有 AI×科学交叉方向的文献" in html
    assert html.count("阅读原文") == 0
    assert "笼目超导体中的拓扑配对密度波" in html and "AV₃Sb₅ 中的电荷序" in html
    assert "今日暂无目标方向文献" not in html


def test_low_ai_cross_score_demotes_even_a_keyword_perfect_title():
    """LLM 分说了算：标题词面完美但交叉分低的论文要掉到「其他」区。"""
    summary = {"overview": "概览", "full_list": [
        _cross_item(cross_score=1),
        _cross_item(title="Graph neural network for perovskite band gaps",
                    title_zh="图神经网络预测钙钛矿带隙",
                    link="https://arxiv.org/abs/2601.00004", cross_score=9),
    ]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    assert html.count("阅读原文") == 1
    assert "图神经网络预测钙钛矿带隙" in html
    assert "相关度 9/10" in html


def test_other_list_is_capped_to_four_compact_links():
    items = [_cross_item()] + [
        _pure_physics_item(title=f"Kagome study {i}", title_zh=f"笼目研究 {i}",
                           link=f"https://arxiv.org/abs/2601.1{i:03d}")
        for i in range(20)
    ]
    _, html = daily_email.build_daily_email_html({"overview": "o", "full_list": items}, DAY, SITE)
    import re
    assert len(re.findall(r"笼目研究 \d+", html)) == 4
    assert "其他相关文献 · 展示 4/20 篇" in html
    assert "其余请见完整日报" in html
    assert html.count("阅读原文") == 1


def test_main_and_magnetic_overflow_are_still_listed_in_full():
    cross = [_cross_item(
        title=f"Machine learning potential for ferroelectric perovskites {i}", title_zh=f"交叉论文 {i}",
        link=f"https://arxiv.org/abs/2601.2{i:03d}") for i in range(3)]
    magnetic = [_pure_physics_item(
        title=f"Antiferromagnetic order {i}", title_zh=f"磁性论文 {i}",
        link=f"https://arxiv.org/abs/2601.3{i:03d}") for i in range(2)]
    with mock.patch.dict(os.environ, {"EMAIL_MAX_ITEMS": "1", "EMAIL_MAGNETIC_MAX": "1"}):
        _, html = daily_email.build_daily_email_html(
            {"overview": "o", "full_list": cross + magnetic}, DAY, SITE)
    assert html.count("阅读原文") == 1
    assert "更多 AI 交叉文献（2 篇）" in html
    assert "更多磁性文献（1 篇）" in html
    for i in range(3):
        assert f"交叉论文 {i}" in html
    for i in range(2):
        assert f"磁性论文 {i}" in html


def test_off_focus_aps_deep_read_does_not_displace_ai_cards():
    summary = {"overview": "概览", "full_list": [
        _cross_item(),
        dict(_pure_physics_item(), _tier=0, title_zh="APS 全文精读文章"),
    ]}
    _, html = daily_email.build_daily_email_html(summary, DAY, SITE)
    assert html.count("阅读原文") == 1
    assert "APS 全文精读文章" in html
    assert html.index("面向铁电钙钛矿的机器学习原子间势") < html.index("APS 全文精读文章")



def test_email_card_follows_single_paper_layout():
    """用户给的范例：编辑式标题 → 原题 → 作者、来源、日期 → 导读 → 中文摘要翻译 → 关联与启发。"""
    item = _cross_item(
        headline_zh="神经网络量子态：训练瓶颈可能出在梯度估计",
        authors=["Yi-Ran Xue", "Rui Wang"], pub_date="2026-09-16",
        one_sentence_summary="这篇与 ML 加多体的兴趣直接相关。作者指出训练难源于梯度噪声。",
        abstract_zh_full="我们提出无偏直接估计器。",
        me_reason="与多体求解器方向直接相关。",
        implication="可移植到自旋-晶格耦合模型。",
    )
    _, html = daily_email.build_daily_email_html({"overview": "o", "full_list": [item]}, DAY, SITE)
    order = ["神经网络量子态：训练瓶颈可能出在梯度估计", "原题：", "作者：Yi-Ran Xue、Rui Wang。",
             "💡 导读", "📄 摘要（中文翻译）", "与我们工作的关联与启发", "关联：", "启发：", "阅读原文"]
    pos = [html.find(x) for x in order]
    assert all(p >= 0 for p in pos), [x for x, p in zip(order, pos) if p < 0]
    assert pos == sorted(pos)
