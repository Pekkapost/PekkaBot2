"""
Quiz cog — multiple-choice questions that members answer with one tap.

Slash command for admins and QUIZ_ADMIN_IDS (hidden from non-admins by default):
  /quiz      — a private panel with everyone's scores and every scheduled, open
               and finished question. Its buttons write a new question, set end
               times, DM the scores and clear finished questions. Picking a
               question shows who chose what, and can reveal or cancel it.

Slash command for everyone:
  /scorecard — see your own score and picks (ephemeral)

Members don't need a command to answer: every posted question has one button
per option. A tap is confirmed privately, without saying whether it's right,
and can be changed until the answer is revealed.

**Layout.** Questions, answers and the panel use Discord's Components V2, where
the text and the buttons share one box. Such a message can't have an embed, and
its text may total 4000 characters.

**Privacy.** Nothing public says what anyone picked. Even a "2 of 2 got it
right" count would give picks away in a small quiz, so the reveal has none.
The score card never says whether a pick on an unrevealed question is right.
The score DMs leave unrevealed questions out, and each holds only that member's
own picks.

**Persistent buttons.** Every question uses the same button ids, so one
timeout-free `AnswerView` registered in `cog_load` handles clicks on all of
them after a restart. The question is looked up by the message id.

**Start and end times.** Times are typed in Pacific time. A question ends at
the first midnight after it goes live unless an admin picks another time. Once
its end passes, picks are refused and the `_run_due` loop reveals it within
CHECK_INTERVAL_SECONDS. The same loop then posts queued questions whose start
has come, so one can follow another. Anything missed while the bot was offline
happens at startup.

Deleting a posted question in Discord cancels it if it wasn't revealed yet.
Answers are kept on disk either way, and revealed questions still count.
Clearing only hides a finished question from the panel and its scores: score
cards and DMs keep counting it.

State is persisted in `data/Quiz.json`:
  {"questions": {"<message_id>": Question},
   "scheduled": {"<id>": ScheduledQuestion}}
See `_storage.py` for how it is written and read.
"""

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, TypedDict
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs._storage import load_json, save_json

# Optional, so configs without it (and the tests, which have no config) keep working.
try:
    from BotConstants import QUIZ_ADMIN_IDS
except ImportError:
    QUIZ_ADMIN_IDS = frozenset()

logger = logging.getLogger(__name__)


class QuizDraft(TypedDict):
    """A parsed question that hasn't been posted yet."""

    number: int | None
    text: str
    # In letter order: options[0] is A, options[1] is B, and so on.
    options: list[str]
    correct: str
    explanation: str
    # Unix time at which the question closes and reveals itself.
    ends_at: int | None


class ScheduledQuestion(QuizDraft):
    """A question waiting to go live, keyed by the id of the interaction that queued it."""

    guild_id: int
    channel_id: int
    starts_at: int


class Question(QuizDraft):
    """Shape of one posted question record, keyed by its message id."""

    guild_id: int
    channel_id: int
    revealed: bool
    # True once the posted message is gone.
    deleted: bool
    # True once an admin took it off the /quiz panel.
    cleared: bool
    # Member id → picked letter. Keyed by str because JSON object keys are always strings.
    answers: dict[str, str]


class QuestionForm(NamedTuple):
    """What an admin typed for a new question, kept so Edit can reopen it."""

    channel: discord.TextChannel | None = None
    question: str = ""
    answer: str = ""
    starts: str = ""
    ends: str = ""


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DATA_FILE = "Quiz.json"

EMBED_COLOUR = discord.Colour(0xFDA2F5)
REVEALED_COLOUR = discord.Colour(0x3BA55C)

LETTERS = "ABCDEFGHIJ"
MIN_OPTIONS = 2

MAX_QUESTION_LEN = 3000
MAX_ANSWER_LEN = 2000
MAX_EMBED_FIELD_LEN = 1024
MAX_EMBED_DESCRIPTION_LEN = 4096
# All text in one Components V2 message together.
MAX_LAYOUT_LEN = 4000
# A longer question is shown as normal text, because a page of heading is hard to read.
MAX_HEADING_LEN = 200
BUTTONS_PER_ROW = 5
QUESTIONS_PER_PAGE = 10
# The panel's scores and one question's results share their message with other text.
MAX_SCORES_LEN = 1000
MAX_RESULTS_LEN = 3400
BAR_LEN = 5
MAX_ERROR_LEN = 100
MAX_SNIPPET_LEN = 60
# Longer in the DMs, where members read back what each question and answer was.
MAX_DM_SNIPPET_LEN = 250

ANSWER_FOOTER = "Use /scorecard to privately see how you're doing."

SCORECARD_COMMAND = "scorecard"

# How long the panel and an unposted draft stay usable.
PANEL_TIMEOUT_SECONDS = 900

QUIZ_TIMEZONE = "America/Los_Angeles"
CHECK_INTERVAL_SECONDS = 15
# How long to wait before retrying an automatic reveal that failed.
RETRY_SECONDS = 600
# Discord can block a bot from opening DMs if it messages many members at once.
DM_PAUSE_SECONDS = 1
# A date typed without a year means the next one, but only this far ahead;
# otherwise a date that just passed would silently become next year's.
MAX_DAYS_INTO_NEXT_YEAR = 183
TIME_HINT = 'Pacific time, like "12/26 12am" or "9:30pm"'
# What to type as the start time to queue a question behind the last one.
AFTER_LAST = "after last"

_NO_MENTIONS = discord.AllowedMentions.none()

