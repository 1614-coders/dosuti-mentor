"""macOS learning-block boundaries. No per-answer tool or automatic chat buffer."""
import argparse,json,os,sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from learning_block_store import CommitInterrupted,Transaction,PinnedJournal,append_many
import learning_block_events as be


def _gate(project,session,workspace_root,home):
    import project_mentor as pm,mentor_context
    from course import slug
    slug(session)
    p=pm.probe(project,workspace_root=workspace_root,explicit=True)
    if (p['root_status']!='confirmed' or p['identity_status']=='conflict' or p['binding_status']!='unchanged' or p['mode'] not in ('primary','on-demand')):
        raise ValueError('Enabled confirmed project policy and explicit block entry required')
    connected=mentor_context.binding(Path(p['root']),session,home)
    if not connected['enabled'] or connected['course_status']!='available':raise ValueError('Existing available course binding required')
    return p,connected


def _args(binding,session,home,**kw):
    return NS(course=Path(binding['course_path']),profile=binding['profile'],session=session,
              profiles_dir=Path(binding['profiles_dir']) if binding.get('profiles_dir') else None,
              learner_home=Path(home) if home else None,**kw)


def _basis(c,p,project,workspace_root,session,home):
    return json.loads(json.dumps(dict(project=str(Path(project).absolute()),workspace_root=str(Path(workspace_root).absolute()) if workspace_root else None,
        session=session,home=str(Path(home).absolute()) if home else None,binding=c['binding'],
        policy={k:p[k] for k in ('project_id','revision','settings_sha256','directory')},revisions=c['revisions'],
        course_identity=c['course_identity'],unit_id=c['current_lesson']['unit'],unit_sha256=c['unit_sha256'],lesson_id=c['current_lesson']['lesson_id'])))


def _fresh(p,connected,basis,session,home,store=None):
    import mentor_context
    c=store.context(p,connected,session,home,basis['lesson_id']) if getattr(store,'lecture',False) else mentor_context.learning(p,chat=session,home=home)
    if c['status']!='ready':raise ValueError('Fresh block context unavailable: '+str(c.get('diagnostic')))
    now=_basis(c,p,basis['project'],basis['workspace_root'],session,home)
    if getattr(store,'lecture',False):now['lecture']=c['lecture']
    if 'goal_plan' in basis:now['goal_plan']=basis['goal_plan']
    old=deepcopy(basis)
    # The caller supplies the new journal revision after each confirmed boundary.
    now['revisions'].pop('journal',None);old['revisions'].pop('journal',None)
    if now!=old:raise ValueError('Block policy, binding, preferences, lesson or source changed; no rebase')
    return c


def _run(project,session,workspace_root,home,operation,lecture=None,block_id=None):
    import unit_learning as ul
    from learning_tools import learner
    from storage_lock import file_lock
    if sys.platform!='darwin':raise ValueError('Learning blocks require macOS; no fallback')
    p,connected=_gate(project,session,workspace_root,home);binding=connected['binding'];a=_args(binding,session,home)
    folder=learner(a);state=Transaction()
    try:
        from contextlib import ExitStack
        if lecture is not None:
            from learning_block_lecture import LegacyJournal
            adapter=LegacyJournal(a,state,lecture,block_id)
        else:adapter=PinnedJournal(a.course,folder,state)
        with state.scope(adapter) as store:
            with ExitStack() as scopes:
                if lecture is not None:
                    scopes.enter_context(state.scope(file_lock(a.course/'lessons'/store.chosen['lesson']/'.lesson.lock',directory_fd=store.lesson_fd)))
                    scopes.enter_context(state.scope(file_lock(folder/'cursor.lock',directory_fd=store.parent)))
                    scopes.enter_context(state.scope(store.transaction()))
                else:
                    scopes.enter_context(state.scope(file_lock(a.course/'.study-units.lock',directory_fd=store.root)))
                    scopes.enter_context(state.scope(file_lock(folder/'unit-learning.lock',directory_fd=store.parent)))
                store.guard.check()
                if lecture is not None:store.verify_db()
                j=store.journal() if lecture is not None else ul.load(folder/'unit-learning.json')
                result=operation(p,connected,j,store,state,a)
                fields=('commit_id','payload_hash','block_id','revision_start','revision_end','scope_hash','outcome','revision')
                if all(k in result for k in fields):
                    state.receipt={k:result[k] for k in fields}
                    if lecture is None:state.outcome=result['outcome']
                    else:state.observed_receipt(state.receipt)
                store.guard.check()
                if lecture is not None:store.verify_db()
                return result
    except BaseException as e:
        state.failed(e)
        if state.receipt is not None or len(state.failures)>1 or state.outcome=='unknown':
            failure=state.interruption()
            if state.candidate:failure.add_note('Candidate retained if present: '+state.candidate)
            raise failure from state.failures[0]
        if lecture is not None:
            import sqlite3
            if isinstance(e,sqlite3.Error):raise ValueError('Legacy SQLite operation unavailable: '+str(e)) from e
        raise


