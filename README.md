# SMT-Based Scheduler for Distributed Time-Sensitive Networks

This repository schedules jobs and messages on a distributed time-sensitive
network platform using Z3. It includes two solver approaches, input-generation
tools, benchmark runners, and evaluation data.

## Requirements

- Python 3.14
- `z3-solver` for running either solver
- `matplotlib` for comparison/evaluation plotting scripts

Install the runtime packages with:

```bash
python3 -m pip install z3-solver matplotlib
```

Run commands from the repository root. Solver input files are JSON files that
contain an `application` (jobs, messages, and deadline) and a `platform`.

## Run a solver

Both approaches accept an input JSON path and `--log`. They produce a JSON
schedule when a feasible schedule is found.

### Approach 1: binary-search feasibility (`solver.py`)

This is the default scheduler. It searches time horizons using repeated SMT
feasibility checks. The output is always written to
`output/<input-name>_smt_output.json`; `--output-file` also writes a copy to a
path you choose.

```bash
python3 -u solver.py input/job_stress_test/57_8.json \
  --output-file output/57_8_binary_search.json \
  --log
```

The search uses one worker by default. Increase parallel workers with
`--workers`, for example `--workers 4`. An optional final optimization pass can
be requested with `--optimize` and one or more supported objectives:
`makespan`, `resource-usage`, `message-wait`, `low-latency`, and `job-start`.

### Approach 2: Z3 Optimize makespan (`solver2.py`)

This approach uses a single Z3 `Optimize` solve to minimize makespan up to the
application deadline. It requires an explicit output path.

```bash
python3 -u solver2.py input/job_stress_test/57_8.json \
  --output-file output/57_8_z3_makespan.json \
  --log
```

### Output files

- `solver.py` always writes its primary result under `output/`, named
  `<input-name>_smt_output.json`. If `--output-file` is supplied, it also writes
  the result there. When `--optimize` is used, optimized result files are saved
  alongside the primary result.
- `solver2.py` writes only to the required `--output-file` path.
- The result JSON includes feasibility (`sat`), solver name, makespan/timing
  information, and the schedule when feasible. Progress and timing details are
  printed to the terminal when `--log` is enabled.

## Generate input files

### Generate an input interactively from TGFF

The general-purpose generator parses TGFF task graphs, asks for job and message
counts, and writes JSON files into `newInputFiles/`:

```bash
python3 util/inputFileGenerator.py util/simple6.tgff
```

The output directory is currently hard-coded in
`util/inputFileGenerator.py` to `/home/g780658/test_SMT_Z3/newInputFiles`.
For another checkout or machine, update the script's `output_dir` before
running it. The directory must already exist.

### Generate the reproducible Evaluation 2 benchmark set

```bash
python3 evaluation2/generate_inputs.py
```

This creates 45 deterministic cases in
`evaluation2/iteration1/input/` through `evaluation2/iteration4/input/` and
updates `evaluation2/manifest.json`. The benchmark cases are based on
`util/simple6.tgff` graph 2. Each iteration also has `output/`, `logs/`, and
`graphs/` directories for its corresponding run artifacts.

To run both solver approaches on a single generated case:

```bash
case=evaluation2/iteration1/input/50T_50M.json
python3 -u solver.py "$case" \
  --output-file evaluation2/iteration1/output/50T_50M_binary_search.json \
  --log
python3 -u solver2.py "$case" \
  --output-file evaluation2/iteration1/output/50T_50M_z3_makespan.json \
  --log
```

`evaluation2/submit_all.sh` generates the set and submits one Slurm job per
case. It requires access to the configured Slurm cluster and its Python
module; it is not needed for local runs.

## Repository layout

| Path | Purpose |
| --- | --- |
| `solver.py` | Binary-search feasibility solver; also contains shared SMT setup used by `solver2.py`. |
| `solver2.py` | Single-pass Z3 Optimize makespan solver. |
| `util/` | TGFF/input generation, path finding, deadline and lower-bound calculations, parsing, and visualization helpers. |
| `input/` | Hand-maintained and benchmark input JSON files, including stress-test inputs and prior inputs. |
| `newInputFiles/` | Inputs produced by the interactive TGFF generator. |
| `platform/` | Example network platform JSON definitions. |
| `output/` | Solver output JSON, plots, and earlier stress-test artifacts. |
| `scripts/` | Benchmark and comparison scripts, plus Slurm submission helpers. |
| `evaluation2/` | Reproducible two-solver benchmark workflow, per-iteration inputs/outputs/logs, report scripts, and aggregate results. |
| `Evaluation/` | Consolidated stress-test evaluations, manifests, CSV results, and plots. Run `python3 Evaluation/build_evaluation.py` to rebuild this evaluation from its source folders. |
| `results/` | Comparison plots, stress-test results, and other collected result artifacts. |
| `logs/` | Scheduler and cluster job logs. |
| `context/` | Context-generation inputs, schedules, and scheduler logs. |
| `paths/` | Saved path-related artifacts. |
| `prevSchedules/` | Previously generated schedules retained for reference. |
| `testOutput/` | Legacy test output files. |
| `tests/` | Automated tests for the scheduler comparison utilities. |
| `misc/` | Experimental and auxiliary scripts; not required for the main solver workflow. |

## Useful evaluation commands

After Evaluation 2 jobs have completed:

```bash
python3 evaluation2/logs/plot_results.py
python3 evaluation2/logs/generate_performance_report.py
```

The first command creates aggregate result data and comparison graphs. The
second generates `evaluation2/Scheduler_Performance_Analysis_Evaluation2.pdf`
and `evaluation2/evaluation2_results.csv`.

`scripts/compare_scheduler_approaches.py` is a separate, older comparison
utility with its own defaults (`input/job_stress_test/` and
`results/comparision/`). It expects a root-level `test.py`, which is not present
in this checkout; use the Evaluation 2 workflow to compare the two current
approaches documented above.
