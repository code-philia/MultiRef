"""Freeze a portable prepared-input specification before any model execution."""
from pathlib import Path
import copy
import json
import shutil
from urllib.parse import urlparse

from ..arms.registry import DEFAULT_ARMS, METHODS, validate_arms
from .accounting import TARIFF
from .artifacts import digest, freeze, inventory, read, relative_path, symlinks
from .workspace import check_runtime, validate_acceptance

DEFAULT_LIMITS = {"requests": 60, "seconds": 900, "usd": 1.45,
                  "input_tokens": 10_000_000, "output_tokens": 1_000_000,
                  "output_tokens_per_request": 16384}


def code_inventory():
    """Pin all experiment implementation and packaged workflow text."""
    package = Path(__file__).parent.parent
    assets = [p for p in package.rglob("*") if p.is_file()
              and (p.suffix in (".py", ".txt", ".rst", ".md", ".json")
                   or p.name == "sandbox_bash")]
    return {p.relative_to(package).as_posix(): digest(p.read_bytes()) for p in sorted(assets)}


def packet_sources(task, arms):
    """Accept explicit per-arm files, or the original N(empty)/G packet schema."""
    if "packets" in task:
        packets = task["packets"]
        if not isinstance(packets, dict) or set(packets) != set(arms):
            raise ValueError("Each task needs exactly one packet for every selected arm")
        if any(not isinstance(value, str) or not value for value in packets.values()):
            raise ValueError("Packet paths must be nonempty strings")
        return dict(packets)
    if list(arms) != list(DEFAULT_ARMS) or "packet" not in task:
        raise ValueError("Explicit packets are required outside the legacy N/G study")
    return {"N": None, "G": task["packet"]}


def validate_method_metadata(metadata, arms, packet_hashes, *, required=False):
    """Bind method IDs and retrieval/workflow traces to the selected packet bytes."""
    if "methods" not in metadata:
        if required:
            raise ValueError("New real baseline studies require frozen method metadata and traces")
        return  # Original N/G metadata did not contain preparation traces.
    methods = metadata["methods"]
    if not isinstance(methods, dict) or set(methods) != set(arms):
        raise ValueError("Method metadata does not match the selected experiment arms")
    for arm in arms:
        method = methods[arm]
        trace = method.get("trace")
        if (method.get("id") != arm or method.get("name") != METHODS[arm].name
                or method.get("kind") != METHODS[arm].kind
                or method.get("packet_sha256") != packet_hashes[arm]
                or not isinstance(trace, dict) or trace.get("packet_sha256") != packet_hashes[arm]):
            raise ValueError("Method identity/trace differs from its frozen packet: " + arm)


def resolve(base, value):
    path = Path(value).expanduser()
    return (base / path).resolve() if not path.is_absolute() else path.resolve()


def validate_limits(limits):
    if set(limits) != set(DEFAULT_LIMITS):
        raise ValueError("Generation limit fields must be explicit and complete")
    for name, maximum in (("requests", 120), ("input_tokens", 20_000_000),
                          ("output_tokens", 2_000_000), ("output_tokens_per_request", 16384)):
        if type(limits[name]) is not int or not 1 <= limits[name] <= maximum:
            raise ValueError("Invalid generation limit: " + name)
    for name, maximum in (("seconds", 1800), ("usd", 10)):
        value = limits[name]
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not 0 < value <= maximum:
            raise ValueError("Invalid generation limit: " + name)


