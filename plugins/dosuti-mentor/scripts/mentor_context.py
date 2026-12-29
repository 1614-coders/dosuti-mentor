"""Read-only, operation-scoped mentor context. Existing learning files remain authority."""
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace as NS
import project_mentor


def policy(project=None, *, workspace_root=None, explicit=False):
    return project_mentor.probe(project, workspace_root=workspace_root, explicit=explicit)


def binding(project, chat=None, home=None):
    """Existing project/chat binding first, then legacy managed-home keys; never adopt."""
    import connection
    from bootstrap import default_home
    from managed_storage import safe, validate, MARKER
    state=connection.status(project,chat)
    if state['scope'] is not None:return state
    candidate=Path(home) if home is not None else default_home()
    if not (candidate/MARKER).exists():return state
    location=validate(safe(candidate))
    project_key='project-'+hashlib.sha256(os.path.normcase(str(project)).encode()).hexdigest()[:32]
    key=('context-'+hashlib.sha256((project_key+':'+chat).encode()).hexdigest()[:32]) if chat else project_key
    _,bindings=connection.read(location)
    if key in bindings['chats']:return connection.status(location,key)
    # Match the existing default profile rule; never choose an arbitrary other chat.
    legacy=connection.status(location)
    profile=(legacy.get('binding') or {}).get('profile','default')
    group='project-group-'+hashlib.sha256((project_key+':'+profile).encode()).hexdigest()[:32]
    if chat and group in bindings['chats']:return connection.status(location,group)
    # The home-wide legacy binding alone is not consent to attach this project.
    return state


def pending_work(journal, units):
    """Project each task's own unit/version, attempt and lesson lifecycle."""
    from practice_support import view as practice_view
    lessons=journal.get('_lesson_states',{});pending=[]
    for name,unit in units.items():
        for task in practice_view(journal.get('_practice_tasks',{}),unit):
            if not task['valid'] or (task['last_attempt'] and task['last_attempt']['stage'] in ('solved_independently','checked_later')):
                continue
            identity=task.get('lesson_id')
            if identity is not None:
                lesson=lessons.get(identity)
                if (lesson is None or lesson['status'] not in ('active','paused') or
                        (lesson['context']['unit'],lesson['context']['unit_sha256'])!=(name,unit['content_sha256'])):
                    continue
            pending.append(dict(task,unit=name,unit_sha256=unit['content_sha256']))
    return sorted(pending,key=lambda task:task['revision'])


