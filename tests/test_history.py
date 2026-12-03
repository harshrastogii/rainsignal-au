"""Tests for reading 09:00 and 15:00 from BoM's 72-hour history bundles.

Scheduled runs start late, so the readings the models need are taken from the
history instead of hoped for live. These check that only the right readings are
kept, that the state product's own record wins where both exist, and that the
since-9am rainfall is accepted for Rainfall only when it covers exactly the day.
"""
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collector.collect as collect
from collector.assemble import assemble_day
from collector.bom_ftp import history_bundle, parse_product
from collector.collect import COLUMNS, nearest_to_targets, setup_db
from collector.normalise import validate

DARWIN = ZoneInfo("Australia/Darwin")
NOW = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)


def history_xml(times, bom_id="014015"):
    """One station, one period per local time, shaped like IDx60910.<wmo>.xml."""
    periods = "".join(
        f'<period time-local="{t}" time-utc="{datetime.fromisoformat(t).astimezone(timezone.utc).isoformat()}">'
        f'<level><element type="air_temperature">{20 + i}</element>'
        f'<element type="rel-humidity">60</element><element type="msl_pres">1012.0</element>'
        f'<element type="wind_dir">NE</element><element type="wind_spd_kmh">9</element></level></period>'
        for i, t in enumerate(times))
    return (f'<?xml version="1.0"?><product><observations><station bom-id="{bom_id}" '
            f'stn-name="DARWIN AIRPORT" lat="-12.4" lon="130.9">{periods}</station>'
            f'</observations></product>').encode()


def test_history_bundle_name():
    assert history_bundle("IDD60920") == "IDD60910"
    with pytest.raises(ValueError):
        history_bundle("IDD60801")


def test_parse_product_reads_every_period_only_when_asked():
    xml = history_xml(["2026-09-08T09:30:00+09:30", "2026-09-08T09:00:00+09:30"])
    assert len(parse_product(xml, "IDD60920")) == 1                 # state product: latest only
    assert len(parse_product(xml, "IDD60920", all_periods=True)) == 2


def test_nearest_to_targets_keeps_one_reading_per_slot():
    times = [f"2026-09-08T{h}+09:30" for h in
             ("08:30:00", "09:00:00", "09:30:00", "12:00:00", "14:30:00", "15:30:00", "21:00:00")]
    readings = [validate(o) for o in parse_product(history_xml(times), "IDD60920", all_periods=True)]
    kept = sorted(r.observed_local for r in nearest_to_targets(readings, DARWIN))
    # 09:00 exactly; for 15:00 both neighbours are 30 min off and either is acceptable
    assert kept[0] == "2026-09-08T09:00:00+09:30"
    assert len(kept) == 2 and kept[1] in ("2026-09-08T14:30:00+09:30", "2026-09-08T15:30:00+09:30")


def test_nearest_to_targets_drops_readings_outside_tolerance():
    readings = [validate(o) for o in parse_product(
        history_xml(["2026-09-08T10:00:00+09:30", "2026-09-08T16:00:00+09:30"]),
        "IDD60920", all_periods=True)]
    assert nearest_to_targets(readings, DARWIN) == []                 # 60 min off each target


def test_history_never_replaces_the_state_products_reading(monkeypatch):
    times = ["2026-09-08T09:00:00+09:30", "2026-09-08T15:00:00+09:30"]
    monkeypatch.setattr(collect, "fetch_history",
                        lambda product, wmo_ids: {"94120": history_xml(times)} if product == "IDD60920" else {})
    # this run's live reading for Darwin is the 15:00 one
    current_obs = parse_product(history_xml(["2026-09-08T15:00:00+09:30"]), "IDD60920")[0]
    picked, errors = collect.history_readings({"Darwin": validate(current_obs)})
    assert errors == {}
    assert [r.observed_local for r in picked if r.location == "Darwin"] == ["2026-09-08T09:00:00+09:30"]


def test_a_failed_bundle_is_recorded_not_raised(monkeypatch):
    def boom(product, wmo_ids):
        raise RuntimeError("FTP down")
    monkeypatch.setattr(collect, "fetch_history", boom)
    picked, errors = collect.history_readings({})
    assert picked == [] and errors and all("FTP down" in v for v in errors.values())


# ------------------------------------------------------- Rainfall from the 09:00 count
def put(db, local_iso, **kw):
    vals = {n: None for n, _ in COLUMNS}
    local = datetime.fromisoformat(local_iso)
    vals.update(location="Darwin", bom_id="014015", observed_local=local_iso,
                observed_utc=local.astimezone(timezone.utc).isoformat(),
                collected_utc=NOW.isoformat(), n_present=0, n_rejected=0)
    windows = kw.pop("windows", None)
    vals.update(kw)
    if windows:
        vals["windows_json"] = json.dumps(windows)
    db.execute(f"INSERT OR REPLACE INTO observations VALUES ({','.join('?' * len(COLUMNS))})",
               tuple(vals[n] for n, _ in COLUMNS))
    db.commit()


@pytest.fixture
def db_path(tmp_path):
    setup_db(tmp_path / "obs.db").close()
    return tmp_path / "obs.db"


def rain_window(start, end):
    return {"rainfall": {"start": start, "end": end, "instance": None}}


def test_since_9am_count_at_9am_gives_the_days_rainfall(db_path):
    import sqlite3
    db = sqlite3.connect(db_path)
    put(db, "2026-09-08T09:00:00+09:30", rainfall=6.4,
        windows=rain_window("2026-09-07T09:00:00+09:30", "2026-09-08T09:00:00+09:30"))
    r = assemble_day(db_path, "Darwin", date(2026, 9, 8), now_utc=NOW)
    assert r.values["Rainfall"] == 6.4 and r.values["RainToday"] == "Yes"
    assert r.provenance["Rainfall"]["element"] == "rainfall"


def test_a_count_short_of_24_hours_is_not_the_days_rainfall(db_path):
    import sqlite3
    db = sqlite3.connect(db_path)
    put(db, "2026-09-08T08:30:00+09:30", rainfall=6.2,          # 23.5 hours: not the day
        windows=rain_window("2026-09-07T09:00:00+09:30", "2026-09-08T08:30:00+09:30"))
    r = assemble_day(db_path, "Darwin", date(2026, 9, 8), now_utc=NOW)
    assert r.values["Rainfall"] is None and "Rainfall" in r.missing


def test_rainfall_24hr_is_still_preferred(db_path):
    import sqlite3
    db = sqlite3.connect(db_path)
    put(db, "2026-09-08T09:00:00+09:30", rainfall=6.4,
        windows=rain_window("2026-09-07T09:00:00+09:30", "2026-09-08T09:00:00+09:30"))
    put(db, "2026-09-08T12:00:00+09:30", rainfall_24hr=6.5,
        windows={"rainfall_24hr": {"start": "2026-09-07T09:00:00+09:30",
                                   "end": "2026-09-08T09:00:00+09:30", "instance": None}})
    r = assemble_day(db_path, "Darwin", date(2026, 9, 8), now_utc=NOW)
    assert r.values["Rainfall"] == 6.5 and r.provenance["Rainfall"]["element"] == "rainfall_24hr"
