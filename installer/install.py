#!/usr/bin/env python3
"""Jarvis Pilot installer.

Detects the machine, recommends a local model setup, installs a pinned
OpenJarvis base plus the Jarvis Pilot overlay, pulls the selected Ollama
models, writes the voice configuration, and creates app-style shortcuts.

Normally launched by ``Install Jarvis.cmd`` -> ``setup.ps1`` so that ``uv``
and Ollama are present. ``--check`` reports the detected specs and the
recommendation without changing anything.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DEFAULT_ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "Jarvis"
MODELS: dict[str, Any] = json.loads((HERE / "models.json").read_text(encoding="utf-8"))
UPSTREAM: dict[str, Any] = MODELS["upstream"]
OLLAMA_API = "http://127.0.0.1:11434"
VERSION = "1.0.0"
_MAX_TAR_MEMBERS = 100_000
_MAX_TAR_BYTES = 2 * 1024 * 1024 * 1024


class InstallError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def say(message: str = "") -> None:
    print(message, flush=True)


def step(number: int, total: int, title: str) -> None:
    say()
    say(f"[{number}/{total}] {title}")


def run(
    cmd: list[Any],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
    quiet: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    if not quiet:
        say("  > " + " ".join(str(part) for part in cmd))
    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "env": env,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    if capture:
        kwargs.update(
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    if timeout is not None:
        kwargs["timeout"] = float(timeout)
    try:
        result = subprocess.run([str(part) for part in cmd], **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise InstallError(
            f"Command timed out after {float(timeout):g}s: {' '.join(str(p) for p in cmd)}"
        ) from exc
    except OSError as exc:
        raise InstallError(
            f"Could not run {' '.join(str(p) for p in cmd)}: {exc}"
        ) from exc
    if check and result.returncode != 0:
        output = (result.stdout or "") if capture else ""
        raise InstallError(
            f"Command failed ({result.returncode}): {' '.join(str(p) for p in cmd)}\n{output[-2000:]}"
        )
    return result


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, target: Path, *, sha256: str | None = None, timeout: float = 120.0) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": f"JarvisPilot/{VERSION}"})
    say(f"  downloading {url}")
    fd, part_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".part", dir=str(target.parent)
    )
    part = Path(part_name)
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as handle, urllib.request.urlopen(request, timeout=timeout) as response:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            last_report = 0.0
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                handle.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                now = time.monotonic()
                if now - last_report > 1.0:
                    last_report = now
                    if total:
                        say(f"    {done / 1048576:.1f} / {total / 1048576:.1f} MB")
                    else:
                        say(f"    {done / 1048576:.1f} MB")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if total and done != total:
            raise InstallError(f"Download incomplete: {done} of {total} bytes")
        if done < 1024:
            raise InstallError("Downloaded file is unexpectedly small.")
        if sha256:
            expected = str(sha256).strip().lower()
            actual = digest.hexdigest().lower()
            if actual != expected:
                raise InstallError(
                    f"Checksum mismatch for {target.name}: expected {expected[:16]}..., got {actual[:16]}..."
                )
        os.replace(part, target)
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _safe_tar_members(tar: tarfile.TarFile, destination: Path) -> list[tarfile.TarInfo]:
    root = destination.resolve()
    members = tar.getmembers()
    if len(members) > _MAX_TAR_MEMBERS:
        raise InstallError(f"Upstream archive has too many entries ({len(members)}).")
    total = 0
    safe: list[tarfile.TarInfo] = []
    for member in members:
        raw_name = str(member.name).replace("\\", "/")
        if raw_name.startswith("/") or (len(raw_name) >= 2 and raw_name[1] == ":"):
            raise InstallError(f"Upstream archive contains an absolute path: {member.name}")
        parts = [part for part in raw_name.split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            raise InstallError(f"Upstream archive contains an unsafe path: {member.name}")
        if not (member.isfile() or member.isdir()):
            raise InstallError(f"Upstream archive contains an unsupported link or device: {member.name}")
        resolved = root.joinpath(*parts).resolve()
        if resolved != root and root not in resolved.parents:
            raise InstallError(f"Upstream archive entry escapes the destination: {member.name}")
        size = max(0, int(member.size or 0))
        total += size
        if total > _MAX_TAR_BYTES:
            raise InstallError("Upstream archive expands beyond the size limit.")
        safe.append(member)
    return safe


def extract_tarball(archive: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = _safe_tar_members(tar, destination)
            if hasattr(tarfile, "data_filter"):
                tar.extractall(destination, members=members, filter="data")
            else:  # Python < 3.12
                tar.extractall(destination, members=members)
    except InstallError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise InstallError(f"Could not extract upstream archive: {exc}") from exc
    roots = [p for p in destination.iterdir() if p.is_dir() and p.name.startswith("OpenJarvis-")]
    if not roots:
        raise InstallError(f"Unexpected upstream archive layout in {archive}")
    return roots[0]


def copy_tree(source: Path, destination: Path, *, skip: set[str] | None = None) -> int:
    skip = skip or set()
    destination.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in source.iterdir():
        if item.name in skip or item.name == "__pycache__":
            continue
        target = destination / item.name
        if item.is_dir():
            copied += copy_tree(item, target, skip=skip)
        else:
            shutil.copy2(item, target)
            copied += 1
    return copied


def apply_overlay(upstream_dir: Path) -> int:
    overlay = REPO / "overlay" / "src" / "openjarvis"
    target = upstream_dir / "src" / "openjarvis"
    if not overlay.is_dir():
        raise InstallError(f"Overlay folder missing: {overlay}")
    copied = 0
    for source in overlay.rglob("*"):
        if not source.is_file():
            continue
        destination = target / source.relative_to(overlay)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied += 1
    return copied


# ---------------------------------------------------------------------------
# hardware detection
# ---------------------------------------------------------------------------


@dataclass
class Specs:
    gpu_name: str = "none"
    vram_gb: float = 0.0
    gpu_source: str = "none"
    gpu_note: str = ""
    ram_gb: float = 0.0
    cpu: str = "unknown"
    disk_free_gb: float = 0.0
    uv: str = ""
    ollama: str = ""
    ollama_running: bool = False


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def total_ram_gb() -> float:
    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0.0
        return round(status.ullTotalPhys / 1024**3, 1)
    except Exception:
        return 0.0


def cpu_name() -> str:
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        )
        name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
        winreg.CloseKey(key)
        return str(name).strip()
    except Exception:
        return platform.processor() or platform.uname().processor or "unknown"


def parse_nvidia_smi(text: str) -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            memory_mb = float(parts[1])
        except ValueError:
            continue
        if memory_mb <= 0:
            continue
        gpus.append({"name": parts[0], "vram_gb": round(memory_mb / 1024, 1)})
    return gpus


def detect_gpu() -> tuple[str, float, str, str]:
    """Return (name, vram_gb, source, note)."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode == 0:
            gpus = parse_nvidia_smi(result.stdout)
            if gpus:
                best = max(gpus, key=lambda gpu: gpu["vram_gb"])
                return best["name"], best["vram_gb"], "nvidia-smi", ""
    except Exception:
        pass
    # Fallback: WMI is only informational. Without nvidia-smi the NVIDIA
    # driver is missing, so Ollama would run on the CPU anyway.
    try:
        script = (
            "Get-CimInstance Win32_VideoController | "
            "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode == 0 and result.stdout.strip():
            payload = json.loads(result.stdout)
            entries = payload if isinstance(payload, list) else [payload]
            for entry in entries:
                name = str(entry.get("Name") or "")
                if "nvidia" in name.lower():
                    return (
                        name,
                        0.0,
                        "wmi",
                        "nvidia-smi not found - install the NVIDIA driver for GPU acceleration",
                    )
    except Exception:
        pass
    return "none", 0.0, "none", ""


def find_ollama() -> str:
    candidates = [
        shutil.which("ollama"),
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"),
        r"C:\Program Files\Ollama\ollama.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)
    return ""


def ollama_up() -> bool:
    try:
        with urllib.request.urlopen(f"{OLLAMA_API}/api/tags", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def ollama_version(exe: str) -> str:
    if not exe:
        return ""
    try:
        result = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return (result.stdout or result.stderr or "").strip().splitlines()[0]
    except Exception:
        return ""


def detect_specs(root: Path) -> Specs:
    gpu_name, vram_gb, gpu_source, gpu_note = detect_gpu()
    uv = shutil.which("uv") or ""
    ollama = find_ollama()
    try:
        disk = shutil.disk_usage(root.anchor or str(root))
        free_gb = round(disk.free / 1024**3, 1)
    except Exception:
        free_gb = 0.0
    return Specs(
        gpu_name=gpu_name,
        vram_gb=vram_gb,
        gpu_source=gpu_source,
        gpu_note=gpu_note,
        ram_gb=total_ram_gb(),
        cpu=cpu_name(),
        disk_free_gb=free_gb,
        uv=uv,
        ollama=ollama,
        ollama_running=ollama_up(),
    )


# ---------------------------------------------------------------------------
# model tiers
# ---------------------------------------------------------------------------


def choose_tier(vram_gb: float) -> dict[str, Any]:
    for tier in MODELS["tiers"]:
        if tier["vram_min"] <= vram_gb <= tier["vram_max"]:
            return tier
    return MODELS["tiers"][-1]


def recommended_mode(tier: dict[str, Any], vram_gb: float, ram_gb: float) -> str:
    if tier["mode"] == "single":
        return "single"
    rules = MODELS["recommend"]
    if ram_gb and ram_gb < rules["single_if_ram_below_gb"]:
        return "single"
    if vram_gb >= rules["dual_min_vram_gb"] and ram_gb >= rules["dual_min_ram_gb"]:
        return "dual"
    # For 4-7 GB GPUs, offer the medium (4B) model as a faster alternative
    if 4 <= vram_gb < 8:
        return "4b"
    return "single"


def models_for(mode: str, light: str | None = None, big: str | None = None) -> tuple[str, str]:
    if mode == "custom":
        return light or MODELS["models"]["light"]["tag"], big or light or MODELS["models"]["light"]["tag"]
    light_tag = MODELS["models"]["light"]["tag"]
    if mode == "4b":
        medium_tag = MODELS["models"]["medium"]["tag"]
        return medium_tag, medium_tag
    if mode == "dual":
        return light_tag, MODELS["models"]["big"]["tag"]
    return light_tag, light_tag


def models_for_vision(mode: str) -> str:
    """Get vision model for a given mode."""
    if mode in {"4b", "custom"}:
        return MODELS["models"]["light"]["tag"]
    return MODELS["models"]["vision"]["tag"]


@dataclass
class Plan:
    specs: Specs
    tier: dict[str, Any]
    recommended: str
    mode: str
    light: str
    big: str
    vision: str
    root: Path
    config_home: Path
    estimated_disk_gb: float

    @property
    def models(self) -> list[str]:
        if self.mode == "single" or not self.big or self.big == self.light:
            return [self.light]
        return [self.light, self.big]


def default_config_home() -> Path:
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    if home:
        return Path(home).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "openjarvis"
    return Path.home() / ".openjarvis"


def build_plan(
    args: argparse.Namespace,
    specs: Specs,
    mode: str | None = None,
    custom_light: str | None = None,
    custom_big: str | None = None,
    custom_vision: str | None = None,
) -> Plan:
    tier = choose_tier(specs.vram_gb)
    recommended = recommended_mode(tier, specs.vram_gb, specs.ram_gb)
    if mode is None:
        mode = args.models if args.models != "auto" else recommended
    light, big = models_for(mode, custom_light, custom_big)
    models_gb = sum(
        MODELS["models"][key]["download_gb"]
        for key in ("light", "medium", "big")
        if MODELS["models"][key]["tag"] in {light, big}
    )
    estimate = (0.0 if args.skip_deps else 5.0) + (0.0 if args.skip_models else models_gb) + 1.0
    root = Path(args.root).expanduser().resolve() if args.root else DEFAULT_ROOT
    config_home = Path(args.config_home).expanduser().resolve() if args.config_home else default_config_home()
    default_vision = (
        light
        if mode in {"4b", "custom"}
        else MODELS["models"]["vision"]["tag"]
    )
    return Plan(
        specs=specs,
        tier=tier,
        recommended=recommended,
        mode=mode,
        light=light,
        big=big,
        vision=custom_vision or default_vision,
        root=root,
        config_home=config_home,
        estimated_disk_gb=round(estimate, 1),
    )


def ask_mode(tier: dict[str, Any], recommended: str, specs: Specs) -> str:
    say()
    say(f"  GPU: {specs.gpu_name} ({specs.vram_gb:.1f} GB VRAM), RAM: {specs.ram_gb:.1f} GB")
    light_tag = MODELS['models']['light']['tag']
    medium_tag = MODELS['models']['medium']['tag']
    big_tag = MODELS['models']['big']['tag']
    say("  Which local model setup do you want?")
    say(f"    1) Dual   - {light_tag} + {big_tag}")
    say("               Fast everyday replies, 9B model only for hard tasks.")
    say(f"    2) Single - {light_tag} only")
    say("               Smallest download and lowest VRAM/RAM use.")
    if specs.vram_gb >= 4:
        say(f"    3) Medium - {medium_tag} + {medium_tag}")
        say("         Faster everyday replies than single 2B, cheaper than dual.")
        default = "4" if recommended == "4b" else 1
    elif tier['mode'] == "single":
        default = 2
    else:
        default = 1
    try:
        answer = input(f"  Choose 1-4 [default {default}]: ").strip()
    except EOFError:
        answer = ""
    if not answer:
        answer = str(default)
    return "custom" if answer == "3" else "dual" if answer == "1" else "4b" if answer == "2" else "single"


def ask_custom_models() -> tuple[str, str | None, str]:
    """Prompt the user for custom Ollama model tags.

    Returns (light_model, big_model_or_None, vision_model).
    """
    say()
    say("  Custom model setup")
    say("  Enter Ollama model tags (for example qwen3.5:2b, llama3.1:8b, etc.).")
    light = input("  Light model tag (everyday chat, tools, vision): ").strip()
    if not light:
        light = MODELS['models']['light']['tag']
        say(f"  Using default light model: {light}")
    big = input("  Big model tag (hard tasks; press Enter for none/single): ").strip()
    if not big:
        big = None
        say("  Single model mode.")
    else:
        say(f"  Dual model mode: {light} + {big}")
    vision = input(f"  Vision model tag [{light}]: ").strip()
    if not vision:
        vision = light
    return light, big, vision


def print_check(plan: Plan) -> None:
    specs = plan.specs
    say("Jarvis Pilot - system check")
    say("=" * 52)
    say(f"  OS        : {platform.platform()}")
    say(f"  CPU       : {specs.cpu}")
    say(f"  RAM       : {specs.ram_gb:.1f} GB")
    if specs.gpu_source == "nvidia-smi":
        say(f"  GPU       : {specs.gpu_name} ({specs.vram_gb:.1f} GB VRAM)")
    elif specs.gpu_source == "wmi":
        say(f"  GPU       : {specs.gpu_name} (driver missing)")
    else:
        say("  GPU       : none detected")
    if specs.gpu_note:
        say(f"              {specs.gpu_note}")
    say(f"  Disk free : {specs.disk_free_gb:.1f} GB")
    say(f"  uv        : {specs.uv or 'not installed (setup.ps1 installs it)'}")
    say(f"  Ollama    : {ollama_version(specs.ollama) or 'not installed'}"
        f"{' (running)' if specs.ollama_running else ''}")
    say("-" * 52)
    say(f"  Tier      : {plan.tier['label']}")
    say(f"  Recommend : {plan.recommended} - {' + '.join(models_for(plan.recommended))}")
    if plan.recommended == "dual":
        say("              2B: everyday chat, tools, vision; 9B: hard tasks only.")
    else:
        say("              2B: everyday chat, tools, and vision.")
    say(f"  Disk est. : ~{plan.estimated_disk_gb:.1f} GB (deps + models)")
    if plan.specs.disk_free_gb and plan.specs.disk_free_gb < plan.estimated_disk_gb:
        say("  WARNING   : free disk is below the estimate.")
    if plan.tier["note"]:
        say(f"  Note      : {plan.tier['note']}")
    say("=" * 52)


def print_plan(plan: Plan) -> None:
    say()
    say(f"  Install folder : {plan.root}")
    say(f"  Config folder  : {plan.config_home}")
    say(f"  Model setup    : {plan.mode} ({' + '.join(plan.models)})")
    say(f"  Vision model   : {plan.vision}")


# ---------------------------------------------------------------------------
# installation steps
# ---------------------------------------------------------------------------


def ensure_uv() -> str:
    uv = shutil.which("uv")
    if not uv:
        raise InstallError(
            "uv was not found. Run 'Install Jarvis.cmd' so the bootstrapper can install it."
        )
    return uv


def ensure_venv(root: Path) -> tuple[Path, Path]:
    venv = root / ".venv"
    python = venv / "Scripts" / "python.exe"
    pythonw = venv / "Scripts" / "pythonw.exe"
    if not python.exists():
        run(["uv", "venv", str(venv), "--python", "3.13"])
    if not python.exists():
        raise InstallError(f"Virtual environment was not created at {venv}")
    return python, pythonw


def install_python_packages(upstream_dir: Path, python: Path) -> None:
    env = os.environ.copy()
    env["SETUPTOOLS_SCM_PRETEND_VERSION"] = str(UPSTREAM["version"])
    run(["uv", "pip", "install", "--python", str(python), str(upstream_dir)], env=env)
    run(["uv", "pip", "install", "--python", str(python), *MODELS["runtime_deps"]])


def prepare_upstream(args: argparse.Namespace) -> Path:
    root = Path(args.root).expanduser().resolve() if args.root else DEFAULT_ROOT
    upstream_dir = root / "upstream"
    if (upstream_dir / "pyproject.toml").is_file() and not args.refresh_upstream:
        say(f"  reusing upstream checkout at {upstream_dir}")
    else:
        cache = Path(tempfile.gettempdir()) / "jarvis-install"
        cache.mkdir(parents=True, exist_ok=True)
        archive = cache / f"OpenJarvis-{UPSTREAM['commit']}.tar.gz"
        expected = str(UPSTREAM.get("sha256") or "").strip().lower()
        archive_ok = archive.is_file() and archive.stat().st_size >= 1024
        if archive_ok and expected and sha256_file(archive) != expected:
            say("  cached upstream archive failed checksum; downloading again")
            try:
                archive.unlink()
            except OSError:
                pass
            archive_ok = False
        if args.refresh_upstream or not archive_ok:
            url = f"https://codeload.github.com/{UPSTREAM['repo']}/tar.gz/{UPSTREAM['commit']}"
            download(url, archive, sha256=expected or None)
        extract_dir = cache / "extract"
        if extract_dir.exists():
            shutil.rmtree(extract_dir, ignore_errors=True)
        extracted = extract_tarball(archive, extract_dir)
        try:
            if upstream_dir.exists():
                shutil.rmtree(upstream_dir)
            shutil.copytree(extracted, upstream_dir)
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)
            try:
                archive.unlink()
                cache.rmdir()
            except OSError:
                pass
    copied = apply_overlay(upstream_dir)
    say(f"  applied {copied} Jarvis Pilot patch files")
    return upstream_dir


def install_scripts(root: Path, pythonw: Path) -> tuple[Path, Path]:
    app_dir = root / "app"
    wake_dir = root / "wake"
    app_count = copy_tree(REPO / "app", app_dir, skip={"__pycache__", "screen_captures"})
    wake_count = copy_tree(REPO / "wake", wake_dir, skip={"__pycache__"})
    say(f"  copied {app_count} app files and {wake_count} wake files")
    template = (REPO / "templates" / "start-jarvis-wake.cmd").read_text(encoding="utf-8")
    launcher = template.replace("__PYTHONW__", str(pythonw)).replace("__WAKE_DIR__", str(wake_dir))
    _atomic_write_text(wake_dir / "start-jarvis-wake.cmd", launcher.replace("\r\n", "\n").replace("\n", "\r\n"))
    shutil.copy2(REPO / "uninstall.ps1", root / "uninstall.ps1")
    return app_dir, wake_dir


def write_config(plan: Plan) -> Path:
    plan.config_home.mkdir(parents=True, exist_ok=True)
    config = plan.config_home / "config.toml"
    if config.exists():
        backup = config.with_name(f"config.toml.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(config, backup)
        say(f"  backed up existing config to {backup.name}")
    default_model = plan.big if plan.mode == "dual" else plan.light
    template = (REPO / "templates" / "config.toml").read_text(encoding="utf-8")
    _atomic_write_text(config, template.replace("__DEFAULT_MODEL__", default_model))
    say(f"  wrote {config}")
    return config


def set_user_env(name: str, value: str) -> None:
    script = "[Environment]::SetEnvironmentVariable('{}','{}','User')".format(
        name.replace("'", "''"), str(value).replace("'", "''")
    )
    run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], quiet=True)
    os.environ[name] = str(value)
    say(f"  {name}={value}")


def apply_environment(plan: Plan) -> None:
    for name, value in (
        ("JARVIS_WORKSPACE", plan.root / "app"),
        ("JARVIS_LIGHT_MODEL", plan.light),
        ("JARVIS_BIG_MODEL", plan.big),
        ("JARVIS_VISION_MODEL", plan.vision),
    ):
        set_user_env(name, str(value))


def run_optimizer(app_dir: Path, python: Path, *, write_env: bool, config_home: Path) -> None:
    cmd: list[Any] = [python, app_dir / "optimizer.py", "--apply"]
    if not write_env:
        cmd.append("--no-env")
    env = os.environ.copy()
    env["OPENJARVIS_HOME"] = str(config_home)
    try:
        result = run(cmd, cwd=app_dir, env=env, check=False, capture=True, timeout=180)
    except InstallError as exc:
        say(f"  warning: optimizer did not finish ({exc}); continuing")
        return
    if result.returncode == 0:
        say("  voice tuning applied")
    else:
        say("  warning: optimizer reported an issue (continuing)")
        say("  " + "\n  ".join((result.stdout or "").splitlines()[-4:]))


def ensure_ollama_running(ollama: str) -> bool:
    if ollama_up():
        return True
    if not ollama:
        return False
    subprocess.Popen(
        [ollama, "serve"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    for _ in range(60):
        if ollama_up():
            return True
        time.sleep(0.5)
    return False


def installed_models() -> set[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA_API}/api/tags", timeout=5) as response:
            payload = json.load(response)
        return {str(entry.get("name", "")) for entry in payload.get("models", [])}
    except Exception:
        return set()


def pull_models(plan: Plan) -> list[str]:
    ollama = find_ollama()
    if not ollama:
        raise InstallError("Ollama was not found after bootstrapping.")
    if not ensure_ollama_running(ollama):
        raise InstallError("Ollama did not start on http://127.0.0.1:11434.")
    present = installed_models()
    pulled: list[str] = []
    for tag in plan.models:
        if tag in present or tag.split(":")[0] in {name.split(":")[0] for name in present}:
            say(f"  {tag} already installed")
            continue
        say(f"  pulling {tag} (this can take a few minutes)")
        run([ollama, "pull", tag])
        pulled.append(tag)
    return pulled


def prefetch_assets(plan: Plan, python: Path, *, browser: bool) -> bool:
    cmd: list[Any] = [
        python,
        REPO / "installer" / "prefetch.py",
        "--whisper-model",
        "base",
        "--voice",
        "bm_george",
    ]
    if not browser:
        cmd.append("--skip-browser")
    try:
        result = run(cmd, cwd=REPO, check=False, capture=True, timeout=1800)
    except InstallError as exc:
        say(f"  warning: speech asset pre-download skipped ({exc})")
        return False
    output = (result.stdout or "").strip()
    if output:
        for line in output.splitlines()[-8:]:
            say("  " + line)
    if result.returncode != 0:
        say("  warning: some speech assets could not be pre-downloaded (they download on first use)")
    return result.returncode == 0


def run_tests(app_dir: Path, python: Path, *, full: bool, strict: bool) -> tuple[bool, str]:
    names = ["test_phase1", "test_phase2", "test_phase5"]
    if full:
        names = [
            "test_phase1", "test_phase2", "test_phase3", "test_phase4",
            "test_phase5", "test_settings", "test_discord_rpc",
        ]
    result = run(
        [python, "-m", "unittest", *names],
        cwd=app_dir,
        check=False,
        capture=True,
        timeout=1800 if full else 600,
    )
    output = (result.stdout or "").strip()
    tail = "\n".join(output.splitlines()[-5:])
    ok = result.returncode == 0
    if ok:
        say("  self-tests passed")
    else:
        say("  warning: self-tests reported failures")
        if strict:
            raise InstallError("Self-tests failed:\n" + output[-2000:])
    return ok, tail


def shortcut(link: Path, target: Path, *, arguments: str = "", workdir: Path | None = None,
             style: int = 1, description: str = "", icon: str = "") -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[Any] = [
        "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", HERE / "shortcut.ps1",
        "-Path", link, "-Target", target,
    ]
    if arguments:
        cmd += ["-Arguments", arguments]
    if workdir:
        cmd += ["-WorkingDirectory", workdir]
    cmd += ["-WindowStyle", style]
    if description:
        cmd += ["-Description", description]
    if icon:
        cmd += ["-IconLocation", icon]
    run(cmd, quiet=True)


def known_folder(name: str) -> Path:
    result = run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         f"[Environment]::GetFolderPath('{name}')"],
        capture=True,
        quiet=True,
    )
    return Path((result.stdout or "").strip())


def install_shortcuts(plan: Plan, *, autostart: bool, desktop: bool) -> None:
    wake = plan.root / "wake"
    app_dir = plan.root / "app"
    start_menu = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Jarvis Pilot"
    app_icon = app_dir / "assets" / "jarvis.ico"
    icon = str(app_icon if app_icon.is_file() else plan.root / ".venv" / "Scripts" / "pythonw.exe")
    shortcut(start_menu / "Jarvis.lnk", wake / "start-jarvis-wake.cmd",
             workdir=wake, style=7, description="Start Jarvis", icon=icon)
    shortcut(start_menu / "Stop Jarvis.lnk", wake / "stop-jarvis-wake.cmd",
             workdir=wake, style=7, description="Stop Jarvis", icon=icon)
    shortcut(start_menu / "Settings.lnk", plan.root / ".venv" / "Scripts" / "pythonw.exe",
             arguments=f'"{app_dir / "settings_app.py"}"',
             workdir=app_dir, style=7, description="Jarvis Pilot Settings", icon=icon)
    shortcut(start_menu / "Uninstall Jarvis Pilot.lnk", Path("powershell.exe"),
             arguments=f'-NoProfile -ExecutionPolicy Bypass -File "{plan.root / "uninstall.ps1"}"',
             description="Uninstall Jarvis Pilot", icon=icon)
    say(f"  Start Menu: {start_menu}")
    if desktop:
        desktop_dir = known_folder("Desktop")
        if desktop_dir.is_dir():
            shortcut(desktop_dir / "Jarvis.lnk", wake / "start-jarvis-wake.cmd",
                     workdir=wake, style=7, description="Start Jarvis", icon=icon)
            say(f"  Desktop: {desktop_dir / 'Jarvis.lnk'}")
    if autostart:
        startup = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        shortcut(startup / "Jarvis.lnk", wake / "start-jarvis-wake.cmd",
                 workdir=wake, style=7, description="Start Jarvis with Windows", icon=icon)
        say("  Starts with Windows")


def register_uninstall(plan: Plan) -> None:
    if os.name != "nt":
        return
    try:
        import winreg

        key = winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall\JarvisPilot",
        )
        display_icon = plan.root / "app" / "assets" / "jarvis.ico"
        if not display_icon.is_file():
            display_icon = plan.root / ".venv" / "Scripts" / "pythonw.exe"
        values = {
            "DisplayName": "Jarvis Pilot",
            "DisplayVersion": VERSION,
            "Publisher": "Jarvis Pilot contributors",
            "InstallLocation": str(plan.root),
            "DisplayIcon": str(display_icon),
            "UninstallString": f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{plan.root / "uninstall.ps1"}"',
            "QuietUninstallString": f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{plan.root / "uninstall.ps1"}" -Yes',
        }
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)
        winreg.CloseKey(key)
        say("  added to Windows Installed apps")
    except Exception:
        say("  warning: could not register the uninstaller (continuing)")


