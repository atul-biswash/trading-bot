"""The three H7 probes and their shared module, DRY MODE ONLY (M5o P171, H7 preparation; fixtures P1 to P5
and G1, G2 are ``docs/RUN_LEDGER.md`` section 136's).

**No test here places an order, builds a client, reads settings or opens a socket**, and the real mode is
never run: where a test reaches the point at which a script would go to the venue, ``run_real`` is replaced
by a recorder, so what is asserted is that the guard ROUTES and nothing else. The figures are worked by hand
on INVENTED filters (BTCUSDT: step ``0.00001``, tick ``0.01``, minimum notional 5; ETHUSDT: step ``0.0001``).
"""

from __future__ import annotations

import inspect
import json
import socket
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import h7_probe_common as hc
import probe_h7_oco as oco
import probe_h7_oversize as osz
import probe_h7_replace as rp

from trading_bot.backtesting.exchange_info import load_snapshot, store_snapshot
from trading_bot.core.enums import TradingMode
from trading_bot.core.models import PercentPriceBySide, SymbolInfo
from trading_bot.exchange.binance_client import BinanceClient
from trading_bot.exchange.models import oco_request_to_params

D = Decimal
SEED = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
MS = int(SEED.timestamp() * 1000)
AT = "2026-11-20T10:00:00Z"


def _filters(tick: str, step: str, min_qty: str) -> list[dict[str, Any]]:
    return [
        {"filterType": "PRICE_FILTER", "minPrice": tick, "maxPrice": "1000000.00000000", "tickSize": tick},
        {"filterType": "LOT_SIZE", "minQty": min_qty, "maxQty": "9000.00000000", "stepSize": step},
        {"filterType": "NOTIONAL", "minNotional": "5.00000000", "applyMinToMarket": True,
         "maxNotional": "9000000.00000000", "applyMaxToMarket": False, "avgPriceMins": 5},
        {"filterType": "PERCENT_PRICE_BY_SIDE", "bidMultiplierUp": "2", "bidMultiplierDown": "0.5",
         "askMultiplierUp": "2", "askMultiplierDown": "0.5", "avgPriceMins": 5},
        {"filterType": "MAX_NUM_ORDER_LISTS", "maxNumOrderLists": 20},
        {"filterType": "MAX_NUM_ALGO_ORDERS", "maxNumAlgoOrders": 5},
    ]  # fmt: skip


def _write_snapshot(root: Path, symbol: str, step: str, min_qty: str) -> None:
    document = {
        "timezone": "UTC",
        "rateLimits": [],
        "exchangeFilters": [],
        "serverTime": 1_700_000_000_123,
        "symbols": [
            {
                "symbol": symbol,
                "status": "TRADING",
                "baseAsset": symbol[:-4],
                "quoteAsset": "USDT",
                "filters": _filters("0.01000000", step, min_qty),
            }
        ],
    }
    store_snapshot(root, "testnet", symbol, json.dumps(document).encode("utf-8"))


@pytest.fixture
def store(tmp_path: Path) -> Path:
    _write_snapshot(tmp_path, "BTCUSDT", "0.00001000", "0.00001000")
    _write_snapshot(tmp_path, "ETHUSDT", "0.00010000", "0.00010000")
    return tmp_path


@pytest.fixture
def btc(store: Path) -> SymbolInfo:
    return load_snapshot(store, "testnet", "BTCUSDT").symbol_info


@pytest.fixture
def eth(store: Path) -> SymbolInfo:
    return load_snapshot(store, "testnet", "ETHUSDT").symbol_info


