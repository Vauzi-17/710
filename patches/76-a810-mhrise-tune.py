#!/usr/bin/env python3
"""A810 tuning for MH Rise. Only the A810 is affected. Needs 51 and 63.

1. Scheduler: 63 off by default. A shader needs <= 24 registers to run 8 waves
   instead of 4, and 63 pushed 45 of 167 MH Rise pixel shaders over that.
2. Device entry: 51 replaces the upstream block and loses
   has_ray_intersection = False. Put it back; the A810 has no RT support.

Do not enlarge usable_gmem_size_gmem up to vpc_pos_buf_offset (the
TU_A810_FULL_GMEM of v5.0-a810 and v5.1): tiles then overlap the CCU
carveouts, and GMEM passes with LRZ hang the GPU. MH Rise lost the device with
v5.1, and a small depth pre-pass + colour test hangs every time with it on and
never with it off. The A810 stays on 36's sysmem default.

Knob: TU_IR3_SCHED_LOWER_LIVE (default false on the A810, true elsewhere)

Run from the Mesa source root. All edits are applied or none.
"""
import sys

NAME = "76-a810-mhrise-tune.py"
MARKER = "A810 default off: patch 76"

DEVICES = "src/freedreno/common/freedreno_devices.py"
SCHED = "src/freedreno/ir3/ir3_sched.c"

EDITS = [
    (DEVICES,
     '        [a7xx_base, a7xx_gen3, a8xx_base, a8xx_gen1, GPUProps(\n'
     '            # GMEM VPC buffer sizes (matches Vulkan blob A810 trace 48/24/20 KB):\n',
     '        [a7xx_base, a7xx_gen3, a8xx_base, a8xx_gen1, GPUProps(\n'
     '            # No RT support\n'
     '            has_ray_intersection = False,\n'
     '            # GMEM VPC buffer sizes (matches Vulkan blob A810 trace 48/24/20 KB):\n'),
    (SCHED,
     '         prefer_lower_live = debug_get_bool_option("TU_IR3_SCHED_LOWER_LIVE", true);\n',
     '         prefer_lower_live = debug_get_bool_option(\n'
     '            "TU_IR3_SCHED_LOWER_LIVE",\n'
     '            /* A810 default off: patch 76 */\n'
     '            (ctx->compiler->dev_id->chip_id & UINT64_C(0xffffff00)) !=\n'
     '               UINT64_C(0x44010000));\n'),
]


def main():
    files = {}
    for path, _, _ in EDITS:
        if path not in files:
            try:
                files[path] = open(path, encoding="utf-8").read()
            except OSError as e:
                print(f"{NAME}: WARNING cannot read {path}: {e}; skipped")
                return 0
    if any(MARKER in s for s in files.values()):
        print(f"{NAME}: already applied")
        return 0
    for path, old, new in EDITS:
        found = files[path].count(old)
        if found != 1:
            print(f"{NAME}: WARNING anchor matched {found}x (want 1) in {path}: "
                  f"{old.strip().splitlines()[0]!r}; patch skipped")
            return 0
        files[path] = files[path].replace(old, new)
    for path, s in files.items():
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(s)
    print(f"{NAME}: applied (A810: upstream scheduling, no ray tracing)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
