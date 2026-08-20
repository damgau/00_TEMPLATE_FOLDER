#!/usr/bin/env python3
"""
Tool: slide_to_text.py  (Stage 4 side-chain — feeds place_slides.py)
Purpose: Extract and CLEAN the text of each deck slide so place_slides.py can match
         it against the spoken transcript ("speaker reads a slide out loud -> show
         that slide"). Keyed to the deck manifest's slide number `n`.

WHY a separate tool: the Tallier deck arrived as image-only JPEGs with no text layer
(manifest `text` is "" for all 46 slides), so the text has to be OCR'd off the rendered
PNGs. Decoupling extraction (here) from matching (place_slides) keeps each testable.

Text source per slide, in priority order:
  1. manifest `text` if non-empty (a prior PDF/PPTX slides_to_tv run filled it for free)
  2. --source PDF/PPTX vector text (reuses slides_to_tv.ingest_pdf/ingest_pptx)
  3. OCR the slide PNG with Tesseract (lang=fra) — the real path for this deck

Output: OUTPUT/04_slide_text.json  (NOT inside the slides dir — slides_to_tv aborts on
        any foreign file there). Schema:
  { "deck","lang","source", "slides":[{"n","png","raw","tokens","n_tokens"}], "doc_freq":{tok:df} }

Prerequisite (OCR path): the Tesseract binary + French data. Install Tesseract-OCR with
the `fra` language pack; if it's not on PATH, set TESSERACT_BIN in .env (like SOFFICE_BIN).

Run with system Python (same as slides_to_tv / place_slides):
    python tools/slide_to_text.py
"""

import argparse
import json
import os
import re
import sys
import unicodedata
from functools import lru_cache
from glob import glob
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from dotenv import load_dotenv
load_dotenv()

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

BASE_DIR   = Path(__file__).parent.parent
OUTPUT_DIR = BASE_DIR / "OUTPUT"
SLIDES_ROOT    = OUTPUT_DIR / "slides"
DEFAULT_OUTPUT = OUTPUT_DIR / "04_slide_text.json"


def resolve_deck_dir(root=None):
    """Auto-resolve the deck dir to use when --slides is omitted.

    slides_to_tv.py writes OUTPUT/slides/<deck-slug>/{NNN.png, manifest.json}, one
    level below OUTPUT/slides, and the slug changes per talk — so no fixed default
    path can be right. Descend instead: take the sole deck under the root (the
    normal case, one talk at a time). Exits with a usable message rather than
    prompting; pass --slides explicitly when several decks are present.
    """
    root = Path(root) if root is not None else SLIDES_ROOT
    if (root / "manifest.json").is_file():
        return root                       # root already IS a deck dir
    decks = sorted(d for d in root.iterdir()
                   if d.is_dir() and (d / "manifest.json").is_file()) if root.is_dir() else []
    if len(decks) == 1:
        return decks[0]
    if not decks:
        sys.exit(f"[ERROR] No converted deck under {root} — run tools/slides_to_tv.py first.")
    names = ", ".join(d.name for d in decks)
    sys.exit(f"[ERROR] {len(decks)} decks under {root} ({names}); pass --slides <deck-dir>.")

MIN_TOKEN_LEN = 3
# Small French stopword set — high-frequency function words carry no slide identity.
# (Short tokens < MIN_TOKEN_LEN are dropped anyway; this catches the longer ones.)
STOPWORDS_FR = {
    "les", "des", "une", "aux", "ces", "ses", "mes", "tes", "nos", "vos", "leur",
    "leurs", "cette", "cet", "mon", "ton", "son", "notre", "votre", "que", "qui",
    "quoi", "dont", "pour", "par", "sur", "sous", "dans", "avec", "sans", "chez",
    "vers", "entre", "est", "sont", "etre", "avoir", "fait", "faire", "plus",
    "moins", "tres", "bien", "aussi", "donc", "car", "mais", "puis", "alors",
    "quand", "comme", "tout", "tous", "toute", "toutes", "ceux", "celle", "celles",
    "nous", "vous", "ils", "elles", "elle", "cela", "ceci", "leurs", "vos", "nos",
}


# ---------------------------------------------------------------------------
# Normalization — shared with place_slides.py (imported there).
# ---------------------------------------------------------------------------

