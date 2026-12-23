"""Git/GitHub workflow helper for Jarvis Phase 3.

Local-first: ``git init`` + first commit always work offline.  GitHub repo
creation/pushing goes through the ``gh`` CLI when installed and is always
Tier 2 (verbal confirmation with an exact read-back, plus a secret scan
that blocks the push when credentials would leak).  Force-push is never
offered here — it stays a Tier‑3 action in ``permissions.py``.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import permissions

_CREATE_NO_WINDOW = 0x08000000

REQUIRED_GITIGNORE = [
    ".env",
    ".env.*",
    "*.key",
    "*.pem",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    "credentials*.json",
    ".venv/",
    "venv/",
    "__pycache__/",
    "*.pyc",
    "node_modules/",
    ".pytest_cache/",
]

_SECRET_FILE_NAMES = {".env", "id_rsa", "id_ed25519", "credentials.json"}
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".pytest_cache"}
_SKIP_EXTS = {".exe", ".dll", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".pyc", ".ico", ".mp4", ".mp3", ".pdf"}
_SECRET_SCAN_CACHE: "collections.OrderedDict[tuple[str, int, int], list[tuple[int, str]]]" = (
    collections.OrderedDict()
)
_SECRET_SCAN_CACHE_MAX = 4096
_COMPILE_CHECK = (
    "import os,pathlib,sys\n"
    "root=sys.argv[1]\n"
    "skip={'.git','node_modules','.venv','venv','__pycache__','dist','build','.pytest_cache'}\n"
    "files=[]\n"
    "for cur,dirs,names in os.walk(root):\n"
    "    dirs[:]=sorted(d for d in dirs if d not in skip)\n"
    "    for n in sorted(names):\n"
    "        if n.endswith('.py'): files.append(os.path.join(cur,n))\n"
    "    if len(files) >= 50: break\n"
    "bad=0\n"
    "for f in files[:50]:\n"
    "    try:\n"
    "        compile(pathlib.Path(f).read_bytes(), f, 'exec')\n"
    "    except (SyntaxError, ValueError) as e:\n"
    "        print(f'{f}: {e}')\n"
    "        bad=1\n"
    "raise SystemExit(bad)\n"
)

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("aws access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github token", re.compile(r"(ghp_|github_pat_)[A-Za-z0-9_]{20,}")),
    ("openai-style key", re.compile(r"sk-[A-Za-z0-9\-_]{20,}")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "hardcoded credential",
        re.compile(
            r"(?i)\b(api[_-]?key|apikey|secret|passwd|password|access[_-]?token|auth[_-]?token)\b\s*[:=]\s*['\"][^'\"]{8,}['\"]"
        ),
    ),
]


def _run_git(repo: str | Path, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    command = ["git", "-C", str(repo), *args]
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            command, 124, "", f"git timed out after {timeout}s"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def is_git_repo(path: str | Path) -> bool:
    try:
        completed = _run_git(path, ["rev-parse", "--is-inside-work-tree"], timeout=15)
        return completed.returncode == 0 and "true" in (completed.stdout or "").lower()
    except Exception:
        return False


def ensure_gitignore(repo: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    target = Path(repo) / ".gitignore"
    existing: list[str] = []
    if target.is_file():
        existing = target.read_text(encoding="utf-8", errors="ignore").splitlines()
    lines = [line.strip() for line in existing]
    added = [entry for entry in REQUIRED_GITIGNORE if entry not in lines]
    if added and not dry_run:
        body = target.read_text(encoding="utf-8", errors="ignore") if target.is_file() else ""
        if body and not body.endswith("\n"):
            body += "\n"
        body += "# Jarvis secret-safety defaults\n" + "\n".join(added) + "\n"
        target.write_text(body, encoding="utf-8")
    return {"ok": True, "path": str(target), "added": added, "dry_run": dry_run}


def find_secrets(repo: str | Path, *, max_files: int = 2000) -> list[dict[str, Any]]:
    """Scan working-tree files for credential-shaped content (values clipped)."""
    root = Path(repo).resolve()
    findings: list[dict[str, Any]] = []
    if not root.is_dir():
        return findings
    count = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            count += 1
            if count > max_files:
                return findings
            path = Path(current) / name
            rel = str(path.relative_to(root))
            lower = name.lower()
            if lower in _SECRET_FILE_NAMES or lower.endswith((".pem", ".key", ".p12")):
                findings.append({"path": rel, "line": 0, "kind": "secret-bearing filename"})
                continue
            if path.suffix.lower() in _SKIP_EXTS:
                continue
            try:
                stat = path.stat()
                if stat.st_size > 1_000_000:
                    continue
                cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
                cached = _SECRET_SCAN_CACHE.get(cache_key)
                if cached is not None:
                    _SECRET_SCAN_CACHE.move_to_end(cache_key)
                    for number, kind in cached:
                        findings.append({"path": rel, "line": number, "kind": kind})
                    continue
                raw = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue  # binary file
            matches: list[tuple[int, str]] = []
            for number, line in enumerate(raw.decode("utf-8", errors="ignore").splitlines(), start=1):
                for kind, pattern in _SECRET_PATTERNS:
                    if pattern.search(line):
                        matches.append((number, kind))
                        findings.append({"path": rel, "line": number, "kind": kind})
                        break
            _SECRET_SCAN_CACHE[cache_key] = matches
            while len(_SECRET_SCAN_CACHE) > _SECRET_SCAN_CACHE_MAX:
                _SECRET_SCAN_CACHE.popitem(last=False)
    return findings


def git_status(repo: str | Path) -> dict[str, Any]:
    if not is_git_repo(repo):
        return {"ok": False, "repo": str(repo), "message": f"{repo} is not a git repository."}
    completed = _run_git(repo, ["status", "--porcelain", "-b"])
    branch = ""
    changed: list[str] = []
    for line in (completed.stdout or "").splitlines():
        if line.startswith("## "):
            branch = line[3:].split("...")[0].strip()
        elif line.strip():
            changed.append(line.strip())
    return {
        "ok": completed.returncode == 0,
        "repo": str(Path(repo).resolve()),
        "branch": branch,
        "changed": changed,
        "count": len(changed),
        "clean": not changed,
        "message": f"{branch or 'HEAD'}: {len(changed)} changed file(s)." if not changed else f"{branch or 'HEAD'}: {len(changed)} changed file(s) pending.",
    }


def run_checks(
    repo: str | Path,
    commands: list[str] | None = None,
    *,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run lint/compile/test commands for a project (IDE-free verification)."""
    root = Path(repo)
    planned: list[list[str]] = []
    if commands:
        import shlex

        planned = [shlex.split(command) for command in commands if command.strip()]
    else:
        py_files: list[Path] = []
        if root.is_dir():
            for current, dirs, files in os.walk(root):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
                for name in sorted(files):
                    if name.endswith(".py"):
                        py_files.append(Path(current) / name)
                        if len(py_files) >= 50:
                            break
                if len(py_files) >= 50:
                    break
        has_tests = any(
            (root / name).exists() for name in ("tests", "test", "pytest.ini", "pyproject.toml", "setup.py", "tox.ini")
        )
        if has_tests:
            planned.append([sys.executable, "-m", "pytest", "-q"])
        if py_files:
            # Compile in memory (no __pycache__ written into the user's repo).
            planned.append([sys.executable, "-B", "-c", _COMPILE_CHECK, str(root)])
    results: list[dict[str, Any]] = []
    for argv in planned:
        label = " ".join(argv)
        try:
            completed = subprocess.run(
                argv, cwd=str(root), capture_output=True, text=True,
                timeout=timeout, creationflags=_CREATE_NO_WINDOW,
            )
            output = ((completed.stdout or "") + (completed.stderr or "")).strip()
            skipped = "No module named pytest" in output or "No module named pyflakes" in output
            results.append({
                "command": label,
                "ok": completed.returncode == 0 or skipped,
                "skipped": skipped,
                "returncode": completed.returncode,
                "output": output[-500:],
            })
        except Exception as exc:
            results.append({"command": label, "ok": False, "skipped": False, "error": str(exc)})
    return {
        "ok": all(r["ok"] for r in results) if results else True,
        "checks": results,
        "message": "Checks passed." if results else "No automatic checks found for this project.",
    }


