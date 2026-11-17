"""``config.h7.yaml``, the H7 run's configuration, and the launch line that reads it (M5o P172, R-OI-4 (2)).

Fixtures H1 to H5 are ``docs/RUN_LEDGER.md`` section 139's. The values pinned are the ones
``docs/H7_RUNBOOK.md`` section 4 NAMES, read from ``config.h7.yaml`` and never from ``config.yaml``: the
file is a copy, and an owner edit to ``config.yaml`` must neither move H7 nor fail a test here.

Boot provenance is exercised against a REAL temporary git repository holding a byte copy of the file, with
the installed distribution modelled the way ``test_provenance.py`` models it, because the question is
whether the boot's own collection accepts a config of that name and refuses the same file untracked.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from decimal import Decimal
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from trading_bot.config.settings import get_settings
from trading_bot.core.enums import TradingMode
from trading_bot.main import _build_parser
from trading_bot.utils.provenance import Provenance, child_environment, collect_provenance

CONFIG = Path(__file__).resolve().parents[2] / "config.h7.yaml"
D = Decimal


def _settings(path: Path) -> Any:
    get_settings.cache_clear()
    return get_settings(str(path))


class TestTheFileLoads:
    def test_h1_it_is_a_testnet_config_with_the_override_exactly_one_tenth_of_a_percent(
        self,
    ) -> None:
        """H1: ``0.001`` arrives from YAML as a binary float and must be ``Decimal("0.001")``.

        MUTATIONS: the override a hundredth (survey ``y1``); the mode paper (``y2``); the line absent
        (``y6``).
        """
        settings = _settings(CONFIG)

        assert settings.mode is TradingMode.TESTNET
        assert settings.config.exchange.testnet_commission_rate_override == D("0.001")

    def test_h2_it_names_the_runbooks_pairs_strategy_and_risk(self) -> None:
        """H2: every value ``docs/H7_RUNBOOK.md`` section 4 names, and nothing it does not.

        MUTATIONS: ETHUSDT on one minute (``y3``); a fifth of equity per position (``y4``).
        """
        config = _settings(CONFIG).config

        assert [(p.symbol, p.timeframe, p.enabled) for p in config.trading.pairs] == [
            ("BTCUSDT", "1m", True),
            ("ETHUSDT", "5m", True),
        ]
        assert config.strategy.name == "sma_crossover"
        assert config.strategy.params == {"fast_period": 20, "slow_period": 50}
        risk = config.risk
        assert risk.position_sizing.fraction == D("0.02")
        assert risk.stop_loss.enabled is True
        assert risk.stop_loss.percent == D("2.0")
        assert risk.take_profit.enabled is True
        assert risk.take_profit.percent == D("4.0")
        assert risk.limits.max_open_positions == 3
        assert risk.max_position_staleness_s == 180.0
        assert risk.dispatch_deadline_s == 9.0
        assert risk.reconcile_deadline_s == 2.3

    def test_it_asks_for_no_live_credentials_and_no_secret(self) -> None:
        """A config holds no secrets, whatever else it holds (the file's own header says so)."""
        text = CONFIG.read_text(encoding="utf-8").lower()

        for word in ("api_key", "api_secret", "token:", "password"):
            assert word not in text


class TestTheLaunchLine:
    def test_h3_config_is_a_global_flag_before_the_subcommand(self) -> None:
        """H3: ``--config config.h7.yaml run --mode testnet``, the line the runbook gives."""
        args = _build_parser().parse_args(
            ["--config", "config.h7.yaml", "run", "--mode", "testnet"]
        )

        assert args.config == "config.h7.yaml"
        assert args.command == "run"
        assert args.mode is TradingMode.TESTNET


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=probe", "-c", "user.email=probe@invalid", *args],
        cwd=repo,
        env=child_environment(os.environ),
        capture_output=True,
        check=True,
        timeout=60,
    )
    return completed.stdout.decode("utf-8").strip()


def _record_hash(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def _install(root: Path, commit: str) -> tuple[Path, Path]:
    """A VCS-installed distribution at ``commit``, RECORD hashes intact; returns its dist-info and init."""
    files = {
        "trading_bot/__init__.py": b'__version__ = "0.1.0"\n',
        "trading_bot/main.py": b"VALUE = 1\n",
    }
    dist_info = root / "binance_trading_bot-0.1.0.dist-info"
    dist_info.mkdir(parents=True)
    rows = []
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        rows.append(f"{name},sha256={_record_hash(data)},{len(data)}")
    rows += [f"{dist_info.name}/METADATA,,", f"{dist_info.name}/RECORD,,"]
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: binance-trading-bot\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (dist_info / "RECORD").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": "file:///checkout", "vcs_info": {"vcs": "git", "commit_id": commit}}),
        encoding="utf-8",
    )
    return dist_info, root / "trading_bot" / "__init__.py"


def _boot_provenance(tmp_path: Path, *, tracked: bool) -> tuple[Provenance, str, Path]:
    """Collect provenance for a byte copy of ``config.h7.yaml`` in a real repository.

    Returns the facts, the digest the loader computed for the copy, and the copy's path.
    """
    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init", "-q")
    # Git for Windows switches fsmonitor on in its system config, and `add` and `commit` would start a
    # daemon that outlives this repository (M5n-274): the repository's own configuration turns it off.
    _git(repo, "config", "core.fsmonitor", "false")
    _git(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "keep.txt").write_bytes(b"keep\n")
    copy = repo / "config.h7.yaml"
    copy.write_bytes(CONFIG.read_bytes())
    _git(repo, "add", "keep.txt", *(["config.h7.yaml"] if tracked else []))
    _git(repo, "commit", "-q", "-m", "init")
    commit = _git(repo, "rev-parse", "HEAD")
    dist_info, init = _install(tmp_path / "site", commit)
    digest = _settings(copy).config_sha256
    facts = collect_provenance(
        copy.resolve(),
        digest,
        cwd=repo,
        module_file=init,
        find_distribution=lambda name: metadata.PathDistribution(dist_info),
    )
    return facts, digest, copy


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
class TestBootProvenanceForIt:
    def test_h4_a_tracked_copy_is_accepted_and_reports_its_own_path_and_digest(
        self, tmp_path: Path
    ) -> None:
        """H4: the boot's collection accepts a tracked ``config.h7.yaml`` with nothing refusing.

        The path and digest it would LOG are the file's, not ``config.yaml``'s.
        """
        facts, digest, copy = _boot_provenance(tmp_path, tracked=True)

        assert facts.refusal_reasons == (), facts.unknown_reasons
        assert facts.accepted
        assert facts.config_tracked is True
        assert facts.config_path is not None
        assert facts.config_path.name == "config.h7.yaml"
        assert os.path.samefile(facts.config_path, copy)
        assert facts.config_sha256 == digest
        fields = facts.log_fields()
        assert fields["config_tracked"] == "true"
        assert str(fields["config_path"]).endswith("config.h7.yaml")
        assert fields["config_sha256"] == digest

    def test_h5_the_same_file_untracked_is_refused(self, tmp_path: Path) -> None:
        """H5: nothing about the NAME makes it acceptable; only git tracking does.

        MUTATION: ``provenance._config_tracked`` answers tracked for an untracked file (survey ``y7``).
        """
        facts, _, _ = _boot_provenance(tmp_path, tracked=False)

        assert facts.accepted is False
        assert facts.config_tracked is False
        assert "config_tracked=false" in facts.refusal_reasons
