"""The store's guards, pinned so an edit cannot quietly remove them.

**Why these exist rather than a comment.** The store holds the only record
that an order list may be resting at the venue, and the only record of a
realised loss. Three of its properties are invisible to every gate this
project runs: that a ``Decimal`` survives the JSON boundary EXACTLY, that an
absent ledger is distinguishable from a zero one, and that a corrupt file
raises rather than reading as empty. ``ruff`` and ``mypy`` cannot see any of
them, and a future author replacing the hand-written dumpers with
``json.dumps(default=str)`` would break nothing they could see -- while
turning every unrecognised object into its ``repr``.

**What is NOT covered**, stated rather than left to be discovered:

* **Durability itself.** ``os.fsync`` is called and no test proves it survives
  a power cut; proving that needs a machine to lose power. The call is pinned;
  its effect is documented and unverified, exactly as ``instance_lock``
  records for release-on-``SIGKILL``.
* **Concurrency.** Two processes writing this file at once is not tested and
  is not prevented -- ``os.replace`` makes each write atomic, so a reader sees
  one whole state or the other, but a lost update is possible and unbounded.
* **The composition, from THIS file.** The store has exactly one caller -- the
  composition root, pinned by ``TestOnlyTheCompositionRootMayImportTheStore``
  -- and nothing *here* exercises it through that root. The executor's own
  tests fake the writer; these test the store alone. That gap is now covered
  elsewhere: ``test_modes.py::TestTheStoreIsReadAtBoot`` writes a real store
  and reads it back through ``live_system``. This bullet used to say no such
  test existed anywhere, which the restore commit made false.
* **What a restored record MEANS.** The round trip is pinned; the venue is
  not. Whether a restored placement actually rests at the venue is answered by
  ``resolve_placement`` on the next candle, and no test here or anywhere drives
  that against a real venue -- ``resolve_placement`` has still never run in
  production.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

# The domain imports are the agreement class's -- the store mirrors both types,
# and `MAX_DAILY_HISTORY` is aliased because this file binds the store's own.
from trading_bot.core.portfolio import MAX_DAILY_HISTORY as CORE_MAX_DAILY_HISTORY
from trading_bot.core.portfolio import DaySummary

# The one test below reaches into `execution/` on purpose; see its docstring.
from trading_bot.execution.executor import PendingPlacement
from trading_bot.persistence import store as s

D = Decimal

BAR = datetime(2026, 8, 28, 15, 29, 59, 999000, tzinfo=timezone.utc)


def _record(**overrides: object) -> s.PendingRecord:
    """Run 5's real placement, which is the shape this must survive."""
    fields: dict[str, object] = {
        "symbol": "ETHUSDT",
        "entry_bar_time": BAR,
        "generation": 0,
        "quantity": D("0.72650000"),
        "entry_limit": D("2508.41000000"),
        "stop_loss": D("2458.25000000"),
        "take_profit": D("2608.74000000"),
        "protective_quantity": None,
    }
    fields.update(overrides)
    return s.PendingRecord(**fields)  # type: ignore[arg-type]


class TestDecimalRoundTrip:
    """Exactness through the string boundary. No float tolerance anywhere."""

    @pytest.mark.parametrize(
        ("value", "why"),
        [
            (D("0.72650000"), "trailing zeros a float would normalise away"),
            (D("2508.41000000"), "a real entry limit, eight places"),
            (D("-34.99550500"), "a realised loss: negative, eight places"),
            (D("0.1"), "the classic value binary float cannot represent"),
            (D("123456789.123456789"), "more precision than a float carries"),
        ],
    )
    def test_a_money_value_survives_exactly(self, tmp_path: Path, value: Decimal, why: str) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(quantity=value),)), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.pending[0].quantity == value, why
        # Exact string identity, not merely numeric equality: `Decimal("0.1")`
        # and `Decimal("0.10")` compare equal and are different records.
        assert str(restored.pending[0].quantity) == str(value)

    def test_the_whole_record_round_trips_field_for_field(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        original = s.PersistedState(pending=(_record(),))

        s.save(original, path)
        restored = s.load(path)

        # **OVERTURNED BY R-OG-1 (b), M5o P164, quoted.** Old: `assert restored == original`.
        # `save` now stamps `saved_at`, the instant the boot's order listing starts from, so
        # the loaded state differs from the one handed in by that field and by nothing else.
        assert restored is not None and restored.saved_at is not None
        assert restored.model_copy(update={"saved_at": None}) == original

    def test_an_aware_timestamp_survives_with_its_offset(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(),)), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.pending[0].entry_bar_time == BAR
        assert restored.pending[0].entry_bar_time.tzinfo is not None


class TestFloatIsRefused:
    def test_a_float_is_rejected_at_construction(self) -> None:
        """``Money``'s guard, reached through this model like any other."""
        with pytest.raises(Exception, match="float"):
            _record(quantity=0.7265)

    def test_a_json_number_in_the_file_is_corruption_not_a_conversion(self, tmp_path: Path) -> None:
        """The failure mode this prevents is a hand-edited file whose money
        reads as a float and is silently accepted at reduced precision."""
        path = tmp_path / "state.json"
        path.write_text(
            '{"schema": 1, "ledger": null, "pending": [{"symbol": "ETHUSDT",'
            ' "entry_bar_time": "2026-08-28T15:29:59.999000+00:00", "generation": 0,'
            ' "quantity": 0.7265, "entry_limit": "2508.41", "stop_loss": null,'
            ' "take_profit": null}]}',
            encoding="utf-8",
        )

        with pytest.raises(s.StoreCorruptError):
            s.load(path)


