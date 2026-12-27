"""
Quiz cog — multiple-choice questions that members answer with one tap.

Slash commands for admins and QUIZ_ADMIN_IDS (hidden from non-admins by default):
  /quiz post    — paste a question and its answer, preview, then post it now
                  or queue it for later
  /quiz cancel  — drop a queued question before it goes live
  /quiz reveal  — close a question and announce the right answer
  /quiz results — list every active and finished question with everyone's
                  score, or see who picked what on one of them (ephemeral)
  /quiz clear   — take questions off the /quiz results list
  /quiz endtime — set when questions close and reveal themselves
  /quiz dmscores — once the quiz is over, DM every participant their own score
                  with what they got right and wrong

Slash command for everyone:
  /scorecard    — see your own score and picks (ephemeral)

Members don't need a command to answer: every posted question has one button
per option (A, B, C, …) under the embed. A tap is confirmed privately, without
saying whether it's right, and can be changed until the answer is revealed.

**Privacy.** Nothing public says what anyone picked. Even a "2 of 2 got it
right" count would give picks away in a small quiz, so the reveal has none.
The score card never says whether a pick on an unrevealed question is right.
`/quiz dmscores` leaves unrevealed questions out, and each DM holds only that
member's own picks.

**Persistent buttons.** Every question uses the same button ids, so one
timeout-free `QuizView` registered in `cog_load` handles clicks on all of
them after a restart. The question is looked up by the message id.

**Start and end times.** Times are typed in Pacific time. A question ends at
the first midnight after it goes live unless an admin picks another time. Once
its end passes, picks are refused and the `_run_due` loop reveals it within
CHECK_INTERVAL_SECONDS. The same loop then posts queued questions whose start
has come, so one can follow another. Anything missed while the bot was offline
happens at startup.

Deleting a posted question in Discord cancels it if it wasn't revealed yet.
Answers are kept on disk either way, and revealed questions still count.
Clearing only hides a question from the `/quiz results` list and its scores:
an active one can still be answered and revealed (which lists it again), and
score cards keep counting it.

State is persisted in `data/Quiz.json`:
  {"questions": {"<message_id>": Question},
   "scheduled": {"<id>": ScheduledQuestion}}
See `_storage.py` for how it is written and read.
"""

import asyncio
import logging
import re
from collections import Counter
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
    # True once an admin took it off the /quiz results list.
    cleared: bool
    # Member id → picked letter. Keyed by str because JSON object keys are always strings.
    answers: dict[str, str]


class Timing(NamedTuple):
    """When a new question goes live (None: right away) and ends (None: when an admin says)."""

    starts_at: int | None
    ends_at: int | None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DATA_FILE = "Quiz.json"

EMBED_COLOUR = discord.Colour(0xFDA2F5)

LETTERS = "ABCDEFGHIJ"
MIN_OPTIONS = 2

# Together with the option formatting these stay within Discord's 4096
# embed-description limit.
MAX_QUESTION_LEN = 3000
MAX_ANSWER_LEN = 2000
MAX_EMBED_FIELD_LEN = 1024
MAX_EMBED_DESCRIPTION_LEN = 4096
# One list page and the scores share a message, whose embeds may total 6000 characters.
MAX_RESULTS_PAGE_LEN = 1800
MAX_SNIPPET_LEN = 60
# Longer in the DMs, where members read back what each question and answer was.
MAX_DM_SNIPPET_LEN = 250
MAX_AUTOCOMPLETE_CHOICES = 25

OPEN_FOOTER = "Tap a letter to answer. You can change it until the answer is revealed."
REVEALED_FOOTER = "This question is closed."
ANSWER_FOOTER = "Use /scorecard to privately see how you're doing."

SCORECARD_COMMAND = "scorecard"

# How long an unposted draft stays editable.
DRAFT_TIMEOUT_SECONDS = 900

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
# What the `starts` suggestion fills in.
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


def _parse_end(raw: str | None, starts_at: int) -> int | None:
    """An end time after `starts_at`: midnight by default, or None for `off`."""
    if raw is None:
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