def _events(j,basis,pairs):
    import course
    return [dict(revision=j['revision']+i,at=course.now(),unit=basis['unit_id'],unit_sha256=basis['unit_sha256'],session=basis['session'],type=kind,value=deepcopy(value)) for i,(kind,value) in enumerate(pairs,1)]


def _receipt(j,basis,block_id,commit_id,payload_hash,length):
    return dict(commit_id=commit_id,payload_hash=payload_hash,block_id=block_id,revision_start=j['revision']+1,revision_end=j['revision']+length,
                scope_hash=be.digest(basis),outcome='confirmed',revision=j['revision']+length)


def _validate_trial(j,events,unit):
    import unit_learning as ul
    from practice_support import replay
    from adaptive_learning import validate_event_time
    lessons=deepcopy(j.get('_lesson_states',{}));tasks=deepcopy(j.get('_practice_tasks',{}));help_index=dict(j.get('_help_index',{}))
    blocks=deepcopy(j.get('_blocks',{}));commits=deepcopy(j.get('_block_commits',{}))
    for e in events:
        ul.validate(e['value'],e['type']);validate_event_time(e)
        if e['type']=='assessment' or (e['type']=='practice' and e['value']['action']=='task'):
            if any(i>len(unit['criteria']) for i in e['value']['criteria']):raise ValueError('Unknown criterion index')
        if not ul.apply_lesson_state(lessons,e):raise ValueError('Duplicate lifecycle transition')
        replay(tasks,e,lessons,help_index)
        if e['type']=='learning_block':be.replay(blocks,commits,e)


def _saved(store,state,j,basis,block_id,commit_id,action,payload,pairs,unit):
    checksum=be.digest(dict(action=action,block_id=block_id,packet=payload,expected_revision=j['revision']))
    receipt=_receipt(j,basis,block_id,commit_id,checksum,len(pairs)+1)
    marker=dict(action=action,block_id=block_id,commit_id=commit_id,payload_hash=checksum,receipt=receipt)
    marker['basis' if action=='begin' else 'packet']=deepcopy(payload)
    events=_events(j,basis,pairs+[('learning_block',marker)])
    _validate_trial(j,events,unit)
    if getattr(store,'lecture',False):store.publish_events(events,j['revision'],receipt)
    else:append_many(store,events,j['revision'],receipt)
    # Confirm a validated replay, not merely a successful rename.
    import unit_learning as ul
    fresh=store.journal() if getattr(store,'lecture',False) else ul.load(store.folder/'unit-learning.json')
    if fresh.get('_block_commits',{}).get(commit_id)!=marker:raise OSError('Block commit verification failed')
    return deepcopy(receipt)


