#!/usr/bin/env python3
"""Generate the Evaluation 2 scheduler performance graphs and PDF report."""

import csv
import json
import math
import re
import statistics
import subprocess
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages


BASE = Path(__file__).resolve().parents[1]
ROOT = BASE.parent
REPORT = BASE / "Scheduler_Performance_Analysis_Evaluation2.pdf"
CSV_PATH = BASE / "evaluation2_results.csv"
ITERATIONS = [f"iteration{i}" for i in range(1, 5)]
METHODS = [
    ("binary_search", "Binary search", "#2f67d8"),
    ("z3_makespan", "Default SMT makespan", "#d95736"),
]
PHASES = [
    "job-domain",
    "cpu-mutual-exclusion",
    "message-routing",
    "wire-contention",
    "optimization",
]
MODEL_FIELDS = [
    ("variables", "Variables"),
    ("constraints", "Constraints"),
    ("routing_options", "Routing options"),
    ("hop_variables", "Hop variables"),
    ("wire_contention_checks", "Wire checks"),
    ("phase_job-domain", "Job-domain constraints"),
    ("phase_cpu-mutual-exclusion", "CPU mutual-exclusion constraints"),
    ("phase_message-routing", "Message-routing constraints"),
    ("phase_wire-contention", "Wire-contention constraints"),
    ("phase_optimization", "Optimization constraints"),
]
plt.rcParams.update(
    {
        "font.family": "DejaVu Serif",
        "axes.titlesize": 12,
        "axes.labelsize": 9,
        "xtick.labelsize": 7,
        "ytick.labelsize": 8,
        "legend.fontsize": 8,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
    }
)


def parse_runtime(value):
    """Convert Slurm elapsed strings (D-HH:MM:SS or HH:MM:SS) to seconds."""
    if not value:
        return None
    try:
        if "-" in value:
            days, clock = value.split("-", 1)
            hours, minutes, seconds = clock.split(":")
            return int(days) * 86400 + int(hours) * 3600 + int(minutes) * 60 + int(seconds)
        parts = [int(part) for part in value.split(":")]
        if len(parts) == 3:
            hours, minutes, seconds = parts
            return hours * 3600 + minutes * 60 + seconds
        if len(parts) == 2:
            minutes, seconds = parts
            return minutes * 60 + seconds
    except (ValueError, TypeError):
        return None
    return None


def format_seconds(value):
    if value is None:
        return "Nil"
    value = max(0, int(round(value)))
    days, rem = divmod(value, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02}:{minutes:02}:{seconds:02}"
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    if minutes:
        return f"{minutes}:{seconds:02}"
    return f"{seconds}s"


def job_log_index():
    logs = {}
    pattern = re.compile(
        r"\[EVAL2\]\s+case=(\S+)\s+solver=(\S+)\s+input=(\S+)\s+job_id=(\d+)"
    )
    for path in BASE.rglob("run_missing_case.sbatch-*.out"):
        text = path.read_text(errors="replace")
        match = pattern.search(text)
        if not match:
            continue
        case, solver, input_path, job_id = match.groups()
        iteration = Path(input_path).parts[1]
        key = (iteration, case, solver)
        item = {
            "job_id": job_id,
            "out": path,
            "err": path.with_suffix(".err"),
            "text": text,
        }
        if key not in logs or int(job_id) > int(logs[key]["job_id"]):
            logs[key] = item
    return logs


