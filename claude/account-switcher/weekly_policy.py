"""Claude's weekly reset rule uses the overall weekly window returned by the usage API."""

from switchcore.policy import Decision, PriorityPolicy


class EarliestResetPolicy(PriorityPolicy):
    # One measured five-hour allowance is about eight points of the weekly-only plan.
    reserve_points = 8

    def choose(self, order, active, readings, now, *, pinned=False):
        if pinned:
            return super().choose(order, active, readings, now)

        weekly = {}
        for account in order:
            usage = readings.get(account)
            if usage is None or not self.verified(usage, now):
                return Decision(None, 'weekly_unverified')
            window = next((w for w in usage.windows if w.name == 'seven_day'), None)
            if window is None or window.resets_at is None or window.resets_at <= now:
                return Decision(None, 'weekly_unverified')
            weekly[account] = window

        first, second = sorted(order, key=lambda account: round(weekly[account].resets_at))
        if (weekly[first].percent >= self.threshold - self.reserve_points
                and all(w.name != 'five_hour' for w in readings[first].windows)
                and any(w.name == 'five_hour' for w in readings[second].windows)):
            first, second = second, first
        return super().choose((first, second), active, readings, now)