def write_marker(plan: Plan, *, test_ok: bool | None) -> None:
    marker = {
        "app": "Jarvis Pilot",
        "version": VERSION,
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(plan.root),
        "mode": plan.mode,
        "models": plan.models,
        "vision_model": plan.vision,
        "upstream": UPSTREAM,
        "config_home": str(plan.config_home),
        "tests_ok": test_ok,
    }
    _atomic_write_text(plan.root / ".jarvis-install.json", json.dumps(marker, indent=2))


def write_report(plan: Plan, *, pulled: list[str], test_ok: bool | None, test_tail: str) -> Path:
    test_status = "skipped" if test_ok is None else ("passed" if test_ok else "reported failures")
    lines = [
        "Jarvis Pilot install report",
        f"Installed: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"Install folder: {plan.root}",
        f"Config folder: {plan.config_home}",
        f"Mode: {plan.mode}",
        f"Models: {', '.join(plan.models)}",
        f"Vision: {plan.vision}",
        f"Downloaded now: {', '.join(pulled) if pulled else 'none (already present)'}",
        "",
        "Detected hardware:",
        f"  CPU: {plan.specs.cpu}",
        f"  RAM: {plan.specs.ram_gb:.1f} GB",
        f"  GPU: {plan.specs.gpu_name} ({plan.specs.vram_gb:.1f} GB VRAM)",
        f"  Disk free: {plan.specs.disk_free_gb:.1f} GB",
        "",
        f"Self-tests: {test_status}",
        test_tail,
        "",
        "Logs: wake\\jarvis-wake.log and wake\\jarvis-worker.log",
        "Uninstall: Start Menu > Jarvis Pilot > Uninstall Jarvis Pilot",
    ]
    path = plan.root / "install-report.txt"
    _atomic_write_text(path, "\n".join(lines) + "\n")
    return path


