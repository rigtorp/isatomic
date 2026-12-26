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

## Results

<!-- RESULTS_TABLE_START -->
| CPU | CPUID (F/M/S) | Sources | 128 | 128u | 128s | 128p | 256 | 256u | 256s | 256p | 512 | 512s | 512p |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [AMD EPYC 7R32](results/amd-f23-m49-s0-epyc-7r32.json) | `23/49/0` | `aws:c5a.xlarge` | ATOMIC | TORN (46.4%) | TORN (88.8%) | TORN (1.0%) | ATOMIC | TORN (48.0%) | TORN (83.9%) | TORN (0.9%) | SKIP | SKIP | SKIP |
| [AMD Ryzen 9 3900X 12-Core Processor](results/amd-f23-m113-s0-ryzen-9-3900x.json) | `23/113/0` | `bare-metal` | ATOMIC | TORN (47.0%) | TORN (97.6%) | TORN (77.9%) | ATOMIC | TORN (45.0%) | TORN (88.1%) | TORN (96.8%) | SKIP | SKIP | SKIP |
| [AMD EPYC 7R13 Processor](results/amd-f25-m1-s1-epyc-7r13.json) | `25/1/1` | `aws:c6a.xlarge` | ATOMIC | TORN (71.8%) | TORN (64.7%) | TORN (6.1%) | ATOMIC | TORN (32.2%) | TORN (66.5%) | TORN (5.7%) | SKIP | SKIP | SKIP |
| [AMD EPYC 9R14](results/amd-f25-m17-s1-epyc-9r14.json) | `25/17/1` | `aws:c7a.xlarge` | ATOMIC | TORN (25.0%) | TORN (96.5%) | TORN (2.8%) | ATOMIC | TORN (20.7%) | TORN (90.7%) | TORN (0.4%) | TORN (43.7%) | TORN (20.2%) | TORN (8.8%) |
| [AMD EPYC 9R45](results/amd-f26-m2-s1-epyc-9r45.json) | `26/2/1` | `aws:c8a.xlarge` | ATOMIC | ATOMIC | TORN (62.2%) | TORN (64.2%) | ATOMIC | ATOMIC | TORN (47.4%) | TORN (33.0%) | ATOMIC | TORN (89.6%) | TORN (85.6%) |
| [Intel(R) Xeon(R) Platinum 8124M CPU @ 3.00GHz](results/intel-f6-m85-s4-xeon-platinum-8124m.json) | `6/85/4` | `aws:c5.xlarge` | ATOMIC | ATOMIC | TORN (9.6%) | TORN (0.4%) | ATOMIC | ATOMIC | TORN (7.1%) | TORN (0.7%) | ATOMIC | TORN (6.6%) | TORN (<0.1%) |
| [Intel(R) Xeon(R) Platinum 8375C CPU @ 2.90GHz](results/intel-f6-m106-s6-xeon-platinum-8375c.json) | `6/106/6` | `aws:c6i.xlarge` | ATOMIC | ATOMIC | TORN (0.1%) | TORN (<0.1%) | ATOMIC | ATOMIC | TORN (<0.1%) | TORN (<0.1%) | ATOMIC | TORN (1.5%) | TORN (<0.1%) |
| [Intel(R) Xeon(R) Platinum 8488C](results/intel-f6-m143-s8-xeon-platinum-8488c.json) | `6/143/8` | `aws:c7i.xlarge`, `aws:r7i.xlarge` | ATOMIC | ATOMIC | TORN (0.1%) | TORN (1.5%) | ATOMIC | ATOMIC | TORN (0.7%) | TORN (2.1%) | ATOMIC | TORN (2.8%) | TORN (0.3%) |
| [Intel(R) Xeon(R) 6975P-C](results/intel-f6-m173-s1-xeon-6975p-c.json) | `6/173/1` | `aws:c8i.xlarge` | ATOMIC | ATOMIC | TORN (0.2%) | TORN (3.2%) | ATOMIC | ATOMIC | TORN (0.5%) | TORN (0.4%) | ATOMIC | TORN (12.9%) | TORN (0.2%) |
<!-- RESULTS_TABLE_END -->

Results are stored as one deduplicated JSON file per CPU in `results/*.json`.
To contribute results for a CPU, run:

```sh
./build/release/isatomic -j | python3 results/update.py --ingest --source bare-metal
```

and open a pull request with the new `results/*.json` file and updated
`README.md`.