def slurm_states(jobs):
    ids = sorted({entry["job_id"] for entry in jobs.values()}, key=int)
    if not ids:
        return {}
    joined = ",".join(ids)
    states = {}
    commands = [
        (
            ["squeue", "-h", "-j", joined, "-o", "%i|%T|%M"],
            "queue",
        ),
        (
            [
                "sacct",
                "-n",
                "-P",
                "-j",
                joined,
                "--format=JobID,State,Elapsed,Timelimit,Start,End",
            ],
            "accounting",
        ),
    ]
    for command, source in commands:
        try:
            completed = subprocess.run(
                command,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if completed.returncode != 0:
            continue
        for line in completed.stdout.splitlines():
            fields = line.strip().split("|")
            if source == "queue" and len(fields) >= 3:
                states[fields[0]] = {
                    "state": fields[1],
                    "elapsed": fields[2],
                    "source": source,
                }
            elif source == "accounting" and len(fields) >= 3:
                job_id = fields[0].split(".", 1)[0]
                if job_id.isdigit() and job_id not in states:
                    states[job_id] = {
                        "state": fields[1].split()[0],
                        "elapsed": fields[2],
                        "source": source,
                    }
    return states


def read_model_summary(text):
    match = re.search(
        r"Model summary\s*\|\s*vars=(\d+)\s*\|\s*constraints=(\d+)"
        r"\s*\|\s*routing_options=(\d+)\s*\|\s*hop_vars=(\d+)"
        r"\s*\|\s*wire_checks=(\d+)\s*\|\s*phases:\s*([^\r\n]+)",
        text,
    )
    if not match:
        return {}
    vars_, constraints, routes, hops, wires, phase_text = match.groups()
    result = {
        "variables": int(vars_),
        "constraints": int(constraints),
        "routing_options": int(routes),
        "hop_variables": int(hops),
        "wire_contention_checks": int(wires),
    }
    for phase, count in re.findall(r"([\w-]+)=(\d+)", phase_text):
        result[f"phase-{phase}"] = int(count)
    return result


def load_case_data(job_logs, live_states):
    manifest = json.loads((BASE / "manifest.json").read_text())
    rows = []
    for item in manifest:
        iteration = item["iteration"]
        case = item["case"]
        case_data = {
            **item,
            "iteration_number": int(iteration[-1]),
            "input_path": BASE / item["input_file"],
            "input": None,
            "task_count": item["task_count"],
            "message_count": item["message_count"],
            "deadline": item["deadline"],
            "l_min": None,
            "binary_search": {},
            "z3_makespan": {},
        }
        case_data["input"] = json.loads(case_data["input_path"].read_text())
        application = case_data["input"]["application"]
        case_data["task_count"] = len(application["jobs"])
        case_data["message_count"] = len(application["messages"])
        case_data["deadline"] = application.get("deadline", item.get("deadline"))

        for solver, _, _ in METHODS:
            result_path = BASE / iteration / "output" / f"{case}_{solver}.json"
            result = json.loads(result_path.read_text()) if result_path.exists() else None
            run = job_logs.get((iteration, case, solver))
            log_text = run["text"] if run else ""
            regular_log = BASE / iteration / "logs" / f"{case}_{solver}.log"
            if regular_log.exists():
                regular_text = regular_log.read_text(errors="replace")
                if not log_text or not result:
                    log_text = regular_text + "\n" + log_text
            stats = {}
            if result and isinstance(result.get("smt_stats"), dict):
                stats = result["smt_stats"]
            parsed_model = read_model_summary(log_text)
            for key, value in parsed_model.items():
                stats.setdefault(key, value)
            for phase in PHASES:
                phase_value = stats.get("phase_constraints", {}).get(phase)
                if phase_value is not None:
                    stats.setdefault(f"phase-{phase}", phase_value)

            elapsed_entry = live_states.get(run["job_id"]) if run else None
            err_text = run["err"].read_text(errors="replace") if run and run["err"].exists() else ""
            state_text = elapsed_entry["state"] if elapsed_entry else ""
            elapsed_seconds = parse_runtime(elapsed_entry["elapsed"]) if elapsed_entry else None
            if state_text in {"RUNNING", "PENDING", "CONFIGURING", "COMPLETING"}:
                status = "IN PROGRESS" if state_text == "RUNNING" else state_text
                runtime_source = "Slurm elapsed wall time"
            elif state_text:
                if "TIMEOUT" in state_text or "CANCELLED" in state_text and "TIME" in err_text.upper():
                    status = "TIME LIMIT"
                elif state_text.startswith("CANCELLED"):
                    status = "CANCELLED"
                elif state_text in {"COMPLETED"}:
                    status = "COMPLETED"
                else:
                    status = state_text.replace("_", " ")
                runtime_source = "Slurm elapsed wall time"
            elif "CANCELLED" in err_text and "TIME LIMIT" in err_text.upper():
                status = "TIME LIMIT"
                runtime_source = "Time limit recorded; exact elapsed unavailable"
            elif result and result.get("search_complete") is False:
                status = "PARTIAL JSON"
                runtime_source = "Solver-reported time"
            elif result:
                status = "COMPLETED" if result.get("sat") is not False else "UNSAT"
                runtime_source = "Solver-reported time"
            else:
                status = "NO OUTPUT"
                runtime_source = "Unavailable"

            if result:
                solver_seconds = result.get(
                    "scheduler_compute_time",
                    result.get("schedule_calculation_seconds"),
                )
                makespan = result.get("optimal_makespan")
                l_min = result.get("l_min")
            else:
                solver_seconds = None
                makespan = None
                l_min = None

            if l_min is not None:
                case_data["l_min"] = l_min
            elif solver == "binary_search":
                lower_bound = re.search(r"remaining_T_range=(\d+)\.\.", log_text)
                if lower_bound:
                    case_data["l_min"] = int(lower_bound.group(1))

            # Use current elapsed wall time for unfinished runs; retain the
            # solver's own measured duration separately when a JSON checkpoint exists.
            if status in {"IN PROGRESS", "PENDING", "TIME LIMIT", "CANCELLED"}:
                chart_seconds = elapsed_seconds
            else:
                chart_seconds = solver_seconds

            case_data[solver] = {
                "path": result_path if result else None,
                "result": result,
                "makespan": makespan,
                "solver_seconds": solver_seconds,
                "chart_seconds": chart_seconds,
                "elapsed_seconds": elapsed_seconds,
                "runtime_source": runtime_source,
                "status": status,
                "stats": stats,
                "job_id": run["job_id"] if run else item.get("slurm_job_id"),
                "log_text": log_text,
                "log_path": run["out"] if run else (regular_log if regular_log.exists() else None),
            }

        # A current log's first binary-search candidate lower bound is the
        # authoritative l_min when solver result JSONs are absent.
        if case_data["l_min"] is None:
            lower_bound = re.search(
                r"remaining_T_range=(\d+)\.\.",
                case_data["binary_search"]["log_text"],
            )
            if lower_bound:
                case_data["l_min"] = int(lower_bound.group(1))
        if case_data["l_min"] is None:
            for solver, _, _ in METHODS:
                log_match = re.search(r"\bl_min=(\d+)", case_data[solver]["log_text"])
                if log_match:
                    case_data["l_min"] = int(log_match.group(1))
                    break
        if case_data["l_min"] is None:
            case_data["l_min"] = item.get("l_min")
            case_data["l_min_source"] = "manifest fallback"
        else:
            case_data["l_min_source"] = "solver output/log"
        rows.append(case_data)
    return rows


def result_series(rows, method, field):
    return [
        (row[method].get(field) if row[method].get("status") == "COMPLETED" else math.nan)
        for row in rows
    ]


def add_status_marks(ax, rows, method, values, color=None):
    method_index = [entry[0] for entry in METHODS].index(method)
    mark_color = color or METHODS[method_index][2]
    for index, row in enumerate(rows):
        run = row[method]
        if run["status"] == "COMPLETED":
            continue
        status = run["status"]
        text = "RUN" if status == "IN PROGRESS" else "PART" if run["makespan"] is not None else "Nil"
        value = values[index]
        if value is not None and math.isfinite(value) and value > 0:
            at_right_edge = index >= len(rows) - 3
            dx = -3 if at_right_edge or method_index else 3
            ax.annotate(
                text,
                (index, value),
                xytext=(dx, -5 - method_index * 4),
                textcoords="offset points",
                ha="right" if dx < 0 else "left",
                va="top",
                fontsize=4.8,
                color=mark_color,
                bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.8, "pad": 0.4},
                rotation=45,
                rotation_mode="anchor",
                clip_on=True,
                zorder=10,
            )
        else:
            ax.text(
                index,
                0.035 + method_index * 0.085,
                text,
                transform=ax.get_xaxis_transform(),
                ha="right" if index >= len(rows) - 3 else "center",
                va="bottom",
                fontsize=4.8,
                color=mark_color,
                bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.8, "pad": 0.4},
                rotation=55,
                rotation_mode="anchor",
                clip_on=True,
                zorder=10,
            )


