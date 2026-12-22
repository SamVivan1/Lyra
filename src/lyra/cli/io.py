"""
How the interactive mode talks to a terminal.

``TuiIO`` draws full screens. ``PlainIO`` prints lines and reads answers, for a
pipe, a dumb terminal or ``--plain``. The flow in ``interactive.py`` uses either
without knowing which.
"""

import logging
import os
import sys
import threading
from contextlib import contextmanager
from typing import Any, Callable, ContextManager, Iterator, List, Optional, Protocol, Sequence, Tuple, Union

import questionary
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.output import ColorDepth
from rich.console import Console, RenderableType
from rich.control import Control
from rich.text import Text

from ..downloader.downloader import DownloadProgress, ProgressCallback
from .keys import discard_pending_keys, key_mode, read_key
from .views import BAD, BRASS, MUTED, DownloadView, MessageView, View, WaitView, frame

# An option by its position, an extra key of the view, or None for "back".
Choice = Union[int, str, None]
Validator = Callable[[str], Union[bool, str]]


class InteractiveIO(Protocol):
    """What the flow needs from a terminal."""

    def open(self, dry_run: bool) -> None:
        """Begin the session."""

    def close(self, farewell: Sequence[str]) -> None:
        """End the session and leave a few lines behind."""

    def pick(self, view: View, start: int = 0) -> Choice:
        """Let the operator choose from a view."""

    def ask(
        self, title: str, context: str, label: str, default: str = "", example: str = "",
        validate: Optional[Validator] = None
    ) -> Optional[str]:
        """Ask for a line of text under a line of context. None means cancelled."""

    def wait(self, title: str, message: str) -> ContextManager[None]:
        """Show that something is going on."""

    def download(self, title: str, heading: str) -> ContextManager[ProgressCallback]:
        """Show a download and hand out the callback that feeds it."""

    def announce(self, message: MessageView) -> None:
        """Say how something ended, before the operator chooses what is next."""


