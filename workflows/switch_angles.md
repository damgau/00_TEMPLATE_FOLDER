# Workflow: Stages 4–5 — Content-Aware Camera-Angle Switching

Stay on the MAIN shot and cut to the DIV (clean safety) angle for three reasons, all decided by one
arbiter (`switch_angles`) so they never fight: (1) the **speaker is physically out of MAIN's frame**
(walked off / leaned out / fully occluded); (2) a **silence splice** would otherwise show as a jump
cut on MAIN; (3) MAIN has been held **too long** and the montage needs variety. Two tools: a CV pass
(`detect_framing`) that asks "is the speaker present in MAIN?", and an XML pass (`switch_angles`) that
unions those three window-sources into one multicam timeline.

> **Why presence, not face?** This stage originally cut to DIV whenever **no face** was found on
> MAIN. That over-fired badly: the speaker constantly turns to his slides — face gone, but he's a
> perfectly good "presenter at the board" MAIN shot you want to **keep**. On one conference the
> face rule put ~40 % of the timeline on DIV (367 cuts). The rule is now **person presence**: he's
> only "absent" when his *body* leaves MAIN's frame. Keep MAIN as much as possible; DIV is the
> backup. On a normal (stationary-speaker) talk this fires ~never.

---

## Objective

Produce `OUTPUT/04_angles.xml` — `OUTPUT/03_silence.xml` with the **MAIN video track split and
disabled** across every DIV window (speaker absent, jump-cut coverage, or pacing), so the DIV angle
shows through. **Timeline length is unchanged** (success = same `<duration>` as `03_silence.xml`). Only
the MAIN *video* track is ever disabled — never DIV, never audio — so the switches stay reversible in
review and survive a Premiere re-export (and remain separable from any future dead-air removal pass).

## Required Inputs

- `OUTPUT/03_silence.xml` — Stage 3 output, run in **cut mode** (the default) so both video tracks
  fully cover the timeline and the clip boundaries are the real edit points/pauses.
- `OUTPUT/03_silence.cuts.json` — Stage 3 splice sidecar (post-ripple frame + removed length per
  silence cut); consumed by `switch_angles` for jump-cut coverage. If absent, coverage is skipped.
- `INPUT/MAIN CAM/VIDEO/` + `CLIP/` — P2 video MXFs + chain metadata for the CV pass.
- `OUTPUT/main_presence.json` — produced by `detect_framing.py` (Stage 4); consumed by
  `switch_angles.py` (Stage 5).
- The person-detection model (MobileNet-SSD), fetched on demand to `tools/models/` (gitignored)
  by `tools/fetch_models.py` — `detect_framing` calls this automatically on first run.

## Tools Used