class TestLedgerAbsentIsNotZero:
    """Both directions, because one alone cannot show the distinction."""

    def test_an_absent_ledger_restores_as_none(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.ledger is None

    def test_a_zero_ledger_restores_as_zero_and_not_as_absent(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        zero = s.LedgerRecord(realised_pnl=D("0"), pnl_date=date(2026, 8, 28))
        s.save(s.PersistedState(ledger=zero), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.ledger is not None
        assert restored.ledger.realised_pnl == D("0")
        assert restored.ledger.pnl_date == date(2026, 8, 28)

    def test_the_two_states_produce_different_files(self, tmp_path: Path) -> None:
        """The distinction is on disk, not merely in the objects."""
        absent_path = tmp_path / "absent.json"
        zero_path = tmp_path / "zero.json"
        s.save(s.PersistedState(), absent_path)
        s.save(
            s.PersistedState(
                ledger=s.LedgerRecord(realised_pnl=D("0"), pnl_date=date(2026, 8, 28))
            ),
            zero_path,
        )

        assert absent_path.read_text(encoding="utf-8") != zero_path.read_text(encoding="utf-8")

    def test_a_realised_loss_round_trips_exactly(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        ledger = s.LedgerRecord(realised_pnl=D("-34.99550500"), pnl_date=date(2026, 8, 28))
        s.save(s.PersistedState(ledger=ledger), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.ledger == ledger
        assert str(restored.ledger.realised_pnl) == "-34.99550500"


class TestMissingIsNotCorrupt:
    def test_a_missing_file_is_none_and_does_not_raise(self, tmp_path: Path) -> None:
        """A first boot is normal; conflating it with corruption would make
        every first boot look like a failure."""
        assert s.load(tmp_path / "nothing-here.json") is None

    def test_a_missing_parent_directory_is_also_just_missing(self, tmp_path: Path) -> None:
        assert s.load(tmp_path / "no" / "such" / "dir" / "state.json") is None


class TestCorruptRaises:
    @pytest.mark.parametrize(
        ("body", "why"),
        [
            ("not json at all", "unparseable bytes"),
            ("[1, 2, 3]", "valid JSON that is not an object"),
            ('{"schema": 99, "pending": [], "ledger": null}', "a schema this build cannot read"),
            ('{"pending": [], "ledger": null}', "no schema key at all"),
            ('{"schema": 1, "pending": [{"symbol": "ETHUSDT"}], "ledger": null}', "a short record"),
        ],
    )
    def test_it_raises_rather_than_reading_as_empty(
        self, tmp_path: Path, body: str, why: str
    ) -> None:
        """A store that reads as empty when it cannot parse is
        indistinguishable from no store, which is what it exists to prevent."""
        path = tmp_path / "state.json"
        path.write_text(body, encoding="utf-8")

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    def test_the_error_names_the_path(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        path.write_text("{", encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match=r"state\.json"):
            s.load(path)


def _duplicate_on_disk(path: Path, *records: s.PendingRecord) -> None:
    """Write a valid store through :func:`save`, then duplicate its first record.

    **The corruption is applied AFTER the real writer, never instead of it.**
    ``save`` takes a ``PersistedState``, which now refuses a duplicate symbol
    at construction, so the invalid file cannot be produced through the write
    path at all -- which is the property under test. Hand-writing the JSON
    would pin this file's idea of the format rather than the format, and would
    keep passing through a dumper change that broke every real store; going
    through ``save`` first means the bytes are exactly what production emits,
    with one entry copied. That is also the only route a duplicate has in
    reality: a hand-edited file.
    """
    s.save(s.PersistedState(pending=records), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["pending"].append(dict(payload["pending"][0]))
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class TestDuplicateSymbolsAreCorruption:
    """Two records for one symbol is an invalid state, never a later-wins overwrite.

    **Why it is corruption rather than a merge.** ``OrderExecutor`` keys
    ``_pending`` by symbol, so a restored duplicate collapses on the way in and
    one record disappears with nothing reporting it -- and the one that
    disappears may be the placement that actually landed, leaving an order list
    resting at the venue that nothing tracks. That is the unbounded state the
    store exists to close, reached through the restore path.

    **Every test here declares the mutation it would catch**, because a test
    that cannot fail is a defect this project has recorded four times.
    """

    def test_two_records_for_one_symbol_raise_through_load(self, tmp_path: Path) -> None:
        """MUTATION: delete the validator, or make it `return self` unconditionally.

        Also caught: moving `seen.add(...)` above the membership test, which
        makes every record look already-seen -- that fails this AND the two
        negative controls below, which is how the two mutations are told apart.
        """
        path = tmp_path / "state.json"
        _duplicate_on_disk(path, _record(symbol="BTCUSDT"))

        with pytest.raises(s.StoreCorruptError) as excinfo:
            s.load(path)

        # The symbol, so an operator can find the offending record without
        # reading the file, and the path, so they know which file.
        assert "BTCUSDT" in str(excinfo.value)
        assert "state.json" in str(excinfo.value)

    def test_a_direct_construction_is_refused_too(self) -> None:
        """MUTATION: move the check from `PersistedState` into `load`.

        That mutation leaves the load-path test above PASSING -- it is the one
        assertion that distinguishes where the check lives. The composition
        root builds a `PersistedState` on every write, so a check only in the
        read path would let a writer-side defect reach disk and surface one
        boot later, at the wrong component.

        `ValidationError` and not `StoreCorruptError`, deliberately: the latter
        says *the file cannot be trusted*, and here there is no file.
        """
        with pytest.raises(ValidationError):
            s.PersistedState(pending=(_record(symbol="BTCUSDT"), _record(symbol="BTCUSDT")))

    def test_two_records_for_different_symbols_load_fine(self, tmp_path: Path) -> None:
        """MUTATION: reject any `pending` longer than one, or compare by identity.

        Two symbols pending at once is the ORDINARY multi-pair state -- the
        shipped `config.yaml` enables two -- so a guard that refused it would
        stop the bot booting after an ordinary ambiguous write on each pair.
        """
        path = tmp_path / "state.json"
        s.save(
            s.PersistedState(pending=(_record(symbol="BTCUSDT"), _record(symbol="ETHUSDT"))), path
        )

        restored = s.load(path)

        assert restored is not None
        assert [record.symbol for record in restored.pending] == ["BTCUSDT", "ETHUSDT"]

    def test_a_single_record_still_loads(self, tmp_path: Path) -> None:
        """MUTATION: a guard keyed on `pending` being non-empty rather than on repeats.

        The single record is the case run 5 actually produced, so this is the
        one that would have broken the bot in production.
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(symbol="ETHUSDT"),)), path)

        restored = s.load(path)

        assert restored is not None
        assert len(restored.pending) == 1
        assert restored.pending[0].symbol == "ETHUSDT"

    def test_the_message_names_only_the_duplicated_symbol(self, tmp_path: Path) -> None:
        """MUTATION: report every symbol, or report a count with no name.

        Three records, one symbol repeated. An operator meeting this at boot
        has to find the bad record by hand, and a message naming all three
        sends them through two innocent ones first.
        """
        path = tmp_path / "state.json"
        # `_duplicate_on_disk` copies the FIRST entry, so BTCUSDT is the repeat
        # and ETHUSDT is the innocent bystander this asserts is not named.
        _duplicate_on_disk(path, _record(symbol="BTCUSDT"), _record(symbol="ETHUSDT"))

        with pytest.raises(s.StoreCorruptError) as excinfo:
            s.load(path)

        assert "BTCUSDT" in str(excinfo.value)
        assert "ETHUSDT" not in str(excinfo.value)

    def test_an_empty_state_is_not_a_duplicate(self) -> None:
        """MUTATION: a validator that raises whenever `duplicated` is falsy-checked wrong.

        The zero case, which is what every existing test in this file
        constructs implicitly and what a first boot produces.
        """
        assert s.PersistedState().pending == ()


class TestAtomicWrite:
    def test_a_successful_write_leaves_no_temp_file(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(),)), path)

        assert path.exists()
        assert list(tmp_path.iterdir()) == [path]

    def test_a_failing_replace_leaves_no_temp_file_either(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The raising path. Debris beside the store is how a later reader
        finds two files and has to guess which is real."""
        path = tmp_path / "state.json"

        def _boom(src: object, dst: object) -> None:
            raise OSError("replace refused")

        monkeypatch.setattr(s.os, "replace", _boom)

        with pytest.raises(OSError, match="replace refused"):
            s.save(s.PersistedState(pending=(_record(),)), path)

        assert list(tmp_path.iterdir()) == []

    def test_it_overwrites_an_existing_store_rather_than_appending(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(), _record(symbol="BTCUSDT"))), path)
        s.save(s.PersistedState(), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.pending == ()

    def test_it_creates_the_parent_directory(self, tmp_path: Path) -> None:
        path = tmp_path / "made" / "up" / "state.json"
        s.save(s.PersistedState(), path)

        assert path.exists()

    def test_the_file_is_written_lf_only(self, tmp_path: Path) -> None:
        """This tree is LF-pinned, and a store round-tripped through CRLF
        would still parse -- so nothing downstream would report it."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(),)), path)

        assert b"\r" not in path.read_bytes()

    def test_fsync_is_called_on_the_written_handle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Durability is not testable here; the CALL is. Without this a future
        edit could drop it and every other test would still pass."""
        seen: list[int] = []
        real_fsync = s.os.fsync

        def _record_fsync(fd: int) -> None:
            seen.append(fd)
            real_fsync(fd)

        monkeypatch.setattr(s.os, "fsync", _record_fsync)
        s.save(s.PersistedState(), tmp_path / "state.json")

        assert len(seen) == 1


class TestDefaults:
    def test_the_default_path_is_under_data_and_is_relative(self) -> None:
        """Matching ``instance_lock.DEFAULT_LOCK_PATH``'s shape: a default
        parameter, resolved against the working directory."""
        assert s.DEFAULT_STORE_PATH.as_posix() == "data/state.json"
        assert not s.DEFAULT_STORE_PATH.is_absolute()

    def test_a_fresh_state_carries_the_current_schema_and_nothing_else(self) -> None:
        state = s.PersistedState()
        assert state.schema_version == s.SCHEMA_VERSION
        assert state.pending == ()
        assert state.ledger is None

    def test_the_state_is_frozen(self) -> None:
        with pytest.raises(Exception, match="frozen"):
            s.PersistedState().pending = (_record(),)  # type: ignore[misc]


class TestFieldAgreementWithPendingPlacement:
    """The two pending types must carry the same field NAMES. Nothing else
    checks it.

    ``PendingPlacement`` is a frozen dataclass in ``execution/`` and
    ``PendingRecord`` is a pydantic model here: seven fields each, maintained
    by hand in two layers. A field added to one and not the other is a SILENT
    persistence gap -- the executor would hold it, the store would drop it,
    and nothing would raise. The record would simply come back from disk
    missing something.

    **It lives with the store's tests rather than the executor's**, because of
    where the failure is READ. A disagreement means the store cannot hold what
    it exists to hold; a reader seeing this file fail is told the persistence
    layer is incomplete, which is actionable. The same failure under
    ``test_executor.py`` would read as "the executor is broken", which it
    would not be. That is also why this file imports from ``execution/`` --
    the coupling is real and the test is where its consequence lands.

    **WHAT THIS DOES NOT CHECK**, stated because a test whose name overclaims
    is a recorded defect class here (``M5f-088``, ``M5f-073``, ``M5h-045``):

    * **Types.** MEASURED and deliberately declined. The two machineries
      report the same declaration irreconcilably: ``dataclasses.fields()``
      yields the *string* ``'Money'``, because that module carries
      ``from __future__ import annotations``, while pydantic yields the
      resolved ``Optional[Annotated[Decimal, BeforeValidator(...)]]``. A type
      check would have to hand-write the very mapping it exists to verify.
    * **Optionality**, still. Both types now REQUIRE all seven -- the
      asymmetry this bullet used to record is fixed, and
      ``TestRequiredProtectiveLevels`` below is what pins it, because a
      name-set comparison cannot see requiredness in either direction.
    * **Ordering**, because the store dumps by name and order carries nothing.
    * **Semantics.** Two fields agreeing in name and meaning nothing alike
      would pass this.
    * **Arity.** No ``== 7`` assertion: adding a field to BOTH types is a
      legitimate change and must not fail. Agreement is the property, not
      count.

    **Aliases were checked and are absent.** MEASURED: no ``PendingRecord``
    field carries ``alias`` or ``validation_alias``, and ``_dump_pending``
    writes keys by hand rather than through pydantic -- so an alias could not
    change the file even if one were added. An alias assertion would pin
    something that cannot break the store.
    """

    def test_the_two_types_carry_the_same_field_names(self) -> None:
        placement = {field.name for field in dataclasses.fields(PendingPlacement)}
        record = set(s.PendingRecord.model_fields)

        assert placement == record


class TestRequiredProtectiveLevels:
    """``stop_loss`` and ``take_profit`` are REQUIRED, matching
    ``PendingPlacement``.

    The type still admits ``None`` -- a both-disabled config is legal and its
    levels are genuinely absent -- so what is required is the KEY, not a value.
    A truncated store must RAISE rather than read as unprotected, which is the
    dangerous direction: a record silently missing its stop would describe a
    position the bot believes has no protection to reconcile against.

    This is invisible to ``TestFieldAgreementWithPendingPlacement``, which
    compares name sets, and that is why it needs its own class.
    """

    def test_a_stored_record_omitting_stop_loss_raises_store_corrupt(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        path.write_text(
            '{"schema": 1, "ledger": null, "pending": [{"symbol": "ETHUSDT",'
            ' "entry_bar_time": "2026-08-28T15:29:59.999000+00:00", "generation": 0,'
            ' "quantity": "0.72650000", "entry_limit": "2508.41",'
            ' "take_profit": null}]}',
            encoding="utf-8",
        )

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    def test_a_stored_record_omitting_take_profit_raises_store_corrupt(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        path.write_text(
            '{"schema": 1, "ledger": null, "pending": [{"symbol": "ETHUSDT",'
            ' "entry_bar_time": "2026-08-28T15:29:59.999000+00:00", "generation": 0,'
            ' "quantity": "0.72650000", "entry_limit": "2508.41",'
            ' "stop_loss": null}]}',
            encoding="utf-8",
        )

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    def test_an_explicit_null_still_loads(self, tmp_path: Path) -> None:
        """The other half, and the one that stops this being over-tightened: a
        both-disabled placement has no levels, and its record must round-trip."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_record(stop_loss=None, take_profit=None),)), path)

        restored = s.load(path)

        assert restored is not None
        assert restored.pending[0].stop_loss is None
        assert restored.pending[0].take_profit is None

    def test_constructing_without_the_keys_is_refused(self) -> None:
        with pytest.raises(Exception, match="stop_loss"):
            s.PendingRecord(
                symbol="ETHUSDT",
                entry_bar_time=BAR,
                generation=0,
                quantity=D("1"),
                entry_limit=D("2"),
            )


class TestOnlyTheCompositionRootMayImportTheStore:
    """The store now HAS a caller, and this pins WHICH.

    It replaces a ``TestNoCaller`` that asserted nobody imported the store at
    all. That property is false as of the wiring commit -- and worse, the test
    would have kept PASSING, because it searched for the string
    ``persistence.store`` while the root imports
    ``from trading_bot.persistence import store``. A test that survives the
    falsification of its own premise is not coverage.

    What is pinned instead is the property that still holds and is the one
    worth holding: ``execution/`` must never import ``persistence/``.
    `CLAUDE.md` has outer layers "depend inward only", and the composition
    root is the single layer permitted to know both -- which is exactly why
    the executor takes an injected callable rather than importing the store.
    """

    def test_execution_never_imports_persistence(self) -> None:
        execution = Path(__file__).resolve().parents[2] / "src" / "trading_bot" / "execution"
        offenders = [
            path.name
            for path in execution.rglob("*.py")
            if "trading_bot.persistence" in path.read_text(encoding="utf-8")
        ]
        assert offenders == []

    def test_the_composition_root_is_the_only_importer(self) -> None:
        root = Path(__file__).resolve().parents[2] / "src" / "trading_bot"
        importers = sorted(
            path.relative_to(root).as_posix()
            for path in root.rglob("*.py")
            if path.parent.name != "persistence"
            and "trading_bot.persistence" in path.read_text(encoding="utf-8")
        )
        assert importers == ["engine/modes.py"]


# --------------------------------------------------------------------------
# The pending CLOSE -- a second record shape at the SAME schema
# --------------------------------------------------------------------------
def _close_record(**overrides: object) -> s.PendingCloseRecord:
    """A close against the same position ``_record`` describes."""
    fields: dict[str, object] = {
        "kind": "close",
        "symbol": "ETHUSDT",
        "entry_bar_time": BAR,
        "generation": 0,
        "quantity": D("0.72650000"),
    }
    fields.update(overrides)
    return s.PendingCloseRecord(**fields)  # type: ignore[arg-type]


class TestThePendingClose:
    """The second member of the stored union, and the file already on disk."""

    def test_a_close_record_round_trips_exactly(self, tmp_path: Path) -> None:
        """Save then load returns the same object, field for field.

        MUTATION: drop ``quantity`` from ``_dump_pending``'s close branch, or
        write the close through the placement branch.

        Equality on a frozen pydantic model compares every field, so this
        cannot pass while one is silently dropped -- and ``quantity`` is the
        one field a close carries that is not an ID seed.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(pending=(_close_record(),))

        s.save(state, path)
        loaded = s.load(path)

        assert loaded is not None
        assert loaded.pending == (_close_record(),)

    def test_the_schema_is_pinned_so_a_bump_is_deliberate(self, tmp_path: Path) -> None:
        """THE RULING, asserted rather than trusted.

        MUTATION: bump ``SCHEMA_VERSION`` to 2.

        ``load`` tests the version by strict EQUALITY, so a bump would make
        THIS build refuse the store already on disk -- which carries the only
        real ledger this project has -- and ``live_system`` refuses to boot on
        a corrupt store. Asserting the integer on a file that contains a close
        is what pins the growth as additive.

        **ANNOTATED AT M5l P78 (C28): SUPERSEDED BY THE PROJECT OWNER'S Q1(a).**
        The schema is now 2, bumped for ``positions`` (``M5l-107``), and this
        test was ``test_the_schema_stays_at_one_so_a_close_needs_no_bump``
        until then; its name would otherwise be false. ``load`` no longer tests
        by strict equality: it reads every version in ``_READABLE_SCHEMAS``, so
        the store on disk, at 1, still loads. **MUTATION: bump
        ``SCHEMA_VERSION`` to 3.** What survives: asserting the integer, on the
        written file and on the constant, so any further bump is a deliberate
        edit here rather than a side effect.

        **ANNOTATED AT M5o P161 (H1, R-OD): THE SCHEMA IS NOW 3**, bumped for a
        position record's ``settlement`` and ``settlement_attempts``; this is the
        edit that line promised, and both integers above moved with it.
        **MUTATION: bump ``SCHEMA_VERSION`` to 4.**

        **ANNOTATED AT M5o P163 (H2, R-OG): THE SCHEMA IS NOW 4**, bumped for a
        position record's ``pending_booking``; the two integers moved again, which
        is what the line above is for. **MUTATION: bump ``SCHEMA_VERSION`` to 5.**

        **ANNOTATED AT M5o P164 (H2b, R-OG-1): THE SCHEMA IS NOW 5**, bumped for
        ``saved_at``, ``orphan_sales``, ``sale_settlement_attempts`` and the reshaped
        booking. **MUTATION: bump ``SCHEMA_VERSION`` to 6.**

        **ANNOTATED AT M5o P166 (H5, R-OH): THE SCHEMA IS NOW 6**, bumped for a position
        record's ``exited_quantity``, ``exited_net_quote`` and ``booked_exit_order_ids``.
        Old: both integers read 5. **MUTATION: bump ``SCHEMA_VERSION`` to 7.**

        **ANNOTATED AT M5o P167 (H5b, R-OH-1): THE SCHEMA IS NOW 7**, bumped for a position
        record's ``exited_cost`` and the file's ``dust_closes``. Old: both integers read 6
        (ruled-overturn authority: R-OH-1 (5) names a persisted dust record, which no
        schema-6 build writes). **MUTATION: bump ``SCHEMA_VERSION`` to 8.**

        **ANNOTATED AT M5o P168 (H5c, R-OH-2): THE SCHEMA IS NOW 8**, bumped for a position
        record's ``pending_parts``. Old: both integers read 7 (ruled-overturn authority: R-OH-2
        (1) names a persisted pending part-booking, which no schema-7 build writes).
        **MUTATION: bump ``SCHEMA_VERSION`` to 9.**
        """
        path = tmp_path / "state.json"

        s.save(s.PersistedState(pending=(_close_record(),)), path)

        # **OVERTURNED BY M5o H3 (R-OE), quoted.** Old: `["schema"] == 8` and
        # `s.SCHEMA_VERSION == 8`, the version M5o H5c made current. `entry_fees` is the ninth.
        # **OVERTURNED AGAIN BY M5o P170 (H4, R-OI (2)), quoted.** Old: `["schema"] == 9` and
        # `s.SCHEMA_VERSION == 9`, the version M5o H3 made current. The P170 prompt names schema
        # 10 and a persisted protective quantity, which no schema-9 build writes.
        # **OVERTURNED AGAIN BY M5o P171 (H4 step 3(d), R-OI-1 (1)), quoted.** Old: `["schema"] ==
        # 10` and `s.SCHEMA_VERSION == 10`, the version M5o P170 made current. R-OI-1 (1) names
        # schema 11 and a persisted `entry_dust`, which no schema-10 build writes.
        # **OVERTURNED AGAIN BY M5o P172 (step 3(e), R-OI (6)), quoted.** Old: `["schema"] == 11`
        # and `s.SCHEMA_VERSION == 11`, the version M5o P171 made current. R-OI (6) names a block
        # *"persisted across restarts"*, which needs the file's `fee_blocks`: schema 12.
        assert json.loads(path.read_text(encoding="utf-8"))["schema"] == 12
        assert s.SCHEMA_VERSION == 12

    def test_a_file_written_before_the_tag_still_loads_as_a_placement(self, tmp_path: Path) -> None:
        """**THE COMPATIBILITY CLAIM, on a payload shaped like the live file.**

        MUTATION: remove the default from ``PendingRecord.kind``, or make
        ``_load_pending`` require the key.

        Hand-written rather than produced by ``save``, deliberately: a record
        this build wrote would carry ``kind`` and could not express the
        absence. This is the shape of ``data/state.json`` as it exists today,
        ledger included, and it must load unchanged.
        """
        path = tmp_path / "state.json"
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "pending": [
                        {
                            "symbol": "ETHUSDT",
                            "entry_bar_time": BAR.isoformat(),
                            "generation": 0,
                            "quantity": "0.72650000",
                            "entry_limit": "2508.41000000",
                            "stop_loss": "2458.25000000",
                            "take_profit": "2608.74000000",
                        }
                    ],
                    "ledger": {"pnl_date": "2026-09-04", "realised_pnl": "-81.2855010000"},
                }
            ),
            encoding="utf-8",
        )

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.pending == (_record(),)
        assert loaded.pending[0].kind == "placement"
        assert loaded.ledger == s.LedgerRecord(
            realised_pnl=D("-81.2855010000"), pnl_date=date(2026, 9, 4)
        )

    def test_both_kinds_survive_one_file_together(self, tmp_path: Path) -> None:
        """One keyspace, two shapes, neither erasing the other.

        MUTATION: have ``_load_pending`` ignore ``kind`` and always build a
        ``PendingRecord``.

        Under it the close entry raises on the missing ``entry_limit`` -- which
        ``load`` reports as ``StoreCorruptError`` -- so the failure is loud
        rather than a silently dropped record.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(pending=(_record(), _close_record(symbol="BTCUSDT")))

        s.save(state, path)
        loaded = s.load(path)

        assert loaded is not None
        assert [r.kind for r in loaded.pending] == ["placement", "close"]
        assert loaded.pending == (_record(), _close_record(symbol="BTCUSDT"))

    def test_a_close_record_has_no_entry_economics_and_cannot_acquire_any(
        self, tmp_path: Path
    ) -> None:
        """The line ``PendingPlacement`` draws, held on the store side too.

        MUTATION: add ``entry_limit`` to ``PendingCloseRecord``.

        A MARKET sell has no limit price, so a limit on a close record would be
        a fabricated value in a type whose whole justification is that it holds
        none.

        **ASSERTED AS ABSENCE, NOT AS A RAISE, and the first draft of this test
        got that wrong.** ``_Frozen`` sets only ``frozen=True``; pydantic's
        default is ``extra="ignore"``, so passing ``entry_limit=`` to a close
        record is silently DROPPED rather than refused. That is safe -- nothing
        reads a field the model does not declare -- but it means a raise is the
        wrong instrument. What is pinned instead is stronger and true: the
        field is not on the model, and a hand-edited file carrying one cannot
        put it there.
        """
        assert not (
            {"entry_limit", "stop_loss", "take_profit"} & set(s.PendingCloseRecord.model_fields)
        )

        path = tmp_path / "state.json"
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "pending": [
                        {
                            "kind": "close",
                            "symbol": "ETHUSDT",
                            "entry_bar_time": BAR.isoformat(),
                            "generation": 0,
                            "quantity": "0.72650000",
                            "entry_limit": "2508.41000000",
                        }
                    ],
                    "ledger": None,
                }
            ),
            encoding="utf-8",
        )

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.pending == (_close_record(),)
        assert not hasattr(loaded.pending[0], "entry_limit")

    def test_an_unknown_kind_is_refused_rather_than_defaulted(self, tmp_path: Path) -> None:
        """A value we cannot read is not a placement.

        MUTATION: make ``_load_pending``'s final branch ``return
        PendingRecord(**entry)`` unconditionally.

        Defaulting an unrecognised tag would hand the resolver a record of a
        shape it cannot use, from a file a future build wrote. Refusing keeps
        the failure at the boundary, in the type this module documents.
        """
        path = tmp_path / "state.json"
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "pending": [{"kind": "amend", "symbol": "ETHUSDT"}],
                    "ledger": None,
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(s.StoreCorruptError, match="amend"):
            s.load(path)

    def test_a_close_still_counts_toward_the_one_record_per_symbol_rule(self) -> None:
        """The duplicate guard reads ``symbol``, which both kinds carry.

        MUTATION: scope ``_reject_duplicate_symbols`` to placements only.

        This is the store-side mirror of the single ``_pending`` keyspace: a
        symbol carries at most ONE unresolved write, of either kind. Without
        it a close and an entry could both be recorded against one symbol,
        which is the state the executor's guard exists to make impossible.
        """
        with pytest.raises(ValidationError):
            s.PersistedState(pending=(_record(), _close_record()))


# --------------------------------------------------------------------------
# Day history and the lifetime total -- the SHAPE, which nothing writes yet
# --------------------------------------------------------------------------
#: The live ``data/state.json`` as it stands, byte for byte.
#:
#: **HAND-WRITTEN, and it has to be.** A payload produced by ``save`` would
#: carry every key this commit adds and could not express their ABSENCE, which
#: is the only thing worth testing here. This is the real file -- the one
#: holding the project's only ledger -- and if it stopped loading, the next boot
#: would refuse on a corrupt store.
LIVE_STATE_JSON = """{
  "ledger": {
    "pnl_date": "2026-09-09",
    "realised_pnl": "2.2781952000"
  },
  "pending": [],
  "schema": 1
}
"""


class TestTheHistoryShape:
    """Completed days and a lifetime total. **Nothing writes one yet.**

    The roll that produces them is ``Portfolio.record_realised_pnl``'s and is
    the next commit's. This pins the shape, the round trip and -- above all --
    that the file already on disk still loads.
    """

    def test_the_live_state_file_still_loads_unchanged(self, tmp_path: Path) -> None:
        """**THE BACKWARD-COMPATIBILITY CLAIM, on the real file's bytes.**

        MUTATION: make any new field required rather than defaulted.

        ``load`` builds ``LedgerRecord(**payload["ledger"])`` and reads the two
        new top-level keys with ``.get`` defaults, so a file carrying none of
        them takes them all. Asserted on the LEDGER's restored value as well as
        on the defaults, because a file that "loaded" while dropping the ledger
        would satisfy a shape check and boot a bot believing it never accrued.
        """
        path = tmp_path / "state.json"
        path.write_text(LIVE_STATE_JSON, encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.ledger == s.LedgerRecord(
            realised_pnl=D("2.2781952000"), pnl_date=date(2026, 9, 9), trades_count=0
        )
        assert loaded.daily_history == {}
        assert loaded.lifetime_realised is None
        assert loaded.pending == ()

    def test_a_history_round_trips_with_exact_decimals(self, tmp_path: Path) -> None:
        """Trailing zeros survive, because ``_dump_money`` writes the exact ``str``.

        MUTATION: dump ``realised`` as a JSON number, or via a second dumper.

        ``-2.8077840000`` is UTC 2026-09-08's real total -- the one the roll
        destroyed -- and its trailing zeros are what a float would silently
        drop. Asserted as an exact STRING on disk as well as by equality, since
        ``Decimal("-2.807784") == Decimal("-2.8077840000")`` compares true and
        would hide the loss.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(
            daily_history={
                date(2026, 9, 8): s.DayRecord(realised=D("-2.8077840000"), trades_count=4)
            },
            lifetime_realised=D("-135.8406927000"),
        )

        s.save(state, path)
        loaded = s.load(path)

        assert loaded is not None
        assert loaded.daily_history == state.daily_history
        assert loaded.lifetime_realised == D("-135.8406927000")
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["daily_history"]["2026-09-08"]["realised"] == "-2.8077840000"
        assert payload["lifetime_realised"] == "-135.8406927000"

    def test_a_date_key_survives_as_a_date_not_a_string(self, tmp_path: Path) -> None:
        """**The key is a ``date`` on both sides of the file.**

        MUTATION: return the key unconverted from ``load``.

        JSON has only string keys, so a loader that skipped
        ``date.fromisoformat`` would restore ``{"2026-09-08": ...}`` -- which
        compares unequal to every ``date`` a caller looks up with, and would
        read as "that day has no history" rather than as a type error.
        ``isinstance`` on the key is what separates the two.
        """
        path = tmp_path / "state.json"
        s.save(
            s.PersistedState(
                daily_history={date(2026, 9, 8): s.DayRecord(realised=D("1.5"), trades_count=1)}
            ),
            path,
        )

        loaded = s.load(path)

        assert loaded is not None
        (key,) = loaded.daily_history
        assert isinstance(key, date)
        assert key == date(2026, 9, 8)

    def test_trades_count_defaults_to_zero_on_a_ledger_without_one(self, tmp_path: Path) -> None:
        """The count is additive, and the day already on disk has none.

        MUTATION: make ``LedgerRecord.trades_count`` required.

        **DECLARED: a default of 0 here is a KNOWN UNDERSTATEMENT.** The live
        file's day really saw five closes. The count is correct only from the
        first day that begins after this ships, and that is documented on the
        field rather than left for someone to infer from a suspicious zero.
        """
        path = tmp_path / "state.json"
        path.write_text(LIVE_STATE_JSON, encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.ledger is not None
        assert loaded.ledger.trades_count == 0

    @pytest.mark.parametrize(
        ("history", "why"),
        [
            ({"not-a-date": {"realised": "1.0", "trades_count": 1}}, "the key is not a date"),
            ({"2026-09-08": {"realised": 1.0, "trades_count": 1}}, "realised is a JSON number"),
            ({"2026-09-08": {"trades_count": 1}}, "realised is missing"),
            ({"2026-09-08": {"realised": "1.0", "trades_count": -1}}, "a negative count"),
        ],
        ids=["bad_key", "float_money", "missing_realised", "negative_count"],
    )
    def test_a_corrupt_history_entry_raises_rather_than_defaulting(
        self, tmp_path: Path, history: dict[str, object], why: str
    ) -> None:
        """Corruption is REFUSED, never read as an empty day.

        MUTATION: wrap the history comprehension in a ``try`` that falls back to
        ``{}``.

        Each row fails through a different mechanism and all four must reach one
        type: a bad key raises ``ValueError`` from ``date.fromisoformat``, and
        the other three raise ``ValidationError`` from ``DayRecord`` -- money as
        a JSON number is the ``Money`` guard, a missing field and a negative
        count are pydantic's. ``load``'s ``except`` already names all three
        exception types, which is why this needed no new handling and why a
        future edit narrowing that clause fails here.
        """
        path = tmp_path / "state.json"
        path.write_text(
            json.dumps({"schema": 1, "pending": [], "ledger": None, "daily_history": history}),
            encoding="utf-8",
        )

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    def test_the_bound_is_stated_here_and_enforced_elsewhere(self) -> None:
        """The cap is a constant in this file and a prune in the domain.

        MUTATION: add ``max_length=MAX_DAILY_HISTORY`` to the field.

        Under it an overflow becomes a REFUSED SAVE -- and that save also
        carries the ledger and the pending set, so one day too many would stop a
        booking reaching disk. The wrong error direction, for the least
        important slice of the file. This asserts the store accepts an
        over-cap state, which is what says the enforcement is not here.
        """
        over_cap = {
            date(2020, 1, 1) + timedelta(days=n): s.DayRecord(realised=D("0"), trades_count=0)
            for n in range(s.MAX_DAILY_HISTORY + 1)
        }

        state = s.PersistedState(daily_history=over_cap)

        assert len(state.daily_history) == s.MAX_DAILY_HISTORY + 1
        assert s.MAX_DAILY_HISTORY == 400


class TestAgreementWithTheDomainsDaySummary:
    """The store's day type and the domain's must not drift apart.

    The same shape as ``TestFieldAgreementWithPendingPlacement`` above, and it
    lives here for the same reason: a disagreement means the store cannot hold
    what the domain will hand it, and a reader seeing THIS file fail is told
    the persistence layer is incomplete.

    **THE CONSTANT IS THE URGENT HALF, because it is DUPLICATED and the
    duplication is declared temporary.** ``core.portfolio`` states the cap and
    prunes to it; ``store`` states the same number again because ``core/`` may
    not import ``persistence/`` and importing the other way would invert the
    layering. ``core.portfolio.MAX_DAILY_HISTORY``'s own docstring promises
    that a test asserts the two agree -- this is it. When ``store.py`` is next
    authorised the collapse is one import and this assertion becomes trivially
    true, which is the intended end state rather than a reason to drop it.

    **WHY DRIFT WOULD BE SILENT.** Nothing composes the two numbers: the domain
    prunes with its own and the store merely documents its own, so a store
    lowered to 200 while the domain kept 400 would produce a file the loader
    accepts, a history the domain never trims to the documented bound, and no
    error anywhere -- only a comment that has quietly become false.

    **WHAT THIS DOES NOT CHECK**, since an overclaiming test name is a recorded
    defect class here (``M5f-088``, ``M5f-073``, ``M5h-045``):

    * **Types**, declined for the reason the sibling class records in full --
      the two machineries report the same declaration irreconcilably.
    * **Arity.** No ``== 2``: adding a field to BOTH types is legitimate.
    * **Semantics.** ``realised`` meaning two different things would pass.
    * **That the mapping between them is correct.** The mapping is the
      composition root's and does not exist yet; this pins only that a rename
      is not needed when it is written.
    """

    def test_the_two_day_types_carry_the_same_field_names(self) -> None:
        assert set(DaySummary.model_fields) == set(s.DayRecord.model_fields)

    def test_the_duplicated_cap_agrees_with_the_domains(self) -> None:
        assert CORE_MAX_DAILY_HISTORY == s.MAX_DAILY_HISTORY


# --------------------------------------------------------------------------
# The position record -- the owner's R1 and R2, at schema 2, and schema 3 from M5o H1
# --------------------------------------------------------------------------
def _position_record(**overrides: object) -> s.PositionRecord:
    """The position ``_record``'s placement opened, as we requested it."""
    fields: dict[str, object] = {
        "kind": "position",
        "symbol": "ETHUSDT",
        "entry_bar_time": BAR,
        "generation": 0,
        "quantity": D("0.72650000"),
        "entry_limit": D("2508.41000000"),
        "stop_loss": D("2458.25000000"),
        "take_profit": D("2608.74000000"),
        "protective_quantity": None,
        "entry_dust": D("0"),
        "settlement": "settled",
        "settlement_attempts": 0,
        "pending_booking": None,
        "sale_settlement_attempts": 0,
        "exited_quantity": D("0"),
        "exited_net_quote": D("0"),
        "booked_exit_order_ids": (),
        "exited_cost": D("0"),
        "pending_parts": (),
        "entry_fees": None,
    }
    fields.update(overrides)
    return s.PositionRecord(**fields)  # type: ignore[arg-type]


def _as_an_older_file(payload: dict[str, Any], version: int) -> dict[str, Any]:
    """A schema-5 payload shaped as the build of ``version`` wrote it (M5o P164).

    Schema 5 added ``saved_at`` and ``orphan_sales`` to the file, ``sale_settlement_attempts`` to
    each position record, and nested a booking's figures under ``settlement``; an older file
    carries none of that, and one that does is refused by the loader. Version 4 wrote the
    sale's figures flat. The caller deletes anything older that it also needs to remove.
    """
    payload["schema"] = version
    # Schema 12 (M5o P172, R-OI (6)) added the file's `fee_blocks`; no older build wrote it.
    payload.pop("fee_blocks", None)
    payload.pop("saved_at", None)
    payload.pop("orphan_sales", None)
    # Schema 7 (M5o P167) added the file's `dust_closes` and a position's `exited_cost`; no
    # older build wrote either, and an older file that carries them is refused.
    payload.pop("dust_closes", None)
    for entry in payload["positions"]:
        # Schema 8 (M5o P168) added a position's `pending_parts`; no older build wrote it.
        entry.pop("pending_parts", None)
        # Schema 9 (M5o P168, H3) added a position's `entry_fees`; no older build wrote it.
        entry.pop("entry_fees", None)
        # Schema 10 (M5o P170, H4) added a position's `protective_quantity`; no older build wrote it.
        entry.pop("protective_quantity", None)
        # Schema 11 (M5o P171, H4 step 3(d)) added a position's `entry_dust`; no older build wrote it.
        entry.pop("entry_dust", None)
        entry.pop("exited_cost", None)
        entry.pop("sale_settlement_attempts", None)
        # Schema 6 (M5o P166) added the three keys of a part-exited position; every older
        # build wrote none of them, and an older file that carries them is refused.
        for key in ("exited_quantity", "exited_net_quote", "booked_exit_order_ids"):
            entry.pop(key, None)
        booking = entry.get("pending_booking")
        if version == 4 and booking is not None:
            nested = booking.pop("settlement")
            booking.update(nested)
    return payload


class TestThePositionRecord:
    """One record per open position, requested values only, at schema 2.

    Nothing writes or reads one yet; this pins the shape, the round trip, the
    version rules and the validator before any writer depends on them.
    """

    def test_a_position_record_round_trips_exactly(self, tmp_path: Path) -> None:
        """The written entry, key by key, and then the loaded object.

        MUTATION: drop ``take_profit`` from ``_dump_position``. The payload
        assertion reads the written entry before anything loads it, so a
        dropped key fails as an assertion rather than as the load's refusal.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(positions=(_position_record(),))

        s.save(state, path)
        payload = json.loads(path.read_text(encoding="utf-8"))

        assert payload["positions"] == [
            {
                "kind": "position",
                "symbol": "ETHUSDT",
                "entry_bar_time": BAR.isoformat(),
                "generation": 0,
                "quantity": "0.72650000",
                "entry_limit": "2508.41000000",
                "stop_loss": "2458.25000000",
                "take_profit": "2608.74000000",
                "settlement": "settled",
                "settlement_attempts": 0,
                "pending_booking": None,
                "sale_settlement_attempts": 0,
                "exited_quantity": "0",
                "exited_net_quote": "0",
                "booked_exit_order_ids": [],
                "exited_cost": "0",
                "pending_parts": [],
                "entry_fees": None,
                # **OVERTURNED BY M5o P170 (H4, R-OI (2)), quoted.** Old: the dumped record had
                # no `protective_quantity` key; the P170 prompt names it as persisted (schema 10).
                "protective_quantity": None,
                # **OVERTURNED BY M5o P171 (H4 step 3(d), R-OI-1 (1)), quoted.** Old: the dumped
                # record had no `entry_dust` key; the P171 prompt names it persisted (schema 11).
                "entry_dust": "0",
            }
        ]
        loaded = s.load(path)
        assert loaded is not None
        assert loaded.model_copy(update={"saved_at": None}) == state

    def test_a_version_one_file_loads_with_no_positions(self, tmp_path: Path) -> None:
        """The live file's shape, at schema 1, loads with ``positions == ()``.

        MUTATION: read ``payload["positions"]`` rather than ``.get``. A
        version-1 file has no such key, so the read raises.
        """
        path = tmp_path / "state.json"
        path.write_text(LIVE_STATE_JSON, encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.positions == ()
        assert loaded.ledger == s.LedgerRecord(
            realised_pnl=D("2.2781952000"), pnl_date=date(2026, 9, 9), trades_count=0
        )

    def test_a_version_one_file_carrying_positions_is_corrupt(self, tmp_path: Path) -> None:
        """Schema 1 predates positions, so such a file is refused, never read past."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = _as_an_older_file(json.loads(path.read_text(encoding="utf-8")), 1)
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="schema-1 file carries 1 position"):
            s.load(path)

    def test_a_version_this_build_cannot_read_is_refused(self, tmp_path: Path) -> None:
        """A later build's file is refused rather than loaded and erased (``M5l-107``).

        MUTATION: accept any version. MUTATION: bump ``SCHEMA_VERSION`` to 9,
        which makes 10 readable. (This test said 9 until M5o H3 made 9 the current version,
        8 until M5o H5c made 8 the current version,
        7 until M5o H5b made 7 the current one, 6 until M5o H5 made 6 the current one, 5 until
        M5o H2b made 5 the current one, 4 until M5o H2 made 4 the current one, and 3 until M5o
        H1 made 3 the current one; the boundary moves with each bump.)
        """
        path = tmp_path / "state.json"
        # **OVERTURNED BY M5o P170 (H4, R-OI (2)), quoted.** Old: `{"schema": 10, ...}` and
        # `match="declares schema 10"`; schema 10 is the current version now, so the boundary
        # moves to 11, as it has with every bump.
        # **OVERTURNED AGAIN BY M5o P171 (R-OI-1 (1)), quoted.** Old: `{"schema": 11, ...}` and
        # `match="declares schema 11"`; schema 11 is the current version now, so it moves to 12.
        # **OVERTURNED AGAIN BY M5o P172 (R-OI (6)), quoted.** Old: `{"schema": 12, ...}` and
        # `match="declares schema 12"`; schema 12 is the current version now, so it moves to 13.
        path.write_text('{"schema": 13, "pending": [], "ledger": null}', encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="declares schema 13"):
            s.load(path)

    def test_two_position_records_for_one_symbol_are_refused(self) -> None:
        """MUTATION: remove the duplicate branch of ``_reject_conflicting_positions``."""
        with pytest.raises(ValidationError, match="position record"):
            s.PersistedState(positions=(_position_record(), _position_record()))

    def test_a_placement_beside_a_position_on_one_symbol_is_refused(self, tmp_path: Path) -> None:
        """Refused on construction, and through ``load`` as corruption.

        MUTATION: remove the placement branch of ``_reject_conflicting_positions``.
        """
        with pytest.raises(ValidationError, match="unresolved placement"):
            s.PersistedState(pending=(_record(),), positions=(_position_record(),))

        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        s.save(s.PersistedState(pending=(_record(),)), tmp_path / "pending.json")
        payload["pending"] = json.loads((tmp_path / "pending.json").read_text(encoding="utf-8"))[
            "pending"
        ]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="unresolved placement"):
            s.load(path)

    def test_a_close_beside_a_position_on_one_symbol_is_allowed(self, tmp_path: Path) -> None:
        """A pending CLOSE is the position being closed, so the pair is legitimate."""
        path = tmp_path / "state.json"
        state = s.PersistedState(pending=(_close_record(),), positions=(_position_record(),))

        s.save(state, path)

        loaded = s.load(path)
        assert loaded is not None
        assert loaded.model_copy(update={"saved_at": None}) == state

    def test_the_record_carries_only_requested_fields(self) -> None:
        """I2, pinned: the owner's R2 -- the record holds only requested values.

        MUTATION: add ``entry_fill_price`` to ``PositionRecord``. Any field the
        venue reports added here fails this, which is the point.
        """
        assert set(s.PositionRecord.model_fields) == {
            "kind",
            "symbol",
            "entry_bar_time",
            "generation",
            "quantity",
            "entry_limit",
            "stop_loss",
            "take_profit",
            # M5o H1, R-OD: process bookkeeping, not a venue-reported value. The
            # inclusion test was amended in the record's docstring (M5o-042).
            "settlement",
            "settlement_attempts",
            # M5o H2, R-OG: a sale owed to the books, which a restart must not forget.
            "pending_booking",
            # M5o H2b, R-OG-1 (a): the sale leg's failed reads, counted apart from the entry's.
            "sale_settlement_attempts",
            # M5o H5, R-OH: the parts of a position already sold, venue-reported and not
            # cheaply re-fetched, admitted by the record's annotated inclusion test.
            "exited_quantity",
            "exited_net_quote",
            "booked_exit_order_ids",
            # M5o H5b, R-OH-1 (1): the entry cost allocated to those parts, which a restart
            # cannot re-derive (it depends on the allocation order and the rounding).
            "exited_cost",
            # M5o H5c, R-OH-2 (1): the parts sold while the entry cost was unknown.
            "pending_parts",
            # M5o H3, R-OE: every commission the entry paid, venue-reported by the entry's fills
            # and not re-fetched at boot (the boot's order GET carries no fills).
            "entry_fees",
            # M5o P170, H4, R-OI (2): what the protective legs were REQUESTED for, a requested
            # value like the stop and the target. (Overturned, quoted: the set had no such key.)
            "protective_quantity",
            # M5o P171, H4 step 3(d), R-OI-1 (4): the residue, what the account holds beyond what
            # the protective legs cover. (Overturned, quoted: the set had no such key.)
            "entry_dust",
        }

    # -- schema 3, M5o H1: R-OD asks for a bump, a refusing loader and old-version tests ----
    def test_a_pending_settlement_record_round_trips(self, tmp_path: Path) -> None:
        """The state a restart must not forget, written and read back exactly.

        MUTATION: drop ``settlement_attempts`` from ``_dump_position``, or write
        ``"settled"`` for every record. The payload is read before anything loads
        it, so either fails as a wrong value and not as the load's refusal.
        """
        path = tmp_path / "state.json"
        record = _position_record(settlement="pending_settlement", settlement_attempts=3)

        s.save(s.PersistedState(positions=(record,)), path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert (entry["settlement"], entry["settlement_attempts"]) == ("pending_settlement", 3)
        loaded = s.load(path)
        assert loaded is not None and loaded.positions == (record,)

    def _version_two_payload(self, tmp_path: Path) -> tuple[Path, dict[str, object]]:
        """A schema-2 file as the build before H1 wrote it: no settlement keys at all."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = _as_an_older_file(json.loads(path.read_text(encoding="utf-8")), 2)
        for entry in payload["positions"]:
            del entry["settlement"]
            del entry["settlement_attempts"]
            del entry["pending_booking"]
        return path, payload

    def test_a_version_two_file_loads_with_every_position_settled(self, tmp_path: Path) -> None:
        """THE OLD VERSION LOADS (R-OD): the store on disk at schema 2 is not refused.

        A position written before the field existed owed no settlement, so it
        loads ``"settled"`` with zero attempts. MUTATION: remove the injected
        defaults in ``_load_positions`` (the record then lacks required keys and
        the file is refused as corrupt), or inject ``"pending_settlement"``.
        """
        path, payload = self._version_two_payload(tmp_path)
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert [(p.symbol, p.settlement, p.settlement_attempts) for p in loaded.positions] == [
            ("ETHUSDT", "settled", 0)
        ]
        assert loaded.schema_version == s.SCHEMA_VERSION

    def test_a_version_two_file_carrying_the_new_keys_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes a schema-2 record with schema-3 keys, so it is refused, not read past.

        MUTATION: delete the carried-keys branch of ``_load_positions``; the file
        then loads and the two keys are silently overwritten by the injected
        defaults.
        """
        path, payload = self._version_two_payload(tmp_path)
        payload["positions"][0]["settlement"] = "pending_settlement"  # type: ignore[index]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="schema-2 file carries a position record"):
            s.load(path)

    def test_a_version_three_record_that_lost_a_key_is_refused(self, tmp_path: Path) -> None:
        """At schema 3 both keys are required: a truncated record is not read as settled.

        MUTATION: inject the defaults at every version, which would read the
        truncated record as ``"settled"`` and pass.
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["positions"][0]["settlement"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="does not match the expected shape"):
            s.load(path)

    def test_an_unknown_settlement_value_is_refused(self) -> None:
        """The state is a closed set; a value no writer produces is not stored."""
        with pytest.raises(ValidationError):
            _position_record(settlement="settling")

    def test_the_readable_versions_are_exactly_one_through_twelve(self) -> None:
        """THE LOADER REFUSES UNKNOWN VERSIONS (R-OD), pinned from both sides.

        Together with the version-12 refusal above this is the whole boundary:
        everything this build wrote or could read, and nothing else. MUTATION:
        add 12 to ``_READABLE_SCHEMAS``. (Renamed at M5o P171: it said "one through ten" until
        schema 11 made its name false; at M5o P170: "one through nine" until schema 10 did;
        at M5o H3: "one through
        eight" until schema 9 made its name false; at M5o H5c: "one through
        seven" until schema 8 made its name false, "one through six" before that,
        "one through five" before that, "one through four" before that, and "one, two
        and three" before that.)
        """
        # **OVERTURNED BY M5o P170 (H4, R-OI (2)), quoted.** Old: `== (1, 2, 3, 4, 5, 6, 7, 8, 9)`.
        # **OVERTURNED AGAIN BY M5o P171 (R-OI-1 (1)), quoted.** Old: `== (1, ..., 10)`.
        # **OVERTURNED AGAIN BY M5o P172 (R-OI (6)), quoted.** Old: `== (1, ..., 11)`, and this
        # test was named `..._one_through_eleven` until schema 12 made that name false.
        assert s._READABLE_SCHEMAS == (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)

    def test_the_stored_values_are_the_enum_values(self) -> None:
        """The record stores strings and the domain holds an enum; they must agree.

        ``engine/modes.py`` writes ``EntrySettlementState.<member>.value`` into the
        record and compares the record's string with the same values, so a rename
        on one side only would round-trip as a refusal at boot. MUTATION: rename
        a member's value in ``core/enums.py``.
        """
        from typing import get_args

        from trading_bot.core.enums import EntrySettlementState

        stored = set(get_args(s.PositionRecord.model_fields["settlement"].annotation))
        assert stored == {member.value for member in EntrySettlementState}

    # -- schema 4, M5o H2 (R-OG): a sale owed to the books ---------------------------------
    @staticmethod
    def _booking(**overrides: object) -> s.PendingBookingRecord:
        """The sale of ``_position_record``'s ETHUSDT, as the venue reported it."""
        fields: dict[str, object] = {
            "order_id": "9876",
            "quantity": D("0.72650000"),
            "quote_total": D("1812.34500000"),
            "total_source": "venue",
            "settlement": s.SaleSettlementRecord(
                fee_amount=D("1.81234500"),
                fee_asset="USDT",
                filled_at=BAR,
                fill_count=2,
            ),
            "order_created_at": BAR,
        }
        fields.update(overrides)
        return s.PendingBookingRecord(**fields)  # type: ignore[arg-type]

    def test_a_pending_booking_round_trips_exactly(self, tmp_path: Path) -> None:
        """The sale's figures written key by key, then loaded: money as exact strings.

        MUTATION: drop ``fee_asset`` or write a money field as a JSON number. The
        payload is read before anything loads it, so either fails as a wrong value.
        """
        path = tmp_path / "state.json"
        record = _position_record(pending_booking=self._booking())

        s.save(s.PersistedState(positions=(record,)), path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert entry["pending_booking"] == {
            "order_id": "9876",
            "quantity": "0.72650000",
            "quote_total": "1812.34500000",
            "total_source": "venue",
            "settlement": {
                "fee_amount": "1.81234500",
                "fee_asset": "USDT",
                "filled_at": BAR.isoformat(),
                "fill_count": 2,
            },
            "order_created_at": BAR.isoformat(),
        }
        loaded = s.load(path)
        assert loaded is not None and loaded.positions == (record,)

    def test_a_booking_with_no_order_creation_time_round_trips(self, tmp_path: Path) -> None:
        """``order_created_at`` is nullable and stays null, not an epoch or a string."""
        path = tmp_path / "state.json"
        record = _position_record(pending_booking=self._booking(order_created_at=None))

        s.save(s.PersistedState(positions=(record,)), path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert entry["pending_booking"]["order_created_at"] is None
        loaded = s.load(path)
        assert loaded is not None and loaded.positions == (record,)

    def _version_three_payload(self, tmp_path: Path) -> tuple[Path, dict[str, object]]:
        """A schema-3 file as the build before H2 wrote it: no ``pending_booking`` key."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = _as_an_older_file(json.loads(path.read_text(encoding="utf-8")), 3)
        for entry in payload["positions"]:
            del entry["pending_booking"]
        return path, payload

    def test_a_version_three_file_loads_with_no_booking_owed(self, tmp_path: Path) -> None:
        """THE OLD VERSION LOADS (R-OD): a store written at schema 3 is not refused.

        A position written before the key existed owed no sale to the books.
        MUTATION: remove the injected ``None`` for version 3 in ``_load_positions``
        (the record then lacks a required key and the file is refused as corrupt),
        or make ``_READABLE_SCHEMAS`` drop 3.
        """
        path, payload = self._version_three_payload(tmp_path)
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert [(p.symbol, p.pending_booking) for p in loaded.positions] == [("ETHUSDT", None)]
        assert loaded.schema_version == s.SCHEMA_VERSION

    def test_a_version_three_file_carrying_the_key_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes a schema-3 record with a schema-4 key, so it is refused.

        MUTATION: delete the carried-key branch for versions 1 to 3; the file then
        loads and a SALE owed to the books is silently overwritten by the injected
        ``None``.
        """
        path, payload = self._version_three_payload(tmp_path)
        payload["positions"][0]["pending_booking"] = None  # type: ignore[index]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="schema-3 file carries a position record"):
            s.load(path)

    def test_a_version_four_record_that_lost_the_key_is_refused(self, tmp_path: Path) -> None:
        """At schema 4 the key is REQUIRED: a truncated record is not read as "nothing owed".

        MUTATION: inject ``None`` at every version, which would read the truncated
        record as having no sale owed and pass.
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["positions"][0]["pending_booking"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="does not match the expected shape"):
            s.load(path)

    def test_a_booking_names_one_of_the_two_total_sources(self) -> None:
        """The source is a closed set; a value no writer produces is not stored."""
        with pytest.raises(ValidationError):
            self._booking(total_source="estimate")

    def test_a_booking_must_cover_at_least_one_fill(self) -> None:
        with pytest.raises(ValidationError):
            self._booking(
                settlement=s.SaleSettlementRecord(
                    fee_amount=D("0"), fee_asset="USDT", filled_at=BAR, fill_count=0
                )
            )


def _orphan(**overrides: object) -> s.OrphanSaleRecord:
    """A sale of ours that no record accounted for, as the boot's listing found it."""
    fields: dict[str, object] = {
        "symbol": "ETHUSDT",
        "order_id": "5551",
        "client_order_id": "tb1-ETHUSDT-1786708800000-0-CL",
        "quantity": D("0.72650000"),
        "quote_total": D("1812.34500000"),
        "order_time": BAR,
        "recorded_at": BAR + timedelta(minutes=5),
    }
    fields.update(overrides)
    return s.OrphanSaleRecord(**fields)  # type: ignore[arg-type]


class TestSchemaSix:
    """M5o P166 (H5, R-OH): a position record remembers the parts of itself already sold."""

    @staticmethod
    def _sold(**overrides: object) -> s.PositionRecord:
        fields: dict[str, object] = {
            "quantity": D("0.02327000"),
            "exited_quantity": D("0.00387000"),
            "exited_net_quote": D("303.10459200"),
            "booked_exit_order_ids": ("7022204",),
            "exited_cost": D("314.06923312"),
        }
        fields.update(overrides)
        return _position_record(**fields)

    def test_a_record_that_sold_a_part_round_trips_exactly(self, tmp_path: Path) -> None:
        """The three fields are written key by key as exact strings and read back equal.

        `quantity` stays the whole entry that was requested. MUTATION: write money as a
        number; drop any one of the three from `_dump_position`; write the ids as a string.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(positions=(self._sold(),))

        s.save(state, path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert entry["quantity"] == "0.02327000"
        assert entry["exited_quantity"] == "0.00387000"
        assert entry["exited_net_quote"] == "303.10459200"
        assert entry["booked_exit_order_ids"] == ["7022204"]
        loaded = s.load(path)
        assert loaded is not None
        assert loaded.model_copy(update={"saved_at": None}) == state

    def test_a_version_five_file_loads_with_nothing_sold(self, tmp_path: Path) -> None:
        """No build before 6 wrote the keys, so an older record has sold nothing.

        MUTATION: stop supplying the defaults for version 5 (the record is refused as lacking
        a required key); supply a non-zero.
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 5  # a version-5 file keeps its schema-5 keys; only the schema-6 ones go
        payload.pop("dust_closes")  # a schema-7 key
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172)
        for entry in payload["positions"]:
            del entry["entry_dust"]  # a schema-11 key (M5o P171, H4 step 3(d))
            del entry["protective_quantity"]  # a schema-10 key (M5o P170, H4)
            del entry["entry_fees"]  # a schema-9 key (M5o P168, H3)
            del entry["pending_parts"]  # a schema-8 key (M5o P168)
            del entry["exited_cost"]  # a schema-7 key (M5o P167)
            for key in ("exited_quantity", "exited_net_quote", "booked_exit_order_ids"):
                del entry[key]
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        record = loaded.positions[0]
        assert record.exited_quantity == D("0")
        assert record.exited_net_quote == D("0")
        assert record.booked_exit_order_ids == ()

    def test_a_version_five_record_carrying_the_new_keys_is_corrupt(self, tmp_path: Path) -> None:
        """A shape no build writes is refused rather than read past a key.

        MUTATION: drop the schema-6 refusal for version 5 (a part already sold is ignored).
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(self._sold(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 5
        # The file and record keys that arrived at schema 7 are no part of this case: it is
        # a version-5 file carrying exactly the schema-6 keys.
        payload.pop("dust_closes")
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172)
        del payload["positions"][0]["exited_cost"]
        del payload["positions"][0]["pending_parts"]
        del payload["positions"][0]["entry_fees"]  # a schema-9 key (M5o P168, H3)
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 6"):
            s.load(path)

    @pytest.mark.parametrize(
        "key", ["exited_quantity", "exited_net_quote", "booked_exit_order_ids", "exited_cost"]
    )
    def test_a_version_six_record_that_lost_a_key_is_refused(
        self, tmp_path: Path, key: str
    ) -> None:
        """A truncated record raises rather than reading as "nothing sold" (which re-sells it).

        MUTATION: default the key in the model.
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["positions"][0][key]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"exited_quantity": D("0.02327000")},
            {"exited_quantity": D("0.03")},
            {"exited_quantity": D("0")},
            {"exited_quantity": D("0"), "booked_exit_order_ids": ()},
            {"exited_net_quote": D("0")},
            {"exited_net_quote": D("-1")},
            {"exited_cost": D("0")},
            {"exited_cost": D("-1")},
        ],
        ids=[
            "sold-all-of-it",
            "sold-more-than-requested",
            "ids-and-proceeds-without-a-part",
            "proceeds-without-a-part",
            "a-part-that-brought-in-nothing",
            "negative-proceeds",
            "a-part-that-carries-no-cost",
            "negative-cost",
        ],
    )
    def test_an_impossible_record_is_refused(self, overrides: dict[str, object]) -> None:
        """A position cannot have sold all it requested, nor a part with no order, nor an order with no part.

        MUTATION: drop any branch of `_check_exits`, or the `ge=0` on the proceeds.
        """
        with pytest.raises(ValidationError):
            self._sold(**overrides)


def _dust(**overrides: object) -> s.DustCloseRecord:
    """A remainder the bot closed as dust, as the executor records it (M5o P167, R-OH-1 (5))."""
    fields: dict[str, object] = {
        "symbol": "BTCUSDT",
        "entry_bar_time": BAR,
        "quantity": D("0.00000500"),
        "reason": "the remainder rounds to nothing on the lot step",
        "realised": D("-0.40000000"),
        "closed_at": BAR + timedelta(minutes=9),
    }
    fields.update(overrides)
    return s.DustCloseRecord(**fields)  # type: ignore[arg-type]


class TestSchemaSeven:
    """M5o P167 (H5b, R-OH-1): the cost allocated to the parts, and every dust close, survive a restart."""

    def test_the_cost_allocated_to_the_parts_round_trips_exactly(self, tmp_path: Path) -> None:
        """`exited_cost` is written as an exact string beside the other three and read back equal.

        MUTATION: drop it from `_dump_position`; write it as a number.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(positions=(TestSchemaSix._sold(),))

        s.save(state, path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert entry["exited_cost"] == "314.06923312"
        loaded = s.load(path)
        assert loaded is not None
        assert loaded.positions[0].exited_cost == D("314.06923312")
        assert loaded.model_copy(update={"saved_at": None}) == state

    def test_a_dust_close_is_persisted_and_reloaded_with_its_quantity_exact(
        self, tmp_path: Path
    ) -> None:
        """R-OH-1 (5): the dust is a quantity on disk, not only a log line. FIXTURE D.

        The quantity is written as the string `0.00000500` and reloaded as the same `Decimal`,
        trailing zeros and all. MUTATION: drop `dust_closes` from `_serialise` or from `load`
        (the list reloads empty); write the quantity as a number; prune the list.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(dust_closes=(_dust(), _dust(symbol="ETHUSDT")))

        s.save(state, path)
        payload = json.loads(path.read_text(encoding="utf-8"))

        assert payload["dust_closes"][0]["quantity"] == "0.00000500"
        assert payload["dust_closes"][0]["realised"] == "-0.40000000"
        loaded = s.load(path)
        assert loaded is not None
        assert [d.symbol for d in loaded.dust_closes] == ["BTCUSDT", "ETHUSDT"]
        assert loaded.dust_closes[0].quantity == D("0.00000500")
        assert str(loaded.dust_closes[0].quantity) == "0.00000500"
        assert loaded.model_copy(update={"saved_at": None}) == state

    @pytest.mark.parametrize("quantity", [D("0"), D("-0.00000500")], ids=["zero", "negative"])
    def test_a_dust_close_of_nothing_is_refused(self, quantity: Decimal) -> None:
        """A dust close records base that WAS left; nothing left is not a close. MUTATION: drop `gt=0`."""
        with pytest.raises(ValidationError):
            _dust(quantity=quantity)

    def _version_six(self, tmp_path: Path, record: s.PositionRecord) -> Path:
        """A schema-6 file as the build before H5b wrote it: no `exited_cost`, no `dust_closes`."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(record,)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 6
        payload.pop("dust_closes")
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172)
        for entry in payload["positions"]:
            entry.pop("exited_cost")
            entry.pop("pending_parts")  # a schema-8 key (M5o P168)
            entry.pop("entry_fees")  # a schema-9 key (M5o P168, H3)
            entry.pop("protective_quantity")  # a schema-10 key (M5o P170, H4)
            entry.pop("entry_dust")  # a schema-11 key (M5o P171, H4 step 3(d))
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_a_version_six_file_loads_with_no_cost_allocated_and_no_dust(
        self, tmp_path: Path
    ) -> None:
        """THE OLD VERSION LOADS (R-OD): a schema-6 position that sold nothing is not refused.

        MUTATION: stop supplying `exited_cost` for version 6 (the record is refused as lacking
        a required key); supply a non-zero cost; drop `dust_closes`'s default.
        """
        path = self._version_six(tmp_path, _position_record())

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.schema_version == s.SCHEMA_VERSION
        assert loaded.positions[0].exited_cost == D("0")
        assert loaded.dust_closes == ()

    def test_a_version_six_record_that_sold_a_part_is_refused_and_not_guessed(
        self, tmp_path: Path
    ) -> None:
        """It was written under the ACCUMULATED basis, which allocated no cost to the part.

        Reading it under allocation would invent the cost, so the file is refused and the
        message names the symbol and the way out. MUTATION: drop the refusal (the record
        loads with a zero cost allocated to a part that was sold, and the remainder is then
        charged the whole entry cost).
        """
        path = self._version_six(tmp_path, TestSchemaSix._sold())

        with pytest.raises(s.StoreCorruptError, match="accumulated cost basis"):
            s.load(path)

    def test_a_version_six_record_carrying_exited_cost_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes a schema-6 record with a schema-7 key. MUTATION: drop the carried-keys branch."""
        path = self._version_six(tmp_path, _position_record())
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["positions"][0]["exited_cost"] = "1"
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 7"):
            s.load(path)

    def test_a_version_six_file_carrying_dust_closes_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes a schema-6 file with the dust list. MUTATION: drop the file-key refusal."""
        path = self._version_six(tmp_path, _position_record())
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["dust_closes"] = []
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 7"):
            s.load(path)


class TestSchemaEight:
    """M5o P168 (H5c, R-OH-2 (1)): the parts sold while the entry cost was unknown survive a restart."""

    @staticmethod
    def _pending(**overrides: object) -> s.PositionRecord:
        fields: dict[str, object] = {
            "quantity": D("0.03000000"),
            "exited_quantity": D("0.01000000"),
            "exited_net_quote": D("779.22000000"),
            "booked_exit_order_ids": ("A1",),
            "exited_cost": D("0"),
            "pending_parts": (
                s.PendingPartRecord(
                    order_id="A1", quantity=D("0.01000000"), net_quote=D("779.22000000")
                ),
            ),
        }
        fields.update(overrides)
        return _position_record(**fields)

    def test_a_pending_part_round_trips_exactly(self, tmp_path: Path) -> None:
        """Written as exact strings, key by key, and read back equal.

        MUTATION: drop `pending_parts` from `_dump_position` (a restart forgets a sold part);
        write the money as numbers; drop the loader's conversion of the entries.
        """
        path = tmp_path / "state.json"
        state = s.PersistedState(positions=(self._pending(),))

        s.save(state, path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert entry["pending_parts"] == [
            {"order_id": "A1", "quantity": "0.01000000", "net_quote": "779.22000000"}
        ]
        loaded = s.load(path)
        assert loaded is not None
        assert loaded.model_copy(update={"saved_at": None}) == state

    def _version_seven(self, tmp_path: Path) -> tuple[Path, dict[str, Any]]:
        """A schema-7 file as the build before H5c wrote it: no `pending_parts`."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 7
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172)
        for entry in payload["positions"]:
            entry.pop("pending_parts")
            entry.pop("entry_fees")  # a schema-9 key (M5o P168, H3)
            entry.pop("protective_quantity")  # a schema-10 key (M5o P170, H4)
            entry.pop("entry_dust")  # a schema-11 key (M5o P171, H4 step 3(d))
        return path, payload

    def test_a_version_seven_file_loads_with_nothing_pending(self, tmp_path: Path) -> None:
        """THE OLD VERSION LOADS (R-OD). MUTATION: stop supplying `()` for version 7 (refused as
        lacking a required key); supply a pending part."""
        path, payload = self._version_seven(tmp_path)
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.schema_version == s.SCHEMA_VERSION
        assert loaded.positions[0].pending_parts == ()

    def test_a_version_seven_record_carrying_pending_parts_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes a schema-7 record with a schema-8 key. MUTATION: drop the carried-keys branch."""
        path, payload = self._version_seven(tmp_path)
        payload["positions"][0]["pending_parts"] = []
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 8"):
            s.load(path)

    def test_a_version_eight_record_that_lost_the_key_is_refused(self, tmp_path: Path) -> None:
        """A truncated record raises rather than reading as "nothing pending". MUTATION: default the key."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["positions"][0]["pending_parts"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"pending_parts": (), "exited_cost": D("0")},
            {
                "pending_parts": (
                    s.PendingPartRecord(
                        order_id="OTHER", quantity=D("0.01"), net_quote=D("779.22000000")
                    ),
                )
            },
            {
                "pending_parts": (
                    s.PendingPartRecord(
                        order_id="A1", quantity=D("0.02000000"), net_quote=D("779.22000000")
                    ),
                )
            },
        ],
        ids=[
            "a-part-with-neither-a-cost-nor-a-pending-entry",
            "an-order-id-not-booked",
            "more-pending-than-sold",
        ],
    )
    def test_an_impossible_pending_record_is_refused(self, overrides: dict[str, object]) -> None:
        """A part has a cost share or waits for one; a pending part is a booked part, and no more than was sold.

        MUTATION: drop any branch of `_check_exits`.
        """
        with pytest.raises(ValidationError):
            self._pending(**overrides)


class TestSchemaNine:
    """M5o P168 (H3, R-OE): the entry's commissions, each beside its asset, survive a restart.

    `null` is "never recorded" (the position books gross and says so) and an empty list is
    "recorded, and there was none"; the two are different facts and the record keeps them apart.
    """

    @staticmethod
    def _fees() -> tuple[s.FeeRecord, ...]:
        return (
            s.FeeRecord(amount=D("2.40000000"), asset="USDT"),
            s.FeeRecord(amount=D("0.00003000"), asset="BTC"),
        )

    def test_a_fee_round_trips_exactly_with_its_asset(self, tmp_path: Path) -> None:
        """MUTATION: drop `entry_fees` from `_dump_position` (a restart books gross of a netted
        fee); write the amount without its asset; round the amount through a float."""
        path = tmp_path / "state.json"
        s.save(
            s.PersistedState(positions=(_position_record(entry_fees=self._fees()),)),
            path,
        )

        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]
        loaded = s.load(path)

        assert entry["entry_fees"] == [
            {"amount": "2.40000000", "asset": "USDT"},
            {"amount": "0.00003000", "asset": "BTC"},
        ]
        assert loaded is not None
        assert loaded.positions[0].entry_fees == self._fees()

    def test_never_recorded_and_recorded_none_are_different_on_disk(self, tmp_path: Path) -> None:
        """`null` and `[]` survive a round trip as themselves. MUTATION: dump `None` as `[]`, or
        load `[]` as `None`."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(entry_fees=None),)), path)
        unrecorded = s.load(path)
        s.save(s.PersistedState(positions=(_position_record(entry_fees=()),)), path)
        none_paid = s.load(path)

        assert unrecorded is not None
        assert unrecorded.positions[0].entry_fees is None
        assert none_paid is not None
        assert none_paid.positions[0].entry_fees == ()

    def _version_eight(self, tmp_path: Path) -> tuple[Path, dict[str, Any]]:
        """A schema-8 file as the build before H3 wrote it: no `entry_fees`."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 8
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172)
        for entry in payload["positions"]:
            entry.pop("entry_fees")
            entry.pop("protective_quantity")  # a schema-10 key (M5o P170, H4)
            entry.pop("entry_dust")  # a schema-11 key (M5o P171, H4 step 3(d))
        return path, payload

    def test_a_version_eight_file_loads_with_the_fees_never_recorded(self, tmp_path: Path) -> None:
        """THE OLD VERSION LOADS (R-OD), as `None`, not as an empty list.

        MUTATION: supply `()` (the position would claim the entry paid no commission); stop
        supplying the key (refused as lacking a required key).
        """
        path, payload = self._version_eight(tmp_path)
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.schema_version == s.SCHEMA_VERSION
        assert loaded.positions[0].entry_fees is None

    def test_a_version_eight_record_carrying_entry_fees_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes a schema-8 record with a schema-9 key. MUTATION: drop the carried-keys branch."""
        path, payload = self._version_eight(tmp_path)
        payload["positions"][0]["entry_fees"] = []
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 9"):
            s.load(path)

    def test_a_version_nine_record_that_lost_the_key_is_refused(self, tmp_path: Path) -> None:
        """A truncated record raises rather than reading as "never recorded". MUTATION: default the key."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["positions"][0]["entry_fees"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError):
            s.load(path)

    def test_a_fee_with_no_asset_or_a_negative_amount_is_refused(self) -> None:
        """An amount with no asset is not a thing this module stores. MUTATION: drop either bound."""
        with pytest.raises(ValidationError):
            s.FeeRecord(amount=D("1"), asset="")
        with pytest.raises(ValidationError):
            s.FeeRecord(amount=D("-0.1"), asset="USDT")


