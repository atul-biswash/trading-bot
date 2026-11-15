"""A crash-survivable store for the facts the venue cannot answer.

**THE COMPOSITION ROOT IS THE ONLY CALLER, and a test enforces that rather
than this sentence.** ``engine/modes.py`` reads the store at boot and writes it
through a callable it injects into ``OrderExecutor``; ``execution/`` imports
nothing from here, so the executor gains no outer-to-outer edge.
``TestOnlyTheCompositionRootMayImportTheStore`` pins both halves.

**This paragraph asserted the OPPOSITE until M5h's maintenance commit.** It
read *"NOTHING IMPORTS THIS FROM OUTSIDE THIS PACKAGE ... The store exists, is
tested, and has no caller"*, and survived on disk through both commits that
falsified it, because each was authorised to change the wiring and not this
file. That is worth recording rather than quietly correcting: a docstring
outliving its fact is this project's recorded recurring defect, and here the
mechanism was an AUTHORISATION BOUNDARY running between a fact and the prose
describing it -- which is a mechanism no gate, grep or review can see, since
both halves were individually correct at the moment they were written.

**NO PORT IS DECLARED, and finding GG is why.** A persistence port would have
exactly one implementation and one caller -- the composition root -- for the
whole of this milestone. GG records what that costs: ``approve`` sat on a port
with no production caller for two milestones, "accumulating the P2 gap that
made deleting it a prerequisite rather than a tidy-up". A concrete module is
promotable to a port the day a second implementation is real; an unearned
declaration is debt from the day it lands. :func:`load` and :func:`save` take
a ``path`` with a default, exactly as ``instance_lock.acquire`` takes
``DEFAULT_LOCK_PATH`` -- this project's worked example of a concrete module
that is testable without an abstraction, and no fake is needed either way.

This module's own tests pass a ``tmp_path``. The COMPOSITION tests in
``test_modes.py`` do not, deliberately: they exercise the DEFAULT path under an
autouse ``chdir``, because the default is what production uses and a test that
passed an explicit path would leave the default itself unexercised. This
paragraph read *"every test passes a ``tmp_path``"* until those tests existed.

**WHAT IT HOLDS: exactly what the venue cannot answer, and nothing
derivable.** The inclusion test is ``PendingPlacement``'s own line -- *"Every
field is something WE REQUESTED, never something the venue reported."* A
persisted fact that goes stale is worse than an absent one, so anything the
venue can be asked at boot is asked at boot:

* **The pending placement set** -- the seven fields ``PendingPlacement``
  carries and no more. When the list did not land, the venue holds no evidence
  the attempt was ever made; that is the whole of what cannot be re-derived.
* **The ledger** -- ``realised_pnl`` and ``pnl_date`` TOGETHER. No trade-history
  method is declared on the port, and attributing P&L needs entry prices of
  positions that no longer exist.
* **A ``schema`` integer**, so the shape can grow additively. ``CLOSE`` will
  need a pending record of a different shape; this is what lets it arrive
  without invalidating a file already on disk.

**What it does NOT hold, each for a stated reason.** No ``Position``: a live
list's economics are venue-derivable, MEASURED -- a captured ``allOrderList``
payload carries populated leg identity triples for a LIVE list -- and a
persisted position the venue has since closed makes ``has_position`` true for
nothing. No ``free_quote``, ``unmanaged_holdings`` or ``blocked_symbols``: all
three are computed at boot from one ``get_balances`` and one
``get_all_order_lists``. No ``cooldown_until``: ``start_cooldown`` has zero
callers, so its schema would be written against assumptions the milestone that
gives it a writer has not made. **No fill price of any kind** -- entry or exit
-- because booking is piece 2's and its source is not ruled.

**ANNOTATED AT M5l P78 (C28): "No ``Position``" ABOVE IS SUPERSEDED BY THE
PROJECT OWNER'S R1, AND THE LIST OF WHAT IT HOLDS GAINS A FOURTH ENTRY.** R1:
persist what we requested per open position, and reconcile each record against
the venue at boot. So the store now also holds:

* **The open positions** -- :class:`PositionRecord`, one per open position,
  carrying the seven requested fields ``PendingRecord`` carries and no more.
  The owner's R2: the record holds only requested values. The inclusion test
  is unchanged.

The two grounds above part company. *"a live list's economics are
venue-derivable"* still holds, and it is why nothing the venue reports is
stored: the entry's fill is re-fetched at boot (R2). *"a persisted position
the venue has since closed makes ``has_position`` true for nothing"* is
answered by resolution rather than by absence: boot resolves every record
against the venue before anything reads ``has_position`` (R1). **What
survives:** the inclusion test, and every other exclusion in the paragraph
above, the fill price among them. **Nothing writes or reads a
:class:`PositionRecord` yet**: the writers and the boot step are later
commits, and this sentence goes false when the first of them lands.

(ANNOTATED AT M5l P83, C33: it went false at C30, whose two writers put one
record per open position into every save, and at C32a, whose boot reads and
resolves each one. What survives: the inclusion test, and that no fill price
is stored.)

**THE LEDGER IS ABSENT, NOT ZERO, UNTIL A FIRST ACCRUAL, and the distinction
is load-bearing.** Absent means *nothing has ever been booked*; ``0`` would
mean *accruals netted to zero*. Those are different facts and a reader acting
on the second when the first is true would take "the ledger says zero" as
authority. This is the ``Position.protection`` lock applied to a new field --
*"A default should be the value most likely to be NOTICED when wrong; this is
the value least likely to be"* -- and the ``RiskAssessment.stage`` discipline
of required-but-nullable, so every state says something deliberately.

**MONEY CROSSES AS A STRING, AND THE ADMISSIBLE SET IS A WHITELIST.** Every
``Decimal`` is written as its ``str`` and read back through pydantic's exact
string coercion, which is the boundary the log sink already operates --
``JsonFormatter`` serialises with ``default=str``, so a ``Decimal`` reaches a
log line as ``"50.000"``, exact and never a float. ``CLAUDE.md`` states the
rule that follows and this module obeys it: *"only ``str``, ``int``,
``float``, ``bool``, ``None`` and ``Decimal`` may cross ``extra=``
unconverted. Everything else is converted at the call site -- an enum by
``.value``, a ``datetime`` by ``.isoformat()``."* There is no catch-all here.
Each type is dumped by a named function, because ``default=str`` is precisely
what lets an unrecognised object land as its ``repr`` and produce a
plausible-looking file with no error.

**A ``float`` is REFUSED, not converted.** Every money field is ``Money``, so
the ``_reject_float`` validator runs on load as it does everywhere else in the
domain. A file hand-edited to carry a JSON number rather than a string is a
corrupt file and says so.

**THE WRITE IS ATOMIC AND IS fsync'd AT BOTH SITES.** Temp file in the same
directory, ``flush``, ``os.fsync``, ``os.replace``. ``os.replace`` alone
survives process death; ``fsync`` additionally survives machine crash and
power loss. The frequency argument is what decides it rather than the latency:
at most one write per entry signal and one per position close -- run 5
produced ONE entry in three hours -- so the measured cost of 41.562 ms median
with ``fsync`` on this repository's volume, against 0.326 ms without, is
nearly free at that rate, while the alternative is an order list resting at
the venue with no record of it and no bound on how long that lasts.

**A CORRUPT FILE RAISES; IT DOES NOT READ AS EMPTY.** A store that silently
returns an empty state when it cannot parse is indistinguishable from no store
at all, which is the exact failure it exists to prevent -- and it would
manifest as the bot quietly forgetting a pending placement rather than as an
error anyone sees. A MISSING file is a different answer and returns ``None``:
no store yet is a normal first-boot state, and conflating the two would make a
first boot look like corruption.

**TWO RECORDS FOR ONE SYMBOL IS CORRUPTION, NOT A LATER-WINS OVERWRITE.** The
executor keys ``_pending`` by symbol, so a restored duplicate would COLLAPSE on
the way in and one record would vanish silently -- and the vanished one may be
the placement that actually landed, leaving an order list resting at the venue
with nothing tracking it. That is precisely the unbounded state this store
exists to close, reached through the restore path. So :class:`PersistedState`
refuses it and :func:`load` reports :class:`StoreCorruptError`, which stops the
boot with the file preserved for an operator to read.

**THE TRIGGER IS UNREACHABLE FROM OUR OWN WRITER, and that is recorded here so
a later reader does not delete the guard as dead.** Three of the four write
sites pass ``tuple(self._pending.values())`` -- a symbol-keyed dict, so a
duplicate is structurally impossible. The fourth, in ``OrderExecutor.dispatch``,
passes ``(*self._pending.values(), record)`` and appends a record the dict did
not supply; what prevents a duplicate THERE is the pending guard that refuses a
signal whose symbol is already in ``_pending``, forty-odd lines earlier. So one
route is barred structurally and one behaviourally, and only the second could
be reopened by an edit that looks unrelated. A hand-edited file is the only
route that reaches this today.
"""

from __future__ import annotations

import contextlib
import json
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from trading_bot.core.exceptions import TradingBotError
from trading_bot.core.models import Money
from trading_bot.utils.helpers import utc_now

