# Porting a C or C++ project to riscv64

Portable C and C++ build and pass on riscv64 unchanged: vendored libraries (Lua, SQLite, zlib,
GMP), C extensions and Cython code did so in every contribution so far. The work is in the build
system, the flags, the toolchain versions, and any architecture-specific code. Read
[../references/build-systems.md](../references/build-systems.md) for the build systems and
[../references/hand-written-code.md](../references/hand-written-code.md) for assembly,
intrinsics and vector code.

## What to audit

- The compilers the build uses, and their riscv64 support at the versions the project requires.
- The distribution libraries the build links, in the images riscv64 builds in.
- Vendored assembly, architecture tables, and `#if` chains on `__x86_64__` and `__aarch64__` that
  have no riscv64 branch and no generic fallback.
- Prebuilt binaries the build downloads (a code generator, a compiler plugin).

## Toolchains

- Ubuntu 24.04 (the native runner and the reproduction image): GCC 13 and 14, Clang 18.
- Debian forky: GCC 16, Clang 21, QEMU 11 with `riscv_hwprobe` support. A `debian:forky` container
  on `ubuntu-24.04` is the way to cross compile and test under QEMU with an `rv64gc` sysroot, which
  is needed to test with the extensions off; an `ubuntu-26.04` host's cross packages did not give a
  matching sysroot.
- The manylinux riscv64 image: GCC from its devtoolset, clang, `dnf`.
- Match the compiler version upstream CI uses rather than patching unrelated code to suit an older
  one.

## Build systems

- **Autotools:** refresh `config.guess` and `config.sub` (`autoreconf -fi`) when they predate
  riscv64. Bundled autotools dependencies (GMP, MPFR, MPC) build; GMP's assembly is slow on some
  cores, and its generic build (`--disable-assembly`) is worth comparing.
- **CMake:** `CMAKE_SYSTEM_PROCESSOR` is `riscv64`. CMake 4 breaks old `cmake_minimum_required`,
  and 4.5 `${ARGV}` forwarding (see the build-systems reference). In `ExternalProject`
  `PATCH_COMMAND`, `cmake -E copy` with `file(GLOB)` needs no shell.
- **vcpkg** has no prebuilt riscv64 tool binaries: `VCPKG_FORCE_SYSTEM_BINARIES=1`, with the tools
  from the system.
- **Bazel:** bootstrap from source on riscv64, or cross compile; see the build-systems reference.
- **Make:** `$(MAKE) -j$(NPROC)` in recursive Makefiles.

## Flags and libraries

- `rv64gc` baseline; no `-march=native`, no x86 tuning flags (`-mtune=generic`), no global vector
  `-march`.
- `-latomic` for sub-word and 128-bit atomics.
- PCRE's JIT, LuaJIT, V8, and other JITs have their own riscv64 support status: check the version
  the project vendors, and disable the JIT for riscv64 where it has no backend.
- Very large translation units (the 9 MB SQLite amalgamation) under QEMU: `-g0` and parallel
  builds.

## Sanitizers and tests

ASan does not run under QEMU user-mode: turn sanitizers off there (including any libatomic variant
of the option) and run them natively. Name CTest regexes after the real test names (CMake shards
them with `_shard_N`), and keep Bazel output terse so build errors are not buried. Keep `-Werror` on
every file the change touches; scope exemptions per file.

## Large builds

LAPACK-sized Fortran and C code does not fit a QEMU job: validate the configure, a compile and a
link-and-run of one library under QEMU, and leave the full build to native CI. Heavy C++20 needs
`-j2` under QEMU for memory.
