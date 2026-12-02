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


def _smooth(values: list[float | None], window: int = 25) -> list[float | None]:
    """Centered rolling mean; keeps None gaps (pauses) so the line breaks."""
    n = len(values)
    out: list[float | None] = [None] * n
    half = max(1, window // 2)
    for i in range(n):
        if values[i] is None:
            continue
        chunk = [
            values[j]
            for j in range(max(0, i - half), min(n, i + half + 1))
            if values[j] is not None
        ]
        if chunk:
            out[i] = sum(chunk) / len(chunk)
    return out


def _pace_series_km(
    dist: list, vel: list, max_pace_min: float = 7.5
) -> tuple[list[float], list[float | None]]:
    """Distance (km) and pace (min/km). Pauses / GPS junk → None (line gap)."""
    xs: list[float] = []
    pace: list[float | None] = []
    for i, d in enumerate(dist):
        if d is None:
            continue
        xs.append(d / 1000.0)
        p = None
        if i < len(vel) and vel[i] and vel[i] > 0.4:
            mins = speed_to_pace_s(vel[i]) / 60.0
            if mins <= max_pace_min:
                p = mins
        pace.append(p)
    return xs, _smooth(pace, window=21)


def _fmt_pace_axis(minutes: float, _pos=None) -> str:
    total = int(round(minutes * 60))
    m, s = divmod(total, 60)
    return f"{m}:{s:02d}"


def _step_spans(plan_steps: list[PlanStep]) -> list[tuple[float, float, PlanStep]]:
    spans = []
    cursor = 0.0
    for step in plan_steps:
        end = cursor + step.distance_m / 1000.0
        spans.append((cursor, end, step))
        cursor = end
    return spans


def build_charts(
    activity: dict,
    streams: dict[str, list],
    plan_steps: list[PlanStep],
    actuals: list[ActualStep],
    workout_type: str,
) -> list[tuple[str, bytes]]:
    """Strava/Garmin-style charts: smoothed pace (faster=up), target bands, HR panel."""
    charts: list[tuple[str, bytes]] = []
    vel = streams.get("velocity_smooth") or []
    hr_raw = streams.get("heartrate") or []
    dist = streams.get("distance") or []
    spans = _step_spans(plan_steps)

    if dist and vel:
        xs, pace = _pace_series_km(dist, vel)
        hr_y: list[float | None] = []
        for i, d in enumerate(dist):
            if d is None:
                continue
            hr_y.append(hr_raw[i] if i < len(hr_raw) and hr_raw[i] else None)

        fig, (ax_p, ax_h) = plt.subplots(
            2,
            1,
            figsize=(11, 6.2),
            dpi=150,
            sharex=True,
            gridspec_kw={"height_ratios": [2.2, 1], "hspace": 0.08},
        )
        fig.patch.set_facecolor("#ffffff")
        title = activity.get("name") or "Run"
        fig.suptitle(f"{title} — pace & heart rate", fontsize=13, fontweight="600", y=0.98)

        # Shade planned HARD work vs easy/recovery (hard ≈ faster than 4:05/km).
        for x0, x1, step in spans:
            hard = step.target_pace_s is not None and step.target_pace_s <= 245
            color = "#ffe8cc" if hard else "#eef6ff"
            ax_p.axvspan(x0, x1, color=color, alpha=0.9, linewidth=0)
            ax_h.axvspan(x0, x1, color=color, alpha=0.9, linewidth=0)
            if hard and step.target_pace_s:
                tgt = step.target_pace_s / 60.0
                band = 10 / 60.0  # ±10s target band
                ax_p.fill_between(
                    [x0, x1],
                    [tgt - band, tgt - band],
                    [tgt + band, tgt + band],
                    color="#ff7f0e",
                    alpha=0.22,
                    linewidth=0,
                )
                ax_p.hlines(
                    tgt,
                    x0,
                    x1,
                    colors="#ff7f0e",
                    linestyles="--",
                    linewidth=1.2,
                    alpha=0.9,
                )

        ax_p.plot(xs, pace, color="#1a5276", linewidth=1.8, solid_capstyle="round")
        # Faster = up (Strava intensity convention).
        ax_p.invert_yaxis()
        valid_pace = [p for p in pace if p is not None]
        if valid_pace:
            lo = max(2.8, min(valid_pace) - 0.15)
            hi = min(7.2, max(valid_pace) + 0.25)
            ax_p.set_ylim(hi, lo)
        ax_p.yaxis.set_major_formatter(plt.FuncFormatter(_fmt_pace_axis))
        ax_p.set_ylabel("Pace", fontsize=10)
        ax_p.grid(True, axis="y", linestyle=":", alpha=0.45)
        ax_p.grid(True, axis="x", linestyle=":", alpha=0.25)
        ax_p.tick_params(labelbottom=False)
        for spine in ("top", "right"):
            ax_p.spines[spine].set_visible(False)

        # Drop bogus HR spikes at start/pauses.
        hr_clean = [h if (h is not None and h >= 70) else None for h in hr_y]
        ax_h.plot(xs, hr_clean, color="#c0392b", linewidth=1.4, solid_capstyle="round")
        hrs = [h for h in hr_clean if h is not None]
        if hrs:
            ax_h.set_ylim(max(60, min(hrs) - 8), min(200, max(hrs) + 8))
        ax_h.set_ylabel("HR", fontsize=10)
        ax_h.set_xlabel("Distance (km)", fontsize=10)
        ax_h.grid(True, axis="y", linestyle=":", alpha=0.45)
        ax_h.grid(True, axis="x", linestyle=":", alpha=0.25)
        for spine in ("top", "right"):
            ax_h.spines[spine].set_visible(False)

        from matplotlib.patches import Patch

        legend_bits = [
            Patch(facecolor="#ffe8cc", edgecolor="none", label="Hard work"),
            Patch(facecolor="#eef6ff", edgecolor="none", label="Easy / recovery"),
            Patch(facecolor="#ff7f0e", alpha=0.35, edgecolor="none", label="Target ±10s"),
        ]
        ax_p.legend(handles=legend_bits, loc="upper right", frameon=False, fontsize=8)

        fig.tight_layout(rect=[0, 0, 1, 0.96])
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        charts.append(("Pace (faster↑) with plan bands + HR", buf.getvalue()))

    # Hard-rep scorecard only (exclude warmup/recovery/cooldown).
    if workout_type == "intervals" and plan_steps and actuals:
        reps: list[tuple[str, float, float, int]] = []
        for i, (p, a) in enumerate(zip(plan_steps, actuals), start=1):
            if not (p.target_pace_s and a.pace_s):
                continue
            if a.pace_s >= 480 or (a.pace_s - p.target_pace_s) >= 90:
                continue
            if p.target_pace_s > 245:
                continue
            reps.append(
                (
                    f"#{i}  {p.distance_m/1000:g} km",
                    p.target_pace_s / 60.0,
                    a.pace_s / 60.0,
                    a.pace_s - p.target_pace_s,
                )
            )

        if reps:
            fig, ax = plt.subplots(
                figsize=(10, max(3.0, 0.7 * len(reps) + 1.6)), dpi=150
            )
            fig.patch.set_facecolor("#ffffff")
            y = list(range(len(reps)))
            for yi, (_lab, tgt, act, delta) in enumerate(reps):
                color = "#27ae60" if delta <= 0 else "#e74c3c"
                ax.hlines(yi, min(tgt, act), max(tgt, act), colors="#bdc3c7", linewidth=2.5)
                ax.plot(tgt, yi, "o", markersize=10, color="#7f8c8d", zorder=3, label=None)
                ax.plot(act, yi, "o", markersize=11, color=color, zorder=4)
                ax.text(
                    act,
                    yi - 0.28,
                    f"{pace_str(int(round(act * 60)))} ({delta:+d}s)",
                    ha="center",
                    va="top",
                    fontsize=8,
                    color=color,
                )
            ax.set_yticks(y)
            ax.set_yticklabels([r[0] for r in reps], fontsize=10)
            ax.invert_yaxis()
            # Natural pace axis: smaller min/km (faster) on the left.
            ax.xaxis.set_major_formatter(plt.FuncFormatter(_fmt_pace_axis))
            ax.set_xlabel("Pace (min/km) — faster is left", fontsize=10)
            ax.set_title("Hard reps — target ○ vs actual ●", fontsize=12, fontweight="600")
            ax.grid(True, axis="x", linestyle=":", alpha=0.5)
            for spine in ("top", "right", "left"):
                ax.spines[spine].set_visible(False)
            ax.plot([], [], "o", color="#7f8c8d", label="Target")
            ax.plot([], [], "o", color="#27ae60", label="Faster / on")
            ax.plot([], [], "o", color="#e74c3c", label="Slower")
            ax.legend(loc="lower right", frameon=False, fontsize=8)
            fig.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
            plt.close(fig)
            charts.append(("Hard reps: target vs actual", buf.getvalue()))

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