class TestQuantities:
    def test_p1_the_smallest_btc_quantity_clears_the_notional_at_the_stop(
        self, btc: SymbolInfo
    ) -> None:
        """P1: stop 79960.00, 5 / 79960 = 0.0000625..., up to the step 0.00001 = 0.00007; notional 5.5972.

        MUTATION: the quantity ignores the notional and takes the lot minimum alone (survey ``d1``).

        **THE FUNCTION IS ASSERTED BEFORE THE PLAN IS BUILT**, and that ordering is the point (``M5o-423``):
        the bot's own ``enforce_oco_filters`` refuses a quantity below the minimum notional, so under that
        mutation building the plan raises ``ClientOrderError`` and the assertion below would never be
        reached -- a crash, which ``M5i-115`` says is not coverage. Asserting ``smallest_quantity`` first
        makes the mutation fail an ASSERTION.
        """
        assert hc.smallest_quantity(btc, D("79960.00")) == D("0.00007")

        plan = oco.build_plan(btc, D("80000"), D(0), SEED)

        assert plan.quantity == D("0.00007")
        assert plan.request.stop_price == D("79960.00")
        assert plan.request.take_profit == D("80040.00")
        assert plan.request.stop_price * plan.quantity == D("5.5972")
        assert plan.request.take_profit * plan.quantity == D("5.6028")

    def test_p2_the_smallest_eth_quantity(self, eth: SymbolInfo) -> None:
        """P2: stop 2498.75, 5 / 2498.75 = 0.0020010..., up to the step 0.0001 = 0.0021; notional 5.247375.

        The function is asserted before the plan is built, for the reason P1 gives."""
        assert hc.smallest_quantity(eth, D("2498.75")) == D("0.0021")

        plan = oco.build_plan(eth, D("2500"), D(0), SEED)

        assert plan.quantity == D("0.0021")
        assert plan.request.stop_price == D("2498.75")
        assert plan.request.stop_price * plan.quantity == D("5.247375")

    def test_the_smallest_quantity_is_the_lot_minimum_where_that_is_the_larger(
        self, btc: SymbolInfo
    ) -> None:
        """At a price high enough that the notional is met by the minimum lot alone."""
        assert hc.smallest_quantity(btc, D("1000000")) == D("0.00001")

    @pytest.mark.parametrize(
        ("free", "expected"),
        [
            pytest.param("0.5", "0.50001", id="whole-step"),
            pytest.param("0.123456789", "0.12346", id="free-not-on-the-step"),
        ],
    )
    def test_p3_the_oversize_quantity_is_one_step_above_the_free_base(
        self, btc: SymbolInfo, free: str, expected: str
    ) -> None:
        """P3: the free base rounded DOWN to the step, plus one step. MUTATION: no extra step (``d5``)."""
        assert osz.build_plan(btc, D("80000"), D(free), SEED).quantity == D(expected)

    def test_the_oversize_quantity_never_falls_below_what_clears_the_filters(
        self, btc: SymbolInfo
    ) -> None:
        """Free base zero: one step is 0.00001, whose notional at the lowest far price (56000) is 0.56,
        so the quantity is 5 / 56000 = 0.0000892...  up to the step = 0.00009. A filter rejection
        must not stand in for the balance rejection being measured.

        The function is asserted before the plan is built, for the reason P1 gives."""
        assert hc.oversize_quantity(btc, D(0), D("56000.00")) == D("0.00009")
        assert osz.build_plan(btc, D("80000"), D(0), SEED).quantity == D("0.00009")


class TestPrices:
    def test_the_near_legs_sit_five_basis_points_either_side_on_the_tick(
        self, btc: SymbolInfo
    ) -> None:
        assert hc.near_prices(btc, D("80000")) == (D("79960.00"), D("80040.00"))

    def test_p4_the_far_prices_cannot_trigger_or_fill(self, btc: SymbolInfo) -> None:
        """P4: 0.7 and 1.5 times 80000. The Testnet band is 2 up and 0.5 down, so both are inside it."""
        stop, target = hc.far_prices(btc, D("80000"))

        assert (stop, target) == (D("56000.00"), D("120000.00"))
        assert btc.percent_price is not None
        assert target < D("80000") * btc.percent_price.ask_multiplier_up
        assert stop > D("80000") * btc.percent_price.ask_multiplier_down

    def test_the_oversize_requests_carry_those_prices(self, btc: SymbolInfo) -> None:
        plan = osz.build_plan(btc, D("80000"), D("0.5"), SEED)
        limit, stop_limit, oco_call = plan.calls[0], plan.calls[1], plan.calls[2]

        assert D(limit.params["price"]) == D("120000.00")
        assert limit.params["side"] == "SELL"
        assert D(stop_limit.params["stopPrice"]) == D("56000.00")
        assert D(oco_call.params["aboveStopPrice"]) == D("120000.00")
        assert D(oco_call.params["belowStopPrice"]) == D("56000.00")