__all__ = [
    "DEFAULT_STORE_PATH",
    "MAX_DAILY_HISTORY",
    "SCHEMA_VERSION",
    "DayRecord",
    "DustCloseRecord",
    "FeeBlockRecord",
    "FeeRecord",
    "LedgerRecord",
    "OrphanSaleRecord",
    "PendingBookingRecord",
    "PendingCloseRecord",
    "PendingPartRecord",
    "PendingRecord",
    "PersistedState",
    "PositionRecord",
    "SaleSettlementRecord",
    "StoreCorruptError",
    "load",
    "save",
]

#: Under ``data/``, which ``.gitignore`` covers with ``data/*`` and
#: ``!data/.gitkeep``. A run artefact, like the log: it is NOT tracked, and it
#: does not solve the problem that nothing notices a run happened.
DEFAULT_STORE_PATH = Path("data/state.json")

#: Bumped only when a shape change cannot be read by the previous version.
#: Adding an optional key is additive and does not move it.
#:
#: **BUMPED TO 2 AT M5l P78 (C28), by the project owner's Q1(a), for a key the
#: previous version COULD read.** ``positions`` is additive, and a version-1
#: build would load a file carrying it -- and then erase it on its next
#: whole-file save, because :func:`load` reads named keys and ignores the rest
#: (``M5l-107``). So the rule above gains a second trigger: a shape a previous
#: build would read and then silently lose. This build reads every version in
#: :data:`_READABLE_SCHEMAS`, 1 as well as 2.
#:
#: **BUMPED TO 3 AT M5o P161 (H1), by the owner's R-OD, for two keys a version-2
#: build would read and then lose.** A position record gains ``settlement`` and
#: ``settlement_attempts``; a version-2 build loads a file carrying them (it
#: reads named keys and ignores the rest) and erases them at its next whole-file
#: save, which is the second trigger above. R-OD requires the bump, a loader that
#: refuses an unknown version, and tests loading the old one: :func:`load`
#: reads 1, 2 and 3, refuses everything else, and refuses a version-1 or -2 file
#: whose position records already carry the new keys, since no build writes that
#: shape.
#:
#: **BUMPED TO 4 AT M5o P163 (H2), by the same rule and for the same reason.** A
#: position record gains ``pending_booking`` (R-OG: a sale that happened and cannot
#: be booked yet); a version-3 build would load a file carrying it, ignore it, and
#: erase it at its next whole-file save -- losing a sale from the books. :func:`load`
#: reads 1, 2, 3 and 4, refuses everything else, and refuses a version-1, -2 or -3 file
#: whose position records already carry the new key.
#:
#: **BUMPED TO 5 AT M5o P164 (H2b), by the same rule and for the same reason.** The file
#: gains ``saved_at`` (the time of the last write, which R-OG-1 (b)'s boot listing
#: starts from) and ``orphan_sales`` (sales of ours that no record accounted for); a
#: position record gains ``sale_settlement_attempts``; and a pending booking is
#: reshaped so the sale's own fills may be unmeasured (``settlement`` nullable). A
#: version-4 build would load a file carrying any of them, ignore them, and erase them
#: at its next whole-file save -- losing a sale from the books. :func:`load` reads 1 to
#: 5, refuses everything else, maps a version-4 booking into the new shape, and refuses
#: a version 1 to 4 file already carrying a version-5 key.
#:
#: **BUMPED TO 6 AT M5o P166 (H5, R-OH), by the same rule and for the same reason.** A position
#: record gains ``exited_quantity``, ``exited_net_quote`` and ``booked_exit_order_ids`` (the
#: parts of a position already sold, their net proceeds, and the venue orders booked as
#: them). A version-5 build would load a file carrying them, ignore them, and erase them at
#: its next whole-file save -- and a position whose parts it forgot would sell them again.
#: :func:`load` reads 1 to 6, refuses everything else, supplies ``0``, ``0`` and ``()`` for a
#: version 1 to 5 record, and refuses a version 1 to 5 record already carrying a version-6
#: key. **H5's HALT on a schema change not coordinated with H3 is met by H3 following H5**
#: (``docs/RUN_LEDGER.md`` section 107): H3 adds its own fields at its own bump.
#:
#: **BUMPED TO 7 AT M5o P167 (H5b, R-OH-1), by the same rule and for the same reason.** A
#: position record gains ``exited_cost`` (the entry cost already allocated to the parts it has
#: sold) and the file gains ``dust_closes`` (every remainder closed as dust, R-OH-1 (5)). A
#: version-6 build would load a file carrying them, ignore them, and erase them at its next
#: whole-file save -- a restart that forgot the allocation would allocate the whole cost to the
#: remainder, and one that forgot a dust close would leave H4's base reconciliation unable to
#: explain the base the account holds. **TWO KEYS, ONE BUMP**, which R-OH-1 (3)'s "schema 6
#: stands" cannot be reconciled with and the charter's section 17 reading 3 says why. :func:`load`
#: reads 1 to 7, refuses everything else, supplies ``0`` and ``()`` for a version 1 to 6 file,
#: refuses a version 1 to 6 file already carrying a version-7 key, and **refuses a version-6
#: position record that has sold a part**: it was written under the accumulated basis, no cost
#: was allocated to it, and reading it under allocation would invent one.
#:
#: **BUMPED TO 8 AT M5o P168 (H5c, R-OH-2), by the same rule and for the same reason.** A
#: position record gains ``pending_parts``: the parts sold while the entry cost was unknown,
#: whose cash and quantity are booked and whose realised figure is owed. A version-7 build would
#: load a file carrying it, ignore it, and erase it at its next whole-file save -- dropping a
#: sold part from the books. :func:`load` reads 1 to 8, refuses everything else, supplies ``()``
#: for a version 1 to 7 record, and refuses a version 1 to 7 record already carrying the key.
#:
#: **BUMPED TO 9 AT M5o P168 (H3, R-OE), by the same rule.** A position record gains
#: ``entry_fees``: every commission the entry paid, each amount beside its asset, or ``null``
#: when the fees were never recorded. A version-8 build would load a file carrying it, ignore it,
#: and erase it at its next whole-file save, so a restart would book the position GROSS of a fee
#: the ledger had already netted. :func:`load` reads 1 to 9, refuses everything else, supplies
#: ``null`` (never recorded, so the position books gross and its line says so) for a version 1 to
#: 8 record, and refuses a version 1 to 8 record already carrying the key.
#:
#: **BUMPED TO 10 AT M5o P170 (H4, R-OI (2)), by the same rule.** A position record AND a pending
#: placement record gain ``protective_quantity``: the quantity the protective legs were placed
#: for when it is less than the entry's, or ``null`` for the whole quantity. A version-9 build
#: would load a file carrying it, ignore it, and erase it at its next whole-file save, so a
#: restart would compare the resting legs with the whole quantity and read a correctly netted leg
#: as ``DIVERGED`` (or, at boot, refuse the record). :func:`load` reads 1 to 10, refuses
#: everything else, supplies ``null`` (the whole quantity, as every record before it) for a
#: version 1 to 9 record, and refuses a version 1 to 9 record already carrying the key.
#:
#: **BUMPED TO 11 AT M5o P171 (H4 step 3(d), R-OI-1 (1) and (4)), by the same rule.** A position
#: record gains ``entry_dust``: the residue, what the account holds beyond what the protective legs
#: cover (``max(0, held - protective_quantity)``), written when the held quantity is derived. A
#: version-10 build would load a file carrying it, ignore it, and erase it at its next whole-file
#: save, so H4's base reconciliation (step 3(e)) could not tell the base an account holds from base
#: nothing explains. :func:`load` reads 1 to 11, refuses everything else, supplies ``0`` for a
#: version 1 to 10 record (every position before the key had no residue recorded), and refuses a
#: version 1 to 10 record already carrying the key. R-OI-1 (1): *"Schema 10 carries
#: protective_quantity only; entry_dust arrives at schema 11 with its writer."*
#:
#: **ANNOTATED AT M5o P172 (step 3(e), R-OI (6)): THE SCHEMA IS NOW 12.** The file gains the
#: top-level ``fee_blocks`` (symbol, fee asset and the bar of the entry that was charged it): a
#: symbol whose entry was charged commission in a third asset has its new entries blocked *"until
#: the owner resolves the account setting"*, and a block a restart forgot would resolve nothing.
#: :func:`load` reads 1 to 12, supplies no blocks for a version 1 to 11 file, and refuses a version
#: 1 to 11 file already carrying the key. **What survives:** every clause above, with 12 for 11.
SCHEMA_VERSION = 12

#: Every version :func:`load` accepts. **A TUPLE, NOT A SET**: membership is
#: then tested by ``==``, so a payload whose ``schema`` is an unhashable JSON
#: value is refused as corrupt rather than raising ``TypeError`` past the
#: refusal. Tied to :data:`SCHEMA_VERSION`, so a later bump is read by the
#: build that makes it.
_READABLE_SCHEMAS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, SCHEMA_VERSION)

