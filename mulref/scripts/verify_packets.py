#!/usr/bin/env python3
"""Rebuild the packets of one or more arms and compare their sha256 with manifests.

    python3 -I -B verify_packets.py --inputs DIR --check ARM=MANIFEST [--check ARM=MANIFEST ...]
                                    [--jobs N] [--json FILE] [--parser-path DIR]

Nothing is written except the optional ``--json`` summary.  For every target in a manifest the rebuilt packet is
``identical`` (same sha256 and size), ``different``, or ``missing`` (no packet could be built for it); ``extra`` counts targets
that were built but are not in the manifest.  The summary also holds the sha256 of every manifest and one sha256 over the inputs
(prompts, task files and the test files the method reads), so that a later run can tell whether it used the same inputs.
Exit status 0 only if every target of every arm is identical.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def inputs_digest(inputs):
    from multiref import languages
    from multiref.settings import load_settings
    from multiref.task import list_tasks, load_task

    digest = hashlib.sha256()
    resource_dir = load_settings().python_resource_dir
    for task_dir in list_tasks(inputs):
        task = load_task(task_dir)
        digest.update(task.h16.encode())
        digest.update((task_dir / "prompt.txt").read_bytes())
        digest.update((task_dir / "task.json").read_bytes())
        for path, text in sorted(languages.read_files(task.language, task.repo).items()):
            digest.update(path.encode())
            digest.update(text.encode("utf-8"))
        listing = task.repo / resource_dir
        if task.language == "python" and listing.is_dir():
            digest.update("\n".join(sorted(p.name for p in listing.iterdir())).encode())
    return digest.hexdigest()


def verify(arm, inputs, manifest_path, jobs):
    from multiref.packets import build_arm, read_manifest, sha256

    expected = read_manifest(manifest_path)
    result = {"identical": 0, "different": 0, "missing": 0, "extra": 0, "targets_in_manifest": len(expected),
              "manifest_sha256": sha256(Path(manifest_path).read_bytes()), "different_ids": [], "missing_ids": [], "errors": {}}
    built = set()
    for h16, _, packet, error in build_arm(arm, inputs, jobs):
        built.add(h16)
        if h16 not in expected:
            result["extra"] += 1
        elif error:
            result["missing"] += 1
            result["missing_ids"].append(h16)
            result["errors"][h16] = error
        elif sha256(packet) == expected[h16]["sha256"] and len(packet) == int(expected[h16]["bytes"]):
            result["identical"] += 1
        else:
            result["different"] += 1
            result["different_ids"].append(h16)
    for h16 in sorted(set(expected) - built):
        result["missing"] += 1
        result["missing_ids"].append(h16)
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--check", action="append", required=True, metavar="ARM=MANIFEST")
    ap.add_argument("--jobs", type=int, default=1, help="worker processes (at most 8)")
    ap.add_argument("--json", help="write the counts of every arm to this file")
    ap.add_argument("--parser-path", action="append", default=[])
    args = ap.parse_args()
    for p in args.parser_path:
        sys.path.insert(0, p)
    summary = {"inputs_sha256": inputs_digest(args.inputs), "arms": {}}
    for spec in args.check:
        arm, _, manifest = spec.partition("=")
        r = summary["arms"][arm] = verify(arm, args.inputs, manifest, min(max(args.jobs, 1), 8))
        print("%-12s identical %d  different %d  missing %d  extra %d  (manifest lists %d)" % (
            arm, r["identical"], r["different"], r["missing"], r["extra"], r["targets_in_manifest"]), flush=True)
    print("inputs sha256", summary["inputs_sha256"])
    if args.json:
        Path(args.json).write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return 0 if all(r["different"] == r["missing"] == r["extra"] == 0 for r in summary["arms"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
