# Plan: Ex Cathedra — Video Editing Automation Pipeline

## Context
Solo conference recording with 2 cameras (MAIN CAM = active/primary, DIV CAM = wide-angle safety). Goal is to automate the repetitive editing work: syncing cameras, cutting silence, transcribing speech, and removing fillers. Pipeline starts from raw MXF files on disk — no XML input. Each stage produces an FCP XML that can be imported into a fresh Premiere Pro project. The editor validates each stage before running the next.

---

## Scope (BETA)
Each conference = its own cloned project folder. Paths are hardcoded to `INPUT/MAIN CAM/`, `INPUT/DIV CAM/`, and `OUTPUT/`. Configurable `--main-cam` / `--div-cam` path args are a post-beta enhancement.

## Architecture
Separate Python tools in `tools/`, one per stage. Each follows the WAT `_template.py` pattern (argparse, .env loading, output to `OUTPUT/`). Stages are run manually in sequence. Camera-angle switching (Stage 4–5 below) only *disables MAIN video* so the DIV angle shows; the editor reviews in Premiere and exports the reviewed XML as the final cut.

**Set aside (see `maybe_later/`):** `remove_fillers` (old Stage 5) is parked — Whisper strips
disfluencies during transcription, so a transcript-driven filler remover has nothing to act on; a future
*audio-based* remover would replace it. `create_transcript` (old Stage 4) was **revived** as
`tools/create_transcript.py` and now feeds the slides side-chain (`place_slides`). Detail:
`maybe_later/NOTES.md`.

**Stage flow (current):**
```
INPUT/MAIN CAM/ + INPUT/DIV CAM/
        ↓ create_xml.py
OUTPUT/01_create.xml
        ↓ sync_audios.py
OUTPUT/02_sync.xml
        ↓ remove_silence.py
OUTPUT/03_silence.xml + OUTPUT/03_silence.cuts.json   (sidecar: where each jump cut is)
        ↓ detect_framing.py    (CV: is the speaker present in MAIN's frame?)
OUTPUT/main_presence.json
        ↓ switch_angles.py     (single arbiter: presence absence + jump-cut coverage + MAIN-too-long pacing → DIV; only MAIN video disabled)
OUTPUT/04_angles.xml   ← final import into Premiere (review, disable bad takes)
```

**Slides side-chain (optional, post-`04_angles`):** `slides_to_tv.py` converts the deck to 1920×1080
PNGs; `create_transcript.py` (Whisper) produces `04_transcript.json`; `place_slides.py` reads the locked
DIV camera and lays the slides onto a new V3 track → `OUTPUT/05_slides.xml`. See
`workflows/slides_to_tv.md` + `workflows/place_slides.md`.

---

## Stage 1 — `tools/create_xml.py`

**What it does:** Scans `INPUT/`, reads P2 chain metadata, and generates a base FCP XML with both cameras placed end-to-end on the timeline.

**Algorithm:**
1. Scan `INPUT/MAIN CAM/CLIP/*.XML` and `INPUT/DIV CAM/CLIP/*.XML`
2. For each camera, build clip order by following the P2 `<Next>` / `<Top>` chain links
3. Compute each clip's duration from P2 metadata (in frames @ 25fps)
4. Generate `<xmeml version="4">` sequence matching `tmp/sync_example.xml` structure:
   - V1 = DIV CAM (10 consecutive `<clipitem>` elements), V2 = MAIN CAM (10 consecutive)
   - 4 mono audio tracks per camera (A1–A4 = MAIN CAM, A5–A8 = DIV CAM)
   - **No motion effects** — the 1440x1080 `pixelaspectratio` (`HD-(1440x1080)`) is declared on each clip and Premiere handles fit-to-frame natively via PAR. No Scale or Distort effects in the XML.
   - `<pathurl>` = `file://localhost/` + absolute path to each MXF in `INPUT/*/VIDEO/`
   - Timecode: NDF, 25fps, `<frame>0</frame>` for each clip (offset handled in stage 2)