def _band(
    info: SymbolInfo, *, ask_up: str, ask_down: str, bid_up: str = "2", bid_down: str = "0.5"
) -> SymbolInfo:
    """``info`` with a ``PERCENT_PRICE_BY_SIDE`` band of its own (the four multipliers, ``avgPriceMins`` 5)."""
    return info.model_copy(
        update={
            "percent_price": PercentPriceBySide(
                bid_multiplier_up=D(bid_up),
                bid_multiplier_down=D(bid_down),
                ask_multiplier_up=D(ask_up),
                ask_multiplier_down=D(ask_down),
                avg_price_mins=5,
            )
        }
    )


class TestFarPricesRespectTheVenuesBand:
    """P6 (``docs/RUN_LEDGER.md`` section 141; ``M5o-450``): the first real oversize run was refused
    ``-1013 PERCENT_PRICE_BY_SIDE`` for its stop and its OCO, BEFORE the balance was looked at, because the
    far stop sat at 0.7 times the market and the Testnet ask band is ``2`` up and ``0.8`` down.
    """

    def test_p6_the_real_testnet_band_gives_a_stop_at_085_and_a_target_at_15(
        self, btc: SymbolInfo
    ) -> None:
        """Ask ``2`` up, ``0.8`` down (bid ``1.2`` and ``0.5``), as the recorder's Testnet snapshot holds.

        ``0.8 + (1 - 0.8) x 0.25 = 0.85``, so at 80000 the stop is 68000.00; ``1 + (2 - 1) x 0.5 = 1.5``,
        so the target is 120000.00. Both are inside the band the venue judges a SELL by.

        MUTATIONS: the lower edge ignored (survey ``q1``); the bid multipliers read (``q5``).
        """
        info = _band(btc, ask_up="2", ask_down="0.8", bid_up="1.2", bid_down="0.5")

        stop, target = hc.far_prices(info, D("80000"))

        assert (stop, target) == (D("68000.00"), D("120000.00"))
        assert stop >= D("80000") * D("0.8")
        assert target <= D("80000") * D("2")

    def test_a_narrow_ask_band_pulls_the_target_in_with_it(self, btc: SymbolInfo) -> None:
        """Ask up ``1.2``: ``1 + 0.2 x 0.5 = 1.1``, so 88000.00. The bid band (up 2) is not the SELL's.

        MUTATIONS: the upper edge ignored (survey ``q2``); the bid multipliers read (``q5``).
        """
        info = _band(btc, ask_up="1.2", ask_down="0.9", bid_up="2")

        stop, target = hc.far_prices(info, D("80000"))

        assert target == D("88000.00")
        assert stop == D("74000.00")  # 0.9 + (1 - 0.9) x 0.25 = 0.925, above the 0.7 default

    def test_a_symbol_with_no_band_keeps_the_defaults(self, btc: SymbolInfo) -> None:
        info = btc.model_copy(update={"percent_price": None})

        assert hc.far_prices(info, D("80000")) == (D("56000.00"), D("120000.00"))

    def test_a_band_with_no_room_is_refused_not_guessed(self, btc: SymbolInfo) -> None:
        """Ask up 1: no price above the market is inside the band.

        MUTATION: the room check removed (survey ``q3``).
        """
        info = _band(btc, ask_up="1", ask_down="0.8")

        with pytest.raises(hc.ProbeRefusedError, match="leaves no room"):
            hc.far_prices(info, D("80000"))

    def test_the_oversize_plan_on_the_real_band_stays_inside_it_and_clears_the_notional(
        self, btc: SymbolInfo
    ) -> None:
        """The three requests, at a free base of zero: the quantity is sized at the LOWEST price (68000.00),
        ``5 / 68000 = 0.0000735...`` up to the step 0.00001 = 0.00008, notional 5.44.
        """
        info = _band(btc, ask_up="2", ask_down="0.8", bid_up="1.2", bid_down="0.5")

        plan = osz.build_plan(info, D("80000"), D(0), SEED)

        assert plan.quantity == D("0.00008")
        assert D(plan.calls[0].params["price"]) == D("120000.00")
        assert D(plan.calls[1].params["stopPrice"]) == D("68000.00")
        assert D(plan.calls[2].params["belowStopPrice"]) == D("68000.00")

    def test_the_band_is_printed_so_a_run_records_what_it_was_judged_by(
        self, btc: SymbolInfo
    ) -> None:
        info = _band(btc, ask_up="2", ask_down="0.8", bid_up="1.2", bid_down="0.5")

        text = hc.band_text(info)

        assert "ask 0.8 to 2" in text
        assert "bid 0.5 to 1.2" in text
        assert hc.band_text(btc.model_copy(update={"percent_price": None})).endswith(
            "reports no PERCENT_PRICE_BY_SIDE filter"
        )


