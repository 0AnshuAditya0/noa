import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import db
import cogs.platforms as platforms
from cogs.platforms import AccountsPanelView, Platforms, UnlinkConfirmView


def _walk_items(view):
    for item in view.children:
        yield item
        yield from _walk_children(item)


def _walk_children(item):
    for child in getattr(item, "children", ()):
        yield child
        yield from _walk_children(child)


def _make_panel(user_id=951):
    db.create_user(user_id, f"accounts{user_id}")
    links = db.list_links(user_id)
    stats = {platform: None for platform in platforms.ADAPTERS}
    panel = AccountsPanelView(
        user_id,
        ">",
        SimpleNamespace(_sync_cooldown={}),
        links,
        stats,
    )
    return panel


def _button(view, label, platform):
    buttons = [
        item for item in _walk_items(view)
        if isinstance(item, discord.ui.Button) and item.label == label
    ]
    return buttons[sorted(platforms.ADAPTERS).index(platform)]


def test_accounts_command_surface_is_components_v2_and_has_actions_for_each_adapter():
    panel = _make_panel()
    assert isinstance(panel, discord.ui.LayoutView)
    assert panel.has_components_v2()
    text = "\n".join(
        item.content for item in _walk_items(panel)
        if isinstance(item, discord.ui.TextDisplay)
    )
    for platform in platforms.ADAPTERS:
        assert platform.title() in text
    labels = [item.label for item in _walk_items(panel) if isinstance(item, discord.ui.Button)]
    assert labels == ["Link", "Verify", "Unlink", "Sync"] * len(platforms.ADAPTERS)


def test_accounts_command_sends_the_v2_panel():
    user_id = 956
    db.create_user(user_id, "accounts-command")
    message = SimpleNamespace()
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=user_id),
        prefix=">",
        send=AsyncMock(return_value=message),
    )

    async def invoke():
        cog = Platforms(SimpleNamespace(wait_until_ready=AsyncMock()))
        cog.platform_sync_loop.cancel()
        await Platforms.accounts.callback(cog, ctx)

    asyncio.run(invoke())
    ctx.send.assert_awaited_once()
    panel = ctx.send.await_args.kwargs["view"]
    assert isinstance(panel, AccountsPanelView)
    assert panel.has_components_v2()
    assert panel.message is message


def test_accounts_panel_restricts_interactions_to_command_user():
    panel = _make_panel()
    response = SimpleNamespace(send_message=AsyncMock())
    interaction = SimpleNamespace(user=SimpleNamespace(id=999), response=response)
    assert asyncio.run(panel.interaction_check(interaction)) is False
    response.send_message.assert_awaited_once_with("This isn't your menu.", ephemeral=True)


def test_link_button_opens_platform_modal_and_submission_shows_private_steps(monkeypatch):
    panel = _make_panel()
    adapter = SimpleNamespace(
        fetch_profile=AsyncMock(return_value={"exists": True}),
        verification_field_label="profile bio",
    )
    monkeypatch.setitem(platforms.ADAPTERS, "codeforces", adapter)

    response = SimpleNamespace(send_modal=AsyncMock())
    interaction = SimpleNamespace(response=response)
    asyncio.run(_button(panel, "Link", "codeforces").callback(interaction))
    response.send_modal.assert_awaited_once()
    modal = response.send_modal.await_args.args[0]
    assert modal.platform == "codeforces"

    modal.handle_input._value = "handle951"
    modal_response = SimpleNamespace(send_message=AsyncMock())
    submit_interaction = SimpleNamespace(response=modal_response)
    panel.refresh = AsyncMock()
    asyncio.run(modal.on_submit(submit_interaction))

    link = db.get_link(panel.owner_id, "codeforces")
    assert link["handle"] == "handle951"
    assert link["verified"] == 0
    sent_embed = modal_response.send_message.await_args.kwargs["embed"]
    assert link["token"] in sent_embed.description
    assert "profile bio" in sent_embed.description
    modal_response.send_message.assert_awaited_once_with(embed=sent_embed, ephemeral=True)
    panel.refresh.assert_awaited_once()


