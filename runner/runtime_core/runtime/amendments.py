"""Authenticate immutable implementation history and explicit prospective inputs.

The legacy v2 repair preserves research controls. An explicit v3 chain separately
pins a prospectively reviewed input assignment and mechanical activation rule.
Both retain original registration, prior claims/results, budgets and liabilities.
"""
from pathlib import Path
import json

from .artifacts import digest, read, relative_path


REPAIR_FILES = frozenset({"runtime/amendments.py", "runtime/campaign.py",
                          "runtime/transport.py", "runtime/native_transport.py",
                          "evaluation/campaign.py"})


def _inside(root, name):
    relative_path(name)
    path = root / name
    if (not path.resolve().is_relative_to(root.resolve())
            or any(p.is_symlink() for p in (path, *path.parents) if p != root.parent)):
        raise ValueError("Amendment evidence must be local and symlink-free")
    return path


def _pinned(root, record):
    path = _inside(root, record["path"])
    if digest(path.read_bytes()) != record["sha256"]:
        raise ValueError("Amendment evidence changed: " + record["path"])
    return path


def _snapshot(root, directory, expected):
    package = _inside(root, directory)
    assets = {p.relative_to(package).as_posix(): digest(p.read_bytes())
              for p in package.rglob("*") if p.is_file()
              and (p.suffix in (".py", ".txt", ".rst", ".md", ".json")
                   or p.name == "sandbox_bash")}
    if any(p.is_symlink() for p in package.rglob("*")) or assets != expected:
        raise ValueError("Amendment source snapshot changed")


def _verify_legacy_implementation(protocol_path, protocol, *, current=None, ledger_state=None):
    """Return public version identity, validating immutable history and repairs.

    ``current=None`` verifies archived implementations for later evaluation.
    Generation supplies the actual loaded package inventory as well. This is
    not a bypass for changed code: every changed byte needs the pinned review.
    """
    path = Path(protocol_path).resolve()
    root, manifest_path = path.parent, path.parent / "implementation_amendment.json"
    if not manifest_path.exists():
        if current is not None and current != protocol["code_sha256"]:
            raise ValueError("Implementation changed after campaign freeze")
        return None
    if digest(manifest_path.read_bytes()) != manifest_path.with_suffix(".sha256").read_text().strip():
        raise ValueError("Implementation amendment changed")
    manifest = read(manifest_path)
    if (manifest.get("schema") != "mulref.implementation-amendment/1"
            or manifest.get("protocol_sha256") != digest(path.read_bytes())
            or manifest.get("original_code_sha256") != protocol["code_sha256"]
            or manifest.get("research_controls_changed") is not False
            or manifest.get("prediction_eligibility") != "completed_attempts"
            or not isinstance(manifest.get("version"), str) or not manifest["version"]):
        raise ValueError("Invalid infrastructure amendment identity or scope")
    original, revised = manifest["original_code_sha256"], manifest["amended_code_sha256"]
    changed = {name for name in set(original) | set(revised) if original.get(name) != revised.get(name)}
    if (not changed or not changed <= REPAIR_FILES or set(original) - set(revised)
            or set(manifest["changed_files"]) != changed):
        raise ValueError("Amendment changes an unapproved implementation path")
    if current is not None and revised != current:
        raise ValueError("Loaded implementation differs from reviewed amendment")
    _snapshot(root, manifest["original_source"], original)
    _snapshot(root, manifest["amended_source"], revised)
    review = read(_pinned(root, manifest["independent_review"]))
    boundary_path = _pinned(root, manifest["ledger_boundary"])
    if "report" in manifest:
        _pinned(root, manifest["report"])
    if (review.get("verdict") != "PASS"
            or review.get("approved_code_sha256") != revised
            or review.get("protocol_sha256") != manifest["protocol_sha256"]
            or review.get("ledger_boundary_sha256") != manifest["ledger_boundary"]["sha256"]):
        raise ValueError("Independent amendment review does not authorize these bytes")
    before, now = read(boundary_path), (read(root / "campaign_budget.json") if ledger_state is None else ledger_state)
    if (before.get("sealed") or before.get("sealing") or not before.get("fault")
            or not before.get("jobs") or any(j.get("status") not in
                ("completed", "infrastructure_fault") for j in before["jobs"].values())):
        raise ValueError("Amendments require finalized prior claims and a review stop")
    if (before["limits"] != now["limits"]
            or before["qualification_spent_nanodollars"] != now["qualification_spent_nanodollars"]
            or before["spent_nanodollars"] > now["spent_nanodollars"]
            or any(now["jobs"].get(k) != v for k, v in before["jobs"].items())
            or any(now["blocks"].get(k) != v for k, v in before["blocks"].items())):
        raise ValueError("Pre-amendment claims, reservations or limits changed")
    version = {"version": manifest["version"], "path": manifest_path.name,
               "sha256": digest(manifest_path.read_bytes()),
               "prior_job_count": len(before["jobs"])}
    for name, job in now["jobs"].items():
        if job["status"] not in ("completed", "infrastructure_fault"):
            continue
        result_path = root / "runs" / relative_path(name) / "result.json"
        if digest(result_path.read_bytes()) != job["result_sha256"]:
            raise ValueError("Versioned result differs from ledger")
        if name not in before["jobs"]:
            result, attempt = read(result_path), read(result_path.with_name("attempt.json"))
            if (result.get("implementation_amendment") != version
                    or attempt.get("implementation_amendment") != version):
                raise ValueError("Post-amendment attempt lacks implementation identity")
    return version


