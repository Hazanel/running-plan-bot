import io
import os
import re
import sys
import json
import base64
import time
from datetime import date

import requests
from PIL import Image

# ==============================================================================
# Configuration (secrets from env)
# ==============================================================================
INTERVALS_ATHLETE_ID = os.environ.get("INTERVALS_ATHLETE_ID", "")
INTERVALS_API_KEY = os.environ.get("INTERVALS_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

RUNNER_NAME = os.environ.get("RUNNER_NAME", "runner")
DEFAULT_IMAGE = "running_plan.jpg"
# PLAN_YEAR overrides; otherwise use the current calendar year.
YEAR = int(os.environ.get("PLAN_YEAR") or date.today().year)
# Prefer a working Flash model. Env GEMINI_MODEL is tried first if set, then
# these (stale dashboard values like gemini-3.6-flash must not block the rest).
_MODEL_CANDIDATES = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-3.6-flash",
)
MODEL_NAME = os.environ.get("GEMINI_MODEL", _MODEL_CANDIDATES[0]).strip()
INTERVALS_URL = f"https://intervals.icu/api/v1/athlete/{INTERVALS_ATHLETE_ID}/events"
# ==============================================================================


def _gemini_models() -> list[str]:
    ordered: list[str] = []
    for m in (MODEL_NAME,) + _MODEL_CANDIDATES:
        if m and m not in ordered:
            ordered.append(m)
    return ordered


def _require_secrets() -> None:
    missing = [k for k, v in (
        ("GEMINI_API_KEY", GEMINI_API_KEY),
        ("INTERVALS_API_KEY", INTERVALS_API_KEY),
        ("INTERVALS_ATHLETE_ID", INTERVALS_ATHLETE_ID),
    ) if not v]
    if missing:
        raise SystemExit(f"Missing required env vars: {', '.join(missing)}")


def image_to_base64(image_path: str) -> str:
    # Keep more detail so side notes (אלעד / Nx) are readable on dense sheets.
    img = Image.open(image_path).convert("RGB")
    img.thumbnail((2048, 2048))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def clean_distances(text: str) -> str:
    def repl_km(match):
        num = float(match.group(1))
        return f"{num:g}km"
    text = re.sub(r'(\d+(?:\.\d+)?)\s*km\b', repl_km, text, flags=re.IGNORECASE)
    # Collapse pace ranges like 5:20-5:40/km to the first (written) pace.
    text = re.sub(
        r'(\d{1,2}:\d{2})\s*[-–]\s*\d{1,2}:\d{2}(/km(?:\s*pace)?)',
        r'\1\2',
        text,
        flags=re.IGNORECASE,
    )
    return text


