"""Human-facing output: formatting, tables and desktop notifications."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime

UNITS = ("B", "KB", "MB", "GB", "TB")


def human_bytes(value: int | None) -> str:
    if value is None:
        return "-"
    size = float(value)
    for unit in UNITS:
        if size < 1024 or unit == UNITS[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def human_count(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def human_age(stamp: str | None) -> str:
    """'2026-12-27 21:14 (2 days ago)' - the age is what people actually read."""
    if not stamp:
        return "never"
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    delta = datetime.now(when.tzinfo) - when
    days = delta.days
    if days > 1:
        age = f"{days} days ago"
    elif days == 1:
        age = "yesterday"
    elif delta.seconds >= 7200:
        age = f"{delta.seconds // 3600} hours ago"
    elif delta.seconds >= 120:
        age = f"{delta.seconds // 60} minutes ago"
    else:
        age = "just now"
    return f"{when:%Y-%m-%d %H:%M} ({age})"


def table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    materialised = [list(map(str, row)) for row in rows]
    widths = [len(h) for h in headers]
    for row in materialised:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    for row in materialised:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


class Reporter:
    """Where output goes. Quiet mode is for scripts; progress needs a terminal."""

    def __init__(self, *, quiet: bool = False, notify: bool = True) -> None:
        self.quiet = quiet
        self.notify_enabled = notify
        self._progress_active = False

    def say(self, text: str = "") -> None:
        if not self.quiet:
            self._clear_progress()
            print(text)

    def warn(self, text: str) -> None:
        self._clear_progress()
        print(f"warning: {text}", file=sys.stderr)

    def error(self, text: str) -> None:
        self._clear_progress()
        print(f"error: {text}", file=sys.stderr)

    def progress(self, text: str) -> None:
        """One rewritable line. Silent when output is not a terminal."""
        if self.quiet or not sys.stdout.isatty():
            return
        width = shutil.get_terminal_size((80, 24)).columns - 1
        print("\r" + text[:width].ljust(width), end="", flush=True)
        self._progress_active = True

    def _clear_progress(self) -> None:
        if self._progress_active:
            width = shutil.get_terminal_size((80, 24)).columns - 1
            print("\r" + " " * width + "\r", end="", flush=True)
            self._progress_active = False

    def done_progress(self) -> None:
        self._clear_progress()

    def notify(self, title: str, body: str, *, urgency: str = "normal") -> None:
        """Desktop notification. Never fails a run: it is a courtesy, not a result."""
        if not self.notify_enabled:
            return
        try:
            subprocess.run(
                ["notify-send", "--app-name=kopirka", f"--urgency={urgency}", title, body],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
