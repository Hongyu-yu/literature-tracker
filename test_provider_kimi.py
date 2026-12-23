import os
from unittest import mock

from ai_summarizer import KimiClaudeCodeProvider, build_provider


def test_kimi_subscription_uses_k32_flash_low_effort_and_real_client_identity():
    response = mock.Mock()
    response.status_code = 200
    response.json.return_value = {"content": [{"type": "text", "text": '{"ok": true}'}]}
    env = {
        "AI_REASONING_EFFORT": "low",
        "KIMI_BASE_URL": "https://api.kimi.com/coding",
    }
    with mock.patch.dict(os.environ, env, clear=True), \
         mock.patch("ai_summarizer.requests.post", return_value=response) as post:
        provider = build_provider("kimi", "sk-test")
        assert isinstance(provider, KimiClaudeCodeProvider)
        assert provider.call_api("test") == '{"ok": true}'

    assert provider.model == "k3.2-flash"
    request = post.call_args.kwargs
    assert request["json"]["model"] == "k3.2-flash"
    assert request["json"]["reasoning_effort"] == "low"
    assert "thinking" not in request["json"]
    assert "temperature" not in request["json"]
    assert post.call_args.args[0] == "https://api.kimi.com/coding/v1/messages"
    assert request["headers"]["user-agent"].startswith("literature-tracker/")
    assert "claude-cli" not in request["headers"]["user-agent"]
