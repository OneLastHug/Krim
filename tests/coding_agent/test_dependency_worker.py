import json
import subprocess
from types import SimpleNamespace

import pytest

from krim_agent.development import dependency_worker as worker


def project(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "PROJECT_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_changed_manifest_fails_before_running_install_commands(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    manifest = root / "package.json"
    manifest.write_text('{"name":"fixture","version":"1.0.0"}')
    digest = worker.manifest_digest(root)
    manifest.write_text('{"name":"changed","version":"1.0.0"}')
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError, match="dependency_manifest_changed"):
        worker.prepare("npm", digest)
    assert not calls


@pytest.mark.parametrize("manager", ["pnpm@10.0.0", "yarn@4.0.0", "uv", "npm; id"])
def test_declared_unsupported_manager_is_not_silently_replaced(tmp_path, monkeypatch, manager):
    root = project(tmp_path, monkeypatch)
    (root / "package.json").write_text(json.dumps({"name": "fixture", "packageManager": manager}))
    with pytest.raises(ValueError, match="dependency_manager_unsupported"):
        worker.prepare("npm", worker.manifest_digest(root))


def test_install_failure_does_not_produce_success_or_run_later_checks(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    (root / "package.json").write_text('{"name":"fixture","version":"1.0.0"}')
    calls = []

    def fail_install(arguments, **kwargs):
        calls.append(arguments)
        if "install" in arguments:
            raise subprocess.CalledProcessError(1, arguments)
        return SimpleNamespace(stdout="11.0.0")

    monkeypatch.setattr(subprocess, "run", fail_install)
    with pytest.raises(subprocess.CalledProcessError):
        worker.prepare("auto", worker.manifest_digest(root))
    assert not any("ls" in arguments for arguments in calls)


def test_python_dependencies_are_installed_in_real_venv_and_can_run_later(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    (root / "requirements.txt").write_text("")
    result = worker.prepare("pip", worker.manifest_digest(root))
    interpreter = result["ecosystems"][0]["interpreter"]
    completed = subprocess.run([
        interpreter, "-c", "import sys; assert sys.prefix != sys.base_prefix; print('venv-ready')",
    ], capture_output=True, text=True, check=True)
    assert completed.stdout.strip() == "venv-ready"
    assert result["tests_run"] is False
    assert result["manifest_digest"] == worker.manifest_digest(root)


def test_dependency_directory_symlink_is_rejected(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    (root / "package.json").write_text('{"name":"fixture","version":"1.0.0"}')
    outside = root.parent / (root.name + "-outside")
    outside.mkdir()
    (root / "node_modules").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="dependency_directory_symlink"):
        worker.prepare("npm", worker.manifest_digest(root))
