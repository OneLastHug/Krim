"""Fixed, versioned workspace materialization executed by an authorized worker.

The script accepts only host-frozen options. It is not an execution boundary;
its caller retains filesystem, identity, approval and resource enforcement.
"""

import base64
import zlib

PREPARE_WORKSPACE_V2_SCRIPT = r'''
import hashlib, json, os, shutil, stat, string, subprocess, sys

target = sys.argv[1]
options = json.loads(sys.argv[2])
source_kind = options.get("baseline_source")
if source_kind not in {"git_head", "working_tree", "non_git"}:
    raise ValueError("invalid baseline source")
max_files = options.get("max_files", 400)
max_file_bytes = options.get("max_file_bytes", 1048576)
if (type(max_files) is not int or max_files < 1
        or type(max_file_bytes) is not int or max_file_bytes < 1):
    raise ValueError("invalid copy limits")
expected_head = options.get("expected_head")
if source_kind != "non_git" and (not isinstance(expected_head, str)
        or len(expected_head) not in {40, 64}
        or any(c not in "0123456789abcdef" for c in expected_head)):
    raise ValueError("git baseline requires a frozen commit")
baseline_fingerprint = options.get("baseline_fingerprint")
if not isinstance(baseline_fingerprint, str) or len(baseline_fingerprint) != 64 or any(
        c not in "0123456789abcdef" for c in baseline_fingerprint):
    raise ValueError("baseline identity required")
source_root = os.path.realpath(".")
parts = target.split("/")
agent_chars = string.ascii_letters + string.digits + "_-"
if (len(parts) != 3 or parts[:2] != [".krim", "subagent-workspaces"]
        or not parts[2] or len(parts[2]) > 64 or not parts[2][0].isalnum()
        or any(c not in agent_chars for c in parts[2])):
    raise ValueError("invalid workspace directory")
skip = {".git", ".krim", "node_modules", ".venv", "__pycache__", ".pytest_cache"}
skip_suffixes = (".pyc", ".pyo")

def regular_path(root, relative, *, missing=False):
    if (not relative or relative.startswith("/") or "\\" in relative or ":" in relative
            or any(ord(c) < 32 for c in relative)
            or any(
                p in {"", ".", ".."} or p in skip or p.endswith(skip_suffixes)
                for p in relative.split("/")
            )):
        raise ValueError("unsupported workspace path")
    candidate = root
    names = relative.split("/")
    for index, name in enumerate(names):
        candidate = os.path.join(candidate, name)
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            if missing:
                return os.path.join(root, *names)
            raise
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("symlink in workspace path")
        if index < len(names) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory workspace ancestor")
        if index == len(names) - 1 and not stat.S_ISREG(info.st_mode):
            raise ValueError("workspace file is not regular")
    return candidate

def git(*args):
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True, timeout=40)
    if result.returncode != 0:
        raise ValueError("git workspace preparation failed")
    return result.stdout

# Check every destination ancestor before any write. An existing partial target
# is preserved and cannot be mistaken for a fresh/retryable preparation.
parent = source_root
for name in parts[:-1]:
    parent = os.path.join(parent, name)
    if os.path.lexists(parent):
        info = os.lstat(parent)
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError("invalid workspace ancestor")
    else:
        os.mkdir(parent, 0o700)
target_path = os.path.join(source_root, *parts)
marker = target_path + ".prepared.json"
identity = {"version": 2, "directory": target, "baseline_source": source_kind,
            "head": expected_head if source_kind != "non_git" else None,
            "baseline_fingerprint": baseline_fingerprint,
            "source_view_id": options.get("source_view_id")}
if os.path.lexists(target_path):
    if os.path.islink(target_path) or not os.path.isdir(target_path) or os.path.islink(marker):
        raise ValueError("invalid existing workspace")
    with open(marker, encoding="utf-8") as stream:
        prepared = json.load(stream)
    if (any(prepared.get(k) != v for k, v in identity.items())
            or prepared.get("truncated") is not False or prepared.get("skipped") != 0):
        raise ValueError("workspace preparation identity changed")
    print(json.dumps({**prepared, "copied": 0, "reused": True}))
    sys.exit(0)
if os.path.lexists(marker):
    raise ValueError("orphan preparation marker")

def verify_baseline(root):
    entries = []
    pending = [""]
    while pending:
        relative = pending.pop()
        with os.scandir(os.path.join(root, relative)) as listing:
            children = sorted(listing, key=lambda item: item.name)
        for entry in children:
            if entry.name in skip or entry.name.endswith(skip_suffixes):
                continue
            rel = (relative + "/" + entry.name).lstrip("/")
            if entry.is_symlink():
                raise ValueError("symlink in materialized baseline")
            if entry.is_dir(follow_symlinks=False):
                pending.append(rel)
            elif entry.is_file(follow_symlinks=False):
                digest = hashlib.sha256()
                with open(entry.path, "rb") as stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        digest.update(chunk)
                entries.append({"path": rel, "sha256": digest.hexdigest(),
                                "size": entry.stat(follow_symlinks=False).st_size})
            else:
                raise ValueError("unsupported baseline entry")
    payload = {"mode": "isolated_write", "project_id": options.get("project_id"),
               "input_version": options.get("input_version"),
               "manifest": sorted(entries, key=lambda item: item["path"]),
               "head": expected_head if source_kind != "non_git" else None,
               "truncated": False, "format": "workspace-baseline/2",
               "baseline_source": source_kind, "source_view_id": options.get("source_view_id")}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode()
    if hashlib.sha256(raw).hexdigest() != baseline_fingerprint:
        raise ValueError("materialized baseline changed")

copied = 0
if source_kind == "non_git":
    # A Git repository cannot silently enter the non-Git fallback.
    probe = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, timeout=10)
    if probe.returncode == 0:
        raise ValueError("git source cannot use bounded copy fallback")
    os.mkdir(target_path, 0o700)
    selected = []
    for root, dirs, files in os.walk(source_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for name in dirs:
            if os.path.islink(os.path.join(root, name)):
                raise ValueError("symlink in copy source")
        for name in sorted(files):
            if name in skip or name.endswith(skip_suffixes):
                continue
            rel = os.path.relpath(os.path.join(root, name), source_root).replace(os.sep, "/")
            path = regular_path(source_root, rel)
            if len(selected) >= max_files or os.stat(path).st_size > max_file_bytes:
                raise ValueError("workspace copy limit")
            selected.append(rel)
    for rel in selected:
        src = regular_path(source_root, rel)
        dst = os.path.join(target_path, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst, follow_symlinks=False)
        copied += 1
    mode = "copy"
else:
    # Resolve the exact object, never a branch name. A linked worktree's .git
    # is a file, so use Git rather than manually reading .git/HEAD.
    resolved = git("rev-parse", "--verify", expected_head + "^{commit}").decode("ascii").strip()
    if resolved != expected_head:
        raise ValueError("frozen commit changed")
    dirty = []
    if source_kind == "working_tree":
        raw = git("status", "--porcelain=v1", "-z", "--untracked-files=all",
                  "--ignore-submodules=none")
        records = raw.split(b"\0")
        index = 0
        while index < len(records) and records[index]:
            record = records[index]
            index += 1
            if len(record) < 4 or record[2:3] != b" ":
                raise ValueError("invalid git status record")
            flags = record[:2].decode("ascii")
            rel = record[3:].decode("utf-8", "strict")
            if any(c in flags for c in "RCPU!") or flags in {"AA", "DD", "AU", "UA", "DU", "UD"}:
                raise ValueError("unsupported dirty git state")
            path = regular_path(source_root, rel, missing="D" in flags)
            if "D" in flags and not os.path.lexists(path):
                dirty.append((rel, None, None))
            else:
                info = os.stat(path, follow_symlinks=False)
                if info.st_size > max_file_bytes:
                    raise ValueError("dirty file exceeds copy limit")
                with open(path, "rb") as stream:
                    content = stream.read(max_file_bytes + 1)
                if len(content) > max_file_bytes:
                    raise ValueError("dirty file exceeds copy limit")
                dirty.append((rel, content, hashlib.sha256(content).hexdigest()))
            if len(dirty) > max_files:
                raise ValueError("dirty file count exceeds copy limit")
    git("worktree", "add", "--detach", target_path, expected_head)
    mode = "worktree"
    for rel, content, digest in dirty:
        dst = regular_path(target_path, rel, missing=True)
        if content is None:
            if os.path.lexists(dst):
                os.unlink(dst)
        else:
            # Recheck the source immediately before applying the frozen bytes.
            src = regular_path(source_root, rel)
            with open(src, "rb") as stream:
                if hashlib.sha256(stream.read(max_file_bytes + 1)).hexdigest() != digest:
                    raise ValueError("dirty source changed during preparation")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as stream:
                stream.write(content)
        copied += 1
verify_baseline(target_path)
manifest = {**identity, "mode": mode, "copied": copied, "skipped": 0, "truncated": False}
with open(marker + ".tmp", "x", encoding="utf-8") as stream:
    json.dump(manifest, stream)
os.replace(marker + ".tmp", marker)
print(json.dumps(manifest))
'''

# SandboxCommand has an 8192-byte argv budget. Compression changes transport
# only: both the wrapper and decoded script are fixed implementation bytes and
# therefore covered by the tool/approval implementation digest.
PREPARE_WORKSPACE_V2_COMMAND = (
    "import base64,zlib;exec(compile(zlib.decompress(base64.b85decode("
    + repr(base64.b85encode(zlib.compress(PREPARE_WORKSPACE_V2_SCRIPT.encode())).decode())
    + ")), '<workspace-bootstrap-v2>', 'exec'))"
)
