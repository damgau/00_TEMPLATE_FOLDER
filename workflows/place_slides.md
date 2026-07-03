# Workflow: place_slides (slides onto V3, timed to the talk)

Place the speaker's deck slides full-screen on a new V3 track of `04_angles.xml`, timed to when each
slide is on the projector (locked DIV camera) **and** to when the speaker reads a slide out loud
(transcript ↔ slide-text). Two independent placement signals, merged.

---

## Objective

Produce `OUTPUT/05_slides.xml` (the `04_angles` cut with a V3 slide track added) + a review report, so the
editor imports it into Premiere and gets each deck slide appearing full-screen as the speaker begins it,
then cutting back to the speaker. A **reviewed draft**: the editor scrubs, swaps any mislabeled slide, and
hand-adds any slide that wasn't confidently placed.

Two signals, decoupled and merged:
- **Screen (projector).** The DIV safety camera is a **static wide shot** whose projector screen is readable
  across the whole talk: frame-diff change-detection (timing) + ORB feature matching (identity, best-effort).
- **Speech (read-aloud).** When the speaker reads a slide's text aloud, that text shows up in the transcript.
  `slide_to_text.py` extracts each slide's text (OCR for this image-only deck), and place_slides matches it
  against the transcript to place slides the speaker reads — even ones the projector detection missed — and to
  correct ORB mislabels. See "Independent trigger merge" below.

## Required Inputs

- `OUTPUT/04_angles.xml` — the final cut; V3 is appended (DIV=V1, MAIN=V2 untouched).
- `OUTPUT/slides/<deck>/` — the deck converted by `slides_to_tv.py`: `NNN.png` (square-pixel 1920×1080) +
  `manifest.json`. These are **both** the ORB match references **and** the V3 assets.
- `OUTPUT/04_transcript.json` — word-level transcript with timeline-frame timestamps (re-run Whisper first).
- `OUTPUT/04_slide_text.json` — per-slide cleaned text + `doc_freq`, from `slide_to_text.py` (the read-aloud
  trigger). **Optional**: absent → place_slides degrades to screen-only (a warning is printed).
- **Screen quad** — the 4 corners of the projected screen in 1920×1080 space (`tl,tr,br,bl`). Default in the
  tool is the Tallier value; re-derive per talk if the camera framing differs (see Steps).

## Tools Used

- `tools/create_transcript.py` — Whisper pre-step → `OUTPUT/04_transcript.json` (Python 3.11 whisper venv).
- `tools/slide_to_text.py` — extract + clean per-slide text → `OUTPUT/04_slide_text.json` (OCR via Tesseract;
  system Python). See `workflows/slide_to_text.md`.
- `tools/place_slides.py` — the stage: DIV frame-diff → ORB identity → **transcript-match** → merge → V3.

## Steps

1. **Regenerate the transcript** (required: drives cutaway duration + start-snap):
   ```
   .venv_whisper\Scripts\python.exe tools\create_transcript.py
   ```
   → `OUTPUT/04_transcript.json` (~12k words on this talk; fast on GPU). ffmpeg is resolved via `ffbin.py`.
2. **Confirm the deck is converted**: `OUTPUT/slides/<deck>/` has the PNGs + `manifest.json`
   (run `slides_to_tv.py` if not).
3. **Extract slide text** (the read-aloud trigger — see `workflows/slide_to_text.md`):
   ```
   python tools\slide_to_text.py
   ```
   → `OUTPUT/04_slide_text.json`. OCRs the image-only deck via Tesseract (needs the `fra` pack; set
   `TESSERACT_BIN` in `.env` if not on PATH). Skip this and place_slides falls back to screen-only.
4. **Set the screen quad** (only if framing changed): dump one DIV frame, read the four *projected-area*
   corners (tl, tr, br, bl) in 1920×1080 space, pass them as `--screen-quad x1,y1,x2,y2,x3,y3,x4,y4`. The DIV
   camera is locked, so one quad serves the whole talk. **Do not** rely on auto-detection — the bright-rect
   heuristic grabs only the dense-text sub-region.
5. **Run the stage**:
   ```
   python tools\place_slides.py
   ```
   → `OUTPUT/05_slides.xml` + `OUTPUT/05_slides_report.json`. (~15 min: it decodes the whole DIV track once.
   Use `--start/--end` seconds to test a sub-range.) Picks up `04_slide_text.json` automatically
   (`--slide-text` to override); if missing it prints a warning and runs screen-only.
6. **Review the report**: slide ids should be mostly increasing; durations 8–25 s; the `low_confidence` and
   `unplaced_deck_slides` lists should be short. Check `n_transcript_only` (speech-placed slides the projector
   missed) and `n_text_corrected` (ORB labels the speech fixed) — spot-check those `at_s` marks.
7. **Import into Premiere**: open `05_slides.xml`. The V3 stills are pre-rendered at the sequence's own
   **1440×1080-anamorphic** geometry and tagged **PAR 1.333 via the PNG pHYs chunk**, so they fill the frame at
   correct 16:9 / 100% width with no Scale-to-Frame. Scrub: each placed slide appears full-screen as the
   speaker begins it, holds, cuts back; audio is continuous underneath. Swap any low-confidence/mislabeled
   slide; hand-add unplaced ones at their marked times.
   - *If a still still reads PAR 1.0 / looks squeezed* (some Premiere versions ignore PNG pHYs), select the V3
     stills → **Interpret Footage → Pixel Aspect Ratio → HD Anamorphic 1080 (1.333)**. One action for all.

## Expected Outputs

