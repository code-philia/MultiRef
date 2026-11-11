#!/usr/bin/env python3
"""lr_paths.py - the settings of the lean runner.  Standard library only.

Every location outside this folder comes from an environment variable and is read when it is needed (never at import time), so
a test can change the environment between two calls.  Nothing in here reads a credential, opens a file or touches the network.

    MULREF_TEST_ROOT         scratch tree.  Test mode (LR_TESTING=1) and the tests accept studies, registries and ledgers only below
                             it; production mode (--live) refuses them below it.  Required for test mode and for the tests.
    MULREF_KEEP_OUT          optional list (os.pathsep separated) of trees that must never hold a study, a registry or a ledger
    MULREF_RUNTIME_BIN       folder holding the `opencode` and `rg` binaries            (default: <this folder>/bin)
    MULREF_OPENCODE          the OpenCode binary                                         (default: $MULREF_RUNTIME_BIN/opencode)
    MULREF_RG                the ripgrep binary                                          (default: $MULREF_RUNTIME_BIN/rg)
    MULREF_BWRAP             bubblewrap                                                  (default: /usr/bin/bwrap)
    MULREF_REGISTRY          funding registry file; default of lr_run.py --registry
    MULREF_LEGACY_LEDGER     the legacy ledger the registry imports; default of --legacy-ledger
    MULREF_LEGACY_SHA256     its sha256; default of --legacy-sha256
    MULREF_EVAL_CONFIG       reference evaluation config of lr_eval.py (default of --reference-config)
    MULREF_SOURCE_PROTOCOL   optional protocol file that lr_bank.verify_pins cross-checks the pinned values against
    MULREF_PREPARED_ROOT     optional: prepared study inputs (inputs/, campaigns/, packets_rbu3/) for lr_bank.build_bank
    MULREF_PACKET_ROOT       optional: packet builder output (packets/, MANIFEST.csv) for lr_bank.build_bank

The hashes, versions and limits that matter for a study stay in lr_pins.json; `complete_pins` adds only the locations.
"""
import copy
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNTIME_NAMES = ("opencode", "rg", "bwrap")


def _env(name):
    value = os.environ.get(name, "").strip()
    return value or None


def _path(name):
    value = _env(name)
    return os.path.abspath(os.path.expanduser(value)) if value else None


def test_root():
    """The scratch tree (str) or None."""
    return _path("MULREF_TEST_ROOT")


def keep_out():
    """Trees (list of str) that must never hold a study, a registry or a ledger."""
    return [os.path.abspath(os.path.expanduser(p)) for p in (_env("MULREF_KEEP_OUT") or "").split(os.pathsep) if p]


def runtime_bin():
    return _path("MULREF_RUNTIME_BIN") or str(HERE / "bin")


def runtime_path(name):
    """Where the binary `name` (opencode, rg, bwrap) is expected."""
    if name == "opencode":
        return _path("MULREF_OPENCODE") or os.path.join(runtime_bin(), "opencode")
    if name == "rg":
        return _path("MULREF_RG") or os.path.join(runtime_bin(), "rg")
    if name == "bwrap":
        return _path("MULREF_BWRAP") or "/usr/bin/bwrap"
    raise KeyError("unknown runtime binary %r" % (name,))


def registry():
    """{registry_path, legacy_ledger, legacy_sha256}; a value is None when its setting is empty."""
    return {"registry_path": _path("MULREF_REGISTRY"), "legacy_ledger": _path("MULREF_LEGACY_LEDGER"),
            "legacy_sha256": _env("MULREF_LEGACY_SHA256")}


def eval_config():
    return _path("MULREF_EVAL_CONFIG")


def source_protocol():
    return _path("MULREF_SOURCE_PROTOCOL")


def prepared_root():
    return _path("MULREF_PREPARED_ROOT")


def packet_root():
    return _path("MULREF_PACKET_ROOT")


def complete_pins(raw):
    """A copy of the pins read from lr_pins.json with the locations filled in from the settings and from this folder.
    A `path` already present in a pins file wins over the setting."""
    pins = copy.deepcopy(raw)
    for name, entry in (pins.get("runtime") or {}).items():
        entry.setdefault("path", runtime_path(name))
    snapshot = pins.get("snapshot")
    if isinstance(snapshot, dict):
        snapshot.setdefault("import_root", str(HERE))
        snapshot.setdefault("path", str(Path(snapshot["import_root"]) / snapshot.get("package", "runtime_core")))
    pins["parent_funding"] = registry()
    if isinstance(pins.get("source_protocol"), dict):
        pins["source_protocol"].setdefault("path", source_protocol())
    return pins
