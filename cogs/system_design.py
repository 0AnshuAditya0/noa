"""Short system-design lessons with owner-only, button-based quizzes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import discord
from discord.ext import commands

import db

LESSONS_FILE = Path(__file__).resolve().parent.parent / "data" / "system_design" / "lessons.json"
VIEW_TIMEOUT = 300


def load_lessons() -> list[dict]:
    """Load and validate the JSON lesson catalog."""
    lessons = json.loads(LESSONS_FILE.read_text(encoding="utf-8"))
    if not isinstance(lessons, list) or not lessons:
        raise ValueError("System-design lessons must be a non-empty JSON list.")
    seen: set[str] = set()
    for lesson in lessons:
        if not isinstance(lesson, dict):
            raise ValueError("Each system-design lesson must be a JSON object.")
        lesson_id = lesson.get("id")
        if not isinstance(lesson_id, str) or not lesson_id or lesson_id in seen:
            raise ValueError(f"Invalid or duplicate system-design lesson id: {lesson_id!r}")
        seen.add(lesson_id)
        for field in ("title", "lesson", "example", "tradeoff_question"):
            if not isinstance(lesson.get(field), str) or not lesson[field].strip():
                raise ValueError(f"Lesson {lesson_id!r} is missing {field!r}.")
        quiz = lesson.get("quiz")
        if not isinstance(quiz, list) or len(quiz) != 3:
            raise ValueError(f"Lesson {lesson_id!r} must have exactly three quiz questions.")
        for question in quiz:
            if not isinstance(question, dict):
                raise ValueError(f"Lesson {lesson_id!r} has an invalid quiz question.")
            choices = question.get("choices")
            answer_index = question.get("answer_index")
            if (
                not isinstance(question.get("question"), str)
                or not question["question"].strip()
                or not isinstance(choices, list)
                or len(choices) != 3
                or not all(isinstance(choice, str) and choice.strip() for choice in choices)
                or not isinstance(answer_index, int)
                or isinstance(answer_index, bool)
                or not 0 <= answer_index < len(choices)
                or not isinstance(question.get("explanation"), str)
                or not question["explanation"].strip()
            ):
                raise ValueError(f"Lesson {lesson_id!r} has an invalid quiz question.")
        refs = lesson.get("roadmap_refs")
        if not isinstance(refs, list) or not all(
            isinstance(ref, dict)
            and isinstance(ref.get("path_id"), str)
            and isinstance(ref.get("topic_id"), str)
            for ref in refs
        ):
            raise ValueError(f"Lesson {lesson_id!r} has invalid roadmap references.")
    return lessons


class SystemDesignView(discord.ui.LayoutView):
    """A lesson selector and three-question quiz restricted to its command user."""

    def __init__(
        self,
        owner_id: int,
        prefix: str,
        lessons: list[dict],
        completed: set[str],
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.owner_id = owner_id
        self.prefix = prefix
        self.lessons = lessons
        self.lesson_index = 0
        self.completed = set(completed)
        self.mode = "lesson"
        self.question_index = 0
        self.score = 0
        self.answer_correct = False
        self.message: discord.Message | None = None
        self._build_layout()

    @property
    def lesson(self) -> dict:
        return self.lessons[self.lesson_index]

    @property
    def question(self) -> dict:
        return self.lesson["quiz"][self.question_index]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't your menu.", ephemeral=True)
            return False
        return True

    def _lesson_content(self) -> str:
        lesson = self.lesson
        done = "✅ Completed" if lesson["id"] in self.completed else "Not completed"
        refs = " · ".join(
            f">path {ref['path_id']} (topic {ref['topic_id']})"
            for ref in lesson["roadmap_refs"]
        )
        return (
            f"## {lesson['title']} · {done}\n"
            f"{lesson['lesson']}\n\n"
            f"**Example**\n{lesson['example']}\n\n"
            f"**Trade-off question**\n{lesson['tradeoff_question']}\n\n"
            f"**Related roadmap topics** · {refs}"
        )

    def _content(self) -> str:
        if self.mode == "lesson":
            return self._lesson_content()
        if self.mode == "question":
            return (
                f"## {self.lesson['title']} · Question {self.question_index + 1}/3\n"
                f"{self.question['question']}"
            )
        if self.mode == "feedback":
            correct = "Correct." if self.answer_correct else (
                f"Not quite. The answer is **{self.question['choices'][self.question['answer_index']]}**."
            )
            return (
                f"## Question {self.question_index + 1}/3 · {correct}\n"
                f"{self.question['explanation']}\n\n"
                f"Score so far: {self.score}/{self.question_index + 1}"
            )
        return (
            f"## Quiz complete · {self.score}/3\n"
            f"You completed **{self.lesson['title']}**. Your completion is saved."
        )

    def _build_layout(self) -> None:
        sections = [
            discord.ui.TextDisplay(
                f"# System Design · {len(self.completed)}/{len(self.lessons)} lessons complete"
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(self._content()),
        ]
        lesson_buttons = []
        for index, lesson in enumerate(self.lessons):
            complete_mark = "✅ " if lesson["id"] in self.completed else ""
            button = discord.ui.Button(
                label=f"{complete_mark}{lesson['title']}"[:80],
                style=(
                    discord.ButtonStyle.primary
                    if index == self.lesson_index
                    else discord.ButtonStyle.secondary
                ),
                disabled=index == self.lesson_index,
            )
            button.callback = self._select_lesson_callback(index)
            lesson_buttons.append(button)
        sections.append(discord.ui.ActionRow(*lesson_buttons))

        if self.mode == "lesson":
            action = discord.ui.Button(
                label="Retake quiz" if self.lesson["id"] in self.completed else "Start 3-question quiz",
                style=discord.ButtonStyle.success,
            )
            action.callback = self._start_quiz
            sections.append(discord.ui.ActionRow(action))
        elif self.mode == "question":
            choices = []
            for index, choice in enumerate(self.question["choices"]):
                button = discord.ui.Button(
                    label=choice[:80],
                    style=discord.ButtonStyle.secondary,
                )
                button.callback = self._answer_callback(index)
                choices.append(button)
            sections.append(discord.ui.ActionRow(*choices))
        elif self.mode == "feedback":
            action = discord.ui.Button(
                label="Finish quiz" if self.question_index == 2 else "Next question",
                style=discord.ButtonStyle.primary,
            )
            action.callback = self._advance_quiz
            sections.append(discord.ui.ActionRow(action))
        else:
            action = discord.ui.Button(label="Retake quiz", style=discord.ButtonStyle.success)
            action.callback = self._start_quiz
            sections.append(discord.ui.ActionRow(action))

        self.add_item(discord.ui.Container(*sections, accent_color=discord.Color.blurple()))

    async def _redraw(self, interaction: discord.Interaction) -> None:
        self.clear_items()
        self._build_layout()
        await interaction.response.edit_message(view=self)

    def _select_lesson_callback(self, index: int):
        async def select_lesson(interaction: discord.Interaction) -> None:
            self.lesson_index = index
            self.mode = "lesson"
            self.question_index = 0
            self.score = 0
            await self._redraw(interaction)

        return select_lesson

    async def _start_quiz(self, interaction: discord.Interaction) -> None:
        if self.mode not in ("lesson", "complete"):
            await interaction.response.send_message(
                "Finish the current quiz question first.",
                ephemeral=True,
            )
            return
        self.mode = "question"
        self.question_index = 0
        self.score = 0
        await self._redraw(interaction)

    def _answer_callback(self, choice_index: int):
        async def answer(interaction: discord.Interaction) -> None:
            if self.mode != "question":
                await interaction.response.send_message(
                    "That question is no longer active.",
                    ephemeral=True,
                )
                return
            self.answer_correct = choice_index == self.question["answer_index"]
            if self.answer_correct:
                self.score += 1
            self.mode = "feedback"
            await self._redraw(interaction)

        return answer

    async def _advance_quiz(self, interaction: discord.Interaction) -> None:
        if self.mode != "feedback":
            await interaction.response.send_message(
                "Answer the current question first.",
                ephemeral=True,
            )
            return
        if self.question_index < 2:
            self.question_index += 1
            self.mode = "question"
        else:
            await asyncio.to_thread(
                db.mark_system_design_completed,
                self.owner_id,
                self.lesson["id"],
            )
            self.completed.add(self.lesson["id"])
            self.mode = "complete"
        await self._redraw(interaction)

    async def on_timeout(self) -> None:
        def disable(items) -> None:
            for item in items:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
                disable(getattr(item, "children", ()))

        disable(self.children)
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class SystemDesign(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="systemdesign", aliases=["sd"])
    async def systemdesign(self, ctx: commands.Context) -> None:
        """Learn system-design basics with examples and short quizzes."""
        lessons = await asyncio.to_thread(load_lessons)
        completed = await asyncio.to_thread(db.system_design_completed_ids, ctx.author.id)
        view = await asyncio.to_thread(
            SystemDesignView,
            ctx.author.id,
            ctx.prefix,
            lessons,
            completed,
        )
        view.message = await ctx.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SystemDesign(bot))
