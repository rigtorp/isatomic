# isatomic

*isatomic* is a tool to test if 16B/32B/64B AVX vector loads and stores are
atomic at byte granularity.

See https://rigtorp.se/isatomic/ for an article investigating the behavior of
the AVX loads and stores on different microarchitectures.

## Build

Build with CMake 3.21 or newer and GCC or Clang on x86-64 Linux:

```sh
cmake --preset release
cmake --build --preset release
cmake --install build/release --prefix "$HOME/.local"
```

Set `-DISATOMIC_WARNINGS_AS_ERRORS=ON` when configuring to treat compiler
warnings as errors. The install directory defaults to `bin` and can be
changed with `-DCMAKE_INSTALL_BINDIR=...`.

## Usage

```sh
# Run all supported tests in rw mode, sweeping CPU pairs across the affinity mask
./build/release/isatomic

# Run a single test with detailed byte-mask counts
./build/release/isatomic -t 256u

# Pin to a specific CPU pair, switch to rmw mode, or emit JSON
./build/release/isatomic -c 0,1 -i 5000000 -t all
./build/release/isatomic -m rmw -t 512
./build/release/isatomic -j
```

Options:
- `-j`: emit machine-readable JSON output
- `-t <test>`: `128`, `128u`, `128s`, `128p`, `256`, `256u`, `256s`, `256p`,
  `512`, `512s`, `512p`, or `all` (default: `all`)
- `-i <iters>`: iterations per CPU pair (default: `1000000`)
- `-m <mode>`: `rw` (dedicated reader + writer, default) or `rmw` (both threads
  load and store)
- `-c <cpu0,cpu1>`: pin to a specific pair of CPUs (default: sweep `(cpu[0],
  cpu[i])` across the process affinity mask, plus `(cpu[N-2], cpu[N-1])` when
  `N >= 4`)

Exit codes: `0` = atomic, `1` = torn load/store detected, `2` = error or
unsupported ISA.

## Methodology

Each test pins two threads to a pair of CPUs accessing a shared 16B, 32B, or
64B vector at an aligned, unaligned, cacheline-split, or page-split offset, and
checks every byte of each loaded vector for mixed all-0 and all-1 values.

- **`rw` mode (default):** One thread continuously alternates all-0 and all-1
  stores while the other loads in a tight loop. Keeping writes on a single core
  avoids per-iteration exclusive cache-line (`M`-state) handoffs, maximizing
  load-vs-store overlap and tear sensitivity.
- **`rmw` mode:** Both threads perform loads and stores, exercising concurrent
  store-vs-store contention and store-buffer forwarding.
- **CPU-pair sweeping:** Without `-c`, *isatomic* sweeps `(cpu[0], cpu[i])`
  across the process affinity mask (plus `(cpu[N-2], cpu[N-1])` when `N >= 4`).
  Testing two threads per pair prevents N-way cache-line contention from
  starving tight races while covering both intra-core (SMT / shared L1D) and
  inter-core (MESI) paths.