def begin(project,*,session,operation_id,workspace_root=None,home=None,lecture=None,goal_plan=None):
    """One context load at block entry; existing selected modern lesson only."""
    from course import slug
    slug(operation_id)
    check_goal=None
    goal_course=None
    if goal_plan is not None:
        from source_integrity import digest
        from learning_block_lecture import selection
        digest(goal_plan,'Goal plan ID')
        lecture=selection(lecture)
    def operation(p,connected,j,store,state,args):
        import mentor_context,unit_learning as ul
        if check_goal is not None:
            if args.course.resolve()!=goal_course:
                raise ValueError('Course binding changed during Goal handoff')
            check_goal()
            store.check_goal=check_goal
        instance='video-'+be.digest(operation_id)[:32]
        c=store.context(p,connected,session,home,instance) if lecture is not None else mentor_context.learning(p,chat=session,home=home)
        if c['status']!='ready' or not c.get('current_lesson',{}).get('lesson_id') or not c['current_lesson'].get('unit'):
            raise ValueError('Select an existing modern unit lesson before opening a block')
        b=_basis(c,p,project,workspace_root,session,home)
        if check_goal is not None:
            b['goal_plan']=goal_plan
        if lecture is not None:
            b['lecture']=c['lecture'];u=store.unit(c);view=None
        else:view=ul.learn_unit(_args(c['binding'],session,home,unit_id=b['unit_id'],lesson_id=b['lesson_id'],compact=True))
        prior=j.get('_block_commits',{}).get(operation_id)
        if prior:
            old=deepcopy(prior.get('basis',{}));now=deepcopy(b)
            old.get('revisions',{}).pop('journal',None);now['revisions'].pop('journal',None)
            if prior['action']!='begin' or old!=now:
                raise ValueError('Begin ID belongs to another scope or payload')
            if check_goal is not None:
                check_goal()
            receipt=prior['receipt'];block_id=prior['block_id']
            if lecture is None:state.receipt=receipt;state.outcome='confirmed'
            else:state.observed_receipt(receipt)
        else:
            if any(v['basis']['session']==session and v['status'] in ('open','practice_pending') for v in j.get('_blocks',{}).values()):raise ValueError('Recover or finish the existing open block first')
            if c['revisions']['journal']!=j['revision']:raise ValueError('Context revision changed')
            block_id=operation_id
            if lecture is None and j['_lesson_states'][b['lesson_id']]['status']!='active':raise ValueError('Resume the existing paused lesson before opening a block')
            u=store.unit(c) if lecture is not None else view['unit']
            if u['stale']:raise ValueError('Unit source changed')
            if check_goal is not None:
                check_goal()
            receipt=_saved(store,state,j,b,block_id,operation_id,'begin',b,[store.context_event(b,j,c)] if lecture is not None else [],u)
        # Material is returned once, not copied into a second persistent progress store.
        if lecture is not None:
            from cli_output import preferences
            return dict(receipt,block_status=j.get('_blocks',{}).get(block_id,{}).get('status','open'),block_id=block_id,unit_sha256=b['unit_sha256'],backend='lecture',context=dict(kind='lecture',material=c['material'],provenance=c['lecture'],preferences=preferences(c['preferences']),legacy_progress=c['legacy_progress'],learning_checkpoint=c['checkpoint']),intermediate_tool_calls_required=0,recovery='chat_history_only',notice='Unflushed answers depend on exact chat history; no hooks buffer.')
        from cli_output import compact
        projection=compact('learn-unit',view)
        return dict(receipt,block_status=j.get('_blocks',{}).get(block_id,{}).get('status','open'),block_id=block_id,unit_sha256=b['unit_sha256'],context=dict(unit=projection['unit'],preferences=projection['preferences'],learning=projection['learning'],learning_intent=projection['learning_intent'],learning_progress=projection['learning_progress'],lesson=c['current_lesson']),
                    intermediate_tool_calls_required=0,recovery='chat_history_only',notice='Unflushed answers depend on exact available chat history; no automatic hooks buffer.')
    if goal_plan is None:
        return _run(project,session,workspace_root,home,operation,lecture=lecture,block_id=operation_id)
    from goal_preparation import goal_handoff
    _,connected=_gate(project,session,workspace_root,home)
    goal_course=Path(connected['binding']['course_path']).resolve()
    with goal_handoff(goal_course,lecture,goal_plan) as check_goal:
        return _run(project,session,workspace_root,home,operation,lecture=lecture,block_id=operation_id)


def submit(project,*,session,block_id,operation_id,action,packet,expected_revision,workspace_root=None,home=None,lecture=None):
    from course import slug
    slug(block_id);slug(operation_id);be.packet(packet,action)
    if type(expected_revision) is not int or expected_revision<0:raise ValueError('Expected revision required')
    checksum=be.digest(dict(action=action,block_id=block_id,packet=packet,expected_revision=expected_revision))
    def operation(p,connected,j,store,state,args):
        import unit_learning as ul
        bstate=j.get('_blocks',{}).get(block_id)
        if bstate is None:raise ValueError('Unknown block; recover existing scope')
        b=bstate['basis']
        if (b['session'],b['binding'],b['project'])!=(session,connected['binding'],str(Path(project).absolute())):raise ValueError('Block belongs to another scope')
        prior=j.get('_block_commits',{}).get(operation_id)
        if prior:
            if prior['block_id']!=block_id or prior['payload_hash']!=checksum:raise ValueError('Commit ID reused with another payload')
            if lecture is None:state.receipt=prior['receipt'];state.outcome='confirmed'
            else:state.observed_receipt(prior['receipt'])
            return deepcopy(prior['receipt'])
        if j['revision']!=expected_revision:raise ValueError('Journal revision conflict; preserve pending packet')
        allowed={'flush':('open',),'result':('practice_pending',),'pause':('open','practice_pending','result_recorded'),'end':('open','practice_pending','result_recorded'),'resume':('paused',)}
        if bstate['status'] not in allowed[action]:raise ValueError('Block lifecycle conflict')
        c=_fresh(p,connected,b,session,home,store)
        unit=store.unit(c) if lecture is not None else ul.learn_unit(_args(c['binding'],session,home,unit_id=b['unit_id'],lesson_id=b['lesson_id'],compact=True))['unit']
        if unit['stale'] or unit['content_sha256']!=b['unit_sha256']:raise ValueError('Unit/source changed')
        pairs=[]
        if action=='resume':pairs.append(('lesson_state',dict(action='resume',lesson_id=b['lesson_id'])))
        elif action=='result':
            task=bstate['final_task']
            for h in packet['help']:pairs.append(('practice',dict(h,action='help',task_id=task['id'])))
            pairs.append(('assessment',dict(stage=packet['stage'],details=packet['details'],question=task['question'],answer=packet['answer'],hints=packet['hints'],criteria=task['criteria'],task_id=task['id'])))
        else:
            for row in packet['interactions']:
                if any(i>len(unit['criteria']) for i in row['assessment']['criteria']):raise ValueError('Unknown formative criterion')
            checkpoint=dict(packet['checkpoint'],lesson_id=b['lesson_id'])
            if action=='flush':
                pairs.append(('checkpoint',checkpoint));pairs.append(('practice',dict(packet['final_task'],action='task',lesson_id=b['lesson_id'])))
            else:pairs.append(('lesson_state',dict(action='pause' if action=='pause' else 'complete',lesson_id=b['lesson_id'],checkpoint=checkpoint)))
        return _saved(store,state,j,b,block_id,operation_id,action,packet,pairs,unit)
    return _run(project,session,workspace_root,home,operation,lecture=lecture,block_id=block_id)


