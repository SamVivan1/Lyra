"""
The screens of the interactive mode.

A view knows what a screen says, in two forms: ``body`` draws it for a full
terminal, ``intro`` and ``choices`` spell it out as lines for a plain one. Views
hold no state and read no input. Text from outside, such as a video title, only
ever enters a ``Text``, which never reads it as markup.
"""

import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from rich.console import Group, RenderableType
from rich.constrain import Constrain
from rich.layout import Layout
from rich.padding import Padding
from rich.rule import Rule
from rich.screen import Screen
from rich.table import Table
from rich.text import Text

from ..downloader.downloader import DownloadProgress
from .db_integration import LibraryOverview

# Mid tones on purpose: the terminal keeps its own background, light or dark.
BRASS = "#c8923a"
VEGA = "#5a9fd8"
GOOD = "#3fa56b"
BAD = "#e0604f"
MUTED = "#8390a2"

MAX_WIDTH = 100
HEADER_LINES = 3
FOOTER_LINES = 2
MARGIN = 2
# Below this width the less important columns are left out.
WIDE = 64

# The constellation Lyra, plotted from its star coordinates. Vega is the bright one.
CONSTELLATION = (
    "          •⠄⡀    ",
    "          ⡂  ⠁⠂✦ ",
    "          ⡂ ⡀⠂⠁  ",
    "        ⡀⡀•⠁     ",
    "   •⠄⠂⠁⠁ ⠨       ",
    "   ⠌     ⠅       ",
    "  ⠠⠁    ⠨        ",
    "  ⠨     ⠅        ",
    "  ⠅    ⠨         ",
    " ⠠⠁    ⠅         ",
    " ⠌⡀⡀⠄⠂●          ",
    " ●               ",
)

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

METADATA_FIELDS = (
    ("artist", "Artist"),
    ("title", "Title"),
    ("album", "Album"),
    ("track_number", "Track number"),
    ("release_date", "Release date"),
)


def clean(text: Any) -> str:
    """Drop control characters, so a video title cannot send commands to the terminal."""
    return "".join(c for c in str(text or "") if unicodedata.category(c) != "Cc").strip()


def count(number: int, noun: str) -> str:
    """A number and its noun: "1 track", "1,284 tracks"."""
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def megabytes(size: float) -> str:
    """A file size or a speed for people."""
    return f"{size / 1_000_000:.1f} MB"


def clock(seconds: float) -> str:
    """Seconds as m:ss."""
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}:{rest:02d}"


def _marker(selected: bool) -> Text:
    # Assembled, so that text appended to it does not inherit the color.
    return Text.assemble(("▌ " if selected else "  ", BRASS))


def _row_style(selected: bool) -> str:
    return "bold" if selected else ""


def _line(*parts: Tuple[str, str]) -> Text:
    """One line of styled parts that is cut, never wrapped."""
    return Text.assemble(*parts, no_wrap=True, overflow="ellipsis")


def frame(
    title: str,
    body: RenderableType,
    hints: Sequence[Tuple[str, str]],
    width: int,
    dry_run: bool = False
) -> Screen:
    """
    Put a body between the header and the key hints, filling the terminal.

    Args:
        title: Name of the screen
        body: What the screen shows
        hints: Pairs of key and meaning
        width: Terminal width
        dry_run: Whether to show the badge

    Returns:
        A renderable exactly as large as the terminal
    """
    layout = Layout()
    layout.split_column(
        Layout(_inset(header(title, dry_run), width), size=HEADER_LINES),
        Layout(_inset(body, width), ratio=1),
        Layout(_inset(_footer(hints, width), width), size=FOOTER_LINES),
    )
    return Screen(layout)


def _inset(content: RenderableType, width: int) -> RenderableType:
    return Padding(Constrain(content, min(width - 2 * MARGIN, MAX_WIDTH)), (0, MARGIN))


