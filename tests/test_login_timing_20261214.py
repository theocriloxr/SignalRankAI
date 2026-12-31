"""A sign-in for an unknown email does the same password work as a real one."""
import asyncio

import pytest

from services.platform import identity


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _Session:
    def __init__(self, row):
        self.row = row

    async def execute(self, *_args, **_kwargs):
        return _Result(self.row)


def test_unknown_email_runs_the_password_hash(monkeypatch):
    calls = []
    real = identity.verify_password
    monkeypatch.setattr(identity, "verify_password", lambda pw, enc: calls.append(enc) or real(pw, enc))
    with pytest.raises(identity.AuthenticationError):
        asyncio.run(identity.authenticate_email_password(_Session(None), email="nobody@example.com", password="x"))
    assert len(calls) == 1 and calls[0].startswith(identity._PASSWORD_PREFIX)


def test_wrong_password_on_a_real_account_is_rejected():
    stored = identity.hash_password("Correct-horse-9")
    with pytest.raises(identity.AuthenticationError):
        asyncio.run(identity.authenticate_email_password(_Session((1, stored, "active")), email="a@example.com",
                                                         password="Wrong-horse-9"))