def recover(project,*,session,block_id,workspace_root=None,home=None,lecture=None):
    def operation(p,connected,j,store,state,args):
        found=j.get('_blocks',{}).get(block_id)
        if found is None or found['basis']['session']!=session or found['basis']['binding']!=connected['binding']:raise ValueError('Block not found in selected scope')
        if lecture is not None and found['commits']:
            # Keep the latest validated logical Receipt before durability ack.
            state.observed_receipt(deepcopy(max(found['commits'].values(),key=lambda receipt:receipt['revision_end'])))
        return dict(block_id=block_id,revision=j['revision'],state=found,unflushed_recovery='only_if_exact_chat_history_available',automatic_replay=False)
    return _run(project,session,workspace_root,home,operation,lecture=lecture,block_id=block_id)


def error_details(error):
    return dict(type=type(error).__name__,message=str(error),errno=getattr(error,'errno',None))


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['begin','begin-goal','flush','result','pause','end','resume','recover'])
    p.add_argument('--project',type=Path,required=True);p.add_argument('--workspace-root',type=Path);p.add_argument('--home',type=Path)
    p.add_argument('--session',required=True);p.add_argument('--block-id');p.add_argument('--operation-id');p.add_argument('--packet-file',type=Path);p.add_argument('--expected-revision',type=int)
    p.add_argument('--lecture',action='store_true');p.add_argument('--lecture-file',type=Path)
    p.add_argument('--goal-plan')
    a=p.parse_args()
    if a.action=='begin-goal' and (not a.goal_plan or not a.lecture_file):
        p.error('begin-goal requires --goal-plan and --lecture-file')
    if a.action!='begin-goal' and a.goal_plan is not None:
        p.error('--goal-plan requires begin-goal')
    kw=dict(project=a.project,session=a.session,workspace_root=a.workspace_root,home=a.home)
    try:
        if a.lecture_file:
            from learning_cycle import read_input
            kw['lecture']=read_input(a.lecture_file)
        elif a.lecture:kw['lecture']=True
        if a.action in ('begin','begin-goal'):value=begin(**kw,operation_id=a.operation_id,goal_plan=a.goal_plan)
        elif a.action=='recover':value=recover(**kw,block_id=a.block_id)
        else:
            from learning_cycle import read_input
            value=submit(**kw,block_id=a.block_id,operation_id=a.operation_id,action=a.action,packet=read_input(a.packet_file),expected_revision=a.expected_revision)
    except CommitInterrupted as e:
        from learning_block_store import interruption_details
        print(json.dumps(interruption_details(e),ensure_ascii=False),file=sys.stderr);return 2
    except KeyboardInterrupt as e:
        print(json.dumps(dict(error='block_not_submitted',saved=False,outcome='not_submitted',receipt=None,cause=error_details(e),cleanup_errors=[])),file=sys.stderr);return 2
    except (ValueError,OSError,RuntimeError,TypeError) as e:
        print(json.dumps(dict(error=type(e).__name__,message=str(e),saved=False),ensure_ascii=False),file=sys.stderr);return 2
    # The operation has returned: a delivery failure cannot undo its known commit.
    try:
        print(json.dumps(value,ensure_ascii=False,indent=2))
        sys.stdout.flush()
    except (KeyboardInterrupt,ValueError,OSError,RuntimeError,TypeError) as e:
        receipt=None if a.action=='recover' else {k:value[k] for k in (
            'commit_id','payload_hash','block_id','revision_start','revision_end',
            'scope_hash','outcome','revision')}
        print(json.dumps(dict(error='block_response_delivery_failed',saved=False,
                              outcome=value.get('outcome','not_submitted'),receipt=receipt,
                              cause=error_details(e),cleanup_errors=[]),ensure_ascii=False),file=sys.stderr)
        return 2
    return 0


if __name__=='__main__':sys.exit(main())
