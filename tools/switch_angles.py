#!/usr/bin/env python3
"""
Stage 5 — switch_angles.py
Content-aware camera switching. Reads the silence-trimmed timeline plus the
MAIN speaker-presence signal from detect_framing.py and produces a multicam cut
that stays on MAIN and hard-cuts to the DIV (safety) angle only where the speaker
is OUT of MAIN's frame — cutting ~1s early and snapping each cut to the nearest
pause. The speaker merely turning to his slides is still "present" → we stay on
MAIN (that's the whole point of switching from face- to person-detection).

This is the SINGLE ARBITER of MAIN-vs-DIV. Three window-sources contribute
candidate DIV windows that are unioned and reconciled (snap → merge → min-shot)
exactly once, so the rules can't fight each other:
  1. presence absence (above);
  2. jump-cut coverage — a DIV window whose LEADING EDGE sits on each silence
     splice (from remove_silence's *.cuts.json sidecar), so MAIN→DIV lands on the
     jump and neither camera's discontinuity is visible;
  3. pacing — break any MAIN stretch longer than --max-main with a DIV cutaway
     (any time on DIV resets the monotony clock, so pacing fires mainly in long
     fluent monologue).

Mechanic: MAIN (V2) is the top video track, so to reveal DIV (V1) for a window
[s, e] we split + DISABLE MAIN's clip across it (DIV underneath shows through).
We ONLY ever disable the MAIN video track — never DIV, never audio, never all
tracks — so every switch stays covered by an enabled clip (multicam-safe on re-import).

Output: OUTPUT/04_angles.xml  (same <duration> as the input — disable-only, no ripple)
"""

import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from dotenv import load_dotenv
load_dotenv()

