"""Exact final-file collection and Linux namespace isolation."""
from pathlib import Path, PurePosixPath
import os
import subprocess
import tempfile

from .artifacts import inventory, relative_path, symlinks


def validate_acceptance(policy):
    required = {"suffixes", "extra_names", "protected_prefixes", "protected_files"}
    if not required <= policy.keys():
        raise ValueError("Explicit accepted and protected paths are required")
    mode = policy.get("mode", "directory")
    if mode == "exact":
        paths = policy.get("paths")
        if not isinstance(paths, list) or not paths or len(paths) != len(set(paths)):
            raise ValueError("Exact acceptance requires unique explicit paths")
        for path in paths:
            relative_path(path)
    elif mode == "directory":
        relative_path(policy["root"].rstrip("/"))
    else:
        raise ValueError("Unknown acceptance mode")
    if not policy["suffixes"] or any(s not in (".py", ".php", ".java", ".go", ".rb") for s in policy["suffixes"]):
        raise ValueError("Unsupported explicit answer suffix")
    for key in ("extra_names", "protected_prefixes", "protected_files"):
        for name in policy[key]:
            relative_path(name.rstrip("/") if key == "protected_prefixes" else name)


def accepted(name, policy):
    path = str(relative_path(name))
    if path.endswith(".feature"):
        return False
    if any(path == p or path.startswith(p.rstrip("/") + "/") for p in policy["protected_files"]):
        return False
    if any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/")
           for p in policy["protected_prefixes"]):
        return False
    if policy.get("mode") == "exact":
        return path in policy["paths"]
    return path in policy["extra_names"] or (
        path.startswith(policy["root"].rstrip("/") + "/")
        and path.endswith(tuple(policy["suffixes"])))


def collect_workspace(repo, before, policy):
    links, after = symlinks(repo), inventory(repo)
    changed = sorted(p for p in after if before.get(p) != after[p])
    deleted = sorted(set(before) - set(after))
    caches = [p for p in changed + deleted if policy.get("ignore_python_runtime_caches", False)
              and (("__pycache__" in PurePosixPath(p).parts and p.endswith(".pyc"))
                   or p.startswith(".pytest_cache/"))]
    unexpected = [p for p in changed + deleted if not accepted(p, policy) and p not in caches]
    paths = sorted(p for p in after if accepted(p, policy) and p not in links)
    files, unreadable = [], []
    for path in paths:
        try:
            files.append({"path": path, "content": (Path(repo) / path).read_bytes().decode("utf-8")})
        except UnicodeDecodeError:
            unreadable.append(path)
    origins = {p: "provided_unchanged" if before.get(p) == after[p] else
               "model_modified" if p in before else "model_added" for p in paths}
    return {
        "files": files, "changed_files": changed, "deleted_files": deleted,
        "out_of_scope_modified_files": unexpected, "ignored_runtime_cache_changes": caches,
        "symlinks": links, "invalid_utf8_test_files": unreadable,
        "integrity_valid": not unexpected and not links and not unreadable,
        "unchanged_fixture_files": [p for p in paths if origins[p] == "provided_unchanged"],
        "model_added_files": [p for p in paths if origins[p] == "model_added"],
        "model_modified_files": [p for p in paths if origins[p] == "model_modified"],
        "model_deleted_test_files": [p for p in deleted if accepted(p, policy)],
        "final_file_origins": origins, "final_file_sha256": {p: after[p] for p in paths},
        "zero_test_delta": not any(accepted(p, policy) for p in changed + deleted),
        "interpretation": "Unchanged starting files are fixture code, not model-authored code.",
    }


def sandbox_command(workspace, state, runtime):
    command = [runtime["bwrap"], "--die-with-parent", "--new-session", "--unshare-user", "--unshare-pid"]
    for name in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
        if Path(name).exists():
            command += ["--ro-bind", name, name]
    command += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run",
                "--dir", "/home", "--bind", str(workspace), "/work",
                "--bind", str(state), "/state",
                "--ro-bind", runtime["opencode"], "/opencode",
                "--dir", "/tools", "--ro-bind", runtime["rg"], "/tools/rg",
                "--ro-bind", str(Path(workspace) / "initial_packet.txt"), "/work/initial_packet.txt",
                "--dir", "/sandbox", "--dir", "/sandbox/bin",
                "--ro-bind", str(Path(__file__).with_name("sandbox_bash")), "/sandbox/bin/bash",
                "--chdir", "/work"]
    return command


def check_runtime(runtime):
    for key in ("opencode", "rg", "bwrap"):
        path = Path(runtime[key])
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("Missing executable: " + key)
    # Even --version initializes XDG directories. Keep that probe independent
    # of the user's configuration, credentials and writable home directory.
    with tempfile.TemporaryDirectory(prefix="mulref-version-") as temporary:
        environment = {"PATH": os.defpath, "LANG": "C.UTF-8"}
        for kind in ("data", "config", "cache", "state"):
            environment["XDG_" + kind.upper() + "_HOME"] = str(Path(temporary) / kind)
        version = subprocess.run([runtime["opencode"], "--version"], check=True,
                                 capture_output=True, text=True, timeout=30,
                                 env=environment).stdout.strip()
    if version != "1.19.0":
        raise ValueError("This study profile requires OpenCode 1.19.0; got " + version)
