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

    async def defer(**_: object) -> None:
        done.return_value = True

    return SimpleNamespace(
        id=5, guild_id=9, guild=SimpleNamespace(id=9, name="Server"),
        response=SimpleNamespace(
            send_message=mock.AsyncMock(), edit_message=mock.AsyncMock(side_effect=defer),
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


class FakeMessage:
    """A posted role menu that remembers its edits and reactions."""

    def __init__(self, id: int):
        self.id, self.shown, self.reactions, self.deleted = id, {}, [], False

    async def edit(self, **shown: object) -> "FakeMessage":
        self.shown = shown
        return self

    async def add_reaction(self, emoji: str) -> None:
        self.reactions.append(SimpleNamespace(emoji=emoji, me=True))

    async def clear_reaction(self, emoji: str) -> None:
        self.reactions = [reaction for reaction in self.reactions if reaction.emoji != emoji]

    async def delete(self) -> None:
        self.deleted = True


def role_id(number: int) -> int:
    return 800000000000000000 + number


class RolesTest(TemporaryData, unittest.IsolatedAsyncioTestCase):
    """Roles 1 to 20 can be given out, 30 is above the bot, and 31 can ban members."""

    def setUp(self):
        super().setUp()
        self.message = FakeMessage(5)
        self.message.guild = self.guild = mock.Mock(spec=discord.Guild)
        self.guild.id, self.guild.owner_id = 9, 1
        self.guild.emojis = [mock.MagicMock(id=HERE, is_usable=lambda: True)]
        self.guild.emojis[0].name = "here"
        self.guild.emojis[0].__str__ = lambda _: f"<:here:{HERE}>"
        numbers = [*range(1, 21), 25, 30, 31]
        self.made = {
            role_id(number): discord.Role(guild=self.guild, state=None, data={
                "id": role_id(number), "name": f"role{number}", "position": number,
                "permissions": discord.Permissions(ban_members=number == 31).value,
            })
            for number in numbers
        }
        self.guild.get_role = self.made.get
        self.guild.me.top_role = self.made[role_id(25)]
        self.guild.me.guild_permissions = discord.Permissions(manage_roles=True)
        self.guild.default_role = None
        self.made[role_id(31)].position = 2
        self.channel = mock.Mock(id=3, mention="<#3>", guild=self.guild)
        self.channel.name = "roles"
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.get_partial_message.return_value = self.message
        self.channel.send = mock.AsyncMock(return_value=self.message)
        self.guild.get_channel.return_value = self.channel
        self.guild.get_channel_or_thread.return_value = self.channel
        self.client = SimpleNamespace(
            user=SimpleNamespace(id=2), get_guild=lambda _: self.guild
        )

    def cog(self, menus: dict | None = None) -> Roles.Roles:
        if menus is not None:
            _storage.save_json(Roles.DATA_FILE, {"auto_roles": {}, "menus": menus})
        return Roles.Roles(self.client)

    def menu(self, *numbers: int, **changes: object) -> dict:
        """A menu record as it was saved before the buttons, unless `buttons=True`."""
        return {
            "guild_id": 9, "channel_id": 3, "title": "Colours", "description": None,
            "role_ids": [role_id(number) for number in numbers],
            "role_emojis": {
                str(role_id(number)): chr(0x1F1E6 + number) for number in numbers
            },
        } | changes

    def click(self, admin: bool = True) -> SimpleNamespace:
        interaction = fake_interaction()
        interaction.guild = self.guild
        interaction.permissions = discord.Permissions(administrator=admin)
        interaction.user = mock.Mock(id=1, top_role=self.made[role_id(30)], roles=[])
        interaction.user.add_roles = mock.AsyncMock()
        interaction.user.remove_roles = mock.AsyncMock()
        return interaction

    def assert_fits_discord(self, view: discord.ui.LayoutView) -> None:
        self.assertLessEqual(view.content_length(), Quiz.MAX_LAYOUT_LEN)
        self.assertLessEqual(view.total_children_count, 40)
        self.assertTrue(view.to_components())

    def shown(self, interaction: SimpleNamespace) -> discord.ui.LayoutView:
        """The screen `interaction` ended on, after checking that Discord accepts it."""
        calls = (
            interaction.edit_original_response.call_args
            or interaction.response.edit_message.call_args
        )
        self.assert_fits_discord(calls.kwargs["view"])
        return calls.kwargs["view"]

    async def press(self, view: discord.ui.LayoutView, label: str) -> SimpleNamespace:
        interaction = self.click()
        self.assertTrue(await view.interaction_check(interaction))
        await buttons(view)[label].callback(interaction)
        return interaction

    async def submit(self, modal: discord.ui.Modal, **values: object) -> SimpleNamespace:
        """Fill in some of a pop-up's fields as Discord would, and submit it."""
        self.assertLessEqual(len(modal.children), 5)
        self.assertTrue(modal.to_components())
        for name, value in values.items():
            field = getattr(modal, name)
            if isinstance(field, discord.ui.TextInput):
                field._value = value
            else:
                field._values = value
        interaction = self.click()
        self.assertTrue(await modal.interaction_check(interaction))
        await modal.on_submit(interaction)
        return interaction

    async def tap(
        self, cog: Roles.Roles, number: int, has: bool = False, ephemeral: bool = False,
        message_id: int = 5,
    ) -> tuple[str, SimpleNamespace]:
        """A member taps a role's button; returns the private reply and the member."""
        interaction = self.click(admin=False)
        interaction.user.roles = [self.made[role_id(number)]] if has else []
        interaction.type = discord.InteractionType.component
        interaction.data = {"custom_id": f"role:{role_id(number)}"}
        interaction.message = SimpleNamespace(
            id=message_id, flags=SimpleNamespace(ephemeral=ephemeral)
        )
        interaction.response.defer = mock.AsyncMock()
        await cog.on_interaction(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return interaction.edit_original_response.call_args.kwargs["content"], interaction.user

    def test_deleted_emote_is_not_shown(self):
        for emoji, expected in {
            "🔥": True, f"<:here:{HERE}>": True, "<:gone:700000000000000012>": False, None: False,
        }.items():
            with self.subTest(emoji):
                self.assertEqual(Roles._can_show(emoji, self.guild), expected)

    async def test_a_new_menu_is_previewed_then_posted_once(self):
        cog = self.cog()
        opened = await self.press(Roles.OverviewView(cog, self.guild), "New Menu")
        modal = opened.response.send_modal.call_args.args[0]
        picked = [self.made[role_id(number)] for number in (1, 2, 30, 31)]
        channel = SimpleNamespace(id=3, resolve=lambda: self.channel)
        preview = self.shown(await self.submit(
            modal, title_input="Colours", intro_input="Hi :here: @everyone",
            roles_input=picked, channel_input=[channel],
        ))
        self.assertIn("Preview for <#3>. Nobody else sees it yet.", texts(preview))
        self.assertIn("**Skipped:**", texts(preview))
        self.assertIn(f"Hi <:here:{HERE}>", texts(preview))
        self.assertEqual(list(buttons(preview))[:2], ["role2", "role1"])
        self.assertNotIn("role30", buttons(preview))
        self.assertNotIn("role31", buttons(preview))
        self.channel.send.assert_not_awaited()
        self.assertEqual(cog.state["menus"], {})

        posted = await self.press(preview, "Post")
        await buttons(preview)["Post"].callback(self.click())
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.call_args.kwargs
        self.assertFalse(sent["allowed_mentions"].everyone)
        self.assertEqual([*buttons(sent["view"])], ["role2", "role1"])
        self.assertIn("Posted in <#3>.", texts(self.shown(posted)))
        # Another start of the bot still knows the menu.
        self.assertTrue(self.cog().state["menus"]["5"]["buttons"])

    async def test_a_draft_with_a_problem_is_kept_and_not_posted(self):
        cog = self.cog()
        self.channel.permissions_for.return_value = discord.Permissions.none()
        draft = Roles.MenuEditorView(cog, self.guild, self.menu(1, buttons=True))
        after = self.shown(await self.press(draft, "Post"))
        self.assertIn("You don't have permission to send messages", texts(after))
        self.assertIn("Post", buttons(after))
        self.channel.send.assert_not_awaited()
        await self.press(after, "Discard")
        self.assertEqual(cog.state["menus"], {})

    async def test_a_tap_gives_the_role_and_the_next_one_drops_it(self):
        cog = self.cog({"5": self.menu(1, 2, buttons=True)})
        reply, member = await self.tap(cog, 1)
        self.assertEqual(reply, f"You now have <@&{role_id(1)}>. Tap it again to drop it.")
        member.add_roles.assert_awaited_once()
        reply, member = await self.tap(cog, 1, has=True)
        self.assertIn("You dropped", reply)
        member.remove_roles.assert_awaited_once()

    async def test_a_tap_never_gives_a_role_it_should_not(self):
        cases = {
            "isn't in this menu": (self.menu(1, buttons=True), 2, False),
            "can't give that role": (self.menu(1, 30, buttons=True), 30, False),
            "I can't give that role right now": (self.menu(31, buttons=True), 31, False),
            "only a preview": (self.menu(1, buttons=True), 1, True),
        }
        for expected, (menu, number, ephemeral) in cases.items():
            with self.subTest(expected):
                reply, member = await self.tap(self.cog({"5": menu}), number, ephemeral=ephemeral)
                self.assertIn(expected, reply)
                member.add_roles.assert_not_awaited()
        reply, member = await self.tap(self.cog({}), 1)
        self.assertIn("isn't in use anymore", reply)
        member.add_roles.assert_not_awaited()

    async def test_a_tap_that_fails_says_so(self):
        cog = self.cog({"5": self.menu(1, buttons=True)})
        error = discord.Forbidden(SimpleNamespace(status=403, reason=""), "no")
        interaction = self.click()
        interaction.guild_id = 9
        interaction.message = SimpleNamespace(id=5, flags=SimpleNamespace(ephemeral=False))
        interaction.user.add_roles.side_effect = error
        with self.assertLogs("cogs.Roles", "ERROR"):
            reply = await cog._toggle_role(interaction, role_id(1))
        self.assertIn("couldn't change that role", reply)

    async def test_an_old_menu_stays_on_reactions_until_it_is_switched(self):
        cog = self.cog({"5": self.menu(1, 2)})
        for number in (1, 2):
            await self.message.add_reaction(chr(0x1F1E6 + number))
        member = self.click().user
        member.bot = False
        payload = SimpleNamespace(
            guild_id=9, user_id=1, message_id=5, member=member,
            emoji=discord.PartialEmoji.from_str(chr(0x1F1E6 + 1)),
        )
        await cog.on_raw_reaction_add(payload)
        member.add_roles.assert_awaited_once()

        editor = Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5)
        self.assertIn(Roles.REACTION_FOOTER, texts(editor))
        asked = self.shown(await self.press(editor, "Switch To Buttons"))
        self.assertEqual(self.message.shown, {})
        kept = self.shown(await self.press(asked, "Keep Reactions"))
        self.assertIn("Switch To Buttons", buttons(kept))

        done = self.shown(await self.press(asked, "Switch To Buttons"))
        self.assertIn("uses buttons now", texts(done))
        self.assertNotIn("Switch To Buttons", buttons(done))
        self.assertIsNone(self.message.shown["embed"])
        self.assertEqual([*buttons(self.message.shown["view"])], ["role1", "role2"])
        self.assertEqual(self.message.reactions, [])
        await self.cog().on_raw_reaction_add(payload)
        member.add_roles.assert_awaited_once()

    async def test_roles_that_do_not_fit_go_in_a_second_message(self):
        more = FakeMessage(6)
        self.channel.get_partial_message.side_effect = {5: self.message, 6: more}.get
        self.channel.send = mock.AsyncMock(return_value=more)
        cog = self.cog({"5": self.menu(*range(1, 21))})
        editor = Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5)
        asked = self.shown(await self.press(editor, "Switch To Buttons"))
        self.assertIn("go in a second message", texts(asked))
        await self.press(asked, "Switch To Buttons")
        rest = self.channel.send.call_args.kwargs["view"]
        for view in (self.message.shown["view"], rest):
            self.assert_fits_discord(view)
        self.assertEqual(
            [*buttons(self.message.shown["view"]), *buttons(rest)],
            [f"role{number}" for number in range(1, 21)],
        )
        # Both messages answer, also after a restart.
        cog = self.cog()
        self.assertEqual(cog._find_menu(6), cog.state["menus"]["5"])
        reply, member = await self.tap(cog, 20, message_id=6)
        self.assertIn("You now have", reply)

        # Later changes edit the second message, and post it again if it was deleted.
        menu = cog.state["menus"]["5"]
        self.assertIsNone(await cog._push_menu(self.guild, 5, menu))
        self.assertEqual([*buttons(more.shown["view"])], ["role19", "role20"])
        self.channel.send.assert_awaited_once()
        await cog.on_raw_message_delete(SimpleNamespace(message_id=6))
        self.assertNotIn("more_id", self.cog().state["menus"]["5"])
        self.assertIsNone(await cog._push_menu(self.guild, 5, cog.state["menus"]["5"]))
        self.assertEqual(self.channel.send.await_count, 2)

        # With fewer roles it isn't needed anymore.
        fewer = dict(cog.state["menus"]["5"], role_ids=menu["role_ids"][:18])
        self.assertIsNone(await cog._push_menu(self.guild, 5, fewer))
        self.assertTrue(more.deleted)
        self.assertNotIn("more_id", cog.state["menus"]["5"])

    async def test_a_refused_change_leaves_no_second_message_behind(self):
        more = FakeMessage(6)
        self.channel.get_partial_message.side_effect = {5: self.message, 6: more}.get
        self.channel.send = mock.AsyncMock(return_value=more)
        refused = discord.HTTPException(SimpleNamespace(status=400, reason=""), "no")
        cog = self.cog({"5": self.menu(*range(1, 21))})
        before = dict(cog.state["menus"]["5"])
        self.message.edit = mock.AsyncMock(side_effect=refused)
        problem = await cog._push_menu(self.guild, 5, Roles._as_buttons(before))
        self.assertIn("Nothing changed", problem)
        self.assertTrue(more.deleted)
        self.assertEqual(cog.state["menus"]["5"], before)

        # The same when a new menu can't be posted whole.
        self.channel.send.side_effect = [self.message, refused]
        with self.assertRaises(discord.HTTPException):
            await self.cog({})._post_menu(self.channel, self.menu(*range(1, 21), buttons=True))
        self.assertTrue(self.message.deleted)

    async def test_switch_all_reports_what_it_could_not_switch(self):
        gone = FakeMessage(7)
        missing = discord.NotFound(SimpleNamespace(status=404, reason=""), "gone")
        gone.edit = mock.AsyncMock(side_effect=missing)
        messages = {5: self.message, 7: gone, 8: FakeMessage(8)}
        self.channel.get_partial_message.side_effect = messages.get
        self.channel.permissions_for.return_value = discord.Permissions(
            discord.Permissions.all().value & ~discord.Permissions(manage_messages=True).value
        )
        cog = self.cog({
            "5": self.menu(1, 2), "7": self.menu(3, title="Lost"),
            "8": self.menu(4, title="Long", description="d" * 3900),
            "9": self.menu(5, buttons=True),
        })
        asked = self.shown(await self.press(
            Roles.OverviewView(cog, self.guild), "Switch All To Buttons"
        ))
        self.assertIn("Switch 3 menus to buttons?", texts(asked))
        self.assertIn("I don't have **Manage Messages** in <#3>", texts(asked))
        self.assertEqual(self.message.shown, {})
        self.assertIn("Switch All To Buttons", buttons(self.shown(
            await self.press(asked, "Keep Reactions")
        )))

        interaction = self.click()
        await buttons(asked)["Switch All To Buttons"].callback(interaction)
        done = texts(interaction.edit_original_response.call_args.kwargs["view"])
        self.assertIn("1 menu uses buttons now.", done)
        self.assertIn("**Lost:** Its message was deleted", done)
        self.assertIn("**Long:** The menu's text is", done)
        self.assertEqual([*cog.state["menus"]], ["5", "8", "9"])
        # A second click does nothing.
        await buttons(asked)["Switch All To Buttons"].callback(self.click())
        gone.edit.assert_awaited_once()

    async def test_switching_drops_the_letters_and_keeps_the_colours(self):
        emotes = {str(role_id(1)): chr(0x1F1E6), str(role_id(2)): "🔥"}
        menu = Roles._as_buttons(self.menu(1, 2, role_emojis=emotes))
        self.assertEqual(menu["role_emojis"], {str(role_id(2)): "🔥"})
        plain = Roles._menu_views(menu, self.guild)[0]
        self.assertNotIn("<@&", texts(plain))
        self.made[role_id(1)]._colour = 0xFF0000
        coloured = Roles._menu_views(menu, self.guild)[0]
        self.assertIn(f"<@&{role_id(1)}> <@&{role_id(2)}>", texts(coloured))

    async def test_a_role_the_bot_cannot_give_for_now_keeps_its_button(self):
        cog = self.cog({"5": self.menu(1, 2, buttons=True)})
        self.guild.me.top_role = self.made[role_id(2)]
        self.assertIsNone(await cog._push_menu(self.guild, 5, cog.state["menus"]["5"]))
        self.assertEqual([*buttons(self.message.shown["view"])], ["role1", "role2"])
        reply, member = await self.tap(cog, 2)
        self.assertIn("can't give that role right now", reply)
        member.add_roles.assert_not_awaited()

    async def test_an_old_menu_can_still_be_edited(self):
        cog = self.cog({"5": self.menu(1)})
        editor = Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5)
        modal = (await self.press(editor, "Edit")).response.send_modal.call_args.args[0]
        self.assertIsNone(modal.channel_input)
        self.assertEqual(modal.roles_input.max_values, 20)
        after = self.shown(await self.submit(
            modal, title_input="Colors", intro_input="",
            roles_input=[self.made[role_id(1)], self.made[role_id(3)]],
        ))
        self.assertIn("Saved.", texts(after))
        self.assertEqual(self.message.shown["embed"].title, "Colors")
        self.assertEqual(len(self.message.reactions), 2)
        self.assertNotIn("buttons", cog.state["menus"]["5"])

        # Two roles can't share a reaction.
        modal = (await self.press(after, "Change Emotes")).response.send_modal.call_args.args[0]
        used = cog.state["menus"]["5"]["role_emojis"][str(role_id(1))]
        after = self.shown(await self.submit(
            modal, role_input=[str(role_id(3))], picker=[], typed=used
        ))
        self.assertIn("already used", texts(after))

    async def test_emotes_of_a_button_menu(self):
        gone = {str(role_id(1)): "<:gone:700000000000000012>"}
        cog = self.cog({"5": self.menu(1, 2, buttons=True, role_emojis=gone)})
        editor = Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5)
        self.assertIsNone(buttons(editor)["role1"].emoji)
        for typed, picker, saved in (
            ("🔥", [], "🔥"), ("", [f"<:here:{HERE}>"], f"<:here:{HERE}>"), ("", [], None),
            ("words", [], None),
        ):
            with self.subTest(typed=typed, picker=picker):
                opened = await self.press(editor, "Change Emotes")
                editor = self.shown(await self.submit(
                    opened.response.send_modal.call_args.args[0],
                    role_input=[str(role_id(2))], picker=picker, typed=typed,
                ))
                emotes = cog.state["menus"]["5"]["role_emojis"]
                self.assertEqual(emotes.get(str(role_id(2))), saved)
        self.assertIn("isn't a single emote", texts(editor))

    async def test_nothing_is_saved_when_discord_refuses_a_change(self):
        cog = self.cog({"5": self.menu(1, buttons=True)})
        editor = Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5)
        refused = discord.HTTPException(SimpleNamespace(status=400, reason=""), "Invalid emoji")
        self.message.edit = mock.AsyncMock(side_effect=refused)
        interaction = self.click()
        await editor.apply(interaction, "Saved.", self.menu(1, 2, buttons=True))
        self.assertIn("Discord refused that", texts(self.shown(interaction)))
        self.assertEqual(len(cog.state["menus"]["5"]["role_ids"]), 1)

        # The same for a draft, where the preview is what Discord refuses.
        draft = Roles.MenuEditorView(cog, self.guild, self.menu(1, buttons=True))
        interaction = self.click()
        interaction.edit_original_response.side_effect = [refused, None]
        await draft.apply(interaction, "Saved.", self.menu(1, 2, buttons=True))
        self.assertIn("Discord refused that", texts(self.shown(interaction)))
        self.assertNotIn("role2", buttons(self.shown(interaction)))

    async def test_the_largest_menu_fits_everywhere(self):
        numbers = range(1, Roles.MAX_MENU_ROLES + 1)
        for number in numbers:
            self.made[role_id(number)]._colour = 0xFF0000
        for with_buttons in (True, False):
            menu = self.menu(
                *numbers, title="t" * 256, description="d" * 3140, buttons=with_buttons
            )
            self.assertIsNone(Roles._menu_problem(menu, self.guild))
            for message_id in (None, 5):
                view = Roles.MenuEditorView(self.cog(), self.guild, menu, message_id, "n" * 5000)
                self.assert_fits_discord(view)
        menu["buttons"] = True
        posted = Roles._menu_views(menu, self.guild)
        self.assertEqual([len(buttons(view)) for view in posted], [18, 2])
        for view in posted:
            self.assert_fits_discord(view)
            self.assertTrue(view.is_persistent())
            # One role per line.
            self.assertTrue(all(
                len(row.children) == 1 for row in view.walk_children()
                if isinstance(row, discord.ui.ActionRow)
            ))
        cog = self.cog({str(number): menu for number in range(1, 40)})
        cog._set_auto_roles(9, [role_id(number) for number in range(1, 31)])
        self.assert_fits_discord(Roles.OverviewView(cog, self.guild, "n" * 5000))

    async def test_a_deleted_or_renamed_role_updates_the_buttons(self):
        cog = self.cog({"5": self.menu(1, 2, buttons=True)})
        old = self.made[role_id(1)]
        self.made[role_id(1)] = discord.Role(guild=self.guild, state=None, data={
            "id": role_id(1), "name": "Crimson", "position": 1, "permissions": "0",
        })
        await cog.on_guild_role_update(old, self.made[role_id(1)])
        self.assertIn("Crimson", buttons(self.message.shown["view"]))
        await cog.on_guild_role_delete(self.made.pop(role_id(1)))
        self.assertEqual([*buttons(self.message.shown["view"])], ["role2"])
        self.assertEqual(self.cog().state["menus"]["5"]["role_ids"], [role_id(2)])

    async def test_deleting_a_menu_asks_first(self):
        cog = self.cog({"5": self.menu(1, buttons=True)})
        editor = Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5)
        asked = self.shown(await self.press(editor, "Delete Menu"))
        self.assertFalse(self.message.deleted)
        after = self.shown(await self.press(asked, "Delete Menu"))
        self.assertTrue(self.message.deleted)
        self.assertIn("None yet.", texts(after))
        # An editor that was still open goes back to the list.
        interaction = self.click()
        self.assertFalse(await editor.interaction_check(interaction))
        self.assertIn("That menu was deleted.", texts(self.shown(interaction)))

    async def test_auto_roles_are_set_in_one_pop_up(self):
        cog = self.cog({})
        cog._set_auto_roles(9, [role_id(1), role_id(2), role_id(99)])
        view = Roles.OverviewView(cog, self.guild)
        self.assertIn("a deleted role ⚠️", texts(view))
        modal = (await self.press(view, "Change Auto-Roles")).response.send_modal.call_args.args[0]
        after = self.shown(await self.submit(
            modal, roles_input=[self.made[role_id(number)] for number in (2, 3, 31)]
        ))
        self.assertEqual(self.cog()._auto_roles(9), [role_id(2), role_id(3)])
        self.assertIn("**Skipped:**", texts(after))
        modal = (await self.press(after, "Change Auto-Roles")).response.send_modal.call_args.args[0]
        after = self.shown(await self.submit(modal, roles_input=[]))
        self.assertIn("New members get no roles.", texts(after))

    async def test_only_admins_can_open_or_keep_using_the_panel(self):
        cog = self.cog({"5": self.menu(1, buttons=True)})
        self.assertFalse(await cog.interaction_check(self.click(admin=False)))
        self.assertTrue(await cog.interaction_check(self.click()))
        self.assertEqual([command.name for command in cog.walk_app_commands()], ["roles"])
        for view in (
            Roles.OverviewView(cog, self.guild),
            Roles.MenuEditorView(cog, self.guild, cog.state["menus"]["5"], 5),
            Roles.AutoRolesModal(Roles.OverviewView(cog, self.guild), self.guild),
        ):
            self.assertFalse(await view.interaction_check(self.click(admin=False)))


if __name__ == "__main__":
    unittest.main()
