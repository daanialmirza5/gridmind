"""Benchmark the anomaly detector on fresh synthetic datasets it was not tuned on.

The generator is run once per seed (6 months, hourly, same buildings as the demo seed).
Detector thresholds were chosen on the development seeds only; the report covers the
held-out test seeds, plus the previous detector's rules for comparison. No database is
needed: everything runs in memory.

Usage (from apps/api):
    python -m scripts.benchmark_anomaly_detection           # held-out report -> docs/anomaly_benchmark.md
    python -m scripts.benchmark_anomaly_detection --tune    # threshold search on the development seeds
"""

from __future__ import annotations

import argparse
import itertools
import statistics
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ml import anomaly  # noqa: E402
from app.ml.anomaly_eval import EventWindow, after_hours_occupancy_explainer, score_events  # noqa: E402
from seed.structure import build_structure  # noqa: E402
from seed.timeseries import SCHEDULES, SyntheticEnergyGenerator  # noqa: E402

DEV_SEEDS = (101, 102, 103)
TEST_SEEDS = (42, 201, 202, 203, 204, 205, 206, 207)
END = pd.Timestamp("2026-09-11 00:00:00")
START = END - pd.Timedelta(days=182)
DROPOUT_FRACTION = 0.002  # same share of missing readings as the demo seed
REPORT_PATH = Path(__file__).resolve().parents[3] / "docs" / "anomaly_benchmark.md"
TYPES = ("after_hours_hvac", "meter_spike", "peak_demand_event", "unusual_base_load", "sensor_outage")


def generate(seed: int):
    buildings = build_structure("org-benchmark")
    readings, _weather, occupancy, ground_truth = SyntheticEnergyGenerator(buildings, START, END, seed=seed).generate()
    drop = np.random.default_rng(seed + 7).choice(
        len(readings), size=int(len(readings) * DROPOUT_FRACTION), replace=False
    )
    readings = readings.drop(index=drop).reset_index(drop=True)
    schedule = {b.id: dict(SCHEDULES[b.kind]) for b in buildings}
    gt = [
        {"id": g.id, "meter_id": g.meter_id, "anomaly_type": g.anomaly_type, "start": g.start, "end": g.end}
        for g in ground_truth
    ]
    return readings, occupancy, gt, schedule


def _windows(events: list[anomaly.DetectedAnomaly]) -> list[EventWindow]:
    return [
        EventWindow(a.meter_id, a.start, a.end, a.timestamp, a.building_id, a.zone_id, a.deviation_pct >= 0)
        for a in events
    ]


def legacy_events(readings: pd.DataFrame) -> list[EventWindow]:
    """The previous rules: |z| >= 2.2 against a whole-period (meter, weekday, hour) mean and
    std, AND outside the meter's whole-period IQR fence, AND >= 15% off. Flagged hours are
    grouped with the same 2-hour gap rule so both detectors are scored on events."""
    df = readings.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df["dow"], df["hour"] = df["timestamp"].dt.dayofweek, df["timestamp"].dt.hour
    grp = df.groupby(["meter_id", "dow", "hour"])["energy_kwh"]
    df["expected"], df["std"] = grp.transform("mean"), grp.transform("std").fillna(0.0)
    std = df["std"].where(df["std"] > 1e-6, np.maximum(df["expected"] * 0.1, 0.05))
    z = (df["energy_kwh"] - df["expected"]) / std
    q1 = df.groupby("meter_id")["energy_kwh"].transform(lambda s: s.quantile(0.25))
    q3 = df.groupby("meter_id")["energy_kwh"].transform(lambda s: s.quantile(0.75))
    iqr = q3 - q1
    outside = (df["energy_kwh"] < q1 - 1.5 * iqr) | (df["energy_kwh"] > q3 + 1.5 * iqr)
    dev = ((df["energy_kwh"] - df["expected"]) / df["expected"].replace(0, np.nan) * 100).fillna(0.0)
    df["z"] = z
    flagged = df[(z.abs() >= 2.2) & outside & (dev.abs() >= 15)].sort_values(["meter_id", "timestamp"])
    out = []
    for meter_id, g in flagged.groupby("meter_id"):
        gaps = g["timestamp"].diff() > pd.Timedelta(hours=anomaly.MERGE_GAP_HOURS)
        for _, ev in g.groupby(gaps.cumsum()):
            peak = ev.loc[ev["z"].abs().idxmax()]
            zone = peak["zone_id"] if pd.notna(peak["zone_id"]) else None
            out.append(
                EventWindow(
                    meter_id,
                    ev["timestamp"].min(),
                    ev["timestamp"].max(),
                    peak["timestamp"],
                    peak["building_id"],
                    zone,
                    bool(peak["z"] >= 0),
                )
            )
    return out


