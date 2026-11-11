"""Prospective input assignments, immutable quarantine, and offline CAS staging.

This module never creates a budget or changes a claim. Staging writes only to a
new external directory. Generation resolves installed assets in the original
campaign root; the optional overlay is a read-only offline validation facility.
"""
from copy import deepcopy
import json
from pathlib import Path

from .artifacts import digest, relative_path
from .workspace import validate_acceptance

SCHEMA = 'mulref.input-amendment/1'
VERSION = 'coreshop_alias_closure_v1'
POLICY = 'mulref.requirement-revision-feature-aliases/1'
INPUT_FIELDS = {'source_inventory','source_manifest','source_manifest_sha256',
                'prompt','prompt_sha256','packet','packet_sha256','metadata','metadata_sha256'}
FINAL = {'completed','infrastructure_fault'}


def require(value, message):
    if not value: raise ValueError(message)


def canonical(value):
    return (json.dumps(value,sort_keys=True,indent=2,ensure_ascii=False,allow_nan=False)+'\n').encode()


def task_sha256(task): return digest(canonical(task))


def regular(path):
    path=Path(path).absolute()
    require(path.is_file() and not any(p.is_symlink() for p in (path,*path.parents)), 'Unsafe/missing input evidence: '+str(path))
    return path


def read_json(path):
    def unique(pairs):
        result={}
        for k,v in pairs:
            require(k not in result,'Duplicate JSON field');result[k]=v
        return result
    return json.loads(regular(path).read_bytes(),object_pairs_hook=unique,
                      parse_constant=lambda _:(_ for _ in ()).throw(ValueError('Nonfinite JSON')))


def asset(root,name,overlay=None):
    relative_path(name);root=Path(root).absolute()
    original=root/name
    if overlay is not None:
        replacement=Path(overlay).absolute()/name
        if replacement.exists():
            regular(replacement)
            if original.exists():require(regular(original).read_bytes()==replacement.read_bytes(),'Offline overlay shadows original bytes')
            return replacement
    return regular(original)


def pinned(root,record,overlay=None):
    p=asset(root,record['path'],overlay)
    require(digest(p.read_bytes())==record['sha256'],'Input evidence hash changed: '+record['path'])
    return p


def job_ids(task,protocol):
    return ['main_'+digest(task['instance_id'])[:16]+'_'+c['id']+'_r0' for c in protocol['cells']]


def activation_rule(protocol, allowed_job_ids):
    allowed=set(allowed_job_ids);required=[]
    for phase,tasks in (("main",protocol["tasks"]),("qualification",protocol["qualification_tasks"])):
        for task in tasks:
            for cell in protocol["cells"]:
                name=phase+"_"+digest(task["instance_id"])[:16]+"_"+cell["id"]+"_r0"
                if name not in allowed:required.append(name)
    return {"schema":"mulref.input-activation-rule/1","required_job_ids":sorted(required),
            "required_finalized_job_count":len(required),"requires_unsealed_no_fault":True,
            "requires_all_clean_cells_finalized":True,"quality_outcomes_used":False}


def validate_activation_boundary(protocol,assignment,boundary):
    rule=activation_rule(protocol,assignment["allowed_job_ids"])
    require(assignment["activation_rule"]==rule,"Prospective activation rule changed")
    require(set(boundary["jobs"])==set(rule["required_job_ids"])
            and len(boundary["jobs"])==rule["required_finalized_job_count"],
            "Activation requires the entire clean panel and exact historical CoreShop claims")
    require(not boundary.get("sealed") and not boundary.get("sealing") and boundary.get("fault") is None
            and all(j.get("status") in FINAL for j in boundary["jobs"].values()),"Activation boundary is not drained/open/fault-free")
    require(protocol.get("synthetic") or rule["required_finalized_job_count"]==2548,"Unexpected production activation count")
    return rule


def _publish(path,raw):
    path=Path(path);require(not any(p.is_symlink() for p in (path,*path.parents)),'Unsafe stage path')
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():require(regular(path).read_bytes()==raw,'Existing staged bytes differ')
    else:
        with path.open('xb') as stream:stream.write(raw)


