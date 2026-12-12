"""Fixed preparation of a direct child's copy from a frozen parent view."""
from __future__ import annotations

import base64
import zlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from krim_agent.subagents.workspace import WorkspaceBaseline


def parent_snapshot_identity(facts: Any) -> str:
    """Stable copy identity; task/activation remain in live tool/approval facts."""
    from krim_agent.contracts import fingerprint

    return fingerprint({
        "format": "child-workspace-copy/1", "source_view": facts.source_view.identity,
        "target_id": facts.target_view.id, "directory": facts.target_view.directory,
        "assignment": facts.assignment.model_dump(mode="json"),
        "baseline": facts.baseline.fingerprint,
    })


async def capture_parent_baseline(
    port: Any, *, project_id: str, input_version: int, source_view_id: str,
    mode: str = "isolated_write",
) -> WorkspaceBaseline:
    """Freeze the current parent files; never claim a user's working-tree opt-in."""
    from krim_agent.contracts import ServiceError, fingerprint
    from krim_agent.subagents.workspace import WorkspaceBaseline, WorkspaceLimits, _walk

    if (not source_view_id or type(input_version) is not int or input_version < 1
            or mode not in {"shared_read_only", "isolated_write"}):
        raise ServiceError("input_revision_conflict")
    limits = WorkspaceLimits(max_files=100000, max_depth=256, max_entries_per_directory=100000)
    manifest, truncated = await _walk(port, project_id, limits=limits)
    if truncated or any(entry.size > limits.max_copy_file_bytes for entry in manifest.values()):
        raise ServiceError("artifact_limit")
    head = await port.git_head(project_id)
    entries = tuple(manifest[path] for path in sorted(manifest))
    payload: dict[str, Any] = {
        "mode": mode, "project_id": project_id, "input_version": input_version,
        "manifest": [entry.model_dump(mode="json") for entry in entries], "head": head,
        "truncated": False, "format": "workspace-baseline/2",
        "baseline_source": "parent_snapshot", "source_view_id": source_view_id,
    }
    digest = fingerprint(payload)
    del payload["format"]
    payload.update(manifest=entries, fingerprint=digest)
    return WorkspaceBaseline.model_validate(payload)