def freeze_study(spec_path, output, *, synthetic=False):
    """Snapshot prepared inputs. No retrieval, gold access or provider call here."""
    spec_path, output = Path(spec_path).resolve(), Path(output).resolve()
    spec = read(spec_path)
    if output.exists():
        raise FileExistsError("Study output already exists; never overwrite a frozen study")
    limits = {**DEFAULT_LIMITS, **spec.get("generation_limits", {})}
    validate_limits(limits)
    arms = list(validate_arms(spec.get("arms", DEFAULT_ARMS)))
    require_methods = not synthetic and not set(arms) <= set(DEFAULT_ARMS)
    parallel = spec.get("maximum_parallel_attempts", 4)
    if type(parallel) is not int or not 1 <= parallel <= 4:
        raise ValueError("At most four generation processes are supported")
    repetitions = spec.get("repetitions", 1)
    if type(repetitions) is not int or not 1 <= repetitions <= 100:
        raise ValueError("Repetitions must be an explicit integer from 1 to 100")
    provider = spec.get("provider", {"base_url": "https://api.deepseek.com", "model": "deepseek-flash"})
    parsed = urlparse(provider["base_url"])
    if (parsed.scheme != "https" or parsed.hostname != "api.deepseek.com" or
            parsed.username or parsed.password or parsed.query or parsed.fragment or
            parsed.path.rstrip("/") or parsed.port not in (None, 443)):
        raise ValueError("This published profile permits only https://api.deepseek.com")
    if provider["model"] != "deepseek-flash":
        raise ValueError("Changing the generator requires a separate, explicitly revised profile")
    runtime = {key: str(resolve(spec_path.parent, value))
               for key, value in spec.get("runtime", {}).items()}
    if not synthetic:
        check_runtime(runtime)
    tasks = spec["tasks"]
    ids = [row["instance_id"] for row in tasks]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("A nonempty, duplicate-free task panel is required")
    # Validate every source before claiming a study, avoiding partial copy on ordinary errors.
    for row in tasks:
        validate_acceptance(row["acceptance"])
        if row.get("view") != "th":
            raise ValueError("Only the Req2Test target-hidden (TH) source view is supported")
        source = resolve(spec_path.parent, row["source"])
        if not source.is_dir() or symlinks(source):
            raise ValueError("Source must be a prepared directory without symbolic links")
        if output == source or source in output.parents:
            raise ValueError("Study output cannot be inside a prepared source directory")
        for name in ("prompt", *(["metadata"] if "metadata" in row else [])):
            if not resolve(spec_path.parent, row[name]).is_file():
                raise ValueError("Missing prepared " + name)
        packets = packet_sources(row, arms)
        for arm, packet in packets.items():
            if packet is None:
                continue
            path = resolve(spec_path.parent, packet)
            if not path.is_file():
                raise ValueError("Missing prepared packet for arm " + arm)
            if arm == "N" and path.read_bytes():
                raise ValueError("The no-prefetch baseline N must have an empty packet")
        if "packet" in row and "G" in packets:
            if (resolve(spec_path.parent, row["packet"]).read_bytes()
                    != resolve(spec_path.parent, packets["G"]).read_bytes()):
                raise ValueError("Legacy G packet differs from the explicit G packet")
        metadata = read(resolve(spec_path.parent, row["metadata"])) if "metadata" in row else {}
        validate_method_metadata(metadata, arms, {
                arm: digest(b"" if packet is None else resolve(spec_path.parent, packet).read_bytes())
                for arm, packet in packets.items()}, required=require_methods)
    output.mkdir(parents=True)
    records = []
    for row in tasks:
        record = copy.deepcopy(row)
        case = digest(row["instance_id"])[:16]
        destination = output / "inputs" / case
        destination.mkdir(parents=True)
        shutil.copytree(resolve(spec_path.parent, row["source"]), destination / "repo")
        shutil.copyfile(resolve(spec_path.parent, row["prompt"]), destination / "prompt.txt")
        record["prompt"] = (destination / "prompt.txt").relative_to(output).as_posix()
        (destination / "packets").mkdir()
        record["packets"], record["packet_sha256_by_arm"] = {}, {}
        for arm, source_path in packet_sources(row, arms).items():
            packet = destination / "packets" / (arm + ".txt")
            if source_path is None:
                packet.write_bytes(b"")
            else:
                shutil.copyfile(resolve(spec_path.parent, source_path), packet)
            record["packets"][arm] = packet.relative_to(output).as_posix()
            record["packet_sha256_by_arm"][arm] = digest(packet.read_bytes())
        record.pop("packet", None)
        record.pop("packet_sha256", None)
        if "G" in arms:
            # Preserve the original accessor for downstream N/G consumers.
            record["packet"] = record["packets"]["G"]
            record["packet_sha256"] = record["packet_sha256_by_arm"]["G"]
        if "metadata" in row:
            shutil.copyfile(resolve(spec_path.parent, row["metadata"]), destination / "metadata.json")
            record["metadata"] = (destination / "metadata.json").relative_to(output).as_posix()
            record["metadata_sha256"] = digest((destination / "metadata.json").read_bytes())
        record["source"] = (destination / "repo").relative_to(output).as_posix()
        record["source_inventory"] = inventory(destination / "repo")
        record["prompt_sha256"] = digest((destination / "prompt.txt").read_bytes())
        records.append(record)
    protocol = {
        "version": "runtime_core_opencode_v1", "status": "frozen_before_generation",
        "synthetic": synthetic, "arms": arms, "repetitions": repetitions,
        "tasks": records, "common_guidance": spec.get("common_guidance", ""),
        "generation_limits": limits, "maximum_parallel_attempts": parallel,
        "maximum_attempts": len(arms) * len(tasks) * repetitions,
        "maximum_conservative_usd": len(arms) * len(tasks) * repetitions * limits["usd"],
        "schedule_seed": spec.get("schedule_seed", "mulref-v1"),
        "provider": provider, "runtime": runtime, "tariff": TARIFF,
        "code_sha256": code_inventory(),
        "runtime_sha256": {} if synthetic else {
            key: digest(Path(value).read_bytes()) for key, value in runtime.items()},
        "spec_sha256": digest(spec_path.read_bytes()),
        "input_contract": "Prepared TH source includes eligible tests at native paths for all arms. "
                          "Exclude every selected target feature family before preparation. "
                          "No gold/evaluator artifacts may be placed in the source tree.",
    }
    freeze(output / "protocol.json", protocol)
    (output / "protocol.sha256").write_text(digest((output / "protocol.json").read_bytes()) + "\n")
    return protocol


