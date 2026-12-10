from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import httpx  # noqa: E402
import yaml  # noqa: E402

from krim_agent.accounts.service import IdentityService  # noqa: E402
from krim_agent.api.server import create_app  # noqa: E402
from krim_agent.composition import open_application  # noqa: E402
from krim_agent.config import Settings  # noqa: E402
from krim_agent.contracts import ApprovalReply  # noqa: E402
from krim_agent.dev_environment import docker  # noqa: E402
from krim_agent.dev_environment.model import RuntimeSpec  # noqa: E402
from krim_agent.development.configuration import DevelopmentConfiguration  # noqa: E402
from krim_agent.development.contracts import EnvironmentHandle  # noqa: E402
from krim_agent.sandbox.configuration import SandboxConfiguration  # noqa: E402
from krim_agent.sandbox.filesystem import ProjectFiles  # noqa: E402
from krim_agent.storage.sqlite import SQLiteStore  # noqa: E402


class NoModel:
    async def stream(self, messages, tools):
        raise AssertionError("fixed dependency preparation must not sample a model")
        yield

    async def close(self):
        pass


class FilesystemBroker:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files = ProjectFiles(root)
        self.contents: list[Path] = []

    async def call(self, action, **values):
        if action == "provision_environment":
            return {"status": "ready"}
        if action == "provision_project":
            self.files.create(values["environment_id"], values["project_id"])
            content = (self.root / values["environment_id"] / "projects"
                       / values["project_id"] / "content")
            os.chown(content, 65532, 65532)
            self.contents.append(content)
            return {"status": "ready"}
        if action == "read":
            return self.files.read(**values)
        if action == "list":
            return self.files.list(**values)
        raise ValueError("unsupported probe broker action")