PARENT_SNAPSHOT_SCRIPT = r'''
import hashlib, json, os, stat, string, sys
options = json.loads(sys.argv[2])
target = sys.argv[1]
source = options.get("source_directory")
view = options.get("source_view_id")
if options.get("baseline_source") != "parent_snapshot" or not isinstance(view, str) or not view:
    raise ValueError("parent snapshot identity required")
def agent_name(value):
    allowed = string.ascii_letters + string.digits + "_-"
    if (not isinstance(value, str) or len(value.split("/")) != 3
            or value.split("/")[:2] != [".krim", "subagent-workspaces"]
            or not value.split("/")[2] or len(value.split("/")[2]) > 64
            or any(c not in allowed for c in value.split("/")[2])):
        raise ValueError("invalid managed workspace")
    return value.split("/")[2]
source_name, target_name = agent_name(source), agent_name(target)
if source_name == target_name:
    raise ValueError("child target equals parent source")
identity = {"version": 2, "directory": target, "baseline_source": "parent_snapshot",
            "source_view_id": view, "source_directory": source,
            "baseline_fingerprint": options.get("baseline_fingerprint"),
            "child_workspace_identity": options.get("child_workspace_identity"),
            "head": options.get("expected_head")}
expected = identity["baseline_fingerprint"]
if not isinstance(expected, str) or len(expected) != 64 or any(
        c not in string.hexdigits.lower()[:16] for c in expected):
    raise ValueError("baseline fingerprint required")
max_files = options.get("max_snapshot_files", 100000)
max_bytes = options.get("max_snapshot_file_bytes", 1048576)
if type(max_files) is not int or not 1 <= max_files <= 100000:
    raise ValueError("invalid snapshot file bound")
if type(max_bytes) is not int or not 1 <= max_bytes <= 1048576:
    raise ValueError("invalid snapshot byte bound")
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
root_fd = os.open(".", flags)
managed_fd = os.open(".krim", flags, dir_fd=root_fd)
workspaces_fd = os.open("subagent-workspaces", flags, dir_fd=managed_fd)
source_fd = os.open(source_name, flags, dir_fd=workspaces_fd)
marker = target_name + ".prepared.json"
try:
    target_fd = os.open(target_name, flags, dir_fd=workspaces_fd)
except FileNotFoundError:
    target_fd = None
if target_fd is not None:
    marker_fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=workspaces_fd)
    with os.fdopen(marker_fd) as stream:
        prepared = json.load(stream)
    if (any(prepared.get(k) != v for k,v in identity.items())
            or prepared.get("truncated") is not False or prepared.get("skipped") != 0):
        raise ValueError("parent snapshot identity changed")
    print(json.dumps({**prepared, "reused": True, "copied": 0}))
    sys.exit(0)
skip = {".git", ".krim", "node_modules", ".venv", "__pycache__", ".pytest_cache"}
skip_suffixes = (".pyc", ".pyo")
def regular(fd, name):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        os.close(handle)
        raise ValueError("unsupported parent snapshot file")
    return handle, info

def manifest(root):
    entries = []
    def walk(fd, prefix, depth):
        if depth > 256:
            raise ValueError("parent snapshot depth bound")
        for name in sorted(os.listdir(fd)):
            if name in skip or name.endswith(skip_suffixes):
                continue
            if (any(ord(c)<32 for c in name) or "\\" in name or ":" in name
                    or name in {"", ".", ".."}):
                raise ValueError("unsupported parent snapshot path")
            relative = (prefix+"/"+name).lstrip("/")
            if len(relative)>512:
                raise ValueError("parent snapshot path bound")
            info = os.stat(name,dir_fd=fd,follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name,flags,dir_fd=fd)
                try:
                    walk(child,relative,depth+1)
                finally:
                    os.close(child)
            else:
                handle, before = regular(fd,name)
                try:
                    digest = hashlib.sha256()
                    size = 0
                    while True:
                        data = os.read(handle,min(65536,max_bytes-size+1))
                        if not data:
                            break
                        size += len(data)
                        if size>max_bytes:
                            raise ValueError("parent snapshot byte bound")
                        digest.update(data)
                    after = os.fstat(handle)
                    live = os.stat(name,dir_fd=fd,follow_symlinks=False)
                    if ((before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)
                            != (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns)
                            or (live.st_dev,live.st_ino)!=(after.st_dev,after.st_ino)
                            or size!=after.st_size):
                        raise ValueError("parent snapshot changed")
                    entries.append({"path":relative,"sha256":digest.hexdigest(),"size":size})
                finally:
                    os.close(handle)
                if len(entries)>max_files:
                    raise ValueError("parent snapshot file bound")
    walk(root,"",0)
    return sorted(entries,key=lambda item:item["path"])

def digest(entries):
    payload={"mode":"isolated_write","project_id":options.get("project_id"),
             "input_version":options.get("input_version"),"manifest":entries,
             "head":identity["head"],"truncated":False,"format":"workspace-baseline/2",
             "baseline_source":"parent_snapshot","source_view_id":view}
    return hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,
                         separators=(",",":"),allow_nan=False).encode()).hexdigest()
entries=manifest(source_fd)
if digest(entries)!=expected:
    raise ValueError("parent changed before child preparation")
os.mkdir(target_name,0o700,dir_fd=workspaces_fd)
target_fd=os.open(target_name,flags,dir_fd=workspaces_fd)
def parent(fd,parts,create):
    current=os.dup(fd)
    for part in parts:
        if create:
            try:
                os.mkdir(part,0o700,dir_fd=current)
            except FileExistsError:
                pass
        child=os.open(part,flags,dir_fd=current)
        os.close(current)
        current=child
    return current
for entry in entries:
    parts=entry["path"].split("/")
    old_dir=parent(source_fd,parts[:-1],False)
    new_dir=parent(target_fd,parts[:-1],True)
    old,_=regular(old_dir,parts[-1])
    new=os.open(parts[-1],os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,
                0o600,dir_fd=new_dir)
    try:
        hashed=hashlib.sha256()
        size=0
        while True:
            data=os.read(old,min(65536,max_bytes-size+1))
            if not data:
                break
            size+=len(data)
            if size>max_bytes:
                raise ValueError("parent file changed")
            hashed.update(data)
            position=0
            while position<len(data):
                position+=os.write(new,data[position:])
        if size!=entry["size"] or hashed.hexdigest()!=entry["sha256"]:
            raise ValueError("parent file changed")
    finally:
        for handle in (old,new,old_dir,new_dir):
            os.close(handle)
if digest(manifest(source_fd))!=expected or digest(manifest(target_fd))!=expected:
    raise ValueError("parent snapshot changed during preparation")
for name,fd in ((source_name,source_fd),(target_name,target_fd)):
    current=os.stat(name,dir_fd=workspaces_fd,follow_symlinks=False)
    opened=os.fstat(fd)
    if (current.st_dev,current.st_ino)!=(opened.st_dev,opened.st_ino):
        raise ValueError("workspace directory changed")
prepared={**identity,"mode":"copy","copied":len(entries),"skipped":0,"truncated":False}
marker_fd=os.open(marker+".tmp",os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,
                  0o600,dir_fd=workspaces_fd)
with os.fdopen(marker_fd,"w") as stream:
    json.dump(prepared,stream)
os.replace(marker+".tmp",marker,src_dir_fd=workspaces_fd,dst_dir_fd=workspaces_fd)
print(json.dumps(prepared))
'''

PARENT_SNAPSHOT_COMMAND = (
    "import base64,zlib;exec(compile(zlib.decompress(base64.b85decode("
    + repr(base64.b85encode(zlib.compress(PARENT_SNAPSHOT_SCRIPT.encode())).decode())
    + ")), '<parent-snapshot-v1>', 'exec'))"
)