def _freeze_task(root,stage,base,prepared,prefix):
    for key in ('instance_id','project','view','feature_family','fold','acceptance'):
        require(prepared.get(key)==base.get(key),'Prepared task identity changed: '+key)
    source=Path(prepared['source']).absolute()
    require(source.is_dir() and not any(p.is_symlink() for p in (source,*source.parents))
            and not any(p.is_symlink() for p in source.rglob('*')),'Unsafe corrected source tree')
    files={};modes={};directories=[]
    for path in sorted(source.rglob('*')):
        name=path.relative_to(source).as_posix();relative_path(name)
        if path.is_dir():directories.append(name);continue
        require(path.is_file(),'Unsupported corrected source entry')
        raw=path.read_bytes();sha=digest(raw);files[name]=sha;modes[name]=path.stat().st_mode & 0o777
        original=root/'blobs'/sha
        if original.exists():require(regular(original).read_bytes()==raw,'Original CAS corrupted')
        else:_publish(stage/'blobs'/sha,raw)
    manifest={'files':files,'modes':modes,'directories':directories}
    manifest_name=prefix+'/source_manifest.json';_publish(stage/manifest_name,canonical(manifest))
    result=deepcopy(base);result.update(source_inventory=files,source_manifest=manifest_name,
                                       source_manifest_sha256=digest(canonical(manifest)))
    # Base prompts and all acceptance/requirement identities are fixed.
    require(regular(prepared['prompt']).read_bytes()==asset(root,base['prompt']).read_bytes(),'Base prompt changed')
    original_meta=read_json(asset(root,base['metadata']));new_meta=read_json(prepared['metadata'])
    for key in ('instance_id','project','view','requirement','target_interfaces'):
        require(new_meta.get(key)==original_meta.get(key),'Prepared metadata contract changed: '+key)
    packet=regular(prepared.get('packet',prepared.get('packets',{}).get('G'))).read_bytes()
    method=new_meta.get('methods',{}).get('G',{})
    require(method.get('packet_sha256')==digest(packet),'Prepared packet identity differs')
    for field,raw in (('packet',packet),('metadata',regular(prepared['metadata']).read_bytes())):
        name=prefix+'/'+field+('.json' if field=='metadata' else '.txt')
        _publish(stage/name,raw);result[field]=name;result[field+'_sha256']=digest(raw)
    return {'original_task_sha256':task_sha256(base),'effective_task':result}