_TEMP_SUFFIX = ".tmp"


class StoreCorruptError(TradingBotError):
    """The store exists and cannot be trusted.

    Distinct from a missing store, which :func:`load` reports as ``None``.
    Raised for unreadable bytes, invalid JSON, an unknown schema version, and
    any payload the models reject -- including a money value written as a JSON
    number, which ``Money`` refuses.
    """


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class PendingRecord(_Frozen):
    """One placement whose outcome was not observed, as it survives a restart.

    The seven fields ``PendingPlacement`` carries, and no more. Every one is
    something WE REQUESTED, never something the venue reported -- that line is
    the inclusion test, and ``executedQty``, a fill price, a leg status or an
    ``orderId`` all fall on the other side and must never be added.

    **ANNOTATED AT M5o P170 (H4, R-OI (2)): "SEVEN" IS NOW EIGHT.** ``protective_quantity`` (what
    the protective legs were requested for) is a requested value and joined at schema 10; the
    inclusion test above is unchanged and it passes. The same applies to :class:`PositionRecord`'s
    "the same seven fields" below.
    """

    symbol: str
    entry_bar_time: datetime
    generation: int
    quantity: Money
    entry_limit: Money
    # REQUIRED, matching ``PendingPlacement``. The type still admits ``None``
    # -- a both-disabled config is legal and its levels are genuinely absent --
    # but the KEY must be present, so a truncated store RAISES instead of
    # silently reading as unprotected. ``load`` converts the resulting
    # ``ValidationError`` into ``StoreCorruptError``, which is the type this
    # module documents.
    stop_loss: Money | None
    take_profit: Money | None
    #: **M5o P170 (H4, R-OI (2)): WHAT THE PROTECTIVE LEGS WERE REQUESTED FOR**, or ``None`` for
    #: the whole :attr:`quantity`. A **required key whose value may be null**, so a truncated
    #: record raises and does not read as "the whole quantity"; :func:`_load_pending` supplies
    #: ``None`` for a version 1 to 9 file and refuses one that already carries it.
    protective_quantity: Money | None
    #: The union tag. **DEFAULTED, and that default is what keeps this build
    #: reading the file already on disk.** An entry written before this commit
    #: carries no ``kind`` key at all, so it reads as a placement -- which is
    #: what it is. Without the default, every existing store would fail
    #: validation and :func:`load` would report it as corrupt.
    kind: Literal["placement"] = "placement"


class PendingCloseRecord(_Frozen):
    """One discretionary close whose outcome was not observed.

    The four fields ``PendingClose`` carries, and no more. Same inclusion test
    as :class:`PendingRecord` -- every one is something WE REQUESTED -- and the
    three it does not carry are absent because an exit has no ``entry_limit``,
    no ``stop_loss`` and no ``take_profit`` to request.

    **A SECOND MODEL RATHER THAN OPTIONAL FIELDS ON THE FIRST.** Making
    ``entry_limit`` nullable on :class:`PendingRecord` would break the
    required-key discipline that type states in the comment above
    ``stop_loss``: the KEY must be present so a truncated store RAISES instead
    of reading as something benign. A close record has no such key to require,
    and a shared model would have to drop the requirement for both.

    ``kind`` carries NO DEFAULT here, deliberately, where its sibling's is
    defaulted. The sibling's default exists to read files written before the
    tag; no file has ever contained a close record, so there is nothing to be
    lenient towards, and requiring it means a close entry that lost its tag is
    refused rather than silently read as a placement -- which would hand the
    resolver an entry-shaped record with no ``entry_limit``.
    """

    kind: Literal["close"]
    symbol: str
    entry_bar_time: datetime
    generation: int
    quantity: Money


class SaleSettlementRecord(_Frozen):
    """What reading a sale's own fills established, as it survives a restart. R-OG-1 (a).

    The fee keeps its asset beside its amount (flat, not a nested
    :class:`~trading_bot.core.models.Fee`, because ``persistence/`` holds its own shapes
    and the root maps between them), the fill time, and how many fills there were.
    """

    fee_amount: Money
    fee_asset: str
    filled_at: datetime
    fill_count: int = Field(ge=1)


class PendingBookingRecord(_Frozen):
    """One SALE that happened and has not been booked, as it survives a restart. R-OG, R-OG-1.

    **THE SALE'S OWN FIGURES, which are venue-reported, and the inclusion test above
    admits them for the reason it was widened for the settlement state.** The test
    excludes what the venue reported because a restart can re-fetch it. This cannot be
    re-fetched cheaply and must not be forgotten: it is the only record of what the
    account received for a position whose cost basis is not yet known, and a restart
    that lost it would drop a sale from the books. Every amount is exact (a ``Money``
    string, never a number).

    **From schema 5 the sale's OWN FILLS may be unmeasured** (R-OG-1 (a)): ``settlement``
    is ``None`` until they are read, and ``quote_total`` and ``total_source`` are the
    venue's total when it gave one and ``None`` otherwise. They are all required KEYS with
    nullable values, so a truncated record raises rather than reading as measured.
    ``order_created_at`` is ``None`` when the sell order's read did not carry one.
    """

    order_id: str
    quantity: Money
    quote_total: Money | None
    total_source: Literal["venue", "fills"] | None
    settlement: SaleSettlementRecord | None
    order_created_at: datetime | None


class OrphanSaleRecord(_Frozen):
    """A filled SELL of ours that no record accounted for, kept for the operator. R-OG-1 (b).

    Written by the boot's listing of the account's recent orders, and by a close record
    found with no position beside it. It carries what the venue's order said so the
    operator can enter the trade by hand: the symbol, the sale's venue order id and our
    client id, the executed quantity, the venue's quote total when it gave one, and the
    order's time. ``recorded_at`` is when this bot noticed. It is HELD: it blocks
    nothing, is reported once, and is removed only by ``scripts/release_position.py``.
    """

    symbol: str
    order_id: str
    client_order_id: str
    quantity: Money
    quote_total: Money | None
    order_time: datetime
    recorded_at: datetime


class FeeRecord(_Frozen):
    """One commission, its amount beside its asset, as it survives a restart. M5o P168, H3.

    Flat, like :class:`SaleSettlementRecord`'s fee, because ``persistence/`` holds its own shapes
    and the root maps between them. An amount with no asset is not a thing this module stores:
    the money rule's denomination invariant holds on disk as it does in the domain.
    """

    amount: Money = Field(ge=0)
    asset: str = Field(min_length=1)


class PendingPartRecord(_Frozen):
    """One executed part whose realised figure waits for the entry cost. M5o P168, R-OH-2 (1).

    The venue order id, the quantity executed and the NET proceeds (the total less the fee),
    which is all completing the part needs. Money is exact, as everywhere in this module.
    """

    order_id: str
    quantity: Money = Field(gt=0)
    net_quote: Money = Field(gt=0)


class DustCloseRecord(_Frozen):
    """A remainder the bot closed as DUST, kept for good. M5o P167, R-OH-1 (5).

    The store keeps no trade history, and a position closed as dust is deleted, so without this
    the base left behind would be recorded only on a log line. H4's reconciliation of the
    account's base against the bot's records needs every dust the bot has ever left, so the list
    is **never pruned**. ``quantity`` is the dust left unsold, ``reason`` the filter that made it
    dust, ``realised`` the figure the close booked (the exact remainder of the entry cost,
    negated), and ``closed_at`` when. ``entry_bar_time`` and ``symbol`` name the position, whose
    other figures were booked part by part and are in the ledger.
    """

    symbol: str
    entry_bar_time: datetime
    quantity: Money = Field(gt=0)
    reason: str
    realised: Money
    closed_at: datetime


class FeeBlockRecord(_Frozen):
    """A symbol blocked from new entries by a third-asset commission. M5o P172, R-OI (6).

    Held until the OPERATOR releases it (``scripts/release_position.py --release-fee-block``), so
    it is never pruned by the bot. ``asset`` is the fee's asset and ``entry_bar_time`` the bar of
    the entry whose settlement carried it.
    """

    symbol: str
    asset: str = Field(min_length=1)
    entry_bar_time: datetime


