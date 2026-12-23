import pytest

from relay import approvals
from relay.approvals import NtfyNotifier, SlackNotifier, TelegramNotifier, notifiers_from

MESSAGE = {"type": "approval_request", "request_id": "ab" * 16, "title": "Fix the off-by-one in src/parser.py",
           "project": "parser-demo", "assignment": "laptop/claude-code", "max_cost_usd": 2.5,
           "url": "https://relay.example.ts.net/dashboard/approve/" + "ab" * 16}


@pytest.fixture
def posts(monkeypatch):
    sent = []

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            sent.append((url, kwargs))

            class Response:
                def raise_for_status(self):
                    pass
            return Response()

    monkeypatch.setattr(approvals.httpx, "Client", FakeClient)
    return sent


def test_text_is_pointer_only():
    text = approvals._text(MESSAGE)
    assert text.splitlines() == ["Fix the off-by-one in src/parser.py",
                                 "project parser-demo · laptop/claude-code · cap $2.5",
                                 "Review and approve: " + MESSAGE["url"]]
    # a relative link (hub without --origin) is not sent as a link a phone could not open
    assert approvals._text(dict(MESSAGE, url="/dashboard/approve/x")).endswith("Open the dashboard to review it.")


def test_ntfy(posts):
    NtfyNotifier("https://ntfy.sh/relay-topic", token="tk").send(MESSAGE)
    url, kwargs = posts[0]
    assert url == "https://ntfy.sh/relay-topic"
    assert kwargs["headers"]["Click"] == MESSAGE["url"]
    assert kwargs["headers"]["Authorization"] == "Bearer tk"
    assert kwargs["content"].decode() == approvals._text(MESSAGE)
    with pytest.raises(ValueError):
        NtfyNotifier("http://ntfy.sh/topic")


def test_telegram(posts):
    TelegramNotifier("123:abc", "-100200").send(MESSAGE)
    url, kwargs = posts[0]
    assert url == "https://api.telegram.org/bot123:abc/sendMessage"
    assert kwargs["json"] == {"chat_id": "-100200", "text": approvals._text(MESSAGE), "disable_web_page_preview": True}
    with pytest.raises(ValueError):
        TelegramNotifier("t", "@channel")


def test_slack(posts):
    SlackNotifier("https://hooks.slack.com/services/T/B/X").send(MESSAGE)
    assert posts[0] == ("https://hooks.slack.com/services/T/B/X", {"json": {"text": approvals._text(MESSAGE)}})
    with pytest.raises(ValueError):
        SlackNotifier("https://evil.example/hook")


def test_notifiers_from_reads_secrets_from_files(tmp_path):
    (tmp_path / "tg").write_text("123:abc\n")
    (tmp_path / "slack").write_text("https://hooks.slack.com/services/T/B/X\n")
    channels = notifiers_from(ntfy_url="https://ntfy.sh/t", telegram_token_file=tmp_path / "tg",
                              telegram_chat_id="42", slack_webhook_file=tmp_path / "slack")
    assert [c.name for c in channels] == ["ntfy", "telegram", "slack"]
    assert channels[1].token == "123:abc"
    assert notifiers_from() == []
    with pytest.raises(ValueError):
        notifiers_from(telegram_chat_id="42")
    (tmp_path / "empty").write_text("\n")
    with pytest.raises(ValueError):
        notifiers_from(telegram_token_file=tmp_path / "empty", telegram_chat_id="42")
