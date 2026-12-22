# Porting a Java or JVM project to riscv64

No contribution has yet ported a Java project, so this file is how JVM builds work on riscv64,
not lessons from a port. The Java code met so far was a test of another project (an Android job
on Java 25 with Gradle 8.11.1 that already failed upstream) and a Maven Central download that
failed once and passed on a rerun. Correct this file with the first real port.

## The JDK

- OpenJDK has a linux/riscv64 port since JDK 19 (JEP 422), with the C1 and C2 JIT compilers.
  Check that the distribution the project installs (`actions/setup-java` with Temurin, Zulu,
  Corretto, Microsoft, Oracle; or the distribution's `openjdk-*` packages) publishes a riscv64 build
  of the version it pins. A JDK older than 19 on riscv64 is a Zero (interpreter) build, much slower.
- On `ubuntu-24.04-riscv`, use `actions/setup-java` the way the other jobs do; when the chosen
  distribution has no riscv64 build, that is a runner or distribution gap to report, not a reason to
  install a JDK differently in one job.
- Pure Java and Kotlin code needs no change: the bytecode is the same. A jar built on x86_64 is the
  release artifact for every architecture, so a JVM project usually needs riscv64 only for its
  native parts and its tests.

## Native code in jars

- JNI libraries packaged inside jars (`META-INF/native/linux-riscv64/`, or a classifier such as
  `linux-riscv64`) are the real port: the native build must produce a riscv64 library, and the
  loader must map `os.arch` `riscv64` to it. Look for the architecture tables in the loader code
  (often a `switch` on `os.arch` with `amd64`, `aarch64`, `ppc64le`, `s390x`).
- JNA and libraries that bundle prebuilt natives for a list of platforms (netty's native
  transports, RocksDB, SQLite JDBC, Conscrypt) support riscv64 only from some version: check the
  version the project depends on, and upgrade it in its own commit.
- Gradle and Maven builds that compile native code use the C and C++ rules of
  [c-cpp.md](c-cpp.md), through CMake, a `cpp` plugin, or a Makefile.

## Build tools

- Maven and Gradle run on any JDK; Gradle's toolchains need a riscv64 JDK they can find or download
  (`foojay` resolution covers the distributions that publish one).
- Android builds have no riscv64 host tools: keep Android jobs as they are, on x86_64.
- Graal native-image has no riscv64 target in most releases: a project that ships native-image
  binaries needs riscv64 left out of that list, or checked against the GraalVM version it uses.

## Testing

Tests of pure Java code prove little on riscv64 beyond the JDK itself; test riscv64 where the project
tests its other architectures, and always where native libraries are loaded.