class PositionRecord(_Frozen):
    """One open position, as what WE REQUESTED for it. The project owner's R1 and R2.

    The same seven fields :class:`PendingRecord` carries, under the same
    inclusion test -- every one is something WE REQUESTED, never something the
    venue reported. ``symbol``, ``entry_bar_time`` and ``generation`` are the
    seeds of our client ids; ``quantity``, ``entry_limit``, ``stop_loss`` and
    ``take_profit`` are the values we sent, and they are what reconciliation
    compares against.

    **WHAT STAYS OUT, and each exclusion is the rule rather than an omission.**
    The entry's fill price and quote total, and the venue's numeric list id,
    are venue-reported: the owner's R2 re-fetches the entry at boot. The
    protection state and the reconciliation stamp are derived by reconciling.
    The settlement hold is re-derived from the venue's fills. The wall-clock
    creation time does not survive a restart meaningfully.

    ``kind`` carries NO DEFAULT, as on :class:`PendingCloseRecord`: no file has
    ever held a position record, so there is nothing to be lenient towards.
    ``stop_loss`` and ``take_profit`` are required KEYS with nullable values,
    as on :class:`PendingRecord`, so a truncated record raises rather than
    reading as unprotected.

    **NOTHING WRITES OR READS ONE YET.** It is the shape, landing before its
    writers -- the order ``PendingClose`` and ``persist_ledger`` each took.

    (ANNOTATED AT M5l P83, C33: FALSE since C30, whose writers build one per open
    position, and C32a, whose boot reads and resolves each. ``scripts/
    release_position.py`` removes one. What survives: the shape, and its
    inclusion test.)
    """

    kind: Literal["position"]
    symbol: str
    entry_bar_time: datetime
    generation: int
    quantity: Money
    entry_limit: Money
    stop_loss: Money | None
    take_profit: Money | None
    #: **ANNOTATED AT M5o P161 (H1, R-OD): THE INCLUSION TEST ABOVE NOW ADMITS
    #: PROCESS BOOKKEEPING, AND THESE TWO FIELDS ARE IT.** "Every one is something
    #: WE REQUESTED, never something the venue reported" still excludes a fill
    #: price, a quote total, a commission and an order id, and they stay out. What
    #: it did not contemplate is a fact about OUR OWN knowledge: whether the
    #: entry's fills have been read back (``"settled"``, or ``"pending_settlement"``
    #: when the executor's bounded retries could not) and how many reads have
    #: failed. Neither is venue-reported and neither can be re-derived by asking the
    #: venue, because a restart must not forget that a settlement is still owed
    #: (``M5o-042``). **Required keys**, like ``stop_loss``: a truncated record
    #: raises rather than reading as settled. Version-1 and -2 files carry
    #: neither, and :func:`_load_positions` supplies ``"settled"`` and ``0`` for
    #: them.
    settlement: Literal["settled", "pending_settlement"]
    settlement_attempts: int = Field(ge=0)
    #: **ANNOTATED AT M5o P163 (H2, R-OG): THE INCLUSION TEST ADMITS THIS TOO.** A sale
    #: that happened and whose position could not be priced. Present exactly while a
    #: booking is owed. **A required key with a nullable value**, like ``stop_loss``: a
    #: truncated record raises rather than reading as "no sale owed". Version-1 to -3
    #: files carry no such key, and :func:`_load_positions` supplies ``None`` for them.
    pending_booking: PendingBookingRecord | None
    #: **ANNOTATED AT M5o P164 (H2b, R-OG-1 (a)): THE SALE LEG'S FAILED READS**, counted apart
    #: from the entry leg's. Process bookkeeping, like ``settlement_attempts``; a required key,
    #: so a truncated record raises. Files of version 1 to 4 carry none, and
    #: :func:`_load_positions` supplies ``0``.
    sale_settlement_attempts: int = Field(ge=0)
    #: **ANNOTATED AT M5o P166 (H5, R-OH): THE INCLUSION TEST ADMITS THESE THREE, AND THEY ARE
    #: VENUE-REPORTED FIGURES.** ``exited_quantity`` is how much of the position's base was
    #: sold in parts, ``exited_net_quote`` what those parts brought in net of their fees
    #: (summed by addition, so exact), and ``booked_exit_order_ids`` the venue orders already
    #: booked as parts. The test excludes what the venue reported because a restart can
    #: re-fetch it; these cannot be re-fetched cheaply and must not be forgotten, for the
    #: reason :class:`PendingBookingRecord` gives -- a restart that lost them would sell the
    #: part again, or book its proceeds twice, or drop the realised figure of the trade.
    #: **``quantity`` ABOVE STAYS WHAT WAS REQUESTED, the whole entry**, so the classifier's
    #: comparisons against a leg's ``origQty`` are unchanged; the position's current quantity
    #: is ``quantity - exited_quantity``. **Required keys**, like the fields above: a
    #: truncated record raises rather than reading as "nothing sold". Files of version 1 to 5
    #: carry none, and :func:`_load_positions` supplies ``0``, ``0`` and ``()``.
    exited_quantity: Money = Field(ge=0)
    exited_net_quote: Money = Field(ge=0)
    booked_exit_order_ids: tuple[str, ...]
    #: **ANNOTATED AT M5o P167 (H5b, R-OH-1 (1)): THE ENTRY COST ALREADY ALLOCATED TO THE PARTS
    #: SOLD**, by addition, so the last exit can take the exact remainder. Like the three above
    #: it cannot be re-derived from the venue (it is a function of the allocation order and the
    #: rounding), and a restart that forgot it would allocate the whole cost to the remainder.
    #: A **required key**: a truncated record raises rather than reading as "no cost allocated".
    #: Files of version 1 to 6 carry none; :func:`_load_positions` supplies ``0`` for a record
    #: that sold nothing and REFUSES one that sold a part.
    exited_cost: Money = Field(ge=0)
    #: **ANNOTATED AT M5o P168 (H5c, R-OH-2 (1)): THE PARTS SOLD WHILE THE ENTRY COST WAS UNKNOWN**,
    #: whose cash and quantity are booked and whose realised figure is owed. A restart that
    #: forgot one would drop a sold part from the books. A **required key** (an empty list is
    #: "none pending"): a truncated record raises. Files of version 1 to 7 carry none, and
    #: :func:`_load_positions` supplies ``()``.
    pending_parts: tuple[PendingPartRecord, ...]
    #: **ANNOTATED AT M5o P168 (H3, R-OE): EVERY COMMISSION THE ENTRY PAID, EACH BESIDE ITS
    #: ASSET, or ``None`` when the fees were never recorded.** Not re-derivable cheaply and not
    #: to be forgotten: the boot restores the position from the venue's order GET, which carries
    #: no fills, so without this a restart would book the position gross of a fee already
    #: netted. A **required key whose value may be null**: ``null`` is "never recorded", which is
    #: a different fact from an empty list ("recorded, and there was none"), and a truncated
    #: record raises rather than reading as either. Files of version 1 to 8 carry none, and
    #: :func:`_load_positions` supplies ``None``.
    entry_fees: tuple[FeeRecord, ...] | None
    #: **ANNOTATED AT M5o P170 (H4, R-OI (2)): THE QUANTITY THE PROTECTIVE LEGS WERE REQUESTED
    #: FOR**, or ``None`` for the whole :attr:`quantity`. A requested value, so it belongs in the
    #: record (the classifier compares a resting leg with it, and the boot compares the list's
    #: protective legs with it). A **required key whose value may be null**: a truncated record
    #: raises rather than reading as "the whole quantity". Files of version 1 to 9 carry none, and
    #: :func:`_load_positions` supplies ``None``.
    protective_quantity: Money | None
    #: **ANNOTATED AT M5o P171 (H4 step 3(d), R-OI-1 (4)): THE RESIDUE**, what the account holds
    #: beyond what the protective legs cover, ``max(0, held - protective_quantity)``, derived when
    #: the entry settles. Persisted so the base reconciliation (step 3(e)) can compare the venue's
    #: balance with held plus this. A **required key**: a truncated record raises rather than
    #: reading as "no residue". Files of version 1 to 10 carry none, and :func:`_load_positions`
    #: supplies ``0``. The held quantity itself is NOT stored: it is re-derived at boot.
    entry_dust: Money = Field(ge=0)

    @model_validator(mode="after")
    def _check_exits(self) -> PositionRecord:
        """A position cannot have sold all of what it requested, or sold nothing for something."""
        if self.exited_quantity >= self.quantity:
            raise ValueError(
                f"{self.symbol} records {self.exited_quantity} sold in parts against "
                f"{self.quantity} requested; the part that empties a position is a close"
            )
        if (self.exited_quantity > 0) != (len(self.booked_exit_order_ids) > 0):
            raise ValueError(
                f"{self.symbol} records {self.exited_quantity} sold in parts with "
                f"{len(self.booked_exit_order_ids)} booked order id(s); a part has an order, "
                "and an order is a part"
            )
        if (self.exited_quantity > 0) != (self.exited_net_quote > 0):
            raise ValueError(
                f"{self.symbol} records {self.exited_quantity} sold in parts with "
                f"{self.exited_net_quote} brought in; a part brings in something, and "
                "proceeds come from a part"
            )
        # P168: a part's cost share is allocated OR the part is pending, so a record that sold a
        # part has a cost allocated or a part pending (or both), and one that sold nothing has
        # neither.
        if (self.exited_quantity > 0) != (self.exited_cost > 0 or len(self.pending_parts) > 0):
            raise ValueError(
                f"{self.symbol} records {self.exited_quantity} sold in parts with "
                f"{self.exited_cost} of cost allocated and {len(self.pending_parts)} part(s) "
                "pending; a part carries a share of the entry cost or waits for one, and neither "
                "comes from nothing"
            )
        pending_ids = {part.order_id for part in self.pending_parts}
        if len(pending_ids) != len(self.pending_parts) or not pending_ids <= set(
            self.booked_exit_order_ids
        ):
            raise ValueError(
                f"{self.symbol} has pending part(s) {sorted(pending_ids)} that are duplicated or "
                f"are not among its booked order ids {list(self.booked_exit_order_ids)}"
            )
        if sum((part.quantity for part in self.pending_parts), Decimal(0)) > self.exited_quantity:
            raise ValueError(
                f"{self.symbol} has pending parts of more than the {self.exited_quantity} it sold"
            )
        return self