# "7. " or "7) " in front of a question or an answer.
_NUMBER_PATTERN = re.compile(r"\s*(\d{1,6})[.)]\s+")
# "A) text", "A. text" or "A: text" at the start of a line.
_OPTION_PATTERN = re.compile(rf"\s*([{LETTERS}])\s*[).:]\s*(.*)", re.IGNORECASE)
# "C", "C) text", "C. text" or "C: text".
_ANSWER_PATTERN = re.compile(rf"\s*([{LETTERS}])\s*(?:[).:]\s*(.*))?", re.IGNORECASE | re.DOTALL)
# "12/26 12am", "12/26/2026 12:00 AM PST", "2026-12-26 00:00" or just "9:30pm".
_TIME_PATTERN = re.compile(
    r"(?:(?:(?P<month>\d{1,2})/(?P<day>\d{1,2})(?:/(?P<year>\d{4}))?"
    r"|(?P<iso_year>\d{4})-(?P<iso_month>\d{1,2})-(?P<iso_day>\d{1,2})),?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>am|pm)?(?:\s*(?:pst|pdt|pt))?",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Generic helpers (no module-state dependencies)
# ---------------------------------------------------------------------------

def _split_number(text: str) -> tuple[int | None, str]:
    """Split a leading `7. ` off `text`."""
    match = _NUMBER_PATTERN.match(text)
    if match is None:
        return None, text.strip()
    return int(match.group(1)), text[match.end():].strip()


def _can_manage(interaction: discord.Interaction) -> bool:
    """True for administrators and the user ids listed in the bot's private config."""
    return interaction.permissions.administrator or interaction.user.id in QUIZ_ADMIN_IDS


def _now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def _next_midnight(after: int) -> int:
    """The first Pacific midnight later than `after`."""
    zone = ZoneInfo(QUIZ_TIMEZONE)
    next_day = datetime.fromtimestamp(after, zone).date() + timedelta(days=1)
    return int(datetime(next_day.year, next_day.month, next_day.day, tzinfo=zone).timestamp())


def _parse_time(raw: str, after: int) -> int:
    """
    Turn a typed Pacific time into a Unix time later than `after`.

    Without a date it means the next time the clock shows that hour. Raises
    ValueError with a message for the admin when it's unreadable or too early.
    """
    unreadable = ValueError(f"I couldn't read `{raw}` as a time. Use {TIME_HINT}.")
    match = _TIME_PATTERN.fullmatch(raw.strip())
    if match is None:
        raise unreadable
    hour, minute, half = int(match["hour"]), int(match["minute"] or 0), match["half"]
    if half:
        if not 1 <= hour <= 12:
            raise unreadable
        hour = hour % 12 + (12 if half.lower() == "pm" else 0)
    elif match["minute"] is None:
        raise ValueError(f"Add am or pm to `{raw}`, or write it like `21:00`.")
    zone = ZoneInfo(QUIZ_TIMEZONE)
    local_after = datetime.fromtimestamp(after, zone)
    month = match["month"] or match["iso_month"]
    day = match["day"] or match["iso_day"]
    year = match["year"] or match["iso_year"]
    try:
        parsed = datetime(
            int(year or local_after.year),
            int(month or local_after.month),
            int(day or local_after.day),
            hour,
            minute,
            tzinfo=zone,
        )
        if parsed.timestamp() <= after and month is None:
            parsed += timedelta(days=1)
        elif parsed.timestamp() <= after and year is None:
            next_year = parsed.replace(year=parsed.year + 1)
            if next_year - local_after <= timedelta(days=MAX_DAYS_INTO_NEXT_YEAR):
                parsed = next_year
    except ValueError:
        raise unreadable from None
    if parsed.timestamp() <= after:
        raise ValueError(f"`{raw}` Pacific time is too early. It has to be after <t:{after}:f>.")
    return int(parsed.timestamp())


def _parse_end(raw: str, starts_at: int) -> int | None:
    """An end time after `starts_at`: midnight if left empty, or None for `off`."""
    if not raw.strip():
        return _next_midnight(starts_at)
    if raw.strip().lower() == "off":
        return None
    return _parse_time(raw, starts_at)


def _is_open(question: "Question") -> bool:
    """True while members can still answer."""
    return not question["revealed"] and (
        question["ends_at"] is None or question["ends_at"] > _now()
    )


def _parse_draft(raw_question: str, raw_answer: str) -> QuizDraft:
    """
    Turn the two pasted texts into a question.

    The question is free text followed by one option per line, lettered from
    A. The answer is the right letter, optionally followed by an explanation.
    Raises ValueError with a message for the admin when something is off.
    """
    number, question = _split_number(raw_question)
    text_lines: list[str] = []
    options: list[str] = []
    for line in question.splitlines():
        match = _OPTION_PATTERN.fullmatch(line)
        letter = match.group(1).upper() if match else None
        if letter and len(options) < len(LETTERS) and letter == LETTERS[len(options)]:
            options.append(match.group(2).strip())
        elif letter and options:
            raise ValueError(
                f"Option `{letter}` is out of order. Letter the options A, B, C, … "
                "with one per line."
            )
        elif options:
            options[-1] = f"{options[-1]}\n{line.strip()}".strip()
        else:
            text_lines.append(line)
    text = "\n".join(text_lines).strip()
    if not text:
        raise ValueError("The question text is missing. Put it above option A.")
    if len(options) < MIN_OPTIONS:
        raise ValueError(
            "I need at least two options, each on its own line, like `A) First option`."
        )
    if not all(options):
        raise ValueError(f"Option `{LETTERS[options.index('')]}` has no text.")

    answer_number, answer = _split_number(raw_answer)
    if None not in (number, answer_number) and number != answer_number:
        raise ValueError(
            f"The question is number {number} but the answer is number {answer_number}."
        )
    match = _ANSWER_PATTERN.fullmatch(answer)
    if match is None:
        raise ValueError(
            "The answer has to start with the right letter, like `C` or `C) Because…`."
        )
    correct = match.group(1).upper()
    if correct not in LETTERS[:len(options)]:
        raise ValueError(f"The answer is `{correct}`, but there is no option `{correct}`.")
    return {
        "number": number if number is not None else answer_number,
        "text": text,
        "options": options,
        "correct": correct,
        "explanation": (match.group(2) or "").strip(),
        "ends_at": None,
    }


def _question_title(question: QuizDraft) -> str:
    return f"Question {question['number']}" if question["number"] is not None else "Quiz question"


def _heading(question: QuizDraft, status: str = "") -> str:
    """The question's title and text, with the text as the headline if it's short enough."""
    title = f"{_question_title(question)}{status}"
    if "\n" in question["text"] or len(question["text"]) > MAX_HEADING_LEN:
        return f"## {title}\n{question['text']}"
    return f"-# {title}\n## {question['text']}"


def _answer_text(question: QuizDraft, limit: int) -> str:
    """The right letter and option, plus the explanation without the option repeated in it."""
    option = question["options"][LETTERS.index(question["correct"])]
    explanation = question["explanation"]
    rest = explanation[len(option):]
    # Punctuation has to follow, so "2.3" isn't cut out of "2.3 times is right".
    repeats = explanation.casefold().startswith(option.casefold())
    if repeats and (not rest or re.match(r"[.:;,!?](\s|$)", rest)):
        explanation = rest.lstrip(".:;,!? \n")
    if "\n" in option or len(option) > MAX_HEADING_LEN:
        text = f"✅ **{question['correct']})** {option}"
    else:
        text = f"## ✅ {question['correct']}) {option}"
    return f"{text}\n{explanation}".strip()[:limit]


def _count_correct(question: Question) -> int:
    return sum(letter == question["correct"] for letter in question["answers"].values())

def _is_listed(record: Question) -> bool:
    """True if /quiz shows this question: not cleared, and not cancelled by deletion."""
    return not record["cleared"] if record["revealed"] else not record["deleted"]


def _snippet(text: str, limit: int = MAX_SNIPPET_LEN) -> str:
    """The start of `text` on one line."""
    snippet = " ".join(text.split())
    if len(snippet) > limit:
        snippet = snippet[:limit - 1].rstrip() + "…"
    return snippet


def _option_snippet(question: QuizDraft, letter: str) -> str:
    """One option for a member's results DM, like `**B)** Its text`."""
    option = question["options"][LETTERS.index(letter)]
    return f"**{letter})** {_snippet(option, MAX_DM_SNIPPET_LEN)}"


def _personal_result(record: Question, user_id: str) -> str:
    """One question in a member's results DM: what they picked and what was right."""
    pick = record["answers"].get(user_id)
    correct = _option_snippet(record, record["correct"])
    if pick == record["correct"]:
        mark, lines = "✅", [f"Your answer: {correct}"]
    elif pick:
        mark = "❌"
        lines = [f"Your answer: {_option_snippet(record, pick)}", f"Right answer: {correct}"]
    else:
        mark, lines = "➖", ["You didn't answer.", f"Right answer: {correct}"]
    question = _snippet(record["text"], MAX_DM_SNIPPET_LEN)
    return "\n".join([f"{mark} **{_question_title(record)}:** {question}", *lines, ""])

def _question_line(question_id: str, question: Question | ScheduledQuestion) -> str:
    """One question on the panel, with a link if it's posted and where it stands."""
    title = _question_title(question)
    if "answers" not in question:
        status = f"<#{question['channel_id']}>, starts <t:{question['starts_at']}:f>"
    elif question["revealed"]:
        total = len(question["answers"])
        status = f"{_count_correct(question)} of {total} right" if total else "nobody answered"
    else:
        total = len(question["answers"])
        status = "1 answer" if total == 1 else f"{total} answers"
        if question["ends_at"] is not None:
            status += f", closes <t:{question['ends_at']}:R>"
    if "answers" in question and not question["deleted"]:
        title = (
            f"[{title}](https://discord.com/channels/{question['guild_id']}/"
            f"{question['channel_id']}/{question_id})"
        )
    return f"{title}: {_snippet(question['text'])}\n-# {status}"


def _results_text(record: Question) -> str:
    """How many got one question right, and who picked each option."""
    total = len(record["answers"])
    status = "results" if record["revealed"] else "open"
    lines = [f"-# {_question_title(record)}, {status}"]
    if total:
        lines.append(f"## {_count_correct(record)} of {total} got it right")
    else:
        lines.append("## Nobody has answered yet")
    lines.append(_snippet(record["text"], MAX_DM_SNIPPET_LEN))
    # What's left per option after its bar, letter and text.
    limit = MAX_RESULTS_LEN // len(record["options"]) - MAX_SNIPPET_LEN - 30
    for letter, option in zip(LETTERS, record["options"]):
        members = [
            f"<@{user_id}>" for user_id, pick in record["answers"].items() if pick == letter
        ]
        filled = round(BAR_LEN * len(members) / total) if total else 0
        mark = " ✅" if letter == record["correct"] else ""
        lines += [
            "",
            f"{'▰' * filled}{'▱' * (BAR_LEN - filled)} **{letter})** {_snippet(option)}{mark}",
            _join_within(members, " ", limit) or "-# Nobody",
        ]
    return "\n".join(lines)


def _split_pages(lines: list[str], limit: int) -> list[str]:
    """Group `lines` into newline-joined pages of at most `limit` characters each."""
    pages: list[str] = []
    for line in lines:
        if pages and len(pages[-1]) + 1 + len(line) <= limit:
            pages[-1] += f"\n{line}"
        else:
            pages.append(line)
    return pages


def _member_count(count: int) -> str:
    return "1 member" if count == 1 else f"{count} members"


def _join_within(parts: list[str], separator: str, limit: int) -> str:
    """Join as many `parts` as fit in `limit` characters, noting how many were left out."""
    text = separator.join(parts)
    shown = len(parts)
    while len(text) > limit:
        shown -= 1
        text = separator.join([*parts[:shown], f"…and {len(parts) - shown} more"])
    return text


# ---------------------------------------------------------------------------
# Persistence (Quiz.json)
# ---------------------------------------------------------------------------

def _load_state() -> dict:
    state = load_json(DATA_FILE)
    state.setdefault("questions", {})
    state.setdefault("scheduled", {})
    return state


def _save_state(state: dict) -> None:
    save_json(DATA_FILE, state)

# ---------------------------------------------------------------------------
# Public messages
# ---------------------------------------------------------------------------

async def _report_component_error(interaction: discord.Interaction, error: Exception) -> None:
    """Log a failed button or pop-up and tell the user instead of failing silently."""
    logger.error("Unhandled error in quiz interaction", exc_info=error)
    notice = "Something went wrong with this quiz. Please try again or tell an admin."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(notice, ephemeral=True)
        else:
            await interaction.response.send_message(notice, ephemeral=True)
    except discord.HTTPException:
        logger.exception("Could not report a quiz error to the user")

class AnswerView(discord.ui.View):
    """Handles taps on every posted question, also ones posted before a restart."""

    def __init__(self, cog: "Quiz"):
        super().__init__(timeout=None)
        for letter in LETTERS:
            self.add_item(AnswerButton(cog, letter))

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)


