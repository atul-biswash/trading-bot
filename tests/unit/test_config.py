"""Tests for config loading, validation, and secret resolution."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.integration.credentials import has_credentials
from trading_bot.config.models import (
    AppConfig,
    BacktestConfig,
    ExchangeConfig,
    PairConfig,
    PositionSizingConfig,
    RiskConfig,
    RiskLimitsConfig,
    StopLossConfig,
    StrategyConfig,
    TakeProfitConfig,
    TradingConfig,
    TrailingStopConfig,
)
from trading_bot.config.settings import get_settings
from trading_bot.core.enums import PositionSizingMethod, TakeProfitType, TradingMode
from trading_bot.core.exceptions import ConfigError


def test_loads_minimal_config(config_path: Path) -> None:
    settings = get_settings(str(config_path))
    assert settings.mode is TradingMode.TESTNET
    assert settings.config.strategy.name == "sma_crossover"
    assert settings.config.backtesting.initial_balance == 5000


class TestAssetNamesAreNormalised:
    """Both asset-naming fields upper-case at parse, not just one.

    ``PairConfig.symbol`` has done this since Phase 1; ``base_currency`` sat
    three lines below it unnormalised and unread until the composition root
    started matching it against ``Balance.asset``. The root normalises both
    sides itself, so this is defence in depth -- but the pair of them should
    behave the same way, and a test is what says so.
    """

    def test_base_currency_is_upper_cased(self) -> None:
        assert TradingConfig(base_currency="usdt").base_currency == "USDT"

    def test_base_currency_default_is_already_normalised(self) -> None:
        assert TradingConfig().base_currency == "USDT"

    def test_pair_symbol_is_upper_cased(self) -> None:
        assert PairConfig(symbol="btcusdt", timeframe="1m").symbol == "BTCUSDT"

    def test_a_timeframe_is_deliberately_not_case_folded(self) -> None:
        """``1M`` is one *month* on Binance and ``1m`` is one minute, so folding
        the case here would silently merge two different intervals."""
        assert PairConfig(symbol="BTCUSDT", timeframe="1M").timeframe == "1M"


def test_missing_config_file_raises() -> None:
    with pytest.raises(ConfigError):
        get_settings("does/not/exist.yaml")


def test_env_mode_override(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_MODE", "paper")
    settings = get_settings(str(config_path))
    assert settings.mode is TradingMode.PAPER


def test_testnet_prefers_testnet_keys(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BINANCE_API_KEY", "live_key")
    monkeypatch.setenv("BINANCE_API_SECRET", "live_secret")
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "tn_key")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "tn_secret")
    settings = get_settings(str(config_path))
    key, secret = settings.binance_credentials()
    assert key == "tn_key"
    assert secret == "tn_secret"


def test_live_mode_without_keys_raises(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The missing-credentials refusal, on the only mode that can still reach it.

    REWRITTEN BY DELIBERATE REMOVAL, and the node id is kept. This used to set
    ``BOT_MODE=live`` and expect ``ConfigError`` for absent live keys. LIVE is
    now refused with ``LiveTradingBlockedError`` before any key slot is read,
    so "LIVE without keys" is unreachable; what survives is TESTNET with its
    slots empty, which refuses because there is no fallback to the live slots.

    M5i-115: an unmet ``pytest.raises`` raises ``Failed``, not
    ``AssertionError``, and that is what a kill here reports.
    """
    monkeypatch.delenv("BINANCE_TESTNET_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_TESTNET_API_SECRET", raising=False)
    settings = get_settings(str(config_path))
    assert settings.mode is TradingMode.TESTNET
    with pytest.raises(ConfigError, match=r"^Missing Binance Testnet credentials$"):
        settings.binance_credentials()


