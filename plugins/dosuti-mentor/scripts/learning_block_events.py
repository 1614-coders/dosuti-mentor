"""Versioned block events in the existing unit journal; drafts never grade a learner."""
import hashlib,json
from copy import deepcopy


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def packet(value, action):
    from unit_learning import text,validate as validate_event
    from course import slug
    if not isinstance(value,dict):raise ValueError('Block packet must be an object')
    if action=='resume':
        if value:raise ValueError('Resume packet must be empty')
        return
    if action=='result':
        if set(value)!={'answer','stage','details','hints','help'}:raise ValueError('Invalid practice result fields')
        text(value['answer'],'actual practice answer');text(value['details'],'practice details')
        if value['stage'] not in ('solved_independently','practice_with_help','needs_review'):raise ValueError('Invalid practice result stage')
        if type(value['hints']) is not int or not 0<=value['hints']<=100:raise ValueError('Invalid hint count')
        helps=value['help']
        if not isinstance(helps,list) or len(helps)>20:raise ValueError('Bounded help list required')
        from practice_support import validate as pv
        for h in helps:
            if not isinstance(h,dict) or set(h)!={'level','content','request'}:raise ValueError('Invalid help')
            pv(dict(h,action='help',task_id='validation'))
        return
    required={'interactions','checkpoint'}|({'final_task'} if action=='flush' else set())
    if action not in ('flush','pause','end') or set(value)!=required:raise ValueError('Invalid block packet fields')
    validate_event(value['checkpoint'],'checkpoint')
    if 'lesson_id' in value['checkpoint']:raise ValueError('Checkpoint lesson is supplied by the block')
    rows=value['interactions']
    if not isinstance(rows,list) or len(rows)>32:raise ValueError('Block requires at most 32 interactions; never truncate')
    seen=set()
    for row in rows:
        if not isinstance(row,dict) or set(row)!={'id','question','answer','assessment','help_before','help_after'}:raise ValueError('Invalid interaction fields')
        slug(row['id'])
        if row['id'] in seen:raise ValueError('Duplicate interaction ID')
        seen.add(row['id']);text(row['question'],'question');text(row['answer'],'actual answer',True)
        a=row['assessment']
        if not isinstance(a,dict) or set(a)!={'result','rationale','criteria'}:raise ValueError('Invalid formative assessment')
        if a['result'] not in ('correct','partial','incorrect','uncertain'):raise ValueError('Unknown formative result')
        text(a['rationale'],'assessment rationale')
        if row['answer'] is None and a['result']!='uncertain':raise ValueError('Absent answer cannot receive a definite assessment')
        criteria=a['criteria']
        if not isinstance(criteria,list) or len(criteria)>50 or any(type(i) is not int or not 1<=i<=50 for i in criteria) or len(criteria)!=len(set(criteria)):raise ValueError('Invalid formative criteria')
        for name in ('help_before','help_after'):
            if not isinstance(row[name],list) or len(row[name])>20:raise ValueError('Invalid help sequence')
            for h in row[name]:text(h,'actual help')
    if action=='flush':
        task=value['final_task']
        if not isinstance(task,dict) or set(task)!={'id','question','criteria','rationale'}:raise ValueError('Invalid final task')
        validate_event(dict(task,action='task'),'practice')
    if len(json.dumps(value,ensure_ascii=False).encode())>262144:raise ValueError('Block packet too large; no truncation')


