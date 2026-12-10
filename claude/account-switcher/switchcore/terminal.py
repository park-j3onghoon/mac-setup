"""The terminal a Claude session runs in, as the restart helper finds, reads and types into it."""

# typing.TYPE_CHECKING without importing typing, which the turn-end hook would load only for this
# interface (about 1 ms at every turn end).
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Protocol


class TerminalUnavailable(OSError):
    """The terminal could not read the pane or refused to type into it now, typing nothing; a later
    try may work."""


if TYPE_CHECKING:
    class Terminal(Protocol):
        """A terminal a local setting picks by name from TERMINALS in switchcore/choices.py; the restart
        helper builds it as cls()."""

        def pane_in(self, environment: Mapping[str, str]) -> str | None:
            """The pane a process with this environment runs in; None outside this terminal."""

        def read_screen(self, pane: str, lines: int) -> str:
            """The pane's last lines; TerminalUnavailable when it cannot be read now."""

        def submit(self, pane: str, text: str) -> None:
            """Type text and Enter in one request, so nothing the user types can fall between them.
            TerminalUnavailable when the terminal refused the request; another OSError when it does not
            confirm the submit: the text may have been typed. Only code constants go in; never text from
            settings or transcripts, since a Claude Code prompt runs a line that starts with ! as a shell
            command."""

        def press_enter(self, pane: str) -> None:
            """Press Enter alone: to take the choice a Claude Code question has selected, or to send a slash
            command typed before once the input box shows it. TerminalUnavailable when the terminal refused
            the key; another OSError when it may have taken it unconfirmed."""

        def press_key(self, pane: str, key: str) -> None:
            """Press one named key ('down', 'up', 'enter') as a key event: in Claude Code 2.1.341's account question
            cmux's down and up moved the focus a line each and were not read as Esc (2026-12-10, by hand).
            TerminalUnavailable when the terminal refused the key; another OSError when it may have taken it
            unconfirmed."""

        def type_keys(self, pane: str, keys: str) -> bool:
            """Send keys as typed, control characters included and without bracketed paste, in one
            request: a shell's line editor reads them, and Claude Code's input box takes a slash command
            or backspaces without Enter. True when the terminal holds them until the pane's program starts,
            to send them then in order with keys sent after them; False when they went to it now.
            TerminalUnavailable when the terminal refused them; another OSError when it may have taken them
            unconfirmed. Only code constants and a session's own quoted command line go in."""
