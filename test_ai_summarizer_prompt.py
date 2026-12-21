#!/usr/bin/env python3
"""AI 日报 prompt 字数要求与 clamp 阈值回归（stdlib-only, 无网络）。
确保：摘要 ≤160 字、导读 2~4 句 ≤180 字，并保留深度三字段与必要的摘要证据。
clamp 阈值放行新长度（否则 AI 写够了也会被截断）。"""
from ai_summarizer import AISummarizer, _clamp_text

# 构造一段摘要：前 300 字符是普通文本，300 字符后插入唯一标记子串（UNIQUE_TOKEN_XQ7Z），
# 这样只有 [:600] 截断才能把 UNIQUE_TOKEN_XQ7Z 包含进 prompt，[:300] 不可能包含。
_UNIQUE_MARKER = "UNIQUE_TOKEN_XQ7Z_BEYOND_300"
_PREFIX = "A" * 300            # 恰好 300 个字符
_SUFFIX = _UNIQUE_MARKER + "B" * 300  # marker 在 300 字符之后
_LONG_ABSTRACT = _PREFIX + _SUFFIX    # 总长 > 600

_ARTS = [{"title": "Room-temperature ferroelectricity in 2D NbOI2",
          "journal": "arXiv", "authors": ["A", "B"],
          "abstract": _LONG_ABSTRACT}]


def _make_summarizer():
    """构造 AISummarizer 测试实例（不依赖真实 API key，不发网络请求）。"""
    return AISummarizer(api_provider="gemini", api_key="test-dummy-key")


def test_daily_prompt_requires_concise_abstract_and_highlight():
    prompt = _make_summarizer()._build_prompt(_ARTS, "2026-01-01")
    assert "≤160" in prompt, "abstract_zh 应要求 ≤160 字"
    assert "2~4" in prompt, "one_sentence_summary 应要求 2~4 句"
    assert "≤180" in prompt, "导读应要求 ≤180 字"
    assert "headline_zh" in prompt and "适用范围" in prompt
    assert "≤320" not in prompt and "4~6 句" not in prompt


def test_daily_prompt_feeds_more_abstract_source():
    """喂给 AI 的原文摘要应放宽到 600 字符（否则写不出 200 字概括）。
    验证：_UNIQUE_MARKER 位于原文第 300 字符之后，只有 [:600] 截断才能把它纳入 prompt。
    若仍用 [:300]，UNIQUE_MARKER 不会出现在 prompt 中，测试会失败。"""
    prompt = _make_summarizer()._build_prompt(_ARTS, "2026-01-01")
    assert _UNIQUE_MARKER in prompt, (
        f"prompt 应包含摘要 300 字符之后的内容（验证 [:600] 截断生效），"
        f"但未找到标记: {_UNIQUE_MARKER!r}"
    )


def test_clamp_allows_100_chinese_chars_for_highlight():
    long_zh = "创" * 110
    result = _clamp_text(long_zh, 120)
    assert len(result) >= 100, (
        f"clamp(120) 应保留 ≥100 个字符，实际保留 {len(result)}"
    )


def test_core_deep_prompt_uses_detailed_limits():
    """深度三字段 prompt 应要求 2~3 句（2026-07-30 用户反馈"太简要"后放宽）。

    2026-09-24 用户反馈「与我们研究方向的关系」太长、应以介绍工作本身为主：
    method_point 改为「这项工作做了什么」并保持详细(120~200)，关系/启示两段收短。"""
    import inspect
    src = inspect.getsource(AISummarizer.generate_core_deep_fields)
    assert "120~200" in src, "method_point 应要求详细介绍这项工作做了什么"
    assert "180~320" not in src, "关系/启示不再要求三大段长文"
    assert "2~3" in src, "深度三字段应要求每条 2~3 句"
    assert "≤60" not in src and "≤70" not in src, "旧的 60/70 字上限不应保留"


def test_core_deep_clamp_allows_detailed_fields():
    """deep_fields clamp 应放行 200 字（否则 AI 写够 150 字也会被截断）。"""
    long_zh = "方" * 180
    result = _clamp_text(long_zh, 200)
    assert len(result) >= 150, (
        f"clamp(200) 应保留 ≥150 个字符，实际保留 {len(result)}"
    )


def test_daily_prompt_requires_research_relation_fields():
    prompt = _make_summarizer()._build_prompt(_ARTS, "2026-01-01")
    assert "method_point" in prompt
    assert "related_work" in prompt
    assert "implication" in prompt
    assert "DREAM 尚未开展" in prompt
    assert "团队研究方向背景" in prompt
    assert "机器学习势" in prompt


def test_fallback_summary_has_nonempty_content():
    s = _make_summarizer()
    out = s.fallback_summary([{
        "title": "Machine learning potential for ferroelectric switching",
        "title_zh": "铁电翻转机器学习势",
        "abstract": "We use molecular dynamics to study polarization switching.",
        "abstract_zh": "用分子动力学研究极化翻转。",
        "abstract_zh_full": "我们使用分子动力学研究极化翻转。",
        "link": "https://example.com/1",
    }], "2026-01-01")
    item = out["full_list"][0]
    assert out["overview"] and out["trends"] and out["research_direction_note"]
    assert all(item.get(k) for k in ("title_zh", "abstract_zh", "abstract_zh_full", "summary", "method_point", "related_work", "implication"))


if __name__ == "__main__":
    for _fn in sorted(k for k in dir() if k.startswith("test_")):
        globals()[_fn](); print(f"✓ {_fn}")
    print("OK")


def test_daily_prompt_feeds_late_abstract_claims_and_strips_prefix():
    """保留摘要后段的关键结论，同时剥掉 arXiv 公告前缀。"""
    body = "x" * 700 + " ultimately exceed the DMRG accuracy."
    arts = [{"title": "T", "journal": "arXiv", "authors": ["A"],
             "abstract": "arXiv:2609.22342v1 Announce Type: new Abstract: " + body}]
    prompt = _make_summarizer()._build_prompt(arts, "2026-01-01")
    assert "exceed the DMRG accuracy" in prompt
    assert "Announce Type" not in prompt