class LedgerRecord(_Frozen):
    """Realised P&L and the UTC day it covers. Both, or neither.

    Restoring one without the other is indistinguishable from restoring
    neither: ``_ledger_is_stale`` returns ``True`` on ``covered is None``, so
    a ``realised_pnl`` with no ``pnl_date`` reads as zero for every ``now``.
    Keeping them in one object makes that unrepresentable.
    """

    realised_pnl: Money
    pnl_date: date
    #: How many closes were booked into this day. **ADDITIVE AND DEFAULTED, so
    #: the file already on disk still loads** -- ``load`` builds this model with
    #: ``LedgerRecord(**payload["ledger"])`` and an absent key takes the default.
    #:
    #: **THE FIRST RESTORED DAY WILL UNDERSTATE, and that is unavoidable rather
    #: than a defect to fix.** The live store carries no count, so the day it
    #: holds restores at ``0`` against a real figure of five. The count is
    #: correct only from the first day that begins after this ships. Written
    #: here rather than discovered from a suspicious zero.
    trades_count: int = Field(0, ge=0)


class DayRecord(_Frozen):
    """One COMPLETED UTC day: what it realised, and how many closes did it.

    Written when a day ROLLS, never while it is current -- the day in progress
    lives in :class:`LedgerRecord`, which the daily-loss gate reads. So a day
    appears here exactly once, when it is over and its total can no longer
    change.

    **``realised`` rather than ``realised_pnl``, matching the owner's sketch.**
    The sibling above spells it in full because it predates this and its name is
    on disk; a new type has no such constraint, and the shorter name is what the
    ruling asked for. Named here so the difference reads as a decision rather
    than as drift.

    **SOMETHING WRITES ONE, AND THIS PARAGRAPH SAID NOTHING DID.
    ``M5i-024``.** It read *"NOTHING WRITES ONE YET ... it does not push here
    until the next commit"* -- true when written, false since that commit
    landed. Two sites build one: ``engine/modes.py``'s ``_to_day_record``, which
    maps a :class:`~trading_bot.core.portfolio.DaySummary` out through the
    root's closure, and :func:`load` on the way back in. The roll that
    produces them is still ``Portfolio.record_realised_pnl``'s, exactly as the
    struck sentence said.

    **WHY IT WENT STALE IS A MECHANISM -- ``M5i-025``.** It ended *"this is the
    shape arriving before its writer -- the same order ``PendingClose``,
    ``persist_pending`` and ``persist_ledger`` each took"*. That pattern is
    deliberate and declared in four docstrings, and carries nothing that
    schedules the correction when the writer arrives one commit later. Two of
    the four were stale when surveyed; this was one, ``PendingClose`` the
    other.
    """

    realised: Money
    trades_count: int = Field(0, ge=0)


#: The most days :attr:`PersistedState.daily_history` may carry.
#:
#: **STATED HERE AND ENFORCED IN THE DOMAIN, at the roll -- do not look for the
#: prune in this file.** The split is forced rather than chosen. The root's
#: closure serialises the portfolio's history LIVE, so a store that pruned on
#: the way out would drop an entry the domain still holds, and the very next
#: save would drop it again: the file would stay at the cap while memory grew
#: without bound, and the two would disagree permanently about what history
#: exists while the file always looked correct.
#:
#: **AND IT IS NOT VALIDATED HERE EITHER**, deliberately. A ``max_length`` on
#: the field would turn an overflow into a REFUSED SAVE -- and that save also
#: carries the ledger and the pending set, so a history that grew one entry too
#: far would block a booking from reaching disk. The wrong error direction, for
#: the least important slice of the file.
#:
#: 400 is a year plus margin. **The bound loses granularity and not the total**,
#: because :attr:`PersistedState.lifetime_realised` accumulates every day
#: including the ones dropped -- which is the whole reason a bound is safe.
MAX_DAILY_HISTORY = 400


class PersistedState(_Frozen):
    """Everything the store holds. ``ledger=None`` means never accrued."""

    schema_version: int = Field(default=SCHEMA_VERSION, ge=1)
    #: Either kind of unresolved write, discriminated by ``kind``.
    #:
    #: **THE SCHEMA STAYS AT 1, and that is a decision with a measured
    #: reason.** :func:`load` tests the version by strict EQUALITY --
    #: ``if version != SCHEMA_VERSION`` -- and reports a mismatch as
    #: :class:`StoreCorruptError`, whose message says "this build reads
    #: {SCHEMA_VERSION} only". A bump to 2 would therefore REFUSE the store
    #: already on disk, which carries this project's only real ledger, and
    #: ``live_system`` refuses to boot on a corrupt store. The growth here is
    #: additive -- a new optional key on one model and a new model reached only
    #: when that key says so -- so a file written before this commit still
    #: loads unchanged, which is exactly what a schema integer is for.
    #:
    #: **ANNOTATED AT M5l P78 (C28): THE SCHEMA IS NOW 2, and "THE SCHEMA STAYS
    #: AT 1" and "tests the version by strict EQUALITY" are no longer true.**
    #: The project owner's Q1(a) bumped it for :attr:`positions`, and
    #: :func:`load` now accepts every version in :data:`_READABLE_SCHEMAS`,
    #: whose refusal names them all rather than "{SCHEMA_VERSION} only". So
    #: the store already on disk, at 1, still loads. **What survives:** the
    #: measured reason itself -- a bump that refused the file on disk would stop
    #: the boot -- which is exactly why the bump reads both versions.
    pending: tuple[PendingRecord | PendingCloseRecord, ...] = ()
    #: One record per open position, requested values only (the owner's R1 and
    #: R2). **A SEPARATE KEY, NOT A THIRD KIND IN ``pending``**: a pending
    #: CLOSE and the position it closes legitimately share a symbol, which the
    #: one-record-per-symbol rule on ``pending`` forbids. Nothing writes one yet.
    #: (ANNOTATED AT M5l P83, C33: both of the root's writers write them, from C30.)
    positions: tuple[PositionRecord, ...] = ()
    ledger: LedgerRecord | None = None
    #: Completed UTC days, newest and oldest alike, keyed by the day they cover.
    #:
    #: **THE KEY IS A ``date``, AND IT DOES NOT SURVIVE JSON BY ITSELF.**
    #: ``_serialise`` calls ``json.dumps`` with NO ``default=`` -- unlike the log
    #: sink's catch-all, this serialiser is strict and an unconvertible value
    #: RAISES rather than landing as a repr. That is the property being relied
    #: on: the conversion is explicit in both directions, ``isoformat`` out and
    #: ``date.fromisoformat`` back, and a key that is not a date fails loudly at
    #: load as :class:`StoreCorruptError` rather than restoring as a string a
    #: later comparison would never match.
    #:
    #: **EMPTY UNTIL THE FIRST UTC-MIDNIGHT ROLL AFTER THIS SHIPS.** The file
    #: gains the key immediately; it gains an ENTRY only when a day ends with a
    #: booking in it. A reader meeting ``{}`` on a bot that has traded is seeing
    #: the expected state, not a lost write.
    #:
    #: Bounded at :data:`MAX_DAILY_HISTORY`, enforced in the domain -- see that
    #: constant for why the prune cannot live here.
    daily_history: dict[date, DayRecord] = Field(default_factory=dict)
    #: Realised P&L across every day this store has ever seen roll, including
    #: days :data:`MAX_DAILY_HISTORY` has since dropped from
    #: :attr:`daily_history`. That is what makes the bound safe.
    #:
    #: **``None`` MEANS NEVER ACCRUED, NOT ZERO**, exactly as :attr:`ledger`
    #: does -- the absent-versus-zero distinction this module documents as
    #: load-bearing. A lifetime of ``0`` is a bot that booked and came out flat;
    #: ``None`` is one that has never rolled a day.
    #:
    #: **IT IS NOT A CLAIM ABOUT ALL TRADING TO DATE.** It starts from whatever
    #: the current day holds when the first roll after this ships occurs. The
    #: twenty closes and three reconciler bookings already made are in the log
    #: and not in this number, and no backfill puts them there -- a figure the
    #: code did not compute would be indistinguishable afterwards from one it
    #: did.
    lifetime_realised: Money | None = None
    #: **WHEN THIS FILE WAS LAST WRITTEN (M5o P164, R-OG-1 (b)), stamped by** :func:`save`
    #: **and never by a caller.** The boot lists the account's recent orders from here, so a
    #: sale after this instant that no record accounts for is an orphan. ``None`` is a file
    #: written before schema 5: the boot has no window to read and skips the listing once.
    #: **ANNOTATED AT M5o P166 (R-OG-3): "WHEN THIS FILE WAS LAST WRITTEN" IS TRUE OF THE
    #: BOT'S OWN WRITES ONLY.** A tool that saves (``scripts/release_position.py``,
    #: ``scripts/normalize_ledger_exponents.py``) passes ``keep_saved_at=True`` and carries
    #: the value it loaded through unchanged, so the watermark is the last time the BOT
    #: wrote, and a tool run during downtime does not move it past the downtime.
    saved_at: datetime | None = None
    #: Sales of ours that no record accounted for, held for the operator (R-OG-1 (b)).
    orphan_sales: tuple[OrphanSaleRecord, ...] = ()
    #: **Every remainder the bot closed as dust** (M5o P167, R-OH-1 (5)), oldest first and never
    #: pruned: H4's base reconciliation needs all of them. Empty is every file written before
    #: schema 7, and the expected state of a bot that has never left dust.
    dust_closes: tuple[DustCloseRecord, ...] = ()
    #: **Symbols blocked from new entries by a third-asset commission** (M5o P172, R-OI (6)),
    #: persisted so a restart cannot clear one. Empty is every file written before schema 12.
    fee_blocks: tuple[FeeBlockRecord, ...] = ()

    @model_validator(mode="after")
    def _reject_duplicate_symbols(self) -> PersistedState:
        """A symbol may carry at most one unresolved placement.

        **ON THE MODEL RATHER THAN IN :func:`load`, and the reason is which
        constructions get checked.** The composition root builds a
        ``PersistedState`` directly on every write, so a check living only in
        the read path would let a writer-side defect put an invalid state on
        disk and surface it one boot later, at the wrong component. Here, both
        directions are refused at the moment the invalid object is built.

        **It reaches the documented error type for free.** Raising
        ``ValueError`` makes pydantic wrap this in a ``ValidationError``, and
        :func:`load` already converts that to :class:`StoreCorruptError` --
        VERIFIED by driving a duplicate file through ``load``, not inferred
        from reading the ``except`` clause. A direct construction still raises
        ``ValidationError``, which is correct: ``StoreCorruptError`` says *the
        file cannot be trusted*, and there is no file in that case.

        The trigger is unreachable from our own writer; see the module
        docstring for why the guard is kept anyway.
        """
        seen: set[str] = set()
        duplicated: set[str] = set()
        for record in self.pending:
            if record.symbol in seen:
                duplicated.add(record.symbol)
            seen.add(record.symbol)
        if duplicated:
            raise ValueError(
                f"{len(self.pending)} pending record(s) carry a duplicated symbol "
                f"({', '.join(sorted(duplicated))}). A symbol may have at most one "
                "unresolved placement: the executor keys them by symbol, so a duplicate "
                "would collapse on restore and silently discard one record -- possibly "
                "the placement that landed, leaving an order list resting at the venue "
                "with nothing tracking it."
            )
        return self

    @model_validator(mode="after")
    def _reject_conflicting_positions(self) -> PersistedState:
        """At most one position record per symbol, and never beside a placement.

        **Two records for one symbol** would collapse on restore, as a
        duplicated pending record would, and one open position would be
        forgotten -- the orphan this record exists to close.

        **A placement pending record beside a position record** asserts that
        one symbol both has an open position and has an entry whose outcome was
        not observed. The executor refuses a second entry on a symbol it
        holds, so the pair cannot come from our own writer; a file carrying it
        cannot say which record describes the venue. **A CLOSE beside a
        position is legitimate** and is allowed: it is the position being
        closed.

        On the model, for the reason :meth:`_reject_duplicate_symbols` gives,
        and it reaches :class:`StoreCorruptError` through :func:`load` the
        same way.
        """
        seen: set[str] = set()
        duplicated: set[str] = set()
        for position in self.positions:
            if position.symbol in seen:
                duplicated.add(position.symbol)
            seen.add(position.symbol)
        if duplicated:
            raise ValueError(
                f"{len(self.positions)} position record(s) carry a duplicated symbol "
                f"({', '.join(sorted(duplicated))}). A symbol has at most one open "
                "position, so a duplicate would collapse on restore and forget one."
            )
        placed = {record.symbol for record in self.pending if record.kind == "placement"}
        both = placed & seen
        if both:
            raise ValueError(
                f"{', '.join(sorted(both))} carries both a position record and an "
                "unresolved placement. One symbol cannot both hold an open position and "
                "have an entry whose outcome was not observed, and nothing in the file "
                "says which describes the venue."
            )
        return self


