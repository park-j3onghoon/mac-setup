"""Claude's weekly reset rule uses the overall weekly window returned by the usage API."""

import math

from switchcore.policy import Decision, PriorityPolicy


class PinnedAccountPolicy(PriorityPolicy):
    """Keep the chosen login. Claude itself enforces its subscription limits."""

    def choose(self, order, active, readings, now):
        pinned = order[0]
        reading = readings.get(pinned)
        if reading is not None and self.available(reading, now):
            return Decision(pinned, 'account_pinned')
        return Decision(None, 'pinned_account_unverified')

    def available(self, usage, now):
        return self.verified(usage, now)


class EarliestResetPolicy(PriorityPolicy):
    def choose(self, order, active, readings, now):
        # The order may come from an account's earlier reading: its weekly reset moves once a week, and
        # PriorityPolicy.choose below still needs a verified reading of the account it picks.
        current = readings.get(active) if active in order else None
        if current and self.recent(current, now) and self.reached(current, now, 100):
            order = [name for name in order if name in readings and self.recent(readings[name], now)]
        if len(order) == 1:
            return super().choose(order, active, readings, now)
        weekly = {}
        for account in order:
            usage = readings.get(account)
            window = next((w for w in usage.windows if w.name == 'seven_day'), None) if usage else None
            if window is None or window.percent is None:
                return Decision(None, 'weekly_unverified')
            week_not_started = window.percent == 0 and window.resets_at is None
            resets_at = math.inf if week_not_started else window.resets_at
            if resets_at is None or resets_at <= now:
                return Decision(None, 'weekly_unverified')
            weekly[account] = resets_at if week_not_started else round(resets_at)

        earliest_first = sorted(order, key=weekly.get)
        return super().choose(earliest_first, active, readings, now)

    def window_reached(self, window, limit):
        if self.threshold == 100:
            return window.blocked
        return super().window_reached(window, limit)
