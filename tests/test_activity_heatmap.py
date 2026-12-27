import asyncio
import io
import threading
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from PIL import Image

import db
import cogs.profile as profile
from cogs.profile import (
    ACTIVITY_COLORS,
    ACTIVITY_IMAGE_NAME,
    ProfileView,
    _activity_heatmap_for_user,
    _six_months_before,
    render_activity_heatmap,
)


def _walk_items(view):
    for item in view.children:
        yield item
        yield from _walk_children(item)


def _walk_children(item):
    for child in getattr(item, "children", ()):
        yield child
        yield from _walk_children(child)


def _view(uid, tab="overview", activity_image=None, activity_summary=(0, 0)):
    db.create_user(uid, f"heat{uid}", active_path="swe")
    data = profile._cached_profile_data(None, uid, ">")
    return ProfileView(
        uid, ">", None, uid, f"heat{uid}", data, tab,
        activity_image=activity_image,
        activity_summary=activity_summary,
    )


def test_six_month_window_clamps_month_end_and_leap_day():
    assert _six_months_before(date(2025, 8, 31)) == date(2025, 2, 28)
    assert _six_months_before(date(2024, 8, 31)) == date(2024, 2, 29)
    assert _six_months_before(date(2024, 2, 29)) == date(2023, 8, 29)


def test_activity_heatmap_uses_verified_daily_totals_and_six_month_bounds(monkeypatch):
    uid = 901
    db.create_user(uid, "activity")
    db.create_pending_link(uid, "leetcode", "activity-lc", "token")
    db.set_verified(uid, "leetcode")
    db.create_pending_link(uid, "codeforces", "activity-cf", "token")
    db.upsert_daily(uid, "leetcode", [
        ("2025-02-27", 20),
        ("2025-02-28", 2),
        ("2025-03-01", 3),
        ("2025-09-01", 100),
    ])
    db.upsert_daily(uid, "codeforces", [("2025-03-01", 50)])

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 8, 31, tzinfo=timezone.utc)

    monkeypatch.setattr(profile, "datetime", FrozenDateTime)
    png, active_days, total = _activity_heatmap_for_user(uid)
    assert (active_days, total) == (2, 5)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_heatmap_png_draws_daily_levels_and_ignores_outside_window():
    today = date(2025, 6, 8)
    start = _six_months_before(today)
    png = render_activity_heatmap(
        {start.isoformat(): 1, today.isoformat(): 10},
        today,
    )
    image = Image.open(io.BytesIO(png))
    assert image.format == "PNG"
    assert image.width > 250
    assert image.height > 120

    grid_start = start.fromordinal(start.toordinal() - start.weekday())
    start_offset = (start - grid_start).days
    start_pixel = (38 + (start_offset // 7) * 15 + 2, 27 + (start_offset % 7) * 15 + 2)
    assert image.getpixel(start_pixel) == ACTIVITY_COLORS[1]
    today_offset = (today - grid_start).days
    today_pixel = (38 + (today_offset // 7) * 15 + 2, 27 + (today_offset % 7) * 15 + 2)
    assert image.getpixel(today_pixel) == ACTIVITY_COLORS[4]


def test_activity_tab_generates_off_loop_attaches_image_and_clears_on_switch(monkeypatch):
    uid = 902
    view = _view(uid)
    main_thread = threading.get_ident()
    worker_threads = []
    generated_png = render_activity_heatmap({}, date(2025, 6, 8))

    def fake_activity_data(target_id):
        assert target_id == uid
        worker_threads.append(threading.get_ident())
        return generated_png, 4, 12

    monkeypatch.setattr(profile, "_activity_heatmap_for_user", fake_activity_data)
    response = SimpleNamespace(edit_message=AsyncMock())
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=uid),
        response=response,
        message=SimpleNamespace(),
    )
    activity_button = next(
        item for item in _walk_items(view)
        if isinstance(item, discord.ui.Button) and item.label == "Activity"
    )
    asyncio.run(activity_button.callback(interaction))

    response.edit_message.assert_awaited_once()
    kwargs = response.edit_message.await_args.kwargs
    activity_view = kwargs["view"]
    assert activity_view.tab == "activity"
    assert "4** active days" in "\n".join(
        item.content for item in _walk_items(activity_view)
        if isinstance(item, discord.ui.TextDisplay)
    )
    assert worker_threads and all(thread_id != main_thread for thread_id in worker_threads)
    assert [attachment.filename for attachment in kwargs["attachments"]] == [ACTIVITY_IMAGE_NAME]
    gallery = next(item for item in _walk_items(activity_view) if isinstance(item, discord.ui.MediaGallery))
    assert gallery.items[0].media.url == f"attachment://{ACTIVITY_IMAGE_NAME}"

    platforms_button = next(
        item for item in _walk_items(activity_view)
        if isinstance(item, discord.ui.Button) and item.label == "Platforms"
    )
    asyncio.run(platforms_button.callback(interaction))
    assert response.edit_message.await_args.kwargs["attachments"] == []
