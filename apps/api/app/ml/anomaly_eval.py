"""Event-level scoring of anomaly detections against injected ground truth.

Both sides are counted as events, so precision and recall use the same unit:

- a ground-truth event is found when a detected event on the same meter overlaps its
  window, widened by `tolerance_hours` on each side;
- a detected event is a true positive when it overlaps any ground-truth window that way.

Detected events that match nothing are split in two. "Explained" events peak outside the
building's opening hours while occupants were recorded in that zone at that hour: the
synthetic generator switches HVAC on whenever someone is present, so these are real
after-hours runs that were simply never written to the ground-truth file. The remaining
ones are plain false positives. Strict precision counts every unmatched event as wrong;
the other precision leaves the explained ones out. Both are reported.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import pandas as pd

from app.energy.schedule import is_operating_hour


@dataclass(frozen=True)
class EventWindow:
    meter_id: str
    start: pd.Timestamp
    end: pd.Timestamp
    peak: pd.Timestamp
    building_id: str | None = None
    zone_id: str | None = None
    rising: bool = True


def _f1(p: float, r: float) -> float:
    return 2 * p * r / (p + r) if (p + r) > 0 else 0.0


def score_events(
    detected: Iterable[EventWindow],
    ground_truth: list[dict],
    tolerance_hours: int = 2,
    explained: Callable[[EventWindow], bool] | None = None,
) -> dict:
    tol = pd.Timedelta(hours=tolerance_hours)
    gt = [{**g, "_start": pd.Timestamp(g["start"]) - tol, "_end": pd.Timestamp(g["end"]) + tol} for g in ground_truth]
    by_meter: dict[str, list[dict]] = {}
    for g in gt:
        by_meter.setdefault(g["meter_id"], []).append(g)

    found: set[str] = set()
    tp = fp = n_explained = 0
    detected = list(detected)
    for ev in detected:
        hits = [g for g in by_meter.get(ev.meter_id, []) if ev.start <= g["_end"] and ev.end >= g["_start"]]
        if hits:
            tp += 1
            found.update(g["id"] for g in hits)
        elif explained is not None and explained(ev):
            n_explained += 1
        else:
            fp += 1

    n_det = len(detected)
    recall = len(found) / len(gt) if gt else 0.0
    precision_strict = tp / n_det if n_det else 0.0
    precision = tp / (tp + fp) if (tp + fp) else 0.0

    per_type: dict[str, dict] = {}
    for g in gt:
        t = per_type.setdefault(g["anomaly_type"], {"injected": 0, "found": 0})
        t["injected"] += 1
        t["found"] += int(g["id"] in found)

    return {
        "ground_truth_events": len(gt),
        "ground_truth_found": len(found),
        "detected_events": n_det,
        "true_positive_events": tp,
        "explained_after_hours_events": n_explained,
        "false_positive_events": fp,
        "recall": round(recall, 3),
        "precision": round(precision, 3),
        "precision_strict": round(precision_strict, 3),
        "f1": round(_f1(precision, recall), 3),
        "f1_strict": round(_f1(precision_strict, recall), 3),
        "per_type": per_type,
    }


def after_hours_occupancy_explainer(occupancy: pd.DataFrame, schedule: dict) -> Callable[[EventWindow], bool]:
    """True when a rising zone-meter event peaks outside opening hours with people in the zone."""
    occ = occupancy.copy()
    occ["timestamp"] = pd.to_datetime(occ["timestamp"])
    present = set(zip(occ.loc[occ["occupant_count"] >= 1, "zone_id"], occ.loc[occ["occupant_count"] >= 1, "timestamp"]))

    def explained(ev: EventWindow) -> bool:
        if not ev.rising or ev.zone_id is None or ev.building_id is None:
            return False
        if is_operating_hour(schedule, ev.building_id, ev.peak):
            return False
        return (ev.zone_id, ev.peak) in present

    return explained