def print_summary(plan: Plan) -> None:
    say()
    say("=" * 52)
    say("  Jarvis Pilot is installed.")
    say("=" * 52)
    say(f"  Say: \"Hey Jarvis\"")
    say(f"  Start: Start Menu > Jarvis Pilot > Jarvis")
    say(f"  Logs : {plan.root / 'wake'}")
    say(f"  Models: {', '.join(plan.models)}")
    say("")
    say("  Try: \"open Discord\", \"set volume to 30\",")
    say("       \"press the Deafen button on Discord\", \"good night\"")
    say("=" * 52)


def install(plan: Plan, args: argparse.Namespace) -> int:
    total = 9
    root = plan.root
    step(1, total, "Preparing install folder")
    root.mkdir(parents=True, exist_ok=True)
    say(f"  {root}")

    step(2, total, "Downloading the pinned OpenJarvis base")
    if args.skip_deps:
        say("  skipped (--skip-deps)")
        upstream_dir = root / "upstream"
    else:
        ensure_uv()
        upstream_dir = prepare_upstream(args)

    step(3, total, "Creating the Python environment")
    if args.skip_deps:
        python = root / ".venv" / "Scripts" / "python.exe"
        pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
        say("  skipped (--skip-deps)")
    else:
        python, pythonw = ensure_venv(root)
        say(f"  {python}")

    step(4, total, "Installing Python packages")
    if args.skip_deps:
        say("  skipped (--skip-deps)")
    else:
        install_python_packages(upstream_dir, python)

    step(5, total, "Installing app and wake scripts")
    app_dir, wake_dir = install_scripts(root, pythonw)

    step(6, total, "Writing configuration")
    write_config(plan)
    if not args.no_env:
        apply_environment(plan)
    if args.skip_deps:
        say("  optimizer tuning skipped (--skip-deps)")
    else:
        run_optimizer(app_dir, python, write_env=not args.no_env, config_home=plan.config_home)

    step(7, total, "Downloading local models")
    if args.skip_models:
        pulled: list[str] = []
        say("  skipped (--skip-models)")
    else:
        pulled = pull_models(plan)

    step(8, total, "Pre-downloading speech assets")
    if args.skip_prefetch or args.skip_deps:
        say("  skipped")
    else:
        prefetch_assets(plan, python, browser=not args.no_browser)

    step(9, total, "Self-tests and shortcuts")
    test_ok: bool | None = None
    test_tail = "skipped"
    if not args.skip_tests and not args.skip_deps:
        test_ok, test_tail = run_tests(app_dir, python, full=args.full_tests, strict=args.strict_tests)
    else:
        say("  self-tests skipped")
    if not args.no_shortcuts:
        install_shortcuts(
            plan,
            autostart=not args.no_autostart and ask_yes_no("Start Jarvis with Windows?", True),
            desktop=not args.no_desktop,
        )
    else:
        say("  shortcuts skipped")
    if not args.no_registry:
        register_uninstall(plan)

    write_marker(plan, test_ok=test_ok)
    report = write_report(plan, pulled=pulled, test_ok=test_ok, test_tail=test_tail)
    say(f"  report: {report}")
    print_summary(plan)
    return 0