def _dump_money(value: Decimal) -> str:
    """A ``Decimal`` crosses as its exact ``str``, never as a JSON number."""
    return str(value)


def _dump_optional_money(value: Decimal | None) -> str | None:
    return None if value is None else _dump_money(value)


def _dump_pending(record: PendingRecord | PendingCloseRecord) -> dict[str, Any]:
    """One record, field by named field. There is no catch-all serialiser.

    Dispatches on ``kind``, and the branch is exhaustive by TYPE rather than by
    a trailing ``else``: adding a third member to the union fails the type
    check here instead of falling through to a shape that silently drops
    fields.
    """
    if record.kind == "close":
        return {
            "kind": record.kind,
            "symbol": record.symbol,
            "entry_bar_time": record.entry_bar_time.isoformat(),
            "generation": record.generation,
            "quantity": _dump_money(record.quantity),
        }
    return {
        # WRITTEN EXPLICITLY, though the model defaults it. A file this build
        # writes states what it is; only a file written BEFORE the tag existed
        # relies on the default. That keeps the leniency confined to reading
        # history rather than becoming how new records are shaped.
        "kind": record.kind,
        "symbol": record.symbol,
        "entry_bar_time": record.entry_bar_time.isoformat(),
        "generation": record.generation,
        "quantity": _dump_money(record.quantity),
        "entry_limit": _dump_money(record.entry_limit),
        "stop_loss": _dump_optional_money(record.stop_loss),
        "take_profit": _dump_optional_money(record.take_profit),
        "protective_quantity": _dump_optional_money(record.protective_quantity),
    }


def _load_pending(
    entry: dict[str, Any], version: object = SCHEMA_VERSION
) -> PendingRecord | PendingCloseRecord:
    """One record back from its payload, dispatched on ``kind``.

    **M5o P170 (H4, the rule once more): ``protective_quantity`` arrived at schema 10.** A placement
    entry of an older file that already carries it is a shape no build writes, and reading it as
    the older version would be reading past a key, so it is refused; an older file's placement
    reads as ``None`` (the whole quantity), which is what every one before the key was.

    **A MISSING ``kind`` MEANS PLACEMENT**, which is the whole of what lets a
    store written before this commit load unchanged. An unrecognised one is
    refused rather than defaulted: a value we do not know how to read is not a
    placement, and treating it as one would hand the resolver a record of a
    shape it cannot use.
    """
    kind = entry.get("kind", "placement")
    if kind == "close":
        return PendingCloseRecord(**entry)
    if kind != "placement":
        raise ValueError(
            f"pending entry declares kind {kind!r}; this build reads 'placement' and 'close'"
        )
    if version in (1, 2, 3, 4, 5, 6, 7, 8, 9):
        if "protective_quantity" in entry:
            raise ValueError(
                f"a schema-{version} file carries a pending placement with 'protective_quantity'; "
                "that key arrived at schema 10, so no build writes that shape"
            )
        return PendingRecord(**entry, protective_quantity=None)
    return PendingRecord(**entry)


def _dump_position(record: PositionRecord) -> dict[str, Any]:
    """One position record, field by named field, money as exact strings."""
    return {
        "kind": record.kind,
        "symbol": record.symbol,
        "entry_bar_time": record.entry_bar_time.isoformat(),
        "generation": record.generation,
        "quantity": _dump_money(record.quantity),
        "entry_limit": _dump_money(record.entry_limit),
        "stop_loss": _dump_optional_money(record.stop_loss),
        "take_profit": _dump_optional_money(record.take_profit),
        "protective_quantity": _dump_optional_money(record.protective_quantity),
        "entry_dust": _dump_money(record.entry_dust),
        "settlement": record.settlement,
        "settlement_attempts": record.settlement_attempts,
        "pending_booking": _dump_pending_booking(record.pending_booking),
        "sale_settlement_attempts": record.sale_settlement_attempts,
        "exited_quantity": _dump_money(record.exited_quantity),
        "exited_net_quote": _dump_money(record.exited_net_quote),
        "booked_exit_order_ids": list(record.booked_exit_order_ids),
        "exited_cost": _dump_money(record.exited_cost),
        "pending_parts": [
            {
                "order_id": part.order_id,
                "quantity": _dump_money(part.quantity),
                "net_quote": _dump_money(part.net_quote),
            }
            for part in record.pending_parts
        ],
        "entry_fees": (
            None
            if record.entry_fees is None
            else [
                {"amount": _dump_money(fee.amount), "asset": fee.asset} for fee in record.entry_fees
            ]
        ),
    }


