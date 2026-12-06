#!/usr/bin/env python3
"""Compare the previous FullPlan follow point in the current vehicle frame.

The original chooser compares a saved base-frame bearing to each current
candidate. Preserve its scoring and obstacle checks by saving the chosen point
in odometry coordinates and projecting it back once before the next search.
The vendor's existing NaN marker resets the history and skips the smoothing
term when the odometry transform is unavailable.
"""

import argparse
import hashlib
import struct
from pathlib import Path


INPUT_SHA256 = "fada4dee95c7784ad48076a1407df69bcb6c43fb173a22606fc486b166d0652a"
CODE_START = 0x5482E0
LAST_POINT = 0x56D560
PROJECT = CODE_START
PROJECT_RESULT = PROJECT + 40
STORE_BEARING = PROJECT_RESULT + 16
INVALIDATE_BEARING = STORE_BEARING + 12
INIT_SEARCH = INVALIDATE_BEARING + 16
SAVE_POINT = INIT_SEARCH + 16
SAVE_RESULT = SAVE_POINT + 36


def branch(address, target, *, link=False):
    opcode = 0x94000000 if link else 0x14000000
    return opcode | (((target - address) >> 2) & 0x03FFFFFF)


def conditional_branch(address, target, opcode):
    return opcode | ((((target - address) >> 2) & 0x7FFFF) << 5)


def adrp(address, target, register):
    pages = (target >> 12) - (address >> 12)
    return 0x90000000 | ((pages & 3) << 29) | (((pages >> 2) & 0x7FFFF) << 5) | register


def instructions(*words):
    return struct.pack(f"<{len(words)}I", *words)


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != INPUT_SHA256:
        raise ValueError("Expected the audited FullPlan build with the head-feedback fix")

    code = instructions(
        # Project the last odometry point only when the existing history marker
        # is valid. The native transform enforces the odometry freshness limit.
        0xF9402FE0,                             # ldr x0, [sp, #0x58] (data source)
        0xFD41C000,                             # ldr d0, [x0, #0x380]
        0x1E602000,                             # fcmp d0, d0
        conditional_branch(PROJECT + 12, INIT_SEARCH, 0x54000006),  # b.vs
        adrp(PROJECT + 16, LAST_POINT, 9),
        0x91158129,                             # add x9, x9, #0x560
        0x6D400520,                             # ldp d0, d1, [x9]
        0x9102A3E1,                             # add x1, sp, #0xa8 (output x)
        0x9102C3E2,                             # add x2, sp, #0xb0 (output y)
        branch(PROJECT + 36, 0x10B58C),
        conditional_branch(PROJECT_RESULT, INVALIDATE_BEARING, 0x34000000),  # cbz w0
        0xFD405BE0,                             # ldr d0, [sp, #0xb0] (y)
        0xFD4057E1,                             # ldr d1, [sp, #0xa8] (x)
        branch(PROJECT_RESULT + 12, 0x10B594),
        0xF9402FE0,                             # ldr x0, [sp, #0x58]
        0xFD01C000,                             # str d0, [x0, #0x380]
        branch(STORE_BEARING + 8, INIT_SEARCH),
        0xF9402FE0,                             # ldr x0, [sp, #0x58]
        0xD2EFFF0A,                             # mov x10, #0x7ff8000000000000
        0xF901C00A,                             # str x10, [x0, #0x380]
        branch(INVALIDATE_BEARING + 12, INIT_SEARCH),
        # Restore the vendor's candidate accumulators before resuming its loop.
        0xA90BFFFF,                             # stp xzr, xzr, [sp, #0xb8]
        0xA90CFFFF,                             # stp xzr, xzr, [sp, #0xc8]
        0xA90DFFFF,                             # stp xzr, xzr, [sp, #0xd8]
        branch(INIT_SEARCH + 12, 0x10B5A0),
        # Save the selected x/y in odometry coordinates after all safety checks.
        0xF94023E9,                             # ldr x9, [sp, #0x40] (chosen x)
        0xFD400120,                             # ldr d0, [x9]
        0xF9401FE9,                             # ldr x9, [sp, #0x38] (chosen y)
        0xFD400121,                             # ldr d1, [x9]
        0xF9402FE0,                             # ldr x0, [sp, #0x58]
        adrp(SAVE_POINT + 20, LAST_POINT, 1),
        0x91158021,                             # add x1, x1, #0x560
        0x91002022,                             # add x2, x1, #8
        branch(SAVE_POINT + 32, 0x10BA4C),
        0xF9402FE9,                             # ldr x9, [sp, #0x58]
        0xD2EFFF0A,                             # mov x10, #0x7ff8000000000000
        conditional_branch(SAVE_RESULT + 8, SAVE_RESULT + 16, 0x34000000),  # cbz w0
        0xAA1F03EA,                             # mov x10, xzr (finite marker)
        0xF901C12A,                             # str x10, [x9, #0x380]
        branch(SAVE_RESULT + 20, 0x10BA64),
    )

    # Calls stay in the original planner function's stack frame. The two new
    # point coordinates live in the existing writable zero-filled page.
    hooks = (
        (0x10B588, "ff5f00f9ff6300f9ff6700f9ff6b00f9ff6f00f9ff7300f9", instructions(
            branch(0x10B588, PROJECT),
            branch(0x10B58C, 0x111CF8, link=True),
            branch(0x10B590, PROJECT_RESULT),
            branch(0x10B594, 0x470F0, link=True),
            branch(0x10B598, STORE_BEARING),
            0xD503201F,
        )),
        (0x10BA48, "e01f40f9000040fde02340f9010040fda6edfc97e02f40f900c001fd", instructions(
            branch(0x10BA48, SAVE_POINT),
            branch(0x10BA4C, 0x111B3C, link=True),
            branch(0x10BA50, SAVE_RESULT),
            *([0xD503201F] * 4),
        )),
    )
    for address, expected, replacement in hooks:
        end = address + len(replacement)
        if data[address:end] != bytes.fromhex(expected):
            raise ValueError(f"Unexpected instructions at {address:#x}")
        data[address:end] = replacement
    end = CODE_START + len(code)
    if any(data[CODE_START:end]):
        raise ValueError("The executable padding is occupied")
    data[CODE_START:end] = code
    struct.pack_into("<QQ", data, 0xD0, end, end)  # RX p_filesz, p_memsz
    struct.pack_into("<Q", data, 0x110, 0x148B0)  # RW p_memsz

    with target.open("xb") as output:
        output.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(patch(args.source, args.target))
