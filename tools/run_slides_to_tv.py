#!/usr/bin/env python3
"""
Tool: run_slides_to_tv.py
Purpose: Run `workflows/slides_to_tv.md` end-to-end with no manual steps. Preflights
         the dependencies, auto-discovers the deck under INPUT/, runs the existing
         converter `tools/slides_to_tv.py` untouched, then *verifies* every PNG and
         manifest.json it wrote (replacing the manual spot-check) and emits a report.
Inputs:  --input   deck path override (a .pdf, a .pptx, or an image folder).
                   Omitted -> auto-discovered under INPUT/.
         --output  passed straight through to the converter
         --fill    passed straight through to the converter (auto|white|black|#RRGGBB)
         --all     convert every deck discovered instead of refusing when ambiguous
         --strict  treat advisories (softness, empty text, skipped pages) as failures
Outputs: OUTPUT/slides/<deck-slug>/ — 001.png..NNN.png + manifest.json, written by the
         converter, byte-identical to a manual run (this runner only wraps it).
         .tmp/slides_to_tv_report.json — this runner's machine-readable verification report.

The report deliberately does NOT live in the deck's output dir: the converter's
prepare_output() treats anything that is not *.png / manifest.json as a foreign file and
refuses to run, so a report written there would break the next run's idempotency.

Not verified: text *readability* — that needs OCR and is out of this workflow's scope.
Not automated: the Premiere V3 import (a GUI action; superseded by tools/place_slides.py).
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

load_dotenv()

# Same UTF-8 stdout reconfigure as the converter, so accented deck names ("pelerinage")
# don't crash on Windows cp1252.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

# Reuse the converter's own definitions — never duplicate them.
import slides_to_tv as conv
from slides_to_tv import IMG_SUFFIXES, TARGET_H, TARGET_W, slugify

BASE_DIR = Path(__file__).parent.parent
INPUT_DIR = BASE_DIR / "INPUT"
OUTPUT_DIR = BASE_DIR / "OUTPUT"
TMP_DIR = BASE_DIR / ".tmp"
CONVERTER = Path(__file__).parent / "slides_to_tv.py"
REPORT_PATH = TMP_DIR / "slides_to_tv_report.json"

DISCOVER_DEPTH = 2          # INPUT/<folder>/<deck> is as deep as decks are ever filed
GEOM_TOL_PX = 2             # px slack on the analytic content box (pdfium rounds its render size)
IMG_FOLDER_MIN = 3          # a dir needs at least this many images to count as a deck
IMG_FOLDER_FRAC = 0.5       # ...and this fraction of its files must be images
THUMB_PX = 128              # grayscale thumb size for the content/no-stretch comparison
CONTENT_MATCH_MIN = 0.90    # floor for correlation between the content box and its source
                            # (measured on the real deck: correct slides >= 0.970)

# P2 camera-card structure (see panasonic_p2_reference.md §1). INPUT/ holds the camera
# cards next to the deck, and P2's ICON/ folder is full of real thumbnail BMPs — it would
# otherwise look exactly like a folder of exported slides. Never descend into a card.
P2_DIRS = {"VIDEO", "AUDIO", "CLIP", "PROXY", "ICON", "VOICE", "AVCLIP", "CONTENTS"}


# ---------------------------------------------------------------------------
# Step 1 — preflight (replaces the manual `python -c "import ..."` check)
# ---------------------------------------------------------------------------

def preflight_deps(kinds) -> list:
    """Confirm every dependency the run will need, before any work starts. Returns a
    list of human-readable check lines; exits 1 with the workflow's own guidance if a
    dependency is missing."""
    checks = []
    try:
        import numpy  # noqa: F401
        import pypdfium2  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError as exc:
        sys.exit(f"[ERROR] Missing Python dependency ({exc.name}). "
                 "Run: pip install pypdfium2 pillow numpy\n"
                 "        (Use system Python 3.14 — the project .venv is broken.)")
    checks.append(f"deps: pypdfium2 + Pillow + numpy OK (Python {sys.version.split()[0]})")

    # soffice is only needed for PPTX — resolve it up front so a deck never dies mid-convert.
    if "pptx" in kinds:
        try:
            binary = conv.soffice()
        except SystemExit as exc:
            sys.exit(f"[ERROR] Preflight failed — PPTX input needs LibreOffice.\n{exc}")
        checks.append(f"soffice: {binary}")
    else:
        checks.append("soffice: not needed (no PPTX input)")
    return checks


# ---------------------------------------------------------------------------
# Step 2 — deck discovery (replaces manually locating and typing --input)
# ---------------------------------------------------------------------------

def _is_image_folder(d: Path) -> bool:
    """A deck folder = several image files, mostly images. Mirrors the converter's own
    junk tolerance: dotfiles (._AppleDouble, .DS_Store) don't count either way."""
    try:
        files = [p for p in d.iterdir() if p.is_file() and not p.name.startswith(".")]
    except OSError:
        return False
    if not files:
        return False
    imgs = [p for p in files if p.suffix.lower() in IMG_SUFFIXES]
    return len(imgs) >= IMG_FOLDER_MIN and len(imgs) >= IMG_FOLDER_FRAC * len(files)


