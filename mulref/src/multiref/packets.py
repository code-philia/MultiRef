"""Packets of every arm, for a whole inputs directory, and the manifests that describe them.

Arm
  mulref        the method: excerpts chosen by gap-guided retrieval, closed by the work order's steps
"""
import csv
import hashlib
import io
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .task import list_tasks, load_task

ARMS = ("mulref",)
MANIFEST_COLUMNS = ["h16", "instance_id", "sha256", "bytes"]


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _builder(arm):
    if arm == "mulref":
        from .builder import build_packet
    else:
        raise ValueError("unknown arm %r (choose from %s)" % (arm, ", ".join(ARMS)))
    return build_packet


def _job(args):
    arm, task_dir = args
    h16 = Path(task_dir).name
    try:
        task = load_task(task_dir)
        return h16, task.instance_id, _builder(arm)(task), None
    except Exception as exc:  # noqa: BLE001 -- reported per target, never silently skipped
        return h16, None, None, "%s: %s" % (type(exc).__name__, exc)


def build_arm(arm, inputs_dir, jobs=1, only=None):
    """Yield (h16, instance_id, packet bytes, error) for every target of the inputs directory, in h16 order.
    On failure the packet is None and error says why."""
    _builder(arm)
    work = [(arm, d) for d in list_tasks(inputs_dir) if not only or d.name in only]
    if jobs <= 1:
        yield from map(_job, work)
    else:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            yield from pool.map(_job, work)


def manifest_text(rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=MANIFEST_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def read_manifest(path):
    """{h16: row} of a manifest with the columns h16, instance_id, sha256, bytes."""
    with open(path, newline="", encoding="utf-8") as stream:
        return {r["h16"]: r for r in csv.DictReader(stream)}