def validate_protocol(path, *, allow_synthetic=False):
    path = Path(path).resolve()
    if digest(path.read_bytes()) != path.with_suffix(".sha256").read_text().strip():
        raise ValueError("Frozen protocol changed")
    protocol = read(path)
    if (protocol["version"] != "runtime_core_opencode_v1"
            or protocol["status"] != "frozen_before_generation"):
        raise ValueError("Unknown or changed study profile")
    arms = list(validate_arms(protocol["arms"]))
    require_methods = not protocol["synthetic"] and not set(arms) <= set(DEFAULT_ARMS)
    if protocol["synthetic"] and not allow_synthetic:
        raise ValueError("Synthetic smoke artifacts can never dispatch a provider request")
    if code_inventory() != protocol["code_sha256"]:
        raise ValueError("Runtime implementation changed after study freeze")
    validate_limits(protocol["generation_limits"])
    if protocol["tariff"] != TARIFF:
        raise ValueError("Accounting tariff changed")
    ids = [task["instance_id"] for task in protocol["tasks"]]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Task panel is empty or duplicated")
    if len(protocol["tasks"]) * len(arms) * protocol["repetitions"] != protocol["maximum_attempts"]:
        raise ValueError("Task panel changed")
    if protocol["maximum_conservative_usd"] != protocol["maximum_attempts"] * protocol["generation_limits"]["usd"]:
        raise ValueError("Campaign fee bound does not cover the selected arm panel")
    for key, value in protocol["runtime_sha256"].items():
        if digest(Path(protocol["runtime"][key]).read_bytes()) != value:
            raise ValueError("Runtime executable changed: " + key)
    for task in protocol["tasks"]:
        validate_acceptance(task["acceptance"])
        packets = packet_sources(task, arms)
        if set(task.get("packet_sha256_by_arm", {})) != set(arms):
            raise ValueError("Missing per-arm packet hash")
        fields = {key: task[key] for key in
                  ("source", "prompt", *(["metadata"] if "metadata" in task else []))}
        fields.update({"packet_" + arm: value for arm, value in packets.items()})
        for value in fields.values():
            relative_path(value)
            candidate = path.parent / value
            if not candidate.resolve().is_relative_to(path.parent) or candidate.is_symlink():
                raise ValueError("Prepared input escapes study directory")
        source = path.parent / task["source"]
        if symlinks(source) or inventory(source) != task["source_inventory"]:
            raise ValueError("Frozen source changed: " + task["instance_id"])
        for key in ("prompt", *(["metadata"] if "metadata" in task else [])):
            if digest((path.parent / task[key]).read_bytes()) != task[key + "_sha256"]:
                raise ValueError("Frozen prompt/packet changed")
        for arm, packet in packets.items():
            raw = (path.parent / packet).read_bytes()
            if digest(raw) != task["packet_sha256_by_arm"][arm] or (arm == "N" and raw):
                raise ValueError("Frozen per-arm packet changed")
        metadata = read(path.parent / task["metadata"]) if "metadata" in task else {}
        validate_method_metadata(metadata, arms, task["packet_sha256_by_arm"], required=require_methods)
        if "packet" in task and (task["packet"] != packets.get("G")
                                 or task["packet_sha256"] != task["packet_sha256_by_arm"].get("G")):
            raise ValueError("Legacy packet alias differs from the selected G packet")
    return protocol


def initial_prompt(root, task, protocol, arm):
    if arm not in protocol["arms"]:
        raise ValueError("Unknown arm")
    prompt = (Path(root) / task["prompt"]).read_bytes().decode("utf-8")
    source = packet_sources(task, protocol["arms"])[arm]
    packet = (Path(root) / source).read_bytes().decode("utf-8") if source is not None else ""
    return prompt + "\n" + protocol["common_guidance"] + "\n\n" + packet, packet