def _question_embed(question: QuizDraft, revealed: bool = False) -> discord.Embed:
    """The public embed: the question, then one lettered line per option."""
    lines = [question["text"], ""]
    for letter, option in zip(LETTERS, question["options"]):
        mark = "✅ " if revealed and letter == question["correct"] else ""
        lines.append(f"{mark}**{letter})** {option}")
    if question["ends_at"] is not None and not revealed:
        lines += ["", f"Closes <t:{question['ends_at']}:f> (<t:{question['ends_at']}:R>)"]
    embed = discord.Embed(
        title=_question_title(question), description="\n".join(lines), colour=EMBED_COLOUR
    )
    embed.set_footer(text=REVEALED_FOOTER if revealed else OPEN_FOOTER)
    return embed


def _answer_text(question: QuizDraft) -> str:
    """The right letter and option, plus the explanation unless it already repeats the option."""
    option = question["options"][LETTERS.index(question["correct"])]
    explanation = question["explanation"]
    if explanation.casefold().startswith(option.casefold()):
        body = explanation
    else:
        body = f"{option}\n\n{explanation}".strip()
    return f"**{question['correct']})** {body}"[:MAX_EMBED_DESCRIPTION_LEN]


def _count_correct(question: Question) -> int:
    return sum(letter == question["correct"] for letter in question["answers"].values())


def _is_listed(record: Question) -> bool:
    """True if /quiz results shows this question: not cleared, and not cancelled by deletion."""
    return not record["cleared"] and (record["revealed"] or not record["deleted"])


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


def _scheduled_line(scheduled: ScheduledQuestion) -> str:
    """One /quiz results line for a queued question."""
    ends = f"<t:{scheduled['ends_at']}:f>" if scheduled["ends_at"] is not None else "no end time"
    return (
        f"- {_question_title(scheduled)}: {_snippet(scheduled['text'])} "
        f"(<#{scheduled['channel_id']}>, <t:{scheduled['starts_at']}:f> to {ends})"
    )


def _results_line(message_id: str, record: Question) -> str:
    """One /quiz results line: a link, the start of the question, and the answer counts."""
    title = _question_title(record)
    if not record["deleted"]:
        url = (
            f"https://discord.com/channels/{record['guild_id']}/{record['channel_id']}/{message_id}"
        )
        title = f"[{title}]({url})"
    total = len(record["answers"])
    counts = f"{_count_correct(record)} of {total} right" if total else "no answers yet"
    if record["ends_at"] is not None and not record["revealed"]:
        counts += f", ends <t:{record['ends_at']}:f>"
    return f"- {title}: {_snippet(record['text'])} ({counts})"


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
# Views and modals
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


class QuizView(discord.ui.View):
    """The public answer buttons. Never times out, so old questions keep working."""

    def __init__(self, cog: "Quiz", option_count: int, disabled: bool = False):
        super().__init__(timeout=None)
        for letter in LETTERS[:option_count]:
            self.add_item(AnswerButton(cog, letter, disabled))

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)