class TestAToolsSaveCarriesTheWatermark:
    """M5o P166 (R-OG-3): only the bot's own writer advances `saved_at`; a tool carries it through."""

    def test_a_save_that_keeps_the_watermark_writes_the_states_own_saved_at(
        self, tmp_path: Path
    ) -> None:
        """The state's `saved_at` is written as it stands, with the clock far past it.

        MUTATION: ignore the flag and stamp (the watermark moves past the downtime a tool ran
        in, and a sale the bot made and never persisted falls before the next boot's window).
        """
        from freezegun import freeze_time

        path = tmp_path / "state.json"
        watermark = datetime(2026, 11, 3, 9, 30, tzinfo=timezone.utc)

        with freeze_time("2026-11-03T12:00:00+00:00"):
            s.save(s.PersistedState(saved_at=watermark), path, keep_saved_at=True)

        loaded = s.load(path)
        assert loaded is not None
        assert loaded.saved_at == watermark
        assert json.loads(path.read_text(encoding="utf-8"))["saved_at"] == watermark.isoformat()

    def test_a_file_with_no_watermark_keeps_none_and_is_not_given_one(self, tmp_path: Path) -> None:
        """A state that carries no `saved_at` stays without one under the flag.

        An invented time would be a window the boot trusts and nobody measured; `None` is the
        file the boot skips once. MUTATION: stamp when the value is `None`.
        """
        from freezegun import freeze_time

        path = tmp_path / "state.json"

        with freeze_time("2026-11-03T12:00:00+00:00"):
            s.save(s.PersistedState(), path, keep_saved_at=True)

        assert json.loads(path.read_text(encoding="utf-8"))["saved_at"] is None
        loaded = s.load(path)
        assert loaded is not None and loaded.saved_at is None

    def test_the_default_save_still_stamps_and_the_flag_cannot_be_passed_by_position(
        self, tmp_path: Path
    ) -> None:
        """The bot's own saves are unchanged, and the flag is keyword-only.

        MUTATION: make the flag default true (every save of the bot stops advancing the
        watermark); drop the `*` (a positional `True` would carry it by accident).
        """
        from freezegun import freeze_time

        path = tmp_path / "state.json"
        watermark = datetime(2026, 11, 3, 9, 30, tzinfo=timezone.utc)

        with freeze_time("2026-11-03T12:00:00+00:00"):
            s.save(s.PersistedState(saved_at=watermark), path)
            loaded = s.load(path)
            assert loaded is not None
            assert loaded.saved_at == datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
            with pytest.raises(TypeError):
                s.save(s.PersistedState(saved_at=watermark), path, True)  # type: ignore[misc]


