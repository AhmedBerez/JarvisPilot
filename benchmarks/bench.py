"""Small, repeatable benchmarks for Jarvis Pilot.

Measures the costs that matter for an always-on desktop assistant:

* cold import time for the Settings and voice-router modules,
* cold router startup (interpreter + imports + first route),
* fast-path regex routing latency (mean / p50 / p95 / p99),
* optional synthetic 80 ms wake-frame inference (openWakeWord),
* optional live idle CPU/RAM of running Jarvis processes via psutil.

Core benchmarks use only the standard library. Wake and live idle sections are
opt-in and report ``available: false`` with a reason when their optional
dependencies or processes are not present.

Examples (from the repository or installed root, using the install venv)::

    python benchmarks/bench.py
    python benchmarks/bench.py --with-wake --with-live --idle-seconds 10
    python benchmarks/bench.py --json > report.json
    python benchmarks/bench.py --output report.json

The script never plays audio, opens a microphone, writes Jarvis config, or
starts/stops services. Router phrases are only matched, never executed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"

ROUTER_PHRASES = [
    "play",
    "pause",
    "next track",
    "previous song",
    "volume 40",
    "volume up 10",
    "set volume to 65%",
    "lower discord volume by 20",
    "boost spotify",
    "answer the call",
    "hang up",
    "good night",
    "hey jarvis good night",
    "cancel shutdown",
    "open discord",
    "close whatsapp",
    "click the Deafen button on Discord",
    "open project Movie Night in VSCode",
    "what is playing on spotify",
    "join the Lounge voice channel in My Server on Discord",
    "set discord call volume to 50%",
    "read the last 10 messages from general on Discord",
    "create a text channel called announcements in My Server on Discord",
    "list my tasks",
    "run task Movie Night",
    "save a task called Movie Night that opens Discord then sets volume to 40",
    "create a github repo called demo",
    "create a presentation about Mars",
]


def _round(value: float, digits: int = 4) -> float:
    return round(float(value), digits)


def _percentile(values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile for a non-empty sample list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[int(position)]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _latency_summary(samples_ms: list[float]) -> dict[str, float]:
    return {
        "mean_ms": _round(statistics.fmean(samples_ms), 6),
        "p50_ms": _round(_percentile(samples_ms, 0.50), 6),
        "p95_ms": _round(_percentile(samples_ms, 0.95), 6),
        "p99_ms": _round(_percentile(samples_ms, 0.99), 6),
        "max_ms": _round(max(samples_ms), 6),
    }


def _sanitize(text: str) -> str:
    """Keep local user names out of error/skip reasons."""
    try:
        home = str(Path.home())
    except Exception:
        home = ""
    value = str(text or "")
    if home:
        value = value.replace(home, "<home>")
        value = value.replace(home.replace("\\", "/"), "<home>")
    return value[:400]


def _base_env(home: str) -> dict[str, str]:
    env = os.environ.copy()
    env["OPENJARVIS_HOME"] = home
    env.pop("JARVIS_CUSTOM_TASKS_PATH", None)
    env.pop("JARVIS_WAKE_MODEL", None)
    env.pop("JARVIS_WAKE_MODEL_PATH", None)
    env.pop("JARVIS_WAKE_PHRASE", None)
    return env


def _run_timed_python(
    python: str,
    env: dict[str, str],
    code: str,
    *,
    timeout: float = 120.0,
) -> tuple[float, float, str, str]:
    """Run a fresh interpreter and return (reported seconds, wall seconds, out, err)."""
    start = time.perf_counter()
    proc = subprocess.run(
        [python, "-X", "utf8", "-B", "-c", code],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    wall = time.perf_counter() - start
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError(
            f"probe exited {proc.returncode}: " + " | ".join(tail)
        )
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("probe produced no timing output")
    try:
        reported = float(lines[-1])
    except ValueError as exc:
        raise RuntimeError(f"probe returned non-numeric output: {lines[-1]!r}") from exc
    return reported, wall, proc.stdout or "", proc.stderr or ""


def _bench_imports(
    python: str,
    env: dict[str, str],
    *,
    repeats: int,
) -> dict[str, Any]:
    modules = ["fast_actions", "task_automator", "settings_core", "settings_app"]
    results: dict[str, Any] = {}
    for module in modules:
        code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "timer = time.perf_counter()\n"
            f"import {module}\n"
            "print(time.perf_counter() - timer)\n"
        )
        samples: list[float] = []
        for _ in range(max(1, repeats)):
            seconds, _wall, _out, _err = _run_timed_python(python, env, code)
            samples.append(seconds * 1000.0)
        results[module] = {
            "median_ms": _round(statistics.median(samples), 3),
            "min_ms": _round(min(samples), 3),
            "max_ms": _round(max(samples), 3),
            "samples_ms": [_round(sample, 3) for sample in samples],
        }
    return results


def _bench_startup(
    python: str,
    env: dict[str, str],
    *,
    repeats: int,
) -> dict[str, Any]:
    code = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(APP_DIR)!r})\n"
        "timer = time.perf_counter()\n"
        "import fast_actions\n"
        "import task_automator\n"
        "fast_actions.match_intent('play')\n"
        "print(time.perf_counter() - timer)\n"
    )
    ready_samples: list[float] = []
    wall_samples: list[float] = []
    for _ in range(max(1, repeats)):
        seconds, wall, _out, _err = _run_timed_python(python, env, code)
        ready_samples.append(seconds * 1000.0)
        wall_samples.append(wall * 1000.0)
    return {
        "description": "cold Python process: imports fast_actions + task_automator, warms first route",
        "ready": {
            "median_ms": _round(statistics.median(ready_samples), 3),
            "min_ms": _round(min(ready_samples), 3),
            "max_ms": _round(max(ready_samples), 3),
            "samples_ms": [_round(sample, 3) for sample in ready_samples],
        },
        "subprocess_wall": {
            "median_ms": _round(statistics.median(wall_samples), 3),
            "min_ms": _round(min(wall_samples), 3),
            "max_ms": _round(max(wall_samples), 3),
            "samples_ms": [_round(sample, 3) for sample in wall_samples],
        },
    }


def _bench_router(*, calls: int, warmup: int) -> dict[str, Any]:
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    import fast_actions

    if not ROUTER_PHRASES:
        raise RuntimeError("router benchmark phrase list is empty")
    for phrase in ROUTER_PHRASES:
        fast_actions.match_intent(phrase)
    for index in range(max(0, warmup)):
        fast_actions.match_intent(ROUTER_PHRASES[index % len(ROUTER_PHRASES)])

    samples_ms: list[float] = []
    clock = time.perf_counter_ns
    index = 0
    for _ in range(max(1, calls)):
        phrase = ROUTER_PHRASES[index % len(ROUTER_PHRASES)]
        index += 1
        start = clock()
        fast_actions.match_intent(phrase)
        samples_ms.append((clock() - start) / 1_000_000.0)

    elapsed_ms = sum(samples_ms)
    count = len(samples_ms)
    summary = _latency_summary(samples_ms)
    summary.update(
        {
            "calls": count,
            "phrases": len(ROUTER_PHRASES),
            "warmup_calls": max(0, warmup),
            "elapsed_ms": _round(elapsed_ms, 3),
            "calls_per_second": _round(count / (elapsed_ms / 1000.0), 1)
            if elapsed_ms > 0
            else 0.0,
        }
    )
    return summary


def _wake_probe_code(frames: int, warmup: int) -> str:
    return """