async def verify(evidence: Path) -> int:
    evidence = await asyncio.to_thread(evidence.resolve)
    if os.geteuid() != 0 or not evidence.is_relative_to(
        Path("/var/lib/krimdemo/qa-autodeploy/evidence"),
    ) or evidence.exists():
        raise ValueError("new private QA evidence directory required")
    evidence.mkdir(mode=0o700)
    root = Path("/srv/krim-sandbox") / ("dependency-app-" + uuid.uuid4().hex)
    root.mkdir(mode=0o700)
    environments = root / "environments"
    environments.mkdir(mode=0o700)
    config = yaml.safe_load(await asyncio.to_thread(Path("/etc/krim-qa/krim.yaml").read_text))
    image = config["environment"]["development"]["image_id"]
    database = evidence / "application.sqlite"
    store = await SQLiteStore.open(database)
    identities = await IdentityService.open(store)
    boot = await identities.bootstrap("Dependency verification", request_key="boot")
    token = str(boot.token)
    await store.close()
    app = None
    broker = None
    project_id = None
    environment_handle = None
    result = {"status": "running", "production_authorization_service_used": True,
              "filesystem_rpc_test_substitute": True, "model_sampled": False,
              "qa_service_changed": False, "image": image, "root": str(root)}
    try:
        app = await open_application(
            database, settings=Settings(database=database), provider=NoModel(),
            sandbox_configuration=SandboxConfiguration(broker_socket=root / "unused.sock"),
            development_configuration=DevelopmentConfiguration(
                image_id=image, broker_environments_root=environments,
                private_state_root=root / "state", resource_policy="limited",
                memory_bytes=536870912, cpu_cores=.5, pids_limit=64, max_processes=4,
            ),
        )
        broker = FilesystemBroker(environments)
        app.sandbox.broker = broker
        api = create_app(application=app)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
                              headers={"Authorization": "Bearer " + token}) as client,
        ):
            me = (await client.get("/v2/me")).json()
            workspace = me["workspaces"][0]["workspace_id"]
            project_response = await client.post("/v2/me/sandbox/projects", json={
                "request_key": "project", "workspace_id": workspace, "title": "Dependency probe",
            })
            project_response.raise_for_status()
            project_id = project_response.json()["project_id"]
            base = "/v2/me/development/projects/" + project_id
            response = await client.post(base + "/prepare", json={"request_key": "runtime"})
            response.raise_for_status()
            environment_handle = EnvironmentHandle.model_validate(response.json())
            content = broker.contents[0]
            for name, text in {
                "requirements.txt": "Flask==3.1.2\nPillow==11.3.0\npytest==8.4.2\n",
                "package.json": '{"name":"application-probe","version":"1.0.0",'
                                '"dependencies":{"esbuild":"0.25.12"}}',
            }.items():
                path = content / name
                path.write_text(text)
                os.chown(path, 65532, 65532)
                path.chmod(0o600)
            response = await client.put(base + "/dependency-settings", json={
                "request_key": "standard", "expected_revision": 0, "mode": "standard",
                "hosts": [], "duration_days": 1,
            })
            response.raise_for_status()
            response = await client.post(base + "/dependency-preparations", json={
                "request_key": "install", "manager": "auto", "cwd": ".",
            })
            response.raise_for_status()
            accepted = response.json()
            actor = app.identities.authenticate("Bearer " + token)
            approved = False
            async with asyncio.timeout(750):
                while True:
                    turn = await app.sessions.turn(actor, workspace, accepted["session_id"],
                                                   accepted["turn_id"])
                    run = await app.service.get(turn.run_id) if turn.run_id else None
                    if run is not None and run.status == "awaiting" and not approved:
                        pending = (await app.service.approvals(run.id))[0]
                        reply = ApprovalReply(
                            request_key="allow-install", call_id=pending["call_id"],
                            tool_hash=pending["tool_hash"],
                            arguments_hash=pending["arguments_hash"], allow=True,
                        )
                        await app.service.reply_approval(run.id, pending["request_id"], reply)
                        approved = True
                    if run is not None and run.status in {"completed", "failed", "interrupted"}:
                        break
                    await asyncio.sleep(1)
            preparations = (await client.get(base + "/dependency-preparations")).json()
            assert len(preparations) == 1
            task = (await client.get(base + "/dependency-preparations/"
                                     + preparations[0]["id"])).json()
            result.update(run_id=run.id, run_status=run.status, run_code=run.code,
                          preparation=task, approved_once=approved)
            assert run.status == "completed", run.code
            assert task["state"] == "ready", task
            assert task["tests_run"] is False
            listed = await app.sessions.list(actor, workspace)
            assert accepted["session_id"] not in {session.id for session in listed}
            result["code_session_isolation"] = True
            result["status"] = "passed"
    except Exception as error:
        result.update(status="failed", failure=getattr(error, "code", type(error).__name__))
    finally:
        owned_specs = []
        if app is not None:
            try:
                if app.development is not None and environment_handle is not None:
                    record = await app.development.repositories.environments.resolve(
                        environment_handle,
                    )
                    owned_specs.append(RuntimeSpec(record))
                    processes = await app.development.repositories.processes.list_environment(
                        record.environment,
                    )
                    owned_specs.extend(RuntimeSpec(
                        record, process.request, process.handle.process_id,
                        execution_id=process.execution_id,
                    ) for process in processes if process.execution_id is not None)
            except Exception:
                result["cleanup_discovery_failed"] = True
            await app.close()
        if broker is not None:
            broker.files.close()
        runner = docker.DockerCLI()
        try:
            if result.get("cleanup_discovery_failed"):
                raise ValueError("cleanup discovery failed")
            for spec in owned_specs:
                value = await docker.inspect(runner, spec)
                if value is None:
                    continue
                docker.verify(spec, value)
                await docker.stop_verified(runner, spec, value)
                reply = await runner.run(("rm", "--force", value["Id"]))
                if reply.code:
                    raise ValueError("container removal failed")
            assert root.parent == Path("/srv/krim-sandbox") and not root.is_symlink()
            assert re.fullmatch(r"dependency-app-[0-9a-f]{32}", root.name)
            shutil.rmtree(root)
            result["root_removed"] = True
        except Exception as error:
            result.update(status="failed", cleanup_error=type(error).__name__,
                          retained_root=str(root))
        (evidence / "application-result.json").write_text(json.dumps(result, ensure_ascii=False))
    print(json.dumps({key: value for key, value in result.items() if key != "preparation"}))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    raise SystemExit(asyncio.run(verify(parser.parse_args().evidence)))