def normalize_text(s: str) -> str:
    """Lowercase, NFKD-strip accents (pattern from slides_to_tv.slugify), and turn any
    run of non-alphanumeric characters into a single space."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"[^0-9a-z]+", " ", s)
    return s.strip()


def tokenize(s: str) -> list:
    """Normalized content tokens: drop short tokens and French stopwords. Order kept
    (place_slides uses order for an in-sequence bonus)."""
    return [t for t in normalize_text(s).split()
            if len(t) >= MIN_TOKEN_LEN and t not in STOPWORDS_FR]


# ---------------------------------------------------------------------------
# Tesseract resolver — mirrors slides_to_tv.soffice(): lazy, cached, env-first.
# ---------------------------------------------------------------------------

@lru_cache(maxsize=None)
def tesseract() -> str:
    """Resolve the Tesseract binary. Order: TESSERACT_BIN (.env) -> PATH -> known
    Windows install glob -> guided error. Lazy so the vector-text / manifest-text
    paths never pay for it."""
    import shutil

    env = os.environ.get("TESSERACT_BIN")
    if env and Path(env).exists():
        return env

    hit = shutil.which("tesseract")
    if hit:
        return hit

    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        "/opt/homebrew/bin/tesseract",
        "/usr/local/bin/tesseract",
        "/usr/bin/tesseract",
    ]
    for pat in candidates:
        hits = sorted(glob(pat))
        if hits:
            return hits[-1]

    sys.exit(
        "[ERROR] Tesseract not found — required to OCR image-only slides.\n"
        "        Install Tesseract-OCR *with the French (fra) language pack*, or set\n"
        "        TESSERACT_BIN in .env to tesseract's full path.\n"
        "        (The manifest-text and --source PDF/PPTX paths do not need it.)"
    )


@lru_cache(maxsize=None)
def _apply_tessdata_dir():
    """Point Tesseract at a local traineddata folder via TESSDATA_PREFIX (env, read
    directly by the binary — space-safe, unlike the --tessdata-dir config which
    pytesseract splits on whitespace). Lets French data live in an admin-free folder
    when the system install lacks it. TESSDATA_DIR (.env) overrides TESSDATA_PREFIX."""
    d = os.environ.get("TESSDATA_DIR")
    if d and Path(d).is_dir() and any(Path(d).glob("*.traineddata")):
        os.environ["TESSDATA_PREFIX"] = d


def ocr_png(png_path: Path, lang: str) -> str:
    import pytesseract
    from PIL import Image

    pytesseract.pytesseract.tesseract_cmd = tesseract()
    _apply_tessdata_dir()
    try:
        img = Image.open(png_path)
        img.load()
    except Exception as exc:
        print(f"  [WARN] {png_path.name}: cannot open ({exc})")
        return ""
    try:
        return pytesseract.image_to_string(img, lang=lang)
    except pytesseract.TesseractError as exc:
        if "fra" in lang and ("Failed loading language" in str(exc) or "tessdata" in str(exc)):
            sys.exit(f"[ERROR] Tesseract has no '{lang}' language data. Install the French "
                     f"(fra) pack, or pass --lang eng.\n        {exc}")
        raise


# ---------------------------------------------------------------------------
# --source PDF/PPTX vector text -> {source_page: text}
# ---------------------------------------------------------------------------

def source_text_map(source: Path) -> dict:
    """Extract vector text per page from a PDF/PPTX via slides_to_tv's ingest, keyed by
    source_page (1-based)."""
    from slides_to_tv import ingest_pdf, ingest_pptx, detect_source

    kind = detect_source(source)
    if kind == "pdf":
        slides, _ = ingest_pdf(source)
    elif kind == "pptx":
        slides, _ = ingest_pptx(source)
    else:
        sys.exit(f"[ERROR] --source must be a .pdf or .pptx (got {kind}: {source})")
    return {sl["source_page"]: (sl.get("text") or "") for sl in slides}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Extract + clean per-slide text (OCR or vector) for transcript matching.")
    ap.add_argument("--slides", default=None,
                    help="Deck dir with manifest.json + PNGs "
                         "(default: the sole deck under OUTPUT/slides/)")
    ap.add_argument("--source", default=None,
                    help="Optional .pdf/.pptx to pull exact vector text from instead of OCR")
    ap.add_argument("--output", default=str(DEFAULT_OUTPUT))
    ap.add_argument("--lang", default="fra", help="Tesseract language (default fra)")
    args = ap.parse_args()

    slides_dir = Path(args.slides) if args.slides else resolve_deck_dir()
    manifest_path = slides_dir / "manifest.json"
    if not manifest_path.exists():
        sys.exit(f"[ERROR] Slides manifest not found: {manifest_path}")
    print(f"[0/3] Deck: {slides_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    src_map = None
    if args.source:
        src_path = Path(args.source)
        if not src_path.exists():
            sys.exit(f"[ERROR] --source not found: {src_path}")
        print(f"[1/3] Vector text from source: {src_path.name}")
        src_map = source_text_map(src_path)
    else:
        print("[1/3] No --source; using manifest text where present, else OCR (Tesseract)")

    slides_out = []
    n_ocr = n_manifest = n_source = n_empty = 0
    print(f"[2/3] Extracting text for {len(manifest['slides'])} slide(s) -> lang={args.lang}")
    for s in manifest["slides"]:
        n, png = s["n"], s["png"]
        raw = (s.get("text") or "").strip()
        origin = "manifest"
        if raw:
            n_manifest += 1
        elif src_map is not None:
            raw = (src_map.get(s.get("source_page"), "") or "").strip()
            origin = "source"
            n_source += 1
        else:
            raw = ocr_png(slides_dir / png, args.lang).strip()
            origin = "ocr"
            n_ocr += 1
        toks = tokenize(raw)
        if not toks:
            n_empty += 1
        slides_out.append({"n": n, "png": png, "origin": origin,
                           "raw": raw, "tokens": toks, "n_tokens": len(toks)})

    # deck-wide document frequency: # of slides each token appears on (-> idf in Stage 5)
    doc_freq = {}
    for so in slides_out:
        for t in set(so["tokens"]):
            doc_freq[t] = doc_freq.get(t, 0) + 1

    source_label = "vector" if (src_map is not None or n_manifest) and not n_ocr else \
                   "mixed" if n_ocr and (n_manifest or n_source) else \
                   "ocr" if n_ocr else "vector"
    out = {
        "deck": manifest.get("deck"),
        "slides_dir": str(slides_dir),
        "lang": args.lang,
        "source": source_label,
        "n_slides": len(slides_out),
        "slides": slides_out,
        "doc_freq": dict(sorted(doc_freq.items(), key=lambda kv: -kv[1])),
    }
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[3/3] Wrote {out_path}")
    print(f"[OK] slides: {len(slides_out)}  (ocr {n_ocr}, manifest {n_manifest}, "
          f"source {n_source}); {n_empty} slide(s) had no usable text; "
          f"vocab {len(doc_freq)} tokens")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