def parse_handwritten_plan(image_path: str) -> list[dict]:
    _require_secrets()
    b64_image = image_to_base64(image_path)

    prompt = f"""
    You are an expert running coach parsing a handwritten weekly running plan written in Hebrew.
    Target runner: "{RUNNER_NAME}" (also match Hebrew אלעד / Elad). Year {YEAR}.
    Output workout names and descriptions in English only. Outdoor Run only.

    STEP A — find the runner first (do this before expanding any day):
    - Scan the WHOLE sheet for "{RUNNER_NAME}", "Elad", "אלעד", arrows, brackets, or side notes
      next to a name (e.g. "אלעד שונה", "רק אלעד", name + different distance/reps/pace).
    - If a day has a name-specific override, that override FULLY replaces the group workout
      for that day (reps, distance, pace, recovery). Do NOT mix group + personal lines.
    - If a day has NO name note, use the shared group workout for everyone.
    - Friday/long runs are often shared even when Mon/Wed have personal rubrics — follow the sheet.

    STEP B — count repetitions exactly:
    - Hebrew/Latin markers like 4x, 6×, 4X, "4 פעמים", a big "4" / "6" beside a bracket,
      or N hard lines drawn inside a bracket mean EXACTLY N hard intervals.
    - Typical week pattern (verify on the sheet, do not invent): Mon often 4 hard sets,
      Wed often 6 hard sets. If the sheet says otherwise for אלעד, trust the sheet.
    - NEVER under-count. Writing 2 sets when the sheet says 4 or 6 is a critical failure.
    - Expand EVERY set as its own lines. NEVER leave `- 4x` / `- 6x` as a header.

    STEP C — brackets / progressions:
    - Only lines INSIDE the bracket/repeat mark are repeated. Warmup/cooldown outside = once.
    - Progressive notes ("כל סט הגברת קצב 5 שנ'" / "5 שנ'"): each successive HARD interval is
      5 sec/km faster. Example 5x 1.5km from 3:55 → 3:55, 3:50, 3:45, 3:40, 3:35 (five hard
      lines, not four). Recoveries keep the written recovery pace (e.g. 0.5km 4:20).
    - Strides (מתגברות): alternate 0.1km fast and 0.1km Z1.
    - Ignore circled total-km numbers on the margin.
    - Race day (מרוץ): one step only, e.g. `- 21.1km Race Pace`.

    STEP D — naming and line format:
    - Single easy/long distance → "Easy Run" / "Long Run", never "Intervals".
    - Repeated hard/recovery → "Intervals".
    - Every description line: `- {{distance}}km {{pace_or_zone}}`
      e.g. `- 2km 3:40/km pace`, `- 8km Z2`. No pace ranges. No `1.000km`.

    Also set hard_reps = number of HARD interval lines you expanded (exclude warmup,
    recovery jogs, cooldown, strides). This must equal the Nx on the sheet for that day.

    Return ONLY valid JSON (no markdown):
    {{
      "workouts": [
        {{
          "date": "YYYY-MM-DD",
          "name": "Workout title in English",
          "hard_reps": 0,
          "elad_override": false,
          "description": "- step 1\\n- step 2"
        }}
      ]
    }}
    """

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }
    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/jpeg", "data": b64_image}},
            ]
        }],
        "generationConfig": {"responseMimeType": "application/json"},
    }

    models = _gemini_models()
    last_err = None
    resp_json = None
    for model in models:
        endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        print(f"Sending image to {model}...", flush=True)
        # Two tries, then next model. Keep read timeout bounded so we fail over.
        for attempt in range(1, 3):
            try:
                print(f"POST {model} attempt {attempt}/2 …", flush=True)
                res = requests.post(endpoint, headers=headers, json=payload, timeout=(10, 60))
                print(f"{model} HTTP {res.status_code} ({len(res.content)} bytes)", flush=True)
                if res.status_code in (429, 503):
                    last_err = requests.exceptions.HTTPError(
                        f"{res.status_code} {res.reason} for {model}: {res.text[:300]}",
                        response=res,
                    )
                    wait = attempt * 2
                    print(f"Attempt {attempt}/2 on {model}: {last_err}; wait {wait}s...", flush=True)
                    time.sleep(wait)
                    continue
                res.raise_for_status()
                resp_json = res.json()
                break
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as e:
                last_err = e
                wait = attempt * 2
                print(f"Attempt {attempt}/2 on {model} timed out ({e}); wait {wait}s...", flush=True)
                time.sleep(wait)
        if resp_json is not None:
            break
        print(f"{model} unavailable, trying next model...", flush=True)
    if resp_json is None:
        tried = ", ".join(models)
        raise RuntimeError(f"All Gemini models unavailable ({tried}). Last error: {last_err}")

    candidates = resp_json.get("candidates") or []
    if not candidates:
        raise RuntimeError(
            f"Gemini returned no candidates: {json.dumps(resp_json)[:500]}"
        )
    first_candidate = candidates[0]
    parts = first_candidate.get("content", {}).get("parts", [])
    first_part = next(iter(parts), {})
    text = first_part.get("text", "").strip()
    if not text:
        raise RuntimeError(
            f"Gemini empty text (finishReason="
            f"{first_candidate.get('finishReason')}): {json.dumps(resp_json)[:500]}"
        )
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    data = json.loads(text)
    if isinstance(data, list):
        workouts = data
    elif isinstance(data, dict):
        workouts = data.get("workouts", [])
    else:
        raise ValueError(f"Unexpected Gemini JSON type: {type(data).__name__}")

    if not isinstance(workouts, list):
        raise ValueError(f"'workouts' must be a list, got {type(workouts).__name__}")

    for w in workouts:
        if not isinstance(w, dict):
            continue
        w["description"] = clean_distances(w.get("description", ""))
        claimed = w.get("hard_reps")
        if claimed is None:
            continue
        # Count hard lines: distance + MM:SS pace, excluding easy Z-lines and
        # typical recovery jogs (0.5km / 0.1km) so under-expansion is visible.
        hard = 0
        for ln in (w.get("description") or "").splitlines():
            s = ln.strip()
            if not s.startswith("-"):
                continue
            if re.search(r"\bZ\d\b", s, re.I):
                continue
            if re.match(r"-?\s*0\.[15]km\b", s, re.I):
                continue
            if re.search(r"\d{1,2}:\d{2}", s):
                hard += 1
        if int(claimed) != hard:
            print(
                f"[WARN] {w.get('date')} hard_reps claimed={claimed} "
                f"expanded={hard} override={w.get('elad_override')}",
                flush=True,
            )
        else:
            print(
                f"[OK] {w.get('date')} hard_reps={hard} "
                f"override={w.get('elad_override')}",
                flush=True,
            )
    print(f"Parsed {len(workouts)} workout(s).")
    return workouts


