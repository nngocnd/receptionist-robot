"""Console keyboard input that can be cancelled (identify() has a timeout, and IDLE stops waiting
for the key press when the wake word fires). input() and getpass() block a thread that cannot be
stopped, and the next prompt would then lose its first keys to it. Here the keys are polled from
the event loop instead: msvcrt on Windows, a cbreak tty + select elsewhere.
"""

import asyncio
import sys

POLL_S = 0.02
ENTER, BACKSPACE, ESCAPE, CTRL_C = "\r", "\x08", "\x1b", "\x03"

if sys.platform == "win32":
    import msvcrt

    class _Keys:
        def __enter__(self):
            while msvcrt.kbhit():  # drop keys typed before the prompt
                msvcrt.getwch()
            return self

        def __exit__(self, *exc) -> None:
            pass

        def get(self) -> str | None:
            if not msvcrt.kbhit():
                return None
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):  # arrows, F keys: two codes, ignore both
                msvcrt.getwch()
                return None
            return ch

else:
    import select
    import termios
    import tty

    class _Keys:
        def __enter__(self):
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)  # no echo, no line buffering
            termios.tcflush(self._fd, termios.TCIFLUSH)
            return self

        def __exit__(self, *exc) -> None:
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)

        def get(self) -> str | None:
            if not select.select([sys.stdin], [], [], 0)[0]:
                return None
            ch = sys.stdin.read(1)
            return {"\n": ENTER, "\x7f": BACKSPACE}.get(ch, ch)


async def read_line(prompt: str, allowed: str | None = None, max_len: int = 64, mask: str = "*") -> str:
    """Read one line, echoing `mask` per key. Escape (or Enter on an empty line) returns "".
    Keys outside `allowed` are ignored. Cancel the task to stop reading."""
    print(prompt, end="", flush=True)
    text = ""
    try:
        with _Keys() as keys:
            while True:
                ch = keys.get()
                if ch is None:
                    await asyncio.sleep(POLL_S)
                elif ch == CTRL_C:
                    raise KeyboardInterrupt
                elif ch == ENTER:
                    return text
                elif ch == ESCAPE:
                    return ""
                elif ch == BACKSPACE:
                    if text:
                        text = text[:-1]
                        print("\b \b", end="", flush=True)
                elif len(text) < max_len and ch.isprintable() and (allowed is None or ch in allowed):
                    text += ch
                    print(mask, end="", flush=True)
    finally:
        print(flush=True)


async def wait_for_enter(prompt: str) -> None:
    print(prompt, end="", flush=True)
    try:
        with _Keys() as keys:
            while True:
                ch = keys.get()
                if ch == CTRL_C:
                    raise KeyboardInterrupt
                if ch == ENTER:
                    return
                await asyncio.sleep(POLL_S)
    finally:
        print(flush=True)
