#!/usr/bin/env python3
"""
Pins the remove_silence -> switch_angles seam: the *.cuts.json splice sidecar.

The sidecar records, in OUTPUT (post-ripple) coordinates, where each silence was
removed. This test proves the cumulative-offset formula matches what ripple_cut
actually does — every recorded splice frame must land on a real clipitem boundary
after the ripple — plus removed_frames and the mute-mode no-op.

Run:  python tools/test_remove_silence_sidecar.py   (exits non-zero on mismatch)
"""

import sys
import json
import tempfile
from pathlib import Path
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).parent))
from timeline import ripple_cut
from remove_silence import write_cuts_sidecar

TICKS = 10_160_640_000
TL = 10000


def _clip(cid, start, end):
    it = ET.Element("clipitem", {"id": f"clipitem-{cid}"})
    ET.SubElement(it, "enabled").text = "TRUE"
    ET.SubElement(it, "duration").text = str(end - start)
    ET.SubElement(it, "start").text = str(start)
    ET.SubElement(it, "end").text = str(end)
    ET.SubElement(it, "in").text = str(start)
    ET.SubElement(it, "out").text = str(end)
    ET.SubElement(it, "pproTicksIn").text = str(start * TICKS)
    ET.SubElement(it, "pproTicksOut").text = str(end * TICKS)
    return it


def _seq():
    """Two full-length video tracks + one audio track, one clip each."""
    xmeml = ET.Element("xmeml", {"version": "4"})
    seq = ET.SubElement(xmeml, "sequence", {"id": "sequence-1"})
    ET.SubElement(seq, "duration").text = str(TL)
    media = ET.SubElement(seq, "media")
    video = ET.SubElement(media, "video")
    ET.SubElement(video, "track").append(_clip(1, 0, TL))
    ET.SubElement(video, "track").append(_clip(2, 0, TL))
    audio = ET.SubElement(media, "audio")
    ET.SubElement(audio, "track").append(_clip(3, 0, TL))
    return seq


def main():
    failures = []

    def check(name, ok):
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            failures.append(name)

    cuts = [(1000, 1200), (3000, 3500), (6000, 6100)]   # ascending, disjoint
    tmp = Path(tempfile.mkdtemp())

    path, n = write_cuts_sidecar(cuts, "cut", "src.xml", tmp / "03_silence.xml")
    data = json.loads(path.read_text(encoding="utf-8"))

    check("sidecar path is <stem>.cuts.json", path.name == "03_silence.cuts.json")
    check("one splice per cut", n == len(cuts) == len(data["splices"]))
    check("timeline_fps recorded", data["timeline_fps"] == 25)
    check("removed_frames == cut lengths",
          [s["removed_frames"] for s in data["splices"]] == [200, 500, 100])
    check("splice frames use cumulative offset (start - removed_before)",
          [s["timeline_frame"] for s in data["splices"]] == [1000, 2800, 5300])

    # The real invariant: those splice frames are exactly the boundaries ripple
    # leaves behind. Build a sequence, ripple the same cuts, collect boundaries.
    seq = _seq()
    ripple_cut(seq, cuts)
    boundaries = set()
    for tr in seq.find("media/video").findall("track"):
        for it in tr.findall("clipitem"):
            boundaries.add(int(it.find("start").text))
            boundaries.add(int(it.find("end").text))
    check("every splice frame is a real post-ripple clipitem boundary",
          all(s["timeline_frame"] in boundaries for s in data["splices"]))

    # mute mode preserves length (no jump) -> empty splice list
    path_m, n_m = write_cuts_sidecar(cuts, "mute", "src.xml", tmp / "03_mute.xml")
    check("mute mode => empty splice list",
          n_m == 0 and json.loads(path_m.read_text(encoding="utf-8"))["splices"] == [])

    if failures:
        print(f"\n{len(failures)} test(s) FAILED.")
        sys.exit(1)
    print("\nAll remove_silence sidecar invariants hold.")


if __name__ == "__main__":
    main()
