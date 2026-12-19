#!/usr/bin/env python3
"""Remove the two measured chassis returns in the audited FullPlan iToF input."""

import argparse
import hashlib
import struct
from pathlib import Path


INPUT_SHA256 = "fa1fc27cc07dfdc02300e7053dc60b4b80fabf0279bf9c23f960bc974896487c"
READ_FRAME = 0x5483C0
CHECK_POINT = 0x548400
FILTER_DATA = 0x548480


def branch(address, target):
    return 0x14000000 | (((target - address) >> 2) & 0x03FFFFFF)


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != INPUT_SHA256:
        raise ValueError("Expected the audited FullPlan build with the PathFailed stop fix")

    # After ROS-to-PCL conversion and iterator setup, check the incoming ROS
    # Header frame_id once. x21 is saved by the native callback and is unused
    # until after this loop. The displaced branch resumes at its loop test.
    frame_code = (
        0x2A1F03F5,  # mov w21, wzr
        0xF94023E1,  # ldr x1, [sp, #0x40] (address of ROS shared pointer)
        0xF9400021,  # ldr x1, [x1]       (PointCloud2)
        0xF9400822,  # ldr x2, [x1, #0x10] (Header.frame_id size)
        0xF100245F,  # cmp x2, #9
        0x54000121,  # b.ne 0x5483f8
        0xF9400421,  # ldr x1, [x1, #8]   (Header.frame_id bytes)
        0xF9400022,  # ldr x2, [x1]
        0x58000503,  # ldr x3, 0x548480  ("base_lin")
        0xEB03005F,  # cmp x2, x3
        0x54000081,  # b.ne 0x5483f8
        0x39402022,  # ldrb w2, [x1, #8]
        0x7101AC5F,  # cmp w2, #'k'
        0x1A9F17F5,  # cset w21, eq
        branch(READ_FRAME + 14 * 4, 0x1111C8),
    )
    # This hook runs after the original range and height checks, immediately
    # before copying a point into the cloud that enters temporal fusion.
    point_code = (
        0x34000335,  # cbz w21, 0x548464 (keep)
        0xF9403BE0,  # ldr x0, [sp, #0x70] (PointXYZI)
        0xBD400000,  # ldr s0, [x0]        (x)
        0x1C0003E1,  # ldr s1, 0x548488   (minimum x)
        0x1E212000,  # fcmp s0, s1
        0x54000283,  # b.lo keep
        0x1C0003A1,  # ldr s1, 0x54848c   (maximum x)
        0x1E212000,  # fcmp s0, s1
        0x54000228,  # b.hi keep
        0xBD400400,  # ldr s0, [x0, #4]    (y)
        0x1E20C000,  # fabs s0, s0
        0x1C000321,  # ldr s1, 0x548490   (minimum |y|)
        0x1E212000,  # fcmp s0, s1
        0x54000183,  # b.lo keep
        0x1C0002E1,  # ldr s1, 0x548494   (maximum |y|)
        0x1E212000,  # fcmp s0, s1
        0x54000128,  # b.hi keep
        0xBD400800,  # ldr s0, [x0, #8]    (z)
        0x1C000281,  # ldr s1, 0x548498   (minimum z)
        0x1E212000,  # fcmp s0, s1
        0x540000A3,  # b.lo keep
        0x1C000241,  # ldr s1, 0x54849c   (maximum z)
        0x1E212000,  # fcmp s0, s1
        0x54000048,  # b.hi keep
        branch(CHECK_POINT + 24 * 4, 0x1111C0),  # skip only this point
        0x910283E0,  # add x0, sp, #0xa0   (displaced instruction)
        branch(CHECK_POINT + 26 * 4, 0x111168),
    )
    literals = struct.pack("<8s6f", b"base_lin", .055, .095, .020, .065, .120, .180)
    end = FILTER_DATA + len(literals)
    if any(data[READ_FRAME:end]):
        raise ValueError("The executable padding is occupied")
    for address, code in ((READ_FRAME, frame_code), (CHECK_POINT, point_code)):
        struct.pack_into(f"<{len(code)}I", data, address, *code)
    data[FILTER_DATA:end] = literals
    for address, expected, entry in (
        (0x1110E4, 0x14000039, READ_FRAME),
        (0x111164, 0x910283E0, CHECK_POINT),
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
