"""M5p research: the weekly momentum family and the portfolio rebalance simulator.

Three modules, each depending only on the one before it. ``ranking`` is pure: a lookback return, the BTC trend
filter and the top-k selection, over plain mappings of daily closes. ``rebalance`` replays daily bars of many
pairs through one policy with deposits, costs, order rules and data-end exits, and returns a daily equity series
and its time-weighted returns. ``candidates`` holds the four momentum candidates, the 50/50 BTC and ETH
benchmark and the deposit schedule of the owner's capital.

Everything here is Decimal. Nothing here reads a venue, a store or a file: the daily bars are handed in.
``docs/M5P_CHARTER_DRAFT.md`` sections 8 and 9 hold the owner's rulings D7 to D12 and R-PA and the readings
this package follows.
"""
