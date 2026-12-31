"""The Telegram VIP execution webhook gets the same address checks as website webhooks."""
import asyncio
from types import SimpleNamespace

import pytest

from signalrank_telegram import commands


class _Message:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **_kwargs):
        self.replies.append(text)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:6379/", "https://10.0.0.5/hook", "https://169.254.169.254/latest/meta-data",
    "https://user:pw@example.com/hook", "https://localhost:22/x",
])
def test_setwebhook_refuses_internal_destinations(monkeypatch, url):
    monkeypatch.setenv("ENVIRONMENT", "production")
    message = _Message()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=message)
    context = SimpleNamespace(args=[url])
    monkeypatch.setattr(commands, "_effective_tier", lambda _uid: "VIP")
    monkeypatch.setattr(commands.state, "rate_limited_sync", lambda *a, **k: False, raising=False)
    asyncio.run(commands.setwebhook_command(update, context))
    assert message.replies and message.replies[-1].startswith("❌"), message.replies


def test_dispatch_refuses_a_stored_internal_url(monkeypatch):
    from signalrank_telegram import bot

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("VIP_WEBHOOK_DISPATCH_ENABLED", "true")
    posted = []

    class _Client:
        async def post(self, *args, **kwargs):
            posted.append(args)
            return SimpleNamespace(status_code=200)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, *_a, **_k):
            row = SimpleNamespace(webhook_url="http://127.0.0.1:8080/admin", secret_token=None)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: row))

    import db.pg_features
    import db.session

    async def _user(*_a, **_k):
        return SimpleNamespace(id=1)

    monkeypatch.setattr(db.session, "get_session", lambda **_k: _Session())
    monkeypatch.setattr(db.pg_features, "get_or_create_user", _user)
    monkeypatch.setattr(bot, "_vip_webhook_client", _Client())
    asyncio.run(bot._dispatch_vip_signal_webhook_after_receipt(telegram_user_id=42, signal={"signal_id": "s"}))
    assert posted == []