def chart_makespan(ax, rows, title, labels):
    x = list(range(len(rows)))
    for method, name, color in METHODS:
        values = result_series(rows, method, "makespan")
        ax.plot(x, values, marker="o", markersize=3.5, linewidth=1.5, color=color, label=name)
        for index, row in enumerate(rows):
            run = row[method]
            if run["makespan"] is not None and run["status"] != "COMPLETED":
                ax.scatter(
                    [index],
                    [run["makespan"]],
                    marker="o",
                    s=38,
                    facecolors="none",
                    edgecolors=color,
                    linewidths=1.4,
                    zorder=5,
                )
        add_status_marks(ax, rows, method, [row[method]["makespan"] for row in rows])
    ax.set_title(title, loc="left", fontweight="bold")
    ax.set_ylabel("Makespan (time units)")
    ax.set_xlabel("Case (jobs_messages)")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=58, ha="right")
    ax.grid(True, alpha=0.25)
    ax.legend(loc="best")
    ax.margins(x=0.015)


def chart_runtime(ax, rows, title, labels, log_scale=True):
    x = list(range(len(rows)))
    for method, name, color in METHODS:
        values = []
        for row in rows:
            runtime = row[method]["chart_seconds"]
            values.append(runtime if runtime is not None and runtime > 0 else math.nan)
        ax.plot(x, values, marker="o", markersize=3.5, linewidth=1.5, color=color, label=name)
        for index, row in enumerate(rows):
            run = row[method]
            if run["status"] != "COMPLETED" and run["chart_seconds"] is not None and run["chart_seconds"] > 0:
                ax.scatter(
                    [index],
                    [run["chart_seconds"]],
                    marker="x",
                    s=34,
                    color=color,
                    linewidths=1.3,
                    zorder=5,
                )
        add_status_marks(ax, rows, method, values)
    if log_scale:
        ax.set_yscale("log")
        if any(row[method]["status"] != "COMPLETED" and row[method]["chart_seconds"] for row in rows):
            ax.scatter([], [], marker="x", color="#555555", label="Incomplete: Slurm elapsed wall time")
    ax.set_title(title, loc="left", fontweight="bold")
    ax.set_ylabel("Runtime (seconds, log scale)" if log_scale else "Runtime (seconds)")
    ax.set_xlabel("Case (jobs_messages)")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=58, ha="right")
    ax.grid(True, alpha=0.25, which="both")
    ax.legend(loc="best")
    ax.margins(x=0.015)


def case_label(row):
    return row["case"].replace("T_", "_").replace("M", "")


