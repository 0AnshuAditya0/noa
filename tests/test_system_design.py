import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

import db
import roadmaps
from cogs.system_design import SystemDesign, SystemDesignView, load_lessons


def _walk_items(view):
    for item in view.children:
        yield item
        yield from _walk_children(item)


def _walk_children(item):
    for child in getattr(item, "children", ()):
        yield child
        yield from _walk_children(child)


def _buttons(view):
    return [item for item in _walk_items(view) if isinstance(item, discord.ui.Button)]


def _button(view, label):
    return next(button for button in _buttons(view) if button.label == label)


def _click(button, user_id):
    response = SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock())
    interaction = SimpleNamespace(user=SimpleNamespace(id=user_id), response=response)
    asyncio.run(button.callback(interaction))
    return response


def test_json_lessons_cover_requested_topics_and_reference_existing_roadmaps():
    lessons = load_lessons()
    assert [lesson["id"] for lesson in lessons] == [
        "scaling",
        "load-balancing",
        "caching",
        "database-indexing",
        "message-queues",
    ]
    paths = roadmaps.load_roadmaps()
    for lesson in lessons:
        assert lesson["example"]
        assert lesson["tradeoff_question"]
        assert len(lesson["quiz"]) == 3
        for ref in lesson["roadmap_refs"]:
            assert roadmaps.get_subtopic(paths[ref["path_id"]], ref["topic_id"]) is not None


def test_completion_is_idempotent_and_isolated_per_user():
    assert db.mark_system_design_completed(501, "scaling") is True
    assert db.mark_system_design_completed(501, "scaling") is False
    assert db.mark_system_design_completed(502, "caching") is True
    assert db.system_design_completed_ids(501) == {"scaling"}
    assert db.system_design_completed_ids(502) == {"caching"}


def test_components_v2_quiz_records_completion_after_all_three_answers():
    user_id = 503
    lessons = load_lessons()
    view = SystemDesignView(user_id, ">", lessons, set())
    assert view.has_components_v2()
    assert [button.label for button in _buttons(view)[:5]] == [
        lesson["title"] for lesson in lessons
    ]
    assert "Trade-off question" in "\n".join(
        item.content for item in _walk_items(view)
        if isinstance(item, discord.ui.TextDisplay)
    )

    _click(_button(view, "Start 3-question quiz"), user_id)
    assert view.mode == "question"
    for index, question in enumerate(view.lesson["quiz"]):
        chosen_index = question["answer_index"]
        if index == 1:
            chosen_index = (chosen_index + 1) % len(question["choices"])
        answer = _button(view, question["choices"][chosen_index])
        _click(answer, user_id)
        assert view.mode == "feedback"
        if index == 1:
            assert "Not quite" in "\n".join(
                item.content for item in _walk_items(view)
                if isinstance(item, discord.ui.TextDisplay)
            )
        action_label = "Finish quiz" if index == 2 else "Next question"
        if index == 2:
            assert db.system_design_completed_ids(user_id) == set()
        _click(_button(view, action_label), user_id)
    assert view.mode == "complete"
    assert view.score == 2
    assert db.system_design_completed_ids(user_id) == {"scaling"}
    assert "1/5 lessons complete" in "\n".join(
        item.content for item in _walk_items(view)
        if isinstance(item, discord.ui.TextDisplay)
    )


def test_system_design_view_is_invoker_only():
    view = SystemDesignView(504, ">", load_lessons(), set())
    response = SimpleNamespace(send_message=AsyncMock())
    interaction = SimpleNamespace(user=SimpleNamespace(id=999), response=response)
    assert asyncio.run(view.interaction_check(interaction)) is False
    response.send_message.assert_awaited_once_with("This isn't your menu.", ephemeral=True)


def test_systemdesign_command_sends_the_interactive_lesson_view():
    message = SimpleNamespace()
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=505),
        prefix=">",
        send=AsyncMock(return_value=message),
    )
    cog = SystemDesign(SimpleNamespace())
    asyncio.run(cog.systemdesign.callback(cog, ctx))
    ctx.send.assert_awaited_once()
    view = ctx.send.await_args.kwargs["view"]
    assert isinstance(view, SystemDesignView)
    assert view.owner_id == 505
    assert view.message is message

