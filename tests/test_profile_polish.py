"""Profile Components V2 layout, tab content, and interaction ownership."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import db
from cogs.profile import (
    _PROFILE_CACHE,
    KNOWN_PLATFORMS,
    ProfileView,
    _cached_profile_data,
    progress_bar,
    tier_color,
)


@pytest.fixture(autouse=True)
def _clear_profile_cache():
    _PROFILE_CACHE.clear()
    yield
    _PROFILE_CACHE.clear()


def _walk_items(view):
    def walk(item):
        yield item
        for child in getattr(item, "children", ()):
            yield from walk(child)
    for item in view.children:
        yield from walk(item)


def _text(view):
    return "\n".join(
        item.content for item in _walk_items(view)
        if isinstance(item, discord.ui.TextDisplay)
    )


def _buttons(view):
    return [
        item for item in _walk_items(view)
        if isinstance(item, discord.ui.Button)
    ]


def _view(uid=81, bio="Hi", tab="overview", avatar_url="https://cdn.example/a.png"):
    db.create_user(uid, f"u{uid}", active_path="swe")
    if bio is not None:
        db.update_user(uid, bio=bio)
    data = _cached_profile_data(None, uid, ">")
    return ProfileView(uid, ">", None, uid, f"user{uid}", data, tab, avatar_url)


def test_progress_bar_edges():
    assert progress_bar(0, 0) == "░" * 10
    assert progress_bar(5, 0) == "░" * 10
    assert progress_bar(10, 10) == "█" * 10
    assert progress_bar(0, 10) == "░" * 10
    assert progress_bar(1, 2) == "█" * 5 + "░" * 5
    assert progress_bar(3, 4, width=8) == "█" * 6 + "░" * 2
    assert len(progress_bar(7, 9, width=12)) == 12


def test_tier_colors():
    assert tier_color(None) == discord.Color.dark_grey()
    assert tier_color(1) == discord.Color.gold()
    assert tier_color(3) == discord.Color.gold()
    assert tier_color(4) == discord.Color.light_grey()
    assert tier_color(10) == discord.Color.light_grey()
    assert tier_color(11) == discord.Color.blurple()
    assert tier_color(500) == discord.Color.blurple()


def test_profile_is_components_v2_with_avatar_rank_and_tabs():
    view = _view()
    assert isinstance(view, discord.ui.LayoutView)
    assert view.has_components_v2()
    assert len(view.to_components()) == 1
    assert len(view.children) == 1
    assert isinstance(view.children[0], discord.ui.Container)
    assert "Hi" in _text(view)
    assert "user81" in _text(view)
    assert "Acolyte" in _text(view)
    assert "points" in _text(view)
    assert "█" in _text(view) or "░" in _text(view)
    assert [button.label for button in _buttons(view)] == [
        "Overview", "Platforms", "Roadmap", "Activity"
    ]
    sections = [item for item in _walk_items(view) if isinstance(item, discord.ui.Section)]
    assert len(sections) == 1
    assert isinstance(sections[0].accessory, discord.ui.Thumbnail)
    assert sections[0].accessory.media.url == "https://cdn.example/a.png"


def test_overview_keeps_compact_progress_and_caps_badges():
    db.create_user(86, "u86", active_path="swe")
    db.mark_done(86, "swe", "05.2")
    db.mark_learned(86, "pat.sliding-window")
    data = _cached_profile_data(None, 86, ">")
    data["totals"]["total"] = 1000
    data["clong"] = 100
    data["week_rank"] = 1
    view = ProfileView(86, ">", None, 86, "u86", data)
    body = next(
        item.content for item in _walk_items(view)
        if isinstance(item, discord.ui.TextDisplay) and "**Roadmap**" in item.content
    )
    lines = body.splitlines()
    assert len(lines) <= 10
    roadmap_line = next(line for line in lines if "**Roadmap**" in line)
    dsa_line = next(line for line in lines if "**DSA learned**" in line)
    badge_line = next(line for line in lines if "**Badges**" in line)
    assert "█" in roadmap_line or "░" in roadmap_line
    assert "█" in dsa_line or "░" in dsa_line
    assert "1/80" in dsa_line
    badges = badge_line.split(" · ", 1)[1]
    assert badges.count(" · ") <= 2


def test_unranked_profile_container_uses_grey_accent():
    view = _view(87)
    assert int(view.children[0].accent_color) == int(tier_color(None))


def test_rank_progress_uses_existing_points_and_rank_thresholds():
    db.create_user(82, "rank-user")
    db.create_pending_link(82, "codeforces", "rank-user", "t")
    db.set_verified(82, "codeforces")
    db.write_platform_stats(82, "codeforces", 30, 0, 0, 30)
    data = _cached_profile_data(None, 82, ">")
    view = ProfileView(82, ">", None, 82, "rank-user", data)
    content = _text(view)
    assert "Sentinel" in content
    assert "300 points" in content
    assert "Warden" in content
    assert "300 points remaining" in content


def test_platforms_tab_keeps_existing_link_states_and_stats():
    from platforms import ADAPTERS

    db.create_user(83, "u83", active_path="swe")
    db.create_pending_link(83, "codeforces", "h83", "t")
    data = _cached_profile_data(None, 83, ">")
    view = ProfileView(83, ">", None, 83, "user83", data, tab="platforms")
    content = _text(view)
    assert "linked, not verified yet" in content
    assert "Total:" in content
    without_adapter = [label for plat, label in KNOWN_PLATFORMS if plat not in ADAPTERS]
    for label in without_adapter:
        assert "coming soon" in content


def test_roadmap_tab_preserves_progress_and_profile_details():
    db.create_user(84, "u84", active_path="swe", experience_level="beginner")
    db.mark_done(84, "swe", "05.2")
    data = _cached_profile_data(None, 84, ">")
    view = ProfileView(84, ">", None, 84, "user84", data, tab="roadmap")
    content = _text(view)
    assert "Software Engineering" in content
    assert "1/" in content
    assert "beginner" in content
    assert "Roadmap streak" in content


def test_only_invoker_can_use_tabs_and_owner_can_switch():
    view = _view(85)
    denied_response = SimpleNamespace(send_message=AsyncMock())
    denied = SimpleNamespace(user=SimpleNamespace(id=999), response=denied_response)
    assert asyncio.run(view.interaction_check(denied)) is False
    denied_response.send_message.assert_awaited_once_with("This isn't your menu.", ephemeral=True)

    response = SimpleNamespace(edit_message=AsyncMock())
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=85),
        response=response,
        message=SimpleNamespace(),
    )
    platforms_button = next(button for button in _buttons(view) if button.label == "Platforms")
    asyncio.run(platforms_button.callback(interaction))
    response.edit_message.assert_awaited_once()
    switched_view = response.edit_message.await_args.kwargs["view"]
    assert isinstance(switched_view, discord.ui.LayoutView)
    assert switched_view.tab == "platforms"
