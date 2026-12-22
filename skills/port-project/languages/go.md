# Porting a Go project to riscv64

Go has supported `GOOS=linux GOARCH=riscv64` as a first-class port since Go 1.14, and cross
compiles to it from any host with no extra toolchain. A pure Go project usually needs only its
release configuration. The Go-specific evidence so far comes from one contribution (linka-cloud/d2vm);
the rest is how Go builds work, and has not yet been tested by a port.

## Where Go projects list architectures

- **goreleaser:** add `riscv64` to `goarch`, and exclude the impossible combinations with
  `builds[].ignore` (`goos: windows` and `goos: darwin` with `goarch: riscv64`); that works on old
  goreleaser versions too. Check every other section that lists architectures (`dockers`,
  `archives` name templates, `nfpms`, `upx`).
- **Makefiles and scripts** that loop over `GOARCH` values.
- **Docker:** `docker buildx` `platforms` (`linux/riscv64`), and every base image must have a
  riscv64 manifest (distroless, scratch, alpine and debian do; some vendor images do not).
- **Flag validation and `case` statements** in the code that accept a platform string: give
  `linux/riscv64` its own case, do not fold it into the arm64 one.
- **Templates** that hard-code an architecture (`linux-image-amd64`): derive it
  (`dpkg --print-architecture`).

## What needs a closer look

- **cgo:** a cgo build needs a riscv64 C cross compiler (`gcc-riscv64-linux-gnu`,
  `CC=riscv64-linux-gnu-gcc`, `CGO_ENABLED=1`), or native compilation. Check whether the release
  sets `CGO_ENABLED=0`.
- **Assembly and build tags:** `*_amd64.s` and `*_arm64.s` files, and files constrained to
  `amd64 || arm64`, need either a riscv64 variant or a generic fallback that builds for riscv64
  (`!amd64 && !arm64`). A missing fallback shows as undefined symbols.
- **Dependencies** with assembly or architecture tables (`golang.org/x/sys`, crypto libraries, SIMD
  libraries): an old pinned version may predate riscv64; upgrade it in its own commit.
- **The Go version:** check what the project's `go.mod` and CI pin; riscv64 code generation and
  runtime support kept improving after 1.14.

## Testing

Unit tests of a pure Go project run on riscv64 under QEMU with `GOARCH=riscv64 go test` and
binfmt, or natively. Give riscv64 the end-to-end tests that arm64 gets, and no more: the d2vm
maintainer did not want riscv64 end-to-end tests that arm64 did not have.

Booting a riscv64 virtual machine under `qemu-system-riscv64` with UEFI loads EDK2 as pflash
(`RISCV_VIRT_CODE.fd` padded to 32 MiB), not with `-bios`, which hangs.