class AnswerButton(discord.ui.Button):
    """One letter under a question."""

    def __init__(self, cog: "Quiz", letter: str, disabled: bool):
        super().__init__(
            label=letter,
            style=discord.ButtonStyle.primary,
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


class QuestionModal(discord.ui.Modal, title="New quiz question"):
    """Two paste boxes: the question with its options, and the answer."""

    def __init__(
        self,
        cog: "Quiz",
        channel: discord.TextChannel,
        timing: Timing,
        raw_question: str | None = None,
        raw_answer: str | None = None,
    ):
        super().__init__(timeout=DRAFT_TIMEOUT_SECONDS)
        self.cog = cog
        self.channel = channel
        self.timing = timing
        self.question_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=raw_question,
            placeholder="7. What happens?\nA) First option\nB) Second option\nC) Third option",
            max_length=MAX_QUESTION_LEN,
        )
        self.answer_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=raw_answer,
            placeholder="7. C) Third option. This is why…",
            max_length=MAX_ANSWER_LEN,
        )
        self.add_item(discord.ui.Label(
            text="Question and options",
            description="One option per line, starting with A), B), C)…",
            component=self.question_input,
        ))
        self.add_item(discord.ui.Label(
            text="Answer",
            description="The right letter, then an explanation if you want. Hidden until reveal.",
            component=self.answer_input,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self.question_input.value, self.answer_input.value)
        try:
            draft = _parse_draft(*raw)
            draft["ends_at"] = self.timing.ends_at
        except ValueError as e:
            draft = None
            message = {"content": f"{e} Nothing was posted.", "embeds": []}
        else:
            answer = discord.Embed(
                title="Answer (only you see this)",
                description=_answer_text(draft),
                colour=EMBED_COLOUR,
            )
            starts_at = self.timing.starts_at
            goes_live = f"<t:{starts_at}:F>" if starts_at else "as soon as you click **Post**"
            message = {
                "content": f"Preview for {self.channel.mention}. It goes live {goes_live}.",
                "embeds": [_question_embed(draft), answer],
            }
        view = DraftView(self.cog, self.channel, self.timing, raw, draft)
        # Editing reopens the pop-up from the preview, which is then updated in place.
        if interaction.message is not None:
            await interaction.response.edit_message(view=view, **message)
        else:
            await interaction.response.send_message(view=view, ephemeral=True, **message)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _report_component_error(interaction, error)


class DraftView(discord.ui.View):
    """Post/Edit buttons under the admin's private preview; Post is hidden for a bad draft."""

    def __init__(
        self,
        cog: "Quiz",
        channel: discord.TextChannel,
        timing: Timing,
        raw: tuple[str, str],
        draft: QuizDraft | None,
    ):
        super().__init__(timeout=DRAFT_TIMEOUT_SECONDS)
        self.cog = cog
        self.channel = channel
        self.timing = timing
        self.raw = raw
        self.draft = draft
        if timing.starts_at is not None:
            self.post.label = "Schedule"
        if draft is None:
            self.remove_item(self.post)

    @discord.ui.button(label="Post", style=discord.ButtonStyle.success)
    async def post(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # Stop first so a double click can't post the question twice.
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.defer()
        starts_at = self.timing.starts_at
        if starts_at is not None and starts_at > _now():
            self.cog._schedule_question(interaction.id, self.channel, starts_at, self.draft)
            await interaction.edit_original_response(
                content=(
                    f"Scheduled for {self.channel.mention} at <t:{starts_at}:F>. {self._closing()}"
                    "\nTo drop it before then, use `/quiz cancel`."
                ),
                embeds=[],
                view=None,
            )
            return
        try:
            message = await self.cog._post_question(self.channel, self.draft)
        except discord.HTTPException as e:
            await interaction.edit_original_response(
                content=f"Failed to post in {self.channel.mention}: {e}.",
                view=DraftView(self.cog, self.channel, self.timing, self.raw, self.draft),
            )
            return
        await interaction.edit_original_response(
            content=f"Posted: {message.jump_url}\n{self._closing()}",
            embeds=[],
            view=None,
        )

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(
            QuestionModal(self.cog, self.channel, self.timing, *self.raw)
        )

    def _closing(self) -> str:
        if self.draft["ends_at"] is None:
            return "Use `/quiz reveal` when you want to close it and show the answer."
        return f"It closes and shows the answer at <t:{self.draft['ends_at']}:F>."

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)


class SendScoresView(discord.ui.View):
    """The confirmation under /quiz dmscores, because sent DMs can't be called back."""

    def __init__(self, cog: "Quiz"):
        super().__init__(timeout=DRAFT_TIMEOUT_SECONDS)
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
        self.client.add_view(QuizView(self, len(LETTERS)))
        self._run_due.start()

    async def cog_unload(self) -> None:
        self._run_due.cancel()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """
        Hard-gate every slash command in this cog except /scorecard on `_can_manage`.

        Server owners can override default_permissions in Server Settings →
        Integrations; this is the server-side enforcement. It does not apply
        to autocomplete, which checks separately, or to the answer buttons.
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
    # Admin commands (/quiz)
    # -----------------------------------------------------------------------

    quiz_group = app_commands.Group(
        name="quiz",
        description="Post quiz questions and reveal their answers.",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    @quiz_group.command(name="post", description="Write a quiz question and post it.")
    @app_commands.describe(
        channel="Channel to post the question in",
        starts=f"When it appears (default: now). {TIME_HINT}",
        ends=f'When it closes (default: next 12am), or "off". {TIME_HINT}',
    )
    async def quiz_post(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        starts: str | None = None,
        ends: str | None = None,
    ) -> None:
        """Check channel access, then open the pop-up for the question and answer."""
        bot_perms = channel.permissions_for(interaction.guild.me)
        needed = {
            "View Channel": bot_perms.view_channel,
            "Send Messages": bot_perms.send_messages,
            "Embed Links": bot_perms.embed_links,
            "Read Message History": bot_perms.read_message_history,
        }
        missing = [name for name, granted in needed.items() if not granted]
        if missing:
            await interaction.response.send_message(
                f"I need {', '.join(f'**{name}**' for name in missing)} in "
                f"{channel.mention} to run a quiz there.",
                ephemeral=True,
            )
            return
        try:
            starts_at = self._parse_start(starts, interaction.guild_id)
            ends_at = _parse_end(ends, starts_at or _now())
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        await interaction.response.send_modal(
            QuestionModal(self, channel, Timing(starts_at, ends_at))
        )

    @quiz_group.command(name="cancel", description="Drop a scheduled question before it's posted.")
    @app_commands.describe(question="The scheduled question to drop")
    async def quiz_cancel(self, interaction: discord.Interaction, question: str) -> None:
        """Remove a queued question, showing its text so it can be reused."""
        scheduled = self.state["scheduled"].get(question)
        if scheduled is None or scheduled["guild_id"] != interaction.guild_id:
            await interaction.response.send_message(
                "No scheduled question found. Pick one from the suggestions. "
                "To drop one that's already posted, delete its message.",
                ephemeral=True,
            )
            return
        del self.state["scheduled"][question]
        _save_state(self.state)
        answer = discord.Embed(
            title="Answer", description=_answer_text(scheduled), colour=EMBED_COLOUR
        )
        await interaction.response.send_message(
            "Cancelled. This question won't be posted:",
            embeds=[_question_embed(scheduled), answer],
            ephemeral=True,
        )

    @quiz_group.command(name="reveal", description="Close a question and show the answer.")
    @app_commands.describe(question="The question to reveal")
    async def quiz_reveal(self, interaction: discord.Interaction, question: str) -> None:
        """Mark the posted question as closed and reply to it with the answer."""
        record = self._find_question(interaction.guild_id, question)
        if record is None:
            await self._send_not_found(interaction)
            return
        if record["revealed"]:
            await interaction.response.send_message(
                "That answer was already revealed.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if record["revealed"]:
            await interaction.followup.send("That answer was already revealed.", ephemeral=True)
            return
        try:
            reply = await self._reveal(int(question), record)
        except discord.NotFound:
            await interaction.followup.send(
                "That question's message or channel was deleted, so it's cancelled.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"Couldn't reveal the answer: {e}. Run the command again to retry.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(f"Revealed: {reply.jump_url}", ephemeral=True)

    @quiz_group.command(name="endtime", description="Set when questions close and show the answer.")
    @app_commands.describe(
        time=f'{TIME_HINT}, or "off" to remove it',
        question="Leave empty to set it for every active question",
    )
    async def quiz_endtime(
        self, interaction: discord.Interaction, time: str, question: str | None = None
    ) -> None:
        """Set or remove the end time of one or all active questions, and show it on them."""
        try:
            ends_at = _parse_end(time, _now())
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        active = {
            message_id: record for message_id, record in self.state["questions"].items()
            if record["guild_id"] == interaction.guild_id
            and _is_open(record)
            and not record["deleted"]
            and question in (None, message_id)
        }
        if not active:
            await interaction.response.send_message(
                "There's no active question to set that for.", ephemeral=True
            )
            return
        # Saved before the slower message edits, so the end time holds even if those fail.
        for record in active.values():
            record["ends_at"] = ends_at
        _save_state(self.state)
        await interaction.response.defer(ephemeral=True, thinking=True)
        failed = 0
        for message_id, record in active.items():
            if record["revealed"]:
                continue
            try:
                await self._refresh_post(int(message_id), record)
            except discord.HTTPException:
                failed += 1
                logger.exception("Could not show the new end time on question %s", message_id)
        remaining = sum(not record["deleted"] for record in active.values())
        count = "1 active question" if remaining == 1 else f"{remaining} active questions"
        if ends_at is None:
            notice = f"Removed the end time from {count}. Close them with `/quiz reveal`."
        else:
            notice = (
                f"{count} will close and show the answer at <t:{ends_at}:F> (<t:{ends_at}:R>)."
            )
        if failed:
            notice += f"\nI couldn't update the text of {failed} posted message(s)."
        await interaction.followup.send(notice, ephemeral=True)

    @quiz_group.command(name="results", description="List all questions, or see who answered what.")
    @app_commands.describe(question="Leave empty to list every active and finished question")
    async def quiz_results(
        self, interaction: discord.Interaction, question: str | None = None
    ) -> None:
        if question is not None:
            record = self._find_question(interaction.guild_id, question)
            if record is None:
                await self._send_not_found(interaction)
                return
            await interaction.response.send_message(
                embed=self._results_embed(record), ephemeral=True, allowed_mentions=_NO_MENTIONS
            )
            return
        first_page, *more_pages = self._overview_embeds(interaction.guild_id)
        await interaction.response.send_message(
            embeds=[self._scores_embed(interaction.guild_id), first_page],
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )
        for page in more_pages:
            await interaction.followup.send(
                embed=page, ephemeral=True, allowed_mentions=_NO_MENTIONS
            )

    @quiz_group.command(name="clear", description="Clear the /quiz results list.")
    @app_commands.describe(question="Leave empty to clear every question from the list")
    async def quiz_clear(
        self, interaction: discord.Interaction, question: str | None = None
    ) -> None:
        """Hide one or all listed questions from /quiz results without deleting anything."""
        if question is None:
            records = [record for _, record in self._listed_questions(interaction.guild_id)]
        else:
            record = self._find_question(interaction.guild_id, question)
            if record is None:
                await self._send_not_found(interaction)
                return
            records = [record] if _is_listed(record) else []
        if not records:
            await interaction.response.send_message(
                "There's nothing to clear from `/quiz results`.", ephemeral=True
            )
            return
        for record in records:
            record["cleared"] = True
        _save_state(self.state)
        count = "1 question" if len(records) == 1 else f"{len(records)} questions"
        notice = f"Cleared {count} from `/quiz results`. Answers and score cards are kept."
        if any(not record["revealed"] for record in records):
            notice += (
                " Active questions can still be answered, and come back to the list "
                "when you reveal them."
            )
        await interaction.response.send_message(notice, ephemeral=True)

    @quiz_group.command(name="dmscores", description="DM every participant their score.")
    async def quiz_dmscores(self, interaction: discord.Interaction) -> None:
        """Say who would get a DM about what, and send them once confirmed."""
        revealed = self._revealed_questions(interaction.guild_id)
        participants = {user_id for record in revealed for user_id in record["answers"]}
        if not participants:
            await interaction.response.send_message(
                "Nobody has answered a finished question yet, so there's nothing to send.",
                ephemeral=True,
            )
            return
        questions = "1 finished question" if len(revealed) == 1 else (
            f"{len(revealed)} finished questions"
        )
        notice = (
            f"This sends a DM to {_member_count(len(participants))} with their score on "
            f"{questions}, and which ones they got right and wrong. It can't be undone."
        )
        unfinished = sum(
            question["guild_id"] == interaction.guild_id
            for question in [
                *self.state["scheduled"].values(),
                *(
                    record for record in self.state["questions"].values()
                    if not record["revealed"] and not record["deleted"]
                ),
            ]
        )
        if unfinished:
            notice += (
                f"\n⚠️ The quiz isn't over: {unfinished} active or scheduled question(s) "
                "won't be included."
            )
        await interaction.response.send_message(notice, view=SendScoresView(self), ephemeral=True)

    @quiz_reveal.autocomplete("question")
    async def _reveal_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return self._question_choices(interaction, current, include_revealed=False)

    @quiz_post.autocomplete("starts")
    async def _starts_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Offer to queue the question right behind the last one."""
        last_end = self._last_end(interaction.guild_id)
        if not _can_manage(interaction) or last_end is None:
            return []
        when = datetime.fromtimestamp(last_end, ZoneInfo(QUIZ_TIMEZONE))
        label = f"After the last question ends ({when:%m/%d %I:%M %p} Pacific)"
        return [app_commands.Choice(name=label, value=AFTER_LAST)]

    @quiz_cancel.autocomplete("question")
    async def _cancel_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not _can_manage(interaction):
            return []
        choices = []
        for schedule_id, scheduled in self.state["scheduled"].items():
            label = " ".join(f"{_question_title(scheduled)}: {scheduled['text']}".split())
            if (
                scheduled["guild_id"] == interaction.guild_id
                and current.lower() in label.lower()
            ):
                choices.append(app_commands.Choice(name=label[:100], value=schedule_id))
        return choices[:MAX_AUTOCOMPLETE_CHOICES]

    @quiz_endtime.autocomplete("question")
    async def _endtime_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return self._question_choices(interaction, current, include_revealed=False)

    @quiz_results.autocomplete("question")
    async def _results_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return self._question_choices(interaction, current, include_revealed=True)

    @quiz_clear.autocomplete("question")
    async def _clear_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return self._question_choices(
            interaction, current, include_revealed=True, listed_only=True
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

    def _find_question(self, guild_id: int, message_id: str) -> Question | None:
        """The question picked via autocomplete, unless it belongs to another server."""
        record = self.state["questions"].get(message_id)
        return record if record is not None and record["guild_id"] == guild_id else None

    async def _send_not_found(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            "No question found. Pick one from the suggestions.", ephemeral=True
        )

    def _question_choices(
        self,
        interaction: discord.Interaction,
        current: str,
        include_revealed: bool,
        listed_only: bool = False,
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete suggestions, newest question first."""
        # Autocomplete bypasses interaction_check, so gate it here too.
        if not _can_manage(interaction):
            return []
        choices = []
        for message_id, record in reversed(self.state["questions"].items()):
            if record["guild_id"] != interaction.guild_id:
                continue
            if not include_revealed and (record["revealed"] or record["deleted"]):
                continue
            if listed_only and not _is_listed(record):
                continue
            label = " ".join(f"{_question_title(record)}: {record['text']}".split())
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=message_id))
        return choices[:MAX_AUTOCOMPLETE_CHOICES]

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

    def _parse_start(self, raw: str | None, guild_id: int) -> int | None:
        """A typed start time, the end of the last question, or None for right away."""
        if raw is None or raw.strip().lower() == "now":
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
            embed=_question_embed(draft), view=QuizView(self, len(draft["options"]))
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
        return f"Your answer is **{letter}**. Tap another letter to change it."

    async def _question_message(
        self, message_id: int, record: Question
    ) -> discord.PartialMessage:
        """A handle for editing the posted question. Raises discord.HTTPException."""
        channel = self.client.get_channel(record["channel_id"])
        if channel is None:
            channel = await self.client.fetch_channel(record["channel_id"])
        return channel.get_partial_message(message_id)

    async def _refresh_post(self, message_id: int, record: Question) -> None:
        """
        Redraw an open question's embed, or cancel it if its message is gone.

        Raises discord.HTTPException for other failures.
        """
        try:
            message = await self._question_message(message_id, record)
            await message.edit(embed=_question_embed(record))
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
        await message.edit(
            embed=_question_embed(record, revealed=True),
            view=QuizView(self, len(record["options"]), disabled=True),
        )
        embed = discord.Embed(
            title=f"{_question_title(record)}: answer",
            description=_answer_text(record),
            colour=EMBED_COLOUR,
        )
        embed.set_footer(text=ANSWER_FOOTER)
        return await message.reply(embed=embed, mention_author=False)

    def _results_embed(self, record: Question) -> discord.Embed:
        """Who picked each option of one question."""
        embed = discord.Embed(
            title=f"{_question_title(record)}: results",
            description=(
                f"{_count_correct(record)} of {len(record['answers'])} got it right."
                if record["answers"]
                else "Nobody has answered yet."
            ),
            colour=EMBED_COLOUR,
        )
        for letter in LETTERS[:len(record["options"])]:
            members = [
                f"<@{user_id}>" for user_id, pick in record["answers"].items() if pick == letter
            ]
            mark = " ✅" if letter == record["correct"] else ""
            embed.add_field(
                name=f"{letter}{mark} ({len(members)})",
                value=_join_within(members, ", ", MAX_EMBED_FIELD_LEN) or "Nobody",
                inline=False,
            )
        return embed

    def _listed_questions(self, guild_id: int) -> list[tuple[str, Question]]:
        """The server's questions that /quiz results shows, oldest first."""
        return [
            (message_id, record) for message_id, record in self.state["questions"].items()
            if record["guild_id"] == guild_id and _is_listed(record)
        ]

    def _overview_embeds(self, guild_id: int) -> list[discord.Embed]:
        """Queued, active and finished questions, split over as many embeds as needed."""
        scheduled = [
            _scheduled_line(question)
            for question in sorted(
                self.state["scheduled"].values(), key=lambda question: question["starts_at"]
            )
            if question["guild_id"] == guild_id
        ]
        active: list[str] = []
        finished: list[str] = []
        for message_id, record in self._listed_questions(guild_id):
            (finished if record["revealed"] else active).append(_results_line(message_id, record))
        lines = [
            f"**Active ({len(active)})**",
            *(active or ["None"]),
            f"**Finished ({len(finished)})**",
            *(finished or ["None"]),
        ]
        if scheduled:
            lines = [f"**Scheduled ({len(scheduled)})**", *scheduled, *lines]
        return [
            discord.Embed(title="Quiz questions", description=page, colour=EMBED_COLOUR)
            for page in _split_pages(lines, MAX_RESULTS_PAGE_LEN)
        ]

    def _scores_embed(self, guild_id: int) -> discord.Embed:
        """Everyone's number of right answers across the listed finished questions."""
        revealed = [
            record for _, record in self._listed_questions(guild_id) if record["revealed"]
        ]
        scores: Counter[str] = Counter()
        for record in revealed:
            for user_id, pick in record["answers"].items():
                scores[user_id] += pick == record["correct"]
        lines = [
            f"<@{user_id}>: {score} of {len(revealed)}" for user_id, score in scores.most_common()
        ]
        return discord.Embed(
            title="Quiz scores",
            description=(
                _join_within(lines, "\n", MAX_EMBED_DESCRIPTION_LEN)
                or "No answers on finished questions yet."
            ),
            colour=EMBED_COLOUR,
        )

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

    async def _send_scores(self, guild: discord.Guild) -> tuple[int, list[str]]:
        """DM all participants their results. Returns how many got it and who didn't."""
        revealed = self._revealed_questions(guild.id)
        # A dict instead of a set keeps the order in which members joined the quiz.
        participants = dict.fromkeys(
            user_id for record in revealed for user_id in record["answers"]
        )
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
