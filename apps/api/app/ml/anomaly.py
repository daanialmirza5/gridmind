"""Energy anomaly detection.

Each reading is compared with what the same meter normally uses at the same hour of the
week, and unusual hours are grouped into events.

1. Expected value: the median of the same meter at the same hour of the week over a
   7-week window centred on the reading. A median ignores the odd bad week, and the
   moving window follows the seasons, so a cold March week is compared with March rather
   than with the whole year.
2. Robust z-score: (actual - expected) / scale. The scale is the spread of that meter's
   residuals at that hour of the week across the whole history: the distance from their
   median to the 5th or 95th percentile, whichever is wider, and never less than 2% of
   the meter's 90th-percentile reading. Something that happens in a few weeks out of
   twenty-six widens the spread instead of raising an alarm every time.
3. An hour is flagged when |z| >= Z_THRESHOLD and the reading is at least
   MIN_DEVIATION_PCT away from the expected value.
4. Flagged hours on one meter that are at most MERGE_GAP_HOURS apart become one event.
   One event is stored per incident, timestamped at its strongest hour, with its start,
   end and length in the evidence, so a four-hour HVAC run is one alert, not four.
5. An after-hours rise is dropped when people were recorded during every flagged hour
   and the reading stays within the meter's normal peak: equipment following the people
   in the building is expected behaviour. After-hours
   load with nobody present is what an energy manager needs to see.

The threshold was chosen on development datasets (generator seeds 101-103) and is
reported on different, held-out seeds: see scripts/benchmark_anomaly_detection.py and
docs/anomaly_benchmark.md.

Known blind spot: a sensor that freezes on one asset is barely visible on a zone meter
that also sums other assets that keep changing.
"""

import json
import uuid
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from app.domain.intelligence import Anomaly
from app.energy.schedule import is_operating_hour, load_schedule

SEASONAL_WINDOW_WEEKS = 7
Z_THRESHOLD = 5.0
MIN_DEVIATION_PCT = 10.0
MERGE_GAP_HOURS = 2
SCALE_LOW_Q, SCALE_HIGH_Q = 0.05, 0.95
NORMAL_PEAK_Q = 0.99
# A meter's scale never drops below this share of its 90th-percentile reading, so a
# perfectly flat meter cannot produce huge z-scores from tiny wobbles.
SCALE_FLOOR_FRACTION = 0.02
DETECTION_METHOD = "seasonal_robust_z"


@dataclass
class DetectedAnomaly:
    meter_id: str
    building_id: str
    zone_id: str | None
    timestamp: pd.Timestamp
    expected_kwh: float
    actual_kwh: float
    deviation_pct: float
    z_score: float
    severity: str
    probable_cause: str
    evidence: dict
    start: pd.Timestamp | None = None
    end: pd.Timestamp | None = None


def _severity(z_score: float) -> str:
    az = abs(z_score)
    if az >= 25:
        return "CRITICAL"
    if az >= 10:
        return "HIGH"
    if az >= 6:
        return "MEDIUM"
    return "LOW"


def score_readings(readings: pd.DataFrame) -> pd.DataFrame:
    """Add expected_kwh, residual_kwh, scale_kwh, z_score and normal_peak_kwh columns (pure, no database)."""
    df = readings.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df["energy_kwh"] = df["energy_kwh"].astype(float)
    df = df.sort_values(["meter_id", "timestamp"]).reset_index(drop=True)
    df["hour_of_week"] = df["timestamp"].dt.dayofweek * 24 + df["timestamp"].dt.hour

    keys = ["meter_id", "hour_of_week"]
    df["expected_kwh"] = df.groupby(keys)["energy_kwh"].transform(
        lambda s: s.rolling(SEASONAL_WINDOW_WEEKS, center=True, min_periods=1).median()
    )
    df["residual_kwh"] = df["energy_kwh"] - df["expected_kwh"]

    # Each bucket's single largest and smallest residual are left out before measuring its
    # spread, so one big spike cannot hide itself, even in a short history.
    res = df.groupby(keys)["residual_kwh"]
    rank, size = res.rank(method="first"), res.transform("size")
    kept = df[((rank > 1) & (rank < size)) | (size <= 2)]
    q = kept.groupby(keys)["residual_kwh"].quantile([SCALE_LOW_Q, 0.5, SCALE_HIGH_Q]).unstack()
    spread = np.maximum(q[SCALE_HIGH_Q] - q[0.5], q[0.5] - q[SCALE_LOW_Q]).rename("spread")
    df = df.join(spread, on=keys)
    floor = SCALE_FLOOR_FRACTION * df.groupby("meter_id")["energy_kwh"].transform(lambda s: s.quantile(0.9))
    df["scale_kwh"] = np.maximum(df.pop("spread"), np.maximum(floor, 1e-6))
    df["z_score"] = df["residual_kwh"] / df["scale_kwh"]
    df["normal_peak_kwh"] = df.groupby("meter_id")["energy_kwh"].transform(lambda s: s.quantile(NORMAL_PEAK_Q))
    return df


def _flagged_hours(scored: pd.DataFrame) -> pd.DataFrame:
    expected = scored["expected_kwh"].abs().replace(0, np.nan)
    deviation_pct = (scored["residual_kwh"] / expected * 100).fillna(np.inf * np.sign(scored["residual_kwh"]))
    out = scored.assign(deviation_pct=deviation_pct)
    return out[(out["z_score"].abs() >= Z_THRESHOLD) & (out["deviation_pct"].abs() >= MIN_DEVIATION_PCT)]