def verify_implementation(protocol_path, protocol, *, current=None):
    """Unchanged v1/v2 contract; never silently admit a chained-input campaign."""
    return _verify_legacy_implementation(protocol_path, protocol, current=current)


def _chain_record(root, record):
    from .input_amendments import pinned
    return pinned(root, record)


def implementation_identity(chain):
    from .input_amendments import task_sha256
    return {"chain_sha256": chain["_sha256"], "node_sha256": chain["_node_sha256"],
            "source_inventory_sha256": task_sha256(chain["node"]["amended_code_sha256"])}


def verify_implementation_chain(protocol_path, chain_path, *, current=None, ledger=None):
    """Authenticate a prospective v3 head and the exact archived legacy prefix.

    The data-only node pins its input assignment, source and finalized activation
    boundary. A separate review approves those payload hashes. The outer envelope
    pins both; no approval hash is required to approve itself.
    """
    from .input_amendments import (read_json, regular, require, validate_input_assignment,
                                   task_sha256, job_ids, validate_activation_boundary)
    path=regular(protocol_path);root=path.parent;protocol=read_json(path)
    require(digest(path.read_bytes())==regular(path.with_suffix('.sha256')).read_text().strip(),"Registration changed")
    chain_path=regular(chain_path)
    require(chain_path.is_relative_to(root),"Chain must be installed inside original campaign root")
    envelope=read_json(chain_path)
    require(envelope.get('schema')=='mulref.implementation-chain/1'
            and envelope.get('registration_protocol_sha256')==digest(path.read_bytes()),'Unsupported implementation chain')
    node_path=_chain_record(root,envelope['node']);node=read_json(node_path)
    require(node.get('schema')=='mulref.implementation-node/1'
            and node.get('version')=='v3_input_assignment_and_quarantine'
            and node.get('registration_protocol_sha256')==digest(path.read_bytes())
            and node.get('research_controls_changed') is True,'Unsupported implementation node')
    activation=read_json(_chain_record(root,envelope['activation']))
    boundary_path=_chain_record(root,activation['boundary']);before=read_json(boundary_path)
    require(not before.get('sealed') and not before.get('sealing') and before.get('fault') is None
            and all(j.get('status') in ('completed','infrastructure_fault') for j in before['jobs'].values()),
            'Input activation requires a drained open ledger with no fault latch')
    legacy_path=root/'implementation_amendment.json'
    if legacy_path.exists():
        require(envelope.get('legacy_amendment')=={'path':'implementation_amendment.json','sha256':digest(legacy_path.read_bytes())},'Legacy amendment pin differs')
        legacy_manifest=read_json(legacy_path);parent_inventory=legacy_manifest['amended_code_sha256']
        legacy=_verify_legacy_implementation(path,protocol,ledger_state=before)
        legacy_before=read_json(_chain_record(root,legacy_manifest['ledger_boundary']))
    else:
        require(envelope.get('legacy_amendment') is None,'Unexpected legacy amendment')
        parent_inventory=protocol['code_sha256'];legacy=None;legacy_before=before
    require(node.get('parent_code_sha256')==parent_inventory and node.get('predecessor')==legacy,
            'Implementation predecessor differs')
    revised=node['amended_code_sha256']
    changed={name for name in set(parent_inventory)|set(revised) if parent_inventory.get(name)!=revised.get(name)}
    require(changed and not set(parent_inventory)-set(revised) and set(node['changed_files'])==changed,
            'Implementation change inventory differs')
    _snapshot(root,node['amended_source'],revised)
    if current is not None:require(current==revised,'Loaded implementation differs from chain head')
    assignment_path=_chain_record(root,node['input_assignment'])
    assignment=validate_input_assignment(path,assignment_path,ledger=before)
    require(node.get('allowed_job_ids')==assignment['allowed_job_ids'],'Code node dispatch scope differs')
    rule=validate_activation_boundary(protocol,assignment,before)
    require(node.get('activation_rule_sha256')==task_sha256(rule),'Reviewed activation rule differs')
    require(not set(assignment['allowed_job_ids']) & set(before['jobs']), 'An amended input was already claimed before activation')
    require(all(not (root/'runs'/name).exists() for name in assignment['allowed_job_ids'] if name not in (ledger or read_json(root/'campaign_budget.json'))['jobs']),
            'Unclaimed amended run directory is ambiguous')
    review=read_json(_chain_record(root,envelope['independent_review']))
    require(review.get('verdict')=='PASS' and review.get('approved_code_sha256')==revised
            and review.get('registration_protocol_sha256')==digest(path.read_bytes())
            and review.get('approved_node_sha256')==envelope['node']['sha256']
            and review.get('approved_input_assignment_sha256')==node['input_assignment']['sha256']
            and review.get('review_kind')=='prospective_source_and_input_review'
            and review.get('approved_activation_rule_sha256')==task_sha256(rule),
            'Independent review does not authorize this code/input/activation rule')
    require(activation.get('schema')=='mulref.input-activation/1' and activation.get('verdict')=='PASS'
            and activation.get('review_kind')=='automated_activation_invariant_verification_not_model_review'
            and activation.get('registration_protocol_sha256')==digest(path.read_bytes())
            and activation.get('approved_node_sha256')==envelope['node']['sha256']
            and activation.get('input_assignment_sha256')==node['input_assignment']['sha256']
            and activation.get('activation_rule_sha256')==task_sha256(rule)
            and activation.get('source_review_sha256')==envelope['independent_review']['sha256']
            and activation.get('checker',{}).get('sha256')==review.get('approved_activation_checker_sha256'),
            'Mechanical activation attestation differs from prospective review')
    _chain_record(root,activation['checker'])
    now=ledger if ledger is not None else read_json(root/'campaign_budget.json')
    require(now['limits']==before['limits'] and now['qualification_spent_nanodollars']==before['qualification_spent_nanodollars']
            and now['spent_nanodollars']>=before['spent_nanodollars']
            and all(now['jobs'].get(k)==v for k,v in before['jobs'].items())
            and all(now['blocks'].get(k)==v for k,v in before['blocks'].items()),'Pre-v3 claims, blocks or liabilities changed')
    require(set(now['jobs'])-set(before['jobs']) <= set(assignment['allowed_job_ids']), 'A post-v3 claim is outside the frozen whitelist')
    version={'version':node['version'],'path':chain_path.relative_to(root).as_posix(),
             'sha256':digest(chain_path.read_bytes()),'prior_job_count':len(before['jobs'])}
    context={'version':version,'node':node,'legacy_version':legacy,'_path':version['path'],'_sha256':version['sha256'],
             '_registration_sha256':digest(path.read_bytes()),'_node_sha256':envelope['node']['sha256'],'_assignment':assignment,'_activation':before,
             '_legacy_original_jobs':set(legacy_before['jobs']),'_root':str(root)}
    expected={}
    for phase,tasks in (('main',protocol['tasks']),('qualification',protocol['qualification_tasks'])):
        for task in tasks:
            for cell in protocol['cells']:
                name=phase+'_'+digest(task['instance_id'])[:16]+'_'+cell['id']+'_r0'
                require(name not in expected,'Duplicate registered job identity');expected[name]=(task,cell,phase)
    require(set(now['jobs'])<=set(expected),'Unregistered claim')
    for name,job in now['jobs'].items():
        task,cell,phase=expected[name]
        validate_job_binding(root,protocol,task,cell,phase,job,context,assignment)
    # A post-activation admission is indivisible: exactly the original scheduled
    # four-cell block, with the same input/code binding on every claim.
    from .campaign import schedule_campaign
    from .input_amendments import generation_binding
    new_jobs=set(now['jobs'])-set(before['jobs']);covered=set()
    expected_blocks={"main_"+digest(t['instance_id'])[:16]:(t,cells)
                     for t,cells in schedule_campaign(protocol)
                     if t['instance_id'] in assignment['tasks']}
    for name,block in now['blocks'].items():
        if name in before['blocks']:continue
        require(name in expected_blocks,'Unregistered post-activation block')
        task,cells=expected_blocks[name]
        names=['main_'+digest(task['instance_id'])[:16]+'_'+c['id']+'_r0' for c in cells]
        binding=generation_binding(path,task,assignment,context)
        require(block.get('jobs')==names and block.get('phase')=='main'
                and block.get('generation_binding')==binding,'Atomic block binding differs')
        require(set(names)<=new_jobs and not covered.intersection(names)
                and all(now['jobs'][j].get('block')==name for j in names),'Partial or duplicate post-activation admission')
        covered.update(names)
    require(covered==new_jobs,'Post-activation claim lacks its complete bound block')
    return context