def learning(probe, *, chat=None, home=None, action='continue'):
    """One validated snapshot/replay, no mutation and no persistent cache.

    This wrapper deliberately owns the same snapshot used by _study_next. Calling
    its public retry wrapper here would create another snapshot/cache and lose
    the one-replay property when reading the selected task from the same journal.
    """
    import adaptive_learning, connection, read_snapshot, study_units, unit_learning
    from learning_tools import preferences, learner
    root=Path(probe['root'])
    base=dict(schema='mentor_context_v1',status='unavailable',diagnostic=None,
              project_id=probe['project_id'],mode=probe['mode'],binding=None,
              current_lesson=None,pending_tasks=[],sources=[],next_actions=[],saved=False)
    try:
        with read_snapshot.operation(), read_snapshot.snapshot():
            for name in ('.dosuti-mentor.json','.lecture-tutor.json'):read_snapshot.watch(root/name)
            connected=binding(root,chat,home);base['connection']=connected
            if not connected['enabled']:
                return dict(base,status='selection_required',diagnostic='Course selection required; no binding inferred')
            base['binding']=connected['binding']
            if connected['course_status']!='available':
                return dict(base,diagnostic=connected.get('error','Connected course unavailable'))
            selected=connected['binding'];course=Path(selected['course_path'])
            # Pin/validate the selected course directory for the whole read.
            parent=project_mentor.open_directory(course)
            try:
                course_identity=project_mentor.identity(parent)
                read_snapshot.watch(course);read_snapshot.watch(course/'course.json')
                args=NS(course=course,profile=selected['profile'],session=chat,
                        profiles_dir=Path(selected['profiles_dir']) if selected.get('profiles_dir') else None,
                        learner_home=Path(home) if home is not None else None,limit=5,
                        knowledge_map=action=='knowledge',knowledge_offset=0)
                prefs=preferences(args)
                state=adaptive_learning._study_next(args)
                base.update(preferences={k:prefs[k] for k in ('effective','onboarding_mode','onboarding_pending','course_settings_choices')},
                            course_identity=course_identity)
                if not state['valid']:
                    return dict(base,diagnostic=state.get('reason') or state.get('returning',{}).get('reason') or 'Learning state cannot be verified',
                                topic_queue=state.get('topic_queue'))
                if len(state['saved_units'])!=min(state['saved_unit_count'],args.limit):
                    return dict(base,diagnostic='Inconsistent bounded learning summary')
                returning=state['returning']
                points=returning['continuations']
                total=returning['continuation_count']
                registry=study_units.load(course,include_history=False)  # same snapshot cache
                journal=unit_learning.load(learner(args)/'unit-learning.json',compact=True,history_limit=100)
                current=returning.get('stopped_at')
                from learning_block_lecture import summaries
                lecture_blocks=summaries(args)
                owned=[b for b in lecture_blocks if b['owner_session']==chat]
                live=[b for b in owned if b['status'] in ('open','practice_pending')]
                candidates=live or owned
                if candidates and not (current or {}).get('unit'):
                    if len(candidates)==1:
                        selected_block=candidates[0]
                        current=dict(kind='lesson',lesson=selected_block['lesson'],time=selected_block['start'],block_id=selected_block['block_id'],status=selected_block['status'],requires_material_revalidation=True)
                        total=1
                    else:current=None;total=len(candidates)
                lessons=journal.get('_lesson_states',{})
                # Explicit next-step requests may propose a target from the
                # accepted, still valid curriculum. This never starts a lesson.
                if current is None and not total and action=='next':
                    plan=state['learning_intent'].get('plan')
                    if plan and not plan['needs_review'] and plan.get('curriculum'):
                        demonstrated=set(state['learning_progress']['demonstrated_units'])
                        sequence=[lesson['id'] for module in plan['curriculum']['modules'] for lesson in module['lessons']]
                        target=next((unit for unit in sequence if unit in registry['units'] and unit not in demonstrated),None)
                        if target is not None:
                            current=dict(unit=target,lesson_id=None,kind='unit',status='proposed_next_lesson',requires_consent=True)
                if current is None and not total:
                    names=list(registry['units'])
                    # A unique topic may be selected before its first lesson, but
                    # completed lessons are not a new not_started continuation.
                    if len(names)==1 and not any(s['context']['unit']==names[0] for s in lessons.values()):
                        recorded=any(e['unit']==names[0] for e in journal['events']) or any(k[0]==names[0] for k in journal.get('_practice_tasks',{}))
                        status='no_active_lesson' if recorded else 'not_started'
                        current=dict(unit=names[0],lesson_id=None,kind='unit',status=status)
                name=current.get('unit') if current else None
                # Pending work exists independently of a selected lesson. Only
                # current unit versions can supply tasks; validate their sources.
                task_units={key[0] for key in journal.get('_practice_tasks',{})
                            if key[0] in registry['units'] and key[1]==registry['units'][key[0]]['content_sha256']}
                requested=task_units|({name} if name in registry['units'] else set())
                checked=study_units.checked_units(course,registry,sorted(requested),include_contexts=False)
                if name in registry['units']:
                    unit=checked[name]
                    if unit['stale']:
                        return dict(base,diagnostic='Selected unit sources require review',source_error=unit['reasons'])
                    base.update(sources=unit['sources'],unit_sha256=unit['content_sha256'],
                                unit={k:unit[k] for k in ('id','title','goal','criteria') if k in unit})
                pending=pending_work(journal,{key:checked[key] for key in task_units})
                base.update(pending_tasks=pending[:5],pending_task_count=len(pending))
                needs_selection=action!='knowledge' and (total>1 or current is None)
                base.update(status='selection_required' if needs_selection else 'ready',
                            diagnostic='Choose a saved continuation or topic' if needs_selection else None,
                            current_lesson=current,continuations=points,continuation_count=total,
                            next_actions=returning['actions'],topic_queue=state.get('topic_queue'),
                            revisions=dict(policy=probe['revision'],settings_sha256=probe['settings_sha256'],
                                           connection=connected['revision'],journal=journal['revision'],units=registry['revision'],
                                           intent=state['learning_intent'].get('revision'),
                                           preferences={k:v['revision'] for k,v in prefs['layers'].items()}))
                base['block_sessions']=[dict(block_id=key,status=value['status'],owner_session=value['basis']['session'],revision=value['revision'],recovery='chat_history_only')
                    for key,value in journal.get('_blocks',{}).items() if value['basis']['unit_id']==name and value['basis']['lesson_id']==(current or {}).get('lesson_id') and value['status'] in ('open','practice_pending','paused')][-5:]
                base['block_session_count']=len(base['block_sessions'])+len(lecture_blocks)
                base['block_sessions']=(base['block_sessions']+lecture_blocks)[-5:]
                if action=='knowledge':base['knowledge']=state.get('knowledge_map',returning['knowledge'])
                # Verify project binding and directory have not changed during the read.
                fresh=policy(root,workspace_root=root)
                if any(fresh[k]!=probe[k] for k in ('directory','settings_sha256','revision','identity_status','binding_status')):
                    raise read_snapshot.SnapshotChanged('Project policy or binding changed during mentor-context')
                fresh_parent=project_mentor.open_directory(course)
                try:
                    if project_mentor.identity(fresh_parent)!=course_identity:
                        raise read_snapshot.SnapshotChanged('Selected course directory changed')
                finally:os.close(fresh_parent)
            finally:os.close(parent)
        return base
    except (ValueError,OSError,RuntimeError,read_snapshot.SnapshotChanged) as error:
        # Never return a partial ready context when validation failed.
        return dict(schema='mentor_context_v1',status='unavailable',diagnostic=str(error),
                    project_id=probe['project_id'],mode=probe['mode'],saved=False)


def get(project=None, *, workspace_root=None, chat=None, home=None, action='continue', explicit=False):
    """Public context interface shares the router's mode/identity gates; never starts a workflow."""
    from mentor_router import route
    result=route(project,workspace_root=workspace_root,chat=chat,home=home,intent=action,explicit=explicit)
    return result['context'] if result['context'] is not None else dict(
        schema='mentor_context_v1',status=result['status'],policy=result.get('policy'),
        diagnostic=result.get('diagnostic'),saved=False)


def main():
    import argparse,json,sys
    from mentor_router import INTENTS
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project',type=Path);p.add_argument('--workspace-root',type=Path)
    p.add_argument('--chat');p.add_argument('--home',type=Path);p.add_argument('--action',choices=INTENTS,default='continue')
    p.add_argument('--explicit',action='store_true');a=p.parse_args()
    result=get(a.project,workspace_root=a.workspace_root,chat=a.chat,home=a.home,action=a.action,explicit=a.explicit)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 2 if result['status']=='unavailable' else 0


if __name__=='__main__':
    import sys
    sys.exit(main())
