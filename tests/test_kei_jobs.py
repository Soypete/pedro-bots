from unittest.mock import Mock

import pytest
from haikeilabs.agentware.middleware import Action, Decision

from core.agents import cfp_watch as cfp, social_poster as social
from core.kei import policy


def deny(monkeypatch, names):
    def evaluate(name, args, caller):
        action = Action.DENY if name in names else Action.ALLOW
        return Decision(action=action, rule="test", reason="test")

    evaluator = Mock()
    evaluator.evaluate.side_effect = evaluate
    monkeypatch.setattr(policy, "load_policy_evaluator", lambda: evaluator)
    return evaluator


@pytest.mark.parametrize("allow_bluesky", [True, False])
def test_social_post_denials(monkeypatch, caplog, allow_bluesky):
    denied = {"send_discord_message", "post_to_linkedin"}
    if not allow_bluesky:
        denied.add("post_to_bluesky")
    evaluator = deny(monkeypatch, denied)
    db = Mock()
    db.load_active_feeds.return_value = []
    db.get_unposted_items.return_value = [{"id": 1, "title": "Content"}]
    db.get_recent_posted_text.return_value = []
    monkeypatch.setattr(social, "social_tools", db)
    monkeypatch.setattr(social.rss_tool, "fetch_rss_feed", Mock(return_value=[]))
    model = Mock()
    model.invoke.return_value.content = '{"relevant":true,"suggested_text":"hello"}'
    monkeypatch.setattr(social, "get_llm", lambda: model)
    monkeypatch.setattr(social, "send_discord_message", Mock())
    monkeypatch.setattr(social.linkedin, "post_to_linkedin", Mock())
    monkeypatch.setattr(social.bluesky, "post_to_bluesky", Mock(return_value={"post_url": "ok"}))

    social.run_social_poster()

    social.send_discord_message.assert_not_called()
    social.linkedin.post_to_linkedin.assert_not_called()
    assert social.bluesky.post_to_bluesky.call_count == int(allow_bluesky)
    assert db.mark_item_posted.call_count == int(allow_bluesky)
    assert "Kei denied post_to_linkedin" in caplog.text
    calls = [call.args[0] for call in evaluator.evaluate.call_args_list]
    assert calls.count("send_discord_message") == 1 + int(allow_bluesky)


def test_cfp_denies_tools_and_digest(monkeypatch, caplog):
    names = ["duckduckgo_search", "fetch_cfp_page", "store_cfp"]
    deny(monkeypatch, names + ["send_discord_message"])
    for name in names + ["send_discord_message"]:
        monkeypatch.setattr(cfp, name, Mock())
    monkeypatch.setattr(cfp, "get_recent_cfps", Mock(return_value=[{"event_name": "Conf"}]))
    client = Mock()
    monkeypatch.setattr(cfp.httpx, "Client", Mock(return_value=client))
    calls = [{"id": name, "function": {"name": name, "arguments": "{}"}} for name in names]
    client.post.return_value.json.side_effect = [
        {"choices": [{"message": {"tool_calls": calls}}]},
        {"choices": [{"message": {"content": "Done"}}]},
    ]
    cfp.run_cfp_watch()
    for name in names:
        getattr(cfp, name).invoke.assert_not_called()
        assert f"Kei denied {name}" in caplog.text
    cfp.send_discord_message.assert_not_called()
    assert "Kei denied send_discord_message" in caplog.text
