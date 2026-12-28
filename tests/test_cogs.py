"""
Offline checks for the quiz and role menu cogs. They use a temporary data folder
and never connect to Discord. Run with: python -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import discord

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "src"))

from cogs import Quiz, Roles, _storage  # noqa: E402

HERE = 700000000000000011
DISK_FULL = mock.patch.object(_storage.os, "replace", side_effect=OSError(28, "disk full"))


def pacific(*parts: int) -> int:
    return int(datetime(*parts, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp())


def fake_interaction() -> SimpleNamespace:
    """A click in the quiz panel that remembers what was sent back."""
    done = mock.Mock(return_value=False)

    async def defer() -> None:
        done.return_value = True

    return SimpleNamespace(
        id=5, guild_id=9, guild=SimpleNamespace(id=9, name="Server"),
        response=SimpleNamespace(
            send_message=mock.AsyncMock(), edit_message=mock.AsyncMock(),
            send_modal=mock.AsyncMock(), defer=defer, is_done=done,
        ),
        edit_original_response=mock.AsyncMock(),
    )


def texts(view: discord.ui.LayoutView) -> str:
    return "\n".join(
        item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)
    )


def buttons(view: discord.ui.LayoutView) -> dict[str, discord.ui.Button]:
    return {
        item.label: item for item in view.walk_children() if isinstance(item, discord.ui.Button)
    }


class TemporaryData(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.object(_storage, "DATA_DIR", folder.name)
        patch.start()
        self.addCleanup(patch.stop)


class StorageTest(TemporaryData):
    def test_round_trip_and_missing_file(self):
        self.assertEqual(_storage.load_json("a.json"), {})
        _storage.save_json("a.json", {"x": 1})
        self.assertEqual(_storage.load_json("a.json"), {"x": 1})

    def test_corrupt_file_is_kept_aside(self):
        with open(os.path.join(_storage.DATA_DIR, "a.json"), "w") as f:
            f.write('{"x": ')
        with self.assertLogs(_storage.logger, "ERROR"):
            self.assertEqual(_storage.load_json("a.json"), {})
        self.assertEqual([n[:11] for n in os.listdir(_storage.DATA_DIR)], ["a.json.bad-"])


class QuizTextTest(unittest.TestCase):
    def test_times(self):
        now = pacific(2026, 12, 26, 23, 59)
        for raw, expected in {
            "9:30pm": (2026, 12, 27, 21, 30),
            "12am": (2026, 12, 27, 0, 0),
            "12pm": (2026, 12, 27, 12, 0),
            "21:00": (2026, 12, 27, 21, 0),
            "1/2 12am": (2027, 1, 2, 0, 0),
        }.items():
            with self.subTest(raw):
                self.assertEqual(Quiz._parse_time(raw, now), pacific(*expected))
        for raw in ["9", "13pm", "25:00", "2/30 9am", "12/1/2026 9am", "soon"]:
            with self.subTest(raw), self.assertRaises(ValueError):
                Quiz._parse_time(raw, now)

    def test_next_midnight(self):
        self.assertEqual(
            Quiz._next_midnight(pacific(2026, 12, 31, 23, 59)), pacific(2027, 1, 1)
        )
        self.assertEqual(Quiz._next_midnight(pacific(2027, 1, 1)), pacific(2027, 1, 2))
        # The clocks change on this day, so it is 23 hours long.
        self.assertEqual(Quiz._next_midnight(pacific(2027, 3, 14)), pacific(2027, 3, 15))

    def test_draft(self):
        draft = Quiz._parse_draft("7. Which?\nA) one\nB) two\nmore", "7. b) two. Because")
        self.assertEqual((draft["number"], draft["text"]), (7, "Which?"))
        self.assertEqual((draft["options"], draft["correct"]), (["one", "two\nmore"], "B"))
        for question, answer in [
            ("Which?\nA) one", "A"),
            ("A) one\nB) two", "A"),
            ("Which?\nA) one\nC) two", "A"),
            ("Which?\nA) one\nB) two", "C"),
            ("7. Which?\nA) one\nB) two", "8. A"),
        ]:
            with self.subTest(question), self.assertRaises(ValueError):
                Quiz._parse_draft(question, answer)


class QuizStateTest(TemporaryData, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.channel = SimpleNamespace(
            id=1, guild=SimpleNamespace(id=9),
            send=mock.AsyncMock(return_value=SimpleNamespace(id=100)),
        )
        self.draft = Quiz._parse_draft("Which?\nA) one\nB) two", "B")
        self.draft["ends_at"] = Quiz._now() + 9999

    def quiz(self) -> Quiz.Quiz:
        return Quiz.Quiz(SimpleNamespace(get_channel=lambda _: self.channel))

    async def run_due(self, quiz: Quiz.Quiz) -> None:
        quiz.retry_at.clear()
        await quiz._run_due.coro(quiz)

    async def test_scheduled_question_is_posted_once_when_saving_fails(self):
        quiz = self.quiz()
        quiz._schedule_question(5, self.channel, 1, self.draft)
        with DISK_FULL, self.assertLogs(Quiz.logger, "ERROR"):
            await self.run_due(quiz)
        await self.run_due(quiz)
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_scheduled_question_is_retried_when_discord_refuses(self):
        quiz = self.quiz()
        quiz._schedule_question(5, self.channel, 1, self.draft)
        self.channel.send.side_effect = [RuntimeError("down"), SimpleNamespace(id=100)]
        with self.assertLogs(Quiz.logger, "ERROR"):
            await self.run_due(quiz)
        await self.run_due(quiz)
        self.assertEqual(self.channel.send.await_count, 2)
        saved = self.quiz().state
        self.assertEqual((list(saved["questions"]), saved["scheduled"]), (["100"], {}))

    async def test_answer_that_was_not_saved_is_forgotten(self):
        quiz = self.quiz()
        await quiz._post_question(self.channel, self.draft)
        answers = quiz.state["questions"]["100"]["answers"]
        for _ in range(2):
            with DISK_FULL, self.assertRaises(OSError):
                quiz._record_answer(100, 2, "A")
        self.assertEqual(answers, {})
        quiz._record_answer(100, 2, "A")
        with DISK_FULL, self.assertRaises(OSError):
            quiz._record_answer(100, 2, "B")
        self.assertEqual(answers, {"2": "A"})
        self.assertEqual(self.quiz().state["questions"]["100"]["answers"], {"2": "A"})


class QuizDirectMessageTest(TemporaryData, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.sent: dict[int, list[str]] = {}
        self.quiz = Quiz.Quiz(SimpleNamespace(create_dm=self.create_dm))
        patch = mock.patch.object(Quiz, "DM_PAUSE_SECONDS", 0)
        patch.start()
        self.addCleanup(patch.stop)

    async def create_dm(self, user: discord.Object) -> SimpleNamespace:
        if user.id == 3:
            raise RuntimeError("DMs are closed")

        async def send(embed: discord.Embed) -> None:
            self.sent.setdefault(user.id, []).append(embed.description)

        return SimpleNamespace(send=send)

    def add_question(self, number: int, answers: dict[str, str], **changes: object) -> None:
        draft = Quiz._parse_draft(f"{number}. Ask{number}?\nA) one\nB) two", "B")
        self.quiz.state["questions"][str(number)] = {
            **draft, "guild_id": 9, "channel_id": 1, "revealed": True, "deleted": False,
            "cleared": False, "answers": answers, **changes,
        }

    async def test_everyone_gets_only_their_own_finished_answers(self):
        self.add_question(1, {"3": "A", "1": "B", "2": "A"})
        self.add_question(2, {"1": "A"}, cleared=True)
        self.add_question(3, {"1": "B", "4": "A"}, revealed=False)
        self.add_question(4, {"5": "A"}, guild_id=8)
        with self.assertLogs(Quiz.logger, "WARNING"):
            result = await self.quiz._send_scores(SimpleNamespace(id=9, name="Server"))
        self.assertEqual(result, (2, ["<@3>"]))
        self.assertEqual(set(self.sent), {1, 2})
        first, second = self.sent[1][0], self.sent[2][0]
        self.assertIn("**1 of 2** right", first)
        self.assertIn("✅ **Question 1:** Ask1?\nYour answer: **B)** two", first)
        self.assertIn(
            "❌ **Question 2:** Ask2?\nYour answer: **A)** one\nRight answer: **B)** two", first
        )
        self.assertNotIn("Ask3", first)
        self.assertIn("**0 of 2** right", second)
        self.assertIn("➖ **Question 2:** Ask2?\nYou didn't answer.", second)

    async def test_long_results_are_split_within_the_embed_limit(self):
        for number in range(30):
            self.add_question(
                number, {"1": "A"}, text="long " * 600, options=["one " * 200, "two " * 200]
            )
        await self.quiz._send_scores(SimpleNamespace(id=9, name="Server"))
        pages = self.sent[1]
        self.assertGreater(len(pages), 1)
        self.assertLessEqual(max(map(len, pages)), Quiz.MAX_EMBED_DESCRIPTION_LEN)
        self.assertEqual("".join(pages).count("❌"), 30)

    async def test_nothing_is_sent_before_confirming_and_a_double_click_sends_once(self):
        self.add_question(1, {"1": "B"})
        self.add_question(2, {}, revealed=False)
        interaction = fake_interaction()
        response = interaction.response
        await Quiz.OverviewView(self.quiz, 9)._dm_scores(interaction)
        notice, view = response.send_message.await_args.args[0], (
            response.send_message.await_args.kwargs["view"]
        )
        self.assertIn("1 open or scheduled", notice)
        self.assertEqual(self.sent, {})
        await view.send.callback(interaction)
        await view.send.callback(interaction)
        self.assertEqual(len(self.sent[1]), 1)


class QuizLayoutTest(TemporaryData, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.message = SimpleNamespace(
            edit=mock.AsyncMock(),
            reply=mock.AsyncMock(return_value=SimpleNamespace(jump_url="link")),
        )
        self.channel = SimpleNamespace(
            id=1, mention="#quiz", guild=SimpleNamespace(id=9),
            send=mock.AsyncMock(return_value=SimpleNamespace(id=100, jump_url="link")),
            get_partial_message=lambda _: self.message,
        )
        self.quiz = Quiz.Quiz(SimpleNamespace(get_channel=lambda _: self.channel))

    def assert_fits_discord(self, view: discord.ui.LayoutView) -> None:
        self.assertLessEqual(view.content_length(), Quiz.MAX_LAYOUT_LEN)
        self.assertLessEqual(view.total_children_count, 40)
        self.assertTrue(view.to_components())

    def draft(self, options: list[str], text: str = "Which?") -> Quiz.QuizDraft:
        lines = [f"{letter}) {option}" for letter, option in zip(Quiz.LETTERS, options)]
        draft = Quiz._parse_draft("\n".join([text, *lines]), "B) " + options[1] + ". Because.")
        return {**draft, "ends_at": Quiz._now() + 9999}

    def test_options_are_listed_above_letter_buttons(self):
        view = Quiz.QuestionView(self.quiz, self.draft(["1.5 times", "two\nlines"]))
        self.assertEqual(list(buttons(view)), ["A", "B"])
        self.assertIn("**A)** 1.5 times\n**B)** two\nlines", texts(view))

    def test_open_question_does_not_give_the_answer_away(self):
        view = Quiz.QuestionView(self.quiz, self.draft(["one", "two"]))
        self.assertEqual(len({button.style for button in buttons(view).values()}), 1)
        self.assertNotIn("✅", texts(view))
        self.assertNotIn("Because", texts(view))

    def test_explanation_does_not_repeat_the_option(self):
        for explanation, expected in {
            "Two. Because": "## ✅ B) two\nBecause",
            "two": "## ✅ B) two",
            "Two times is right": "## ✅ B) two\nTwo times is right",
        }.items():
            with self.subTest(explanation):
                draft = {**self.draft(["one", "two"]), "explanation": explanation}
                self.assertEqual(Quiz._answer_text(draft, 999), expected)

    async def test_reveal_replaces_an_old_embed_and_marks_the_answer(self):
        await self.quiz._post_question(self.channel, self.draft(["one", "two"]))
        interaction = fake_interaction()
        question = self.quiz.state["questions"]["100"]
        await Quiz.ManageQuestionView(self.quiz, "100", question)._reveal(interaction)
        edit = self.message.edit.await_args.kwargs
        self.assertIsNone(edit["embed"])
        styles = {label: button.style for label, button in buttons(edit["view"]).items()}
        self.assertEqual(styles["B"], discord.ButtonStyle.success)
        self.assertEqual(styles["A"], discord.ButtonStyle.secondary)
        self.assertTrue(all(button.disabled for button in buttons(edit["view"]).values()))
        self.assertIn("## ✅ B) two", texts(self.message.reply.await_args.kwargs["view"]))
        self.assertNotIn(
            "Reveal now", buttons(interaction.edit_original_response.await_args.kwargs["view"])
        )

    async def test_the_largest_question_fits_on_every_screen(self):
        options = [f"{'long ' * 25}{letter}" for letter in Quiz.LETTERS]
        draft = self.draft(options, text="w" * 1600)
        draft["explanation"] = "e" * Quiz.MAX_ANSWER_LEN
        await self.quiz._post_question(self.channel, draft)
        record = self.quiz.state["questions"]["100"]
        record["answers"] = {str(HERE + i): Quiz.LETTERS[i % 10] for i in range(500)}
        for number in range(25):
            self.quiz.state["questions"][str(HERE + number)] = {
                **record, "number": 999999, "revealed": number % 2 == 0, "guild_id": 9,
            }
        self.quiz._schedule_question(5, self.channel, Quiz._now(), draft)
        form = Quiz.QuestionForm(self.channel, "q", "a")
        for view in (
            Quiz.QuestionView(self.quiz, draft),
            Quiz.QuestionView(self.quiz, draft, revealed=True),
            Quiz.RevealView(draft),
            Quiz.DraftView(self.quiz, form, draft),
            Quiz.ManageQuestionView(self.quiz, "100", record, "n" * 150),
            Quiz.ManageQuestionView(self.quiz, "5", self.quiz.state["scheduled"]["5"]),
            *(Quiz.OverviewView(self.quiz, 9, page, "n" * 200) for page in range(3)),
        ):
            with self.subTest(type(view).__name__):
                self.assert_fits_discord(view)

    async def test_panel_lists_clears_and_pages(self):
        empty = Quiz.OverviewView(self.quiz, 9)
        self.assertEqual(
            [label for label, button in buttons(empty).items() if not button.disabled],
            ["New question"],
        )
        await self.quiz._post_question(self.channel, self.draft(["one", "two"]))
        record = self.quiz.state["questions"].pop("100")
        for number in range(12):
            self.quiz.state["questions"][str(number)] = {
                **record, "number": number, "revealed": number > 0, "answers": {"1": "B"},
            }
        self.quiz.state["questions"]["99"] = {**record, "guild_id": 8, "number": 99}
        first = Quiz.OverviewView(self.quiz, 9)
        self.assertIn("**Open (1)**", texts(first))
        self.assertIn("**Finished (11)**", texts(first))
        self.assertIn("**11 of 11** <@1>", texts(first))
        self.assertNotIn("Question 99", texts(first))
        self.assertTrue(buttons(first)["Previous page"].disabled)
        self.assertTrue(buttons(Quiz.OverviewView(self.quiz, 9, 1))["Next page"].disabled)
        interaction = fake_interaction()
        await first._clear(interaction)
        cleared = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIn("**Open (1)**", texts(cleared))
        self.assertNotIn("Finished (", texts(cleared))
        self.assertIn("11 of 11", self.quiz._scorecard_embed(9, 1).description)

    async def test_form_previews_then_posts_once(self):
        panel = Quiz.OverviewView(self.quiz, 9)
        self.channel.permissions_for = lambda _: discord.Permissions.all()
        self.channel.guild.me = None

        async def submit(**typed: str) -> discord.ui.LayoutView:
            modal = Quiz.QuestionModal(panel, Quiz.QuestionForm())
            self.assertTrue(modal.to_dict())
            modal.channel_input = SimpleNamespace(
                values=[SimpleNamespace(resolve=lambda: self.channel)]
            )
            for name in ("question", "answer", "starts", "ends"):
                setattr(modal, f"{name}_input", SimpleNamespace(value=typed.get(name, "")))
            interaction = fake_interaction()
            await modal.on_submit(interaction)
            return interaction.response.edit_message.await_args.kwargs["view"]

        good = {"question": "Which?\nA) one\nB) two", "answer": "B"}
        for bad in ({"answer": "C"}, {"starts": "soon"}, {"starts": "after last"}, {"ends": "9"}):
            with self.subTest(bad):
                view = await submit(**{**good, **bad})
                self.assertIn("Nothing was posted", texts(view))
                self.assertEqual(list(buttons(view)), ["Edit", "Discard"])
        view = await submit(**good)
        self.assertEqual(view.draft["ends_at"], Quiz._next_midnight(Quiz._now()))
        await view._post(fake_interaction())
        await view._post(fake_interaction())
        self.assertEqual(self.channel.send.await_count, 1)
        scheduled = await submit(**good, starts="after last", ends="off")
        self.assertIn("Schedule", buttons(scheduled))
        interaction = fake_interaction()
        await scheduled._post(interaction)
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(list(self.quiz.state["scheduled"]), ["5"])
        detail = Quiz.ManageQuestionView(self.quiz, "5", self.quiz.state["scheduled"]["5"])
        await detail._cancel(fake_interaction())
        self.assertEqual(self.quiz.state["scheduled"], {})

    async def test_end_time_is_set_for_one_or_all_open_questions(self):
        await self.quiz._post_question(self.channel, self.draft(["one", "two"]))
        questions = self.quiz.state["questions"]
        questions["101"] = {**questions["100"]}
        self.assertIn("1 open question", await self.quiz._set_end_time(9, None, "101"))
        self.assertIsNone(questions["101"]["ends_at"])
        self.assertIsNotNone(questions["100"]["ends_at"])
        self.assertIn("2 open questions", await self.quiz._set_end_time(9, None, None))
        self.assertIsNone(questions["100"]["ends_at"])


class QuizPermissionTest(TemporaryData, unittest.IsolatedAsyncioTestCase):
    async def test_only_admins_and_listed_users_manage_the_quiz(self):
        quiz = Quiz.Quiz(SimpleNamespace())
        for user_id, administrator, command, allowed in (
            (1, True, "quiz", True),
            (HERE, False, "quiz", True),
            (1, False, "quiz", False),
            (1, False, "scorecard", True),
        ):
            with self.subTest(user_id=user_id, administrator=administrator, command=command):
                interaction = SimpleNamespace(
                    user=SimpleNamespace(id=user_id),
                    permissions=discord.Permissions(administrator=administrator),
                    command=SimpleNamespace(qualified_name=command),
                    response=SimpleNamespace(send_message=mock.AsyncMock()),
                )
                with mock.patch.object(Quiz, "QUIZ_ADMIN_IDS", {HERE}):
                    self.assertIs(await quiz.interaction_check(interaction), allowed)
                    if command == "quiz":
                        panel = Quiz.PanelView(quiz)
                        self.assertIs(await panel.interaction_check(interaction), allowed)


class RoleMenuEmoteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = SimpleNamespace(
            emojis=[SimpleNamespace(id=HERE, name="here", is_usable=lambda: True)]
        )

    def test_deleted_emote_is_not_shown(self):
        for emoji, expected in {
            "🔥": True, f"<:here:{HERE}>": True, "<:gone:700000000000000012>": False, None: False,
        }.items():
            with self.subTest(emoji):
                self.assertEqual(Roles._can_show(emoji, self.guild), expected)

    async def test_editor_opens_with_a_deleted_emote(self):
        roles = {
            i: discord.Role(guild=self.guild, state=None, data={"id": i, "name": f"role{i}"})
            for i in (1, 2)
        }
        self.guild.id, self.guild.get_role = 9, roles.get
        menu = {
            "guild_id": 9, "channel_id": 1, "role_ids": [1, 2], "title": "t", "intro": None,
            "role_emojis": {"1": "<:gone:700000000000000012>", "2": f"<:here:{HERE}>"},
        }
        view = Roles.RoleMenuEditorView(
            SimpleNamespace(state={"menus": {"5": menu}}), SimpleNamespace(), 5, self.guild
        )
        emotes = {
            option.label: option.emoji and option.emoji.id
            for item in view.children for option in getattr(item, "options", [])
        }
        self.assertIsNone(emotes["role1"])
        self.assertEqual(emotes["role2"], HERE)


if __name__ == "__main__":
    unittest.main()
