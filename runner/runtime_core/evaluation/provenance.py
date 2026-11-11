"""Hash-bound generation evidence and same-target exact-artifact reuse."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path, PurePosixPath


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_hashes(hashes, root=None):
    for path, expected in hashes.items():
        p = Path(path)
        if not p.is_absolute() and root is not None:
            p = Path(root) / p
        if sha256(p) != expected:
            raise ValueError(f"Frozen artifact changed: {p}")


def filemap(prediction):
    result = {}
    for entry in prediction["files"]:
        path = entry["path"]
        posix = PurePosixPath(path)
        if not path or path == "." or posix.is_absolute() or ".." in posix.parts or str(posix) != path or "\\" in path:
            raise ValueError("Prediction paths must be normalized repository-relative paths")
        if path in result or not isinstance(entry["content"], str):
            raise ValueError("Duplicate path or non-text prediction content")
        result[path] = entry["content"]
    return result


def filemap_sha256(prediction):
    raw = json.dumps(filemap(prediction), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def exact_artifact_link(own_prediction, canonical_prediction, *, canonical_measurement_id,
                        own_environment_sha256, canonical_environment_sha256):
    """Link only identical complete file maps, same target/view, and environment.

    A link is provenance, not an additional independent measurement. Keep the
    receiving arm's own generation cost, edits, and integrity flags unchanged.
    """
    for field in ("instance_id", "view"):
        if own_prediction.get(field) != canonical_prediction.get(field):
            raise ValueError(f"Exact-artifact reuse requires identical {field}")
    if not own_environment_sha256 or own_environment_sha256 != canonical_environment_sha256:
        raise ValueError("Reuse requires identical target scoring/environment identity")
    if filemap(own_prediction) != filemap(canonical_prediction):
        raise ValueError("Reuse requires exact complete output file-map identity")
    return {"reused_for_identical_artifact": True, "canonical_measurement_id": canonical_measurement_id,
            "instance_id": own_prediction["instance_id"], "view": own_prediction.get("view"),
            "final_filemap_sha256": filemap_sha256(own_prediction), "environment_sha256": own_environment_sha256,
            "independent_execution": False}


def reuse_native_measurement(canonical, own_generation, link):
    if not link.get("reused_for_identical_artifact") or link["instance_id"] != own_generation["instance_id"]:
        raise ValueError("A validated same-target exact-artifact link is required")
    result = deepcopy(canonical)
    result["arm"] = own_generation["condition"]
    result["generation_integrity_valid"] = bool(own_generation["integrity_valid"])
    result["infrastructure_measured"] = not own_generation["infrastructure_error"] and canonical["native"]["outcome"] != "infrastructure_excluded"
    result["integrity_gated_execution_passed"] = bool(canonical["native"]["passed"] and result["generation_integrity_valid"]
        and canonical["native_execution_integrity_valid"] and result["infrastructure_measured"])
    result["native_measurement_origin"] = deepcopy(link)
    for name, metric in result["fixed_api_population_integrity_gated"].items():
        if metric is not None and not result["integrity_gated_execution_passed"]:
            result["fixed_api_population_integrity_gated"][name] = {k: 0.0 for k in ("precision", "recall", "f1")}
    return result
