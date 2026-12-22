"""
Keyboard input, one key at a time.

The only module that touches ``termios``, ``tty`` or ``msvcrt``.
"""

import os
import sys
import time
from contextlib import contextmanager
from typing import Iterator, Optional

# How long the rest of an arrow key may take after its ESC byte. A lone ESC is
# reported after this delay, so it can never block.
ESCAPE_DELAY_S = 0.05

_WINDOWS_KEYS = {
    "H": "up", "P": "down", "K": "left", "M": "right",
    "G": "home", "O": "end", "I": "pageup", "Q": "pagedown",
}
_ESCAPE_KEYS = {
    "A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end",
    "1~": "home", "4~": "end", "5~": "pageup", "6~": "pagedown",
}


def _name(char: str) -> str:
    """Name a single character; a printable one is its own name."""
    if char == "\x03":
        raise KeyboardInterrupt
    if char in ("\r", "\n"):
        return "enter"
    if char == "\x1b":
        return "esc"
    return char if char.isprintable() else ""


if sys.platform == "win32":
    import msvcrt

    @contextmanager
    def key_mode() -> Iterator[None]:
        """Nothing to prepare: ``getwch`` neither echoes nor waits for Enter."""
        yield

    def discard_pending_keys() -> None:
        """Forget what was typed while nothing was listening."""
        while msvcrt.kbhit():
            msvcrt.getwch()

    def read_key(timeout: float) -> Optional[str]:
        """
        Read one key.

        Args:
            timeout: Seconds to wait

        Returns:
            "up", "enter", "esc" and so on, or the character itself. "" for a
            key without a meaning here, None when nothing was pressed.
        """
        deadline = time.monotonic() + timeout
        while not msvcrt.kbhit():
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)
        char = msvcrt.getwch()
        if char in ("\x00", "\xe0"):
            # A special key arrives as this prefix and one more character.
            return _WINDOWS_KEYS.get(msvcrt.getwch(), "")
        return _name(char)

else:
    import select

    @contextmanager
    def key_mode() -> Iterator[None]:
        """Deliver keys at once and without echo. Ctrl-C stays an interrupt."""
        import termios
        import tty

        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, before)

    def discard_pending_keys() -> None:
        """Forget what was typed while nothing was listening."""
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)

    def _read_byte(timeout: float) -> Optional[bytes]:
        fd = sys.stdin.fileno()
        if not select.select([fd], [], [], timeout)[0]:
            return None
        data = os.read(fd, 1)
        if not data:
            raise EOFError
        return data

    def read_key(timeout: float) -> Optional[str]:
        """
        Read one key.

        Args:
            timeout: Seconds to wait

        Returns:
            "up", "enter", "esc" and so on, or the character itself. "" for a
            key without a meaning here, None when nothing was pressed.
        """
        first = _read_byte(timeout)
        if first is None:
            return None
        if first != b"\x1b":
            return _name(first.decode("ascii", "ignore"))
        if _read_byte(ESCAPE_DELAY_S) not in (b"[", b"O"):
            return "esc"
        sequence = ""
        while len(sequence) < 8:
            byte = _read_byte(ESCAPE_DELAY_S)
            if byte is None:
                break
            sequence += byte.decode("ascii", "ignore")
            if "@" <= sequence[-1:] <= "~":
                break
        return _ESCAPE_KEYS.get(sequence, "")
