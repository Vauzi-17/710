#!/usr/bin/env python3
"""ir3: fold integer expressions whose bits are known at compile time.

Shaders translated from another GPU's binaries (Switch games through a
recompiler, such as MH Rise) address constant buffers by byte offset:
(index << 6) + 0xc808. The offset is split into a vec4 index (>> 4) and a
component ((>> 2) & 3). The component depends on the constant only, but NIR
does not see that, so every scalar read becomes a dynamic vector extract:
compares and selects on a whole vec4 of which one component is used.

This adds a small NIR pass to ir3's optimisation loop that tracks known bits
through shl/shr/and/or/xor/add/sub/mul/not/bcsel and replaces an integer
expression by a constant when all its bits are known. Constant folding then
removes the selects and the loads shrink to the components that are used.

MH Rise on the A810, all 167 pixel shaders of a capture: instructions -14%,
code size -22%, registers used -36% (median 48 -> 24), shaders limited to
4 waves 94 -> 3. Rendered output identical with the pass on and off.

Knob: TU_IR3_KNOWN_BITS (default true)

Run from the Mesa source root. All edits are applied or none.
"""
import os
import sys

NAME = "77-ir3-known-bits.py"
MARKER = "ir3_nir_opt_known_bits"

NEW_FILE = "src/freedreno/ir3/ir3_nir_opt_known_bits.c"
MESON = "src/freedreno/ir3/meson.build"
HEADER = "src/freedreno/ir3/ir3_nir.h"
NIR = "src/freedreno/ir3/ir3_nir.c"

EDITS = [
    (MESON,
     "  'ir3_nir_lower_64b.c',\n",
     "  'ir3_nir_lower_64b.c',\n"
     "  'ir3_nir_opt_known_bits.c',\n"),
    (HEADER,
     'bool ir3_nir_opt_triops_bitwise(nir_shader *nir);\n',
     'bool ir3_nir_opt_triops_bitwise(nir_shader *nir);\n'
     'bool ir3_nir_opt_known_bits(nir_shader *nir);\n'),
    (NIR,
     '      progress |= OPT(s, nir_opt_constant_folding);\n'
     '      progress |= OPT(s, nir_opt_uub, &options->opt_uub_options);\n',
     '      progress |= OPT(s, ir3_nir_opt_known_bits);\n'
     '      progress |= OPT(s, nir_opt_constant_folding);\n'
     '      progress |= OPT(s, nir_opt_uub, &options->opt_uub_options);\n'),
]