5. Both cameras start at timeline position 0 (unsynchronized — sync is stage 2's job)

**Efficiency note:** Conferences run 50 min–2 hrs. MXF files are large. All audio operations must use `ffmpeg` pipe extraction (never load full files into RAM). Silence detection runs on a streamed sliding window. P2 metadata gives exact clip durations — never read MXF headers for timing.

**Output:** `OUTPUT/01_create.xml`

**Reference:** `tmp/sync_example.xml` — exact structure to replicate for XML element names, attributes, link groups, and effect blocks.

---

## Stage 2 — `tools/sync_audios.py`

**What it does:** Detects which camera/channel has the clean audio, then finds the sync offset via cross-correlation and shifts one camera's timeline position.

**Algorithm:**
1. Parse `OUTPUT/01_create.xml` (or `--input`)
2. **Audio channel detection:**
   - Extract all 8 channels (4 per camera) from MXF files using `ffmpeg`
   - Analyze each channel: compute RMS level + spectral clarity (SNR estimate)
   - Rank channels, identify best candidate per camera, surface result:
     ```
     Detected clean audio: DIV CAM — Channel 2 (RMS: -18dBFS, SNR: 42dB)
     MAIN CAM best channel: Channel 1 (RMS: -31dBFS, SNR: 18dB)
     (auto-applied; override with --force-camera main|div --force-channel N)
     ```
   - Store selected channel index for downstream stages (written to `OUTPUT/audio_config.json`)
3. **Sync via cross-correlation:**
   - Extract mono audio from the confirmed channel of each camera (downmixed if needed)
   - Downsample to 8kHz for speed
   - Extract only a representative sample for correlation (e.g., 5 minutes from the start of whichever camera starts later) — do not load full audio into RAM
   - Compute cross-correlation using `scipy.signal.correlate`
   - Find peak lag → convert to frames (lag_samples / 8000 * 25)
   - **Either camera can be the master**: the camera that started recording first (lag < 0 means DIV CAM started first; lag > 0 means MAIN CAM started first). The earlier camera stays at position 0; the later camera's clipitems are all shifted by the detected offset.
4. Update all shifted camera's `<clipitem>` `<start>` / `<end>` values in the XML by the offset

**Output:** `OUTPUT/02_sync.xml`, `OUTPUT/audio_config.json`

**CLI args:** `--input`, `--output`, `--force-camera [main|div]`, `--force-channel [1-4]`

---

## Stage 3 — `tools/remove_silence.py`

**What it does:** Detects long pauses in the clean audio and cuts/mutes them on both camera tracks simultaneously.

**Algorithm:**
1. Parse `OUTPUT/02_sync.xml` + `OUTPUT/audio_config.json` (to know which channel to analyze)
2. Extract clean audio channel with `ffmpeg`
3. Detect silence: sliding RMS window, threshold = -40dBFS, minimum duration = 1.5s
4. For each silence region, apply 0.3s handles (keep 0.3s of audio on each side)
5. Apply cuts to XML for ALL tracks simultaneously (both cameras, all audio tracks):
   - `--mode cut` (default): split clipitems, remove gap, shift all subsequent items left
   - `--mode mute`: split clipitems, set `<enabled>FALSE</enabled>` on removed segment
6. **Emit the splice sidecar** `OUTPUT/03_silence.cuts.json`: for each `--mode cut` splice,
   its **post-ripple** timeline frame (`start − silence removed before it`) plus the removed
   length. `switch_angles` reads this to hide each jump cut behind a DIV cutaway. Mute mode
   preserves length (no jump) → empty splice list.

**Output:** `OUTPUT/03_silence.xml` + `OUTPUT/03_silence.cuts.json` (splice sidecar)

**CLI args:** `--input`, `--output`, `--mode [cut|mute]`, `--silence-threshold` (dBFS, default -40), `--silence-min-duration` (seconds, default 1.5), `--silence-padding` (seconds, default 0.3)

---

## `create_transcript.py`  *(was old Stage 4; revived 2026-06-29 for the slides side-chain)*

> **Revived 2026-06-29.** Now lives at `tools/create_transcript.py` and feeds `place_slides`
> (slide-cutaway timing) — see `workflows/place_slides.md`. It had been parked 2026-06-18 when the
> transcript→filler path proved a dead end; the original design is kept below for reference.

**What it does:** Generates a word-level French transcript from the clean audio using local Whisper.

**Algorithm:**
1. Parse `OUTPUT/03_silence.xml` + `OUTPUT/audio_config.json`
2. Reconstruct the post-cut audio timeline: extract only the kept segments, concatenate with `ffmpeg`
3. Run `faster-whisper` large-v3 on the concatenated audio:
   - Language: `fr`
   - Word timestamps: `word_timestamps=True`
4. Output a JSON with word-level timestamps aligned to the post-cut timeline

**Output:** `OUTPUT/04_transcript.json`

**Format:**
```json
{
  "words": [
    {"word": "Bonjour", "start": 0.52, "end": 0.91, "confidence": 0.98},
    ...
  ]
}
```

**CLI args:** `--input`, `--output`, `--model` (default `large-v3`)

---

## Parked (→ `maybe_later/`) — `remove_fillers.py`  *(was Stage 5)*

> **Set aside 2026-06-18.** Useless/wrong output: its transcript input has no fillers because Whisper
> already removed them. A future *audio-based* remover would replace it; see `maybe_later/NOTES.md`.

**What it does:** Detects filler sounds and verbal tics and **disables** them on every track
(split clip + `<enabled>FALSE</enabled>`). Disable-only — it never ripples or deletes. The
editor reviews/corrects in Premiere; Stage 6 commits the result. Timeline length is unchanged.

**Conservative by default** — disfluencies are pre-cleaned by Whisper, so the auto pass only
flags always-safe targets (fixed fillers + stutters, both ≈0 in practice); tic removal is
opt-in. This avoids over-cutting (the first run bulk-removed connectives → 161 cuts, choppy).

**Algorithm:**
1. Parse `OUTPUT/03_silence.xml` + `OUTPUT/04_transcript.json`
2. **Fixed fillers:** regex interjection patterns (`ah`, `euh`, `hmm`, `bah`, `ben`, `wah`,
   `mm`, `pff`). NB Whisper large-v3 strips these during transcription, so usually a no-op;
   kept as cheap insurance. (The old low-confidence-short-word heuristic was removed — 100%
   false positives on ordinary function words.)
3. **Stutters/repetitions** (default-on, `--no-stutters` to disable): exact consecutive
   duplicate words + back-to-back phrase restarts. Also ≈0 on Whisper output (it cleans
   disfluencies); insurance for other speakers/recordings.
4. **Verbal tic detection (opt-in):**
   - Unigrams + bigrams **filtered through a French `STOPWORDS` blocklist** so function
     words/topic nouns don't surface.
   - Candidates flagged: **★ `KNOWN_TICS`** = crutch fillers (`du coup`, `en fait`, `genre`…),
     **⚠ `CONNECTIVES`** = sentence glue (`donc`, `alors`, `et donc`…). Nothing auto-selects;
     selecting a connective prints a caution.
   - Interactive selection or `--tics`.
5. `apply_cuts(mode="mute")` on ALL tracks → split + `<enabled>FALSE</enabled>` (no ripple)

**Output:** `OUTPUT/05_fillers.xml`

**CLI args:** `--input`, `--transcript`, `--output`, `--tic-threshold` (occurrences/hr, default 5), `--tics "phrase,phrase"` (non-interactive selection), `--no-stutters`, `-y/--yes` (skip confirm)

**Workflow:** `workflows/remove_fillers.md`

---

## Stage 4 — `tools/detect_framing.py` (camera switching, part 1)

**What it does:** Samples the MAIN video over the silence-trimmed timeline and runs **MobileNet-SSD
person detection** (`cv2.dnn`) to answer, per sampled instant, "is the speaker present in MAIN's
frame?". Caches the signal so the switch thresholds can be re-tuned without re-running the slow CV pass.

**Algorithm:**
1. Parse `OUTPUT/03_silence.xml`; find the MAIN **video** track by `file/pathurl` containing `MAIN%20CAM`
   (handles both pathurl-per-clip and Premiere's `<file id>` dedup).
2. Per MAIN clipitem, map timeline `[start,end]` → source `[in,out]` and resolve the P2 spanned chain
   (`remove_silence._resolve_p2_chain`) → physical `VIDEO/*.MXF` slices (H.264 at stream 0, decodable).
3. Decode frames at `--fps` (default 4), downscaled to `--scale` width (default 480), via **raw video
   piped straight from ffmpeg into numpy** (no JPEG/temp-dir round-trip, ≈2.6× faster).
4. Detect the speaker with **MobileNet-SSD** (PASCAL VOC person class 15); `speaker_present = any person
   box scores above `--conf`` (default 0.5). The DNN re-blobs to 300×300 internally, so it stays robust
   to the speaker gesturing, turning to slides, or showing a profile — all still "present".

**Output:** `OUTPUT/main_presence.json` — `{detector:"mobilenet-ssd", fps, scale, conf, timeline_fps,
samples:[{timeline_frame, speaker_present}, …]}`. Weights are fetched on demand by `tools/fetch_models.py`.

**CLI:** `--input`, `--output`, `--fps` (4), `--scale` (480), `--conf` (0.5),
`--start`/`--end`/`--max-frames`.

---

## Stage 5 — `tools/switch_angles.py` (camera switching, part 2)

**What it does:** The **single arbiter** of MAIN-vs-DIV. Three window-sources contribute candidate DIV
windows that are unioned and reconciled (snap → merge → min-shot) in one place, then MAIN video is
disabled per final window:
1. **presence absence** — cut to DIV where the speaker is out of MAIN's frame (cut ~1 s early, snap to a pause);
2. **jump-cut coverage** — a DIV window whose *leading edge sits exactly on each silence splice*
   (from `03_silence.cuts.json`), so MAIN→DIV lands on the jump and neither camera's discontinuity is
   visible (both cameras were rippled, so DIV also jumps — the wide angle just hides it, and cutting on
   the splice absorbs it entirely);
3. **pacing** — break any MAIN shot longer than `--max-main` with a DIV cutaway (any time on DIV resets
   the monotony clock, so pacing fires mainly in long fluent monologue).

**Only ever disables MAIN video** — never DIV, never audio, never all tracks — so each switch stays
covered by an enabled clip (one video track disabled = camera switch), via
`timeline.disable_span(seq, main_video_track, (s, e))` (ADR-0001).

**Decision logic (order matters):**
- *presence*: signal → **trigger** filter (absence ≥ `--trigger` s qualifies a run; presence ≥ `--return` s
  ends it) → **pre/post-roll** (`--pre-roll` 1.0, `--post-roll` 0.75);
- *jump-cut coverage*: for each splice with removed silence ≥ `--jumpcut-min-removed` (default 0 = cover
  all), a window `[splice, splice + --jumpcut-hold]` (1.5 s), leading edge un-rolled;
- **reconcile** the union: snap boundaries to the nearest pause within `--snap-tolerance` (0.75) → merge
  overlaps → enforce `--min-shot` 1.0 s (consolidates clustered splices, prevents ping-pong);
- *pacing*: walk MAIN gaps within the MAIN-present extent; any gap > `--max-main` (30 s) gets a cutaway
  at the deadline, snapped **back** onto a pause within `--pacing-snap-tolerance` (2.0) if one just
  happened (else a clean multicam cut on continuous footage), held `--pacing-hold` (3.0);
- re-reconcile (merge/min-shot only, **no re-snap**, so deadlines survive) → split-and-disable MAIN per window.

**Output:** `OUTPUT/04_angles.xml` (same `<duration>` as `03_silence.xml` — disable-only, no ripple).

**CLI:** `--input`, `--presence`, `--cuts` (splice sidecar), `--output`, `--trigger`, `--return`,
`--pre-roll`, `--post-roll`, `--snap-tolerance`, `--min-shot`, `--jumpcut-hold`, `--jumpcut-min-removed`,
`--max-main`, `--pacing-hold`, `--pacing-snap-tolerance`. Set `--max-main 0` + `--jumpcut-hold 0` (or run
with no sidecar) to reproduce the pre-coverage presence-only behavior.

**Workflow:** `workflows/switch_angles.md`. **Test:** `tools/test_switch_angles.py`.

**Future polish (not beta):** cross-dissolve transitions (opacity ramp on MAIN); DIV punch-in (scale to
tighten the wide shot); CLAHE/equalized detection frames; eye/gaze-based framing instead of any-face.

**Invariant to protect:** the camera tools must only ever disable *video* tracks, never all tracks and
never audio. As long as that holds, a future dead-air removal pass (none currently planned) and angle-switching stay separable.

---

## Dependencies to add to `requirements.txt`
```
faster-whisper   # parked (maybe_later/) — only for create_transcript
librosa
scipy
numpy
lxml
ffmpeg-python
opencv-python    # Stage 4 detect_framing — MobileNet-SSD person detection via cv2.dnn
```
Note: `ffmpeg` binary must be installed on the system (`brew install ffmpeg`).
Note: `opencv-python` 4.13 confirmed importing on the project's Python 3.14.

---

## Shared utilities

**Extracted to a module:**
- Cut / mute engine — `tools/timeline.py` (`ripple_cut`, `mute_spans`, `disable_span`,
  `all_tracks`). The xmeml clipitem split/clone/shift/disable logic. Was inline in
  `remove_silence` and imported privately by `switch_angles`;
  promoted to one named seam (2026-06-22). `disable_span` keeps ADR-0001 legible.

**Still inline (candidates to consolidate into `timeline.py` later — see `maybe_later/NOTES.md`):**
- P2 XML chain parser — reads `<Next>` / `<Top>` links from CLIP/*.XML
  (re-walked 3 ways: `remove_silence._resolve_p2_chain`, `sync_audios._walk_p2_audio_chain`,
  `create_xml.build_chain`)
- Camera-track + `pathurl` reader — "find the camera's track by %20-encoded label, read
  clipitem endpoints", duplicated across 4 tools with a divergent pathurl decoder
- Frame ↔ seconds ↔ ticks conversion at 25fps NDF — `FPS` / `TICKS_PER_FRAME` redefined
  across ~6 files
- Audio / frame extractor — thin ffmpeg wrappers for channel + frame extraction

---

## Verification (end-to-end test)
1. Run `create_xml.py` → open `OUTPUT/01_create.xml` in Premiere, confirm both cameras appear on V1/V2 with correct clip count and durations
2. Run `sync_audios.py` → open `OUTPUT/02_sync.xml`, scrub timeline, confirm clap/transient aligns across cameras
3. Run `remove_silence.py` → open `OUTPUT/03_silence.xml`, confirm dead air is gone, speech is unclipped
4. Run `detect_framing.py` → check `OUTPUT/main_presence.json`: printed speaker-present % and longest absent stretch match what you know of the footage
5. Run `switch_angles.py` → open `OUTPUT/04_angles.xml` (same length as `03`), confirm: it holds on MAIN
   and cuts to DIV ~1 s before the speaker leaves frame; each silence splice is a clean angle change
   (pre-splice MAIN → post-splice DIV, no visible pop); long fluent monologues get a DIV cutaway ≈ every
   `--max-main`; no MAIN shot > `--max-main`, no shot < `--min-shot`; only MAIN video disabled. Review and
   disable bad takes in Premiere. (Regression: `tools/test_switch_angles.py`, `tools/test_remove_silence_sidecar.py`.)
