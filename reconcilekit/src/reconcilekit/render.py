"""Default terminal renderer for reconcile runs: a status symbol per line above
a live progress bar, silenced when stdout isn't a terminal.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from rich.console import Console
from rich.progress import MofNCompleteColumn, Progress, ProgressColumn, Task
from rich.text import Text

from .status import Status

console = Console()

_STATUS_DISPLAY: dict[Status, tuple[str, str]] = {
    Status.OK: ("✓", "green"),
    Status.UNCHANGED: ("•", "green"),
    Status.LIMITED: ("○", "yellow"),
    Status.LIMITED_UNCHANGED: ("•", "yellow"),
    Status.FAILED: ("✗", "red"),
}


DESCRIPTION_SHARE = 3
MIN_DESCRIPTION_WIDTH = 20


class _FixedWidthDescription(ProgressColumn):
    """Task description clipped or padded to a share of the console width,
    re-read on every render so the bar stays put across labels and resizes.
    """

    def __init__(self, console: Console) -> None:
        super().__init__()
        self._console = console

    def render(self, task: Task) -> Text:
        width = max(MIN_DESCRIPTION_WIDTH, self._console.width // DESCRIPTION_SHARE)
        text = Text.from_markup(task.description, style="progress.description")
        text.truncate(width, overflow="ellipsis", pad=True)
        return text


def fixed_width_columns(console: Console = console) -> list[ProgressColumn]:
    """Default progress columns with a fixed-width description."""
    return [
        _FixedWidthDescription(console),
        *Progress.get_default_columns()[1:],
        MofNCompleteColumn(),
    ]


def progress_bar(
    *columns: str | ProgressColumn, console: Console = console, **kwargs: Any
) -> Progress:
    """A Progress bound to `console` (module-level `console` by default),
    silenced when its console isn't a terminal -- e.g. `cmd > file` or piping
    into another command -- so its status text (which Progress still renders as
    plain lines even without a tty) doesn't end up mixed into redirected output.
    """
    return Progress(
        *columns, console=console, disable=not console.is_terminal, **kwargs
    )


def progress_description(active: Collection[str], *, max_names: int = 3) -> str:
    """Progress-bar label naming the targets currently being worked on: the
    first `max_names` sorted names plus a "+N more" overflow count, or a plain
    idle label when nothing is in flight.
    """
    if not active:
        return "Processing…"
    names = sorted(active)
    shown = ", ".join(names[:max_names])
    extra = len(names) - max_names
    return f"Processing {shown}" + (f" +{extra} more" if extra > 0 else "")


def result_line(name: str, detail: str, status: Status) -> str:
    """Formats one target's result line: name padded for alignment, an
    "unchanged: " prefix for the two quiet statuses so a suppressed line
    still reads correctly if a caller prints it anyway (e.g. --verbose),
    then the worker's own detail text.
    """
    prefix = (
        "unchanged: " if status in (Status.UNCHANGED, Status.LIMITED_UNCHANGED) else ""
    )
    return f"{name:<30} {prefix}{detail}"


def print_status(status: Status, line: str) -> None:
    """Prints one result line through the shared `console`, color-coded and
    symbol-prefixed by `status`.

    Always goes through the single module-level `console` -- the same one
    `run_parallel` passes to `Progress(console=...)` -- rather than a
    Console of the caller's own: a second Console writing to a separate
    stream isn't coordinated by rich's Live redraw bookkeeping and can
    visually corrupt output on a real terminal.

    `markup=False`: `line` can contain target/error text with a literal "["
    (dict reprs, error messages) that would otherwise be parsed as rich
    markup. `highlight=False`: rich's default ReprHighlighter recolors
    numbers, paths, etc. within the line (e.g. a target named "foo-410"),
    fighting with the single status color wanted for the whole line.
    """
    symbol, color = _STATUS_DISPLAY[status]
    console.print(f"{symbol} {line}", style=color, markup=False, highlight=False)
