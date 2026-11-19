"""The pure half of the weekly momentum rule: a lookback return, the BTC trend filter and the top-k selection.

Every function takes a mapping of daily closes keyed by UTC date and a decision day, and reads only the dates it
names. A decision day is a Sunday by the caller's convention (D7); nothing here checks the weekday, because the
arithmetic is the same for any day and the weekly policy is the one place that fixes it.

**A pair is ranked only once it has the full lookback of data (D11).** ``lookback_return`` answers ``None`` when
the close on the decision day, or the close exactly ``weeks`` weeks earlier, is absent. A pair that began trading
after the base day has no base close, and a pair with a hole at the base day has none either; both are unranked,
never ranked on a shorter window.

**The trend filter is undefined until it has all its Sundays.** ``trend_is_on`` answers ``None`` unless every one
of the last ``weeks`` Sunday closes, the decision day's included, is present, and a caller treats ``None`` as
USDT. A close equal to the average is not below it, so the filter is on.

**A tie is broken by symbol.** Equal momentum sorts by ascending string order of the symbol, so the result of a
selection never depends on the order a mapping was built in.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal

__all__ = ["WEEK", "lookback_return", "select_top", "trend_is_on"]

WEEK = timedelta(days=7)


def lookback_return(
    closes: Mapping[date, Decimal], decision_day: date, weeks: int
) -> Decimal | None:
    """The close-to-close return from ``weeks`` weeks before ``decision_day`` to it, or ``None``.

    ``None`` when either close is absent (D11). A base close that is not positive is a data fault and raises.
    """
    if weeks < 1:
        raise ValueError(f"the lookback is at least one week, not {weeks}")
    latest = closes.get(decision_day)
    base = closes.get(decision_day - weeks * WEEK)
    if latest is None or base is None:
        return None
    if base <= 0:
        raise ValueError(f"a close of {base} is not a price")
    return latest / base - 1


def trend_is_on(closes: Mapping[date, Decimal], decision_day: date, weeks: int) -> bool | None:
    """Whether the close on ``decision_day`` is at or above the average of the last ``weeks`` Sunday closes.

    The window is ``decision_day`` and the ``weeks - 1`` days a week apart before it. ``None`` if any of them is
    absent. The close equal to the average is on; strictly below is off.
    """
    if weeks < 1:
        raise ValueError(f"the trend window is at least one week, not {weeks}")
    window = [closes.get(decision_day - index * WEEK) for index in range(weeks)]
    if any(value is None for value in window):
        return None
    total = sum((value for value in window if value is not None), Decimal(0))
    return closes[decision_day] >= total / weeks


def select_top(returns: Mapping[str, Decimal], k: int) -> tuple[str, ...]:
    """The ``k`` symbols with the highest return, highest first, ties by ascending symbol.

    Fewer than ``k`` entries returns them all. The empty mapping returns the empty tuple.
    """
    if k < 1:
        raise ValueError(f"k is at least 1, not {k}")
    ordered = sorted(returns, key=lambda symbol: (-returns[symbol], symbol))
    return tuple(ordered[:k])