def _dump_pending_booking(booking: PendingBookingRecord | None) -> dict[str, Any] | None:
    """One pending booking, field by named field, money as exact strings."""
    if booking is None:
        return None
    settlement = booking.settlement
    return {
        "order_id": booking.order_id,
        "quantity": _dump_money(booking.quantity),
        "quote_total": _dump_optional_money(booking.quote_total),
        "total_source": booking.total_source,
        "settlement": (
            None
            if settlement is None
            else {
                "fee_amount": _dump_money(settlement.fee_amount),
                "fee_asset": settlement.fee_asset,
                "filled_at": settlement.filled_at.isoformat(),
                "fill_count": settlement.fill_count,
            }
        ),
        "order_created_at": (
            None if booking.order_created_at is None else booking.order_created_at.isoformat()
        ),
    }


def _dump_orphan(record: OrphanSaleRecord) -> dict[str, Any]:
    """One orphan sale, field by named field, money as exact strings."""
    return {
        "symbol": record.symbol,
        "order_id": record.order_id,
        "client_order_id": record.client_order_id,
        "quantity": _dump_money(record.quantity),
        "quote_total": _dump_optional_money(record.quote_total),
        "order_time": record.order_time.isoformat(),
        "recorded_at": record.recorded_at.isoformat(),
    }


#: The two keys schema 3 added to a position record.
_SCHEMA_3_POSITION_KEYS = ("settlement", "settlement_attempts")
#: The key schema 4 added to a position record.
_SCHEMA_4_POSITION_KEYS = ("pending_booking",)
#: The key schema 5 added to a position record.
_SCHEMA_5_POSITION_KEYS = ("sale_settlement_attempts",)


def _dump_dust(record: DustCloseRecord) -> dict[str, Any]:
    """One dust close, field by named field, money as exact strings."""
    return {
        "symbol": record.symbol,
        "entry_bar_time": record.entry_bar_time.isoformat(),
        "quantity": _dump_money(record.quantity),
        "reason": record.reason,
        "realised": _dump_money(record.realised),
        "closed_at": record.closed_at.isoformat(),
    }


#: The keys schema 6 added to a position record.
_SCHEMA_6_POSITION_KEYS = ("exited_quantity", "exited_net_quote", "booked_exit_order_ids")
#: The key schema 7 added to a position record.
_SCHEMA_7_POSITION_KEYS = ("exited_cost",)
#: The key schema 8 added to a position record.
_SCHEMA_8_POSITION_KEYS = ("pending_parts",)
#: The key schema 9 added to a position record.
_SCHEMA_9_POSITION_KEYS = ("entry_fees",)
#: The key schema 10 added to a position record (and to a placement entry).
_SCHEMA_10_POSITION_KEYS = ("protective_quantity",)
#: The key schema 11 added to a position record.
_SCHEMA_11_POSITION_KEYS = ("entry_dust",)
#: The top-level key schema 7 added to the file.
_SCHEMA_7_FILE_KEYS = ("dust_closes",)
#: The top-level key schema 12 added to the file.
_SCHEMA_12_FILE_KEYS = ("fee_blocks",)


def _dump_fee_block(record: FeeBlockRecord) -> dict[str, Any]:
    """One fee block, field by named field."""
    return {
        "symbol": record.symbol,
        "asset": record.asset,
        "entry_bar_time": record.entry_bar_time.isoformat(),
    }


#: The top-level keys schema 5 added to the file.
_SCHEMA_5_FILE_KEYS = ("saved_at", "orphan_sales")
#: The flat figures a version-4 booking carried and a version-5 booking nests.
_SCHEMA_4_BOOKING_FIGURES = ("fee_amount", "fee_asset", "filled_at", "fill_count")


def _upgrade_booking(version: object, booking: Any) -> Any:
    """A version-4 booking in the version-5 shape; any other version's, unchanged.

    Version 4 wrote the sale's figures flat and always measured; version 5 nests them under
    ``settlement``, which may be ``None``. A version-4 booking that already carries
    ``settlement`` is a shape no build writes, and is refused rather than read past.
    """
    if version != 4 or booking is None:
        return booking
    if "settlement" in booking:
        raise ValueError(
            "a schema-4 file carries a pending booking with 'settlement'; that key arrived "
            "at schema 5, so no build writes that shape"
        )
    # `.get`, so a figure that is missing reaches the model as `None` and is refused there
    # as corrupt, rather than raising a `KeyError` that `load` does not convert.
    nested = {key: booking.get(key) for key in _SCHEMA_4_BOOKING_FIGURES}
    kept = {key: value for key, value in booking.items() if key not in nested}
    return {**kept, "settlement": nested}


def _load_positions(version: object, entries: list[Any]) -> tuple[PositionRecord, ...]:
    """The position records back from their payload.

    **A VERSION-1 FILE CARRYING POSITIONS IS CORRUPT, NOT IGNORED.** No build
    writes one: version 1 predates the key. Reading past it would drop the
    records silently, which is the loss ``M5l-107`` names, so it is refused.

    **A VERSION-1 OR -2 FILE WHOSE POSITION RECORDS CARRY THE SCHEMA-3 KEYS IS
    CORRUPT FOR THE SAME REASON** (M5o H1, R-OD): no build writes that shape, and
    reading it as the older version would be reading past a key. An older file's
    records, which carry neither, load with ``settlement="settled"`` and
    ``settlement_attempts=0`` -- the state of every position before the field
    existed. At version 3 both keys are REQUIRED: a record that lost one is
    refused by :class:`PositionRecord` and not read as settled.
    """
    if version == 1 and entries:
        raise ValueError(
            f"a schema-1 file carries {len(entries)} position record(s); schema 1 "
            "predates positions, so no build writes that shape"
        )
    if version in (1, 2):
        upgraded = []
        for entry in entries:
            carried = [key for key in _SCHEMA_3_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "those keys arrived at schema 3, so no build writes that shape"
                )
            upgraded.append({**entry, "settlement": "settled", "settlement_attempts": 0})
        entries = upgraded
    if version in (1, 2, 3):
        # M5o H2 (R-OD's rule again): the key arrived at schema 4. An older file that
        # carries it is a shape no build writes, and reading it as the older version
        # would be reading past a key -- here, a SALE owed to the books.
        carried_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_4_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 4, so no build writes that shape"
                )
            carried_entries.append({**entry, "pending_booking": None})
        entries = carried_entries
    if version in (1, 2, 3, 4):
        # M5o H2b (the rule once more): the key arrived at schema 5, and a version-4
        # booking is nested into the version-5 shape.
        upgraded_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_5_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 5, so no build writes that shape"
                )
            upgraded_entries.append(
                {
                    **entry,
                    "pending_booking": _upgrade_booking(version, entry.get("pending_booking")),
                    "sale_settlement_attempts": 0,
                }
            )
        entries = upgraded_entries
    if version in (1, 2, 3, 4, 5):
        # M5o H5 (the rule once more): the keys arrived at schema 6. An older file that
        # carries them is a shape no build writes, and reading it as the older version would
        # be reading past a key -- here, a part of a position already sold.
        sixth_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_6_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "those keys arrived at schema 6, so no build writes that shape"
                )
            sixth_entries.append(
                {
                    **entry,
                    "exited_quantity": Decimal(0),
                    "exited_net_quote": Decimal(0),
                    "booked_exit_order_ids": (),
                }
            )
        entries = sixth_entries
    if version in (1, 2, 3, 4, 5, 6):
        # M5o H5b (the rule once more): the key arrived at schema 7. An older file that carries
        # it is a shape no build writes. And a record that has SOLD A PART was written under
        # the accumulated basis (schema 6), which allocated no cost to the part; reading it
        # under allocation would have to invent that cost, so it is refused and not guessed.
        seventh_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_7_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 7, so no build writes that shape"
                )
            if Decimal(str(entry.get("exited_quantity", "0"))) > 0:
                raise ValueError(
                    f"a schema-{version} position record for {entry.get('symbol')} has sold "
                    f"{entry.get('exited_quantity')} in parts under the accumulated cost basis, "
                    "which allocated no cost to them; this build allocates per part (R-OH-1) and "
                    "will not invent the cost. Resolve the position at the venue and release its "
                    "record with scripts/release_position.py under the build that wrote it"
                )
            seventh_entries.append({**entry, "exited_cost": Decimal(0)})
        entries = seventh_entries
    if version in (1, 2, 3, 4, 5, 6, 7):
        # M5o H5c (the rule once more): the key arrived at schema 8. An older file that carries
        # it is a shape no build writes, and reading it as the older version would be reading
        # past a key -- here, a sold part whose figure is owed.
        eighth_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_8_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 8, so no build writes that shape"
                )
            eighth_entries.append({**entry, "pending_parts": ()})
        entries = eighth_entries
    if version in (1, 2, 3, 4, 5, 6, 7, 8):
        # M5o H3 (the rule once more): the key arrived at schema 9. An older file that carries it
        # is a shape no build writes. The older record is read as "never recorded" (null), which
        # books gross and says so; it is NOT read as an empty list, which would assert that the
        # entry paid no commission.
        ninth_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_9_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 9, so no build writes that shape"
                )
            ninth_entries.append({**entry, "entry_fees": None})
        entries = ninth_entries
    if version in (1, 2, 3, 4, 5, 6, 7, 8, 9):
        # M5o P170 (H4, the rule once more): the key arrived at schema 10. An older file that
        # carries it is a shape no build writes. An older record reads as `None`, the whole
        # quantity, which is what every position before the key was placed for.
        tenth_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_10_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 10, so no build writes that shape"
                )
            tenth_entries.append({**entry, "protective_quantity": None})
        entries = tenth_entries
    if version in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10):
        # M5o P171 (H4 step 3(d), the rule once more): the key arrived at schema 11. An older file
        # that carries it is a shape no build writes. An older record reads as `0`: no residue
        # was ever recorded for it, and its held is re-derived at boot from its quantity and fees.
        eleventh_entries = []
        for entry in entries:
            carried = [key for key in _SCHEMA_11_POSITION_KEYS if key in entry]
            if carried:
                raise ValueError(
                    f"a schema-{version} file carries a position record with {carried}; "
                    "that key arrived at schema 11, so no build writes that shape"
                )
            eleventh_entries.append({**entry, "entry_dust": Decimal(0)})
        entries = eleventh_entries
    return tuple(PositionRecord(**entry) for entry in entries)