def tune() -> None:
    data = []
    for seed in DEV_SEEDS:
        readings, occupancy, gt, schedule = generate(seed)
        data.append(
            (anomaly.score_readings(readings), gt, schedule, after_hours_occupancy_explainer(occupancy, schedule))
        )
        print(f"scored dev seed {seed}", flush=True)
    rows = []
    for z_threshold, min_dev in itertools.product((2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 6.0, 8.0), (10.0, 15.0, 25.0)):
        anomaly.Z_THRESHOLD, anomaly.MIN_DEVIATION_PCT = z_threshold, min_dev
        res = [score_events(_windows(anomaly.find_events(s, sch)), gt, explained=ex) for s, gt, sch, ex in data]
        rows.append(
            (
                statistics.mean(r["f1"] for r in res),
                statistics.mean(r["recall"] for r in res),
                statistics.mean(r["precision"] for r in res),
                statistics.mean(r["precision_strict"] for r in res),
                z_threshold,
                min_dev,
            )
        )
    rows.sort(reverse=True)
    print("f1    recall precision precision_strict z_threshold min_deviation_pct")
    for r in rows[:12]:
        print(f"{r[0]:.3f} {r[1]:.3f}  {r[2]:.3f}     {r[3]:.3f}            {r[4]:<11} {r[5]}")


def _mean_sd(values: list[float]) -> str:
    return f"{statistics.mean(values):.3f} ± {statistics.stdev(values):.3f}" if len(values) > 1 else f"{values[0]:.3f}"


