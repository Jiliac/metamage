"""Duel Commander ingest: per-source file discovery."""

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ingest.ingest_duel_commander import scan_duel_commander_files  # noqa: E402


def _touch(base: Path, relative: str) -> Path:
    path = base / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    return path


def test_getpaird_scan_keeps_only_duel_commander_files(tmp_path):
    main = _touch(
        tmp_path, "2026/10/31/duel-commander-main-event-quzmja-2026-10-31.json"
    )
    trial = _touch(
        tmp_path, "2026/10/30/trial-dc-10-duel-commander-dl52RurP-2026-10-30.json"
    )
    _touch(tmp_path, "2026/10/30/pauper-vendredi-matin-gybbhd-2026-10-30.json")

    assert scan_duel_commander_files(tmp_path, "GETPAIRD") == [trial, main]


def test_getpaird_scan_applies_date_filter(tmp_path):
    _touch(tmp_path, "2026/10/25/magic-o-mont-13-duel-commander-w8LOGi-2026-10-25.json")
    main = _touch(
        tmp_path, "2026/10/31/duel-commander-main-event-quzmja-2026-10-31.json"
    )
    later = _touch(tmp_path, "2026/11/01/duel-commander-rebound-vc27kb-2026-11-01.json")

    found = scan_duel_commander_files(tmp_path, "GETPAIRD", datetime(2026, 10, 30))

    assert found == [main, later]


def test_unknown_source_finds_nothing(tmp_path):
    _touch(tmp_path, "2026/10/31/duel-commander-main-event-quzmja-2026-10-31.json")

    assert scan_duel_commander_files(tmp_path, "NOPE") == []