def stage_input_amendment(protocol_path,prepared_spec,selection_boundary,output,*,evidence_paths=()):
    """Prepare root_additions and its data-only assignment; never activate it."""
    path=regular(protocol_path);root=path.parent;protocol=read_json(path)
    require(digest(path.read_bytes())==regular(path.with_suffix('.sha256')).read_text().strip(),'Registration changed')
    boundary=regular(selection_boundary);hold=read_json(boundary);prepared=read_json(prepared_spec)
    require(all(j.get('status') in FINAL for j in hold['jobs'].values()) and not hold.get('sealed') and not hold.get('sealing'), 'Selection boundary is not finalized and open')
    out=Path(output).absolute();require(not out.exists() and not out.is_relative_to(root),'Staging must be a new external directory')
    require(not any(p.is_symlink() for p in (out,*out.parents)),'Unsafe staging directory')
    original={t['instance_id']:t for t in protocol['tasks'] if t['project']=='coreshop'}
    provided={t['instance_id']:t for t in prepared['tasks']}
    require(len(provided)==len(prepared['tasks']) and set(provided)==set(original),'Preparation must cover exact registered CoreShop cohort')
    require(protocol.get('synthetic') or len(original)==40,'Unexpected production CoreShop cohort')
    stage=out/'root_additions';prefix='input_amendments/'+VERSION;stage.mkdir(parents=True)
    boundary_name=prefix+'/selection_boundary.json';_publish(stage/boundary_name,boundary.read_bytes())
    tasks={};controls={};allowed=[];quarantine=[]
    for tid,task in original.items():
        jobs=job_ids(task,protocol);present=[j in hold['jobs'] for j in jobs]
        require(not any(present) or all(present),'Partially admitted selection target')
        entry=_freeze_task(root,stage,task,provided[tid],prefix+'/tasks/'+digest(tid)[:16])
        controls[tid]=entry
        if any(present):quarantine.extend(jobs)
        else:tasks[tid]=entry;allowed.extend(jobs)
    require(protocol.get('synthetic') or (len(tasks)==26 and len(allowed)==104 and len(quarantine)==56),'Unexpected prospective amendment scope')
    evidence=[]
    for number,item in enumerate(evidence_paths):
        source=regular(item);name=prefix+'/evidence/'+f'{number:02d}_'+source.name
        _publish(stage/name,source.read_bytes());evidence.append({'path':name,'sha256':digest(source.read_bytes())})
    require(protocol.get('synthetic') or evidence,'Production input amendment requires reviewed preparation evidence')
    manifest={'schema':SCHEMA,'version':VERSION,'registration_protocol_sha256':digest(path.read_bytes()),
              'source_eligibility_policy':POLICY,'research_controls_changed':True,
              'change_kind':'prospective_input_eligibility_repair','selection_uses_generated_outcomes':False,
              'selection_boundary':{'path':boundary_name,'sha256':digest(boundary.read_bytes())},
              'allowed_job_ids':allowed,'quarantined_job_ids':quarantine,'activation_rule':activation_rule(protocol,allowed),'tasks':tasks,'control_tasks':controls,
              'control_policy':'preserve_original_controls_and_add_explicit_corrected_coreshop_stratum',
              'evidence':evidence,'registered_target_ids':[t['instance_id'] for t in protocol['tasks']],
              'registered_main_cells':protocol['maximum_main_attempts']}
    name=prefix+'/manifest.json';_publish(stage/name,canonical(manifest))
    validate_input_assignment(path,stage/name,ledger=hold,overlay_root=stage)
    _publish(out/'staging_receipt.json',canonical({'schema':'mulref.input-staging/1',
        'registration_protocol_sha256':digest(path.read_bytes()),'assignment':{'path':name,'sha256':digest(canonical(manifest))},
        'root_additions':str(stage),'files_sha256':{p.relative_to(stage).as_posix():digest(p.read_bytes()) for p in sorted(stage.rglob('*')) if p.is_file()},
        'provider_calls':0,'parent_ledger_mutations':0,'activation_authorized':False}))
    return manifest