class TestTheRequestsAreTheBots:
    def test_the_oco_params_are_the_mappers_own_and_there_are_ten(self, btc: SymbolInfo) -> None:
        plan = oco.build_plan(btc, D("80000"), D(0), SEED)
        place = next(c for c in plan.calls if c.method == "create_oco_order_list")

        assert dict(place.params) == oco_request_to_params(plan.request)
        assert len(place.params) == 10

    def test_p5_the_ids_are_the_bots_scheme_at_the_right_generation(
        self, btc: SymbolInfo, eth: SymbolInfo
    ) -> None:
        """P5: ``tb1-<symbol>-<ms>-<generation>-L`` for the list, ``-SL`` and ``-TP`` for the legs.

        MUTATION: the second placement of the replace probe keeps generation 1 (survey ``d6``).
        """
        first = next(
            c
            for c in oco.build_plan(btc, D("80000"), D(0), SEED).calls
            if c.method == "create_oco_order_list"
        )
        plan = rp.build_plan(btc, D("80000"), D(0), SEED)
        gen1 = next(c for c in plan.cancel_phase if c.method == "create_oco_order_list")
        gen2 = next(c for c in plan.replace_phase if c.method == "create_oco_order_list")

        assert first.params["listClientOrderId"] == f"tb1-BTCUSDT-{MS}-1-L"
        assert first.params["belowClientOrderId"] == f"tb1-BTCUSDT-{MS}-1-SL"
        assert first.params["aboveClientOrderId"] == f"tb1-BTCUSDT-{MS}-1-TP"
        assert gen1.params["listClientOrderId"] == f"tb1-BTCUSDT-{MS}-1-L"
        assert gen2.params["listClientOrderId"] == f"tb1-BTCUSDT-{MS}-2-L"
        assert gen2.params["belowClientOrderId"] == f"tb1-BTCUSDT-{MS}-2-SL"
        assert D(gen1.params["quantity"]) == D(gen2.params["quantity"])

    def test_the_probes_own_orders_use_their_own_prefix_inside_the_venues_length(
        self, btc: SymbolInfo
    ) -> None:
        plan = oco.build_plan(btc, D("80000"), D(0), SEED)
        buy, sell = plan.calls[0], plan.calls[-1]

        assert buy.params["newClientOrderId"] == f"h7p-oco-buy-{MS}"
        assert sell.params["newClientOrderId"] == f"h7p-oco-sell-{MS}"
        assert (buy.params["side"], buy.params["type"]) == ("BUY", "MARKET")
        assert (sell.params["side"], sell.params["type"]) == ("SELL", "MARKET")
        assert len(str(buy.params["newClientOrderId"])) <= 36

    def test_the_buy_and_the_sale_back_appear_only_when_the_base_is_short(
        self, btc: SymbolInfo
    ) -> None:
        short = oco.build_plan(btc, D("80000"), D(0), SEED)
        held = oco.build_plan(btc, D("80000"), D("0.00007"), SEED)

        assert short.buys is True
        assert short.calls[0].method == "create_order"
        assert short.calls[-1].method == "create_order"
        assert held.buys is False
        assert [c.method for c in held.calls].count("create_order") == 0

    def test_every_probe_ends_by_cancelling_what_it_placed(self, btc: SymbolInfo) -> None:
        """The account is left as it was found: a cancel of the list, and for the oversize probe a count of
        open orders before and after."""
        assert any(
            c.method == "cancel_order_list"
            for c in oco.build_plan(btc, D("80000"), D(0), SEED).calls
        )
        replace = rp.build_plan(btc, D("80000"), D(0), SEED)
        assert any(c.method == "cancel_order_list" for c in replace.cancel_phase)
        assert any(c.method == "cancel_order_list" for c in replace.replace_phase)
        assert osz.build_plan(btc, D("80000"), D("0.5"), SEED).calls[-1].method == "get_open_orders"


