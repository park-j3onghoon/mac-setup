"""Read Codex plan limits as switchcore usage and select a saved profile from them."""

import math
import time

from base import UsageUnavailable
from switchcore.policy import POLICIES
from switchcore.quota import Usage, Window
from switchcore.subscriptions import subscribed


DEFAULT_THRESHOLD = 90
SHORTEST_POLL = 60
DEFAULT_POLICY_NAME = "strict-priority"
DEFAULT_POLICY = POLICIES[DEFAULT_POLICY_NAME](DEFAULT_THRESHOLD, SHORTEST_POLL)


def limit_buckets(result):
    """(limit id, bucket) for the Codex plan bucket first and then every other bucket the account reports."""
    by_id = result.get("rateLimitsByLimitId") or {}
    if not isinstance(by_id, dict):
        raise UsageUnavailable("The usage response has an invalid limit map")
    limits = by_id.get("codex") or result.get("rateLimits") or {}
    buckets = [("codex", limits), *((limit_id, bucket) for limit_id, bucket in by_id.items() if limit_id != "codex")]
    if not all(isinstance(bucket, dict) for _, bucket in buckets):
        raise UsageUnavailable("The usage response has invalid limits")
    if limits.get('limitId') not in (None, 'codex'):
        raise UsageUnavailable("No Codex plan limits were reported")
    return buckets


def limit_windows(bucket):
    """A bucket's windows by name; a member spending limit is the window 'individual' with
    usedPercent = 100 − remainingPercent (SpendControlLimitSnapshot in the 0.172.0 schema)."""
    windows = {key: bucket[key] for key in ("primary", "secondary") if bucket.get(key) is not None}
    individual = bucket.get("individualLimit")
    if individual is not None:
        individual = individual if isinstance(individual, dict) else {}
        remaining = individual.get("remainingPercent")
        used = 100 - remaining if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) else None
        windows["individual"] = {"usedPercent": used, "resetsAt": individual.get("resetsAt")}
    return windows


def utilization(result):
    """The highest used percentage over every window of every limit bucket; 100 while ordinary usage
    is not allowed or any bucket reached its limit."""
    if result.get("ordinaryUsageAllowed") is False:
        return 100.0
    values = []
    for limit_id, bucket in limit_buckets(result):
        if bucket.get("spendControlReached") or bucket.get("rateLimitReachedType"):
            return 100.0
        for window in limit_windows(bucket).values():
            if not isinstance(window, dict):
                raise UsageUnavailable("The usage window is invalid")
            value = window.get("usedPercent")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise UsageUnavailable("Usage percentage is missing or invalid")
            if not math.isfinite(value) or not 0 <= value <= 100:
                raise UsageUnavailable("Usage percentage is outside 0–100")
            values.append(float(value))
        if limit_id == "codex" and not values:
            raise UsageUnavailable("No included plan usage window was reported")
    return max(values)


def to_usage(used_percent, checked_at):
    """One window holding a profile's used percentage, which state.record keeps at 100 while the
    workspace blocks ordinary usage or reached spend control."""
    return Usage(checked_at, (Window("codex", used_percent, None),))


def account_usage(account):
    """The usage a saved state.snapshot holds, or None without one."""
    return to_usage(account["used_percent"], account["observed_at"]) if account else None


def is_available(account, policy, now):
    """Whether a profile with this state.snapshot may be switched to under the rule."""
    return policy.available(account_usage(account), now)


def percent_available(used_percent, policy, now):
    """Whether the rule would let a profile at this used percentage be switched to, however old the reading."""
    return policy.available(to_usage(used_percent, now), now)


def subscribed_profiles():
    enabled = subscribed()
    return tuple(name for name in ("company", "personal") if f"codex.{name}" in enabled)


def choose(usages, preferred="company", policy=DEFAULT_POLICY, *, unusable=()):
    """The profile to use from fresh used percentages; UsageUnavailable when the rule decides none.

    A profile in unusable has a saved login that cannot be used until someone signs in again, so
    the rule passes over it like a profile at its limit and never picks it."""
    order = sorted(subscribed_profiles(), key=lambda name: name != preferred)
    if not order:
        raise UsageUnavailable("No subscribed Codex profiles")
    if preferred not in ("company", "personal"):
        raise UsageUnavailable("Unknown preferred account")
    now = time.time()
    readings = {name: to_usage(used, now) for name, used in usages.items()}
    readings.update({name: to_usage(100.0, now) for name in unusable})
    target = policy.choose(order, None, readings, now).target
    if target in unusable:
        raise UsageUnavailable(f"Sign in to the {target} profile again; no other profile has plan capacity")
    if target is None:
        missing = next((name for name in order if name not in readings), None)
        raise UsageUnavailable(f"Cannot verify {missing} plan usage" if missing else
                               "No profile has plan capacity")
    return target