- `tools/detect_framing.py` — decodes MAIN frames straight from ffmpeg as **raw video piped into
  numpy** (no JPEG/temp-dir round-trip, ≈2.6× faster), runs **MobileNet-SSD person detection via
  `cv2.dnn`**, and writes the per-sample `speaker_present` signal. Reuses
  `remove_silence._resolve_p2_chain`; handles both FCP-XML file-reference styles (pathurl-per-clip
  and Premiere's `<file id>` dedup).
- `tools/switch_angles.py` — the **single arbiter**. Builds candidate DIV windows from three sources
  (presence absence → pre/post-roll; jump-cut coverage → a window whose leading edge sits on each
  silence splice; pacing → a cutaway in any MAIN shot longer than `--max-main`), unions and reconciles
  them (snap → merge → min-shot) in one place, then applies the split-and-disable. Reuses
  `timeline.disable_span` (the camera-switch seam).
- `tools/fetch_models.py` — on-demand download of the (gitignored) MobileNet-SSD weights.
- `tools/test_switch_angles.py` — invariant regression test for the arbiter (no video needed).
- `tools/test_remove_silence_sidecar.py` — pins the splice-sidecar formula against the real ripple.

## Steps

1. Confirm `OUTPUT/03_silence.xml` exists, `ffmpeg` is on PATH, and `python -c "import cv2"` works.
2. **Stage 4:** `python tools/detect_framing.py`. First a slice for a sanity check
   (`--end 120` or `--max-frames 200`), then the full run. Review the printed
   "speaker present X %" and "longest absent run". (Model auto-downloads on first run.)
3. **Stage 5:** `python tools/switch_angles.py`. Review the printed breakdown — presence runs +
   jump-cut covers → base map, then pacing cutaways → final windows (timestamps + each duration +
   total DIV %). Runs autonomously and writes `OUTPUT/04_angles.xml`.
4. Import `OUTPUT/04_angles.xml` into a fresh Premiere project. Scrub and confirm: it holds on MAIN;
   cuts to DIV ~1 s before the speaker leaves frame (on a pause, not mid-syllable); each silence
   splice is a clean angle change (pre-splice MAIN → post-splice DIV, no visible pop); long fluent
   monologues get a DIV cutaway ≈ every `--max-main`; no MAIN shot > `--max-main`, no shot <
   `--min-shot`; audio continuous.
5. Review/correct in Premiere (re-enable a wrong DIV cut, add one the detector missed). That
   reviewed timeline is the final deliverable.

### Tuning (Stage 4 detection)

Knobs: `--conf` (min person-detection confidence, default 0.5; lower → more "present"),
`--fps` (sampling rate, default 4), `--scale` (decode width, default 480; the DNN re-blobs to
300×300 internally so scale mainly trades decode speed, not accuracy).

### Tuning (Stage 5 switching)

*Presence:* `--trigger` / `--return` (debounce: how long absence/return must persist), `--pre-roll` /
`--post-roll` (lead in/out), `--snap-tolerance` (how far a cut may move to land on a pause),
`--min-shot` (shortest allowed MAIN or DIV shot). Defaults `trigger=return=1.0`, `pre-roll=1.0`,
`post-roll=0.75`, `snap=0.75`, `min-shot=1.0` — validated on a stress-test conference, MAIN-biased.

*Jump-cut coverage:* `--jumpcut-hold` (DIV hold after a covered splice, default 1.5; `0` disables
coverage), `--jumpcut-min-removed` (only cover splices whose removed silence ≥ this, default 0 = cover
all — raise it to leave tiny, near-invisible jumps on MAIN). Also `--cuts` to point at a non-default
sidecar. Clustered splices auto-consolidate into one DIV stretch via merge + `--min-shot`.

*Pacing:* `--max-main` (break any MAIN shot longer than this, default 30; `0` disables pacing),
`--pacing-hold` (cutaway length, default 3.0), `--pacing-snap-tolerance` (snap the cut *back* onto a
pause within this, default 2.0; never past the deadline, so MAIN never exceeds `--max-main`). Any time
on DIV — presence or a coverage flash — resets the monotony clock, so pacing fires mainly in long
fluent monologue. **Reproduce the old presence-only edit** with `--max-main 0 --jumpcut-hold 0`.

## Expected Outputs

- `OUTPUT/main_presence.json` — `{detector:"mobilenet-ssd", fps, scale, conf, timeline_fps,
  samples:[{timeline_frame, speaker_present}, …]}`.
- `OUTPUT/04_angles.xml` — same `<duration>` as `03_silence.xml`; MAIN video split with
  `<enabled>FALSE</enabled>` across the absence windows. No ripple, no deletion.

## Edge Cases & Known Issues

- **Presence ≠ good framing (review handles the gap).** The signal is binary "is a person in
  MAIN's frame". On a stress-test conference (speaker wandering, 14 marked off-camera windows) it
  caught **13/14 with zero false cuts**. The one miss: the speaker briefly left frame (~0.7 s, too
  short to trigger) then returned **edge-framed** — crammed to the far edge but genuinely visible,
  which the detector correctly calls "present". Treating "visible-but-edge-framed" as a switch was
  rejected (it would over-fire on normal talks); fix such rare cases in Premiere review.
- **DIV is cut to blind.** Stage 4 only analyses MAIN. This is safe because DIV is the wide that
  covers the whole stage — when the speaker is out of MAIN he is still within DIV. The only time
  he is in neither is when he leaves the stage entirely (rare → handled by the silence/removal
  stage, not here).
- **Disable-only — only MAIN video.** Stage 5 never ripples/deletes and never touches DIV or
  audio. This invariant keeps a future dead-air removal pass (none currently planned) and angle-switching separable: a span with one
  video track disabled = camera switch (kept); a span dead on every track = removed. Don't break
  it. Pinned by `tools/test_switch_angles.py`.
- **Person model is gitignored + auto-fetched.** `fetch_models.py` downloads MobileNet-SSD to
  `tools/models/` on first run (mirrors tried in order). A fresh checkout needs network once.
- **Anamorphic footage.** 1440×1080 stored, displayed 16:9. Detection frames are forced to 16:9
  (`scale=W:W*9/16`) so the subject isn't horizontally squished.
- **Premiere file-id dedup.** A Premiere-exported XML writes the `<pathurl>` only on the first
  clipitem per `<file id>`; later clips reference it by id. `detect_framing._main_clips` resolves
  the id → pathurl map, so it enumerates every MAIN segment (not just the first).
- **Assumes cut-mode `03_silence.xml`.** If Stage 3 was run in `--mode mute`, MAIN already carries
  disabled silence clips; switching still works but the snap edit-points and coverage get muddier.
- **Partial presence JSON → trailing DIV artifact.** If `detect_framing` only covered part of the
  timeline (`--end`/`--max-frames`) and the last sample was absent, the state machine holds DIV to
  the end. Run the full timeline for the real edit.
- **Runtime.** Stage 4 pipes one ffmpeg decode per MAIN clip segment; raw-pipe + DNN is far faster
  than the old Haar+JPEG path. The signal is cached to JSON so Stage 5 thresholds can be re-tuned
  without re-running CV.
- **Jump-cut coverage hides, doesn't erase.** Both cameras were rippled at each splice, so DIV jumps
  in time there too — the wide angle just hides it. Cutting MAIN→DIV *exactly on the splice* (the
  cover window's leading edge) absorbs it: you see pre-splice MAIN then post-splice DIV, an ordinary
  angle change with no visible pop. Residual wide-DIV jumps only appear for extra splices that fall
  *inside* a hold — rare with the short default.
- **Pacing respects MAIN's real extent.** MAIN often ends a few seconds before the sequence (sync /
  camera stop); past its last clip MAIN is absent and DIV already shows, so pacing measures MAIN shots
  only up to that extent and never wastes a cutaway in the tail. It also snaps *back* only and the
  post-pacing reconcile does **not** re-snap, so no MAIN shot can drift over `--max-main`.
- **Frame rate hardcoded to 25 fps**; UTF-8 stdout forced for accented console output.

## Changelog

- 2026-07-03 — **`switch_angles` became the single arbiter of MAIN-vs-DIV.** Added two window-sources
  beside presence: **jump-cut coverage** (leading edge on each silence splice, from the new
  `remove_silence` `03_silence.cuts.json` sidecar) and **MAIN-too-long pacing** (`--max-main`,
  `--pacing-hold`, `--pacing-snap-tolerance`). All three are unioned and reconciled once, so they can't
  conflict. New knobs `--cuts`, `--jumpcut-hold`, `--jumpcut-min-removed`. Disable-only / same-duration
  invariants unchanged; `--max-main 0 --jumpcut-hold 0` reproduces the prior presence-only output
  byte-for-byte. Pinned by `tools/test_switch_angles.py` + `tools/test_remove_silence_sidecar.py`.

- 2026-06-19 — **Re-based the trigger on speaker *presence* (MobileNet-SSD person detection),
  replacing the over-firing "no face on MAIN" rule.** Switched frame decode to raw-pipe→numpy
  (≈2.6×), added Premiere `<file id>` handling, on-demand model fetch (`fetch_models.py`), and
  renamed the signal `face_present`→`speaker_present` / `main_framing.json`→`main_presence.json`.
  Validated on a stress-test conference (13/14 real walk-offs caught, 0 false cuts); timing
  defaults locked and MAIN-biased.
- 2026-06-18 — Initial version. Two-tool camera stage (`detect_framing` + `switch_angles`); rule
  was DIV only when no face on MAIN (OpenCV Haar frontal+profile); hard cut with ~1 s pre-roll
  snapped to the nearest pause; 1 s min shot.