def validate(value):
    from course import slug
    from source_integrity import digest as checksum
    if not isinstance(value,dict) or value.get('action') not in ('begin','flush','result','pause','end','resume'):raise ValueError('Invalid block event')
    action=value['action'];fields={'action','block_id','commit_id','payload_hash','receipt','basis' if action=='begin' else 'packet'}
    if set(value)!=fields:raise ValueError('Invalid block event fields')
    slug(value['block_id']);slug(value['commit_id']);checksum(value['payload_hash'])
    receipt=value['receipt']
    if not isinstance(receipt,dict) or set(receipt)!={'commit_id','payload_hash','block_id','revision_start','revision_end','scope_hash','outcome','revision'}:raise ValueError('Invalid block Receipt')
    for k in ('revision_start','revision_end','revision'):
        if type(receipt[k]) is not int or receipt[k]<1:raise ValueError('Invalid receipt revision')
    if receipt['revision_start']>receipt['revision_end'] or receipt['revision']!=receipt['revision_end'] or receipt['outcome']!='confirmed':raise ValueError('Invalid receipt range')
    for k in ('commit_id','payload_hash','block_id'):
        if receipt[k]!=value[k]:raise ValueError('Receipt does not match commit')
    checksum(receipt['scope_hash'])
    payload=value.get('basis') if action=='begin' else value['packet']
    if digest(dict(action=action,block_id=value['block_id'],packet=payload,expected_revision=receipt['revision_start']-1))!=value['payload_hash']:
        raise ValueError('Block payload checksum changed')
    if action=='begin':
        b=value['basis']
        fields={'project','workspace_root','session','home','binding','policy','revisions','course_identity','unit_id','unit_sha256','lesson_id'}
        if not isinstance(b,dict) or set(b) not in (fields,fields|{'lecture'},fields|{'lecture','goal_plan'}):
            raise ValueError('Invalid block basis')
        if 'goal_plan' in b:
            checksum(b['goal_plan'])
        if 'lecture' in b:
            if not isinstance(b['lecture'],dict) or set(b['lecture'])!={'selection','source','evidence_sha256','lesson_sha256'}:raise ValueError('Invalid lecture provenance')
            checksum(b['lecture']['evidence_sha256']);checksum(b['lecture']['lesson_sha256'])
        slug(b['unit_id']);slug(b['lesson_id']);slug(b['session']);checksum(b['unit_sha256'])
        if not isinstance(b['binding'],dict) or not isinstance(b['policy'],dict) or not isinstance(b['revisions'],dict):raise ValueError('Invalid block authority')
    else:packet(value['packet'],action)


def replay(blocks, commits, event):
    v=event['value'];validate(v)
    if v['receipt']['revision_end']!=event['revision']:raise ValueError('Receipt revision differs from journal')
    if v['commit_id'] in commits:raise ValueError('Duplicate block commit ID')
    if v['action']=='begin':
        if v['block_id'] in blocks:raise ValueError('Duplicate block ID')
        b=v['basis']
        if event['session']!=b['session'] or event['unit']!=b['unit_id'] or event['unit_sha256']!=b['unit_sha256']:raise ValueError('Block basis does not match event')
        state=dict(basis=deepcopy(b),status='open',resume_status='open',packets=[],commits={},final_task=None)
        blocks[v['block_id']]=state
    else:
        state=blocks.get(v['block_id'])
        if state is None:raise ValueError('Block missing')
        b=state['basis']
        if (event['session'],event['unit'],event['unit_sha256'])!=(b['session'],b['unit_id'],b['unit_sha256']):raise ValueError('Block scope changed')
        allowed={'flush':('open',),'result':('practice_pending',),'pause':('open','practice_pending','result_recorded'),'end':('open','practice_pending','result_recorded'),'resume':('paused',)}
        if state['status'] not in allowed[v['action']]:raise ValueError('Block lifecycle conflict')
        seen={row['id'] for p in state['packets'] for row in p.get('interactions',[])}
        if any(row['id'] in seen for row in v['packet'].get('interactions',[])):
            raise ValueError('Duplicate interaction ID; submit only the pending delta')
        state['packets'].append(deepcopy(v['packet']))
        if v['action']=='pause':state['resume_status']=state['status']
        state['status']=state['resume_status'] if v['action']=='resume' else {'flush':'practice_pending','result':'result_recorded','pause':'paused','end':'closed'}[v['action']]
        if v['action']=='flush':state['final_task']=deepcopy(v['packet']['final_task'])
    if v['receipt']['scope_hash']!=digest(state['basis']):raise ValueError('Receipt scope changed')
    state['revision']=event['revision'];state['commits'][v['commit_id']]=deepcopy(v['receipt']);commits[v['commit_id']]=deepcopy(v)
