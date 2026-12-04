"""Functional-only local execution port for the real terminal/supervisor.

The only replaced boundary is Docker/runsc execution-unit creation/inspection.
The production TerminalBackend, supervisor, process DB, operations, logs,
resource handoff, stop proofs, ownership and approval remain real. These tests
run only commands authored in the tests in a private pytest project directory;
they do NOT establish mount/network/container isolation.
"""
from __future__ import annotations

import shlex
from contextlib import asynccontextmanager

from krim_agent.dev_terminal.client import WorkerClient
from krim_agent.dev_terminal.worker import Supervisor
from krim_agent.development.ports import RuntimeExecution, RuntimeStatus


class LocalExecutionPort:
    def __init__(self, development, root):
        self.development = development
        self.root = root
        self.workers = {}
        self.process_workers = {}
        self.requests = []

    @asynccontextmanager
    async def prepare(self, request, process_id):
        record = await self.development.repositories.environments.resolve(request.environment)
        worker = self.workers.get(request.environment.project_id)
        if worker is None:
            directory = self.root / request.environment.project_id
            directory.mkdir(mode=0o700)
            worker = Supervisor(
                directory, record.content_path, trusted_attachments=True,
            )
            self.workers[request.environment.project_id] = worker
        self.process_workers[process_id] = worker
        self.requests.append(request)
        # All test-owned commands execute in the exact registered content path.
        cwd = (record.content_path / request.cwd).resolve(strict=True)
        cwd.relative_to(record.content_path.resolve())
        command = request.command
        if command.startswith("exec /usr/bin/python3 -I -c "):
            arguments = shlex.split(command)
            if arguments[4] == self.development._file_worker_source:
                # Map the container's fixed /workspace mount only in this test
                # transport. No mutation algorithm, digest or CAS check changes.
                source = arguments[4]
                assert source.count('mutate("/workspace", request)') == 1
                arguments[4] = source.replace(
                    'mutate("/workspace", request)',
                    "mutate(" + repr(str(record.content_path)) + ", request)",
                )
                command = shlex.join(arguments)
        yield RuntimeExecution(
            execution_id="local-" + process_id, environment=request.environment,
            operation_id=request.operation_id, process_id=process_id,
            attach_argv=("/bin/sh", "-c", "cd " + shlex.quote(str(cwd))
                         + " && exec /bin/sh -c " + shlex.quote(command)),
            pty=request.pty,
        )

    async def inspect(self, execution):
        worker = self.process_workers.get(execution.process_id)
        process = worker.processes.get(execution.process_id) if worker else None
        if process is None:
            return RuntimeStatus(execution.execution_id, "created")
        result = process.status()
        state = result["state"]
        if state in {"exited", "cancelled", "failed"}:
            return RuntimeStatus(execution.execution_id, "exited", result["exit_code"])
        return RuntimeStatus(execution.execution_id, "running" if state == "running" else "unknown")

    async def cancel(self, execution):
        worker = self.process_workers.get(execution.process_id)
        if worker and execution.process_id in worker.processes:
            await worker.processes[execution.process_id].cancel()
        return await self.inspect(execution)

    async def release(self, execution):
        assert (await self.inspect(execution)).state == "exited"

    async def call(self, payload):
        worker = self.process_workers.get(payload.get("process_id"))
        if worker is None:
            if payload["action"] in {"stop_run", "stop_environment"}:
                result = {"processes": []}
                for selected in self.workers.values():
                    reply = await selected.dispatch(payload)
                    result["processes"].extend(reply["processes"])
                return {"ok": True, "result": result}
            raise AssertionError("unknown local test process")
        return {"ok": True, "result": await worker.dispatch(payload)}

    def attach(self):
        self.development.executions = self
        self.development.terminal.executions = self
        self.development.terminal.worker = WorkerClient(self.call)

    async def close(self):
        for worker in self.workers.values():
            await worker.close()
