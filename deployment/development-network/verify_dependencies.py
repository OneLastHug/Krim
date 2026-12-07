from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from verify import (  # noqa: E402
    OWNER_ID,
    POLICY_ID,
    MutableGrantResolver,
    VerificationFailure,
    Verifier,
)

from krim_agent.dev_environment import docker  # noqa: E402
from krim_agent.dev_environment.model import RuntimeSpec  # noqa: E402
from krim_agent.dev_network.manager import DownloadNetworks  # noqa: E402
from krim_agent.development.contracts import (  # noqa: E402
    AuthorizationRef,
    CommandRequest,
    RunOwnership,
)
from krim_agent.development.dependencies import MANIFESTS  # noqa: E402
from krim_agent.development.dependency_settings import STANDARD_HOSTS  # noqa: E402
from krim_agent.development.dependency_worker import command  # noqa: E402
from krim_agent.project_access.types import NetworkGrant  # noqa: E402


class DependencyVerifier(Verifier):
    def __init__(self, evidence_path: Path, *, qa: bool = False) -> None:
        super().__init__(evidence_path)
        self.qa_image = None
        if qa:
            import yaml

            if not evidence_path.resolve().is_relative_to(
                Path("/var/lib/krimdemo/qa-autodeploy/evidence"),
            ):
                raise VerificationFailure("QA evidence root required")
            config = yaml.safe_load(Path("/etc/krim-qa/krim.yaml").read_text())
            image = config["environment"]["development"]["image_id"]
            if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise VerificationFailure("invalid deployed QA image identity")
            self.qa_image = image
            self.evidence.metadata["image"] = image

    def digest(self) -> str:
        value = {name: hashlib.sha256((self.content / name).read_bytes()).hexdigest()
                 for name in MANIFESTS if (self.content / name).exists()}
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    async def run_command(self, label: str, body: str, *, network: bool,
                          expected: int = 0) -> str:
        original = self._new_spec("dependency-verification")
        base = replace(original.record, network_policy_ref=None, resource_policy="limited",
                       memory_bytes=536870912, cpu_cores=.5, pids_limit=64,
                       image_id=self.qa_image or original.record.image_id)
        request = CommandRequest(
            operation_id="dependency-" + label, environment=base.environment,
            ownership=RunOwnership(owner_id=OWNER_ID, session_id="dependency-session",
                                   run_id="dependency-run"),
            authorization=AuthorizationRef(
                actor_id="dependency-actor", actor_generation=1, project_id=self.project_id,
                arguments_digest="b" * 64, network_policy_ref=POLICY_ID if network else None,
            ), command=body, timeout_seconds=600,
        )
        spec = RuntimeSpec(base, request, "dependency-" + label)
        await docker.check_image(self.runner, spec)
        reply = await self.runner.expected(label + "-create", docker.create_args(spec), 0)
        container_id = reply.stdout.strip()
        if reply.code or len(container_id) != 64:
            raise VerificationFailure("dependency container create failed")
        spec = replace(spec, execution_id=container_id)
        self.containers.append(container_id)
        self.specs[container_id] = spec
        self.evidence.add_container(container_id)
        value = await docker.inspect(self.runner, spec)
        if value is None:
            raise VerificationFailure("dependency container missing")
        docker.verify(spec, value)
        if network:
            await self.manager.arm(spec, container_id)
        argv = (*self.runner.prefix, "start", "--attach", "--interactive", container_id)
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C"},
        )
        try:
            async with asyncio.timeout(630):
                stdout, stderr = await process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        reply = docker.Reply(process.returncode or 0, stdout.decode(), stderr.decode())
        self.evidence.record(label, list(argv), reply.code, expected, reply.stdout, reply.stderr)
        if network:
            await self.manager.release(container_id)
        if reply.code != expected:
            raise VerificationFailure(label + " failed")
        return reply.stdout

    async def execute_dependencies(self) -> None:
        self.setup_sandbox()
        grant = NetworkGrant(
            owner_id=OWNER_ID, project_id=self.project_id, policy_id=POLICY_ID, revision=1,
            hosts=STANDARD_HOSTS, expires_at=time.time() + 1800,
        )
        self.resolver = MutableGrantResolver(grant)
        self.evidence.metadata["approved_hosts"] = list(STANDARD_HOSTS)
        self.manager = DownloadNetworks(self.resolver, runner=self.runner, max_age=900)
        self.evidence.event("dependency-test-boundary", ["DownloadNetworks"], ok=True,
                            details={"resolver_test_substitute": True,
                                     "production_qa_authorization": False,
                                     "hosts": list(STANDARD_HOSTS), "network": "none"})
        files = {
            "package.json": json.dumps({
                "name": "krim-dependency-verification", "version": "1.0.0", "private": True,
                "dependencies": {"esbuild": "0.25.12"},
                "scripts": {"postinstall": (
                    "node -e \"require('fs').writeFileSync("
                    "'postinstall.ok','executed')\""
                )},
            }),
            "requirements.txt": "Flask==3.1.2\nPillow==11.3.0\npytest==8.4.2\ngunicorn==23.0.0\n",
        }
        for name, text in files.items():
            path = self.content / name
            path.write_text(text)
            os.chown(path, 65532, 65532)
            path.chmod(0o600)
        installed = await self.run_command("install", command("auto", self.digest()), network=True)
        if '"ok": true' not in installed or '"manager": "pip"' not in installed:
            raise VerificationFailure("dependency verified result absent")
        if not (self.content / "postinstall.ok").is_file():
            raise VerificationFailure("npm lifecycle script did not run")
        await self.run_command(
            "offline-use",
            ".venv/bin/python -c 'import flask,PIL,pytest,gunicorn; print(\"python-deps-ok\")' "
            "&& node -e 'const e=require(\"esbuild\"); "
            "if(!e.transformSync(\"const x: number = 1\",{loader:\"ts\"}).code)process.exit(1); "
            "console.log(\"esbuild-native-ok\")'",
            network=False,
        )
        await self.run_command("locked-reinstall", command("npm", self.digest()), network=True)
        await self.run_command(
            "offlist-denied",
            "curl --fail --silent --show-error --max-time 10 https://example.org/; "
            "result=$?; test $result -ne 0",
            network=True,
        )
        await self.run_command(
            "final-offline-use", ".venv/bin/python -m pip check && npm ls --depth=0",
            network=False,
        )


async def main(evidence: Path, *, qa: bool = False) -> int:
    verifier = DependencyVerifier(evidence, qa=qa)
    failure = None
    try:
        await verifier.execute_dependencies()
    except Exception as error:
        failure = str(error) if isinstance(error, VerificationFailure) else type(error).__name__
    finally:
        await verifier.cleanup()
    if verifier.evidence.cleanup_errors:
        failure = failure or "cleanup_failed"
    verifier.evidence.set_status("failed" if failure else "passed", failure)
    print(json.dumps({"status": verifier.evidence.status, "failure": failure,
                      "evidence": str(verifier.evidence.path),
                      "remaining_containers": verifier.containers}), flush=True)
    return 1 if failure else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Real isolated npm/pip dependency verification")
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--qa", action="store_true")
    arguments = parser.parse_args()
    raise SystemExit(asyncio.run(main(arguments.evidence, qa=arguments.qa)))