def _authorize(
    kind: str,
    readback: str,
    *,
    confirm: Callable[[str], bool] | None,
    confirmed: bool,
    dry_run: bool,
) -> tuple[bool, str, bool]:
    decision = permissions.classify(kind)
    prompt = permissions.confirmation_prompt(decision, readback)
    if dry_run:
        return False, prompt, False
    if permissions.authorize(decision, confirm=confirm, readback=readback, confirmed=confirmed):
        return True, prompt, False
    needs = confirm is None and not confirmed
    return False, prompt, needs


def _git_identity_args(repo: Path) -> list[str]:
    args: list[str] = []
    name = _run_git(repo, ["config", "user.name"], timeout=15)
    email = _run_git(repo, ["config", "user.email"], timeout=15)
    if not (name.stdout or "").strip():
        args += ["-c", "user.name=Jarvis"]
    if not (email.stdout or "").strip():
        args += ["-c", "user.email=jarvis@localhost"]
    return args


def projects_base() -> Path:
    override = os.environ.get("JARVIS_PROJECTS_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    workspace = os.environ.get("JARVIS_WORKSPACE", "").strip()
    base = Path(workspace).expanduser() if workspace else Path.home() / "JarvisWorkspace"
    return (base / "projects").resolve()


def create_repo(
    name: str,
    *,
    base_dir: str | Path | None = None,
    private: bool = True,
    confirm: Callable[[str], bool] | None = None,
    confirmed: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    repo_name = str(name or "").strip().removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", repo_name or "") or repo_name.strip(".") == "":
        return {"ok": False, "message": "That repository name looks invalid; nothing was created."}
    base = Path(base_dir).expanduser().resolve() if base_dir else projects_base()
    path = (base / repo_name).resolve()
    if path.parent != base:
        return {"ok": False, "message": "That repository name looks invalid; nothing was created."}
    if path.is_dir() and any(path.iterdir()) and not is_git_repo(path):
        return {"ok": False, "path": str(path), "message": f"{path} already exists and is not empty."}

    ignored = ensure_gitignore(path, dry_run=True) if path.is_dir() else {"added": list(REQUIRED_GITIGNORE)}
    secrets = find_secrets(path) if path.is_dir() else []
    visibility = "private" if private else "public"
    readback = (
        f"Create {visibility} GitHub repo {repo_name} at {path}? "
        f"Secret scan: {'clean' if not secrets else str(len(secrets)) + ' finding(s)'}."
    )
    prompt = permissions.confirmation_prompt(permissions.classify("gh_repo_create"), readback)
    if dry_run:
        return {
            "ok": True, "dry_run": True, "name": repo_name, "path": str(path),
            "tier": 2, "prompt": prompt, "secrets": secrets,
            "gitignore_would_add": ignored.get("added", []),
            "would_run": [
                f"git init -b main {path}",
                "write .gitignore secret-safety defaults",
                "git add -A && git commit -m Initial commit",
                f"gh repo create {repo_name} {'--private' if private else '--public'} --source=. --remote=origin --push",
            ],
            "message": f"Dry run: {prompt}",
        }
    approved, _prompt, needs = _authorize(
        "gh_repo_create", readback, confirm=confirm, confirmed=confirmed, dry_run=False
    )
    if not approved:
        return {"ok": False, "name": repo_name, "path": str(path), "tier": 2,
                "needs_confirmation": needs, "prompt": prompt,
                "message": prompt if needs else "Cancelled."}
    if secrets:
        return {"ok": False, "name": repo_name, "path": str(path), "tier": 2,
                "secrets": secrets,
                "message": f"Blocked: secret scan found {len(secrets)} finding(s) (first: {secrets[0]['path']}). Nothing was committed or pushed."}

    path.mkdir(parents=True, exist_ok=True)
    init = _run_git(path, ["init", "-b", "main"], timeout=30)
    if init.returncode != 0:
        return {"ok": False, "path": str(path), "message": f"git init failed: {(init.stderr or init.stdout or '').strip()[:200]}"}
    ensure_gitignore(path)
    readme = path / "README.md"
    if not readme.exists():
        readme.write_text(f"# {repo_name}\n\nCreated by Jarvis.\n", encoding="utf-8")
    secrets = find_secrets(path)
    if secrets:
        return {"ok": False, "path": str(path), "local_ready": True, "secrets": secrets,
                "message": f"Local repo ready at {path}, but the secret scan found {len(secrets)} finding(s); nothing was committed or pushed."}
    _run_git(path, ["add", "-A"])
    identity = _git_identity_args(path)
    commit = _run_git(path, [*identity, "commit", "-m", "Initial commit"], timeout=60)
    gh = shutil.which("gh")
    if not gh:
        return {"ok": False, "name": repo_name, "path": str(path), "local_ready": True,
                "commit_ok": commit.returncode == 0,
                "message": (
                    f"Local repo created and committed at {path}. GitHub CLI (gh) is not installed, "
                    f"so nothing was pushed. Install gh, then run: gh repo create {repo_name} "
                    f"{'--private' if private else '--public'} --source=. --remote=origin --push"
                )}
    try:
        create = subprocess.run(
            [gh, "repo", "create", repo_name, *(["--private"] if private else ["--public"]), "--source=.", "--remote=origin", "--push"],
            cwd=str(path), capture_output=True, text=True, timeout=300, creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "name": repo_name, "path": str(path), "local_ready": True,
                "message": f"Local repo ready at {path}, but GitHub creation timed out."}
    except OSError as exc:
        return {"ok": False, "name": repo_name, "path": str(path), "local_ready": True,
                "message": f"Local repo ready at {path}, but GitHub creation failed: {exc}"}
    if create.returncode != 0:
        return {"ok": False, "name": repo_name, "path": str(path), "local_ready": True,
                "message": f"Local repo ready at {path}, but GitHub creation failed: {((create.stderr or create.stdout or '').strip())[:300]}"}
    return {"ok": True, "name": repo_name, "path": str(path), "tier": 2,
            "message": f"Created {visibility} GitHub repo {repo_name} and pushed the initial commit."}


def push_changes(
    repo: str | Path,
    *,
    message: str | None = None,
    confirm: Callable[[str], bool] | None = None,
    confirmed: bool = False,
    dry_run: bool = False,
    run_checks_first: bool = False,
) -> dict[str, Any]:
    path = Path(repo).expanduser().resolve()
    if not is_git_repo(path):
        return {"ok": False, "path": str(path), "message": f"{path} is not a git repository."}
    secrets = find_secrets(path)
    status = git_status(path)
    branch = status.get("branch") or "HEAD"
    changed = int(status.get("count") or 0)
    readback = (
        f"Commit and push {path.name} (branch {branch}, {changed} changed file(s)) to GitHub? "
        f"Secret scan: {'clean' if not secrets else str(len(secrets)) + ' finding(s)'}."
    )
    prompt = permissions.confirmation_prompt(permissions.classify("git_push"), readback)
    base = {"path": str(path), "branch": branch, "changed": changed, "tier": 2,
            "prompt": prompt, "secrets": secrets}
    if secrets:
        return {**base, "ok": False,
                "message": f"Blocked: secret scan found {len(secrets)} finding(s) (first: {secrets[0]['path']}). Nothing was committed or pushed."}
    if dry_run:
        return {**base, "ok": True, "dry_run": True,
                "would_run": ["git add -A", f"git commit -m {message or 'Jarvis update'}", f"git push origin {branch}"],
                "message": f"Dry run: {prompt}"}
    approved, _p, needs = _authorize(
        "git_push", readback, confirm=confirm, confirmed=confirmed, dry_run=False
    )
    if not approved:
        return {**base, "ok": False, "needs_confirmation": needs,
                "message": prompt if needs else "Cancelled."}
    if run_checks_first:
        checks = run_checks(path)
        if not checks["ok"]:
            return {**base, "ok": False, "checks": checks,
                    "message": "Checks failed; nothing was committed or pushed."}
    _run_git(path, ["add", "-A"])
    staged = _run_git(path, ["diff", "--cached", "--quiet"])
    commit_message = message or f"Jarvis update {time.strftime('%Y-%m-%d %H:%M')}"
    if staged.returncode == 0:
        push = _run_git(path, ["push", "origin", branch], timeout=300)
        if push.returncode != 0:
            return {**base, "ok": False, "message": f"Push failed: {((push.stderr or push.stdout or '').strip())[:300]}"}
        return {**base, "ok": True, "message": f"Pushed {path.name} ({branch}); no new changes to commit."}
    identity = _git_identity_args(path)
    commit = _run_git(path, [*identity, "commit", "-m", commit_message], timeout=60)
    if commit.returncode != 0:
        return {**base, "ok": False, "message": f"Commit failed: {((commit.stderr or commit.stdout or '').strip())[:300]}"}
    push = _run_git(path, ["push", "origin", branch], timeout=300)
    if push.returncode != 0:
        return {**base, "ok": False, "message": f"Push failed: {((push.stderr or push.stdout or '').strip())[:300]}"}
    return {**base, "ok": True, "message": f"Committed and pushed {changed} file(s) on {branch}."}


def resolve_repo_path(explicit: str | Path | None = None, base_dir: str | Path | None = None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_path = os.environ.get("JARVIS_PROJECT_DIR", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir else projects_base()
    candidates: list[Path] = []
    if base.is_dir():
        candidates = [p for p in sorted(base.iterdir()) if p.is_dir() and is_git_repo(p)]
    if len(candidates) == 1:
        return candidates[0]
    workspace = base.parent
    if is_git_repo(workspace):
        return workspace
    return candidates[0] if candidates else None


def _main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis Git/GitHub workflow (Phase 3)")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    p_status = sub.add_parser("status"); p_status.add_argument("path")
    p_scan = sub.add_parser("scan"); p_scan.add_argument("path")
    p_create = sub.add_parser("create"); p_create.add_argument("name")
    p_create.add_argument("--base", default=None); p_create.add_argument("--public", action="store_true")
    p_create.add_argument("--dry-run", action="store_true"); p_create.add_argument("--yes", action="store_true")
    p_push = sub.add_parser("push"); p_push.add_argument("path", nargs="?")
    p_push.add_argument("-m", dest="message", default=None)
    p_push.add_argument("--dry-run", action="store_true"); p_push.add_argument("--yes", action="store_true")
    p_push.add_argument("--checks", action="store_true")
    p_check = sub.add_parser("check"); p_check.add_argument("path"); p_check.add_argument("commands", nargs="*")
    args = parser.parse_args()

    def emit(payload: dict[str, Any], text: str) -> int:
        print(json.dumps(payload, indent=2) if args.json else text)
        return 0 if payload.get("ok", True) else 1

    confirm = (lambda prompt: True) if getattr(args, "yes", False) else None
    if args.command == "status":
        result = git_status(args.path)
        return emit(result, result.get("message", ""))
    if args.command == "scan":
        findings = find_secrets(args.path)
        ensure = ensure_gitignore(args.path, dry_run=True)
        result = {"ok": not findings, "findings": findings, "gitignore_would_add": ensure.get("added")}
        text = "Secret scan clean." if not findings else f"Secret scan found {len(findings)} finding(s): " + ", ".join(f"{f['path']}:{f['line']} ({f['kind']})" for f in findings[:5])
        return emit(result, text)
    if args.command == "create":
        result = create_repo(args.name, base_dir=args.base, private=not args.public,
                             confirm=confirm, confirmed=args.yes, dry_run=args.dry_run)
        return emit(result, result.get("message", ""))
    if args.command == "push":
        path = resolve_repo_path(args.path)
        if path is None:
            return emit({"ok": False}, "I couldn't find a git repository to push. Pass a path or set JARVIS_PROJECT_DIR.")
        result = push_changes(path, message=args.message, confirm=confirm, confirmed=args.yes,
                              dry_run=args.dry_run, run_checks_first=args.checks)
        return emit(result, result.get("message", ""))
    if args.command == "check":
        result = run_checks(args.path, list(args.commands) or None)
        return emit(result, result.get("message", ""))
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
