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

        earliest_first = sorted(order, key=lambda account: round(weekly[account].resets_at))
        return super().choose(earliest_first, active, readings, now)