def test_verify_checks_handle_ownership_before_marking_verified(monkeypatch):
    panel = _make_panel(952)
    db.create_pending_link(952, "codeforces", "shared-handle", "noa-test")
    panel.links = {link["platform"]: link for link in db.list_links(952)}
    adapter = SimpleNamespace(
        get_verification_field=AsyncMock(return_value="bio noa-test"),
        verification_field_label="profile",
    )
    monkeypatch.setitem(platforms.ADAPTERS, "codeforces", adapter)
    monkeypatch.setattr(platforms.db, "handle_verified_by", lambda *args: 12345)
    monkeypatch.setattr(platforms, "sync_one", AsyncMock())

    response = SimpleNamespace(defer=AsyncMock())
    followup = SimpleNamespace(send=AsyncMock())
    interaction = SimpleNamespace(response=response, followup=followup)
    asyncio.run(_button(panel, "Verify", "codeforces").callback(interaction))

    assert db.get_link(952, "codeforces")["verified"] == 0
    platforms.sync_one.assert_not_awaited()
    followup.send.assert_awaited_once_with(
        "That handle was just verified by someone else.",
        ephemeral=True,
    )


def test_verify_success_runs_existing_sync_and_updates_link(monkeypatch):
    panel = _make_panel(953)
    db.create_pending_link(953, "codeforces", "handle953", "noa-token")
    panel.links = {link["platform"]: link for link in db.list_links(953)}
    adapter = SimpleNamespace(
        get_verification_field=AsyncMock(return_value="bio noa-token"),
        verification_field_label="profile",
    )
    monkeypatch.setitem(platforms.ADAPTERS, "codeforces", adapter)
    monkeypatch.setattr(
        platforms,
        "sync_one",
        AsyncMock(return_value={"total_solved": 12}),
    )
    panel.refresh = AsyncMock()

    response = SimpleNamespace(defer=AsyncMock())
    followup = SimpleNamespace(send=AsyncMock())
    interaction = SimpleNamespace(response=response, followup=followup)
    asyncio.run(_button(panel, "Verify", "codeforces").callback(interaction))

    assert db.get_link(953, "codeforces")["verified"] == 1
    platforms.sync_one.assert_awaited_once()
    panel.refresh.assert_awaited_once()
    assert "verified and synced: 12 solved" in followup.send.await_args.args[0]


def test_unlink_requires_confirmation_and_clears_link_after_confirm():
    panel = _make_panel(954)
    db.create_pending_link(954, "codeforces", "handle954", "noa-token")
    panel.links = {link["platform"]: link for link in db.list_links(954)}
    panel.message = SimpleNamespace(edit=AsyncMock())
    response = SimpleNamespace(send_message=AsyncMock())
    interaction = SimpleNamespace(response=response)
    asyncio.run(_button(panel, "Unlink", "codeforces").callback(interaction))

    response.send_message.assert_awaited_once()
    confirm_view = response.send_message.await_args.kwargs["view"]
    assert isinstance(confirm_view, UnlinkConfirmView)
    assert db.get_link(954, "codeforces") is not None

    confirm_response = SimpleNamespace(edit_message=AsyncMock())
    confirm_interaction = SimpleNamespace(
        user=SimpleNamespace(id=954),
        response=confirm_response,
    )
    confirm_button = next(
        item for item in confirm_view.children
        if isinstance(item, discord.ui.Button) and item.label == "Unlink"
    )
    asyncio.run(confirm_button.callback(confirm_interaction))
    assert db.get_link(954, "codeforces") is None
    confirm_response.edit_message.assert_awaited_once_with(
        content="Unlinked `codeforces` and cleared its cached data.",
        view=None,
    )


def test_sync_button_uses_existing_sync_service_and_user_cooldown(monkeypatch):
    panel = _make_panel(955)
    db.create_pending_link(955, "codeforces", "handle955", "noa-token")
    db.set_verified(955, "codeforces")
    panel.links = {link["platform"]: link for link in db.list_links(955)}
    panel.refresh = AsyncMock()
    monkeypatch.setitem(
        platforms.ADAPTERS,
        "codeforces",
        SimpleNamespace(),
    )
    sync_one = AsyncMock(return_value={
        "total_solved": 9,
        "new_solves": 2,
        "rating": 1500,
    })
    monkeypatch.setattr(platforms, "sync_one", sync_one)
    response = SimpleNamespace(defer=AsyncMock())
    followup = SimpleNamespace(send=AsyncMock())
    interaction = SimpleNamespace(response=response, followup=followup)

    asyncio.run(_button(panel, "Sync", "codeforces").callback(interaction))
    sync_one.assert_awaited_once()
    assert panel.platform_cog._sync_cooldown[955] > 0
    assert "+2 new" in followup.send.await_args.args[0]
    panel.refresh.assert_awaited_once()


def test_legacy_link_and_unlink_commands_remain_registered():
    command_names = {command.name for command in Platforms.__cog_commands__}
    assert {"accounts", "link", "unlink", "sync"} <= command_names