class AnswerButton(discord.ui.Button):
    """The letter button for one option of a question."""

    def __init__(
        self,
        cog: "Quiz",
        letter: str,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ):
        super().__init__(
            label=letter,
            style=style,
            custom_id=f"quiz:answer:{letter}",
            disabled=disabled,
        )
        self.cog = cog
        self.letter = letter

    async def callback(self, interaction: discord.Interaction) -> None:
        notice = self.cog._record_answer(interaction.message.id, interaction.user.id, self.letter)
        await interaction.response.send_message(
            notice, ephemeral=True, allowed_mentions=_NO_MENTIONS
        )


def _question_box(
    cog: "Quiz", question: QuizDraft, revealed: bool = False, disabled: bool = False
) -> discord.ui.Container:
    """A question with its answer buttons, marking the right one once it's revealed."""
    lines = [_heading(question, ", closed" if revealed else ""), ""]
    buttons = []
    for letter, option in zip(LETTERS, question["options"]):
        is_marked = revealed and letter == question["correct"]
        lines.append(f"{'✅ ' if is_marked else ''}**{letter})** {option}")
        style = discord.ButtonStyle.success if is_marked else discord.ButtonStyle.secondary
        buttons.append(AnswerButton(cog, letter, style, disabled=revealed or disabled))
    if revealed:
        footer = f"The answer is {question['correct']}."
    elif question["ends_at"] is not None:
        footer = f"Closes <t:{question['ends_at']}:R>. You can change your answer until then."
    else:
        footer = "You can change your answer until it's revealed."
    return discord.ui.Container(
        discord.ui.TextDisplay("\n".join(lines)),
        discord.ui.Separator(),
        *(
            discord.ui.ActionRow(*buttons[start:start + BUTTONS_PER_ROW])
            for start in range(0, len(buttons), BUTTONS_PER_ROW)
        ),
        discord.ui.Separator(),
        discord.ui.TextDisplay(f"-# {footer}"),
        accent_colour=REVEALED_COLOUR if revealed else EMBED_COLOUR,
    )