def test_the_integration_gate_counts_only_the_testnet_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Credentialed means BOTH testnet slots populated, and nothing else.

    ``Settings.binance_credentials`` serves TESTNET from the testnet slots only,
    so a gate that still counted the live slots would report a live-only
    machine as credentialed, and the three integration tests would FAIL there
    instead of skipping. The live pair is populated in every state below, so a
    gate that consults it at all is caught.

    The testnet pair arrives through ``.env`` in the working directory, which
    the autouse fixture has already moved to ``tmp_path``: a gate reading
    ``os.environ`` instead of ``Secrets()`` misses it, which is the defect the
    gate was first rebuilt to fix.

    MUTATION: restore ``or primary``; accept the testnet key without its
    secret; read ``os.environ``; or refuse when the live pair is also present.
    Each fails one state below. SURVIVES: accepting the testnet SECRET without
    its key -- only the key-without-secret half is expressed here.

    A kill here reports ``AssertionError``: every check is a plain ``assert``,
    so M5i-115's ``Failed`` case does not arise.
    """
    monkeypatch.setenv("BINANCE_API_KEY", "live_key")
    monkeypatch.setenv("BINANCE_API_SECRET", "live_secret")
    assert has_credentials() is False

    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "tn_key")
    assert has_credentials() is False

    monkeypatch.delenv("BINANCE_TESTNET_API_KEY")
    (tmp_path / ".env").write_text(
        "BINANCE_TESTNET_API_KEY=tn_key\nBINANCE_TESTNET_API_SECRET=tn_secret\n",
        encoding="utf-8",
    )
    assert has_credentials() is True


def test_invalid_config_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "config.yaml"
    # max_open_positions must be >= 1; unknown keys are also forbidden.
    bad.write_text(
        "mode: testnet\n"
        "strategy:\n  name: x\n"
        "backtesting:\n  start_date: '2024-01-01'\n  end_date: '2024-02-01'\n"
        "risk:\n  limits:\n    max_open_positions: 0\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        get_settings(str(bad))


class TestExitConfigDecimalBoundary:
    """The Phase 5 M2 exit-rule config fields convert ``float`` -> ``Decimal``
    exactly, once, here -- the same boundary already proven for position sizing.

    A YAML value such as ``1.005`` must become ``Decimal("1.005")``, not the
    binary expansion ``Decimal(1.005)`` gives, because these fields are later
    multiplied by money and ``Decimal * float`` raises ``TypeError``.
    """

    def test_stop_loss_fields_are_exact_decimals(self) -> None:
        # 1.005 is *not* exactly representable in binary, so it exposes the leak.
        from_yaml = 1.005  # what yaml.safe_load hands pydantic
        cfg = StopLossConfig(percent=2.0, atr_multiplier=from_yaml)
        assert cfg.percent == Decimal("2.0")
        assert cfg.atr_multiplier == Decimal("1.005")
        assert isinstance(cfg.percent, Decimal)
        assert isinstance(cfg.atr_multiplier, Decimal)
        assert cfg.atr_multiplier != Decimal(from_yaml)  # the binary-float leak avoided
        assert isinstance(cfg.atr_period, int)  # a lookback, deliberately not Decimal

    def test_take_profit_fields_are_exact_decimals(self) -> None:
        cfg = TakeProfitConfig(percent=4.0, rr_multiple=1.5)
        assert cfg.percent == Decimal("4.0")
        assert cfg.rr_multiple == Decimal("1.5")
        assert isinstance(cfg.percent, Decimal)
        assert isinstance(cfg.rr_multiple, Decimal)

    def test_trailing_stop_fields_are_exact_decimals(self) -> None:
        cfg = TrailingStopConfig(activation_percent=1.0, trail_percent=0.75)
        assert cfg.activation_percent == Decimal("1.0")
        assert cfg.trail_percent == Decimal("0.75")
        assert isinstance(cfg.activation_percent, Decimal)
        assert isinstance(cfg.trail_percent, Decimal)

    def test_positivity_constraints_survive_the_type_change(self) -> None:
        for bad in (0, -0.1):
            with pytest.raises(ValueError, match="percent"):
                StopLossConfig(percent=bad)
            with pytest.raises(ValueError, match="rr_multiple"):
                TakeProfitConfig(rr_multiple=bad)
            with pytest.raises(ValueError, match="trail_percent"):
                TrailingStopConfig(trail_percent=bad)


class TestRiskConfigCoherence:
    """A stop distance that a disabled stop-loss never produces is rejected at
    load, not hours later on the first signal."""

    def test_defaults_are_coherent(self) -> None:
        RiskConfig()  # stop enabled, take-profit percent, fixed_fraction sizing

    def test_rr_take_profit_without_a_stop_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="take_profit"):
            RiskConfig(
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(type=TakeProfitType.RR),
            )

    def test_risk_per_trade_sizing_without_a_stop_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="risk_per_trade"):
            RiskConfig(
                stop_loss=StopLossConfig(enabled=False),
                position_sizing=PositionSizingConfig(method=PositionSizingMethod.RISK_PER_TRADE),
            )

    def test_rr_take_profit_with_a_stop_is_allowed(self) -> None:
        RiskConfig(
            stop_loss=StopLossConfig(enabled=True),
            take_profit=TakeProfitConfig(type=TakeProfitType.RR),
        )

    def test_a_take_profit_with_no_stop_is_refused_as_a_judgement(self) -> None:
        """This configuration was ALLOWED until now, and the assertion is
        inverted rather than deleted so the change of mind stays visible.

        Nothing downstream became unable to compute it -- a percent target needs
        no stop distance, which is why it was legal. It is refused because the
        payoff shape is adversely lopsided: winners truncated, losers unbounded.
        """
        with pytest.raises(ValueError, match="JUDGEMENT about payoff shape"):
            RiskConfig(
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(type=TakeProfitType.PERCENT),
            )

    def test_the_refusal_does_not_blame_the_exchange_or_a_filter(self) -> None:
        """The message must name the opinion as ours. An operator who reads it as
        an exchange constraint will go looking for a filter that does not exist.
        """
        with pytest.raises(ValueError) as excinfo:
            RiskConfig(
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(type=TakeProfitType.PERCENT),
            )
        message = str(excinfo.value)
        assert "made by this project" in message
        assert "the exchange accepts this configuration" in message
        assert "no filter forbids it" in message

    def test_disabling_both_is_still_supported(self) -> None:
        """`SignalAction.CLOSE` exists so a strategy can own its exits, and that
        style is deliberately preserved -- so the refusal keys on take-profit
        WITH no stop, never on the absence of a stop alone.
        """
        RiskConfig(
            stop_loss=StopLossConfig(enabled=False),
            take_profit=TakeProfitConfig(enabled=False),
        )

    def test_a_trailing_stop_without_a_stop_loss_is_refused(self) -> None:
        """A trailing stop is a CLIENT-SIDE level with no venue counterpart.

        Q-C section 3 fixes the order list at three legs -- the working
        ``LIMIT``, ``STOP_LOSS`` and ``TAKE_PROFIT`` -- and section 5 retains
        the trailing fields "pending the trailing milestone".
        ``advance_trailing_stop`` has no call site in ``src/`` at all. So with
        no stop leg nothing rests at the exchange, and the position is protected
        only while this process is alive and evaluating.

        Refused at load rather than corrected in prose: the locked claim that
        stops-off degrades the committed-risk check to realised-only is true
        again because this configuration can no longer be built.

        Take-profit must also be disabled to reach this check -- with it enabled
        the third refusal fires first. That is deliberate, not incidental.
        """
        with pytest.raises(ValueError, match=r"trailing_stop\.enabled is true"):
            RiskConfig(
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(enabled=False),
                trailing_stop=TrailingStopConfig(enabled=True),
            )

    def test_both_disabled_with_no_trail_is_still_accepted(self) -> None:
        """The fourth check's counterpart to `test_disabling_both_is_still_supported`.

        It keys on the trailing stop WITH no stop-loss, never on the absence of
        a stop alone. Broadening it to the latter would swallow the
        owns-their-exits style that `SignalAction.CLOSE` exists to support, and
        that style is locked as reachable.
        """
        RiskConfig(
            stop_loss=StopLossConfig(enabled=False),
            take_profit=TakeProfitConfig(enabled=False),
            trailing_stop=TrailingStopConfig(enabled=False),
        )

    def test_the_two_price_fields_are_decimal_and_the_three_durations_are_not(self) -> None:
        """The money rule applied field by field, not uniformly. A field becomes
        `Decimal` at the milestone that first multiplies it by money OR compares
        it against money; a duration compared against a clock does neither, and
        typing it `Decimal` would buy nothing and cost a conversion at every
        asyncio call site.
        """
        risk = RiskConfig()
        assert isinstance(risk.max_entry_slippage, Decimal)
        assert isinstance(risk.price_band_margin, Decimal)
        assert isinstance(risk.max_position_staleness_s, float)
        assert isinstance(risk.dispatch_deadline_s, float)
        assert isinstance(risk.reconcile_deadline_s, float)

    def test_max_entry_slippage_is_a_fraction_parsed_exactly(self) -> None:
        """`0.001` is 0.1%, not 0.1 -- the entry formula is
        `close x (1 + slippage)`. Parsed through the shortest-repr boundary, so
        it is exactly 1/1000 rather than a binary approximation of it.
        """
        assert RiskConfig().max_entry_slippage == Decimal("0.001")
        assert RiskConfig().max_entry_slippage * Decimal("1000") == Decimal("1")

    @pytest.mark.parametrize("value", [Decimal("0"), Decimal("-0.001"), Decimal("0.06")])
    def test_max_entry_slippage_is_bounded_at_both_ends(self, value: Decimal) -> None:
        """The upper bound is what stops the config expressing "market order in
        disguise"; near it the price is band-refusable and the whole list dies.
        """
        with pytest.raises(ValidationError):
            RiskConfig(max_entry_slippage=value)

    @pytest.mark.parametrize(
        "field",
        ["max_position_staleness_s", "dispatch_deadline_s", "reconcile_deadline_s"],
    )
    def test_every_duration_must_be_positive(self, field: str) -> None:
        with pytest.raises(ValidationError):
            RiskConfig(**{field: 0.0})

    def test_the_shipped_safety_defaults(self) -> None:
        """Pinned so a change to any of them is a visible diff rather than a
        silent drift. All five are PLACEHOLDER -- NOT MEASURED.
        """
        risk = RiskConfig()
        assert risk.max_entry_slippage == Decimal("0.001")
        assert risk.price_band_margin == Decimal("0.02")
        assert risk.max_position_staleness_s == 180.0
        assert risk.dispatch_deadline_s == 9.0
        assert risk.reconcile_deadline_s == 3.0

    def test_the_rr_case_keeps_its_more_specific_message(self) -> None:
        """`rr` with no stop is a strict subset of take-profit-with-no-stop, so
        it is checked first. Checked second it would be unreachable, and the
        operator would lose the reason their target cannot be computed at all.
        """
        with pytest.raises(ValueError, match="sizes the target from the stop distance"):
            RiskConfig(
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(type=TakeProfitType.RR),
            )


def _app_config(
    *,
    pairs: list[tuple[str, str]] | None = None,
    risk: RiskConfig | None = None,
    exchange: ExchangeConfig | None = None,
) -> AppConfig:
    """An AppConfig carrying only what the coherence constraint reads."""
    return AppConfig(
        strategy=StrategyConfig(name="sma_crossover"),
        backtesting=BacktestConfig(start_date="2024-01-01", end_date="2024-02-01"),
        trading=TradingConfig(pairs=[PairConfig(symbol=s, timeframe=t) for s, t in (pairs or [])]),
        risk=risk or RiskConfig(),
        exchange=exchange or ExchangeConfig(),
    )


class TestTheTransportFitsTheDispatchDeadline:
    """`exchange.requests_timeout_s <= risk.dispatch_deadline_s + TOLERANCE`.

    **The envelope pins a BREACH, not a margin.** The MARKET sell in the close
    path is the one venue WRITE that cannot be handed the dispatch budget, so it
    runs under `requests_timeout_s`; on the shipped values that is 10 s against a
    9.0 s deadline, an overrun of exactly the tolerance. `remaining_s` absorbs it
    by charging the next invocation's share, and only while the gap stays this
    size -- which is what these tests hold still.

    Every case here uses NO pairs, so the sibling pipeline validator is vacuously
    satisfied and cannot be the thing that raised. That isolation is deliberate:
    both validators raise `ValidationError`, so a test that let both be reachable
    could not tell which one fired.
    """

    def test_a_timeout_past_the_envelope_is_refused(self) -> None:
        """**4a.** The refusal is asserted by CONTENT, not by type.

        MUTATION: `<=` becomes `>=`, or the tolerance is widened to a value that
        never binds.

        `ValidationError` alone would be satisfied by any of the four other
        validators on this model, so the assertions name the two numbers and the
        remedy. 12 against a 10.0 envelope: past it by 2 s, and chosen above the
        11 that would sit one integer past the boundary so the failure is not
        mistaken for an off-by-one in the comparison itself.
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(exchange=ExchangeConfig(requests_timeout_s=12))
        message = str(excinfo.value)
        assert "exchange.requests_timeout_s = 12s" in message
        assert "10.0s envelope" in message
        assert "risk.dispatch_deadline_s = 9.0s" in message
        assert "1.0s measured overrun" in message
        assert "Lower exchange.requests_timeout_s" in message

    def test_the_shipped_values_hold_at_exact_equality(self) -> None:
        """**4b.** The boundary case, pinned deliberately because it has NO headroom.

        MUTATION: `<=` becomes `<`.

        `10 <= 9.0 + 1.0` is a true equality and not a floating-point artefact:
        both operands are exactly representable in binary64, so `9.0 + 1.0` is
        exactly `10.0`. A tolerance of `0.1` would NOT have that property, which
        is why the value is checked here rather than assumed.

        This test is what a `<` mutation kills first, and it is also the reason
        the envelope cannot be tightened without a decision: there is nothing
        spare to give back.
        """
        config = _app_config()
        assert config.exchange.requests_timeout_s == 10
        assert config.risk.dispatch_deadline_s == 9.0
        assert config.exchange.requests_timeout_s == config.risk.dispatch_deadline_s + 1.0

    def test_a_timeout_above_thirty_is_refused_before_it_can_discard_sock_connect(
        self,
    ) -> None:
        """**4c.** The regression guard for the `aiohttp` trap, and the case where
        the DISCARDED `sock_connect` would start to matter.

        MUTATION: widen the tolerance so the envelope never binds.

        MEASURED: a bare-number per-request `timeout` is coerced to
        `ClientTimeout(total=n)`, which REPLACES the session's `DEFAULT_TIMEOUT`
        wholesale rather than overlaying it -- so the library's `sock_connect=30`
        is thrown away and `n` becomes the only bound. At 10 that is harmless
        because 10 is stricter than the 30 it displaced. At 31 it is not: the
        connect phase becomes LOOSER than it would have been with no per-request
        timeout at all, silently.

        **The envelope catches it first, and that is the claim this test pins** --
        not that the trap is guarded on its own terms. Nothing in this tree reads
        `sock_connect`, and at any deadline above 29.0 a 31 s timeout would pass
        the envelope and reach the trap unguarded. So this is a guard that holds
        because of a neighbouring number, and it is written down here rather than
        trusted.
        """
        with pytest.raises(ValidationError, match="requests_timeout_s = 31s"):
            _app_config(exchange=ExchangeConfig(requests_timeout_s=31))

    def test_the_envelope_tracks_the_deadline_rather_than_a_constant(self) -> None:
        """A timeout refused at the shipped deadline is ACCEPTED at a larger one.

        MUTATION: compare against a literal 10.0 instead of reading
        `dispatch_deadline_s`.

        Without this, an envelope hard-coded to the shipped numbers would pass
        every other test in this class -- all of which use the shipped deadline.
        """
        with pytest.raises(ValidationError):
            _app_config(exchange=ExchangeConfig(requests_timeout_s=20))

        widened = _app_config(
            exchange=ExchangeConfig(requests_timeout_s=20),
            risk=RiskConfig(dispatch_deadline_s=19.0),
        )
        assert widened.exchange.requests_timeout_s == 20