def all_metrics_chart(ax, rows, title, labels):
    x = list(range(len(rows)))
    lmin = [row["l_min"] for row in rows]
    bs_result = result_series(rows, "binary_search", "makespan")
    ax.plot(x, lmin, marker="o", markersize=3, color="#e5bd12", label="l_min")
    ax.plot(x, bs_result, marker="s", markersize=3, color="#222222", label="Binary-search makespan")
    for index, row in enumerate(rows):
        run = row["binary_search"]
        if run["makespan"] is not None and run["status"] != "COMPLETED":
            ax.scatter([index], [run["makespan"]], marker="s", s=38,
                       facecolors="none", edgecolors="#222222", linewidths=1.3, zorder=5)
    add_status_marks(
        ax,
        rows,
        "binary_search",
        [row["binary_search"]["makespan"] for row in rows],
        color="#222222",
    )
    ax.set_ylabel("Makespan / l_min (time units)")
    ax.set_xlabel("Case (jobs_messages)")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=58, ha="right")
    ax.grid(True, alpha=0.25)
    right = ax.twinx()
    for method, name, color in METHODS:
        values = []
        for row in rows:
            runtime = row[method]["chart_seconds"]
            values.append(runtime if runtime is not None and runtime > 0 else math.nan)
        right.plot(x, values, marker="^" if method == "binary_search" else "D",
                   markersize=3, linewidth=1.1, color=color, label=f"{name} time")
        for index, row in enumerate(rows):
            run = row[method]
            if run["status"] != "COMPLETED" and run["chart_seconds"] is not None and run["chart_seconds"] > 0:
                right.scatter([index], [run["chart_seconds"]], marker="x", s=32, color=color, zorder=5)
        add_status_marks(right, rows, method, values)
    right.set_yscale("log")
    if any(
        row[method]["status"] != "COMPLETED" and row[method]["chart_seconds"]
        for row in rows
        for method, _, _ in METHODS
    ):
        right.scatter([], [], marker="x", color="#555555", label="Incomplete: Slurm elapsed")
    right.set_ylabel("Runtime (seconds, log scale)")
    left_handles, left_labels = ax.get_legend_handles_labels()
    right_handles, right_labels = right.get_legend_handles_labels()
    ax.legend(left_handles + right_handles, left_labels + right_labels, loc="upper left", ncol=2, fontsize=7)
    ax.set_title(title, loc="left", fontweight="bold")
    ax.margins(x=0.015)
    return right


def median_runtime(rows, iteration=None):
    subset = [row for row in rows if iteration is None or row["iteration"] == iteration]
    by_jobs = defaultdict(lambda: defaultdict(list))
    for row in subset:
        for method, _, _ in METHODS:
            run = row[method]
            if run["status"] == "COMPLETED" and run["solver_seconds"] is not None and run["solver_seconds"] > 0:
                by_jobs[row["task_count"]][method].append(run["solver_seconds"])
    return {
        task_count: {
            method: statistics.median(values) if values else None
            for method, values in by_jobs[task_count].items()
        }
        for task_count in sorted(by_jobs)
    }


def median_chart(ax, rows, title, iteration=None):
    data = median_runtime(rows, iteration)
    for method, name, color in METHODS:
        xs = [jobs for jobs, methods in data.items() if methods.get(method) is not None]
        ys = [data[jobs][method] for jobs in xs]
        ax.plot(xs, ys, marker="o", linewidth=1.5, color=color, label=name)
        incomplete = [
            row for row in rows
            if (iteration is None or row["iteration"] == iteration)
            and row[method]["status"] != "COMPLETED"
        ]
        for row in incomplete:
            ax.annotate(
                "RUN" if row[method]["status"] == "IN PROGRESS" else "Nil",
                (row["task_count"], 0.035),
                xycoords=("data", "axes fraction"),
                ha="center",
                va="bottom",
                fontsize=5.5,
                color=color if row[method]["status"] == "IN PROGRESS" else "#555555",
                rotation=55,
            )
    if any(values for data_row in data.values() for values in data_row.values()):
        ax.set_yscale("log")
    ax.set_title(title, loc="left", fontweight="bold")
    ax.set_xlabel("Number of jobs")
    ax.set_ylabel("Median completed solver time (seconds, log scale)")
    ax.grid(True, alpha=0.25, which="both")
    ax.legend(loc="best")


def model_logs(row, solver="binary_search"):
    return row[solver]["stats"]


def model_complexity_charts(rows, axes, all_phases=False):
    ax = axes
    labels = [row["case"].replace("T_", "_").replace("M", "") for row in rows]
    x = list(range(len(rows)))
    if all_phases:
        fields = MODEL_FIELDS
        title = "Binary-search model summary and phase counts by case"
        log_scale_counts = True
    else:
        fields = MODEL_FIELDS[:5] + [("phase-message-routing", "Message-routing constraints")]
        title = "Binary-search model size and scheduler time by jobs_messages case"
        log_scale_counts = False
    palette = [
        "#3168d8", "#db5736", "#1a998f", "#81539e", "#e7bd12",
        "#25a9da", "#84c72b", "#d44e9c", "#f07a16", "#14a3a3",
    ]
    for idx, (field, legend) in enumerate(fields):
        values = [model_logs(row).get(field, math.nan) or math.nan for row in rows]
        ax.plot(x, values, marker="o", markersize=2.5, linewidth=1.0,
                color=palette[idx % len(palette)], label=legend)
    times = [row["binary_search"]["chart_seconds"] for row in rows]
    time_axis = ax.twinx()
    time_axis.plot(x, [v if v and v > 0 else math.nan for v in times],
                   color="#222222", marker="D", markersize=2.7,
                   linewidth=1.2, label="Scheduler time (seconds)")
    if log_scale_counts:
        ax.set_yscale("log")
        time_axis.set_yscale("log")
        ax.set_ylabel("Model and phase counts (log scale)")
        time_axis.set_ylabel("Scheduler time (seconds, log scale)")
    else:
        ax.set_ylabel("Model counts")
        time_axis.set_ylabel("Scheduler time (seconds)")
    ax.set_xlabel("Case (jobs_messages), ordered by job count")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=62, ha="right")
    ax.grid(True, alpha=0.2, which="both")
    ax.set_title(title, loc="left", fontweight="bold")
    left_h, left_l = ax.get_legend_handles_labels()
    right_h, right_l = time_axis.get_legend_handles_labels()
    ax.legend(left_h + right_h, left_l + right_l, loc="upper center", ncol=4, fontsize=6.2)