class QuestionView(discord.ui.LayoutView):
    """A posted question."""

    def __init__(self, cog: "Quiz", question: QuizDraft, revealed: bool = False):
        super().__init__(timeout=None)
        self.add_item(_question_box(cog, question, revealed))

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)


class RevealView(discord.ui.LayoutView):
    """The public reply that announces a question's answer."""

    def __init__(self, question: QuizDraft):
        super().__init__(timeout=None)
        title = f"-# {_question_title(question)}, answer"
        limit = MAX_LAYOUT_LEN - len(title) - len(ANSWER_FOOTER) - 10
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(f"{title}\n{_answer_text(question, limit)}"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"-# {ANSWER_FOOTER}"),
            accent_colour=REVEALED_COLOUR,
        ))


# ---------------------------------------------------------------------------
# Admin panel (/quiz)
# ---------------------------------------------------------------------------

class PanelButton(discord.ui.Button):
    """A button that runs `action` when it's clicked."""

    def __init__(
        self,
        label: str,
        action: Callable[[discord.Interaction], Awaitable[None]],
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ):
        super().__init__(label=label, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction)


class QuestionSelect(discord.ui.Select):
    """The dropdown that opens one of the questions on this page of the panel."""

    def __init__(self, questions: list[tuple[str, Question | ScheduledQuestion]]):
        super().__init__(
            placeholder="Pick a question to see answers or change it",
            options=[
                discord.SelectOption(
                    label=f"{_question_title(question)}: {_snippet(question['text'])}"[:100],
                    value=question_id,
                )
                for question_id, question in questions
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view._show(interaction, selected=self.values[0])


class PanelView(discord.ui.LayoutView):
    """What every screen of the private panel shares: moving around, access and errors."""

    def __init__(self, cog: "Quiz"):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Refuse someone who lost access while their panel was open."""
        if _can_manage(interaction):
            return True
        await interaction.response.send_message(
            "You can't manage the quiz anymore.", ephemeral=True
        )
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)

    async def _show(
        self,
        interaction: discord.Interaction,
        page: int = 0,
        selected: str | None = None,
        notice: str | None = None,
    ) -> None:
        """Replace this screen with one question, or with the overview."""
        question = self.cog._find_question(interaction.guild_id, selected)
        if question is None:
            view = OverviewView(self.cog, interaction.guild_id, page, notice)
        else:
            view = ManageQuestionView(self.cog, selected, question, notice)
        if interaction.response.is_done():
            await interaction.edit_original_response(view=view, allowed_mentions=_NO_MENTIONS)
        else:
            await interaction.response.edit_message(view=view, allowed_mentions=_NO_MENTIONS)

    async def _back(self, interaction: discord.Interaction) -> None:
        await self._show(interaction)


class OverviewView(PanelView):
    """The first screen: scores, one page of questions, and the actions for all of them."""

    def __init__(self, cog: "Quiz", guild_id: int, page: int = 0, notice: str | None = None):
        super().__init__(cog)
        groups = cog._question_groups(guild_id)
        entries = [
            (name, question_id, question)
            for name, questions in groups.items() for question_id, question in questions
        ]
        last_page = max(len(entries) - 1, 0) // QUESTIONS_PER_PAGE
        self.page = min(page, last_page)
        start = self.page * QUESTIONS_PER_PAGE
        shown = entries[start:start + QUESTIONS_PER_PAGE]
        lines = []
        group = None
        for name, question_id, question in shown:
            if name != group:
                lines += [""] if lines else []
                lines.append(f"**{name} ({len(groups[name])})**")
                group = name
            lines.append(_question_line(question_id, question))
        if notice:
            self.add_item(discord.ui.TextDisplay(notice))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(f"## Quiz scores\n{cog._scores_text(guild_id)}"),
            discord.ui.Separator(),
            discord.ui.TextDisplay("\n".join(lines) or "No questions yet."),
            accent_colour=EMBED_COLOUR,
        ))
        if shown:
            self.add_item(discord.ui.ActionRow(QuestionSelect([entry[1:] for entry in shown])))
        if last_page:
            self.add_item(discord.ui.ActionRow(
                PanelButton("Previous page", self._previous_page, disabled=self.page == 0),
                PanelButton("Next page", self._next_page, disabled=self.page == last_page),
            ))
        self.add_item(discord.ui.ActionRow(
            PanelButton("New question", self._new_question, discord.ButtonStyle.success),
            PanelButton("Set end times", self._set_end_times, disabled=not groups["Open"]),
            PanelButton(
                "DM scores", self._dm_scores, disabled=not cog._participants(guild_id)
            ),
            PanelButton("Clear finished", self._clear, disabled=not groups["Finished"]),
        ))

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, self.page - 1)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, self.page + 1)

    async def _new_question(self, interaction: discord.Interaction) -> None:
        form = QuestionForm(channel=self.cog._usual_channel(interaction))
        await interaction.response.send_modal(QuestionModal(self, form))

    async def _set_end_times(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(EndTimeModal(self))

    async def _clear(self, interaction: discord.Interaction) -> None:
        """Hide the finished questions from the panel without deleting anything."""
        finished = self.cog._question_groups(interaction.guild_id)["Finished"]
        for _, record in finished:
            record["cleared"] = True
        _save_state(self.cog.state)
        count = "1 finished question" if len(finished) == 1 else (
            f"{len(finished)} finished questions"
        )
        await self._show(
            interaction, notice=f"Cleared {count}. Answers and score cards are kept."
        )

    async def _dm_scores(self, interaction: discord.Interaction) -> None:
        """Say who would get a DM about what, and send them once confirmed."""
        revealed = self.cog._revealed_questions(interaction.guild_id)
        participants = self.cog._participants(interaction.guild_id)
        questions = "1 finished question" if len(revealed) == 1 else (
            f"{len(revealed)} finished questions"
        )
        notice = (
            f"This sends a DM to {_member_count(len(participants))} with their score on "
            f"{questions}, and which ones they got right and wrong. It can't be undone."
        )
        groups = self.cog._question_groups(interaction.guild_id)
        unfinished = len(groups["Scheduled"]) + len(groups["Open"])
        if unfinished:
            notice += (
                f"\n⚠️ The quiz isn't over: {unfinished} open or scheduled question(s) "
                "won't be included."
            )
        await interaction.response.send_message(
            notice, view=SendScoresView(self.cog), ephemeral=True
        )


class ManageQuestionView(PanelView):
    """One question: its answers or its preview, and what can be done with it."""

    def __init__(
        self,
        cog: "Quiz",
        question_id: str,
        question: Question | ScheduledQuestion,
        notice: str | None = None,
    ):
        super().__init__(cog)
        self.question_id = question_id
        if notice:
            self.add_item(discord.ui.TextDisplay(notice))
        buttons = [PanelButton("Back", self._back)]
        if "answers" not in question:
            self.add_item(discord.ui.TextDisplay(_question_line(question_id, question)))
            _add_preview(self, cog, question)
            buttons.append(
                PanelButton("Cancel question", self._cancel, discord.ButtonStyle.danger)
            )
        else:
            self.add_item(discord.ui.Container(
                discord.ui.TextDisplay(_results_text(question)), accent_colour=EMBED_COLOUR
            ))
            if not question["revealed"]:
                buttons += [
                    PanelButton("Change end time", self._change_end_time),
                    PanelButton("Reveal now", self._reveal, discord.ButtonStyle.success),
                ]
        self.add_item(discord.ui.ActionRow(*buttons))

    async def _cancel(self, interaction: discord.Interaction) -> None:
        """Drop a queued question before it goes live."""
        question = self.cog.state["scheduled"].pop(self.question_id, None)
        if question is None:
            await self._show(interaction, notice="That question isn't scheduled anymore.")
            return
        _save_state(self.cog.state)
        await self._show(
            interaction, notice=f"Cancelled {_question_title(question)}. It won't be posted."
        )

    async def _change_end_time(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(EndTimeModal(self, self.question_id))

    async def _reveal(self, interaction: discord.Interaction) -> None:
        """Close the question and reply to it with the answer."""
        await interaction.response.defer()
        record = self.cog.state["questions"][self.question_id]
        if record["revealed"]:
            notice = "That answer was already revealed."
        else:
            try:
                reply = await self.cog._reveal(int(self.question_id), record)
                notice = f"Revealed: {reply.jump_url}"
            except discord.NotFound:
                await self._show(
                    interaction,
                    notice="That question's message or channel was deleted, so it's cancelled.",
                )
                return
            except discord.HTTPException as e:
                notice = (
                    f"Couldn't reveal the answer: {str(e)[:MAX_ERROR_LEN]}. "
                    "Click **Reveal now** to retry."
                )
        await self._show(interaction, selected=self.question_id, notice=notice)


class EndTimeModal(discord.ui.Modal, title="When should it close?"):
    """One box for the end time of `question_id`, or of every open question."""

    def __init__(self, panel: PanelView, question_id: str | None = None):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.panel = panel
        self.question_id = question_id
        self.time_input = discord.ui.TextInput(max_length=50)
        self.add_item(discord.ui.Label(
            text="End time" if question_id else "End time for every open question",
            description=f'{TIME_HINT}. "off" to close by hand.',
            component=self.time_input,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            ends_at = _parse_end(self.time_input.value, _now())
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        await interaction.response.defer()
        notice = await self.panel.cog._set_end_time(
            interaction.guild_id, ends_at, self.question_id
        )
        await self.panel._show(interaction, selected=self.question_id, notice=notice)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _report_component_error(interaction, error)


class QuestionModal(discord.ui.Modal, title="New quiz question"):
    """The form for a new question. Submitting it shows a preview in the panel."""

    def __init__(self, panel: PanelView, form: QuestionForm):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.panel = panel
        self.channel_input = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            default_values=[form.channel] if form.channel else [],
            required=True,
        )
        self.question_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=form.question,
            placeholder="7. What happens?\nA) First option\nB) Second option\nC) Third option",
            max_length=MAX_QUESTION_LEN,
        )
        self.answer_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=form.answer,
            placeholder="7. C) Third option. This is why…",
            max_length=MAX_ANSWER_LEN,
        )
        self.starts_input = discord.ui.TextInput(
            default=form.starts, placeholder="Now", max_length=50, required=False
        )
        self.ends_input = discord.ui.TextInput(
            default=form.ends, placeholder="Next 12am", max_length=50, required=False
        )
        for text, description, component in (
            ("Channel", None, self.channel_input),
            (
                "Question and options",
                "One option per line, starting with A), B), C)…",
                self.question_input,
            ),
            (
                "Answer",
                "The right letter, then an explanation if you want. Hidden until reveal.",
                self.answer_input,
            ),
            (
                "Starts",
                f'Empty for now, "{AFTER_LAST}" to follow the last question, or a Pacific time.',
                self.starts_input,
            ),
            (
                "Ends",
                'Empty for the next 12am, "off" to close by hand, or a Pacific time.',
                self.ends_input,
            ),
        ):
            self.add_item(discord.ui.Label(
                text=text, description=description, component=component
            ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = self.panel.cog
        form = QuestionForm(
            self.channel_input.values[0].resolve(),
            self.question_input.value,
            self.answer_input.value,
            self.starts_input.value,
            self.ends_input.value,
        )
        try:
            _check_channel(form.channel)
            draft = _parse_draft(form.question, form.answer)
            starts_at = cog._parse_start(form.starts, interaction.guild_id)
            draft["ends_at"] = _parse_end(form.ends, starts_at or _now())
        except ValueError as e:
            view = DraftView(cog, form, notice=f"{e} Nothing was posted.")
        else:
            view = DraftView(cog, form, draft, starts_at)
        await interaction.response.edit_message(view=view, allowed_mentions=_NO_MENTIONS)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _report_component_error(interaction, error)


def _check_channel(channel: discord.TextChannel | None) -> None:
    """Raise ValueError with a message for the admin if the bot can't run a quiz there."""
    if channel is None:
        raise ValueError("I can't see that channel.")
    bot_perms = channel.permissions_for(channel.guild.me)
    needed = {
        "View Channel": bot_perms.view_channel,
        "Send Messages": bot_perms.send_messages,
        "Read Message History": bot_perms.read_message_history,
    }
    missing = [f"**{name}**" for name, granted in needed.items() if not granted]
    if missing:
        raise ValueError(f"I need {', '.join(missing)} in {channel.mention} to run a quiz there.")


def _add_preview(view: discord.ui.LayoutView, cog: "Quiz", question: QuizDraft) -> None:
    """Add a question that isn't posted yet to `view`, with the answer below it."""
    view.add_item(_question_box(cog, question, disabled=True))
    title = "-# Answer, hidden until the reveal"
    limit = MAX_LAYOUT_LEN - view.content_length() - len(title) - 1
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"{title}\n{_answer_text(question, limit)}"),
        accent_colour=REVEALED_COLOUR,
    ))