def header(title: str, dry_run: bool) -> RenderableType:
    """The top of every screen: where you are, and whether this is a simulation."""
    left = _line(("✦ ", VEGA), ("Lyra", "bold"), ("  ", ""), (title, MUTED))
    bar = Table.grid(expand=True)
    bar.add_column(ratio=1)
    bar.add_column(no_wrap=True)
    bar.add_row(left, Text(" DRY RUN ", style=f"bold reverse {BRASS}") if dry_run else "")
    return Group(bar, Rule(style=MUTED))


def _footer(hints: Sequence[Tuple[str, str]], width: int) -> Text:
    gap = " " * (4 if width >= WIDE else 2)
    text = Text("\n", no_wrap=True, overflow="ellipsis")
    for index, (key, meaning) in enumerate(hints):
        text.append((gap if index else "") + key, style="bold")
        text.append(f" {meaning}", style=MUTED)
    return text


class View:
    """A screen with something to choose from."""

    title: str
    # Extra keys, each with its meaning.
    keys: Dict[str, str] = {}
    back = "back"

    def choices(self) -> List[str]:
        """The options, one line each."""
        raise NotImplementedError

    def intro(self) -> List[str]:
        """What a plain terminal prints above the options."""
        return []

    def body(self, selected: int, width: int, height: int) -> RenderableType:
        """Draw the screen with one option selected, in the space given."""
        raise NotImplementedError


@dataclass
class HomeView(View):
    """The main menu, with a look at the library."""

    overview: LibraryOverview
    warning: Optional[str] = None

    title = "manual downloads"
    back = "quit"
    OPTIONS = (
        ("Search YouTube", "find a song by name"),
        ("Paste a link", "YouTube, SoundCloud, Bandcamp and more"),
        ("Quit", ""),
    )

    def choices(self) -> List[str]:
        return [label for label, _ in self.OPTIONS]

    def _summary(self) -> str:
        parts = [f"{count(self.overview.tracks, 'track')} in the library"]
        if self.overview.waiting:
            parts.append(f"{self.overview.waiting:,} waiting")
        if self.overview.given_up:
            parts.append(f"{self.overview.given_up:,} given up")
        return ", ".join(parts)

    def intro(self) -> List[str]:
        return [self._summary()] + ([f"Warning: {self.warning}"] if self.warning else [])

    def body(self, selected: int, width: int, height: int) -> RenderableType:
        menu = Table.grid(padding=(0, 2, 0, 0))
        menu.add_column(no_wrap=True)
        menu.add_column(no_wrap=True, overflow="ellipsis")
        for index, (label, detail) in enumerate(self.OPTIONS):
            chosen = index == selected
            menu.add_row(
                _marker(chosen) + Text(label, style=_row_style(chosen)),
                Text(detail if width >= WIDE else "", style=MUTED)
            )

        lines: List[RenderableType] = [menu, "", _line((f"  {self._summary()}", ""))]
        if self.warning:
            lines += ["", Text(f"  ! {self.warning}", style=BAD)]
        if self.overview.recent and height >= 10 + len(self.overview.recent):
            lines += ["", _line(("  Recently added", MUTED))]
            lines += [
                _line(("  " + clean(title), ""), (f"  {clean(artist)}", MUTED))
                for artist, title in self.overview.recent
            ]

        if width < 84 or height < len(CONSTELLATION):
            return Group(*lines)
        columns = Table.grid(expand=True)
        columns.add_column(ratio=1)
        columns.add_column(width=len(CONSTELLATION[0]) + 2)
        columns.add_row(Group(*lines), _constellation())
        return columns


def _constellation() -> Text:
    sky = Text(no_wrap=True)
    for row in CONSTELLATION:
        for char in row:
            sky.append(char, style=f"bold {VEGA}" if char in "✦•●" else MUTED)
        sky.append("\n")
    return sky