def setup_page(title, subtitle=""):
    fig = plt.figure(figsize=(8.3, 11.7))
    fig.text(0.5, 0.965, title, ha="center", va="top", fontsize=20, weight="bold", color="#17334c")
    if subtitle:
        fig.text(0.5, 0.925, subtitle, ha="center", va="top", fontsize=9, style="italic", color="#485466")
    return fig


def plot_section_header(fig, y, text):
    fig.text(0.045, y, text, fontsize=12, weight="bold", color="#517da8")


def add_caption(fig, y, text):
    fig.text(0.055, y, text, fontsize=6.8, color="#414b55", wrap=True, va="top")


def add_footer(fig, page, total_pages):
    fig.text(0.97, 0.018, f"Evaluation 2 | {page}/{total_pages}", ha="right", fontsize=7, color="#59636e")


def add_overview_page(pdf, rows, page_number, total_pages):
    fig = setup_page(
        "Evaluation 2: Scheduler Performance Analysis",
        "Benchmark coverage, notation, methods, and how to read the graphs",
    )
    iteration_data = []
    for iteration in ITERATIONS:
        cases = [row for row in rows if row["iteration"] == iteration]
        iteration_data.append(
            [
                f"Iteration {cases[0]['iteration_number']}",
                len(cases),
                f"{min(row['task_count'] for row in cases)}–{max(row['task_count'] for row in cases)}",
                f"{min(row['message_count'] for row in cases)}–{max(row['message_count'] for row in cases)}",
            ]
        )
    fig.text(
        0.08,
        0.865,
        "This evaluation contains 45 benchmark cases, split across four iterations. "
        "Each iteration's pages show that iteration's workload results; the combined pages aggregate all four.",
        fontsize=9,
        wrap=True,
        va="top",
    )
    ax = fig.add_axes([0.11, 0.64, 0.78, 0.17])
    ax.axis("off")
    table = ax.table(
        cellText=iteration_data,
        colLabels=["Iteration", "Cases", "Jobs range", "Messages range"],
        cellLoc="center",
        colLoc="center",
        loc="center",
        colWidths=[0.28, 0.16, 0.28, 0.28],
    )
    table.auto_set_font_size(False)
    table.set_fontsize(9)
    table.scale(1, 1.65)
    for (row_index, _), cell in table.get_celld().items():
        cell.set_edgecolor("#c8d0d8")
        if row_index == 0:
            cell.set_facecolor("#dce8f2")
            cell.set_text_props(weight="bold", color="#17334c")
        elif row_index % 2 == 0:
            cell.set_facecolor("#f4f7f9")

    fig.text(0.07, 0.59, "Case notation", fontsize=11, weight="bold", color="#517da8", va="top")
    fig.text(
        0.07,
        0.555,
        "Every case label is jobs_messages. The first number is the number of jobs; the second is the number "
        "of messages. For example, 50_63 means 50 jobs and 63 messages. Iteration is identified by the page title, "
        "not added to the x-axis label.",
        fontsize=8.5,
        wrap=True,
        va="top",
    )
    fig.text(0.07, 0.485, "Methods and graph marks", fontsize=11, weight="bold", color="#517da8", va="top")
    fig.text(
        0.07,
        0.45,
        "Binary search finds a feasible makespan by repeated feasibility checks; Default SMT makespan uses Z3 "
        "Optimize. Makespan is in time units; solver runtime is in seconds. Completed times come from outputs; "
        "crosses mark elapsed Slurm time for unfinished runs. Nil means no completed solver result; RUN is active; "
        "PART marks partial checkpoints. The status table shows each run's latest state and elapsed time.",
        fontsize=8.2,
        wrap=True,
        va="top",
    )
    fig.text(
        0.07,
        0.345,
        "What “median completed solver time” means",
        fontsize=11,
        weight="bold",
        color="#517da8",
        va="top",
    )
    fig.text(
        0.07,
        0.31,
        "For each job count, this graph takes the median of solver-reported runtimes from completed outputs "
        "within the selected scope (all iterations or one iteration). In this benchmark, every job count has "
        "only one case, so its median is that case's measured runtime—not an average across iterations. "
        "Active and time-limited runs are excluded rather than treated as completed measurements.",
        fontsize=8.2,
        wrap=True,
        va="top",
    )
    fig.text(
        0.07,
        0.15,
        "The graphs that follow compare makespan, runtime, l_min, and SMT model complexity. Per-case tables "
        "provide the measured values and the latest completion or pending status.",
        fontsize=8.2,
        wrap=True,
        va="top",
    )
    add_footer(fig, page_number, total_pages)
    pdf.savefig(fig)
    plt.close(fig)