import json
import math
import time

def pct(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[int(position)]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight

try:
    import numpy as np
    from openwakeword.model import Model
except Exception as exc:
    print("__BENCH_JSON__" + json.dumps({
        "available": False,
        "reason": "missing optional dependency: %s: %s" % (type(exc).__name__, exc),
    }))
    raise SystemExit(0)

try:
    model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
except Exception as exc:
    print("__BENCH_JSON__" + json.dumps({
        "available": False,
        "reason": "wake model unavailable: %s: %s" % (type(exc).__name__, exc),
    }))
    raise SystemExit(0)

frame_samples = int(__FRAMES__)
warmup_frames = int(__WARMUP__)
frame_len = 1280
sample_rate = 16000
gain = 2.0
axis = np.arange(frame_len, dtype=np.float32) / float(sample_rate)
pcm = np.rint(
    3000.0 * np.sin(2.0 * math.pi * 220.0 * axis)
    + 900.0 * np.sin(2.0 * math.pi * 523.0 * axis)
).astype(np.int16)
raw = pcm.tobytes()
model.predict(np.zeros(frame_len, dtype=np.int16))
model.reset()
for _ in range(max(0, warmup_frames)):
    warm_audio = np.frombuffer(raw, dtype=np.int16)
    if gain != 1.0:
        warm_audio = np.clip(
            warm_audio.astype(np.int32) * gain, -32768, 32767
        ).astype(np.int16)
    model.predict(warm_audio)
model.reset()

clock = time.perf_counter_ns
frame_ms = []
predict_ms = []
preprocess_us = []
for _ in range(max(1, frame_samples)):
    start = clock()
    audio = np.frombuffer(raw, dtype=np.int16)
    if gain != 1.0:
        audio = np.clip(audio.astype(np.int32) * gain, -32768, 32767).astype(np.int16)
    after_prep = clock()
    scores = model.predict(audio)
    end = clock()
    if not isinstance(scores, dict):
        raise RuntimeError("unexpected wake model result")
    preprocess_us.append((after_prep - start) / 1000.0)
    predict_ms.append((end - after_prep) / 1000000.0)
    frame_ms.append((end - start) / 1000000.0)

mean_frame = sum(frame_ms) / len(frame_ms)
mean_prep = sum(preprocess_us) / len(preprocess_us)
result = {
    "available": True,
    "model": "hey_jarvis",
    "frame_samples_ms": 80.0,
    "frames": len(frame_ms),
    "warmup_frames": warmup_frames,
    "mean_ms": round(mean_frame, 4),
    "p50_ms": round(pct(frame_ms, 0.50), 4),
    "p95_ms": round(pct(frame_ms, 0.95), 4),
    "p99_ms": round(pct(frame_ms, 0.99), 4),
    "max_ms": round(max(frame_ms), 4),
    "predict_p50_ms": round(pct(predict_ms, 0.50), 4),
    "preprocess_mean_us": round(mean_prep, 3),
    "realtime_headroom_x": round(80.0 / mean_frame, 2) if mean_frame > 0 else 0.0,
    "frames_per_second": round(1000.0 / mean_frame, 1) if mean_frame > 0 else 0.0,
}
print("__BENCH_JSON__" + json.dumps(result))
""".replace("__FRAMES__", str(int(frames))).replace("__WARMUP__", str(int(warmup)))


def _bench_wake(
    python: str,
    env: dict[str, str],
    *,
    frames: int,
    warmup: int,
) -> dict[str, Any]:
    code = _wake_probe_code(frames, warmup)
    try:
        proc = subprocess.run(
            [python, "-X", "utf8", "-B", "-c", code],
            env=env,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180.0,
            check=False,
        )
    except Exception as exc:
        return {"available": False, "reason": _sanitize(f"wake probe failed: {exc}")}
    payload: dict[str, Any] | None = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("__BENCH_JSON__"):
            try:
                payload = json.loads(line[len("__BENCH_JSON__") :])
            except json.JSONDecodeError:
                payload = None
    if payload is not None:
        if not payload.get("available"):
            payload["reason"] = _sanitize(str(payload.get("reason") or "wake model unavailable"))
        return payload
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-2:]
    return {
        "available": False,
        "reason": _sanitize(
            f"wake probe exited {proc.returncode}: " + " | ".join(tail)
        ),
    }


def _find_jarvis_processes(psutil) -> dict[int, tuple[Any, str]]:
    roles = (
        ("jarvis_wake.py", "wake"),
        ("jarvis_turn.py", "worker"),
        ("llm_router.py", "router"),
        ("discord_rpc_service.py", "discord_rpc"),
    )
    found: dict[int, tuple[Any, str]] = {}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = str(proc.info.get("name") or "").lower()
            if not name.startswith("python"):
                continue
            command = " ".join(proc.info.get("cmdline") or []).replace("\\", "/").lower()
            if not command:
                continue
            role = next((label for token, label in roles if token in command), None)
            if role:
                found[int(proc.pid)] = (proc, role)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return found


def _bench_live_idle(seconds: float) -> dict[str, Any]:
    try:
        import psutil
    except Exception as exc:
        return {
            "available": False,
            "reason": _sanitize(f"psutil is not installed: {type(exc).__name__}"),
        }

    interval = max(1.0, float(seconds))
    first = _find_jarvis_processes(psutil)
    if not first:
        return {
            "available": False,
            "reason": "no running jarvis_wake/jarvis_turn/llm_router/discord_rpc_service process found",
        }
    before: dict[int, float] = {}
    for pid, (proc, _role) in first.items():
        try:
            times = proc.cpu_times()
            before[pid] = float(times.user + times.system)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    if not before:
        return {"available": False, "reason": "could not sample CPU times for Jarvis processes"}

    started = time.perf_counter()
    time.sleep(interval)
    elapsed = time.perf_counter() - started
    rows: list[dict[str, Any]] = []
    for pid, (proc, role) in first.items():
        if pid not in before:
            continue
        try:
            times = proc.cpu_times()
            rss_mb = float(proc.memory_info().rss) / (1024.0 * 1024.0)
            delta = max(0.0, float(times.user + times.system) - before[pid])
            rows.append(
                {
                    "role": role,
                    "pid": pid,
                    "cpu_percent": _round(delta / elapsed * 100.0, 3),
                    "rss_mb": _round(rss_mb, 2),
                    "cpu_seconds": _round(delta, 4),
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    if not rows:
        return {"available": False, "reason": "Jarvis processes exited during the idle sample"}
    rows.sort(key=lambda row: (row["role"], row["pid"]))
    by_role: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = by_role.setdefault(
            row["role"], {"processes": 0, "cpu_percent": 0.0, "rss_mb": 0.0}
        )
        entry["processes"] += 1
        entry["cpu_percent"] = _round(entry["cpu_percent"] + row["cpu_percent"], 3)
        entry["rss_mb"] = _round(entry["rss_mb"] + row["rss_mb"], 2)
    return {
        "available": True,
        "psutil": getattr(psutil, "__version__", "unknown"),
        "sample_seconds": _round(elapsed, 3),
        "processes": rows,
        "by_role": by_role,
        "total_cpu_percent": _round(sum(row["cpu_percent"] for row in rows), 3),
        "total_rss_mb": _round(sum(row["rss_mb"] for row in rows), 2),
        "note": (
            "CPU percent is psutil process-wide usage (can exceed 100 on multi-core); "
            "RSS is resident memory. Venv launcher wrappers may appear as separate "
            "0% CPU child entries and are included in totals."
        ),
    }


def _collect(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="jarvis-bench-") as temp_home:
        os.environ["OPENJARVIS_HOME"] = temp_home
        os.environ.pop("JARVIS_CUSTOM_TASKS_PATH", None)
        env = _base_env(temp_home)
        python = sys.executable
        report: dict[str, Any] = {
            "schema": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "environment": {
                "python": platform.python_version(),
                "platform": f"{platform.system()} {platform.release()}",
                "machine": platform.machine(),
                "cpu_count": os.cpu_count(),
            },
            "imports": _bench_imports(python, env, repeats=args.repeats),
            "startup": _bench_startup(python, env, repeats=args.repeats),
            "router": _bench_router(calls=args.routes, warmup=args.warmup),
        }
        if args.with_wake:
            report["wake"] = _bench_wake(
                python, env, frames=args.wake_frames, warmup=args.wake_warmup
            )
        if args.with_live:
            report["live_idle"] = _bench_live_idle(args.idle_seconds)
        return report


def _print_summary(report: dict[str, Any]) -> None:
    env = report["environment"]
    print(
        f"Jarvis Pilot benchmarks - Python {env['python']} on "
        f"{env['platform']} ({env['machine']}), {env['cpu_count']} logical CPUs"
    )
    print("Imports (fresh process, module import timer):")
    for module, stats in report["imports"].items():
        print(
            f"  {module}: {stats['median_ms']:.3f} ms median "
            f"({stats['min_ms']:.3f}-{stats['max_ms']:.3f} ms)"
        )
    startup = report["startup"]
    print("Router startup (cold process, imports + first route):")
    print(
        f"  ready: {startup['ready']['median_ms']:.3f} ms median; "
        f"subprocess wall: {startup['subprocess_wall']['median_ms']:.3f} ms median"
    )
    router = report["router"]
    print(
        f"Fast router ({router['calls']} calls across {router['phrases']} phrases): "
        f"mean {router['mean_ms'] * 1000:.2f} us, p50 {router['p50_ms'] * 1000:.2f} us, "
        f"p95 {router['p95_ms'] * 1000:.2f} us, p99 {router['p99_ms'] * 1000:.2f} us "
        f"({router['calls_per_second']:.0f} routes/s)"
    )
    if "wake" in report:
        wake = report["wake"]
        if wake.get("available"):
            print(
                f"Synthetic wake frame ({wake['frames']} x 80 ms, {wake['model']}): "
                f"mean {wake['mean_ms']:.4f} ms, p50 {wake['p50_ms']:.4f} ms, "
                f"predict p50 {wake['predict_p50_ms']:.4f} ms, "
                f"preprocess {wake['preprocess_mean_us']:.2f} us, "
                f"headroom {wake['realtime_headroom_x']:.2f}x realtime"
            )
        else:
            print(f"Synthetic wake frame: skipped ({wake.get('reason')})")
    if "live_idle" in report:
        live = report["live_idle"]
        if live.get("available"):
            print(
                f"Live idle sample ({live['sample_seconds']:.2f} s, psutil {live['psutil']}): "
                f"total {live['total_cpu_percent']:.3f}% CPU, {live['total_rss_mb']:.2f} MB RSS"
            )
            for role, stats in sorted(live["by_role"].items()):
                print(
                    f"  {role}: {stats['processes']} proc, {stats['cpu_percent']:.3f}% CPU, "
                    f"{stats['rss_mb']:.2f} MB RSS"
                )
            for row in live["processes"]:
                print(
                    f"    {row['role']} pid={row['pid']}: {row['cpu_percent']:.3f}% CPU, "
                    f"{row['rss_mb']:.2f} MB RSS"
                )
        else:
            print(f"Live idle sample: skipped ({live.get('reason')})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis Pilot startup/idle benchmarks")
    parser.add_argument(
        "--routes",
        type=int,
        default=3000,
        help="number of fast-router calls to time (default: 3000)",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=200,
        help="fast-router warmup calls (default: 200)",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="fresh processes per import/startup probe (default: 3)",
    )
    parser.add_argument(
        "--with-wake",
        action="store_true",
        help="also time synthetic 80 ms wake frames through openWakeWord (no mic/audio)",
    )
    parser.add_argument(
        "--wake-frames",
        type=int,
        default=120,
        help="synthetic wake frames to time (default: 120)",
    )
    parser.add_argument(
        "--wake-warmup",
        type=int,
        default=5,
        help="wake frames discarded before timing (default: 5)",
    )
    parser.add_argument(
        "--with-live",
        action="store_true",
        help="sample CPU/RSS of running Jarvis processes using psutil",
    )
    parser.add_argument(
        "--idle-seconds",
        type=float,
        default=10.0,
        help="live idle sample window in seconds (default: 10)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the JSON report instead of the human summary",
    )
    parser.add_argument(
        "--output",
        default="",
        help="also write the JSON report to this UTF-8 file",
    )
    args = parser.parse_args(argv)
    report = _collect(args)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload + "\n", encoding="utf-8")
    if args.json:
        print(payload)
    else:
        _print_summary(report)
        if args.output:
            print(f"JSON report written: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