def supports_tui() -> bool:
    """Whether both ends are a terminal that can move its cursor and show the symbols."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    term = os.environ.get("TERM", "")
    if term == "dumb" or (not term and os.name != "nt"):
        return False
    return (sys.stdout.encoding or "").lower().replace("-", "") == "utf8"


def create_io(plain: bool = False) -> InteractiveIO:
    """
    Choose how to talk to this terminal.

    Args:
        plain: If True, use plain lines even on a capable terminal

    Returns:
        The full-screen interface where it works, the plain one elsewhere
    """
    return TuiIO() if supports_tui() and not plain else PlainIO()


class PlainIO:
    """Numbered menus and one answer per line. Its own words are ASCII."""

    def open(self, dry_run: bool) -> None:
        self._print("Lyra manual downloads")
        if dry_run:
            self._print("DRY RUN: nothing will be downloaded, tagged or recorded.")

    def close(self, farewell: Sequence[str]) -> None:
        for line in farewell or ["Goodbye."]:
            self._print(line)

    def pick(self, view: View, start: int = 0) -> Choice:
        choices = view.choices()
        self._print("", *view.intro())
        for number, choice in enumerate(choices, start=1):
            self._print(f"  {number}. {choice}")
        for key, meaning in view.keys.items():
            self._print(f"  {key}. {meaning}")
        while True:
            answer = input(f"Choose 1-{len(choices)}, or q to {_verb(view.back)}: ").strip().lower()
            if answer in ("q", "exit"):
                return None
            if answer in view.keys:
                return answer
            if answer.isdecimal() and 1 <= int(answer) <= len(choices):
                return int(answer) - 1
            self._print("That is not one of the options.")

    def ask(
        self, title: str, context: str, label: str, default: str = "", example: str = "",
        validate: Optional[Validator] = None
    ) -> Optional[str]:
        self._print("", context)
        # An empty answer keeps what is there, so clearing needs a sign of its own.
        hint = f" [{default}, - to clear]" if default else (f" ({example})" if example else "")
        while True:
            answer = input(f"{label}{hint}: ").strip()
            if not answer:
                return default or None
            if answer == "-" and default:
                answer = ""
            verdict = validate(answer) if validate else True
            if verdict is True:
                return answer
            self._print(str(verdict))

    @contextmanager
    def wait(self, title: str, message: str) -> Iterator[None]:
        self._print(f"{message}...")
        yield

    @contextmanager
    def download(self, title: str, heading: str) -> Iterator[ProgressCallback]:
        self._print("", heading)
        view = DownloadView(heading)
        labels = dict(DownloadView.STAGES)

        def report(progress: DownloadProgress) -> None:
            if view.update(progress):
                self._print(f"  {labels[progress.stage]}...")

        yield report

    def announce(self, message: MessageView) -> None:
        self._print("", *message.announcement())

    @staticmethod
    def _print(*lines: str) -> None:
        """Print lines, replacing what the output cannot encode instead of failing."""
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        for line in lines:
            print(line.encode(encoding, "replace").decode(encoding), flush=True)


def _verb(back: str) -> str:
    return "go back" if back == "back" else back


class TuiIO:
    """Full screens on the alternate screen, so the scrollback stays as it was."""

    FRAMES_PER_SECOND = 10

    def __init__(self, console: Optional[Console] = None) -> None:
        self.console = console or Console(highlight=False)
        self.dry_run = False
        self._muted_handlers: List[logging.Handler] = []

    def open(self, dry_run: bool) -> None:
        self.dry_run = dry_run
        # A log line in the middle of a screen tears it. The log file keeps them.
        log = logging.getLogger("lyra")
        self._muted_handlers = [h for h in log.handlers if type(h) is logging.StreamHandler]
        for handler in self._muted_handlers:
            log.removeHandler(handler)
        self.console.set_alt_screen(True)
        self.console.show_cursor(False)

    def close(self, farewell: Sequence[str]) -> None:
        self.console.show_cursor(True)
        self.console.set_alt_screen(False)
        for handler in self._muted_handlers:
            logging.getLogger("lyra").addHandler(handler)
        self._muted_handlers = []
        for line in farewell:
            self.console.print(line, markup=False, emoji=False)

    def _paint(self, title: str, body: RenderableType, hints: Sequence[Tuple[str, str]]) -> None:
        self.console.control(Control.home())
        self.console.print(frame(title, body, hints, self.console.width, self.dry_run), end="")

    def _body_size(self) -> Tuple[int, int]:
        width, height = self.console.size
        return width, max(height - 5, 1)

    def pick(self, view: View, start: int = 0) -> Choice:
        total = len(view.choices())
        selected = start
        hints = [("↑↓", "move"), ("enter", "select"), *view.keys.items(), ("esc", view.back)]
        with key_mode():
            discard_pending_keys()
            painted: Any = None
            while True:
                state = (selected, self.console.size)
                if state != painted:  # also after the window changed its size
                    self._paint(view.title, view.body(selected, *self._body_size()), hints)
                    painted = state
                key = read_key(timeout=0.25)
                if key in ("down", "right", "j", "l"):
                    selected = (selected + 1) % total
                elif key in ("up", "left", "k", "h"):
                    selected = (selected - 1) % total
                elif key in ("home", "pageup"):
                    selected = 0
                elif key in ("end", "pagedown"):
                    selected = total - 1
                elif key == "enter":
                    return selected
                elif key in ("esc", "q"):
                    return None
                elif key and key in view.keys:
                    return key
                elif key and key in "123456789" and int(key) <= total:
                    selected = int(key) - 1

    def ask(
        self, title: str, context: str, label: str, default: str = "", example: str = "",
        validate: Optional[Validator] = None
    ) -> Optional[str]:
        self._paint(title, Text(f"  {context}", style=MUTED, no_wrap=True, overflow="ellipsis"), [])
        self.console.control(Control.move_to(0, 5))

        bindings = KeyBindings()

        @bindings.add("escape", eager=True)
        def _(event: Any) -> None:
            event.app.exit(result=None)

        style = questionary.Style([
            ("qmark", BRASS),
            ("question", "bold"),
            ("answer", "fg:default nobold"),
            ("placeholder", MUTED),
            ("bottom-toolbar", f"noreverse {MUTED}"),
            ("validation-toolbar", f"noreverse bg:default {BAD}"),
        ])

        def check(value: str) -> Union[bool, str]:
            verdict = validate(value) if validate else True
            return verdict if verdict is True else f"  {verdict}"  # in line with the hints

        question = questionary.text(
            label,
            default=default,
            validate=check,
            qmark="  ›",
            style=style,
            key_bindings=bindings,
            placeholder=[("class:placeholder", example)],
            color_depth=ColorDepth.TRUE_COLOR if self.console.color_system == "truecolor" else None,
            bottom_toolbar=[("bold", "  enter"), ("", " confirm    "), ("bold", "esc"), ("", " back")],
        )
        try:
            answer = question.unsafe_ask()
        finally:
            self.console.show_cursor(False)
        return None if answer is None else answer.strip()

    def wait(self, title: str, message: str) -> ContextManager[None]:
        view = WaitView(message)
        return self._animate(title, lambda: view.body(self.console.width))

    @contextmanager
    def download(self, title: str, heading: str) -> Iterator[ProgressCallback]:
        view = DownloadView(heading)

        def report(progress: DownloadProgress) -> None:
            view.update(progress)

        with self._animate(title, lambda: view.body(self.console.width)):
            yield report

    @contextmanager
    def _animate(self, title: str, draw: Callable[[], RenderableType]) -> Iterator[None]:
        """Repaint from a thread while the caller does the work."""
        done = threading.Event()
        hints = [("ctrl+c", "cancel")]

        def paint() -> None:
            while True:
                self._paint(title, draw(), hints)
                if done.wait(1 / self.FRAMES_PER_SECOND):
                    return

        painter = threading.Thread(target=paint, daemon=True)
        with key_mode():  # keys pressed meanwhile must not be echoed into the frame
            painter.start()
            try:
                yield
            finally:
                done.set()
                painter.join()

    def announce(self, message: MessageView) -> None:
        """Nothing: the message is part of the screen that offers the next step."""