@dataclass
class ResultsView(View):
    """Search results."""

    query: str
    results: List[Dict[str, Any]]
    owned: List[bool]

    title = "search results"
    keys = {"/": "new search"}

    def choices(self) -> List[str]:
        return [
            f"[{r['duration']}] {r['title']} (by {r['uploader']})" + (" [in library]" if owned else "")
            for r, owned in zip(self.results, self.owned)
        ]

    def intro(self) -> List[str]:
        return [f"Results for: {self.query}"]

    def body(self, selected: int, width: int, height: int) -> RenderableType:
        room = max(height - 2, 1)
        first = min(max(selected - room + 1, 0), max(len(self.results) - room, 0))
        wide = width >= WIDE

        owned_mark = "✓ in library" if wide else "✓"

        table = Table.grid(expand=True, padding=(0, 2, 0, 0))
        table.add_column(width=4, no_wrap=True)
        table.add_column(ratio=3, no_wrap=True, overflow="ellipsis")
        if wide:
            table.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        table.add_column(no_wrap=True)
        table.add_column(justify="right", no_wrap=True)
        for index in range(first, min(first + room, len(self.results))):
            result, chosen = self.results[index], index == selected
            cells = [
                _marker(chosen) + Text(str(index + 1), style=MUTED),
                Text(result["title"], style=_row_style(chosen)),
            ]
            if wide:
                cells.append(Text(result["uploader"], style=MUTED))
            cells.append(Text(owned_mark if self.owned[index] else "", style=GOOD))
            cells.append(Text(result["duration"], style=MUTED))
            table.add_row(*cells)
        return Group(_line(("  Results for ", MUTED), (self.query, "")), "", table)


@dataclass
class ReviewView(View):
    """The tags a download will get, each open to correction."""

    metadata: Dict[str, Any]
    target: str
    source: str
    owned: bool = False

    title = "check the details"

    @property
    def download_index(self) -> int:
        """Position of the download option, which follows the fields."""
        return len(METADATA_FIELDS)

    def _value(self, name: str) -> str:
        return clean(self.metadata.get(name))

    def _origin(self) -> str:
        if self.metadata.get("matched"):
            return "Details from MusicBrainz"
        return "No MusicBrainz match, so these come from the video"

    def choices(self) -> List[str]:
        fields = [f"Edit {label}: {self._value(name) or '-'}" for name, label in METADATA_FIELDS]
        return fields + ["Download"]

    def intro(self) -> List[str]:
        lines = [f"{self._origin()}.", f"Source: {self.source}", f"Saves to: {self.target}"]
        return lines + (["This track is already in the library."] if self.owned else [])

    def body(self, selected: int, width: int, height: int) -> RenderableType:
        form = Table.grid(expand=True, padding=(0, 2, 0, 0))
        form.add_column(width=16, no_wrap=True)
        form.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        for index, (name, label) in enumerate(METADATA_FIELDS):
            chosen = index == selected
            value = self._value(name)
            form.add_row(
                _marker(chosen) + Text(label, style="bold" if chosen else MUTED),
                Text(value or "not set", style=_row_style(chosen) if value else MUTED),
            )

        chosen = selected == self.download_index
        button = _marker(chosen) + Text(
            " Download " if chosen else "Download", style=f"bold reverse {BRASS}" if chosen else ""
        )
        lines: List[RenderableType] = [
            _line((f"  {self._origin()}", MUTED)), "", form, "", button, "",
            _line(("  From      ", MUTED), (self.source, "")),
            Text.assemble(("  Saves to  ", MUTED), (self.target, ""), overflow="fold"),
        ]
        if self.owned:
            lines += ["", _line(("  ✓ Already in the library", GOOD))]
        return Group(*lines)