class TestDispatchBudgetCoherence:
    """`P_sim x D + N_max x T_recon + min(N_max, P_sim) x T_recon <= alpha x T_min`,
    enforced at config load.

    On AppConfig rather than RiskConfig, because two of the five terms come from
    `trading.pairs`, which RiskConfig cannot see.
    """

    def test_two_pairs_on_a_1m_bar_are_refused_once_settlement_counts(self) -> None:
        """2 x 9.0 + 3 x 3.0 + 2 x 3.0 = 33.0 against a 30.0s budget.

        THIS TEST WAS `test_the_shipped_shape_passes_with_margin` AND ASSERTED THE
        OPPOSITE: the same two pairs summed to 27.0 before settlement counted.
        Inverted by the project owner's ruling that the check counts one
        settlement fetch per position that can exit on one bar.

        MUTATION: leave the settlement term out -- 27.0 passes and this fails.
        M5i-115: an unmet `pytest.raises` raises `Failed`, not `AssertionError`.
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "5m")])
        message = str(excinfo.value)
        assert "settlement" in message
        assert "33.0s" in message

    def test_the_committed_single_pair_shape_passes(self) -> None:
        """1 x 9.0 + 3 x 3.0 + 1 x 3.0 = 21.0 against 30.0 -- the committed shape.

        `config.yaml` as committed enables BTCUSDT on 1m alone. What this pins
        is narrow, and said so: the shape loads, which only an over-count past
        the 9.0s of slack would break.
        """
        config = _app_config(pairs=[("BTCUSDT", "1m")])
        assert [pair.symbol for pair in config.trading.enabled_pairs] == ["BTCUSDT"]

    def test_settlement_counts_positions_that_can_exist_not_the_position_cap(self) -> None:
        """One 1m pair at T = 3.6: 9.0 + 3 x 3.6 + min(3, 1) x 3.6 = 23.4, which passes.

        One pair can hold one position whatever the cap, so one settlement.
        MUTATION: count settlement as `max_open_positions x T` -- 9.0 + 10.8 +
        10.8 = 30.6, refused, and this fails.
        """
        config = _app_config(pairs=[("BTCUSDT", "1m")], risk=RiskConfig(reconcile_deadline_s=3.6))
        assert config.risk.reconcile_deadline_s == 3.6

    def test_settlement_counts_the_position_cap_not_the_pair_count(self) -> None:
        """Three 1m pairs, cap 1, D = 7.0: 3 x 7.0 + 1 x 3.0 + min(1, 3) x 3.0 = 27.0.

        Three pairs can hold at most one position when the cap is one, so one
        settlement. MUTATION: count settlement as `P_sim x T` -- 21.0 + 3.0 +
        9.0 = 33.0, refused, and this fails. `requests_timeout_s=8` keeps the
        transport check (`8 <= 7.0 + 1.0`) from refusing the config first.

        Protection is disabled so a cap of 1 stays legal: with a stop and a
        take-profit enabled, the call-cap check (added after this test)
        requires a cap of at least 3.

        (ANNOTATED AT M5l P89, C41: that check is gone, and protection stays
        disabled here for a different reason. With a take-profit the
        reconciliation term is the call cap, 3 calls, not the position limit's
        1, so the arithmetic above would read 33.0 and the case would refuse.)
        """
        config = _app_config(
            pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m"), ("SOLUSDT", "1m")],
            risk=RiskConfig(
                dispatch_deadline_s=7.0,
                limits=RiskLimitsConfig(max_open_positions=1),
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(enabled=False),
            ),
            exchange=ExchangeConfig(requests_timeout_s=8),
        )
        assert config.risk.limits.max_open_positions == 1

    def test_a_third_simultaneous_pair_is_refused(self) -> None:
        """What makes adding a pair a decision rather than a silent degradation:
        3 x 9.0 + 3 x 3.0 = 36.0 against the same 30.0s budget.
        """
        with pytest.raises(ValidationError, match="exceeds 50%"):
            _app_config(pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m"), ("SOLUSDT", "1m")])

    def test_the_refusal_names_all_four_inputs_and_a_remedy(self) -> None:
        """An operator must be able to see which number to change without
        re-deriving the constraint.
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m"), ("SOLUSDT", "1m")])
        message = str(excinfo.value)
        assert "risk.dispatch_deadline_s = 9.0" in message
        assert "risk.reconcile_deadline_s = 3.0" in message
        assert "max_open_positions = 3" in message
        assert "BTCUSDT/1m = 60s" in message
        assert "Lower risk.dispatch_deadline_s" in message

    def test_a_longer_shortest_timeframe_admits_the_same_deadline(self) -> None:
        """T_min is the SHORTEST enabled timeframe, so the same three pairs fit
        once none of them is on a 1-minute bar: budget 150s against 36.0s.

        The staleness bound is raised to its floor at this shape,
        `(1.5 + 2) x 300 + 6 = 1056 s`, so the sibling staleness check, added
        after this test, cannot be the thing that refuses it.
        """
        _app_config(
            pairs=[("BTCUSDT", "5m"), ("ETHUSDT", "5m"), ("SOLUSDT", "15m")],
            risk=RiskConfig(max_position_staleness_s=1056.0),
        )

    def test_zero_enabled_pairs_is_vacuous_here_and_refused_at_boot(self) -> None:
        """NOT an oversight, and not to be "fixed" into a refusal.

        There is no pipeline to overrun and T_min is undefined rather than zero.
        `engine.modes.live_system` already refuses an empty enabled-pair set at
        BOOT, with a message about the operational consequence. Refusing here
        too would give one configuration two different errors depending on which
        check ran first, and would move a boot refusal into config load where
        `main.py` reports it differently.

        This is also the case that would break every config-loading test in the
        suite: `tests/conftest.py` writes no `trading:` key at all, so `pairs`
        falls to its default empty list on every one of them.
        """
        _app_config(pairs=[])

    def test_disabled_pairs_do_not_count_toward_p_sim(self) -> None:
        """`P_sim` is pairs whose bars can close in the same instant, and a
        disabled pair never closes a bar at all.
        """
        config = AppConfig(
            strategy=StrategyConfig(name="sma_crossover"),
            backtesting=BacktestConfig(start_date="2024-01-01", end_date="2024-02-01"),
            trading=TradingConfig(
                pairs=[
                    PairConfig(symbol="BTCUSDT", timeframe="1m"),
                    PairConfig(symbol="ETHUSDT", timeframe="1m"),
                    PairConfig(symbol="SOLUSDT", timeframe="1m", enabled=False),
                ]
            ),
            risk=RiskConfig(reconcile_deadline_s=2.3),
        )
        assert len(config.trading.enabled_pairs) == 2

    def test_the_shipped_config_yaml_passes_its_own_constraint(self) -> None:
        """The file this repository ships must load. Nothing else in the suite
        reads it -- every other test writes its own -- so without this the
        shipped defaults could drift out of coherence unnoticed.
        """
        settings = get_settings(str(Path(__file__).resolve().parents[2] / "config.yaml"))
        assert settings.config.risk.dispatch_deadline_s == 9.0

    def test_every_exact_boundary_configuration_is_accepted(self) -> None:
        """A total exactly equal to the budget passes, for all 120 of M5l-065's grid.

        The grid: two 1m pairs (`P_sim` 2, `T_min` 60 s, budget 30 s), the
        default cap of 3, `D` from 9.00 to 14.99 and `T_recon` from 0.01 to 6.99
        in hundredths, keeping every pair where `2 x D + 5 x T_recon` is exactly
        30 in decimal. `D` starts at 9.00 so the transport envelope
        (`10 <= D + 1.0`) never refuses first.

        MEASURED at `f2182a6`, before exact arithmetic: 9 of the 120 were
        refused, because a float sum such as `2 x 9.4 + 5 x 2.24` lands a hair
        above 30.0 (`M5l-065`). The failures are listed, not merely counted, so
        a regression names the configurations it broke.

        MUTATIONS: restore float arithmetic (9 fail); make `<=` a `<` (120
        fail); bypass the conversion helper for the reconcile term with a raw
        `Decimal(float)`, whose binary expansion lands above the decimal value
        for some `T_recon`.
        """
        hundredth = Decimal("0.01")
        cases = [
            (d_cents * hundredth, t_cents * hundredth)
            for d_cents in range(900, 1500)
            for t_cents in range(1, 700)
            if 2 * d_cents * hundredth + 5 * t_cents * hundredth == Decimal(30)
        ]
        assert len(cases) == 120
        refused: list[str] = []
        for dispatch, reconcile in cases:
            try:
                _app_config(
                    pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m")],
                    risk=RiskConfig(
                        dispatch_deadline_s=float(dispatch),
                        reconcile_deadline_s=float(reconcile),
                    ),
                )
            except ValidationError:
                refused.append(f"D={dispatch} T_recon={reconcile}")
        assert refused == [], f"{len(refused)} exact-boundary configuration(s) refused: {refused}"

    def test_a_total_one_hundredth_over_the_budget_is_refused(self) -> None:
        """`2 x 9.01 + 5 x 2.4 = 30.02` against 30: the boundary still binds.

        The companion to the grid test above, so exact arithmetic cannot be
        satisfied by a comparison that stopped refusing anything.
        """
        with pytest.raises(ValidationError, match="exceeds 50%"):
            _app_config(
                pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m")],
                risk=RiskConfig(dispatch_deadline_s=9.01, reconcile_deadline_s=2.4),
            )

    def test_the_refusal_prints_the_exact_sum_and_its_terms(self) -> None:
        """`18.02 + 7.2 + 4.8 = 30.02`, printed as 30.02, never rounded to 30.0.

        Rounded, this refusal read "is 30.0s ... budget 30.0s", a total that
        looked equal to the budget it exceeded (`M5l-065`).

        MUTATION: restore `:.1f` on the total -- the message reads "is 30.0s"
        and the first assertion fails.
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(
                pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m")],
                risk=RiskConfig(dispatch_deadline_s=9.01, reconcile_deadline_s=2.4),
            )
        message = str(excinfo.value)
        assert "is 30.02s. That exceeds" in message
        assert "= 18.02s" in message
        assert "= 7.2s" in message
        assert "= 4.8s" in message
        assert "budget 30.0s" in message

    def test_the_refusal_says_what_a_lost_bar_does(self) -> None:
        """A late bar waits in the queue; a lost one leaves no NaN (`M5l-063`).

        The sentence this replaced said a late bar "is missed", and that a gap
        re-masks ATR to NaN. The first is wrong because the bar is queued and
        handled late (`M5l-073`). The second is wrong because the indicators
        count rows and a missing bar leaves no NaN row (`M5l-064`).
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m"), ("SOLUSDT", "1m")])
        message = str(excinfo.value)
        assert "missed" not in message
        assert "row" in message