SOURCE = r'''/*
 * Known-bits folding for ir3 (patch 77-ir3-known-bits.py)
 * SPDX-License-Identifier: MIT
 */

#include "ir3_nir.h"
#include "compiler/nir/nir_builder.h"

/* Fold 32-bit integer expressions whose value is fully determined by bits
 * that are known at compile time, even though an operand is not constant.
 *
 * Shaders translated from another GPU's binaries address their constant
 * buffers by byte offset: (index << 6) + 0xc808 and the like. The offset is
 * then split into a vec4 index (>> 4) and a component ((>> 2) & 3). The
 * component only depends on the constant, but NIR has nothing that sees it,
 * so each scalar read becomes a dynamic vector extract: three compares and
 * three selects on a vec4 of which one component is needed. With the
 * component folded to a constant, the usual constant folding removes the
 * rest and the load shrinks to the component that is used.
 */

struct known_bits {
   uint32_t zero; /* bits known to be 0 */
   uint32_t one;  /* bits known to be 1 */
};

#define KB_MAX_DEPTH 6

static inline uint32_t
kb_low_mask(unsigned n)
{
   return n >= 32 ? ~0u : ((1u << n) - 1);
}

/* Number of low bits that are known in both operands. */
static inline unsigned
kb_common_low(struct known_bits a, struct known_bits b)
{
   uint32_t known = (a.zero | a.one) & (b.zero | b.one);
   return known == ~0u ? 32 : (unsigned)ffs(~known) - 1;
}

static struct known_bits
kb_get(nir_scalar s, unsigned depth)
{
   struct known_bits r = { 0, 0 };

   s = nir_scalar_chase_movs(s);

   if (s.def->bit_size != 32)
      return r;

   if (nir_scalar_is_const(s)) {
      r.one = (uint32_t)nir_scalar_as_uint(s);
      r.zero = ~r.one;
      return r;
   }

   if (depth == 0 || !nir_scalar_is_alu(s))
      return r;

   nir_op op = nir_scalar_alu_op(s);

   switch (op) {
   case nir_op_ishl:
   case nir_op_ushr:
   case nir_op_ishr: {
      nir_scalar cnt = nir_scalar_chase_alu_src(s, 1);
      if (!nir_scalar_is_const(cnt))
         return r;
      /* NIR shifts use the low bits of the count only. */
      unsigned c = nir_scalar_as_uint(cnt) & 31;
      struct known_bits a = kb_get(nir_scalar_chase_alu_src(s, 0), depth - 1);
      if (op == nir_op_ishl) {
         r.zero = (a.zero << c) | kb_low_mask(c);
         r.one = a.one << c;
      } else {
         uint32_t high = ~(~0u >> c);
         r.zero = a.zero >> c;
         r.one = a.one >> c;
         if (op == nir_op_ushr || (a.zero & 0x80000000u))
            r.zero |= high;
         else if (a.one & 0x80000000u)
            r.one |= high;
      }
      return r;
   }

   case nir_op_iand:
   case nir_op_ior:
   case nir_op_ixor:
   case nir_op_iadd:
   case nir_op_isub:
   case nir_op_imul: {
      struct known_bits a = kb_get(nir_scalar_chase_alu_src(s, 0), depth - 1);
      struct known_bits b = kb_get(nir_scalar_chase_alu_src(s, 1), depth - 1);

      if (op == nir_op_iand) {
         r.zero = a.zero | b.zero;
         r.one = a.one & b.one;
      } else if (op == nir_op_ior) {
         r.zero = a.zero & b.zero;
         r.one = a.one | b.one;
      } else if (op == nir_op_ixor) {
         uint32_t known = (a.zero | a.one) & (b.zero | b.one);
         uint32_t val = a.one ^ b.one;
         r.one = val & known;
         r.zero = ~val & known;
      } else {
         /* The low n bits of a sum, difference or product depend only on
          * the low n bits of the operands.
          */
         uint32_t mask = kb_low_mask(kb_common_low(a, b));
         uint32_t val = op == nir_op_iadd ? a.one + b.one :
                        op == nir_op_isub ? a.one - b.one : a.one * b.one;
         r.one = val & mask;
         r.zero = ~val & mask;

         if (op == nir_op_imul) {
            /* Trailing zeros of the operands add up. */
            unsigned tz_a = ~a.zero ? (unsigned)ffs(~a.zero) - 1 : 32;
            unsigned tz_b = ~b.zero ? (unsigned)ffs(~b.zero) - 1 : 32;
            r.zero |= kb_low_mask(MIN2(tz_a + tz_b, 32));
         }
      }
      return r;
   }

   case nir_op_inot: {
      struct known_bits a = kb_get(nir_scalar_chase_alu_src(s, 0), depth - 1);
      r.zero = a.one;
      r.one = a.zero;
      return r;
   }

   case nir_op_bcsel: {
      struct known_bits a = kb_get(nir_scalar_chase_alu_src(s, 1), depth - 1);
      struct known_bits b = kb_get(nir_scalar_chase_alu_src(s, 2), depth - 1);
      r.zero = a.zero & b.zero;
      r.one = a.one & b.one;
      return r;
   }

   default:
      return r;
   }
}

static bool
opt_known_bits_instr(nir_builder *b, nir_alu_instr *alu, UNUSED void *data)
{
   switch (alu->op) {
   case nir_op_iand:
   case nir_op_ior:
   case nir_op_ixor:
   case nir_op_ushr:
   case nir_op_ishr:
   case nir_op_ishl:
   case nir_op_iadd:
   case nir_op_isub:
   case nir_op_imul:
      break;
   default:
      return false;
   }

   if (alu->def.bit_size != 32)
      return false;

   /* Plain constant folding handles these. */
   bool all_const = true;
   for (unsigned i = 0; i < nir_op_infos[alu->op].num_inputs; i++)
      all_const &= nir_src_is_const(alu->src[i].src);
   if (all_const)
      return false;

   nir_const_value v[NIR_MAX_VEC_COMPONENTS];
   memset(v, 0, sizeof(v));

   for (unsigned c = 0; c < alu->def.num_components; c++) {
      struct known_bits k = kb_get(nir_get_scalar(&alu->def, c), KB_MAX_DEPTH);
      assert(!(k.zero & k.one));
      if ((k.zero | k.one) != ~0u)
         return false;
      v[c].u32 = k.one;
   }

   b->cursor = nir_before_instr(&alu->instr);
   nir_def *imm = nir_build_imm(b, alu->def.num_components, 32, v);
   nir_def_replace(&alu->def, imm);
   return true;
}

bool
ir3_nir_opt_known_bits(nir_shader *nir)
{
   static int enabled = -1;
   if (enabled == -1)
      enabled = debug_get_bool_option("TU_IR3_KNOWN_BITS", true);
   if (!enabled)
      return false;

   return nir_shader_alu_pass(nir, opt_known_bits_instr,
                              nir_metadata_control_flow, NULL);
}
'''


def main():
    files = {}
    for path, _, _ in EDITS:
        if path not in files:
            try:
                files[path] = open(path, encoding="utf-8").read()
            except OSError as e:
                print(f"{NAME}: WARNING cannot read {path}: {e}; skipped")
                return 0
    if os.path.exists(NEW_FILE) or any(MARKER in s for s in files.values()):
        print(f"{NAME}: already applied")
        return 0
    for path, old, new in EDITS:
        found = files[path].count(old)
        if found != 1:
            print(f"{NAME}: WARNING anchor matched {found}x (want 1) in {path}: "
                  f"{old.strip().splitlines()[0]!r}; patch skipped")
            return 0
        files[path] = files[path].replace(old, new)
    with open(NEW_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(SOURCE)
    for path, s in files.items():
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(s)
    print(f"{NAME}: applied (TU_IR3_KNOWN_BITS, default true)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
