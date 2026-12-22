# Hand-written RISC-V code

Most ports need no architecture-specific code. When a change adds an accelerated path (an
`optimized_backend`), or fixes a missing architecture case in native sources, it is reviewed as
code by people who measure it. What follows comes mostly from three rounds of review of the
abseil-cpp series (CRC32C with Zbc and Zvbc, Randen and the AES hash with Zvkned, the SwissTable
`Group::Match` with Zbb), with QEMU instruction counts and gem5 cycles.

## Baseline and dispatch

- Baseline is `rv64gc`. Code that uses an extension runs only after a runtime check, and the
  `rv64gc` path stays: Linux `riscv_hwprobe` (`RISCV_HWPROBE_KEY_IMA_EXT_0`, `RISCV_HWPROBE_IMA_V`
  and the extension bits). RVA23 does not mandate every extension (it mandates neither Zbc nor
  Zvbc), so even an RVA23 build needs the check.
- No global `-march` with extensions and no `-march=native`.
- Keep riscv64 dispatch in its own function or file; do not fold it into the x86 or Arm path. But
  reuse the shared dispatch structure where the project has one: "why make a new case instead of
  expanding" the existing one is a question to answer before the reviewer asks.
- When the extension is already in the baseline `-march` (a distribution built for RVA23, a user
  build), no attribute or flag is needed: test for it with the preprocessor
  (`__riscv_zbb`, `__riscv_vector`, `__riscv_zvbc`).

## Per-function target attributes, not per-file `-march`

Per-file `-march=rv64gc_zbc` (or `rv64gcv_zvbc`) copts downgrade a richer baseline: with an RVA23
baseline, those files lose Zba, Zbb and Zicond. Use function-level
`__attribute__((target("arch=+zvbc")))` with the runtime dispatch instead, gated on the compilers
that support it (GCC 14 and later; Clang 20 and later for the crypto extensions), and the portable
code elsewhere. The pitfalls:

- a caller of a target-attributed helper needs a superset target attribute, or it is not inlined;
- inside a target-attributed function use `__builtin_memcpy`, not the fortified `memcpy`;
- GCC 14 rejects the `always_inline` wrappers of `<riscv_bitmanip.h>` inside a function whose
  target attribute adds what `-march` already has: omit the attribute then;
- GCC miscompiles RVV tuple types inside `[[gnu::target]]` functions (they spill to the stack).

In CMake, probe the flags with `check_cxx_compiler_flag`; in Bazel, expose opt-in `bool_flag`s.

## Intrinsics, not inline assembly

GCC 15 and Clang 22 compile `__riscv_orc_b_64`, `__riscv_clmul_64`, `__riscv_clmulh_64`
(`<riscv_bitmanip.h>`), `__riscv_vclmul_vx_u64m1` and `__riscv_vaesem_vv_u32m1`
(`<riscv_vector.h>`) to single instructions, from about GCC 14 and Clang 18 (check the exact
minimum by compiling in the real container, never from memory). Inline assembly is opaque to
scheduling and common-subexpression elimination, its outputs cannot be dropped when unused, and
an RVV asm block that sets its own `vsetivli` makes the compiler re-emit `vsetvli` after it (24 to
81 vector configuration instructions per thousand in one benchmark). A missed `vl`/`vtype` clobber
is a silent correctness bug.

The exception proves the rule: GCC 15 and 16 model the `orc.b` builtin as a call that may write
memory and throw, so loads after it cannot be reused. Under GCC up to 16, a one-instruction inline
`orc.b` with no `volatile` and no memory clobber is faster; Clang and GCC 17 use the intrinsic.
Comment the guard so it can be dropped.

- Clang 20 and older type `__builtin_riscv_clmul_64` arguments as `int64_t`; use
  `decltype(__builtin_riscv_clmul_64(0, 0))` with explicit casts to build under
  `-Wsign-conversion -Werror`.
- For any remaining RVV asm, use the sizeless `<riscv_vector.h>` types (`vuint32m1_t`) with `vl` and
  `vtype` clobbers, never GNU `vector_size(16)` types.

## Vector code

- **VLEN-agnostic.** Use `vsetvlmax` and scale the work with VLEN: a kernel fixed at vl=4 and LMUL 2
  gives no more throughput on wider hardware. Never read a register group past a clamped `vl`, and
  cover VLEN up to the architectural maximum.
- **Few vtype changes.** Mixing element widths in a loop (e8 loads, e64 adds, e32 AES rounds)
  switches vtype at every instruction. Batch the operations of one width, and reinterpret between
  `u64m1` and `u32m1` (`vreinterpret` needs no `vsetvli`).
- **Loads.** `vlseg2e64` loads both halves of 128-bit blocks in one instruction, but tuple intrinsics
  are missing from older compilers: keep a strided `vlse64` path for GCC 13 and Clang 18. Unaligned
  `vle64` only under `__riscv_misaligned_fast`.
- **Reduce in registers**, not through the stack, and finish scalar steps with scalar instructions
  where the baseline has them (`clmul` with Zbc), not with vector-scalar round trips.
- **Short inputs** go to a scalar kernel below a measured threshold, after aligning the pointer.
  Distribution builds keep strict alignment, where an unaligned load becomes a byte-by-byte sequence.

## Micro-optimizations

A "faster" scalar sequence that saves one ALU op can lose cycles in a hot inlined template through
inlining and register allocation. Keep it only when the measurements say so, on both GCC and Clang.

## Evidence a reviewer expects

- Instruction counts under QEMU for every benchmark the change touches, against the base and
  against current upstream, with GCC and Clang. Cycle counts from a model (gem5) or hardware for the
  hot paths, saying which. Equal instruction counts with different cycles can be code placement.
- Test results across the QEMU CPU profiles (see [testing.md](testing.md)).
- The disassembly of the hot paths: "Check the disassembly of the hot paths to ensure the generated
  code is optimal."
- A base close to current upstream: a base 26 commits behind showed regressions that were upstream
  improvements.
