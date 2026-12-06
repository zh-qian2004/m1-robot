#!/usr/bin/env python3
"""Build the audited vision plugin with Follow driven by fresh snapshots.

The Follow timer already checks its enabled strategy, snapshot age and sequence.
Skip the legacy image flag check, which requires the AudioTrack timer to resend
the same enable command after each output. Leave control and stop handling intact.
"""

import argparse
import hashlib
from pathlib import Path


ORIGINAL_SHA256 = "07b66e63064e0278b0630294139f79f085c101a8baf6adb7116d86dff9bdfd28"
FLAG_CHECK_OFFSET = 0x37BF74
FLAG_CHECK = bytes.fromhex("610240b9")  # ldr w1, [x19]
SKIP_FLAG_CHECK = bytes.fromhex("04000014")  # b 0x37BF84


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("Unsupported vendor libvision_server_plugin.so build")
    end = FLAG_CHECK_OFFSET + len(FLAG_CHECK)
    if data[FLAG_CHECK_OFFSET:end] != FLAG_CHECK:
        raise ValueError("Unexpected Follow flag check instruction")
    data[FLAG_CHECK_OFFSET:end] = SKIP_FLAG_CHECK
    with target.open("xb") as output:
        output.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(patch(args.source, args.target))
