#!/usr/bin/env python3
"""Send the audited FullPlan FaceSeek profile to StopHold on PathFailed."""

import argparse
import hashlib
import struct
from pathlib import Path


INPUT_SHA256 = "778ef489bdeb27ca4963e02320bae23172775aa3acb327a4caf17a7c0e71ca12"
PATH_FAILED = 0xFA734
MAKE_OPTIONAL_EVENT = 0xFC7A0
RETURN_OPTIONAL_EVENT = 0xFA8A4
CODE_START = 0x548380
ORIGINAL_PATH_FAILED = CODE_START + 13 * 4


def branch(address, target, *, link=False):
    opcode = 0x94000000 if link else 0x14000000
    return opcode | (((target - address) >> 2) & 0x03FFFFFF)


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != INPUT_SHA256:
        raise ValueError("Expected the audited FullPlan build with the waypoint-frame fix")

    instructions = (
        0xF94017E0,  # ldr x0, [sp, #0x28]  (WheeledTrackMode this)
        0x39410001,  # ldrb w1, [x0, #0x40] (profile)
        0x7100043F,  # cmp w1, #1            (FaceSeek)
        0x54000141,  # b.ne ORIGINAL_PATH_FAILED
        0x52800021,  # mov w1, #1
        0x3902C001,  # strb w1, [x0, #0xb0] (native terminal failure latch)
        0x3902C401,  # strb w1, [x0, #0xb1] (suppress repeated PathFailed)
        0x528001A0,  # mov w0, #13          (EscapeFailed event)
        0xB90073E0,  # str w0, [sp, #0x70]
        0x9101C3E1,  # add x1, sp, #0x70
        0x910183E0,  # add x0, sp, #0x60
        branch(CODE_START + 11 * 4, MAKE_OPTIONAL_EVENT, link=True),
        branch(CODE_START + 12 * 4, RETURN_OPTIONAL_EVENT),
        0xB90073FF,  # str wzr, [sp, #0x70]  (displaced instruction)
        branch(ORIGINAL_PATH_FAILED + 4, PATH_FAILED + 4),
    )
    # The native dispatcher already routes EscapeFailed from FollowAvoid and
    # LostSearch to StopHold and emits the terminal FaceSeek failure feedback.
    code = struct.pack(f"<{len(instructions)}I", *instructions)
    end = CODE_START + len(code)
    if any(data[CODE_START:end]):
        raise ValueError("The executable padding is occupied")
    data[CODE_START:end] = code
    struct.pack_into("<I", data, PATH_FAILED, branch(PATH_FAILED, CODE_START))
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
