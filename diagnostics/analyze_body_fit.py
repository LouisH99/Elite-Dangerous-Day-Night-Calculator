"""Compare stored models and leave-one-out fits without writing to the database."""
from __future__ import annotations

import argparse
import itertools
import json
import math
from pathlib import Path
import sqlite3
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import elite_daynight_db as db
import elite_daynight_model_v16 as model


def residuals(fitted, pairs):
    rows = []
    for obs_id, obs in pairs:
        altitude, heading = fitted.predict(obs.timestamp_utc, obs.lat, obs.lon)
        rows.append({
            "id": obs_id,
            "altitude_error_deg": None if obs.target_altitude is None else altitude - obs.target_altitude,
            "heading_error_deg": None if obs.heading is None else model.wrap180(heading - obs.heading),
        })
    return rows


def compare_fit(system, body, pairs, all_pairs, geometry, omitted=None):
    fitted = model.fit_model(body, [obs for _, obs in pairs], use_heading=True,
                             system=system, sun_geometry_mode=geometry)
    result = {
        "geometry": geometry, "omitted_id": omitted,
        "rotation_period_hours": body["RotationPeriod"] / 3600,
        "rms_altitude_deg": fitted.rms_altitude,
        "rms_heading_deg": fitted.rms_heading,
        "residuals": residuals(fitted, all_pairs),
    }
    print(json.dumps(result), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--body-id", required=True, type=int)
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--leave-one-out", action="store_true")
    parser.add_argument("--period-check", action="store_true", help="Test orbital/apparent-period hypotheses in memory only")
    parser.add_argument("--output")
    args = parser.parse_args()
    con = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM bodies WHERE id = ?", (args.body_id,)).fetchone()
        if row is None:
            raise ValueError("Body not found")
        system, body = db.raw_system_and_body(con, int(row["system_id"]), args.body_id)
        pairs = db.observations_for_body(con, args.body_id, include_unreviewed=True)
        result = {
            "body": dict(row),
            "observations": [dict(r) for r in con.execute(
                "SELECT id, timestamp_utc, lat, lon, elevation, heading, review_status FROM observations WHERE body_id = ? ORDER BY timestamp_utc",
                (args.body_id,))],
            "unfinished_jobs": [dict(r) for r in con.execute(
                "SELECT * FROM background_fit_jobs WHERE status IN ('queued', 'running') ORDER BY id")],
            "stored_models": [], "direction_changes": [], "comparisons": [],
        }
        for mode in ("approved", "provisional"):
            try:
                _, fitted, fit_id = db.model_from_active_fit(con, args.body_id, mode)
                result["stored_models"].append({"mode": mode, "fit_id": fit_id,
                    "geometry": fitted.sun_geometry_mode, "residuals": residuals(fitted, pairs)})
            except ValueError:
                pass
        # Reconstruct the observed sun direction in the planet's surface frame.
        directions = {}
        for obs_id, obs in pairs:
            if obs.elevation is None or obs.heading is None:
                continue
            up, north, east = model.local_vectors(obs.lat, obs.lon, 1)
            alt, az = math.radians(obs.elevation), math.radians(obs.heading)
            directions[obs_id] = math.sin(alt) * up + math.cos(alt) * (math.cos(az) * north + math.sin(az) * east)
        for (i, obs), (j, other) in itertools.combinations(pairs, 2):
            if i not in directions or j not in directions:
                continue
            dt = (other.timestamp_utc - obs.timestamp_utc).total_seconds()
            angle = math.degrees(math.acos(float(np.clip(np.dot(directions[i], directions[j]), -1, 1))))
            result["direction_changes"].append({"ids": [i, j], "hours": dt / 3600,
                "observed_angle_deg": angle,
                "rotation_angle_deg_modulo_360": (dt / body["RotationPeriod"] * 360) % 360})
    finally:
        con.close()
    print(json.dumps(result, indent=2), flush=True)
    if args.compare:
        for geometry in ("legacy_distant", "recursive_source"):
            result["comparisons"].append(compare_fit(system, body, pairs, pairs, geometry))
    if args.leave_one_out:
        for omitted, _ in pairs:
            subset = [(i, obs) for i, obs in pairs if i != omitted]
            result["comparisons"].append(compare_fit(system, body, subset, pairs, "legacy_distant", omitted))
    if args.period_check:
        for period in (body["OrbitalPeriod"], *model.apparent_mean_periods(body)):
            if math.isfinite(period) and period > 0:
                trial_body = dict(body, RotationPeriod=period)
                result["comparisons"].append(compare_fit(system, trial_body, pairs, pairs, "legacy_distant"))
    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