# Windows consoles default to cp1252 and mangle accented French. Force UTF-8.
if getattr(sys.stdout, "encoding", "").lower() not in ("utf-8", "utf8"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

import xml.etree.ElementTree as ET

# The single-track split+disable that reveals DIV under MAIN (ADR-0001).
sys.path.insert(0, str(Path(__file__).parent))
from timeline import disable_span   # noqa: E402

BASE_DIR   = Path(__file__).parent.parent
OUTPUT_DIR = BASE_DIR / "OUTPUT"
FPS        = 25


# ---------------------------------------------------------------------------
# Track / timeline helpers
# ---------------------------------------------------------------------------

def _find_video_track(seq: ET.Element, cam_label: str):
    """Return the <track> under media/video whose clips belong to `cam_label`
    (matched on the first clipitem's file/pathurl), or None."""
    vid = seq.find("media/video")
    needle = cam_label.replace(" ", "%20")
    for track in vid.findall("track"):
        items = track.findall("clipitem")
        if not items:
            continue
        f = items[0].find("file/pathurl")
        if f is not None and f.text and needle in f.text:
            return track
    return None


def _timeline_end(seq: ET.Element) -> int:
    dur = seq.find("duration")
    end = int(dur.text) if dur is not None and dur.text else 0
    for track in seq.iter("clipitem"):
        e = track.find("end")
        if e is not None and e.text:
            end = max(end, int(e.text))
    return end


def _edit_points(track: ET.Element) -> list:
    """Sorted unique clipitem start/end frames on a track = the Stage-3 cut points."""
    pts = set()
    for item in track.findall("clipitem"):
        for tag in ("start", "end"):
            el = item.find(tag)
            if el is not None and el.text:
                pts.add(int(el.text))
    return sorted(pts)


# ---------------------------------------------------------------------------
# Presence signal → DIV windows
# ---------------------------------------------------------------------------

def detect_div_runs(samples: list, timeline_end: int,
                    trigger_frames: int, return_frames: int) -> list:
    """
    Debounced state machine over the per-sample speaker-presence signal.

    Returns the natural DIV windows [(start_frame, end_frame), ...]:
      - enter DIV only after the speaker is absent for >= trigger_frames
        (window starts where the absence began),
      - return to MAIN only after the speaker is present for >= return_frames
        (window ends where he came back).
    This filters single dropped detections / momentary occlusions.
    """
    samples = sorted(samples, key=lambda s: s["timeline_frame"])
    runs = []
    state = "MAIN"
    pending = None          # frame where the opposite condition first appeared
    div_start = None

    for s in samples:
        f = s["timeline_frame"]
        present = bool(s["speaker_present"])

        if state == "MAIN":
            if not present:
                if pending is None:
                    pending = f
                elif f - pending >= trigger_frames:
                    state, div_start, pending = "DIV", pending, None
            else:
                pending = None
        else:  # DIV
            if present:
                if pending is None:
                    pending = f
                elif f - pending >= return_frames:
                    runs.append((div_start, pending))
                    state, div_start, pending = "MAIN", None, None
            else:
                pending = None

    if state == "DIV" and div_start is not None:
        runs.append((div_start, timeline_end))
    return runs


def _snap(value: int, points: list, tol: int) -> int:
    """Snap `value` to the nearest edit point within `tol` frames, else unchanged."""
    if not points:
        return value
    nearest = min(points, key=lambda p: abs(p - value))
    return nearest if abs(nearest - value) <= tol else value


def _roll(runs: list, timeline_end: int,
          pre_frames: int, post_frames: int) -> list:
    """Pre/post-roll presence runs (clamped). Covers are NOT rolled — their
    leading edge must stay exactly on the splice — so this is presence-only."""
    rolled = []
    for s, e in runs:
        s = max(0, s - pre_frames)
        e = min(timeline_end, e + post_frames)
        if e > s:
            rolled.append([s, e])
    return rolled


def cover_windows(splices: list, timeline_end: int,
                  hold_frames: int, min_removed_frames: int) -> list:
    """Jump-cut coverage (source 2). For each silence splice, a DIV window whose
    LEADING EDGE is exactly the splice frame F: we show pre-splice MAIN then
    post-splice DIV, so MAIN→DIV happens on the jump and neither camera's
    discontinuity is visible. `hold_frames` is how long to hold DIV before
    returning to MAIN (merge/min-shot consolidate clustered splices)."""
    wins = []
    if hold_frames <= 0:
        return wins
    for sp in splices:
        f = int(sp.get("timeline_frame", -1))
        if sp.get("removed_frames", 0) < min_removed_frames:
            continue
        if not (0 <= f < timeline_end):
            continue
        e = min(timeline_end, f + hold_frames)
        if e > f:
            wins.append((f, e))
    return wins


def _reconcile(windows: list, edit_points: list, timeline_end: int,
               snap_tol: int, min_frames: int) -> list:
    """Snap each boundary to a pause, merge overlaps, enforce the min-shot floor,
    absorb head/tail slivers, drop sub-min windows. Shared by every source so the
    final MAIN/DIV map is computed in one place."""
    wins = [[int(s), int(e)] for s, e in windows if int(e) > int(s)]

    # snap each boundary to the nearest pause
    for w in wins:
        w[0] = _snap(w[0], edit_points, snap_tol)
        w[1] = _snap(w[1], edit_points, snap_tol)
        if w[1] <= w[0]:                       # snapped onto itself — undo the end snap
            w[1] = min(timeline_end, w[0] + 1)

    # merge overlapping / touching windows
    wins.sort()
    merged = []
    for s, e in wins:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    # min-shot: merge windows separated by a sub-min MAIN gap (anti-ping-pong)
    floored = []
    for w in merged:
        if floored and (w[0] - floored[-1][1]) < min_frames:
            floored[-1][1] = max(floored[-1][1], w[1])
        else:
            floored.append(w)

    # absorb sub-min MAIN slivers at the head/tail
    if floored:
        if floored[0][0] < min_frames:
            floored[0][0] = 0
        if (timeline_end - floored[-1][1]) < min_frames:
            floored[-1][1] = timeline_end

    # drop any DIV window still shorter than the min shot
    return [(s, e) for s, e in floored if (e - s) >= min_frames]


def _pace(windows: list, edit_points: list, pace_end: int,
          max_main_frames: int, hold_frames: int, snap_tol: int,
          min_frames: int) -> list:
    """Pacing (source 3). Inject a DIV cutaway into any MAIN gap longer than
    max_main_frames.

    The cut goes at gap_start + max_main. If a pause falls in the snap_tol
    window just BEFORE that deadline, snap back onto it (a motivated cut);
    otherwise cut exactly on the deadline (a clean multicam cut on continuous
    footage — no jump to hide, so it can land anywhere). We never snap PAST the
    deadline, so no MAIN shot can exceed max_main.

    `pace_end` is the MAIN-present extent (the max MAIN clipitem end): past it
    MAIN is absent and DIV already shows, so there's nothing to break. Each
    cutaway is >= min_frames so the caller's reconcile can't drop it (which would
    reopen the gap). The caller must reconcile with snapping OFF, so this
    function's deadline placement survives. Returns windows + the cutaways."""
    if max_main_frames <= 0 or hold_frames <= 0:
        return list(windows)

    wins = sorted(tuple(w) for w in windows)

    # MAIN gaps = [0, pace_end] minus the DIV windows
    gaps, cursor = [], 0
    for s, e in wins:
        s2 = min(s, pace_end)
        if s2 > cursor:
            gaps.append((cursor, s2))
        cursor = max(cursor, e)
        if cursor >= pace_end:
            break
    if cursor < pace_end:
        gaps.append((cursor, pace_end))

    pacing = []
    for (gs, ge) in gaps:
        pos = gs
        while (ge - pos) > max_main_frames:
            cut = pos + max_main_frames
            # snap back onto a pause that just happened — never past the deadline
            cands = [p for p in edit_points if pos < p <= cut and cut - p <= snap_tol]
            if cands:
                cut = max(cands)
            end = min(ge, cut + hold_frames)
            if end - cut < min_frames:               # no room for a real shot
                cut, end = ge - min_frames, ge       # park a min-shot cutaway at gap end
                if cut <= pos:
                    break
            pacing.append((cut, end))
            pos = end

    return list(wins) + pacing


def shape_windows(runs: list, edit_points: list, timeline_end: int,
                  pre_frames: int, post_frames: int,
                  snap_tol: int, min_frames: int) -> list:
    """Presence-only path (kept for back-compat / tests): roll then reconcile."""
    return _reconcile(_roll(runs, timeline_end, pre_frames, post_frames),
                      edit_points, timeline_end, snap_tol, min_frames)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Stage 5: hard-cut to DIV where the speaker is out of MAIN's "
                    "frame, with pre-roll + snap-to-pause. Disable-only (MAIN video)."
    )
    parser.add_argument("--input",    default=str(OUTPUT_DIR / "03_silence.xml"))
    parser.add_argument("--presence", default=str(OUTPUT_DIR / "main_presence.json"))
    parser.add_argument("--output",  default=str(OUTPUT_DIR / "04_angles.xml"))
    # Timing defaults validated on a stress-test conference with 14 real walk-offs:
    # caught 13/14 as substantial DIV windows (>=3.2s) with zero false cuts. They
    # are MAIN-biased — on a normal (stationary-speaker) talk they fire ~never.
    parser.add_argument("--trigger", type=float, default=1.0, metavar="s",
                        help="Speaker must be absent >= this to switch to DIV (default 1.0)")
    parser.add_argument("--return", dest="return_s", type=float, default=1.0, metavar="s",
                        help="Speaker must be back >= this to switch back to MAIN (default 1.0)")
    parser.add_argument("--pre-roll", type=float, default=1.0, metavar="s",
                        help="Cut to DIV this long BEFORE he leaves frame (default 1.0)")
    parser.add_argument("--post-roll", type=float, default=0.75, metavar="s",
                        help="Hold DIV this long after he returns (default 0.75)")
    parser.add_argument("--snap-tolerance", type=float, default=0.75, metavar="s",
                        help="Snap each cut to a pause within this distance (default 0.75)")
    parser.add_argument("--min-shot", type=float, default=1.0, metavar="s",
                        help="No MAIN or DIV shot shorter than this (default 1.0)")
    # Source 2 — jump-cut coverage (hide silence splices behind DIV).
    parser.add_argument("--cuts", default=None,
                        help="Splice sidecar from remove_silence "
                             "(default: <input stem>.cuts.json)")
    parser.add_argument("--jumpcut-hold", type=float, default=1.5, metavar="s",
                        help="Hold DIV this long after a covered splice "
                             "(0 disables coverage; default 1.5)")
    parser.add_argument("--jumpcut-min-removed", type=float, default=0.0, metavar="s",
                        help="Only cover splices whose removed silence >= this "
                             "(default 0.0 = cover all)")
    # Source 3 — dynamic-montage pacing (break overly long MAIN stretches).
    parser.add_argument("--max-main", type=float, default=30.0, metavar="s",
                        help="Force a DIV cutaway in any MAIN stretch longer than "
                             "this (0 disables pacing; default 30)")
    parser.add_argument("--pacing-hold", type=float, default=3.0, metavar="s",
                        help="Length of a forced pacing cutaway (default 3.0)")
    parser.add_argument("--pacing-snap-tolerance", type=float, default=2.0, metavar="s",
                        help="Snap a pacing cut to a nearby pause within this (default 2.0)")
    args = parser.parse_args()

    input_path    = Path(args.input)
    presence_path = Path(args.presence)
    output_path   = Path(args.output)

    if not input_path.exists():
        sys.exit(f"[ERROR] Input not found: {input_path}")
    if not presence_path.exists():
        sys.exit(f"[ERROR] Presence signal not found: {presence_path} — run detect_framing.py first")

    print(f"[1/5] Loading {input_path.name} + {presence_path.name}")
    tree = ET.parse(input_path)
    seq  = tree.getroot().find("sequence")
    if seq is None:
        sys.exit("[ERROR] No <sequence> found — is this an xmeml export?")

    # Rename the deliverable: the Stage-1/2 working name "sync" rides through
    # every stage. This is the final stage, so label it for what it is.
    name_el = seq.find("name")
    if name_el is not None:
        name_el.text = "switch_angles"

    main_track = _find_video_track(seq, "MAIN CAM")
    div_track  = _find_video_track(seq, "DIV CAM")
    if main_track is None:
        sys.exit("[ERROR] Could not find the MAIN CAM video track (pathurl match).")
    if div_track is None:
        sys.exit("[ERROR] Could not find the DIV CAM video track — nothing to reveal underneath.")

    timeline_end = _timeline_end(seq)
    edit_points  = _edit_points(main_track)
    presence     = json.loads(presence_path.read_text(encoding="utf-8"))
    samples      = presence.get("samples", [])
    if not samples:
        sys.exit("[ERROR] Presence signal has no samples.")
    n_present = sum(1 for s in samples if s["speaker_present"])
    print(f"      Timeline: {timeline_end} frames ({timeline_end/FPS/60:.1f} min), "
          f"{len(edit_points)} edit points")
    print(f"      Presence: {len(samples)} samples, speaker present in "
          f"{n_present/len(samples):.0%}")

    # Source 2 input: the silence-splice sidecar remove_silence emits.
    cuts_path = Path(args.cuts) if args.cuts else input_path.with_suffix(".cuts.json")
    cuts_data = {}
    if cuts_path.exists():
        cuts_data = json.loads(cuts_path.read_text(encoding="utf-8"))
        print(f"      Splices:  {cuts_path.name} "
              f"({len(cuts_data.get('splices', []))} silence splices to cover)")
    else:
        print(f"      Splices:  none ({cuts_path.name} absent) — jump-cut coverage off")

    print("\n[2/5] Detecting absent runs (trigger="
          f"{args.trigger}s, return={args.return_s}s)...")
    runs = detect_div_runs(
        samples, timeline_end,
        trigger_frames=round(args.trigger * FPS),
        return_frames=round(args.return_s * FPS),
    )
    print(f"      {len(runs)} qualified absent run(s)")

    snap_tol   = round(args.snap_tolerance * FPS)
    min_frames = round(args.min_shot * FPS)

    print(f"\n[3/5] Shaping DIV windows: presence (pre-roll={args.pre_roll}s, "
          f"post-roll={args.post_roll}s) + jump-cut coverage "
          f"(hold={args.jumpcut_hold}s), snap<= {args.snap_tolerance}s, "
          f"min-shot={args.min_shot}s ...")
    presence_rolled = _roll(
        runs, timeline_end,
        pre_frames=round(args.pre_roll * FPS),
        post_frames=round(args.post_roll * FPS),
    )
    covers = cover_windows(
        cuts_data.get("splices", []), timeline_end,
        hold_frames=round(args.jumpcut_hold * FPS),
        min_removed_frames=round(args.jumpcut_min_removed * FPS),
    )
    base = _reconcile(presence_rolled + [list(c) for c in covers],
                      edit_points, timeline_end, snap_tol, min_frames)
    print(f"      {len(runs)} presence + {len(covers)} jump-cut cover(s) "
          f"-> {len(base)} DIV window(s) after merge/min-shot")

    # MAIN-present extent: past the last MAIN clip, MAIN is absent and DIV
    # already shows, so pacing must not try to break "MAIN" there.
    main_end = max((int(it.find("end").text) for it in main_track.findall("clipitem")),
                   default=timeline_end)

    print(f"\n[4/5] Pacing: cut to DIV in any MAIN stretch > {args.max_main}s "
          f"(pacing-hold={args.pacing_hold}s)...")
    paced = _pace(
        base, edit_points, main_end,
        max_main_frames=round(args.max_main * FPS),
        hold_frames=round(args.pacing_hold * FPS),
        snap_tol=round(args.pacing_snap_tolerance * FPS),
        min_frames=min_frames,
    )
    n_pacing = len(paced) - len(base)
    # Reconcile with snapping OFF (snap_tol=0): base is already snapped and the
    # pacing cuts are deadline-placed, so re-snapping could only push a MAIN shot
    # back over --max-main. Merge / min-shot / drop-short still run.
    windows = _reconcile(paced, edit_points, timeline_end, 0, min_frames)
    print(f"      {n_pacing} pacing cutaway(s) injected -> {len(windows)} DIV window(s) final")

    div_frames = sum(e - s for s, e in windows)
    print(f"      {div_frames/FPS:.1f}s on DIV "
          f"({(div_frames/timeline_end if timeline_end else 0):.0%} of timeline)")
    for i, (s, e) in enumerate(windows[:15]):
        print(f"        [{i+1:2d}] {s/FPS:7.2f}s – {e/FPS:7.2f}s  ({(e-s)/FPS:.2f}s on DIV)")
    if len(windows) > 15:
        print(f"        ... and {len(windows) - 15} more")

    if not windows:
        print("\n  No camera switches — writing input through unchanged (renamed sequence only).")
        OUTPUT_DIR.mkdir(exist_ok=True)
        tree.write(str(output_path), xml_declaration=True, encoding="UTF-8")
        print(f"[OK] Written: {output_path}")
        return

    print("\n[5/5] Disabling MAIN video across DIV windows...")
    for (s, e) in windows:
        disable_span(seq, main_track, (s, e))

    OUTPUT_DIR.mkdir(exist_ok=True)
    tree.write(str(output_path), xml_declaration=True, encoding="UTF-8")
    new_end = _timeline_end(seq)
    print(f"[OK] Written: {output_path}")
    print(f"     Timeline length unchanged: {new_end} frames "
          f"(was {timeline_end}). Only MAIN video disabled; DIV + audio untouched.")
    print("     Review in Premiere; disable-only edits survive a re-export.")


if __name__ == "__main__":
    main()
