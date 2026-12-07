from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path("/workspace")


def manifest_digest(root: Path) -> str:
    names = ("package.json", "package-lock.json", "pyproject.toml", "requirements.txt",
             "requirements-dev.txt", "pnpm-lock.yaml", "yarn.lock", "uv.lock")
    value = {}
    for name in names:
        path = root / name
        if path.exists():
            if not path.resolve().is_relative_to(PROJECT_ROOT.resolve()):
                raise ValueError("manifest_outside_project")
            if path.stat().st_size > 8 * 1024**2:
                raise ValueError("manifest_too_large")
            value[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def prepare(manager: str, expected_digest: str) -> dict[str, Any]:
    root = Path.cwd().resolve()
    project = PROJECT_ROOT.resolve()
    if not root.is_relative_to(project):
        raise ValueError("directory_outside_project")
    before = manifest_digest(root)
    if before != expected_digest:
        raise ValueError("dependency_manifest_changed")
    ecosystem = []
    if (root / ".cache").is_symlink():
        raise ValueError("dependency_directory_symlink")

    def run(arguments: list[str], *, env: dict[str, str] | None = None,
            capture: bool = False) -> Any:
        print("DEPENDENCY_STAGE " + json.dumps({"command": arguments}), flush=True)
        result = subprocess.run(arguments, check=True, env=env, capture_output=capture, text=True)
        if capture:
            print(result.stdout, flush=True)
        return result

    package = root / "package.json"
    if manager in {"auto", "npm"} and package.exists():
        document = json.loads(package.read_text())
        declared = document.get("packageManager", "npm")
        if (not isinstance(declared, str)
                or not re.fullmatch(r"npm(?:@[0-9][A-Za-z0-9.+-]*)?", declared)):
            raise ValueError("dependency_manager_unsupported")
        if (root / "pnpm-lock.yaml").exists() or (root / "yarn.lock").exists():
            raise ValueError("dependency_manager_unsupported")
        if package.is_symlink() or (root / "node_modules").is_symlink():
            raise ValueError("dependency_directory_symlink")
        run(["node", "--version"])
        npm_version = run(["npm", "--version"], capture=True).stdout.strip()
        run(["npm", "ci" if (root / "package-lock.json").exists() else "install",
             "--no-audit", "--no-fund", "--cache", str(root / ".cache/npm")])
        scripts = []
        version_parts = tuple(int(part) for part in npm_version.split(".")[:2])
        if version_parts >= (11, 19):
            ignored = run(["npm", "config", "get", "ignore-scripts"], capture=True).stdout.strip()
            if ignored != "true":
                pending = json.loads(run(
                    ["npm", "install-scripts", "ls", "--json"], capture=True,
                ).stdout)
                for group in pending.get("allowScripts", []):
                    for change in group.get("changes", []):
                        if change.get("change") == "pending":
                            scripts.append(change["key"])
                if scripts:
                    run(["npm", "install-scripts", "approve", *scripts])
                    run(["npm", "rebuild", "--", *scripts])
        run(["npm", "ls", "--depth=0"])
        ecosystem.append({"manager": "npm", "verified": True,
                          "version": npm_version, "approved_scripts": scripts})
    python_manifest = (root / "requirements.txt").exists() or (root / "pyproject.toml").exists()
    if manager in {"auto", "pip"} and python_manifest:
        if (root / "uv.lock").exists():
            raise ValueError("dependency_manager_unsupported")
        venv = root / ".venv"
        if venv.is_symlink() or (root / ".cache").is_symlink():
            raise ValueError("dependency_directory_symlink")
        if not (venv / "bin/python").exists():
            run([sys.executable, "-m", "venv", str(venv)])
        interpreter = str(venv / "bin/python")
        run([interpreter, "--version"])
        arguments = [interpreter, "-m", "pip", "install", "--disable-pip-version-check",
                     "--cache-dir", str(root / ".cache/pip")]
        if (root / "requirements.txt").exists():
            arguments.extend(["-r", "requirements.txt"])
        else:
            arguments.append(".")
        if (root / "requirements-dev.txt").exists():
            arguments.extend(["-r", "requirements-dev.txt"])
        run(arguments)
        run([interpreter, "-m", "pip", "check"])
        run([interpreter, "-m", "pip", "list", "--format=json"])
        ecosystem.append({"manager": "pip", "verified": True,
                          "interpreter": interpreter})
    if not ecosystem:
        raise ValueError("dependency_manifest_missing")
    return {"input_digest": before, "manifest_digest": manifest_digest(root),
            "ecosystems": ecosystem, "cwd": str(root.relative_to(project)) or ".",
            "python": sys.version.split()[0], "tests_run": False}


def main() -> None:
    try:
        result = prepare(sys.argv[1], sys.argv[2])
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        code = str(error) if isinstance(error, ValueError) else "dependency_install_failed"
        if not re.fullmatch(r"[a-z_]{1,80}", code):
            code = "dependency_install_failed"
        print("KRIM_DEPENDENCY_RESULT " + json.dumps({"ok": False, "code": code}), flush=True)
        raise SystemExit(1) from None
    print("KRIM_DEPENDENCY_RESULT " + json.dumps({"ok": True, **result}), flush=True)


def command(manager: str, digest: str) -> str:
    source = Path(__file__).read_text(encoding="utf-8")
    return ("exec /usr/bin/python3 -I -c " + shlex.quote(source + "\nmain()\n")
            + " " + shlex.quote(manager) + " " + shlex.quote(digest))