class TestSchemaFive:
    """M5o P164 (H2b, R-OG-1): `saved_at`, `orphan_sales`, `sale_settlement_attempts`, the reshaped booking."""

    def test_save_stamps_the_time_and_a_callers_value_is_overwritten(self, tmp_path: Path) -> None:
        """The boot's listing starts from this instant, so no caller may hand one in.

        MUTATION: keep the state's own `saved_at` (a stale or invented time would move the
        window); or stamp a naive time.
        """
        from freezegun import freeze_time

        path = tmp_path / "state.json"
        stale = datetime(2020, 1, 1, tzinfo=timezone.utc)

        with freeze_time("2026-11-03T12:00:00+00:00"):
            s.save(s.PersistedState(saved_at=stale), path)

        loaded = s.load(path)
        assert loaded is not None
        assert loaded.saved_at == datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        assert loaded.saved_at is not None and loaded.saved_at.tzinfo is not None

    def test_an_orphan_sale_round_trips_exactly(self, tmp_path: Path) -> None:
        """Written key by key as exact strings, then loaded equal. MUTATION: write money as a number."""
        path = tmp_path / "state.json"
        orphan = _orphan()

        s.save(s.PersistedState(orphan_sales=(orphan,)), path)
        entry = json.loads(path.read_text(encoding="utf-8"))["orphan_sales"][0]

        assert entry == {
            "symbol": "ETHUSDT",
            "order_id": "5551",
            "client_order_id": "tb1-ETHUSDT-1786708800000-0-CL",
            "quantity": "0.72650000",
            "quote_total": "1812.34500000",
            "order_time": BAR.isoformat(),
            "recorded_at": (BAR + timedelta(minutes=5)).isoformat(),
        }
        loaded = s.load(path)
        assert loaded is not None and loaded.orphan_sales == (orphan,)

    def test_an_orphan_the_venue_never_priced_keeps_a_null_total(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(orphan_sales=(_orphan(quote_total=None),)), path)

        entry = json.loads(path.read_text(encoding="utf-8"))["orphan_sales"][0]

        assert entry["quote_total"] is None
        loaded = s.load(path)
        assert loaded is not None and loaded.orphan_sales[0].quote_total is None

    def test_an_unmeasured_sale_round_trips_with_nulls_and_not_zeros(self, tmp_path: Path) -> None:
        """R-OG-1 (a): no settlement, and no total when the venue gave none.

        MUTATION: write an empty settlement or a zero fee for an unmeasured sale (a fee of
        zero would be booked).
        """
        path = tmp_path / "state.json"
        booking = s.PendingBookingRecord(
            order_id="9876",
            quantity=D("0.72650000"),
            quote_total=None,
            total_source=None,
            settlement=None,
            order_created_at=None,
        )
        record = _position_record(pending_booking=booking, sale_settlement_attempts=3)

        s.save(s.PersistedState(positions=(record,)), path)
        entry = json.loads(path.read_text(encoding="utf-8"))["positions"][0]

        assert entry["pending_booking"] == {
            "order_id": "9876",
            "quantity": "0.72650000",
            "quote_total": None,
            "total_source": None,
            "settlement": None,
            "order_created_at": None,
        }
        assert entry["sale_settlement_attempts"] == 3
        loaded = s.load(path)
        assert loaded is not None and loaded.positions == (record,)

    def _version_four_payload(self, tmp_path: Path) -> tuple[Path, dict[str, Any]]:
        """A schema-4 file as the build before H2b wrote it: flat figures, no schema-5 key."""
        path = tmp_path / "state.json"
        s.save(
            s.PersistedState(
                positions=(_position_record(pending_booking=TestThePositionRecord._booking()),)
            ),
            path,
        )
        payload = _as_an_older_file(json.loads(path.read_text(encoding="utf-8")), 4)
        return path, payload

    def test_a_version_four_booking_loads_into_the_new_shape_measured(self, tmp_path: Path) -> None:
        """THE OLD VERSION LOADS (R-OD): a sale recorded at schema 4 had its figures, so it is MEASURED.

        MUTATION: drop `_upgrade_booking` (the flat keys are unknown to the new model and the
        file is refused as corrupt), or map it to an unmeasured sale (a fee already known would
        be read again).
        """
        path, payload = self._version_four_payload(tmp_path)
        assert payload["positions"][0]["pending_booking"]["fee_asset"] == "USDT"  # flat, as v4
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        booking = loaded.positions[0].pending_booking
        assert booking == TestThePositionRecord._booking()
        assert booking is not None and booking.settlement is not None
        assert loaded.positions[0].sale_settlement_attempts == 0
        assert loaded.saved_at is None and loaded.orphan_sales == ()
        assert loaded.schema_version == s.SCHEMA_VERSION

    @pytest.mark.parametrize("version", [1, 2, 3, 4])
    def test_an_older_file_carrying_a_schema_five_file_key_is_corrupt(
        self, tmp_path: Path, version: int
    ) -> None:
        """No build writes `saved_at` or `orphan_sales` before schema 5, so it is refused.

        MUTATION: delete the carried-keys check in `load`; the keys are then read past and an
        orphan sale held for the operator is erased at the next whole-file save.
        """
        path = tmp_path / "state.json"
        payload = _as_an_older_file(
            json.loads(_save_and_read(tmp_path, s.PersistedState())), version
        )
        payload["orphan_sales"] = []
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 5"):
            s.load(path)

    @pytest.mark.parametrize("version", [2, 3, 4])
    def test_an_older_position_carrying_the_sale_attempts_is_corrupt(
        self, tmp_path: Path, version: int
    ) -> None:
        """MUTATION: delete the schema-5 key branch of `_load_positions`.

        Versions 2 to 4 only: a schema-1 file with ANY position is refused earlier, by the
        rule above it, and that refusal is tested on its own.
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = _as_an_older_file(json.loads(path.read_text(encoding="utf-8")), version)
        if version < 4:
            for entry in payload["positions"]:
                del entry["pending_booking"]
        if version == 2:
            for entry in payload["positions"]:
                del entry["settlement"]
                del entry["settlement_attempts"]
        payload["positions"][0]["sale_settlement_attempts"] = 2
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="that key arrived at schema 5"):
            s.load(path)

    def test_a_version_four_booking_that_already_carries_a_settlement_is_corrupt(
        self, tmp_path: Path
    ) -> None:
        """A schema-4 booking with the schema-5 nested key is a shape no build writes."""
        path, payload = self._version_four_payload(tmp_path)
        payload["positions"][0]["pending_booking"]["settlement"] = None
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(
            s.StoreCorruptError, match="carries a pending booking with 'settlement'"
        ):
            s.load(path)

    def test_a_version_five_position_that_lost_the_sale_attempts_is_refused(
        self, tmp_path: Path
    ) -> None:
        """At schema 5 the key is REQUIRED. MUTATION: inject `0` at every version."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["positions"][0]["sale_settlement_attempts"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="does not match the expected shape"):
            s.load(path)


def _save_and_read(tmp_path: Path, state: s.PersistedState) -> str:
    """The text of a freshly saved state, for a test that rewrites it as an older file."""
    path = tmp_path / "fresh.json"
    s.save(state, path)
    return path.read_text(encoding="utf-8")
