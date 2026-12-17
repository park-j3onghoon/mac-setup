"""Claude's weekly reset rule uses the overall weekly window returned by the usage API."""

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
    # One measured five-hour allowance is about eight points of the weekly-only plan.
    reserve_points = 8

    def choose(self, order, active, readings, now):
        # The order may come from an account's earlier reading: its weekly reset moves once a week, and
        # PriorityPolicy.choose below still needs a verified reading of the account it picks.
        if len(order) == 1:
            return super().choose(order, active, readings, now)
        weekly = {}
        for account in order:
            usage = readings.get(account)
            window = next((w for w in usage.windows if w.name == 'seven_day'), None) if usage else None
            if (window is None or window.percent is None or window.resets_at is None
                    or window.resets_at <= now):
                return Decision(None, 'weekly_unverified')
            weekly[account] = window

        first, second = sorted(order, key=lambda account: round(weekly[account].resets_at))
        if (weekly[first].percent >= self.threshold - self.reserve_points
                and all(w.name != 'five_hour' for w in readings[first].windows)
                and any(w.name == 'five_hour' for w in readings[second].windows)):
            first, second = second, first
        return super().choose((first, second), active, readings, now)