class TestTheGuard:
    def test_g1_exactly_one_flag_is_accepted(self) -> None:
        assert hc.decide_mode(dry=True, authorised=False) == hc.MODE_DRY
        assert hc.decide_mode(dry=False, authorised=True) == hc.MODE_REAL

    @pytest.mark.parametrize(
        ("dry", "authorised", "fragment"),
        [
            pytest.param(False, False, "neither", id="neither"),
            pytest.param(True, True, "both", id="both"),
        ],
    )
    def test_g1_neither_and_both_are_refused_with_status_two(
        self, dry: bool, authorised: bool, fragment: str
    ) -> None:
        """MUTATIONS: neither accepted as a real run (survey ``d2``); both accepted (``d3``)."""
        with pytest.raises(hc.ProbeRefusedError, match=fragment) as raised:
            hc.decide_mode(dry=dry, authorised=authorised)

        assert raised.value.exit_status == 2

    @pytest.mark.parametrize("module", [oco, osz, rp], ids=["oco", "oversize", "replace"])
    def test_g1_each_script_refuses_without_a_flag_and_never_reaches_the_venue(
        self,
        module: Any,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        reached: list[str] = []
        monkeypatch.setattr(module, "run_real", lambda body: reached.append("venue") or 0)

        status = module.main(["--exchange-info-root", str(store), "--price", "80000"])

        assert status == 2
        assert reached == []
        assert "REFUSED: neither --dry nor --authorised" in capsys.readouterr().err

    @pytest.mark.parametrize("module", [oco, osz, rp], ids=["oco", "oversize", "replace"])
    def test_g1_both_flags_are_refused_by_each_script(
        self, module: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        reached: list[str] = []
        monkeypatch.setattr(module, "run_real", lambda body: reached.append("venue") or 0)

        assert module.main(["--dry", "--authorised"]) == 2
        assert reached == []
        assert "both" in capsys.readouterr().err

    @pytest.mark.parametrize("module", [oco, osz], ids=["oco", "oversize"])
    def test_authorised_alone_is_routed_to_the_real_mode_and_nowhere_else(
        self, module: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The routing only: ``run_real`` is replaced, so no client, no lock and no venue."""
        reached: list[str] = []
        monkeypatch.setattr(module, "run_real", lambda body: reached.append("real") or 0)

        assert module.main(["--authorised"]) == 0
        assert reached == ["real"]

    def test_the_replace_probe_refuses_a_real_run_of_both_phases(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The gap between the phases IS the restart being measured, so one process runs one phase."""
        reached: list[str] = []
        monkeypatch.setattr(rp, "run_real", lambda body: reached.append("real") or 0)

        assert rp.main(["--authorised"]) == 2
        assert rp.main(["--authorised", "--phase", "both"]) == 2
        assert reached == []
        assert "ONE phase per process" in capsys.readouterr().err
        assert rp.main(["--authorised", "--phase", "cancel"]) == 0
        assert reached == ["real"]

    def test_there_is_no_mode_flag_and_the_mode_is_the_testnet_literal(self) -> None:
        assert hc.PROBE_MODE is TradingMode.TESTNET
        for module in (hc, oco, osz, rp):
            # A DECLARED flag is `"--mode"` in quotes; the common module's docstring says there is none.
            assert '"--mode"' not in inspect.getsource(module)


class TestDryRunsTouchNothing:
    @pytest.mark.parametrize("module", [oco, osz, rp], ids=["oco", "oversize", "replace"])
    def test_g2_a_dry_run_completes_with_every_way_to_the_venue_made_to_raise(
        self,
        module: Any,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """G2: the real client's ``create``, the settings, the instance lock, the venue route and the
        socket are each replaced by something that raises, and the run still prints its requests.

        MUTATION: the dry run builds the client (survey ``d4``).
        """

        def boom(*args: object, **kwargs: object) -> None:
            raise AssertionError("a dry run reached for the venue")

        monkeypatch.setattr(BinanceClient, "create", boom)
        monkeypatch.setattr(hc, "get_settings", boom)
        monkeypatch.setattr(hc, "acquire_instance_lock", boom)
        monkeypatch.setattr(module, "run_real", boom)
        monkeypatch.setattr(socket, "socket", boom)

        status = module.main(
            ["--dry", "--exchange-info-root", str(store), "--price", "80000", "--at", AT]
        )

        out = capsys.readouterr().out
        assert status == 0
        assert "MODE: DRY. No network call" in out
        assert f"tb1-BTCUSDT-{MS}-1-L" in out

    @pytest.mark.parametrize("module", [oco, osz, rp], ids=["oco", "oversize", "replace"])
    @pytest.mark.parametrize(
        "arguments",
        [
            pytest.param(["--price", "80000"], id="no-store"),
            pytest.param(["--exchange-info-root", "STORE"], id="no-price"),
            pytest.param(["--exchange-info-root", "STORE", "--price", "0"], id="zero-price"),
            pytest.param(
                ["--exchange-info-root", "STORE", "--price", "80000", "--symbol", "SOLUSDT"],
                id="no-snapshot",
            ),
        ],
    )
    def test_a_dry_run_that_lacks_an_input_is_refused_not_guessed(
        self,
        module: Any,
        store: Path,
        arguments: list[str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        resolved = [str(store) if item == "STORE" else item for item in arguments]

        status = module.main(["--dry", *resolved])

        assert status == 2
        assert "REFUSED" in capsys.readouterr().err

    def test_the_replace_probes_phase_selects_what_is_printed(
        self, store: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base = ["--dry", "--exchange-info-root", str(store), "--price", "80000", "--at", AT]

        rp.main([*base, "--phase", "cancel"])
        only_cancel = capsys.readouterr().out
        rp.main([*base, "--phase", "replace"])
        only_replace = capsys.readouterr().out
        rp.main(base)
        both = capsys.readouterr().out

        assert "phase CANCEL" in only_cancel and "phase REPLACE" not in only_cancel
        assert "phase REPLACE" in only_replace and "phase CANCEL" not in only_replace
        assert "phase CANCEL" in both and "phase REPLACE" in both
        assert f"tb1-BTCUSDT-{MS}-2-L" in only_replace
        assert f"tb1-BTCUSDT-{MS}-2-L" not in only_cancel
