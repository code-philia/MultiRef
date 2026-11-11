#!/usr/bin/env python3
"""Assemble the inputs directory that build_packets.py reads from an existing task storage.

    python3 -I -B prepare_inputs.py --source DIR --unit-glob PATTERN --trace-file PATH --out DIR

``--source`` holds one folder per group of targets; ``--unit-glob`` selects those folders (for example ``'units_*'``) and each
has ``targets/<h16>/`` with

    base_prompt.txt        the prompt the agent receives
    <trace-file>           JSON with the keys language, instance_id, project and features (the step clauses of the
                           requirement with their ``bound`` flags, as listed in the work order)
    view/metadata.json     the requirement (feature and scenario) and the answer placement
    view/repo/             the workspace the agent can read

The output has, per target, ``task.json`` (the fields above that the method uses), ``prompt.txt`` (link to base_prompt.txt) and
``repo`` (link to view/repo); see multiref/task.py.  Nothing in the source is modified; the output holds links, not copies.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def convert(target, trace_file, out_dir):
    trace = json.loads((target / trace_file).read_text(encoding="utf-8"))
    meta = json.loads((target / "view" / "metadata.json").read_text(encoding="utf-8"))
    h16 = target.name
    if hashlib.sha256(trace["instance_id"].encode()).hexdigest()[:16] != h16:
        raise SystemExit("%s: folder name is not the hash of %s" % (h16, trace["instance_id"]))
    feature, scenario = meta["requirement"]["feature"], meta["requirement"]["scenario"]
    task = {
        "instance_id": trace["instance_id"],
        "project": trace["project"],
        "language": trace["language"],
        "feature": {"title": feature.get("title"), "background": feature.get("background")},
        "scenario": {"title": scenario.get("title"), "kind": scenario.get("kind"), "gherkin": scenario["gherkin"]},
        "acceptance_root": (meta.get("placement") or {}).get("acceptance_root"),
        "clauses": [{"index": f["index"], "text": f["text"], "bound": bool(f["bound"]), "occurrences": f.get("occurrences", [])}
                    for f in trace["features"]],
    }
    d = out_dir / h16
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps(task, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    (d / "prompt.txt").symlink_to((target / "base_prompt.txt").resolve())
    (d / "repo").symlink_to((target / "view" / "repo").resolve())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", required=True, help="folder with the groups of targets")
    ap.add_argument("--unit-glob", required=True, help="pattern selecting the group folders inside --source")
    ap.add_argument("--trace-file", required=True, help="JSON file inside a target folder with language, instance id, project and clauses")
    ap.add_argument("--out", required=True, help="inputs directory to create (must not exist)")
    args = ap.parse_args()
    out = Path(args.out)
    if out.exists():
        raise SystemExit("%s exists" % out)
    targets = sorted(t for unit in Path(args.source).glob(args.unit_glob) if (unit / "targets").is_dir()
                     for t in (unit / "targets").iterdir())
    if len({t.name for t in targets}) != len(targets):
        raise SystemExit("a target appears in more than one group")
    out.mkdir(parents=True)
    for t in targets:
        convert(t, args.trace_file, out)
    print("prepared %d targets in %s" % (len(targets), out))


if __name__ == "__main__":
    sys.exit(main())