def ask_yes_no(question: str, default: bool) -> bool:
    if not sys.stdin.isatty():
        return default
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"  {question} {suffix} ").strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in {"y", "yes"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install Jarvis Pilot.")
    parser.add_argument("--check", action="store_true", help="report specs and exit")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and exit")
    parser.add_argument("--yes", action="store_true", help="accept the recommended choices")
    parser.add_argument("--models", choices=["auto", "single", "dual", "custom"], default="auto")
    parser.add_argument("--root", default="", help="install folder (default: %%LOCALAPPDATA%%\\Jarvis)")
    parser.add_argument("--config-home", default="", help="config folder (default: ~/.openjarvis)")
    parser.add_argument("--skip-models", action="store_true")
    parser.add_argument("--skip-deps", action="store_true", help="skip the venv and package install (testing)")
    parser.add_argument("--skip-prefetch", action="store_true")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--full-tests", action="store_true")
    parser.add_argument("--strict-tests", action="store_true")
    parser.add_argument("--no-env", action="store_true", help="do not write user environment variables")
    parser.add_argument("--no-shortcuts", action="store_true")
    parser.add_argument("--no-autostart", action="store_true")
    parser.add_argument("--no-desktop", action="store_true")
    parser.add_argument("--no-registry", action="store_true")
    parser.add_argument("--no-browser", action="store_true", help="skip the Playwright browser download")
    parser.add_argument("--refresh-upstream", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        say("Jarvis Pilot currently installs on Windows only.")
        return 2
    args = parse_args(argv)
    try:
        root = Path(args.root).expanduser().resolve() if args.root else DEFAULT_ROOT
        specs = detect_specs(root)
        plan = build_plan(args, specs)
        if args.check:
            print_check(plan)
            return 0
        print_check(plan)
        chosen = None
        custom_light = custom_big = custom_vision = None
        if (
            args.models == "auto"
            and plan.tier["mode"] == "ask"
            and not args.yes
            and sys.stdin.isatty()
        ):
            chosen = ask_mode(plan.tier, plan.recommended, specs)
            if chosen == "custom":
                custom_light, custom_big, custom_vision = ask_custom_models()
        if chosen:
            plan = build_plan(
                args,
                specs,
                mode=chosen,
                custom_light=custom_light,
                custom_big=custom_big,
                custom_vision=custom_vision,
            )
        print_plan(plan)
        if plan.mode == "dual" and plan.specs.vram_gb < 8:
            say()
            say("  WARNING: dual mode on under 8 GB VRAM may spill to system RAM and be slow.")
        if (
            plan.specs.disk_free_gb
            and plan.specs.disk_free_gb < plan.estimated_disk_gb
            and not (args.skip_deps or args.skip_models)
        ):
            message = (
                f"Not enough free disk: {plan.specs.disk_free_gb:.1f} GB free, "
                f"about {plan.estimated_disk_gb:.1f} GB needed."
            )
            if not args.dry_run:
                raise InstallError(message)
            say()
            say(f"  WARNING: {message}")
        if args.dry_run:
            say()
            say("  Dry run: no changes made.")
            return 0
        return install(plan, args)
    except InstallError as exc:
        say()
        say(f"ERROR: {exc}")
        log = REPO / "installer-error.log"
        log.write_text(traceback.format_exc(), encoding="utf-8")
        say(f"Details written to {log}")
        return 1
    except KeyboardInterrupt:
        say()
        say("Cancelled.")
        return 130
    except Exception as exc:  # pragma: no cover - unexpected environment failure
        say()
        say(f"UNEXPECTED ERROR: {exc}")
        log = REPO / "installer-error.log"
        log.write_text(traceback.format_exc(), encoding="utf-8")
        say(f"Details written to {log}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
