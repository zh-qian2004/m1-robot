#!/usr/bin/env python3
"""Use the installed MCU driver's existing receipt-clock fallback.

Evidence and rollback: artifacts/approach-20261203-no-motion/report.md.
Only the audited build is supported. This produces a new file; installation
and hardware process restart are separate, explicit deployment operations.
"""
import argparse
import hashlib
from pathlib import Path

ORIGINAL_SHA256 = "b9b51028d9dd133fb816d7e793ccd126d5b070fc706a7698489cd4797cbfffe4"
OFFSET = 0x1C4C64
ORIGINAL = bytes.fromhex("010400b5")  # cbnz x1, gpio-clock path
REPLACEMENT = bytes.fromhex("1f2003d5")  # nop: fall through to receipt-clock path
REUSE_OFFSET = 0x1C4C40
REUSE_ORIGINAL = bytes.fromhex("e0050054")  # b.eq: reuse prior sensor-clock offset

def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("Unsupported vendor MCU library; do not patch a different firmware")
    if data[OFFSET:OFFSET+4] != ORIGINAL:
        raise ValueError("Audited instruction does not match")
    if data[REUSE_OFFSET:REUSE_OFFSET+4] != REUSE_ORIGINAL:
        raise ValueError("Audited clock-cache instruction does not match")
    data[OFFSET:OFFSET+4] = REPLACEMENT
    # Recompute on every received sample. Reusing the offset until the next
    # GPIO pulse can still carry a bad MCU time jump into future headers.
    data[REUSE_OFFSET:REUSE_OFFSET+4] = REPLACEMENT
    with target.open("xb") as output:
        output.write(data)
    print(hashlib.sha256(data).hexdigest())

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    patch(args.source, args.target)
