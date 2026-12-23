"""Both sides of a rate, taken from the same recaps.

A rate is answers out of consumers sampled. A recap that recorded one without
the other can't be on either side: its answers would have no people behind
them, or its people no answer. A recorded 0 is an answer.

Every sums dict here holds three figures per answer: ``willing`` (all that was
recorded), ``willing_in_base`` and ``willing_base`` (the two sides of the rate).
"""

from collections.abc import Mapping

from django.db.models import Q, Sum

from utils.graphql.validation import clamp_percentage


def rate_sums(**answers: str) -> dict[str, Sum]:
    """The three aggregates over ``ConsumerEngagements`` per ``name=column``."""
    sums = {}
    for name, column in answers.items():
        both = Q(**{f"{column}__isnull": False}, total_consumer__isnull=False)
        sums[name] = Sum(column, default=0)
        sums[f"{name}_in_base"] = Sum(column, filter=both, default=0)
        sums[f"{name}_base"] = Sum("total_consumer", filter=both, default=0)
    return sums


def rate(sums: Mapping[str, int], name: str) -> float | None:
    """Percent, or None when no recap recorded both sides."""
    base = sums[f"{name}_base"]
    return clamp_percentage(sums[f"{name}_in_base"] / base * 100) if base else None


def answers(sums: Mapping[str, int], name: str) -> int:
    """The count to print beside the rate: the answers it is made from, or
    everything recorded when there is no rate."""
    return sums[f"{name}_in_base"] if sums[f"{name}_base"] else sums[name]