- `OUTPUT/05_slides.xml` — `04_angles` + a V3 track of still clipitems (V1/V2 + all audio untouched).
- `OUTPUT/05_slides_assets/slide_NNN.png` — the derived V3 stills: each deck slide reframed to 16:9 with a
  **blurred-upscaled background** (no bars) and squeezed to 1440×1080 anamorphic. Scope-cleaned each run.
- `OUTPUT/05_slides_report.json` — per cutaway: `slide`, `png`, ORB `inliers`, `confident`, `start_frame`,
  `duration_s`, `words`, `cue`, `ordinal_outlier`, `top3`, plus `source` (`screen`|`transcript`|`both`),
  `text_score`, `matched_tokens`, `cross_validated`, `text_corrected` (+ `orig_slide` when relabelled). Top
  level adds `slide_text_loaded`, `n_transcript_only`, `n_cross_validated`, `n_text_corrected` alongside the
  existing `unplaced_deck_slides`, `low_confidence`, `ordinal_outliers` lists.

## Edge Cases & Known Issues

- **Independent trigger merge.** The transcript pass idf-weights each slide's distinctive tokens (the shared
  white-template vocabulary is down-weighted so it can't create false hits) and finds the densest window of
  speech covering them (`TEXT_MIN_TOKENS`=4, `TEXT_MIN_COVERAGE`=0.35, window `TEXT_WIN_MAX_S`=20 s). Merge
  rules vs the screen cutaways: overlap + **same** slide → cross-validate; overlap + **different** slide →
  **text identity wins** (relabel, `text_corrected`, keeps `orig_slide`); **no** screen overlap → **add** it
  (`source: transcript`). One V3 track can't stack stills, so residual time-overlaps are trimmed by priority
  (text-backed > confident screen > low-conf), dropping anything left under `MIN_KEEP_S`=2 s. Needs
  `04_slide_text.json`; without it the whole pass is skipped (screen-only).
- **Identity is best-effort.** The deck slides share one white template (orange arrow + title + bullets), so
  only **ORB feature matching** separates them — NCC/pHash/edge correlation all fail (the white template
  dominates). ORB is correct even at low inlier counts, but labels below ~60 inliers are flagged
  `low_confidence` for the editor to verify. Slides advance roughly in order, so a placed id that jumps
  *backwards* is flagged `ordinal_outlier` (a likely mislabel to swap) **even when ORB called it confident**.
- **Timing uses frame-differencing, not correlation.** White-stays-white contributes nothing, so only the
  changed text registers (same-slide change ≈ 0.000, different ≈ 0.03–0.06). Persistence-debounced (~2 s) to
  reject the speaker crossing the screen, fades, and glare.
- **Animation builds** are collapsed by same-slide merge; a partial build that ORB maps to a *different*
  slide can create an extra cutaway — just delete it in Premiere.
- **Fewer than 46 placed is expected** — short flip-through slides (<5 s dwell) are intentionally skipped, and
  low-quality matches may be missed. Add missing slides by hand at the marked times.
- **V3 still geometry & background.** Deck PNGs are 4:3 content padded to 16:9 with solid bars (black on the 6
  photo slides, white on the 40 text slides). For V3 the tool strips the bars and rebuilds each slide as the
  sharp content centred over a **blurred upscaled copy of itself**, then squeezes it to **1440×1080 anamorphic**
  and writes a **pHYs chunk so the PNG itself carries PAR 1.333** (Premiere reads a still's PAR from the file,
  not the XML). That displays at correct 16:9 / 100% width with no Scale-to-Frame — closing the square-pixel
  stretch open item from `slides_to_tv.md`. Background blur strength = `BG_BLUR_DOWN` (10; 16 was too strong,
  6 too light). Manual PAR fallback in Step 6 if a Premiere version ignores pHYs.
- **create_transcript.py**: run with `.venv_whisper\Scripts\python.exe` (Windows; the docstring lists both
  the Windows and the macOS `bin/python` invocations). It lives in `tools/` so `BASE_DIR` resolves to the
  project root, and ffmpeg comes from `ffbin.py` (need not be on PATH).
- **Dependencies.** `place_slides.py` itself adds none — numpy + cv2 (system Python), and it imports the
  tokenizer from `slide_to_text.py` (no heavy deps loaded on that path). The read-aloud trigger's OCR lives in
  `slide_to_text.py`: `pip install pytesseract` + the Tesseract binary with the `fra` pack (see
  `workflows/slide_to_text.md`). place_slides degrades gracefully if `04_slide_text.json` is absent.

## Changelog

- 2026-06-29 — Initial version. Design grilled + Phase-0 spike validated (matcher = ORB, change = frame-diff,
  fixed manual quad). Decoupled timing (robust) from identity (best-effort, editor-correctable).
- 2026-06-29 — V3 stills now rendered at 1440×1080 anamorphic (was square-pixel + Scale-to-Frame → it
  stretched to 133%) with a blurred-upscaled background replacing the black/white pillarbox bars.
- 2026-06-29 — Embedded PAR 1.333 in the still PNGs (pHYs) so Premiere reads them anamorphic (was 1.0 /
  squeezed); softened the background blur (downscale 16 → 10).
- 2026-07-03 — Added the **read-aloud trigger** (independent transcript signal): new pre-step
  `slide_to_text.py` (OCR/vector per-slide text → `04_slide_text.json`); place_slides now runs a
  transcript-match pass and merges it with the screen cutaways (add speech-placed slides, relabel ORB
  mislabels, cross-validate). Superseded the "transcript↔slide-text matching is impossible" note — it's now
  possible via OCR. Screen-only remains the fallback when `04_slide_text.json` is absent.