def validate_input_assignment(protocol_path,assignment_path,*,ledger=None,overlay_root=None):
    path=regular(protocol_path);root=path.parent;protocol=read_json(path)
    require(digest(path.read_bytes())==regular(path.with_suffix('.sha256')).read_text().strip(),'Registration changed')
    assignment_path=regular(assignment_path)
    base=Path(overlay_root).absolute() if overlay_root else root
    require(assignment_path.is_relative_to(base),'Assignment must be installed in the campaign root')
    name=assignment_path.relative_to(base).as_posix();manifest=read_json(assignment_path)
    require(manifest.get('schema')==SCHEMA and manifest.get('version')==VERSION
            and manifest.get('registration_protocol_sha256')==digest(path.read_bytes())
            and manifest.get('source_eligibility_policy')==POLICY and manifest.get('research_controls_changed') is True
            and manifest.get('selection_uses_generated_outcomes') is False,'Unsupported input assignment identity/policy')
    require(manifest.get('control_policy')=='preserve_original_controls_and_add_explicit_corrected_coreshop_stratum','Unsupported control policy')
    original={t['instance_id']:t for t in protocol['tasks']};coreshop={k:v for k,v in original.items() if v['project']=='coreshop'}
    require(manifest.get('registered_target_ids')==list(original)
            and manifest.get('registered_main_cells')==protocol['maximum_main_attempts'],'Registered population changed')
    hold=read_json(pinned(root,manifest['selection_boundary'],overlay_root))
    require(not hold.get('sealed') and not hold.get('sealing') and all(j.get('status') in FINAL for j in hold['jobs'].values()),'Invalid selection boundary')
    expected_tasks=[];allowed=[];quarantine=[]
    for tid,t in coreshop.items():
        jobs=job_ids(t,protocol);present=[j in hold['jobs'] for j in jobs]
        require(not any(present) or all(present),'Partial original admission')
        if any(present):quarantine.extend(jobs)
        else:expected_tasks.append(tid);allowed.extend(jobs)
    require(set(manifest['tasks'])==set(expected_tasks) and set(manifest['control_tasks'])==set(coreshop)
            and manifest['allowed_job_ids']==allowed and manifest['quarantined_job_ids']==quarantine,'Assignment scope differs from immutable selection boundary')
    require(protocol.get('synthetic') or (len(allowed)==104 and len(quarantine)==56),'Production assignment scope differs')
    require(manifest.get('activation_rule')==activation_rule(protocol,allowed),'Prospective activation rule changed')
    seen=set()
    for tid,entry in manifest['control_tasks'].items():
        old=coreshop[tid];task=entry['effective_task']
        require(entry['original_task_sha256']==task_sha256(old),'Original task identity differs')
        require({k:v for k,v in task.items() if k not in INPUT_FIELDS}=={k:v for k,v in old.items() if k not in INPUT_FIELDS},'Non-input experimental fields changed')
        require(task['prompt']==old['prompt'] and task['prompt_sha256']==old['prompt_sha256'],'Original base prompt cannot be replaced')
        validate_acceptance(task['acceptance'])
        for field in ('source_manifest','prompt','packet','metadata'):
            pinned(root,{'path':task[field],'sha256':task[field+'_sha256']},overlay_root)
        source=read_json(asset(root,task['source_manifest'],overlay_root))
        require(source['files']==task['source_inventory'] and set(source['modes'])==set(source['files']),'Corrected source manifest mismatch')
        require(len(source['directories'])==len(set(source['directories'])),'Duplicate directory')
        for directory in source['directories']:relative_path(directory)
        for filename,h in source['files'].items():
            relative_path(filename);require(type(source['modes'][filename]) is int and 0<=source['modes'][filename]<=0o777,'Invalid source mode')
            require(isinstance(h,str) and len(h)==64 and all(c in '0123456789abcdef' for c in h),'Invalid source blob identity')
            if h not in seen:require(digest(asset(root,'blobs/'+h,overlay_root).read_bytes())==h,'Corrected CAS changed');seen.add(h)
        old_meta=read_json(asset(root,old['metadata']));new_meta=read_json(asset(root,task['metadata'],overlay_root))
        for key in ('instance_id','project','view','requirement','target_interfaces'):
            require(old_meta.get(key)==new_meta.get(key),'Requirement metadata changed')
        require(new_meta.get('methods',{}).get('G',{}).get('packet_sha256')==task['packet_sha256'],'Corrected packet provenance mismatch')
        if tid in manifest['tasks']:require(manifest['tasks'][tid]==entry,'Generation/control corrected input mismatch')
    for evidence in manifest['evidence']:pinned(root,evidence,overlay_root)
    if ledger is not None:
        require(all(ledger['jobs'].get(k)==v for k,v in hold['jobs'].items()) and all(ledger['blocks'].get(k)==v for k,v in hold['blocks'].items()),'Selection-boundary claims changed')
        require(ledger['limits']==hold['limits'] and ledger['qualification_spent_nanodollars']==hold['qualification_spent_nanodollars'],'Historical limits changed')
    return {**manifest,'_path':name,'_sha256':digest(assignment_path.read_bytes()),'_root':str(root),
            '_overlay_root':str(overlay_root) if overlay_root else None}


def resolve_task_input(task,assignment,*,control=False):
    table=assignment['control_tasks' if control else 'tasks'];entry=table.get(task['instance_id'])
    if entry is None:return deepcopy(task)
    require(entry['original_task_sha256']==task_sha256(task),'Effective-task lookup identity differs')
    return deepcopy(entry['effective_task'])


def input_identity(task,assignment,*,control=False):
    effective=resolve_task_input(task,assignment,control=control)
    corrected=task['instance_id'] in assignment['control_tasks' if control else 'tasks']
    return {'version':assignment['version'] if corrected else 'original_registered_inputs',
            'assignment_sha256':assignment['_sha256'] if corrected else None,'task_sha256':task_sha256(effective)}


def generation_binding(protocol_path,original_task,assignment,chain):
    require(not assignment.get('_overlay_root'),'Offline staged input cannot dispatch')
    task=resolve_task_input(original_task,assignment)
    return {'schema':'mulref.generation-binding/1',
            'registration_protocol_sha256':assignment['registration_protocol_sha256'],
            'implementation':chain['version'],'input_protocol':input_identity(original_task,assignment),
            'task_sha256':task_sha256(task),'source_manifest_sha256':task['source_manifest_sha256']}