@dataclass
class MessageView(View):
    """How something ended, and what can be done next."""

    title: str
    tone: str  # "good", "bad" or "plain"
    headline: str
    details: List[str] = field(default_factory=list)
    options: List[str] = field(default_factory=list)

    SYMBOLS = {"good": ("✓", GOOD), "bad": ("✗", BAD), "plain": ("·", BRASS)}
    PLAIN_SYMBOLS = {"good": "[ok]", "bad": "[x]", "plain": "[-]"}

    def choices(self) -> List[str]:
        return self.options

    def announcement(self) -> List[str]:
        """The message itself as plain lines."""
        return [f"{self.PLAIN_SYMBOLS[self.tone]} {self.headline}", *self.details]

    def body(self, selected: int, width: int, height: int) -> RenderableType:
        symbol, color = self.SYMBOLS[self.tone]
        lines: List[RenderableType] = [
            Text.assemble(("  ", ""), (symbol, f"bold {color}"), (f" {self.headline}", "bold")), ""
        ]
        lines += [Padding(Text(detail, style=MUTED, overflow="fold"), (0, 0, 0, 4)) for detail in self.details]
        lines.append("")
        for index, option in enumerate(self.options):
            chosen = index == selected
            lines.append(_marker(chosen) + Text(option, style=_row_style(chosen)))
        return Group(*lines)


class WaitView:
    """A spinner for work of unknown length."""

    def __init__(self, message: str) -> None:
        self.message = message
        self.started = time.monotonic()

    def body(self, width: int) -> RenderableType:
        """Draw the current moment."""
        elapsed = time.monotonic() - self.started
        spinner = SPINNER[int(elapsed * 10) % len(SPINNER)]
        # The time shows only once the wait is long enough to wonder about.
        passed = f"  {clock(elapsed)}" if elapsed >= 3 else ""
        return _line((f"  {spinner} ", BRASS), (self.message, ""), (passed, MUTED))


class DownloadView:
    """The stages of a running download."""

    STAGES = (
        ("download", "Download audio"),
        ("convert", "Convert to MP3"),
        ("tag", "Write tags and cover"),
    )

    def __init__(self, heading: str) -> None:
        self.heading = heading
        self.progress: Optional[DownloadProgress] = None
        self.total: Optional[float] = None
        self.started = time.monotonic()

    def update(self, progress: DownloadProgress) -> bool:
        """
        Take a progress report.

        Returns:
            True when it begins a new stage
        """
        before = self._stage()
        order = [name for name, _ in self.STAGES]
        if order.index(progress.stage) < before:
            return False
        is_new = self.progress is None or order.index(progress.stage) > before
        self.progress = progress
        self.total = progress.total_bytes or self.total
        return is_new

    def _stage(self) -> int:
        stage = self.progress.stage if self.progress else "download"
        return [name for name, _ in self.STAGES].index(stage)

    def body(self, width: int) -> RenderableType:
        """Draw the current moment."""
        current = self._stage()
        spinner = SPINNER[int((time.monotonic() - self.started) * 10) % len(SPINNER)]
        lines: List[RenderableType] = [_line((f"  {self.heading}", "bold")), ""]
        for index, (name, label) in enumerate(self.STAGES):
            if index < current:
                size = f"  {megabytes(self.total)}" if name == "download" and self.total else ""
                lines.append(_line(("  ✓ ", GOOD), (label, ""), (size, MUTED)))
            elif index > current:
                lines.append(_line(("  · ", MUTED), (label, MUTED)))
            else:
                lines.append(_line((f"  {spinner} ", BRASS), (label, "bold")))
                if name == "download":
                    lines.append(self._bar(width))
        return Group(*lines)

    def _bar(self, width: int) -> Text:
        progress = self.progress
        if progress is None or progress.done_bytes is None:
            return _line(("    Contacting the site", MUTED))
        if not progress.total_bytes:
            return _line((f"    {megabytes(progress.done_bytes)}", MUTED))

        share = min(progress.done_bytes / progress.total_bytes, 1.0)
        facts = [f"{share:4.0%}", f"{megabytes(progress.done_bytes)} of {megabytes(progress.total_bytes)}"]
        if progress.speed and width >= WIDE:
            facts.append(f"{megabytes(progress.speed)}/s")
        if progress.eta and width >= WIDE:
            facts.append(f"{clock(progress.eta)} left")
        cells = max(min(width - 2 * MARGIN - 54, 40), 10)
        filled = round(share * cells)
        return _line(
            ("    ", ""), ("━" * filled, BRASS), ("─" * (cells - filled), MUTED),
            ("  " + "   ".join(facts), MUTED)
        )