def output_graphs_and_pdf(rows):
    pages_estimate = 1 + 2 + 2 * len(ITERATIONS) + 2 + 1 + 3 + 5
    page_number = 0
    with PdfPages(REPORT) as pdf:
        labels = [case_label(row) for row in rows]

        page_number += 1
        add_overview_page(pdf, rows, page_number, pages_estimate)

        page_number += 1
        fig = setup_page(
            "Combined: All Iterations",
            f"{len(rows)} benchmark cases | all four iterations",
        )
        plot_section_header(fig, 0.885, "Makespan comparison")
        ax1 = fig.add_axes([0.11, 0.60, 0.78, 0.25])
        chart_makespan(ax1, rows, "Makespan: binary search vs default SMT", labels)
        add_caption(
            fig,
            0.46,
            "Makespan comparison: each line shows one method's makespan for each case. "
            "X-axis labels use jobs_messages: jobs first, messages second; Nil means no completed result.",
        )
        plot_section_header(fig, 0.405, "Scheduling-time comparison")
        ax2 = fig.add_axes([0.11, 0.18, 0.78, 0.20])
        chart_runtime(ax2, rows, "Runtime by jobs_messages case", labels)
        fig.text(
            0.055,
            0.035,
            "Runtime comparison: completed points use solver-reported seconds; unfinished crosses use Slurm elapsed wall time. "
            "X-axis labels are jobs_messages (jobs first, messages second); Nil means no completed solver result.",
            fontsize=7.5,
            wrap=True,
        )
        add_footer(fig, page_number, pages_estimate)
        pdf.savefig(fig)
        plt.close(fig)

        page_number += 1
        fig = setup_page("Combined: All Iterations", "Combined results for all 45 jobs_messages cases.")
        plot_section_header(fig, 0.885, "All metrics by jobs_messages case")
        ax1 = fig.add_axes([0.11, 0.63, 0.78, 0.22])
        all_metrics_chart(ax1, rows, "l_min, makespan and runtime by case", labels)
        add_caption(
            fig,
            0.46,
            "All metrics: l_min and binary-search makespan use the left axis; both methods' runtimes use the right axis. "
            "Case labels are jobs_messages (jobs first, messages second).",
        )
        fig.text(0.11, 0.405, "Median solver time by job count", fontsize=12, weight="bold", color="#517da8")
        ax2 = fig.add_axes([0.14, 0.18, 0.75, 0.20])
        median_chart(ax2, rows, "Median completed solver time by job count")
        fig.text(
            0.055,
            0.035,
            "Median completed solver time: median solver-reported seconds for each job count. Each count has one case "
            "in this suite, so its median equals that case's runtime; incomplete runs are excluded.",
            fontsize=7.2,
            wrap=True,
        )
        add_footer(fig, page_number, pages_estimate)
        pdf.savefig(fig)
        plt.close(fig)

        for iteration in ITERATIONS:
            subset = [row for row in rows if row["iteration"] == iteration]
            iter_labels = [case_label(row) for row in subset]
            iteration_number = subset[0]["iteration_number"]
            page_number += 1
            fig = setup_page(
                f"Iteration {iteration_number}: Individual Test",
                f"{len(subset)} benchmark cases from Iteration {iteration_number}.",
            )
            plot_section_header(fig, 0.885, "Makespan comparison")
            ax1 = fig.add_axes([0.11, 0.60, 0.78, 0.25])
            chart_makespan(ax1, subset, "Makespan: binary search vs default SMT", iter_labels)
            add_caption(
                fig,
                0.46,
                f"Makespan in Iteration {iteration_number}: compares the two methods across this iteration's cases. "
                "X-axis labels are jobs_messages (jobs first, messages second); Nil means no completed result.",
            )
            plot_section_header(fig, 0.405, "Scheduling-time comparison")
            ax2 = fig.add_axes([0.11, 0.18, 0.78, 0.20])
            chart_runtime(ax2, subset, "Runtime by case", iter_labels)
            fig.text(
                0.055,
                0.035,
                "Runtime in seconds for each method and case. Completed values come from solver output; unfinished "
                "crosses show elapsed Slurm wall time. Labels are jobs_messages (jobs first, messages second).",
                fontsize=7.2,
                wrap=True,
            )
            add_footer(fig, page_number, pages_estimate)
            pdf.savefig(fig)
            plt.close(fig)

            page_number += 1
            fig = setup_page(f"Iteration {iteration_number}: Metrics", "l_min, makespan, and solver runtimes.")
            plot_section_header(fig, 0.885, "All metrics by jobs_messages case")
            ax1 = fig.add_axes([0.11, 0.63, 0.78, 0.22])
            all_metrics_chart(ax1, subset, "l_min, makespan and runtime by case", iter_labels)
            add_caption(
                fig,
                0.46,
                f"All metrics in Iteration {iteration_number}: l_min and binary-search makespan use the left axis; "
                "runtimes use the right. Labels are jobs_messages (jobs first, messages second).",
            )
            fig.text(0.11, 0.405, "Median solver time by job count", fontsize=12, weight="bold", color="#517da8")
            ax2 = fig.add_axes([0.14, 0.18, 0.75, 0.20])
            median_chart(ax2, rows, f"Iteration {iteration_number}: median completed solver time", iteration)
            fig.text(
                0.055,
                0.035,
                "Median completed solver time is the median of solver-reported seconds per job count. "
                "Each count has one case here, so the median equals its runtime; incomplete runs are excluded.",
                fontsize=7.2,
                wrap=True,
            )
            add_footer(fig, page_number, pages_estimate)
            pdf.savefig(fig)
            plt.close(fig)

        page_number += 1
        fig = setup_page("All Iterations: Binary-search Model Complexity", "First model summary in each binary-search log; 45 cases.")
        ax = fig.add_axes([0.08, 0.27, 0.84, 0.50])
        model_complexity_charts(rows, ax, all_phases=False)
        fig.text(
            0.06,
            0.13,
            "Model-size series come from the first binary-search log summary; the black line is runtime. "
            "Case labels are jobs_messages (jobs first, messages second); unfinished runtimes use Slurm elapsed time.",
            fontsize=8,
            wrap=True,
        )
        add_footer(fig, page_number, pages_estimate)
        pdf.savefig(fig)
        plt.close(fig)

        page_number += 1
        fig = setup_page("All Iterations: Binary-search Model Complexity", "All model-summary and phase counts, plus scheduler time.")
        ax = fig.add_axes([0.08, 0.27, 0.84, 0.50])
        model_complexity_charts(rows, ax, all_phases=True)
        fig.text(
            0.06,
            0.13,
            "Each colored curve is a model/phase count; the black curve is runtime. Both axes are logarithmic. "
            "Case labels are jobs_messages (jobs first, messages second); unfinished runtimes use Slurm elapsed time.",
            fontsize=8,
            wrap=True,
        )
        add_footer(fig, page_number, pages_estimate)
        pdf.savefig(fig)
        plt.close(fig)

        page_number = add_summary_tables(pdf, rows, page_number, pages_estimate)
        page_number = add_incomplete_runs_table(pdf, rows, page_number, pages_estimate)
        add_model_tables(pdf, rows, page_number, pages_estimate)