def validate_job_binding(root,protocol,task,cell,phase,job,chain,assignment):
    """Return version/input facts after independently matching the ledger/artifacts."""
    from .input_amendments import (generation_binding,input_identity,read_json,require,
                                   task_sha256,regular,resolve_task_input)
    root=Path(root);name=phase+'_'+digest(task['instance_id'])[:16]+'_'+cell['id']+'_r0'
    legacy=name in chain['_activation']['jobs']
    if legacy:
        require(job==chain['_activation']['jobs'][name], 'Historical job changed')
        require('generation_binding' not in job,'Legacy claim was retroactively stamped')
        implementation=None if name in chain['_legacy_original_jobs'] else chain['legacy_version']
        identity={'version':'original_registered_inputs','assignment_sha256':None,'task_sha256':task_sha256(task)}
        binding=None;effective=task
    else:
        require(phase=='main' and name in assignment['allowed_job_ids'],'Unapproved new input assignment')
        binding=generation_binding(root/'protocol.json',task,assignment,chain)
        require(job.get('generation_binding')==binding,'Atomic ledger generation binding differs')
        implementation=chain['version'];identity=binding['input_protocol'];effective=resolve_task_input(task,assignment)
    require(job.get('phase')==phase,'Ledger phase changed')
    directory=root/'runs'/name
    if job['status'] in ('completed','infrastructure_fault'):
        result_path=regular(directory/'result.json');require(digest(result_path.read_bytes())==job['result_sha256'],'Result differs from ledger')
        result,attempt=read_json(result_path),read_json(directory/'attempt.json')
        for record in (result,attempt):
            require(record.get('protocol_sha256')==chain['_registration_sha256']
                    and (record.get('instance_id'),record.get('condition'),record.get('phase'),record.get('replicate'))==(task['instance_id'],cell['id'],phase,0), 'Attempt registration identity differs')
            require(record.get('implementation_amendment')==implementation,'Per-attempt implementation identity differs')
            require(record.get('source_inventory_sha256')==digest(json.dumps(effective['source_inventory'],sort_keys=True)),
                    'Per-attempt source inventory identity differs')
            if legacy:
                require(not any(k in record for k in ('input_protocol','implementation_version','generation_binding_sha256')),'Legacy attempt was retroactively stamped')
            else:
                require(record.get('input_protocol')==identity and record.get('implementation_version')==implementation_identity(chain)
                        and record.get('generation_binding_sha256')==task_sha256(binding)
                        and record.get('source_manifest_sha256')==effective['source_manifest_sha256'], 'Explicit v3 input/code identity missing or changed')
        if not legacy:
            packet=regular(root/effective['packet']).read_bytes() if cell['reference_policy']=='multiref' else b''
            prompt=regular(root/effective['prompt']).read_bytes()+b'\n'+protocol['common_guidance'].encode()+b'\n\n'+packet
            require(regular(directory/'prompt.txt').read_bytes()==prompt
                    and attempt.get('initial_prompt_sha256')==digest(prompt)
                    and attempt.get('initial_packet_sha256')==digest(packet)
                    and result.get('initial_prompt_sha256')==digest(prompt)
                    and result.get('initial_packet_sha256')==digest(packet), 'V3 initial prompt/packet differs from assigned input')
    return {'legacy':legacy,'implementation':implementation,'input_protocol':identity,
            'input_valid':name not in assignment['quarantined_job_ids'],'effective_task_sha256':task_sha256(effective),
            'missing_reason':'input_ineligible_heldout_alias' if name in assignment['quarantined_job_ids'] else None}
