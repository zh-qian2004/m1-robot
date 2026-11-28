#!/usr/bin/env python3
"""Audit vendor-internal to camera-notify sequence anchors without inference.

Pass log files in chronological order, or ``-`` to read concatenated matching
lines from stdin.  The report deliberately never authorizes non-anchor capture
binding; it quantifies resets, offset changes and adjacent-gap mismatches.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


SCHEMA = "m1-vision-sequence-mapping-audit/v1"
ANCHOR = re.compile(
    r"\[(?P<timestamp>\d{4}-\d\d-\d\d [^]]+)\].*NV12\(shm\) #"
    r"(?P<internal>\d+) notify_seq=(?P<camera>\d+)"
)


def parse(lines):
    anchors = []
    for line in lines:
        match = ANCHOR.search(line)
        if match:
            internal, camera = int(match["internal"]), int(match["camera"])
            anchors.append({"timestamp": match["timestamp"], "internal": internal,
                            "camera": camera, "offset": camera-internal})
    return anchors


def _epoch_report(index, anchors):
    offsets = sorted({item["offset"] for item in anchors})
    mismatch_indices = []
    for position in range(1, len(anchors)):
        internal_gap = anchors[position]["internal"]-anchors[position-1]["internal"]
        camera_gap = anchors[position]["camera"]-anchors[position-1]["camera"]
        if internal_gap <= 0 or internal_gap != camera_gap:
            mismatch_indices.append(position)
    tail = 1 if anchors else 0
    for position in range(len(anchors)-1, 0, -1):
        current, previous = anchors[position], anchors[position-1]
        if (current["offset"] != anchors[-1]["offset"]
                or current["internal"]-previous["internal"] <= 0
                or current["internal"]-previous["internal"] != current["camera"]-previous["camera"]):
            break
        tail += 1
    return {
        "epoch": index,
        "anchor_count": len(anchors),
        "first_timestamp": anchors[0]["timestamp"],
        "last_timestamp": anchors[-1]["timestamp"],
        "internal_first": anchors[0]["internal"],
        "internal_last": anchors[-1]["internal"],
        "offset_min": min(offsets),
        "offset_max": max(offsets),
        "unique_offset_count": len(offsets),
        "offsets": offsets if len(offsets) <= 20 else None,
        "adjacent_gap_mismatch_count": len(mismatch_indices),
        "stable_tail_offset": anchors[-1]["offset"],
        "stable_tail_anchor_count": tail,
        "constant_offset_for_entire_epoch": len(offsets) == 1 and not mismatch_indices,
    }


def audit(anchors):
    epochs, current, previous_internal = [], [], None
    for anchor in anchors:
        if previous_internal is not None and anchor["internal"] <= previous_internal:
            if current:
                epochs.append(current)
            current = []
        current.append(anchor)
        previous_internal = anchor["internal"]
    if current:
        epochs.append(current)
    reports = [_epoch_report(index+1, epoch) for index, epoch in enumerate(epochs)]
    global_offsets = sorted({item["offset"] for item in anchors})
    return {
        "schema": SCHEMA,
        "anchor_count": len(anchors),
        "epoch_count": len(reports),
        "epochs": reports,
        "global_offset_min": min(global_offsets) if global_offsets else None,
        "global_offset_max": max(global_offsets) if global_offsets else None,
        "global_unique_offset_count": len(global_offsets),
        "global_offsets": global_offsets if len(global_offsets) <= 20 else None,
        "non_anchor_extrapolation_authorized": False,
        "reason": ("no_anchors" if not anchors else
                   "sequence_mapping_is_epoch_local_and_non_anchor_continuity_is_not_independently_proven"),
    }


def _lines(paths):
    for raw in paths:
        if raw == "-":
            yield from sys.stdin
        else:
            with Path(raw).open("r", encoding="utf-8", errors="replace") as stream:
                yield from stream


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", help="chronological img_sub logs, or - for stdin")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    result = audit(parse(_lines(args.logs)))
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0 if result["anchor_count"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