def table_page(pdf, title, columns, data, page_number, total_pages, rows_per_page=17, widths=None):
    total = max(1, math.ceil(len(data) / rows_per_page))
    for part in range(total):
        fig = plt.figure(figsize=(11.7, 8.3))
        fig.text(0.5, 0.965, title, ha="center", va="top", fontsize=17, weight="bold", color="#17334c")
        start = part * rows_per_page
        end = min(len(data), start + rows_per_page)
        if total > 1:
            fig.text(0.5, 0.925, f"Rows {start + 1}–{end} of {len(data)}", ha="center", fontsize=9, style="italic")
        ax = fig.add_axes([0.025, 0.075, 0.95, 0.82])
        ax.axis("off")
        table = ax.table(
            cellText=data[start:end],
            colLabels=columns,
            cellLoc="center",
            colLoc="center",
            loc="upper center",
            colWidths=widths,
        )
        table.auto_set_font_size(False)
        table.set_fontsize(6.6 if len(columns) > 8 else 7.5)
        table.scale(1, 1.35 if len(columns) <= 8 else 1.22)
        for (row_index, _), cell in table.get_celld().items():
            cell.set_edgecolor("#c8d0d8")
            if row_index == 0:
                cell.set_facecolor("#dce8f2")
                cell.set_text_props(weight="bold", color="#17334c")
            elif row_index % 2 == 0:
                cell.set_facecolor("#f4f7f9")
        add_footer(fig, page_number + part, total_pages)
        pdf.savefig(fig)
        plt.close(fig)
    return page_number + total


def add_summary_tables(pdf, rows, page_number, total_pages):
    columns = [
        "Iteration",
        "Case",
        "Jobs",
        "Messages",
        "l_min",
        "Deadline",
        "Binary makespan",
        "Binary time s",
        "Binary status",
        "Default makespan",
        "Default time s",
        "Default status",
    ]
    data = []
    for row in rows:
        record = [row["iteration_number"], row["case"], row["task_count"], row["message_count"], row["l_min"], row["deadline"]]
        for method, _, _ in METHODS:
            run = row[method]
            makespan = run["makespan"]
            seconds = run["solver_seconds"]
            record.extend(
                [
                    str(makespan) if makespan is not None else "Nil",
                    f"{seconds:.1f}" if seconds is not None else "Nil",
                    run["status"] + ("*" if run["status"] != "COMPLETED" else ""),
                ]
            )
        data.append(record)
    return table_page(
        pdf,
        "Per-case results (solver JSON checkpoint times) and latest status",
        columns,
        data,
        page_number + 1,
        total_pages,
        rows_per_page=17,
        widths=[0.06, 0.11, 0.05, 0.06, 0.05, 0.06, 0.08, 0.07, 0.10, 0.08, 0.07, 0.11],
    )