def delete_existing_workouts(workouts: list[dict]):
    if not workouts:
        return
    auth = ("API_KEY", INTERVALS_API_KEY)
    dates = sorted(w["date"] for w in workouts)
    oldest = next(iter(dates), "")
    newest = dates[-1] if dates else ""

    print(f"Checking existing planned workouts between {oldest} and {newest}...")
    res = requests.get(
        INTERVALS_URL,
        params={"oldest": oldest, "newest": newest},
        auth=auth,
        timeout=15,
    )
    if res.status_code != 200:
        print(f"[WARN] Could not fetch existing events: {res.status_code}")
        return

    target_dates = set(dates)
    for event in res.json():
        event_date = event.get("start_date_local", "")[:10]
        if event.get("category") == "WORKOUT" and event_date in target_dates:
            event_id = event["id"]
            del_res = requests.delete(f"{INTERVALS_URL}/{event_id}", auth=auth, timeout=15)
            if del_res.status_code in (200, 204):
                print(f"[DELETED] Old workout on {event_date}: {event.get('name')}")
            else:
                print(f"[WARN] Failed to delete {event_id}: {del_res.status_code}")


def upload_to_intervals(workouts: list[dict]) -> int:
    _require_secrets()
    delete_existing_workouts(workouts)
    auth = ("API_KEY", INTERVALS_API_KEY)
    ok = 0
    errors: list[str] = []

    for w in workouts:
        payload = {
            "category": "WORKOUT",
            "start_date_local": f"{w['date']}T07:00:00",
            "type": "Run",
            "name": w["name"],
            "description": w["description"],
        }
        res = requests.post(INTERVALS_URL, json=payload, auth=auth, timeout=15)
        if res.status_code in (200, 201):
            ok += 1
            print(f"[OK] Uploaded: {w['date']} | {w['name']}")
        else:
            err = f"{w['date']}: {res.status_code} {res.text[:200]}"
            errors.append(err)
            print(f"[ERROR] Failed {err}")

    if errors:
        raise RuntimeError(
            f"Uploaded {ok}/{len(workouts)}. Failures: " + "; ".join(errors)
        )
    return ok


if __name__ == "__main__":
    args = sys.argv[1:]
    img_file = next(iter(args), DEFAULT_IMAGE)

    print(f"Analyzing '{img_file}' for {RUNNER_NAME}...")
    workouts = parse_handwritten_plan(img_file)

    print("\n--- Parsed Workouts Preview ---")
    for w in workouts:
        print(f"\nDate: {w['date']} | {w['name']}")
        print(w["description"])

    confirm = input("\nDelete old workouts in these dates & upload new ones? (y/n): ")
    if confirm.strip().lower() == "y":
        upload_to_intervals(workouts)
        print("\nDone! Workouts will sync to your Suunto app shortly.")
    else:
        print("Upload canceled.")