def _occupied_rises(flagged: pd.DataFrame) -> set[tuple[str, pd.Timestamp]]:
    """(zone, hour) and (building, hour) keys where a zone meter rose while people were
    recorded in that zone."""
    if "occupancy" not in flagged:
        return set()
    occupants = pd.to_numeric(flagged["occupancy"], errors="coerce").fillna(0)
    rows = flagged[flagged["zone_id"].notna() & (occupants >= 1) & (flagged["residual_kwh"] > 0)]
    return set(zip(rows["zone_id"], rows["timestamp"])) | set(zip(rows["building_id"], rows["timestamp"]))


def _explained_by_occupants(event: pd.DataFrame, schedule: dict, occupied: set) -> bool:
    """True for an after-hours rise with people present in every flagged hour. A zone meter
    needs a rise with occupants in its own zone; a building main meter needs a zone of the
    same building that rose with occupants present at the same hour. People never explain
    a reading above the meter's normal peak (its 99th percentile)."""
    if (event["residual_kwh"] < 0).any() or (event["energy_kwh"] > event["normal_peak_kwh"]).any():
        return False
    if any(is_operating_hour(schedule, b, ts) for b, ts in zip(event["building_id"], event["timestamp"])):
        return False
    owner = event["zone_id"].where(event["zone_id"].notna(), event["building_id"])
    return all(key in occupied for key in zip(owner, event["timestamp"]))


def _cause(peak: pd.Series, operating: bool, duration_hours: int) -> str:
    if peak["residual_kwh"] < 0:
        return "Consumption well below the expected pattern (possible outage, meter fault or schedule change)"
    if not operating:
        return "Abnormal after-hours consumption with no occupants recorded"
    if duration_hours >= 24:
        return "Consumption has stayed above the expected pattern for a day or more (possible degraded equipment)"
    return "Consumption significantly above the expected pattern for this hour"


def find_events(scored: pd.DataFrame, schedule: dict) -> list[DetectedAnomaly]:
    """Group flagged hours into one DetectedAnomaly per incident."""
    flagged = _flagged_hours(scored)
    occupied = _occupied_rises(flagged)
    results: list[DetectedAnomaly] = []
    for meter_id, group in flagged.groupby("meter_id", sort=True):
        group = group.sort_values("timestamp")
        gaps = group["timestamp"].diff() > pd.Timedelta(hours=MERGE_GAP_HOURS)
        for _, event in group.groupby(gaps.cumsum()):
            if _explained_by_occupants(event, schedule, occupied):
                continue
            peak = event.loc[event["z_score"].abs().idxmax()]
            start, end = event["timestamp"].min(), event["timestamp"].max()
            duration_hours = int((end - start) / pd.Timedelta(hours=1)) + 1
            operating = is_operating_hour(schedule, peak["building_id"], peak["timestamp"])
            z = float(peak["z_score"])
            deviation = float(peak["deviation_pct"])
            deviation = float(np.sign(deviation)) * 999.0 if not np.isfinite(deviation) else deviation
            expected, actual = round(float(peak["expected_kwh"]), 2), round(float(peak["energy_kwh"]), 2)
            results.append(
                DetectedAnomaly(
                    meter_id=meter_id,
                    building_id=peak["building_id"],
                    zone_id=peak["zone_id"] if pd.notna(peak["zone_id"]) else None,
                    timestamp=peak["timestamp"],
                    expected_kwh=expected,
                    actual_kwh=actual,
                    deviation_pct=round(deviation, 1),
                    z_score=round(z, 2),
                    severity=_severity(z),
                    probable_cause=_cause(peak, operating, duration_hours),
                    start=start,
                    end=end,
                    evidence={
                        "meter_id": meter_id,
                        "timestamp": peak["timestamp"].isoformat(),
                        "event_start": start.isoformat(),
                        "event_end": end.isoformat(),
                        "duration_hours": duration_hours,
                        "flagged_hours": int(len(event)),
                        "expected_kwh": expected,
                        "actual_kwh": actual,
                        "scale_kwh": round(float(peak["scale_kwh"]), 3),
                        "z_score": round(z, 2),
                        "z_threshold": Z_THRESHOLD,
                        "operating_hour": operating,
                        "detection_methods": [DETECTION_METHOD],
                        "expected_value_method": (
                            f"median of the same hour of week over {SEASONAL_WINDOW_WEEKS} weeks centred on the reading"
                        ),
                    },
                )
            )
    results.sort(key=lambda a: a.timestamp)
    return results


def detect_anomalies(db: Session, readings: pd.DataFrame) -> list[DetectedAnomaly]:
    if readings.empty:
        return []
    return find_events(score_readings(readings), load_schedule(db))


def persist_anomalies(db: Session, anomalies: list[DetectedAnomaly]) -> int:
    for a in anomalies:
        db.add(
            Anomaly(
                id=f"ANOM-{uuid.uuid4().hex[:10]}",
                meter_id=a.meter_id,
                building_id=a.building_id,
                timestamp=a.timestamp,
                expected_kwh=a.expected_kwh,
                actual_kwh=a.actual_kwh,
                deviation_pct=a.deviation_pct,
                severity=a.severity,
                detection_method=DETECTION_METHOD,
                probable_cause=a.probable_cause,
                evidence_json=json.dumps(a.evidence, default=str),
            )
        )
    db.commit()
    return len(anomalies)