class TestStalenessBoundCoversAHealthyFeed:
    """`max_position_staleness_s >= (1.5 + k_max) x T + 1.0 s + 5 s` at config load.

    `k_max = n - 1`, `n = min(max_open_positions, enabled pairs)`, and `T` is
    the shortest enabled timeframe. Every case keeps the coherence check
    satisfied, so the staleness check is the only thing that can refuse.
    """

    def test_the_committed_shape_is_accepted_at_180_against_156(self) -> None:
        """BTCUSDT/1m and ETHUSDT/5m, cap 3, T_recon 2.3: n = 2, k_max = 1,
        floor 2.5 x 60 + 6 = 156, and the default 180 passes."""
        config = _app_config(
            pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "5m")],
            risk=RiskConfig(reconcile_deadline_s=2.3),
        )
        assert config.risk.max_position_staleness_s == 180.0

    def test_a_bound_exactly_at_the_floor_is_accepted(self) -> None:
        """156 at a floor of 156. MUTATION: `>=` -> `>` refuses it."""
        _app_config(
            pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "5m")],
            risk=RiskConfig(reconcile_deadline_s=2.3, max_position_staleness_s=156.0),
        )

    def test_one_millisecond_below_the_floor_is_refused(self) -> None:
        """155.999 against 156: refused, and the message names the floor."""
        with pytest.raises(ValidationError) as excinfo:
            _app_config(
                pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "5m")],
                risk=RiskConfig(reconcile_deadline_s=2.3, max_position_staleness_s=155.999),
            )
        message = str(excinfo.value)
        assert "risk.max_position_staleness_s = 155.999s is below the 156.0s" in message
        assert "BTCUSDT/1m" in message

    def test_three_pairs_at_1m_refuse_180_at_216(self) -> None:
        """n = 3, k_max = 2: floor 3.5 x 60 + 6 = 216, so 180 is refused.

        D and T_recon are lowered so the coherence check passes: 3 x 5.0 +
        3 x 1.0 + 3 x 1.0 = 21 against 30, with `requests_timeout_s = 6`
        inside the transport envelope. MUTATION: fix k_max at 1 -- the floor
        becomes 156 and 180 passes.
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(
                pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m"), ("SOLUSDT", "1m")],
                risk=RiskConfig(dispatch_deadline_s=5.0, reconcile_deadline_s=1.0),
                exchange=ExchangeConfig(requests_timeout_s=6),
            )
        assert "is below the 216.0s" in str(excinfo.value)

    def test_a_single_position_cap_gives_a_floor_of_96(self) -> None:
        """max_open_positions = 1 on two 1m pairs: n = 1, k_max = 0, floor
        1.5 x 60 + 6 = 96. Here the CAP binds n, not the pair count.

        Protection is disabled so a cap of 1 stays legal under the call-cap
        check, which requires 3 with a stop and a take-profit enabled.

        (ANNOTATED AT M5l P89, C41: that check is gone, so protection is no
        longer needed to make a limit of 1 load. It stays disabled so the
        reconciliation term is still one call, as this case was written.)
        """
        with pytest.raises(ValidationError) as excinfo:
            _app_config(
                pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "1m")],
                risk=RiskConfig(
                    reconcile_deadline_s=2.3,
                    max_position_staleness_s=95.999,
                    limits=RiskLimitsConfig(max_open_positions=1),
                    stop_loss=StopLossConfig(enabled=False),
                    take_profit=TakeProfitConfig(enabled=False),
                ),
            )
        assert "is below the 96.0s" in str(excinfo.value)

    def test_mixed_timeframes_use_the_shortest(self) -> None:
        """ETHUSDT/5m listed before BTCUSDT/1m, bound 170: T is 60, not 300.

        MUTATION: use the longest enabled timeframe -- the floor becomes
        2.5 x 300 + 6 = 756 and 170 is refused.
        """
        _app_config(
            pairs=[("ETHUSDT", "5m"), ("BTCUSDT", "1m")],
            risk=RiskConfig(reconcile_deadline_s=2.3, max_position_staleness_s=170.0),
        )


class TestTheReconcileCallCap:
    """The per-pass call cap is `max(max_open_positions, L + 1)`, `L` the enabled legs.

    A position whose legs have all left the book needs one enumeration plus `L`
    point queries to complete (`M5l-086`, `M5l-087`). C20b refused a position
    limit below `L + 1`; P-3o, ruled at P76 as sketch (a) and lifted at P89,
    decouples the two, so the limit no longer bounds the calls. These tests
    were `TestTheCallCapCanCompleteAPosition`, and the two that asserted the
    refusal now assert the acceptance. No pairs are enabled in the cases that
    read only the cap, so the coherence and staleness checks are vacuous.
    """

    def test_the_committed_shape_is_accepted(self) -> None:
        """Stop and take-profit (L = 2) with the default limit of 3."""
        config = _app_config(
            pairs=[("BTCUSDT", "1m"), ("ETHUSDT", "5m")],
            risk=RiskConfig(reconcile_deadline_s=2.3),
        )
        assert config.risk.limits.max_open_positions == 3
        assert config.risk.reconcile_call_cap == 3

    def test_two_legs_with_a_limit_of_two_are_accepted_with_a_cap_of_three(self) -> None:
        """L = 2 needs 3 calls; the limit of 2 no longer refuses.

        THIS TEST WAS `test_two_legs_with_a_cap_of_two_are_refused` AND ASSERTED
        THE OPPOSITE, under C20b. Overturned by P-3o's sketch (a).

        MUTATION: `max(N, L + 1)` -> `N` -- the cap reads 2 and this fails.
        """
        config = _app_config(risk=RiskConfig(limits=RiskLimitsConfig(max_open_positions=2)))
        assert config.risk.limits.max_open_positions == 2
        assert config.risk.reconcile_call_cap == 3

    def test_two_legs_with_a_limit_of_one_are_accepted_with_a_cap_of_three(self) -> None:
        """L = 2 with a single position: the cap is 3, the pass is not starved.

        THIS TEST WAS `test_two_legs_with_a_cap_of_one_are_refused` AND ASSERTED
        THE OPPOSITE, under C20b. Overturned by P-3o's sketch (a).
        """
        config = _app_config(risk=RiskConfig(limits=RiskLimitsConfig(max_open_positions=1)))
        assert config.risk.limits.max_open_positions == 1
        assert config.risk.reconcile_call_cap == 3

    def test_a_stop_only_config_with_a_limit_of_two_has_a_cap_of_two(self) -> None:
        """L = 1 (stop only) needs 2 calls, and the limit already gives them."""
        config = _app_config(
            risk=RiskConfig(
                take_profit=TakeProfitConfig(enabled=False),
                limits=RiskLimitsConfig(max_open_positions=2),
            )
        )
        assert config.risk.limits.max_open_positions == 2
        assert config.risk.reconcile_call_cap == 2

    def test_a_limit_of_exactly_l_plus_one_is_the_cap(self) -> None:
        """L = 2, limit 3: the boundary, where the two terms of the `max` agree."""
        config = _app_config(risk=RiskConfig(limits=RiskLimitsConfig(max_open_positions=3)))
        assert config.risk.reconcile_call_cap == 3

    def test_a_limit_above_l_plus_one_is_the_cap(self) -> None:
        """L = 2, limit 5: the cap is the limit, so nothing that loaded before moved.

        MUTATION: `max(N, L + 1)` -> `L + 1` -- the cap reads 3 and this fails.
        """
        config = _app_config(risk=RiskConfig(limits=RiskLimitsConfig(max_open_positions=5)))
        assert config.risk.reconcile_call_cap == 5

    def test_with_no_protective_leg_the_cap_is_the_limit(self) -> None:
        """L = 0: `L + 1` is 1, below any limit, so the limit is the cap -- and a
        single-position config with no protection keeps its cap of one."""
        config = _app_config(
            risk=RiskConfig(
                limits=RiskLimitsConfig(max_open_positions=1),
                stop_loss=StopLossConfig(enabled=False),
                take_profit=TakeProfitConfig(enabled=False),
            )
        )
        assert config.risk.protective_legs == 0
        assert config.risk.reconcile_call_cap == 1

    def test_the_committed_budget_is_unchanged(self) -> None:
        """The committed shape's reconciliation term is 3 calls, as before.

        Two pairs (1m and 5m), limit 3, `L = 2`, `D = 9.0`, `T_recon = 2.3`:
        `2 x 9.0 + 3 x 2.3 + 2 x 2.3 = 29.5`, so `D = 9.25` is the ceiling,
        exactly 30.0, and 9.26 is refused. Nothing here moves under the cap,
        which is the point: the cap equals the limit wherever the limit already
        covered `L + 1`.
        """
        shape = {"pairs": [("BTCUSDT", "1m"), ("ETHUSDT", "5m")]}
        _app_config(**shape, risk=RiskConfig(dispatch_deadline_s=9.25, reconcile_deadline_s=2.3))
        with pytest.raises(ValidationError) as excinfo:
            _app_config(
                **shape, risk=RiskConfig(dispatch_deadline_s=9.26, reconcile_deadline_s=2.3)
            )
        assert "is 30.02s" in str(excinfo.value)

    def test_a_single_position_budget_counts_the_call_cap_not_the_limit(self) -> None:
        """Two 1m pairs, limit 1, `L = 2`, `T_recon = 2.3`: the budget is rendered.

        `2 x D + 3 x 2.3 + min(1, 2) x 2.3 = 2D + 9.2`, so `D = 10.4` is exactly
        30.0 and passes, and `D = 10.41` is 30.02 and is refused, the message
        naming 3 reconciliation calls and not the limit's 1. Under the old
        reading of the term, `1 x 2.3`, the total is `2D + 4.6` and 10.41 passes.

        MUTATION: the validator counts `max_open_positions` -- 10.41 is 25.42,
        accepted, and this fails (an unmet `pytest.raises`, so `Failed`).
        """
        shape = {"pairs": [("BTCUSDT", "1m"), ("ETHUSDT", "1m")]}
        limits = RiskLimitsConfig(max_open_positions=1)
        _app_config(
            **shape,
            risk=RiskConfig(limits=limits, dispatch_deadline_s=10.4, reconcile_deadline_s=2.3),
        )
        with pytest.raises(ValidationError) as excinfo:
            _app_config(
                **shape,
                risk=RiskConfig(limits=limits, dispatch_deadline_s=10.41, reconcile_deadline_s=2.3),
            )
        message = str(excinfo.value)
        assert "3 reconciliation calls per pass" in message
        assert "max(limits.max_open_positions = 1, 2 protective leg(s) + 1)" in message
        assert "is 30.02s" in message


# --------------------------------------------------------------------------
# M5o P171 (the second prompt of that number; H7 preparation): the Testnet override key
# --------------------------------------------------------------------------
class TestTheTestnetCommissionRateOverrideKey:
    """Fixture O6, section 136. The key is a fraction that multiplies money, so it is a Decimal."""

    def test_it_is_absent_by_default(self) -> None:
        assert ExchangeConfig().testnet_commission_rate_override is None

    def test_a_yaml_float_loads_as_the_exact_decimal_written(self) -> None:
        """``0.001`` arrives as a binary float and is converted by its shortest repr, never to
        ``0.001000000000000000020816...`` (the module's own float to Decimal boundary).

        MUTATION: declare the field ``float``.
        """
        loaded = ExchangeConfig.model_validate({"testnet_commission_rate_override": 0.001})

        assert loaded.testnet_commission_rate_override == Decimal("0.001")
        assert isinstance(loaded.testnet_commission_rate_override, Decimal)

    @pytest.mark.parametrize("value", [0, 1, -0.001, 1.5])
    def test_a_rate_outside_zero_and_one_is_refused(self, value: float) -> None:
        """Zero is what Testnet already answers and one or more is not a commission.

        MUTATIONS: ``gt`` becomes ``ge`` (zero accepted, survey ``a6``); ``lt`` becomes ``le``
        (one accepted, ``a7``).
        """
        with pytest.raises(ValidationError):
            ExchangeConfig.model_validate({"testnet_commission_rate_override": value})

    def test_an_unreadable_value_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            ExchangeConfig.model_validate({"testnet_commission_rate_override": "a tenth"})


# --------------------------------------------------------------------------
# Assignment guard: config is loaded once and never mutated
# --------------------------------------------------------------------------
class TestConfigIsImmutableInPractice:
    """``validate_assignment`` turns "config is never mutated after load" from a
    convention into an enforced property.

    That convention is load-bearing: it is the reason a ``Decimal`` config field
    is safe despite the models being mutable. A float written into one would flow
    into ``move_pct < config.activation_percent`` and decide a trailing stop
    *without raising*, because ``Decimal < float`` compares silently.
    """

    def test_a_float_assigned_to_a_decimal_field_is_coerced_by_shortest_repr(self) -> None:
        """Config fields are plain ``Decimal``, **not** ``Money``, so assignment
        coerces rather than rejecting -- and it coerces the safe way.

        ``0.1`` becomes ``Decimal("0.1")``, not the binary expansion
        ``Decimal(0.1)`` would give. Without ``validate_assignment`` the float
        would simply be stored as a ``float``, and then
        ``move_pct < config.activation_percent`` would compare against
        ``0.1000000000000000055…`` silently, because ``Decimal < float`` does not
        raise. The guard is what converts it at the boundary instead.
        """
        config = TrailingStopConfig()
        config.activation_percent = 0.1  # type: ignore[assignment]

        # Bound to a name rather than written inline: `Decimal(<float literal>)`
        # is the anti-pattern this project forbids outright (ruff RUF032), and it
        # appears here only as the value being asserted *against*.
        naive = 0.1
        assert isinstance(config.activation_percent, Decimal)
        assert config.activation_percent == Decimal("0.1")
        assert config.activation_percent != Decimal(naive)  # the binary expansion
        assert format(config.activation_percent, ".30f") == "0.100000000000000000000000000000"

    def test_a_valid_decimal_assignment_is_kept_exact(self) -> None:
        config = TrailingStopConfig()
        config.activation_percent = Decimal("2.50")
        assert config.activation_percent == Decimal("2.50")
        assert str(config.activation_percent) == "2.50"  # exponent preserved

    def test_an_out_of_range_assignment_is_rejected(self) -> None:
        """Field constraints apply on assignment too, not only at construction.
        Without the guard, ``gt=0`` holds at load and never again."""
        config = TrailingStopConfig()
        with pytest.raises(ValidationError):
            config.activation_percent = Decimal("-1")

    def test_a_typo_on_assignment_is_rejected(self) -> None:
        """``extra="forbid"`` catches a misspelled key in ``config.yaml``; this
        catches the same typo made in code against a loaded config."""
        config = TrailingStopConfig()
        with pytest.raises(ValidationError, match="has no attribute"):
            config.activaton_percent = Decimal("1")  # type: ignore[attr-defined]
