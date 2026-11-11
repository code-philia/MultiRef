#!/usr/bin/env python3
"""Build the MulRef packets for every target of an inputs directory.

    python3 -I -B build_packets.py --inputs DIR --out DIR [--arm mulref]
                                   [--jobs N] [--only H16 [H16 ...]] [--parser-path DIR]

Writes ``<out>/<h16>/packet.txt`` for every target (an empty file for a target that gets no packet) and
``<out>/manifest.csv`` (h16, instance_id, sha256, bytes).  The inputs directory is described in multiref/task.py.
``--parser-path`` names a directory that holds the tree_sitter, tree_sitter_go and tree_sitter_java packages, if they are not
installed (they are needed for Go and Java targets).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--arm", default="mulref", choices=("mulref",))
    ap.add_argument("--jobs", type=int, default=1, help="worker processes (at most 8)")
    ap.add_argument("--only", nargs="*", default=[], help="build only these targets")
    ap.add_argument("--parser-path", action="append", default=[])
    args = ap.parse_args()
    for p in args.parser_path:
        sys.path.insert(0, p)
    from multiref.packets import build_arm, manifest_text, sha256

    out = Path(args.out)
    if out.exists() and any(out.iterdir()):
        raise SystemExit("%s is not empty" % out)
    rows, errors = [], []
    for h16, instance_id, packet, error in build_arm(args.arm, args.inputs, min(max(args.jobs, 1), 8), set(args.only)):
        if error:
            errors.append((h16, error))
            continue
        (out / h16).mkdir(parents=True, exist_ok=True)
        (out / h16 / "packet.txt").write_bytes(packet)
        rows.append({"h16": h16, "instance_id": instance_id, "sha256": sha256(packet), "bytes": len(packet)})
    (out / "manifest.csv").write_text(manifest_text(rows), encoding="utf-8", newline="")
    print("%s: %d packets written (%d empty), %d errors" % (args.arm, len(rows), sum(1 for r in rows if not r["bytes"]), len(errors)))
    for h16, error in errors:
        print("ERROR", h16, error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
