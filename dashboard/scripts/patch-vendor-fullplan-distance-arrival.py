#!/usr/bin/env python3
"""Complete a wheel-based FullPlan FaceSeek session at its distance threshold."""

import argparse
import hashlib
import struct
from pathlib import Path


INPUT_SHA256 = "ea44bfadc442b4794b1296d7884ba8cd12b934936dd70ad44a0a8ce23121357c"
ARRIVAL_CHECK = 0x5484A0
ARRIVAL_DISPATCH = 0x548500


def branch(address, target):
    return 0x14000000 | (((target - address) >> 2) & 0x03FFFFFF)


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != INPUT_SHA256:
        raise ValueError("Expected the audited FullPlan build with the iToF self-return fix")

    # Run after the original safety checks and before the target-state edge
    # check. Reuse the TooClose classification and verify its distance
    # component, since the native pixel threshold can also yield TooClose.
    check = (
        0xB9005FE0,  # str w0, [sp, #0x5c] (displaced classification store)
        0x71000C1F,  # cmp w0, #3          (TooClose)
        0x54000261,  # b.ne original
        0xB94053E1,  # ldr w1, [sp, #0x50] (wheel state)
        0x7100083F,  # cmp w1, #2          (FollowAvoid)
        0x54000201,  # b.ne original
        0xF94017E0,  # ldr x0, [sp, #0x28] (WheeledTrackMode)
        0x39410001,  # ldrb w1, [x0, #0x40] (profile)
        0x7100043F,  # cmp w1, #1          (FaceSeek)
        0x54000181,  # b.ne original
        0xF9401001,  # ldr x1, [x0, #0x20] (PlannerDataSource)
        0xFD418820,  # ldr d0, [x1, #0x310] (person distance)
        0xFD405421,  # ldr d1, [x1, #0xa8]  (configured stop distance)
        0x1E602008,  # fcmp d0, #0.0
        0x540000ED,  # b.le original
        0x1E612000,  # fcmp d0, d1
        0x540000A2,  # b.hs original (out of range or unordered)
        0x52800021,  # mov w1, #1
        0x39018401,  # strb w1, [x0, #0x61] (native CloudReached latch)
        0x52800220,  # mov w0, #17         (CloudReached, native success)
        branch(ARRIVAL_CHECK + 20 * 4, 0xFB3D0),  # native TooClose log and event construction
        branch(ARRIVAL_CHECK + 21 * 4, 0xFB078),  # original target-state check
    )

    # FollowAvoid's existing terminal transition enters StopHold and issues
    # zero velocity. The tick's native CloudReached handler sends feedback 11.
    dispatch = (
        0x7100441F,  # cmp w0, #17
        0x54000041,  # b.ne original
        branch(ARRIVAL_DISPATCH + 8, 0xDFE28),  # transition to StopHold
        0x7100341F,  # cmp w0, #13 (displaced instruction)
        branch(ARRIVAL_DISPATCH + 16, 0xDFDA8),
    )
    end = ARRIVAL_DISPATCH + len(dispatch) * 4
    if any(data[ARRIVAL_CHECK:end]):
        raise ValueError("The executable padding is occupied")
    for address, code in ((ARRIVAL_CHECK, check), (ARRIVAL_DISPATCH, dispatch)):
        struct.pack_into(f"<{len(code)}I", data, address, *code)
    for address, expected, entry in (
        (0xFB074, 0xB9005FE0, ARRIVAL_CHECK),
        (0xDFDA4, 0x7100341F, ARRIVAL_DISPATCH),
    ):
        if struct.unpack_from("<I", data, address)[0] != expected:
            raise ValueError(f"Unexpected instruction at {address:#x}")
        struct.pack_into("<I", data, address, branch(address, entry))
    struct.pack_into("<QQ", data, 0xD0, end, end)  # RX p_filesz, p_memsz

    with target.open("xb") as output:
        output.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(patch(args.source, args.target))
