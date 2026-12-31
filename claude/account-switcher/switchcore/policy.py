"""Which account a switcher uses and when it looks at usage again; no credentials or I/O."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from .quota import Usage


# Readers trust a switcher's status file for 10 minutes (the workspace dashboard's usage.py
# SWITCHER_FRESH_SECONDS; past that it queries usage itself) and a restart helper waits 900 seconds
# for a switch (refresh.py SWITCH_TIMEOUT_SECONDS), so no lookup interval may be longer.
LONGEST_POLL_SECONDS = 540
# (headroom below the threshold in percentage points, seconds until the next usage lookup).
POLL_TIERS = ((30, LONGEST_POLL_SECONDS), (15, 300), (5, 120))


@dataclass(frozen=True)
class Decision:
    target: str | None
    reason: str


class SwitchPolicy(Protocol):
    """A rule a switcher asks. A local setting picks one by name from POLICIES below, and the
    switcher builds it as cls(threshold, shortest_poll)."""

    def choose(self, order: Sequence[str], active: str | None, readings: Mapping[str, Usage],
               now: float) -> Decision:
        """The account to use now. order lists the account names with the preferred one first;
        readings holds the accounts read in this cycle."""

    def available(self, usage: Usage, now: float) -> bool:
        """Whether an account with this reading may be switched to; asked again right before."""

    def poll_seconds(self, usage: Usage | None) -> float:
        """Seconds until the next usage lookup, from the active account's last reading."""

    def settled(self, order: Sequence[str], active: str | None, readings: Mapping[str, Usage],
                now: float) -> bool:
        """Whether no usage lookup before a window resets can change choose(); switchers then wait
        LONGEST_POLL_SECONDS and wake for each reset separately. readings may hold older readings of
        accounts other than the active one: a window only gains usage until it resets."""


def poll_interval(policy: SwitchPolicy, usage: Usage | None) -> float:
    """Seconds until the next usage lookup under any rule, never past LONGEST_POLL_SECONDS."""
    return min(policy.poll_seconds(usage), LONGEST_POLL_SECONDS)


class PriorityPolicy:
    """The first account a fresh reading shows below the threshold on every binding window.

    Without a verified reading of the first account the active account stays: the Claude usage
    endpoint answers HTTP 429 to about half the lookups, and reading that as a reached limit
    switched accounts every minute or two (36 switches, 2026-11-13 16:47~17:38).
    """

    max_age = 90  # seconds a reading stays verified

    def __init__(self, threshold, shortest_poll):
        self.threshold, self.shortest_poll = threshold, shortest_poll

    def choose(self, order, active, readings, now):
        primary, *fallbacks = order
        reading = readings.get(primary)
        known_block = (reading is not None and self.recent(reading, now)
                       and self.reached(reading, now, self.threshold))
        if reading is None or (not self.verified(reading, now) and not known_block):
            return Decision(active, 'primary_unverified')
        if self.available(reading, now):
            return Decision(primary, 'primary_available')
        for fallback in fallbacks:
            reading = readings.get(fallback)
            if reading is not None and self.available(reading, now):
                return Decision(fallback, 'fallback_available')
        # Every account is past the threshold, which keeps the active one to avoid ping-pong; but an
        # active account at 100% or locked answers nothing while another may still have a few percent.
        reading = readings.get(active)
        if reading is not None and self.recent(reading, now) and self.reached(reading, now, 100):
            for name in order:
                if name != active and readings.get(name) is not None and self.below(readings[name], now, 100):
                    return Decision(name, 'active_blocked')
        return Decision(None, 'no_verified_capacity')

    def settled(self, order, active, readings, now):
        reading = readings.get(active)
        return (reading is not None and self.verified(reading, now) and not self.available(reading, now)
                and all(name == active or (readings.get(name) is not None
                                           and self.reached(readings[name], now, self.takeover_limit()))
                        for name in order))

    def takeover_limit(self):
        """The usage percent at which an account other than the active one is no candidate at all:
        below 100% choose() still moves an active account at 100% or locked to it (active_blocked)."""
        return 100

    def available(self, usage, now):
        return self.below(usage, now, self.threshold)

    def below(self, usage, now, limit):
        """A verified reading under `limit` percent on every binding window, none locked or past its reset."""
        return self.verified(usage, now) and all(
            not self.window_reached(w, limit) and (w.resets_at is None or w.resets_at > now)
            for w in usage.binding_windows)

    def reached(self, usage, now, limit):
        """A binding window not yet reset is locked or at `limit` percent."""
        return any(self.window_reached(w, limit) and (w.resets_at is None or w.resets_at > now)
                   for w in usage.binding_windows)

    def window_reached(self, window, limit):
        return window.blocked or (window.percent is not None and window.percent >= limit)

    def recent(self, usage, now):
        return 0 <= now - usage.checked_at <= self.max_age

    def poll_seconds(self, usage):
        return _tiered_poll_seconds(usage, self.threshold, self.shortest_poll)

    def verified(self, usage, now):
        """A reading from the last max_age seconds that reports every binding window's percentage."""
        windows = usage.binding_windows
        return bool(windows) and self.recent(usage, now) and all(w.percent is not None for w in windows)


class StrictPriorityPolicy(PriorityPolicy):
    """The first account in order below the threshold, read in the same cycle.

    A failed lookup of an earlier account decides nothing, so the current login stays; with every
    account at the threshold the active account stays, and the preferred one without an active
    account (the Codex switcher's rule, codex README 「전환과 초기화」).
    """

    def choose(self, order, active, readings, now):
        for name in order:
            reading = readings.get(name)
            if (reading is None or not self.verified(reading, now)
                    or any(w.resets_at is not None and w.resets_at <= now for w in reading.binding_windows)):
                return Decision(None, 'unverified')
            if self.available(reading, now):
                return Decision(name, 'available')
        return Decision(active or order[0], 'all_at_threshold')

    def takeover_limit(self):
        return self.threshold



def _tiered_poll_seconds(usage, threshold, shortest):
    """Look up usage less often the further the highest binding window is from the threshold."""
    windows = usage.binding_windows if usage is not None else ()
    percents = [w.percent for w in windows if w.percent is not None]
    if not percents:
        return shortest
    headroom = threshold - max(percents)
    return next((max(seconds, shortest) for floor, seconds in POLL_TIERS if headroom >= floor), shortest)


POLICIES = {'priority': PriorityPolicy, 'strict-priority': StrictPriorityPolicy}
