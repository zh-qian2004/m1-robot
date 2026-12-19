#!/usr/bin/env python3
"""Use the remaining person distance for the final FullPlan FaceSeek segment."""

import argparse
import hashlib
import struct
from pathlib import Path


INPUT_SHA256 = "60ec803d2615ece913a2036c4afb3a5878e9c17184eaea424eae4e17b42aee50"
SET_PHASE = 0x548520
SHORT_GOAL = 0x548560
MARK_PATH = 0x548610
FOLLOW_GATE = 0x548640
SHORT_SPEED = 0x548670
STOP_DISTANCE = 0x5486A0
LIMITS = 0x548700
FINAL_SAMPLE = 0x548740
FOOTPRINT_CLEARANCE = 0x5487C0
SHORT_SEGMENT_M = .15
SHORT_SPEED_MPS = .06

# One byte at 0x56d570, after the earlier patch's odometry coordinates. The
# native wheel tick owns all the goal, planning and follower calls on this
# path. The tick reinitializes this byte before running the state action.
# 0 = normal; 1 = eligible FaceSeek FollowAvoid tick; 2 = short goal selected;
# 4 = endpoint added; 3 = the native planner published the short path.


def branch(address, target, *, link=False):
    opcode = 0x94000000 if link else 0x14000000
    return opcode | (((target - address) >> 2) & 0x03FFFFFF)


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != INPUT_SHA256:
        raise ValueError("Expected the audited FullPlan build with distance arrival")

    routines = (
        # Start a new scoped tick after native safety events were dispatched.
        (SET_PHASE, (
            0xB0000129,  # adrp x9, #0x56d000
            0x2A1F03EA,  # mov w10, wzr
            0x7100083F,  # cmp w1, #2
            0x540000A1,  # b.ne #0x548540
            0xF94017EA,  # ldr x10, [sp, #0x28]
            0x3941014A,  # ldrb w10, [x10, #0x40]
            0x7100055F,  # cmp w10, #1
            0x1A9F17EA,  # cset w10, eq
            0x3915C12A,  # strb w10, [x9, #0x570]
            0xAA1303E0,  # mov x0, x19
            0x17EEB852,  # b #0xf6690
        )),
        # Use the person bearing and remaining distance as the native planner goal.
        (SHORT_GOAL, (
            0xF9401FE0,  # ldr x0, [sp, #0x38]
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x7100055F,  # cmp w10, #1
            0x54000381,  # b.ne #0x5485e0
            0x394C900A,  # ldrb w10, [x0, #0x324]
            0x3500034A,  # cbnz w10, #0x5485e0
            0x1E602008,  # fcmp d0, #0.0
            0x5400030D,  # b.le #0x5485e0
            0xFD418802,  # ldr d2, [x0, #0x310]
            0x1E602048,  # fcmp d2, #0.0
            0x540002AD,  # b.le #0x5485e0
            0xFD405403,  # ldr d3, [x0, #0xa8]
            0x1E633844,  # fsub d4, d2, d3
            0x5C000B45,  # ldr d5, #0x548700
            0x1E652080,  # fcmp d4, d5
            0x54000208,  # b.hi #0x5485e0
            0x2F00E405,  # movi d5, #0000000000000000
            0x1E654884,  # fmax d4, d4, d5
            0x1E600805,  # fmul d5, d0, d0
            0x1F411425,  # fmadd d5, d1, d1, d5
            0x1E61C0A5,  # fsqrt d5, d5
            0x1E6020A8,  # fcmp d5, #0.0
            0x5400012D,  # b.le #0x5485e0
            0x1E651884,  # fdiv d4, d4, d5
            0x1E640802,  # fmul d2, d0, d4
            0x1E640823,  # fmul d3, d1, d4
            0xFD000022,  # str d2, [x1]
            0xFD000043,  # str d3, [x2]
            0x5280004A,  # mov w10, #2
            0x3915C12A,  # strb w10, [x9, #0x570]
            0x17EF0FAB,  # b #0x10c488
            0x17EF0FA9,  # b #0x10c484
        )),
        # Mark the path after the vendor publishes it to its follower context.
        (MARK_PATH, (
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x7100095F,  # cmp w10, #2
            0x54000060,  # b.eq #0x548628
            0x7100115F,  # cmp w10, #4
            0x54000061,  # b.ne #0x548630
            0x5280006A,  # mov w10, #3
            0x3915C12A,  # strb w10, [x9, #0x570]
            0x910583E0,  # add x0, sp, #0x160
            0x17EDDA83,  # b #0xbf040
        )),
        # An unavailable short path must not reuse the preceding long path.
        (FOLLOW_GATE, (
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x7100095F,  # cmp w10, #2
            0x54000041,  # b.ne #0x548654
            0x17EE7360,  # b #0xe53d0
            0x17EE7405,  # b #0xe5668
        )),
        # Keep person-speed and obstacle braking. Cap the speed without also
        # slowing for the shortened path endpoint.
        (SHORT_SPEED, (
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x71000D5F,  # cmp w10, #3
            0x540000C1,  # b.ne #0x548694
            0xBD4053E0,  # ldr s0, [sp, #0x50]
            0x1C000421,  # ldr s1, #0x548708
            0x1E215800,  # fmin s0, s0, s1
            0xBD0053E0,  # str s0, [sp, #0x50]
            0x17EE5960,  # b #0xdec10
            0xBD4067E0,  # ldr s0, [sp, #0x64]
            0x17EE594C,  # b #0xdebc8
        )),
        # The short endpoint is already calculated from the person stop distance.
        (STOP_DISTANCE, (
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x71000D5F,  # cmp w10, #3
            0x54000061,  # b.ne #0x5486b8
            0x2F00E400,  # movi d0, #0000000000000000
            0x17EE5A79,  # b #0xdf098
            0xFD402400,  # ldr d0, [x0, #0x48]
            0x17EE5A77,  # b #0xdf098
        )),
        # Retain a clipped endpoint for distances shorter than one path sample.
        (FINAL_SAMPLE, (
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x7100095F,  # cmp w10, #2
            0x54000301,  # b.ne #0x5487ac
            0xBD404FE0,  # ldr s0, [sp, #0x4c]
            0x1E202008,  # fcmp s0, #0.0
            0x540002AD,  # b.le #0x5487ac
            0xF9401FE0,  # ldr x0, [sp, #0x38]
            0xFD408801,  # ldr d1, [x0, #0x110]
            0x1E22C000,  # fcvt d0, s0
            0x1E611800,  # fdiv d0, d0, d1
            0xBD40DBE1,  # ldr s1, [sp, #0xd8]
            0x1E22C021,  # fcvt d1, s1
            0x1E611800,  # fdiv d0, d0, d1
            0x1E624003,  # fcvt s3, d0
            0xBD40CFE0,  # ldr s0, [sp, #0xcc]
            0x1E230800,  # fmul s0, s0, s3
            0xBD00CFE0,  # str s0, [sp, #0xcc]
            0xBD40D3E0,  # ldr s0, [sp, #0xd0]
            0x1E230800,  # fmul s0, s0, s3
            0xBD00D3E0,  # str s0, [sp, #0xd0]
            0xBD40D7E0,  # ldr s0, [sp, #0xd4]
            0x1E230800,  # fmul s0, s0, s3
            0xBD00D7E0,  # str s0, [sp, #0xd4]
            0x5280008A,  # mov w10, #4
            0x3915C12A,  # strb w10, [x9, #0x570]
            0x17EDD9C3,  # b #0xbeeb4
            0xB98097E1,  # ldrsw x1, [sp, #0x94]
            0x17EDD9F8,  # b #0xbef90
        )),
        # Keep the full swept footprint in the goal crop. The native planner
        # has already calculated the vehicle's half-diagonal in this frame.
        (FOOTPRINT_CLEARANCE, (
            0xFD405400,  # ldr d0, [x0, #0xa8]
            0xB0000129,  # adrp x9, #0x56d000
            0x3955C12A,  # ldrb w10, [x9, #0x570]
            0x7100095F,  # cmp w10, #2
            0x54000081,  # b.ne 0x5487e0
            0xBD40B7E3,  # ldr s3, [sp, #0xb4]
            0x1E22C063,  # fcvt d3, s3
            0x1E634800,  # fmax d0, d0, d3
            branch(FOOTPRINT_CLEARANCE + 8 * 4, 0xBDDA4),
        )),
    )
    end = FOOTPRINT_CLEARANCE + len(routines[-1][1]) * 4
    if any(data[SET_PHASE:end]):
        raise ValueError("The executable padding is occupied")
    for address, instructions in routines:
        struct.pack_into(f"<{len(instructions)}I", data, address, *instructions)
    struct.pack_into("<df", data, LIMITS, SHORT_SEGMENT_M, SHORT_SPEED_MPS)
    for address, expected, entry, link in (
        (0xF668C, 0xAA1303E0, SET_PHASE, False),
        (0x10C480, 0xF9401FE0, SHORT_GOAL, False),
        (0xBF03C, 0x910583E0, MARK_PATH, False),
        (0xE5108, 0x94000158, FOLLOW_GATE, True),
        (0xDEBC4, 0xBD4067E0, SHORT_SPEED, False),
        (0xDF094, 0xFD402400, STOP_DISTANCE, False),
        (0xBEF8C, 0xB98097E1, FINAL_SAMPLE, False),
        (0xBDDA0, 0xFD405400, FOOTPRINT_CLEARANCE, False),
    ):
        if struct.unpack_from("<I", data, address)[0] != expected:
            raise ValueError(f"Unexpected instruction at {address:#x}")
        struct.pack_into("<I", data, address, branch(address, entry, link=link))
    # A sample exactly on the configured stop distance completes arrival even
    # when the native classifier still calls it TargetNormal (1).
    struct.pack_into("<II", data, 0x5484A4, 0x7200001F, 0x54000260)  # tst w0,#1; b.eq original
    struct.pack_into("<I", data, 0x5484E0, 0x540000A8)  # b.hi original (distance > limit)
    struct.pack_into("<QQ", data, 0xD0, end, end)  # RX p_filesz, p_memsz
    struct.pack_into("<Q", data, 0x110, 0x148B1)  # RW p_memsz, one phase byte

    with target.open("xb") as output:
        output.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(patch(args.source, args.target))