def _is_p2_card(d: Path) -> bool:
    """A P2 camera card, not a deck: its subfolders are the P2 structure."""
    try:
        subs = {p.name.upper() for p in d.iterdir() if p.is_dir()}
    except OSError:
        return False
    return bool(subs) and len(subs & P2_DIRS) >= 2


def discover_decks(root: Path) -> list:
    """Find every deck under INPUT/ (depth-limited): *.pdf, *.pptx, or an image folder.
    P2 camera cards are skipped whole — their ICON/ thumbnails would otherwise read as a
    folder of exported slides."""
    found = []
    if not root.exists():
        return found

    def walk(d: Path, depth: int):
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return
        for p in entries:
            if p.name.startswith("."):
                continue
            if p.is_file():
                if p.suffix.lower() in (".pdf", ".pptx"):
                    found.append(p)
            elif p.is_dir():
                if p.name.upper() in P2_DIRS or _is_p2_card(p):
                    continue
                if _is_image_folder(p):
                    found.append(p)
                elif depth < DISCOVER_DEPTH:
                    walk(p, depth + 1)

    walk(root, 1)
    return found


def deck_output_dir(deck: Path, kind: str, override) -> Path:
    """Where the converter will write — derived exactly as the converter derives it."""
    if override:
        return Path(override)
    name = deck.name if kind == "images" else deck.stem
    return OUTPUT_DIR / "slides" / slugify(name)


# ---------------------------------------------------------------------------
# Step 3 — run the converter (streamed + captured, so step 3's console review is
# automated without changing what the converter prints or writes)
# ---------------------------------------------------------------------------

def _as_arg(p: Path) -> str:
    """Project-relative when inside the repo. The converter records --input verbatim in
    manifest["source"], so passing the same relative path a human would type keeps the
    manifest byte-identical to a manual run (the child runs with cwd=BASE_DIR)."""
    try:
        return str(p.relative_to(BASE_DIR))
    except ValueError:
        return str(p)


