import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

import dsa_library
import cogs.dsa as dsa_cog


def _interaction(user_id=701):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
            is_done=MagicMock(return_value=False),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        message=SimpleNamespace(),
    )


def test_category_selection_defers_and_builds_entry_list_off_event_loop(monkeypatch):
    select = dsa_cog.CategorySelect(701, ">", set())
    select._values = ["algorithms"]
    original_view = dsa_cog.EntryListView
    main_thread = threading.get_ident()
    constructor_threads = []

    def track_constructor(*args, **kwargs):
        constructor_threads.append(threading.get_ident())
        return original_view(*args, **kwargs)

    monkeypatch.setattr(dsa_cog, "EntryListView", track_constructor)
    interaction = _interaction()
    asyncio.run(select.callback(interaction))

    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once()
    assert constructor_threads and constructor_threads[0] != main_thread
    assert isinstance(
        interaction.edit_original_response.await_args.kwargs["view"],
        original_view,
    )


def test_opening_entry_defers_and_reads_library_off_event_loop(monkeypatch):
    entry_id = next(iter(dsa_library.index_by_id()))
    original_get_entry = dsa_library.get_entry
    main_thread = threading.get_ident()
    read_threads = []

    def track_get_entry(requested_id):
        read_threads.append(threading.get_ident())
        return original_get_entry(requested_id)

    monkeypatch.setattr(dsa_library, "get_entry", track_get_entry)
    interaction = _interaction()
    asyncio.run(
        dsa_cog._show_entry(
            interaction,
            owner_id=701,
            prefix=">",
            entry_id=entry_id,
        )
    )

    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once()
    assert read_threads and all(thread_id != main_thread for thread_id in read_threads)
    assert isinstance(
        interaction.edit_original_response.await_args.kwargs["view"],
        dsa_cog.EntryView,
    )


def test_dsa_view_reports_callback_errors_to_user():
    view = dsa_cog.HubView(701, ">")
    interaction = _interaction()
    error = ValueError("bad entry")
    item = discord.ui.Button(label="open")
    asyncio.run(view.on_error(interaction, error, item))
    interaction.response.send_message.assert_awaited_once_with(
        "Couldn't open that DSA item. Please try again.",
        ephemeral=True,
    )