def _dump_ledger(ledger: LedgerRecord | None) -> dict[str, Any] | None:
    if ledger is None:
        return None
    return {
        "realised_pnl": _dump_money(ledger.realised_pnl),
        "pnl_date": ledger.pnl_date.isoformat(),
        "trades_count": ledger.trades_count,
    }


def _dump_history(history: dict[date, DayRecord]) -> dict[str, dict[str, Any]]:
    """Completed days, keyed by ISO date. Field by named field, as ever.

    **The key conversion is EXPLICIT because ``json.dumps`` would not do it.**
    ``default=`` handles unconvertible VALUES and never keys, so a ``date`` key
    reaching the serialiser raises ``TypeError: keys must be str...``. Converting
    here means the failure cannot arrive at write time, when the fallible step is
    supposed to have already run.

    ``sort_keys=True`` in :func:`_serialise` then orders these chronologically
    for free, because an ISO date sorts lexically. Convenient rather than
    load-bearing -- nothing reads the order.
    """
    return {
        day.isoformat(): {
            "realised": _dump_money(record.realised),
            "trades_count": record.trades_count,
        }
        for day, record in history.items()
    }


def _serialise(state: PersistedState) -> str:
    """The whole file as text. Pure, and it runs BEFORE anything is written.

    The fallible step precedes the irreversible one, as every multi-write
    method in this project does: if a value cannot be dumped, the existing
    file is still the last good one.
    """
    payload = {
        "schema": state.schema_version,
        "pending": [_dump_pending(record) for record in state.pending],
        "positions": [_dump_position(record) for record in state.positions],
        "ledger": _dump_ledger(state.ledger),
        "daily_history": _dump_history(state.daily_history),
        "lifetime_realised": _dump_optional_money(state.lifetime_realised),
        "saved_at": None if state.saved_at is None else state.saved_at.isoformat(),
        "orphan_sales": [_dump_orphan(record) for record in state.orphan_sales],
        "dust_closes": [_dump_dust(record) for record in state.dust_closes],
        "fee_blocks": [_dump_fee_block(record) for record in state.fee_blocks],
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def load(path: Path = DEFAULT_STORE_PATH) -> PersistedState | None:
    """The stored state, or ``None`` when no store exists yet.

    ``None`` is a first boot and is normal. Anything else that goes wrong
    raises :class:`StoreCorruptError` rather than degrading to an empty
    state.

    :raises StoreCorruptError: unreadable, unparseable, an unknown schema
        version, or a payload the models reject.
    """
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreCorruptError(f"{path} exists but could not be read: {exc}") from exc

    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise StoreCorruptError(f"{path} is not valid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise StoreCorruptError(f"{path} holds {type(payload).__name__}, not an object")

    version = payload.get("schema")
    if version not in _READABLE_SCHEMAS:
        readable = ", ".join(str(known) for known in _READABLE_SCHEMAS)
        raise StoreCorruptError(
            f"{path} declares schema {version!r}; this build reads {readable} only"
        )

    try:
        if version in (1, 2, 3, 4):
            # The keys that arrived at schema 5 are a shape no older build writes; reading
            # the file as the older version would read past them (here, a held orphan sale).
            carried_file_keys = [key for key in _SCHEMA_5_FILE_KEYS if key in payload]
            if carried_file_keys:
                raise ValueError(
                    f"a schema-{version} file carries {carried_file_keys}; those keys arrived "
                    "at schema 5, so no build writes that shape"
                )
        if version in (1, 2, 3, 4, 5, 6):
            # The key that arrived at schema 7: a shape no older build writes.
            carried_file_keys = [key for key in _SCHEMA_7_FILE_KEYS if key in payload]
            if carried_file_keys:
                raise ValueError(
                    f"a schema-{version} file carries {carried_file_keys}; that key arrived "
                    "at schema 7, so no build writes that shape"
                )
        if version in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11):
            # The key that arrived at schema 12: a shape no older build writes.
            carried_file_keys = [key for key in _SCHEMA_12_FILE_KEYS if key in payload]
            if carried_file_keys:
                raise ValueError(
                    f"a schema-{version} file carries {carried_file_keys}; that key arrived "
                    "at schema 12, so no build writes that shape"
                )
        return PersistedState(
            schema_version=SCHEMA_VERSION,
            fee_blocks=tuple(FeeBlockRecord(**entry) for entry in payload.get("fee_blocks", [])),
            dust_closes=tuple(DustCloseRecord(**entry) for entry in payload.get("dust_closes", [])),
            saved_at=payload.get("saved_at"),
            orphan_sales=tuple(
                OrphanSaleRecord(**entry) for entry in payload.get("orphan_sales", [])
            ),
            pending=tuple(_load_pending(entry, version) for entry in payload.get("pending", [])),
            # `.get` with a default, so a version-1 file -- which predates the
            # key -- loads with no positions; `_load_positions` refuses one that
            # carries some.
            positions=_load_positions(version, payload.get("positions", [])),
            ledger=(None if payload.get("ledger") is None else LedgerRecord(**payload["ledger"])),
            # `.get` with a default on every new key: a file written before this
            # commit carries none of them, and taking the default is exactly how
            # it goes on loading unchanged at schema 1.
            #
            # `date.fromisoformat` raises `ValueError` on a key that is not a
            # date, and `DayRecord(**entry)` raises `ValidationError` on a body
            # that is not one. Both are already in the `except` below, so a
            # corrupt history reaches `StoreCorruptError` rather than a silent
            # default -- which is the whole reason the conversion is explicit.
            daily_history={
                date.fromisoformat(day): DayRecord(**entry)
                for day, entry in payload.get("daily_history", {}).items()
            },
            lifetime_realised=payload.get("lifetime_realised"),
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise StoreCorruptError(f"{path} does not match the expected shape: {exc}") from exc


def save(
    state: PersistedState, path: Path = DEFAULT_STORE_PATH, *, keep_saved_at: bool = False
) -> None:
    """Write the state atomically and durably. Replaces any existing file.

    Serialise, write to a sibling temp file, ``flush``, ``os.fsync``, then
    ``os.replace``. The temp file is removed on every path that does not
    reach the replace, so a failed write leaves no debris beside the store.

    **``keep_saved_at`` IS R-OG-3, AND ONLY A TOOL PASSES IT.** The project owner's ruling,
    verbatim: *"Only the bot's own watermark writer advances the scan watermark. Every tool
    that saves state (release_position.py and any other) carries the existing watermark
    through unchanged."* ``saved_at`` is that watermark: the boot lists its own recent orders
    from it. A tool that stamped it would move it past the bot's downtime, and a sale the bot
    made just before it died, and never persisted, would then fall before the next boot's
    window and be found by nobody. With the flag the state's OWN ``saved_at`` is written as it
    stands -- including ``None``, which is not replaced by an invented time, because a file
    with no watermark is a file the boot scans from the start of its bound. **The default
    stamps, so the bot's every save is unchanged**, and the flag is keyword-only so a call
    cannot carry it by position.

    :raises OSError: the directory cannot be created or written.
    """
    # Stamped HERE and by no caller: a time handed in could be stale or invented, and the
    # boot's listing of recent orders starts from the instant this write was made. The one
    # exception is a TOOL's save, which carries the state's own value (R-OG-3, above).
    stamped = state if keep_saved_at else state.model_copy(update={"saved_at": utc_now()})
    payload = _serialise(stamped)  # fallible, and first
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + _TEMP_SUFFIX)
    try:
        # `newline=""` writes the string's own LF, never a platform CRLF: this
        # tree is LF-pinned and a store round-tripped through CRLF would still
        # parse, so nothing downstream would report it.
        with open(temp, "w", encoding="utf-8", newline="") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        # Best-effort, and deliberately swallowing: the write's own error is
        # what the caller needs, and a cleanup failure raised over it would
        # mask the cause -- the masking the nested-teardown rule prevents.
        with contextlib.suppress(OSError):  # pragma: no cover - cleanup of a cleanup
            temp.unlink(missing_ok=True)
        raise
