#!/usr/bin/env python3
"""Require a valid yaw sample before the installed FullPlan produces a target.

Input is the audited build with external head ownership. A FullPlan start
clears a dedicated flag. The hardware callback sets it after storing a valid
yaw in SharedHub. The polar callback checks it before marking a target usable.
The existing target-loss path and HeadOnly handling are retained.
"""

import argparse
import hashlib
import struct
from pathlib import Path


INPUT_SHA256 = "e607a3c71041d2b7b1d1470d8f7340c0b02bee83488f0938ee2fa0d6b864a74e"
CODE_START = 0x548278
HEAD_READY = 0x56D550
RESET_HEAD = CODE_START
CHECK_HEAD_RANGE = RESET_HEAD + 0x10
MARK_HEAD_READY = CHECK_HEAD_RANGE + 0x10
CHECK_POLAR_HEAD = MARK_HEAD_READY + 0x18


def branch(address, target, *, link=False):
    opcode = 0x94000000 if link else 0x14000000
    return opcode | (((target - address) >> 2) & 0x03FFFFFF)


def adrp(address, target, register):
    pages = (target >> 12) - (address >> 12)
    return 0x90000000 | ((pages & 3) << 29) | (((pages >> 2) & 0x7FFFF) << 5) | register


def instructions(*words):
    return struct.pack(f"<{len(words)}I", *words)


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != INPUT_SHA256:
        raise ValueError("Expected the audited FullPlan build with external head ownership")

    # The flag is in a new zero-initialized byte at the end of the writable
    # segment. Release/acquire publication follows the SharedHub yaw store.
    code = instructions(
        adrp(RESET_HEAD, HEAD_READY, 9),         # adrp x9, HEAD_READY
        0x91154129,                             # add x9, x9, #0x550
        0x089FFD3F,                             # stlrb wzr, [x9]
        0xD65F03C0,                             # ret
        # The original fabs(yaw) <= 50 condition still holds here. Keep its
        # result in the head callback's unused stack slot across the hub call.
        0x1A9F87E9,                             # cset w9, ls
        0xB9001BE9,                             # str w9, [sp, #0x18]
        adrp(CHECK_HEAD_RANGE + 8, 0x56D000, 0), # original adrp x0
        branch(CHECK_HEAD_RANGE + 12, 0x108438),
        # After the original hub call, mark only a real, in-range yaw as ready.
        0xB9401BE9,                             # ldr w9, [sp, #0x18]
        0x34000089,                             # cbz w9, resume
        adrp(MARK_HEAD_READY + 8, HEAD_READY, 10),
        0x9115414A,                             # add x10, x10, #0x550
        0x089FFD49,                             # stlrb w9, [x10]
        branch(MARK_HEAD_READY + 20, 0x108474),
        # Positive-distance polar frames enter here before setPolarDetected.
        0xF94017E9,                             # ldr x9, [sp, #0x28]
        0x39454529,                             # ldrb w9, [x9, #0x151]
        0x7100053F,                             # cmp w9, #1 (HeadOnly, FullPlan is 2)
        0x540000C0,                             # b.eq use_target
        adrp(CHECK_POLAR_HEAD + 16, HEAD_READY, 10),
        0x9115414A,                             # add x10, x10, #0x550
        0x08DFFD49,                             # ldarb w9, [x10]
        0x35000049,                             # cbnz w9, use_target
        branch(CHECK_POLAR_HEAD + 32, 0x10CEB4),  # existing cleanup and return
        0x52800021,                             # original mov w1, #1
        branch(CHECK_POLAR_HEAD + 40, 0x10CFC4),
    )
    end = CODE_START + len(code)
    if any(data[CODE_START:end]):
        raise ValueError("The executable padding is occupied")
    data[CODE_START:end] = code

    # ELF64 program headers, audited by the input hash. Extend only into the
    # adjacent executable padding and the existing writable zero page.
    struct.pack_into("<QQ", data, 0xD0, end, end)   # RX p_filesz, p_memsz
    struct.pack_into("<Q", data, 0x110, 0x14891)    # RW p_memsz

    hooks = (
        (0x53A34, "1f2003d5", RESET_HEAD, True),
        (0x108434, "202300b0", CHECK_HEAD_RANGE, False),
        (0x10846C, "02000014", MARK_HEAD_READY, False),
        (0x10CFC0, "21008052", CHECK_POLAR_HEAD, False),
    )
    for address, expected, destination, link in hooks:
        if data[address:address + 4] != bytes.fromhex(expected):
            raise ValueError(f"Unexpected instruction at {address:#x}")
        data[address:address + 4] = instructions(branch(address, destination, link=link))

    with target.open("xb") as output:
        output.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(patch(args.source, args.target))