def report() -> str:
    per_seed = []
    n_meters = 0
    for seed in TEST_SEEDS:
        readings, occupancy, gt, schedule = generate(seed)
        n_meters = readings["meter_id"].nunique()
        explainer = after_hours_occupancy_explainer(occupancy, schedule)
        new = score_events(
            _windows(anomaly.find_events(anomaly.score_readings(readings), schedule)), gt, explained=explainer
        )
        old = score_events(legacy_events(readings), gt, explained=explainer)
        per_seed.append((seed, old, new))
        print(
            f"seed {seed}: new f1={new['f1']} recall={new['recall']} | legacy f1={old['f1']} recall={old['recall']}",
            flush=True,
        )

    def col(which: int, key: str) -> list[float]:
        return [row[which][key] for row in per_seed]

    lines = [
        "# Anomaly detection benchmark",
        "",
        "Generated by `apps/api/scripts/benchmark_anomaly_detection.py`. Every number is computed;",
        "re-run the script to reproduce it.",
        "",
        "## Set-up",
        "",
        f"- Data: the project's synthetic generator, 6 months of hourly readings for {n_meters} meters "
        "in 3 buildings, with anomalies injected and logged as ground truth, and "
        f"{DROPOUT_FRACTION:.1%} of readings dropped to mimic missing data.",
        f"- Thresholds were chosen on development seeds {', '.join(map(str, DEV_SEEDS))} only "
        f"(`--tune`). The tables below use held-out seeds {', '.join(map(str, TEST_SEEDS))}.",
        "- Scoring is per event on both sides (see `app/ml/anomaly_eval.py`): a ground-truth",
        "  event counts as found if a detected event on the same meter overlaps it within 2 hours.",
        "- *Explained* detections peak outside opening hours while occupants were recorded in that",
        "  zone. The generator turns HVAC on whenever someone is present, so these are real",
        "  after-hours runs that are missing from the ground-truth file. **Strict precision** counts",
        "  them as false positives; **precision** leaves them out. Both are shown.",
        f"- Detector settings: |z| ≥ {anomaly.Z_THRESHOLD:g}, "
        f"deviation ≥ {anomaly.MIN_DEVIATION_PCT:g}%, events merged across gaps of ≤ {anomaly.MERGE_GAP_HOURS} hours.",
        "",
        f"## Held-out results (mean ± standard deviation over {len(TEST_SEEDS)} seeds)",
        "",
        "| Detector | Recall | Precision | Strict precision | F1 | Strict F1 | Detected events per dataset |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, i in (("Previous rules (z-score + whole-meter IQR)", 1), ("Current detector", 2)):
        lines.append(
            f"| {name} | {_mean_sd(col(i, 'recall'))} | {_mean_sd(col(i, 'precision'))} | "
            f"{_mean_sd(col(i, 'precision_strict'))} | {_mean_sd(col(i, 'f1'))} | {_mean_sd(col(i, 'f1_strict'))} | "
            f"{statistics.mean(col(i, 'detected_events')):.1f} |"
        )
    old_r, new_r = statistics.mean(col(1, "recall")), statistics.mean(col(2, "recall"))
    old_p, new_p = statistics.mean(col(1, "precision")), statistics.mean(col(2, "precision"))
    wins = sum(row[2]["f1"] > row[1]["f1"] for row in per_seed)
    lines += [
        "",
        "**Reading the results.** This is a trade-off, not a clean win. The current detector finds "
        f"{new_r:.0%} of injected anomalies against {old_r:.0%} for the previous rules, but "
        f"leaving out explained alerts, {new_p:.0%} of its alerts match an injected anomaly "
        f"against {old_p:.0%}. "
        f"F1 is higher on {wins} of {len(per_seed)} held-out seeds and the means are within one "
        "standard deviation of each other. The gain is in recall on the cases that cost money: "
        "after-hours HVAC and sustained base-load rises. The previous rules miss many of the "
        "after-hours runs because a whole-meter IQR fence cannot see a night-time reading that is "
        "only as high as a normal afternoon.",
        "",
        "Also tried on the development seeds and dropped because it lowered F1: a second rule "
        "flagging hours whose 24-hour mean z-score stayed high.",
    ]
    lines += [
        "",
        "## Recall by anomaly type (all held-out seeds pooled)",
        "",
        "| Type | Injected | Found, previous rules | Found, current detector |",
        "|---|---:|---:|---:|",
    ]
    for t in TYPES:
        injected = sum(r[2]["per_type"].get(t, {}).get("injected", 0) for r in per_seed)
        old_found = sum(r[1]["per_type"].get(t, {}).get("found", 0) for r in per_seed)
        new_found = sum(r[2]["per_type"].get(t, {}).get("found", 0) for r in per_seed)
        if injected:
            lines.append(
                f"| {t} | {injected} | {old_found} ({old_found / injected:.0%}) | {new_found} ({new_found / injected:.0%}) |"
            )
    lines += [
        "",
        "## Per seed (current detector)",
        "",
        "| Seed | Injected | Found | Detected | Matched | Explained | False positives |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for seed, _old, new in per_seed:
        lines.append(
            f"| {seed} | {new['ground_truth_events']} | {new['ground_truth_found']} | {new['detected_events']} | "
            f"{new['true_positive_events']} | {new['explained_after_hours_events']} | {new['false_positive_events']} |"
        )
    lines += [
        "",
        "## Limits",
        "",
        "- `sensor_outage` freezes only the HVAC part of a zone, while the zone meter also sums",
        "  lighting and equipment that keep changing. The meter reading therefore barely moves,",
        "  and most of these are not visible to any detector that only sees the meter.",
        "- The data is synthetic. The numbers show the method works on the patterns this generator",
        "  makes; they are not a claim about real buildings.",
        "- The expected value uses a window centred on each reading, so it suits reviewing",
        "  history. The newest 3 weeks are compared with fewer weeks of data.",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tune", action="store_true", help="search thresholds on the development seeds")
    args = parser.parse_args()
    if args.tune:
        tune()
        return
    text = report()
    REPORT_PATH.write_text(text, encoding="utf-8")
    print(f"written {REPORT_PATH}")


if __name__ == "__main__":
    main()
