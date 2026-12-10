"""Read-only Git manifest script for a host-authorized source-view adapter.

No path, identity or authority is accepted from model tool arguments. The host
executes this fixed script in its verified source view and rechecks that view
before accepting the returned content-addressed baseline.
"""

GIT_SNAPSHOT_SCRIPT = r'''
import hashlib, json, os, stat, subprocess, sys
options = json.loads(sys.argv[1])
source = options.get("baseline_source")
if source not in {"git_head", "working_tree"}:
    raise ValueError("git snapshot source required")
limit = options.get("max_git_files", 100000)
file_limit = options.get("max_dirty_file_bytes", 1048576)
if type(limit) is not int or not 1 <= limit <= 100000:
    raise ValueError("invalid git snapshot bound")
if type(file_limit) is not int or not 1 <= file_limit <= 1048576:
    raise ValueError("invalid dirty-file bound")

def git(*args):
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", *args],
                            capture_output=True, timeout=40)
    if result.returncode:
        raise ValueError("git snapshot unavailable")
    return result.stdout

head = git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
if options.get("expected_head") not in {None, head}:
    raise ValueError("git head changed")
skip = {".git", ".krim", "node_modules", ".venv", "__pycache__", ".pytest_cache"}
skip_suffixes = (".pyc", ".pyo")

def path_name(raw):
    name = raw.decode("utf-8", "strict")
    if (not name or name.startswith("/") or "\\" in name or ":" in name
            or len(name) > 512 or any(ord(c) < 32 for c in name)
            or any(part in {"", ".", ".."} for part in name.split("/"))):
        raise ValueError("unsupported git path")
    return name

records = []
for entry in git("ls-tree", "-rz", "--full-tree", head).split(b"\0"):
    if not entry:
        continue
    metadata, raw_path = entry.split(b"\t", 1)
    mode, kind, oid = metadata.split(b" ", 2)
    path = path_name(raw_path)
    if any(part in skip or part.endswith(skip_suffixes) for part in path.split("/")):
        continue
    if kind != b"blob" or mode not in {b"100644", b"100755"}:
        raise ValueError("symlink or submodule snapshot unsupported")
    records.append((path, oid))
    if len(records) > limit:
        raise ValueError("git snapshot file bound")
manifest = {}
# One streaming cat-file process, not a process per file. Hash bytes directly
# rather than treating Git object IDs as SHA-256 content hashes.
process = subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
try:
    for path, oid in records:
        process.stdin.write(oid + b"\n")
        process.stdin.flush()
        header = process.stdout.readline().split()
        if len(header) != 3 or header[0] != oid or header[1] != b"blob":
            raise ValueError("invalid git blob")
        size = remaining = int(header[2])
        digest = hashlib.sha256()
        while remaining:
            chunk = process.stdout.read(min(65536, remaining))
            if not chunk:
                raise ValueError("incomplete git blob")
            digest.update(chunk)
            remaining -= len(chunk)
        if process.stdout.read(1) != b"\n":
            raise ValueError("invalid git blob framing")
        manifest[path] = {"path": path, "sha256": digest.hexdigest(), "size": size}
finally:
    process.stdin.close()
    process.stdout.close()
    process.wait(timeout=10)
    if process.returncode:
        raise ValueError("git blob reader failed")
if source == "working_tree":
    raw = git("status", "--porcelain=v1", "-z", "--untracked-files=all",
              "--ignore-submodules=none")
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        if len(entry) < 4 or entry[2:3] != b" ":
            raise ValueError("invalid git status")
        flags = entry[:2].decode("ascii")
        path = path_name(entry[3:])
        if (any(part in skip for part in path.split("/"))
                or any(flag in flags for flag in "RCPU!")
                or flags in {"AA", "DD", "AU", "UA", "DU", "UD"}):
            raise ValueError("unsupported dirty path")
        cursor = "."
        absent = False
        for name in path.split("/"):
            cursor = os.path.join(cursor, name)
            try:
                info = os.lstat(cursor)
            except FileNotFoundError:
                if "D" not in flags:
                    raise
                absent = True
                break
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("dirty symlink")
        if absent:
            manifest.pop(path, None)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > file_limit:
            raise ValueError("dirty file bound")
        with open(cursor, "rb") as stream:
            content = stream.read(file_limit + 1)
        if len(content) > file_limit:
            raise ValueError("dirty file bound")
        manifest[path] = {"path": path, "sha256": hashlib.sha256(content).hexdigest(),
                          "size": len(content)}
    if git("status", "--porcelain=v1", "-z", "--untracked-files=all",
           "--ignore-submodules=none") != raw:
        raise ValueError("dirty set changed")
if len(manifest) > limit:
    raise ValueError("git snapshot file bound")
if git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip() != head:
    raise ValueError("git head changed")
print(json.dumps({"head": head, "manifest": [manifest[path] for path in sorted(manifest)],
                  "baseline_source": source, "truncated": False}))
'''