class DraftView(PanelView):
    """The preview of a new question. Post is left out while something is wrong with it."""

    def __init__(
        self,
        cog: "Quiz",
        form: QuestionForm,
        draft: QuizDraft | None = None,
        starts_at: int | None = None,
        notice: str | None = None,
    ):
        super().__init__(cog)
        self.form = form
        self.draft = draft
        self.starts_at = starts_at
        buttons = [PanelButton("Edit", self._edit), PanelButton("Discard", self._discard)]
        if draft is not None:
            label = "Post" if starts_at is None else "Schedule"
            goes_live = "right away" if starts_at is None else f"<t:{starts_at}:F>"
            notice = notice or f"Preview for {form.channel.mention}. It goes live {goes_live}."
            buttons.insert(0, PanelButton(label, self._post, discord.ButtonStyle.success))
        self.add_item(discord.ui.TextDisplay(notice))
        if draft is not None:
            _add_preview(self, cog, draft)
        self.add_item(discord.ui.ActionRow(*buttons))

    async def _post(self, interaction: discord.Interaction) -> None:
        # Stop first so a double click can't post the question twice.
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.defer()
        if self.starts_at is not None and self.starts_at > _now():
            self.cog._schedule_question(
                interaction.id, self.form.channel, self.starts_at, self.draft
            )
            await self._show(
                interaction,
                notice=f"Scheduled for {self.form.channel.mention} at <t:{self.starts_at}:F>.",
            )
            return
        try:
            message = await self.cog._post_question(self.form.channel, self.draft)
        except discord.HTTPException as e:
            notice = f"Couldn't post in {self.form.channel.mention}: {str(e)[:MAX_ERROR_LEN]}"
            await interaction.edit_original_response(
                view=DraftView(self.cog, self.form, self.draft, self.starts_at, notice)
            )
            return
        await self._show(interaction, notice=f"Posted: {message.jump_url}")

    async def _edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(QuestionModal(self, self.form))

    async def _discard(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, notice="Discarded the draft.")


