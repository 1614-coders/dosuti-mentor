"""Local semantic router. The host model supplies intent; this module never grades or saves."""
import argparse
import json
from pathlib import Path
import sys
import mentor_context

INTENTS=('continue','next','explain','practice','review','knowledge','pause','answer','acknowledge','ambiguous','smalltalk','work')
WRITE_CONTRACT=dict(fresh_revision_required=True,task_saved_before_issue=True,
                    assessment_requires_actual_answer=True,acknowledgement_is_not_mastery=True,
                    save_only_after_existing_writer_receipt=True,automatic_transition=False)


def route(project=None, *, workspace_root=None, chat=None, home=None, intent,
          explicit=False, chain=()):
    """One action -> one existing workflow. No storage writes, background work or NLP dictionary."""
    if intent not in INTENTS:raise ValueError('Unknown mentor intent; clarify rather than guess')
    if type(explicit) is not bool:raise ValueError('explicit must be boolean')
    if not isinstance(chain,(list,tuple)) or any(not isinstance(x,str) for x in chain):raise ValueError('Invalid router chain')
    result=dict(schema='mentor_route_v1',intent=intent,status='noop',workflow=None,context=None,
                saved=False,integration='not_verified',write_contract=dict(WRITE_CONTRACT))
    if 'mentor-router' in chain or len(chain)>=4:return dict(result,status='recursion_blocked')
    try:probe=mentor_context.policy(project,workspace_root=workspace_root,explicit=explicit)
    except (ValueError,OSError,RuntimeError) as error:return dict(result,status='unavailable',diagnostic=str(error))
    result['policy']=probe
    if intent in ('smalltalk','work'):return result
    if probe['root_status']!='confirmed' or probe['identity_status']=='conflict' or probe['binding_status']=='selection_required':
        return dict(result,status='selection_required',diagnostic='Confirm project identity/root and course binding before learning')
    if probe['mode']=='off':return dict(result,status='disabled')
    if probe['mode']=='unconfigured':return dict(result,status='choose_mode' if explicit else 'noop',choices=probe['choices'])
    if probe['mode']=='on-demand' and not explicit:return result
    if intent in ('ambiguous','acknowledge'):
        return dict(result,status='clarification_required',question='Продолжить объяснение, перейти к практике или закончить на сегодня?')
    context=mentor_context.learning(probe,chat=chat,home=home,action=intent);result['context']=context
    if context['status']!='ready':return dict(result,status=context['status'],diagnostic=context.get('diagnostic'))
    open_block=any(b['status']=='open' and b['owner_session']==chat for b in context.get('block_sessions',[]))
    if intent=='answer' and not context.get('pending_tasks') and not open_block:
        return dict(result,status='clarification_required',question='Какое сохранённое задание проверяем?')
    current=context['current_lesson'] or {}
    workflow=('review-learning' if intent=='knowledge' else 'teach-unit' if current.get('unit') else 'teach-lecture')
    return dict(result,status='routed',workflow=workflow,
                workflow_path='skills/'+workflow+'/SKILL.md',chain=list(chain)+['mentor-router'],
                handoff=dict(action=intent,course=context['binding']['course_path'],profile=context['binding']['profile'],
                             session=chat,unit=current.get('unit'),lesson_id=current.get('lesson_id'),
                             expected_journal_revision=context['revisions']['journal'],expected_unit_sha256=context.get('unit_sha256'),
                             context_is_read_only=True,requires_existing_workflow=True))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project',type=Path);p.add_argument('--workspace-root',type=Path)
    p.add_argument('--chat');p.add_argument('--home',type=Path);p.add_argument('--intent',choices=INTENTS,required=True)
    p.add_argument('--explicit',action='store_true');p.add_argument('--chain',action='append',default=[])
    args=p.parse_args()
    try:result=route(args.project,workspace_root=args.workspace_root,chat=args.chat,home=args.home,intent=args.intent,explicit=args.explicit,chain=args.chain)
    except (ValueError,OSError,RuntimeError) as error:
        print(json.dumps(dict(status='unavailable',diagnostic=str(error),saved=False),ensure_ascii=False),file=sys.stderr);return 2
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 2 if result['status']=='unavailable' else 0


if __name__=='__main__':sys.exit(main())
