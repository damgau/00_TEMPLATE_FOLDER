# Workflow: slide_to_text (per-slide text for the read-aloud trigger)

Extract and clean each deck slide's text so `place_slides.py` can match it against the spoken transcript
("speaker reads a slide out loud → show that slide"). Stage-4 side-chain, sibling to `create_transcript.py`.

---

## Objective

Produce `OUTPUT/04_slide_text.json` — per-slide cleaned tokens + a deck-wide `doc_freq` — keyed to the deck
`manifest.json` slide number `n`, so the identity is the *same* `n` place_slides emits on V3.

Why it exists: the Tallier deck arrived as **image-only JPEGs with no text layer** (manifest `text` is `""`),
so the text must be **OCR'd** off the rendered PNGs. Keeping extraction here (deterministic, cacheable) apart
from matching (in place_slides) keeps both testable.

## Required Inputs

- `OUTPUT/slides/<deck>/` — `manifest.json` + `NNN.png` (from `slides_to_tv.py`). The tool reads `manifest`
  for the `n → png → source_page` mapping and OCRs each PNG.
- **Optional** `--source <deck.pdf|deck.pptx>` — if the original vector deck exists, pull exact text from it
  (no OCR error) via `slides_to_tv.ingest_pdf/ingest_pptx`, aligned by `source_page`.

## Tools Used

- `tools/slide_to_text.py` — text source priority per slide: (1) non-empty manifest `text` → (2) `--source`
  vector text → (3) OCR the PNG with Tesseract (`lang=fra`). Then normalize (lowercase, strip accents,
  drop punctuation / short tokens / French stopwords) → tokens.

## Prerequisite — Tesseract (OCR path only)

- `pip install pytesseract` (system Python 3.14 — pure-Python wrapper, no ML wheels needed).
- Install the **Tesseract-OCR** binary **with the French (`fra`) language pack**.
  - Windows: install to the default `C:\Program Files\Tesseract-OCR\` (auto-found), tick French during setup.
  - If it's not on PATH and not in the default dir, set `TESSERACT_BIN` in `.env` (mirrors `SOFFICE_BIN`).
- The manifest-text and `--source` PDF/PPTX paths need no Tesseract.

## Steps

1. Confirm the deck is converted: `OUTPUT/slides/<deck>/manifest.json` + PNGs exist (run `slides_to_tv.py` if not).
2. Run:
   ```
   python tools\slide_to_text.py
   ```
   With no `--slides`, the tool auto-resolves the **sole** deck dir under `OUTPUT/slides/` (the slug
   changes per talk, so there is no fixed default); it aborts with the deck list if several are present.
   (or `--source path\to\deck.pptx` when the original vector deck exists; `--slides`, `--output`, `--lang` to override).
3. Sanity-check `OUTPUT/04_slide_text.json`: text-bearing slides have non-empty `tokens`; spot-check 2–3
   slides' `raw` against the PNG; `doc_freq` top entries are the template/common words (expected).

## Expected Outputs

`OUTPUT/04_slide_text.json`:
```json
{ "deck": "...", "slides_dir": "...", "lang": "fra", "source": "ocr|vector|mixed", "n_slides": 46,
  "slides": [ {"n":1, "png":"001.png", "origin":"ocr", "raw":"…", "tokens":["marche",…], "n_tokens":37} ],
  "doc_freq": { "marche":12, "communication":3, … } }
```
`doc_freq` = number of slides each token appears on → place_slides turns it into `idf = log(N/df)` to
down-weight the shared white-template vocabulary.

## Edge Cases & Known Issues

- **Output must NOT live in the slides dir.** `slides_to_tv.prepare_output` treats any non-PNG /
  non-`manifest.json` file there as "foreign" and **aborts**. Default output is `OUTPUT/04_slide_text.json`
  (outside the deck dir); keep it there.
- **Image slides (photos) yield few/no tokens** — expected; they simply get no read-aloud trigger and rely on
  the screen (ORB) pass in place_slides.
- **OCR noise is tolerated** — matching is fuzzy (idf-weighted token overlap in a window), so a few misread
  characters don't break a slide's placement as long as several distinctive tokens survive.
- **No `fra` data** → guided error naming the missing language pack. `--lang eng` is a stopgap but hurts
  accented-French accuracy.
- Re-run anytime; it's deterministic and overwrites its single JSON output.

## Changelog

- 2026-07-03 — Initial version. Added to enable the read-aloud trigger in `place_slides.py`
  (see `workflows/place_slides.md`). Tesseract (`fra`) chosen over EasyOCR/PaddleOCR — pure-Python wrapper,
  safe on system Python 3.14 where torch/paddle wheels may be missing.
