"""Registration gate denies commands if account/consent state cannot be checked."""
import asyncio
import importlib
import logging
import sqlite3
from types import SimpleNamespace

import pytest

import db


def test_database_failure_blocks_command_and_sends_retry_message(monkeypatch, caplog):
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    main = importlib.import_module("main")

    def fail_get_user(_user_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "get_user", fail_get_user)
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=123, bot=False),
        command=SimpleNamespace(name="profile", parent=None),
        prefix=">",
        sent=[],
    )
    async def send(*args, **kwargs):
        ctx.sent.append((args, kwargs))

    ctx.send = send

    with caplog.at_level(logging.ERROR, logger="noa"):
        with pytest.raises(main.DatabaseUnavailableError):
            asyncio.run(main.registration_gate(ctx))

    asyncio.run(main.on_command_error(ctx, main.DatabaseUnavailableError()))
    assert len(ctx.sent) == 1
    assert "try again later" in ctx.sent[0][0][0].lower()
    assert "Registration/consent check failed" in caplog.text
