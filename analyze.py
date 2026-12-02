#!/usr/bin/env python3
"""Post-run analysis from Intervals.icu → text + PNG charts for Telegram."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import requests

import suunto_uploader as su

BASE = "https://intervals.icu/api/v1"


@dataclass
class PlanStep:
    distance_m: float
    target_pace_s: int | None  # secs/km, None for Z2 / Race Pace / easy
    label: str


@dataclass
class ActualStep:
    distance_m: float
    pace_s: int | None
    avg_hr: float | None
    max_hr: float | None
    duration_s: float


def _auth() -> tuple[str, str]:
    if not su.INTERVALS_API_KEY or not su.INTERVALS_ATHLETE_ID:
        raise RuntimeError("INTERVALS_API_KEY and INTERVALS_ATHLETE_ID are required")
    return ("API_KEY", su.INTERVALS_API_KEY)


def _get(path: str, **params: Any) -> Any:
    r = requests.get(f"{BASE}{path}", params=params or None, auth=_auth(), timeout=60)
    r.raise_for_status()
    return r.json()


def pace_str(secs_per_km: int | None) -> str:
    if secs_per_km is None or secs_per_km <= 0:
        return "—"
    m, s = divmod(int(round(secs_per_km)), 60)
    return f"{m}:{s:02d}"


def speed_to_pace_s(speed_mps: float | None) -> int | None:
    if not speed_mps or speed_mps <= 0:
        return None
    return int(round(1000.0 / speed_mps))


def parse_plan_steps(description: str) -> list[PlanStep]:
    steps: list[PlanStep] = []
    for raw in (description or "").splitlines():
        line = raw.strip()
        if not line.startswith("-"):
            continue
        line = line.lstrip("- ").strip()
        dm = re.match(r"^(\d+(?:\.\d+)?)\s*km\b(.*)$", line, re.I)
        if not dm:
            continue
        dist_m = float(dm.group(1)) * 1000.0
        rest = dm.group(2).strip()
        pm = re.search(r"(\d{1,2}):(\d{2})\s*/\s*km", rest, re.I)
        if pm:
            target = int(pm.group(1)) * 60 + int(pm.group(2))
            label = f"{dm.group(1)}km @ {pm.group(1)}:{pm.group(2)}"
        else:
            target = None
            label = f"{dm.group(1)}km {rest or 'easy'}".strip()
        steps.append(PlanStep(dist_m, target, label))
    return steps


def classify_workout(plan_name: str, plan_steps: list[PlanStep], activity: dict) -> str:
    name = (plan_name or activity.get("name") or "").lower()
    if "race" in name or "marathon" in name or "half" in name:
        return "race"
    hard = sum(1 for s in plan_steps if s.target_pace_s and s.target_pace_s <= 270)
    if hard >= 3 or "interval" in name:
        return "intervals"
    if "long" in name or (activity.get("distance") or 0) >= 15000:
        return "long"
    return "easy"


def find_activity_for_day(day: date) -> dict | None:
    day_s = day.isoformat()
    acts = _get(
        f"/athlete/{su.INTERVALS_ATHLETE_ID}/activities",
        oldest=day_s,
        newest=day_s,
    )
    runs = [a for a in acts if (a.get("type") or "").lower() == "run"]
    if not runs:
        return None
    runs.sort(key=lambda a: a.get("distance") or 0, reverse=True)
    return runs[0]


def find_most_recent_run(lookback_days: int = 21) -> tuple[date, dict] | None:
    """Newest Run activity in the lookback window."""
    newest = date.today()
    oldest = newest - timedelta(days=lookback_days)
    acts = _get(
        f"/athlete/{su.INTERVALS_ATHLETE_ID}/activities",
        oldest=oldest.isoformat(),
        newest=newest.isoformat(),
    )
    runs = [a for a in acts if (a.get("type") or "").lower() == "run"]
    if not runs:
        return None

    def sort_key(a: dict) -> str:
        return a.get("start_date_local") or a.get("start_date") or ""

    runs.sort(key=sort_key, reverse=True)
    act = runs[0]
    start = (act.get("start_date_local") or "")[:10]
    if not start:
        return None
    return date.fromisoformat(start), act


def find_plan_for_day(day: date) -> dict | None:
    day_s = day.isoformat()
    events = _get(
        f"/athlete/{su.INTERVALS_ATHLETE_ID}/events",
        oldest=day_s,
        newest=day_s,
    )
    workouts = [e for e in events if e.get("category") == "WORKOUT"]
    return workouts[0] if workouts else None


def load_streams(activity_id: str) -> dict[str, list]:
    raw = _get(f"/activity/{activity_id}/streams.json")
    out: dict[str, list] = {}
    for item in raw:
        t = item.get("type")
        if t:
            out[t] = item.get("data") or []
    return out


def segment_actuals(streams: dict[str, list], plan_steps: list[PlanStep]) -> list[ActualStep]:
    """Carve the activity by planned distances along the cumulative distance stream."""
    dist = streams.get("distance") or []
    hr = streams.get("heartrate") or []
    time_s = streams.get("time") or []
    if not dist or not time_s:
        return []

    actuals: list[ActualStep] = []
    cursor_m = 0.0
    n = len(dist)

    def idx_at_or_after(target_m: float, start_i: int) -> int:
        for i in range(start_i, n):
            if dist[i] is not None and dist[i] >= target_m:
                return i
        return n - 1

    start_i = 0
    for step in plan_steps:
        end_m = cursor_m + step.distance_m
        end_i = idx_at_or_after(end_m, start_i)
        if end_i <= start_i:
            actuals.append(ActualStep(step.distance_m, None, None, None, 0))
            continue
        d0 = dist[start_i] or cursor_m
        d1 = dist[end_i] or end_m
        seg_d = max(d1 - d0, 1.0)
        t0 = time_s[start_i] or 0
        t1 = time_s[end_i] or t0
        dur = max(float(t1 - t0), 1.0)
        pace = int(round(dur / (seg_d / 1000.0)))
        hrs = [hr[i] for i in range(start_i, end_i + 1) if i < len(hr) and hr[i]]
        actuals.append(
            ActualStep(
                distance_m=seg_d,
                pace_s=pace,
                avg_hr=(sum(hrs) / len(hrs)) if hrs else None,
                max_hr=max(hrs) if hrs else None,
                duration_s=dur,
            )
        )
        cursor_m = end_m
        start_i = end_i
    return actuals


def weather_blurb(activity: dict, streams: dict[str, list]) -> str:
    temps = [t for t in (streams.get("temp") or []) if t is not None]
    avg_t = activity.get("average_temp")
    if avg_t is None and temps:
        avg_t = sum(temps) / len(temps)
    if avg_t is None:
        return "Weather: no temperature data on this activity."
    tmin = min(temps) if temps else avg_t
    tmax = max(temps) if temps else avg_t
    tip = "neutral for pacing"
    if avg_t >= 22:
        tip = "warm — expect 5–15s/km slower than cool conditions"
    elif avg_t <= 8:
        tip = "cool — good for harder efforts if warmed up"
    elif avg_t >= 18:
        tip = "mild-warm — small drift possible on long reps"
    return (
        f"Weather: device temp avg {avg_t:.0f}°C"
        f" (range {tmin:.0f}–{tmax:.0f}°C). {tip}."
    )


def build_charts(
    activity: dict,
    streams: dict[str, list],
    plan_steps: list[PlanStep],
    actuals: list[ActualStep],
    workout_type: str,
) -> list[tuple[str, bytes]]:
    charts: list[tuple[str, bytes]] = []
    vel = streams.get("velocity_smooth") or []
    hr = streams.get("heartrate") or []
    dist = streams.get("distance") or []

    if dist and (vel or hr):
        xs, pace_y, hr_y = [], [], []
        for i, d in enumerate(dist):
            if d is None:
                continue
            xs.append(d / 1000.0)
            if i < len(vel) and vel[i]:
                pace_y.append(speed_to_pace_s(vel[i]) / 60.0)
            else:
                pace_y.append(None)
            hr_y.append(hr[i] if i < len(hr) else None)

        fig, ax1 = plt.subplots(figsize=(10, 4.2), dpi=140)
        ax1.set_title(f"{activity.get('name') or 'Run'} — pace & HR")
        ax1.set_xlabel("Distance (km)")
        ax1.set_ylabel("Pace (min/km)", color="#1f77b4")
        ax1.plot(xs, pace_y, color="#1f77b4", linewidth=1.0, label="Pace")
        ax1.invert_yaxis()
        ax1.tick_params(axis="y", labelcolor="#1f77b4")
        ax2 = ax1.twinx()
        ax2.set_ylabel("HR (bpm)", color="#d62728")
        ax2.plot(xs, hr_y, color="#d62728", linewidth=0.9, alpha=0.85, label="HR")
        ax2.tick_params(axis="y", labelcolor="#d62728")
        cursor = 0.0
        for step in plan_steps:
            cursor += step.distance_m / 1000.0
            ax1.axvline(cursor, color="#aaaaaa", linewidth=0.6, linestyle="--")
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        plt.close(fig)
        charts.append(("Pace & heart rate vs distance", buf.getvalue()))

    if workout_type == "intervals" and plan_steps and actuals:
        # Delta chart (seconds vs target): left/negative = faster, right/positive = slower.
        # No inverted axis — much clearer than absolute pace bars.
        rows: list[tuple[str, int, bool]] = []
        for i, (p, a) in enumerate(zip(plan_steps, actuals), start=1):
            if not (p.target_pace_s and a.pace_s):
                continue
            delta = a.pace_s - p.target_pace_s
            is_stop = delta >= 90 or a.pace_s >= 480
            label = (
                f"#{i} {p.distance_m/1000:g}km  "
                f"{pace_str(p.target_pace_s)}→{pace_str(a.pace_s)}"
            )
            rows.append((label, 0 if is_stop else delta, is_stop))

        if rows:
            fig, ax = plt.subplots(figsize=(10, max(3.5, 0.45 * len(rows) + 1.5)), dpi=140)
            y = list(range(len(rows)))
            deltas = [d for _, d, _ in rows]
            colors = []
            for _, d, stopped in rows:
                if stopped:
                    colors.append("#bbbbbb")
                elif d <= -3:
                    colors.append("#2ca02c")  # faster
                elif d >= 3:
                    colors.append("#d62728")  # slower
                else:
                    colors.append("#7f7f7f")  # on target
            ax.barh(y, deltas, color=colors, height=0.65)
            ax.axvline(0, color="#333333", linewidth=1.0)
            ax.set_yticks(y)
            ax.set_yticklabels([lab for lab, _, _ in rows], fontsize=9)
            ax.invert_yaxis()  # step 1 at top
            ax.set_xlabel("Seconds vs target (← faster | slower →)")
            ax.set_title("Intervals — pace vs plan")
            for yi, (_, d, stopped) in enumerate(rows):
                if stopped:
                    txt = "stop/pause"
                else:
                    txt = f"{d:+d}s"
                # Place label at bar end.
                x_pos = d + (2 if d >= 0 else -2)
                ha = "left" if d >= 0 else "right"
                if stopped:
                    x_pos, ha = 2, "left"
                ax.text(x_pos, yi, txt, va="center", ha=ha, fontsize=8)
            # Keep stop rows visible without blowing the scale.
            finite = [d for d in deltas if abs(d) < 90]
            if finite:
                lim = max(20, max(abs(v) for v in finite) + 8)
                ax.set_xlim(-lim, lim)
            ax.grid(axis="x", linestyle=":", alpha=0.5)
            fig.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format="png")
            plt.close(fig)
            charts.append(
                ("Pace vs plan (green=faster, red=slower, grey=stop)", buf.getvalue())
            )

    return charts


def interval_table(plan_steps: list[PlanStep], actuals: list[ActualStep]) -> str:
    lines = [
        "```",
        f"{'#':>2} {'Plan':<10} {'Tgt':>5} {'Act':>5} {'Δ':>5} {'AvgHR':>6}",
        "-" * 40,
    ]
    for i, (p, a) in enumerate(zip(plan_steps, actuals), start=1):
        tgt = pace_str(p.target_pace_s)
        act = pace_str(a.pace_s)
        if p.target_pace_s and a.pace_s:
            dlt = f"{a.pace_s - p.target_pace_s:+d}s"
        else:
            dlt = "—"
        hr = f"{a.avg_hr:.0f}" if a.avg_hr else "—"
        plan = f"{p.distance_m/1000:g}km"
        lines.append(f"{i:>2} {plan:<10} {tgt:>5} {act:>5} {dlt:>5} {hr:>6}")
    lines.append("```")
    return "\n".join(lines)


def insights(
    workout_type: str,
    plan_steps: list[PlanStep],
    actuals: list[ActualStep],
    activity: dict,
) -> list[str]:
    out: list[str] = []
    if workout_type == "intervals" and plan_steps and actuals:
        deltas = []
        stops = 0
        for p, a in zip(plan_steps, actuals):
            if not (p.target_pace_s and a.pace_s):
                continue
            d = a.pace_s - p.target_pace_s
            # Skip pause/stop windows that blow up distance-based carving.
            if d >= 90 or a.pace_s >= 480:
                stops += 1
                continue
            deltas.append(d)
        if stops:
            out.append(f"Detected {stops} near-stop segment(s) — ignored in pace average.")
        if deltas:
            avg_d = sum(deltas) / len(deltas)
            if avg_d <= -3:
                out.append(f"Overall: {abs(avg_d):.0f}s/km faster than plan — strong session.")
            elif avg_d >= 8:
                out.append(f"Overall: {avg_d:.0f}s/km slower than plan — check fatigue/heat/pacing.")
            else:
                out.append(f"Overall: within ~{abs(avg_d):.0f}s/km of targets — solid execution.")
        hard = [
            (p, a)
            for p, a in zip(plan_steps, actuals)
            if p.target_pace_s and p.target_pace_s <= 240 and a.pace_s and a.pace_s < 480
        ]
        if len(hard) >= 3:
            first = hard[0][1].pace_s
            last = hard[-1][1].pace_s
            if first and last:
                fade = last - first
                if fade > 8:
                    out.append(
                        f"Hard-rep fade: last rep {fade}s/km slower than first — late fatigue."
                    )
                elif fade < -3:
                    out.append("Negative split on hard reps — well controlled.")
                else:
                    out.append("Hard reps stayed even — good discipline.")
    elif workout_type in ("easy", "long"):
        pace = speed_to_pace_s(activity.get("average_speed"))
        hr = activity.get("average_heartrate")
        if pace:
            bit = f"Avg pace {pace_str(pace)}/km"
            if hr:
                bit += f" at HR {hr:.0f}"
            out.append(bit + ".")
        if hr and hr > 140:
            out.append("HR a bit high for easy — consider easing next recovery day.")
        elif hr and hr < 125:
            out.append("HR kept easy — good aerobic work.")
    elif workout_type == "race":
        out.append("Race day: use the pace chart for positive/negative split.")
    load = activity.get("icu_training_load")
    if load:
        out.append(f"Training load: {load}.")
    return out


def analyze_day(day: date | None = None) -> dict[str, Any]:
    """Full analysis package for a calendar day (default: most recent run)."""
    if day is None:
        found = find_most_recent_run()
        if not found:
            raise RuntimeError("No recent run found on Intervals.icu")
        day, activity = found
    else:
        activity = find_activity_for_day(day)
        if not activity:
            raise RuntimeError(f"No run found on {day.isoformat()}")

    plan = find_plan_for_day(day)
    plan_name = (plan or {}).get("name") or activity.get("name") or "Run"
    plan_steps = parse_plan_steps((plan or {}).get("description") or "")
    activity_id = str(activity["id"])
    full = _get(f"/activity/{activity_id}", intervals="true")
    streams = load_streams(activity_id)
    workout_type = classify_workout(plan_name, plan_steps, full)
    actuals = segment_actuals(streams, plan_steps) if plan_steps else []

    dist_km = (full.get("distance") or 0) / 1000.0
    mov = full.get("moving_time") or 0
    avg_pace = speed_to_pace_s(full.get("average_speed"))

    header = [
        f"Analysis for {su.RUNNER_NAME}",
        f"Date: {day.isoformat()} ({day.strftime('%A')})",
        f"Type: {workout_type}",
        f"Activity: {full.get('name')} ({activity_id})",
        f"Plan: {plan_name}" if plan else "Plan: (none on calendar)",
        f"Distance: {dist_km:.2f} km · Moving: {mov // 60} min · Avg pace: {pace_str(avg_pace)}/km",
        f"HR avg/max: {full.get('average_heartrate') or '—'} / {full.get('max_heartrate') or '—'}",
        weather_blurb(full, streams),
        "",
    ]
    body: list[str] = []
    if workout_type == "intervals" and plan_steps and actuals:
        body.append("Interval steps (planned distance windows):")
        body.append(interval_table(plan_steps, actuals))
        body.append("")
    tips = insights(workout_type, plan_steps, actuals, full)
    if tips:
        body.append("Insights:")
        body.extend(f"• {t}" for t in tips)

    charts = build_charts(full, streams, plan_steps, actuals, workout_type)
    return {
        "day": day,
        "activity_id": activity_id,
        "workout_type": workout_type,
        "text": "\n".join(header + body).strip(),
        "charts": charts,
    }


if __name__ == "__main__":
    import importlib.util
    import sys

    # Local convenience: reuse secrets from Downloads/suunto_uploader.py if env unset.
    if not su.INTERVALS_API_KEY:
        local = Path("/home/ehazan/Downloads/suunto_uploader.py")
        if local.exists():
            spec = importlib.util.spec_from_file_location("local_suunto", local)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            su.INTERVALS_API_KEY = mod.INTERVALS_API_KEY
            su.INTERVALS_ATHLETE_ID = mod.INTERVALS_ATHLETE_ID
            su.RUNNER_NAME = getattr(mod, "RUNNER_NAME", su.RUNNER_NAME)

    if len(sys.argv) > 1:
        day = date.fromisoformat(sys.argv[1])
    else:
        day = None  # most recent run
    report = analyze_day(day)
    print(report["text"])
    out_dir = Path("/tmp/running-analyze")
    out_dir.mkdir(parents=True, exist_ok=True)
    for i, (caption, png) in enumerate(report["charts"], start=1):
        path = out_dir / f"chart_{i}.png"
        path.write_bytes(png)
        print(f"Wrote {path} ({caption})")
