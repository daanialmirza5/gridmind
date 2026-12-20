"""Unit tests for the event-based anomaly detector and the event-level scorer, on small
hand-built series so every expected outcome is known in advance."""

import numpy as np
import pandas as pd

from app.ml.anomaly import find_events, score_readings
from app.ml.anomaly_eval import EventWindow, score_events

# Office open 08:00-18:00 on weekdays, closed at weekends.
SCHEDULE = {"bld-1": {d: (8, 18) for d in range(5)} | {5: None, 6: None}}


def _meter(weeks: int = 12, seed: int = 0, zone: str | None = "zone-1") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2026-01-05", periods=weeks * 168, freq="h")
    open_hours = (ts.dayofweek < 5) & (ts.hour >= 8) & (ts.hour < 18)
    kwh = np.where(open_hours, 20.0, 2.0) * rng.normal(1.0, 0.03, size=len(ts))
    return pd.DataFrame(
        {
            "meter_id": "MTR-1",
            "building_id": "bld-1",
            "zone_id": zone,
            "timestamp": ts,
            "energy_kwh": kwh,
            "occupancy": np.where(open_hours, 30, 0),
        }
    )


def _night(df: pd.DataFrame, day: str, hours: range) -> pd.Series:
    return df["timestamp"].isin([pd.Timestamp(day) + pd.Timedelta(hours=h) for h in hours])


def test_a_multi_hour_after_hours_run_is_one_event():
    df = _meter()
    run = _night(df, "2026-02-11", range(19, 23))  # Wednesday 19:00-22:00, nobody in
    df.loc[run, "energy_kwh"] = 18.0

    events = find_events(score_readings(df), SCHEDULE)

    assert len(events) == 1
    event = events[0]
    assert event.start == pd.Timestamp("2026-02-11 19:00") and event.end == pd.Timestamp("2026-02-11 22:00")
    assert event.evidence["duration_hours"] == 4
    assert event.probable_cause == "Abnormal after-hours consumption with no occupants recorded"
    assert event.severity in ("MEDIUM", "HIGH", "CRITICAL")


def test_after_hours_use_with_people_present_is_not_an_anomaly():
    df = _meter()
    run = _night(df, "2026-02-11", range(19, 21))
    df.loc[run, "energy_kwh"] = 18.0  # back to daytime level ...
    df.loc[run, "occupancy"] = 3  # ... because people stayed late

    assert find_events(score_readings(df), SCHEDULE) == []


def test_people_present_never_explain_a_reading_far_above_the_meters_normal_peak():
    df = _meter()
    run = _night(df, "2026-02-11", range(19, 20))
    df.loc[run, "energy_kwh"] = 200.0
    df.loc[run, "occupancy"] = 3

    events = find_events(score_readings(df), SCHEDULE)

    assert [e.timestamp for e in events] == [pd.Timestamp("2026-02-11 19:00")]


def test_a_single_spike_cannot_hide_itself_in_a_short_history():
    df = _meter(weeks=4)
    spike = _night(df, "2026-01-21", range(3, 4))
    df.loc[spike, "energy_kwh"] = 60.0

    events = find_events(score_readings(df), SCHEDULE)

    assert any(e.timestamp == pd.Timestamp("2026-01-21 03:00") for e in events)


def test_a_drop_during_opening_hours_is_reported_as_below_expected():
    df = _meter()
    outage = _night(df, "2026-02-11", range(10, 13))
    df.loc[outage, "energy_kwh"] = 0.5

    events = find_events(score_readings(df), SCHEDULE)

    assert len(events) == 1
    assert events[0].deviation_pct < 0
    assert events[0].probable_cause.startswith("Consumption well below")


def test_normal_noise_raises_nothing():
    assert find_events(score_readings(_meter(seed=3)), SCHEDULE) == []


def _gt(gid: str, meter: str, kind: str, start: str, end: str) -> dict:
    return {"id": gid, "meter_id": meter, "anomaly_type": kind, "start": start, "end": end}


def test_event_scoring_uses_events_on_both_sides():
    t = pd.Timestamp
    ground_truth = [
        _gt("GT-1", "M1", "after_hours_hvac", "2026-01-01 19:00", "2026-01-01 22:00"),
        _gt("GT-2", "M2", "meter_spike", "2026-01-02 03:00", "2026-01-02 03:00"),
    ]
    detected = [
        EventWindow("M1", t("2026-01-01 20:00"), t("2026-01-01 21:00"), t("2026-01-01 20:00")),  # hit
        EventWindow("M1", t("2026-01-01 23:00"), t("2026-01-01 23:00"), t("2026-01-01 23:00")),  # within 2 h: hit
        EventWindow("M1", t("2026-01-05 10:00"), t("2026-01-05 10:00"), t("2026-01-05 10:00")),  # miss
        EventWindow("M2", t("2026-01-03 03:00"), t("2026-01-03 03:00"), t("2026-01-03 03:00")),  # wrong day
    ]

    result = score_events(detected, ground_truth, tolerance_hours=2)

    assert result["ground_truth_found"] == 1
    assert result["true_positive_events"] == 2
    assert result["false_positive_events"] == 2
    assert result["recall"] == 0.5
    assert result["precision"] == 0.5
    assert result["per_type"] == {
        "after_hours_hvac": {"injected": 1, "found": 1},
        "meter_spike": {"injected": 1, "found": 0},
    }


def test_explained_detections_are_left_out_of_precision_but_not_strict_precision():
    t = pd.Timestamp
    ground_truth = [_gt("GT-1", "M1", "meter_spike", "2026-01-01 03:00", "2026-01-01 03:00")]
    detected = [
        EventWindow("M1", t("2026-01-01 03:00"), t("2026-01-01 03:00"), t("2026-01-01 03:00")),
        EventWindow("M1", t("2026-01-09 02:00"), t("2026-01-09 02:00"), t("2026-01-09 02:00")),
    ]

    result = score_events(detected, ground_truth, explained=lambda ev: ev.peak.day == 9)

    assert result["explained_after_hours_events"] == 1
    assert result["precision"] == 1.0
    assert result["precision_strict"] == 0.5