def add_incomplete_runs_table(pdf, rows, page_number, total_pages):
    columns = ["Iteration", "Case", "Method", "Status", "Latest job", "Elapsed wall time", "Input l_min", "Checkpoint makespan", "Last log progress"]
    data = []
    for row in rows:
        for method, name, _ in METHODS:
            run = row[method]
            if run["status"] == "COMPLETED":
                continue
            progress = "No solver output"
            if run["log_text"]:
                matches = re.findall(
                    r"(?:Search step \d+ \| [^\r\n]+|Feasible schedule found at T = \d+"
                    r"|T = \d+ \| result=\w+ [^\r\n]*|Checking T = \d+ for feasibility\.\.\.)",
                    run["log_text"],
                )
                if matches:
                    progress = matches[-1][:95]
            data.append(
                [
                    row["iteration_number"],
                    row["case"],
                    name,
                    run["status"],
                    run["job_id"] or "Nil",
                    format_seconds(run["elapsed_seconds"]),
                    row["l_min"],
                    run["makespan"] if run["makespan"] is not None else "Nil",
                    progress,
                ]
            )
    if not data:
        data = [["No incomplete runs", "", "", "", "", "", "", "", ""]]
    return table_page(
        pdf,
        "Incomplete, active, and time-limited runs",
        columns,
        data,
        page_number + 1,
        total_pages,
        rows_per_page=18,
        widths=[0.06, 0.10, 0.12, 0.11, 0.08, 0.11, 0.07, 0.10, 0.25],
    )


def add_model_tables(pdf, rows, page_number, total_pages):
    columns = [
        "Iter.",
        "Case",
        "Method",
        "Status",
        "Vars",
        "Constraints",
        "Routes",
        "Hop vars",
        "Wire checks",
        "Job domain",
        "CPU excl.",
        "Msg route",
        "Wire contend.",
        "Optimization",
    ]
    data = []
    for row in rows:
        for method, name, _ in METHODS:
            run = row[method]
            stats = run["stats"]
            data.append(
                [
                    row["iteration_number"],
                    row["case"],
                    "Binary" if method == "binary_search" else "Default",
                    run["status"],
                    stats.get("variables", "Nil"),
                    stats.get("constraints", "Nil"),
                    stats.get("routing_options", "Nil"),
                    stats.get("hop_variables", "Nil"),
                    stats.get("wire_contention_checks", "Nil"),
                    stats.get("phase-job-domain", "Nil"),
                    stats.get("phase-cpu-mutual-exclusion", "Nil"),
                    stats.get("phase-message-routing", "Nil"),
                    stats.get("phase-wire-contention", "Nil"),
                    stats.get("phase-optimization", "Nil"),
                ]
            )
    table_page(
        pdf,
        "SMT model parameters by case and method",
        columns,
        data,
        page_number + 1,
        total_pages,
        rows_per_page=20,
        widths=[0.04, 0.09, 0.07, 0.09, 0.05, 0.07, 0.05, 0.05, 0.07, 0.07, 0.09, 0.08, 0.09, 0.07],
    )


def write_csv(rows):
    columns = [
        "iteration",
        "case",
        "task_count",
        "message_count",
        "l_min",
        "l_min_source",
        "deadline",
    ]
    for method, _, _ in METHODS:
        columns.extend(
            [
                f"{method}_status",
                f"{method}_job_id",
                f"{method}_makespan",
                f"{method}_solver_seconds",
                f"{method}_elapsed_seconds",
                f"{method}_runtime_source",
                f"{method}_model_stats",
            ]
        )
    with CSV_PATH.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            output = {
                "iteration": row["iteration"],
                "case": row["case"],
                "task_count": row["task_count"],
                "message_count": row["message_count"],
                "l_min": row["l_min"],
                "l_min_source": row["l_min_source"],
                "deadline": row["deadline"],
            }
            for method, _, _ in METHODS:
                run = row[method]
                output.update(
                    {
                        f"{method}_status": run["status"],
                        f"{method}_job_id": run["job_id"],
                        f"{method}_makespan": run["makespan"],
                        f"{method}_solver_seconds": run["solver_seconds"],
                        f"{method}_elapsed_seconds": run["elapsed_seconds"],
                        f"{method}_runtime_source": run["runtime_source"],
                        f"{method}_model_stats": json.dumps(run["stats"], sort_keys=True),
                    }
                )
            writer.writerow(output)


def main():
    jobs = job_log_index()
    live = slurm_states(jobs)
    rows = load_case_data(jobs, live)
    missing_lmin = [row["case"] for row in rows if row["l_min"] is None]
    if missing_lmin:
        raise RuntimeError(f"Unable to establish solver l_min for: {', '.join(missing_lmin)}")
    write_csv(rows)
    output_graphs_and_pdf(rows)
    completed = sum(
        run["status"] == "COMPLETED"
        for row in rows
        for run in (row["binary_search"], row["z3_makespan"])
    )
    incomplete = len(rows) * 2 - completed
    print(f"Cases: {len(rows)}; completed solver results: {completed}; incomplete/active: {incomplete}")
    print(f"PDF: {REPORT}")
    print(f"CSV: {CSV_PATH}")


if __name__ == "__main__":
    main()