def run_converter(deck: Path, out_dir: Path, fill: str):
    cmd = [sys.executable, str(CONVERTER), "--input", _as_arg(deck),
           "--output", _as_arg(out_dir), "--fill", fill]
    print(f"$ {' '.join(cmd)}\n", flush=True)

    proc = subprocess.Popen(
        cmd, cwd=str(BASE_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    lines = []
    for line in proc.stdout:
        line = line.rstrip("\n")
        lines.append(line)
        print("  | " + line, flush=True)
    proc.wait()
    return proc.returncode, lines


def parse_console(lines) -> dict:
    """Turn the converter's console into structured advisories (workflow step 3)."""
    warns = [ln.strip() for ln in lines if "[WARN]" in ln]
    return {
        "warnings": warns,
        "softness_warning": any("upscaled from a low-res source" in w for w in warns),
        "no_numeric_sequence": any("no parseable numeric sequence" in w for w in warns),
        "per_slide_warnings": [w for w in warns
                               if "render failed" in w or "reframe failed" in w],
    }


# ---------------------------------------------------------------------------
# Step 4 — verify the output (replaces the manual PNG / manifest spot-check)
# ---------------------------------------------------------------------------

def _gray_thumb(im):
    """Aspect-squashed grayscale thumbnail — the comparable form of a slide and its source."""
    import numpy as np
    from PIL import Image
    return np.asarray(im.convert("L").resize((THUMB_PX, THUMB_PX), Image.LANCZOS),
                      dtype=np.float64)


def _pearson(a, b) -> float:
    import numpy as np
    a = a - a.mean()
    b = b - b.mean()
    denom = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return 1.0 if denom == 0 else float((a * b).sum() / denom)


def _source_pages(manifest, deck: Path):
    """Map source_page -> (w, h, gray_thumb) of the true source, so both the content box
    and the content itself can be checked against it. PDF: page size + a small render via
    pypdfium2. PPTX: the intermediate .tmp/<stem>.pdf the converter left behind. Images:
    the source file. Returns {} when the source can't be recovered — the geometry check is
    then skipped with a note, not faked."""
    kind = manifest["source_kind"]
    pages = {}

    if kind == "images":
        from PIL import Image
        for sl in manifest["slides"]:
            src = sl.get("source_file")
            if not src:
                continue
            p = deck / src
            if not p.exists():
                continue
            try:
                with Image.open(p) as im:
                    im.load()
                    pages[sl["source_page"]] = (im.size[0], im.size[1], _gray_thumb(im))
            except Exception:
                pass
        return pages

    pdf_path = deck if kind == "pdf" else (TMP_DIR / (deck.stem + ".pdf"))
    if not pdf_path.exists():
        return pages
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(pdf_path))
        for i in range(len(pdf)):
            page = pdf[i]
            w, h = page.get_size()          # points; only the aspect is used
            thumb = _gray_thumb(page.render(scale=(2 * THUMB_PX) / max(w, h)).to_pil())
            page.close()
            pages[i + 1] = (w, h, thumb)
        pdf.close()
    except Exception:
        return {}
    return pages


def _expected_box(sw, sh):
    """The contained (undistorted) size the converter's reframe() would produce."""
    scale = min(TARGET_W / sw, TARGET_H / sh)
    cw = max(1, min(TARGET_W, round(sw * scale)))
    ch = max(1, min(TARGET_H, round(sh * scale)))
    return cw, ch


def verify(out_dir: Path, deck: Path, console: dict, kind: str) -> dict:
    """Assert everything the workflow's step 4 asks a human to eyeball, except text
    readability. Hard failures land in `failures`, soft ones in `advisories`."""
    import numpy as np
    from PIL import Image

    failures, advisories, notes = [], [], []

    man_path = out_dir / "manifest.json"
    if not man_path.exists():
        return {"ok": False, "failures": [f"no manifest.json in {out_dir}"],
                "advisories": [], "notes": [], "checks": {}}
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    slides = manifest.get("slides", [])
    skipped = manifest.get("skipped", [])

    if not slides:
        failures.append("manifest lists zero slides")

    # --- manifest <-> disk agreement -------------------------------------------------
    on_disk = sorted(p.name for p in out_dir.glob("*.png"))
    listed = [s["png"] for s in slides]
    missing = [n for n in listed if not (out_dir / n).exists()]
    extra = [n for n in on_disk if n not in set(listed)]
    if missing:
        failures.append(f"manifest lists {len(missing)} PNG(s) not on disk: {missing[:5]}")
    if extra:
        failures.append(f"{len(extra)} PNG(s) on disk not in the manifest: {extra[:5]}")

    # --- contiguous renumbering + true source identity preserved ---------------------
    ns = [s["n"] for s in slides]
    if ns != list(range(1, len(slides) + 1)):
        failures.append("manifest 'n' is not contiguous 1..N")
    pad = max(3, len(str(len(slides))))
    bad_names = [s["png"] for s in slides if s["png"] != f"{s['n']:0{pad}d}.png"]
    if bad_names:
        failures.append(f"PNG filename does not match its n: {bad_names[:5]}")
    pages = [s["source_page"] for s in slides]
    if len(set(pages)) != len(pages):
        failures.append("duplicate source_page values — source identity lost")
    if pages != sorted(pages):
        failures.append("source_page values are not increasing — source order lost")

    # --- geometry: 1920x1080 RGB, contained (no stretch), symmetric bars -------------
    pages = _source_pages(manifest, deck)
    if not pages:
        notes.append("source unavailable — content-box geometry and no-stretch checks "
                     "skipped (size/mode/bar-colour still checked)")
    geom_checked = 0
    bad_size, bad_mode, bad_geom, bad_bar, bad_content = [], [], [], [], []

    for s in slides:
        p = out_dir / s["png"]
        if not p.exists():
            continue
        with Image.open(p) as im:
            if im.size != (TARGET_W, TARGET_H):
                bad_size.append(f"{s['png']}={im.size[0]}x{im.size[1]}")
                continue
            if im.mode != "RGB":
                bad_mode.append(f"{s['png']}={im.mode}")
            im = im.convert("RGB")
            arr = np.asarray(im)
            full_thumb = _gray_thumb(im)
            content_crop = None
            src = pages.get(s["source_page"])
            if src:
                cw_, ch_ = _expected_box(src[0], src[1])
                x0_, y0_ = (TARGET_W - cw_) // 2, (TARGET_H - ch_) // 2
                content_crop = _gray_thumb(im.crop((x0_, y0_, x0_ + cw_, y0_ + ch_)))

        bar_hex = s.get("bar_color")
        if bar_hex:
            bar = np.array([int(bar_hex[1:3], 16), int(bar_hex[3:5], 16),
                            int(bar_hex[5:7], 16)], dtype=np.uint8)
            # The canvas corner is always bar, whatever the slide contains.
            if not np.array_equal(arr[0, 0], bar):
                bad_bar.append(f"{s['png']}: corner {tuple(int(v) for v in arr[0, 0])} "
                               f"!= declared {bar_hex}")

        src = pages.get(s["source_page"])
        if not src:
            continue
        sw, sh, src_thumb = src
        cw, ch = _expected_box(sw, sh)
        geom_checked += 1

        # --- no-stretch, checked against the source itself ---------------------------
        # The bar-region test below is vacuous when the slide's own content happens to
        # match the bar colour (a dark slide on black bars), so stretching is caught
        # structurally instead: the source must correlate better with the contained
        # content box than with the whole frame. Measured on the real deck, correct
        # slides clear this by +0.15..+0.21; a slide stretched to fill scores negative.
        r_box = _pearson(content_crop, src_thumb)
        r_full = _pearson(full_thumb, src_thumb)
        if r_box < CONTENT_MATCH_MIN:
            bad_content.append(f"{s['png']}: content box correlates {r_box:.3f} with its "
                               f"source (< {CONTENT_MATCH_MIN}) — wrong or misplaced content")
        elif (cw, ch) != (TARGET_W, TARGET_H) and r_box <= r_full:
            bad_content.append(f"{s['png']}: source fits the full frame as well as the "
                               f"{cw}x{ch} box (r_full={r_full:.3f} >= r_box={r_box:.3f}) "
                               "— slide appears stretched, not padded")

        if (cw, ch) == (TARGET_W, TARGET_H):
            # Native 16:9 -> the workflow says no bars at all.
            if bar_hex is not None:
                bad_geom.append(f"{s['png']}: native 16:9 but bar_color={bar_hex}")
            continue
        if bar_hex is None:
            bad_geom.append(f"{s['png']}: bar_color null but content is {cw}x{ch}")
            continue

        # Everything outside the centred, undistorted content box must be exactly the
        # declared bar colour. That single assertion proves the slide was contained (not
        # stretched), centred, and that the bars are symmetric and the right colour.
        x0, y0 = (TARGET_W - cw) // 2, (TARGET_H - ch) // 2
        bx0, by0 = max(0, x0 - GEOM_TOL_PX), max(0, y0 - GEOM_TOL_PX)
        bx1 = min(TARGET_W, x0 + cw + GEOM_TOL_PX)
        by1 = min(TARGET_H, y0 + ch + GEOM_TOL_PX)
        mask = np.ones((TARGET_H, TARGET_W), dtype=bool)
        mask[by0:by1, bx0:bx1] = False
        outside = arr[mask]
        if outside.size and not np.all(outside == bar):
            n_bad = int(np.count_nonzero(np.any(outside != bar, axis=1)))
            bad_geom.append(f"{s['png']}: {n_bad} px outside the {cw}x{ch} content box "
                            f"are not the declared bar colour {bar_hex}")

    if bad_size:
        failures.append(f"{len(bad_size)} PNG(s) are not {TARGET_W}x{TARGET_H}: {bad_size[:5]}")
    if bad_mode:
        failures.append(f"{len(bad_mode)} PNG(s) are not RGB: {bad_mode[:5]}")
    if bad_bar:
        failures.append(f"{len(bad_bar)} PNG(s) disagree with their manifest bar_color: {bad_bar[:3]}")
    if bad_geom:
        failures.append(f"{len(bad_geom)} PNG(s) failed the contain/centre/bars check: {bad_geom[:3]}")
    if bad_content:
        failures.append(f"{len(bad_content)} PNG(s) failed the no-stretch/content check: "
                        f"{bad_content[:3]}")

    # --- text layer ------------------------------------------------------------------
    empty_text = [s["png"] for s in slides if not (s.get("text") or "").strip()]
    if kind == "images":
        non_empty = [s["png"] for s in slides if (s.get("text") or "").strip()]
        if non_empty:
            failures.append(f"image-folder deck has text on {len(non_empty)} slide(s) "
                            "(expected empty — no text layer)")
    elif empty_text:
        advisories.append(f"{len(empty_text)} page(s) have an empty text layer "
                          f"(image-only slides are legitimate): {empty_text[:5]}")

    # --- console advisories from step 3 ----------------------------------------------
    if console["softness_warning"]:
        advisories.append("low-res source upscaled — slides may look soft on TV")
    if console["no_numeric_sequence"]:
        advisories.append("no numeric sequence in filenames — slide order may be wrong")
    if skipped:
        advisories.append(f"{len(skipped)} source page(s) skipped: "
                          + ", ".join(str(s["source_page"]) for s in skipped[:8]))

    notes.append("text readability NOT verified (needs OCR) — the one residual visual check")

    return {
        "ok": not failures,
        "failures": failures,
        "advisories": advisories,
        "notes": notes,
        "checks": {
            "slides": len(slides),
            "pngs_on_disk": len(on_disk),
            "skipped": len(skipped),
            "geometry_verified": geom_checked,
            "geometry_total": len(slides),
            "size_mode_verified": len(slides) - len(bad_size),
        },
        "manifest": {k: manifest.get(k) for k in
                     ("deck", "source", "source_kind", "fill_mode", "fps", "size")},
    }


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def process(deck: Path, args) -> dict:
    kind = conv.detect_source(deck)
    out_dir = deck_output_dir(deck, kind, args.output)

    print(f"\n=== {deck.name}  ({kind}) -> {out_dir} ===")
    code, lines = run_converter(deck, out_dir, args.fill)
    console = parse_console(lines)

    result = {"deck": deck.name, "source": str(deck), "kind": kind,
              "output_dir": str(out_dir), "converter_exit": code,
              "console": console}

    if code != 0:
        tail = [ln for ln in lines if ln.strip()][-3:]
        result.update({"ok": False, "failures": [f"converter exited {code}"] + tail,
                       "advisories": [], "notes": [], "checks": {}})
        print(f"\n[FAIL] converter exited {code} — see its message above.")
        return result

    print("\n[verify] checking every PNG + manifest.json ...")
    result.update(verify(out_dir, deck, console, kind))

    for f in result["failures"]:
        print(f"  [FAIL] {f}")
    for a in result["advisories"]:
        print(f"  [ADVISORY] {a}")
    for n in result["notes"]:
        print(f"  [note] {n}")
    c = result["checks"]
    if c and result["ok"]:
        print(f"  [PASS] {c['slides']} slide(s): {c['size_mode_verified']}/{c['slides']} "
              f"verified {TARGET_W}x{TARGET_H} RGB; "
              f"{c['geometry_verified']}/{c['geometry_total']} verified against the source "
              f"(contained, no stretch, centred, correct bars)")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the slides_to_tv workflow end-to-end with no manual steps: "
                    "preflight, discover the deck, convert, verify, report.")
    parser.add_argument("--input", default=None,
                        help="Deck override (.pdf, .pptx, or image folder). "
                             "Default: auto-discover under INPUT/")
    parser.add_argument("--output", default=None, help="Passed through to the converter")
    parser.add_argument("--fill", default="auto", help="auto | white | black | #RRGGBB")
    parser.add_argument("--all", action="store_true",
                        help="Convert every discovered deck instead of refusing when ambiguous")
    parser.add_argument("--strict", action="store_true",
                        help="Treat advisories as failures (unattended runs)")
    args = parser.parse_args()

    TMP_DIR.mkdir(exist_ok=True)

    # --- resolve the deck(s) ---------------------------------------------------------
    if args.input:
        deck = Path(args.input)
        if not deck.exists():
            sys.exit(f"[ERROR] Input not found: {deck}")
        decks = [deck]
    else:
        decks = discover_decks(INPUT_DIR)
        if not decks:
            sys.exit(f"[ERROR] No deck found under {INPUT_DIR} "
                     "(looked for *.pdf, *.pptx, or a folder of images). "
                     "Pass --input to point at one.")
        if len(decks) > 1 and not args.all:
            listing = "\n".join(f"          - {d}" for d in decks)
            sys.exit(f"[ERROR] {len(decks)} decks found under {INPUT_DIR}:\n{listing}\n"
                     "        Pass --input to pick one, or --all to convert them all.")
        print(f"[discover] {len(decks)} deck(s) under {INPUT_DIR}:")
        for d in decks:
            print(f"           - {d.relative_to(BASE_DIR)}")

    if args.output and len(decks) > 1:
        sys.exit("[ERROR] --output cannot be combined with multiple decks.")

    # --- preflight -------------------------------------------------------------------
    kinds = set()
    for d in decks:
        kinds.add(conv.detect_source(d))
    print("\n[preflight]")
    for line in preflight_deps(kinds):
        print(f"           {line}")

    # --- convert + verify ------------------------------------------------------------
    results = [process(d, args) for d in decks]

    n_adv = sum(len(r["advisories"]) for r in results)
    failed = [r for r in results if not r.get("ok")]
    strict_failed = failed or (args.strict and n_adv)
    ok = not strict_failed

    report = {
        "tool": "run_slides_to_tv.py",
        "workflow": "workflows/slides_to_tv.md",
        "python": sys.version.split()[0],
        "strict": args.strict,
        "ok": bool(ok),
        "decks": results,
        "not_verified": [
            "text readability (needs OCR)",
            "Premiere V3 import (GUI; see tools/place_slides.py)",
        ],
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    # --- summary ---------------------------------------------------------------------
    print("\n" + "=" * 68)
    for r in results:
        deck_ok = r.get("ok") and not (args.strict and r.get("advisories"))
        state = "OK  " if deck_ok else "FAIL"
        n = r.get("checks", {}).get("slides", 0)
        print(f"[{state}] {r['deck']} -> {r['output_dir']}  ({n} slide(s), "
              f"{len(r.get('advisories', []))} advisory)")
    print(f"[report] {REPORT_PATH}")

    if ok:
        print("\nNext (not automatable here): import onto V3 in Premiere, or run the "
              "place_slides stage:\n  python tools/place_slides.py   "
              "(see workflows/place_slides.md — needs 04_transcript.json + 04_slide_text.json)")
    else:
        if failed:
            print(f"\n[FAILED] {len(failed)} deck(s) did not pass verification.")
        else:
            print(f"\n[FAILED] --strict: {n_adv} advisory/advisories treated as failures.")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