class SendScoresView(discord.ui.View):
    """The confirmation under **DM scores**, because sent DMs can't be called back."""

    def __init__(self, cog: "Quiz"):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.cog = cog

    @discord.ui.button(label="Send DMs", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # Stop first so a double click can't send everyone two DMs.
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.edit_message(content="Sending the DMs…", view=None)
        sent, failed = await self.cog._send_scores(interaction.guild)
        notice = f"Sent the results to {_member_count(sent)}."
        if failed:
            notice += (
                f"\nI couldn't DM {_join_within(failed, ', ', MAX_EMBED_FIELD_LEN)}. They may have "
                "DMs turned off or have left the server. Members can still use `/scorecard`."
            )
        await interaction.edit_original_response(content=notice, allowed_mentions=_NO_MENTIONS)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled. No DMs were sent.", view=None)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)

# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------

class Quiz(commands.Cog):
    """Cog for posting quiz questions, collecting answers, and revealing results."""

    def __init__(self, client):
        self.client = client
        self.state = _load_state()
        # Question or schedule id → Unix time before which a failed reveal or
        # post isn't retried.
        self.retry_at: dict[str, int] = {}

    async def cog_load(self) -> None:
        self.client.add_view(AnswerView(self))
        self._run_due.start()

    async def cog_unload(self) -> None:
        self._run_due.cancel()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """
        Hard-gate every slash command in this cog except /scorecard on `_can_manage`.

        Server owners can override default_permissions in Server Settings →
        Integrations; this is the server-side enforcement. It does not apply
        to buttons: the panel checks separately, and anyone may answer.
        """
        if interaction.command.qualified_name == SCORECARD_COMMAND:
            return True
        if _can_manage(interaction):
            return True
        await interaction.response.send_message(
            "You need the **Administrator** permission to use quiz commands.",
            ephemeral=True,
        )
        return False
    # -----------------------------------------------------------------------
    # Admin command (/quiz)
    # -----------------------------------------------------------------------

    @app_commands.command(name="quiz", description="Post quiz questions and see the results.")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def quiz(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            view=OverviewView(self, interaction.guild_id),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    # -----------------------------------------------------------------------
    # Member command (/scorecard)
    # -----------------------------------------------------------------------

    @app_commands.command(
        name=SCORECARD_COMMAND, description="Privately see how you're doing in the quiz."
    )
    @app_commands.guild_only()
    async def scorecard(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            embed=self._scorecard_embed(interaction.guild_id, interaction.user.id),
            ephemeral=True,
        )

    # -----------------------------------------------------------------------
    # Background task
    # -----------------------------------------------------------------------

    @tasks.loop(seconds=CHECK_INTERVAL_SECONDS)
    async def _run_due(self) -> None:
        """Reveal questions whose end time has passed, then post the ones due to start."""
        now = _now()
        for message_id, record in list(self.state["questions"].items()):
            if record["revealed"] or record["deleted"] or _is_open(record):
                continue
            if self.retry_at.get(message_id, 0) > now:
                continue
            try:
                await self._reveal(int(message_id), record)
            except discord.NotFound:
                logger.warning("Question %s was deleted before its end time", message_id)
            except Exception:
                # One failing question mustn't stop the loop or the others.
                self.retry_at[message_id] = now + RETRY_SECONDS
                logger.exception("Could not reveal question %s at its end time", message_id)
        due = [
            (schedule_id, scheduled) for schedule_id, scheduled in self.state["scheduled"].items()
            if scheduled["starts_at"] <= now and self.retry_at.get(schedule_id, 0) <= now
        ]
        for schedule_id, scheduled in sorted(due, key=lambda item: item[1]["starts_at"]):
            # An admin may have cancelled it while an earlier one was being posted.
            if schedule_id not in self.state["scheduled"]:
                continue
            try:
                await self._post_scheduled(schedule_id, scheduled)
            except Exception:
                self.retry_at[schedule_id] = now + RETRY_SECONDS
                logger.exception("Could not post scheduled question %s", schedule_id)

    @_run_due.before_loop
    async def _before_run_due(self) -> None:
        await self.client.wait_until_ready()

    # -----------------------------------------------------------------------
    # Event listeners
    # -----------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        self._mark_deleted({payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        self._mark_deleted(payload.message_ids)

    # -----------------------------------------------------------------------
    # Private helpers
    # -----------------------------------------------------------------------
    def _find_question(
        self, guild_id: int, question_id: str | None
    ) -> Question | ScheduledQuestion | None:
        """A posted or queued question, unless it belongs to another server."""
        question = (
            self.state["questions"].get(question_id) or self.state["scheduled"].get(question_id)
        )
        return question if question is not None and question["guild_id"] == guild_id else None

    def _question_groups(
        self, guild_id: int
    ) -> dict[str, list[tuple[str, Question | ScheduledQuestion]]]:
        """The questions `/quiz` shows, by status, in the order an admin needs them."""
        listed = [
            (message_id, record) for message_id, record in self.state["questions"].items()
            if record["guild_id"] == guild_id and _is_listed(record)
        ]
        scheduled = [
            (schedule_id, question) for schedule_id, question in self.state["scheduled"].items()
            if question["guild_id"] == guild_id
        ]
        return {
            "Open": [entry for entry in listed if not entry[1]["revealed"]],
            "Scheduled": sorted(scheduled, key=lambda entry: entry[1]["starts_at"]),
            "Finished": [entry for entry in reversed(listed) if entry[1]["revealed"]],
        }

    def _usual_channel(self, interaction: discord.Interaction) -> discord.TextChannel | None:
        """Where the newest question was posted, or else the channel `/quiz` was used in."""
        for record in reversed(self.state["questions"].values()):
            if record["guild_id"] == interaction.guild_id:
                channel = interaction.guild.get_channel(record["channel_id"])
                if channel is not None:
                    return channel
        is_text = isinstance(interaction.channel, discord.TextChannel)
        return interaction.channel if is_text else None

    async def _set_end_time(
        self, guild_id: int, ends_at: int | None, question_id: str | None
    ) -> str:
        """
        Set or remove the end time of one or all open questions, and show it on them.

        Returns a message for the admin.
        """
        records = {
            message_id: record
            for message_id, record in self._question_groups(guild_id)["Open"]
            if _is_open(record) and question_id in (None, message_id)
        }
        if not records:
            return "There's no open question to set that for."
        # Saved before the slower message edits, so the end time holds even if those fail.
        for record in records.values():
            record["ends_at"] = ends_at
        _save_state(self.state)
        failed = 0
        for message_id, record in records.items():
            if record["revealed"]:
                continue
            try:
                await self._refresh_post(int(message_id), record)
            except discord.HTTPException:
                failed += 1
                logger.exception("Could not show the new end time on question %s", message_id)
        remaining = sum(not record["deleted"] for record in records.values())
        count = "1 open question" if remaining == 1 else f"{remaining} open questions"
        if ends_at is None:
            notice = f"Removed the end time from {count}. Close them with **Reveal now**."
        else:
            notice = f"{count} will close and show the answer <t:{ends_at}:R> (<t:{ends_at}:F>)."
        if failed:
            notice += f"\nI couldn't update the text of {failed} posted message(s)."
        return notice

    def _last_end(self, guild_id: int) -> int | None:
        """When the server's last active or scheduled question ends, if any has an end time."""
        questions = [
            record for record in self.state["questions"].values()
            if _is_open(record) and not record["deleted"]
        ]
        ends = [
            question["ends_at"] for question in [*questions, *self.state["scheduled"].values()]
            if question["guild_id"] == guild_id and question["ends_at"] is not None
        ]
        return max(ends, default=None)

    def _parse_start(self, raw: str, guild_id: int) -> int | None:
        """A typed start time, the end of the last question, or None for right away."""
        if raw.strip().lower() in ("", "now"):
            return None
        if raw.strip().lower() != AFTER_LAST:
            return _parse_time(raw, _now())
        last_end = self._last_end(guild_id)
        if last_end is None:
            raise ValueError(
                "No active or scheduled question has an end time to follow. "
                f"Type a start time instead: {TIME_HINT}."
            )
        return last_end

    def _schedule_question(
        self, schedule_id: int, channel: discord.TextChannel, starts_at: int, draft: QuizDraft
    ) -> None:
        self.state["scheduled"][str(schedule_id)] = {
            **draft,
            "guild_id": channel.guild.id,
            "channel_id": channel.id,
            "starts_at": starts_at,
        }
        _save_state(self.state)

    async def _post_scheduled(self, schedule_id: str, scheduled: ScheduledQuestion) -> None:
        """Post a queued question and take it off the queue. Raises discord.HTTPException."""
        channel = self.client.get_channel(scheduled["channel_id"])
        if channel is None:
            channel = await self.client.fetch_channel(scheduled["channel_id"])
        draft = {key: scheduled[key] for key in QuizDraft.__annotations__}
        await self._post_question(channel, draft, schedule_id)

    async def _post_question(
        self, channel: discord.TextChannel, draft: QuizDraft, schedule_id: str | None = None
    ) -> discord.Message:
        """
        Post `draft` publicly and start accepting answers.

        An end time that already passed (a slow preview, or the bot was
        offline) is replaced by the default one in `draft`. `schedule_id` is
        the queue entry to drop once the question is up.
        """
        if draft["ends_at"] is not None and draft["ends_at"] <= _now():
            draft["ends_at"] = _next_midnight(_now())
        message = await channel.send(
            view=QuestionView(self, draft), allowed_mentions=_NO_MENTIONS
        )
        self.state["questions"][str(message.id)] = {
            **draft,
            "guild_id": channel.guild.id,
            "channel_id": channel.id,
            "revealed": False,
            "deleted": False,
            "cleared": False,
            "answers": {},
        }
        # Dropped before saving: if the save fails, a retry would post it twice.
        self.state["scheduled"].pop(schedule_id, None)
        _save_state(self.state)
        return message

    def _record_answer(self, message_id: int, user_id: int, letter: str) -> str:
        """Save a member's pick and return the private confirmation to show them."""
        record = self.state["questions"].get(str(message_id))
        if record is None:
            return "This question is no longer active."
        previous = record["answers"].get(str(user_id))
        if not _is_open(record):
            return "This question is closed." + (
                f" Your answer was **{previous}**." if previous else ""
            )
        if letter != previous:
            record["answers"][str(user_id)] = letter
            try:
                _save_state(self.state)
            except OSError:
                # Forget the pick, so tapping again retries instead of claiming it's saved.
                if previous is None:
                    del record["answers"][str(user_id)]
                else:
                    record["answers"][str(user_id)] = previous
                raise
        return f"Your answer is {_option_snippet(record, letter)}. Tap another to change it."

    async def _question_message(
        self, message_id: int, record: Question
    ) -> discord.PartialMessage:
        """A handle for editing the posted question. Raises discord.HTTPException."""
        channel = self.client.get_channel(record["channel_id"])
        if channel is None:
            channel = await self.client.fetch_channel(record["channel_id"])
        return channel.get_partial_message(message_id)

    async def _redraw(self, message: discord.PartialMessage, record: Question) -> None:
        """Show a posted question as it is now. Raises discord.HTTPException."""
        # Questions posted before the Components V2 layout have an embed, which has to go.
        await message.edit(
            embed=None,
            view=QuestionView(self, record, revealed=record["revealed"]),
            allowed_mentions=_NO_MENTIONS,
        )

    async def _refresh_post(self, message_id: int, record: Question) -> None:
        """
        Redraw an open question, or cancel it if its message is gone.

        Raises discord.HTTPException for other failures.
        """
        try:
            message = await self._question_message(message_id, record)
            await self._redraw(message, record)
        except discord.NotFound:
            self._mark_deleted({message_id})

    async def _reveal(self, message_id: int, record: Question) -> discord.Message:
        """
        Close a question, announce its answer, and save that.

        On failure the question goes back to unrevealed (and is cancelled if
        its message is gone) and the error is raised.
        """
        # Closed before the first await so no answer or second reveal can slip in.
        record["revealed"] = True
        try:
            reply = await self._announce_answer(message_id, record)
        except Exception as e:
            record["revealed"] = False
            if isinstance(e, discord.NotFound):
                self._mark_deleted({message_id})
            raise
        # A question cleared while active is listed again now that it has a result.
        record["cleared"] = False
        _save_state(self.state)
        return reply

    async def _announce_answer(self, message_id: int, record: Question) -> discord.Message:
        """
        Close the posted question and reply to it with the answer.

        Safe to repeat if the reply fails. Raises discord.HTTPException.
        """
        message = await self._question_message(message_id, record)
        await self._redraw(message, record)
        return await message.reply(
            view=RevealView(record), mention_author=False, allowed_mentions=_NO_MENTIONS
        )

    def _scores_text(self, guild_id: int) -> str:
        """Everyone's number of right answers across the listed finished questions."""
        finished = self._question_groups(guild_id)["Finished"]
        scores: Counter[str] = Counter()
        for _, record in finished:
            for user_id, pick in record["answers"].items():
                scores[user_id] += pick == record["correct"]
        lines = [
            f"**{score} of {len(finished)}** <@{user_id}>"
            for user_id, score in scores.most_common()
        ]
        return _join_within(lines, "\n", MAX_SCORES_LEN) or "No finished questions yet."

    def _scorecard_embed(self, guild_id: int, user_id: int) -> discord.Embed:
        """
        One member's score and picks, newest question first.

        Unrevealed questions show only the member's own pick, so the card
        can't be used to find the right answer early.
        """
        lines = []
        score = revealed_count = 0
        for record in reversed(self.state["questions"].values()):
            if record["guild_id"] != guild_id:
                continue
            title = _question_title(record)
            pick = record["answers"].get(str(user_id))
            if not record["revealed"]:
                if pick and not record["deleted"]:
                    lines.append(f"⏳ {title}: you picked **{pick}**, not revealed yet")
                continue
            revealed_count += 1
            if pick == record["correct"]:
                score += 1
                lines.append(f"✅ {title}: you picked **{pick}**")
            elif pick:
                lines.append(
                    f"❌ {title}: you picked **{pick}**, the answer was **{record['correct']}**"
                )
            else:
                lines.append(f"➖ {title}: not answered")
        if revealed_count:
            summary = f"**{score} of {revealed_count}** right so far."
        elif lines:
            summary = "No answers have been revealed yet."
        else:
            summary = "You haven't answered any questions yet."
        return discord.Embed(
            title="Your score card",
            description=_join_within([summary, "", *lines], "\n", MAX_EMBED_DESCRIPTION_LEN),
            colour=EMBED_COLOUR,
        )

    def _revealed_questions(self, guild_id: int) -> list[Question]:
        """The server's finished questions, oldest first, including cleared ones."""
        return [
            record for record in self.state["questions"].values()
            if record["guild_id"] == guild_id and record["revealed"]
        ]
    def _participants(self, guild_id: int) -> list[str]:
        """Everyone who answered a finished question, in the order they first did."""
        return list(dict.fromkeys(
            user_id
            for record in self._revealed_questions(guild_id) for user_id in record["answers"]
        ))

    async def _send_scores(self, guild: discord.Guild) -> tuple[int, list[str]]:
        """DM all participants their results. Returns how many got it and who didn't."""
        revealed = self._revealed_questions(guild.id)
        participants = self._participants(guild.id)
        failed: list[str] = []
        for user_id in participants:
            try:
                dm_channel = await self.client.create_dm(discord.Object(int(user_id)))
                for embed in self._personal_embeds(guild.name, revealed, user_id):
                    await dm_channel.send(embed=embed)
            except Exception:
                # One member with closed DMs mustn't stop the others from getting theirs.
                failed.append(f"<@{user_id}>")
                logger.warning("Could not DM quiz results to %s", user_id, exc_info=True)
            await asyncio.sleep(DM_PAUSE_SECONDS)
        return len(participants) - len(failed), failed

    def _personal_embeds(
        self, guild_name: str, revealed: list[Question], user_id: str
    ) -> list[discord.Embed]:
        """One member's score and every finished question, split over as many embeds as needed."""
        score = sum(record["answers"].get(user_id) == record["correct"] for record in revealed)
        lines = [
            f"You got **{score} of {len(revealed)}** right. Thanks for playing!\n",
            *(_personal_result(record, user_id) for record in revealed),
        ]
        return [
            discord.Embed(
                title=f"Your quiz results in {guild_name}", description=page, colour=EMBED_COLOUR
            )
            for page in _split_pages(lines, MAX_EMBED_DESCRIPTION_LEN)
        ]

    def _mark_deleted(self, message_ids: set[int]) -> None:
        """Flag questions whose message is gone; their answers stay on disk."""
        questions = self.state["questions"]
        gone = [questions[str(mid)] for mid in message_ids if str(mid) in questions]
        for record in gone:
            record["deleted"] = True
        if gone:
            _save_state(self.state)


async def setup(client):
    await client.add_cog(Quiz(client))
