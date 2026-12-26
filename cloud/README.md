# Cloud CPU Matrix Runner for `isatomic`

This directory contains tooling to run `isatomic` across multiple Intel and AMD
x86-64 CPU microarchitectures on AWS and GCP, collect topology-aware results,
and generate consolidated Markdown, CSV, and JSON reports.

## Prerequisites

- **Python 3.9+** (standard library only; no `pip install` needed)
- **OpenSSH** (`ssh`, `scp`, `ssh-keygen`)
- **AWS CLI v2** (`aws`) configured with credentials (`aws sts get-caller-identity`) — if running AWS targets
- **Google Cloud CLI** (`gcloud`) configured with a project (`gcloud config set project ...`) — if running GCP targets

## Building a Portable Binary

Because cloud VMs may run an older glibc than your workstation, build a static
x86-64 binary before uploading:

```sh
# With Nix (static musl x86-64 binary in ./result/bin/isatomic):
nix build .#static

# Or with CMake + static libc/libstdc++:
cmake --preset release -DISATOMIC_STATIC=ON
cmake --build --preset release
```

Pass `--binary ./result/bin/isatomic` (or another path) to `run_matrix.py`; the
default is `build/release/isatomic`.

With Nix, you can enter a shell containing `aws`, `gcloud`, `ssh`, `python3`,
`cmake`, and `pre-commit`:

```sh
nix develop
```

## Quick Start

```sh
# 1. Preview the execution plan without launching any cloud VMs
python3 cloud/run_matrix.py --dry-run

# 2. Test the full probe + parser + report pipeline on localhost
python3 cloud/run_matrix.py --local --iters 10000

# 3. Run only AWS targets (spot instances by default)
python3 cloud/run_matrix.py --provider aws

# 4. Run specific targets by substring filter
python3 cloud/run_matrix.py --filter genoa,turin,sapphirerapids

# 5. Run the full AWS + GCP matrix in parallel
python3 cloud/run_matrix.py --parallel 4
```

## What Gets Run on Each Instance

For each target VM in `cloud/targets.json`:

1. Provisions a 4-vCPU x86-64 Ubuntu VM (Spot / Preemptible by default).
2. Uploads the `isatomic` binary and `cloud/remote_probe.sh` via SCP.
3. Captures host metadata (`uname -a`, `lscpu`, `/proc/cpuinfo` flags).
4. Runs `isatomic -j -t all -m rw` (or `--modes rw,rmw`), letting `isatomic`
   sweep 2-CPU pairs across all online vCPUs and emit JSON output directly.
5. Downloads raw logs and terminates/deletes all provisioned cloud resources in a `finally` block (including temporary SSH keys and security groups).

## Outputs

Results are written to `cloud/results/<timestamp>/`:

- `report.md` — Consolidated Markdown summary and cross-CPU comparison matrix
- `results.csv` — Flat CSV table of all test results
- `results.json` — Full structured metadata, topology info, and parsed counts
- `logs/<target>.log` — Raw stdout/stderr from each target

To regenerate reports from an existing results directory:

```sh
python3 cloud/run_matrix.py --report-only cloud/results/<timestamp>
```

## Customizing Targets

Edit `cloud/targets.json` or pass `--targets path/to/custom.json`. Each target
supports:

- `provider`: `"aws"` or `"gcp"`
- `instance_type` (AWS) or `machine_type` (GCP)
- `region` (AWS override) or `zone` (GCP override)
- `min_cpu_platform` (optional GCP override, e.g. `"AMD Milan"`)
- `spot`: `true` / `false` (per-target override)
