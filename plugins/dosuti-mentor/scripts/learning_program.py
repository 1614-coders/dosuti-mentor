"""Compile an explicitly discussed program into existing units and intent journals.

No syllabus generator or new authority store: the tutor supplies the reviewed outline.
Unit writes may precede a failed proposal; preserve them for explicit recovery, never replay.
"""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
from storage_lock import file_lock


def curriculum(value):
    from learning_intent import text
    import course
    if not isinstance(value,dict) or set(value)!={'goal','level','basis','modules'}:
        raise ValueError('Program requires goal, level, basis and modules')
    text(value['goal'],'Program goal');text(value['level'],'Learner level')
    if value['basis'] not in ('model_knowledge','provided_materials'):
        raise ValueError('Program basis must disclose model knowledge or provided materials')
    if not isinstance(value['modules'],list) or not 1<=len(value['modules'])<=12:
        raise ValueError('Program requires 1..12 modules')
    ids=set()
    for module in value['modules']:
        if not isinstance(module,dict) or set(module)!={'title','lessons'}:
            raise ValueError('Module requires title and lessons')
        text(module['title'],'Module title',150)
        if not isinstance(module['lessons'],list) or not 1<=len(module['lessons'])<=12:
            raise ValueError('Module requires 1..12 lessons')
        for lesson in module['lessons']:
            if not isinstance(lesson,dict) or set(lesson)!={'id','title','goal'}:
                raise ValueError('Saved lesson outline requires id, title and goal')
            course.slug(lesson['id']);text(lesson['title'],'Lesson title',150);text(lesson['goal'],'Lesson outcome',500)
            if lesson['id'] in ids:raise ValueError('Duplicate lesson ID')
            ids.add(lesson['id'])
    if len(ids)>50:raise ValueError('Program requires at most 50 lessons')
    return value


def outline(value):
    """Validate the complete input before creating any unit snapshots."""
    from learning_intent import text
    import study_units
    draft=deepcopy(value)
    if not isinstance(draft,dict) or not isinstance(draft.get('modules'),list):
        raise ValueError('Invalid program')
    cards=[]
    for module in draft['modules']:
        if not isinstance(module,dict) or not isinstance(module.get('lessons'),list):raise ValueError('Invalid module')
        for index,lesson in enumerate(module['lessons']):
            fields={'id','title','goal','criteria','theory','example','practice','sources'}
            if not isinstance(lesson,dict) or set(lesson)!=fields:raise ValueError('Incomplete lesson structure')
            for key in ('theory','example','practice'):text(lesson[key],key,8000)
            if not isinstance(lesson['sources'],list):raise ValueError('Invalid lesson sources')
            sources=lesson['sources']
            if draft.get('basis')=='provided_materials' and not any(s.get('role') in ('teacher','external') for s in sources if isinstance(s,dict)):
                raise ValueError('Provided-material program requires actual source references for each lesson')
            if draft.get('basis')=='model_knowledge' and sources:
                raise ValueError('Model-knowledge program must not invent external sources')
            card=dict(id=lesson['id'],title=lesson['title'],summary=lesson['goal'],objectives=[lesson['goal']],
                      criteria=lesson['criteria'],prerequisites=[],uncertainties=[],sources=sources)
            # Validate source descriptors and criteria without pretending a source exists.
            validation=dict(card,sources=sources+[dict(kind='text',role='assistant',notes='model_knowledge',
                                                        path='/program-validation-only',start_line=1,end_line=1)])
            study_units.validate(validation)
            body='\n\n'.join(['Basis: '+str(draft.get('basis'))+'; assistant-authored lesson outline, not a cited textbook.',
                'Goal\n'+lesson['goal'],'Theory\n'+lesson['theory'],'Example\n'+lesson['example'],
                'Practice\n'+lesson['practice'],'Check\nWait for the learner answer; assess the saved criteria.',
                'Feedback\nExplain the observed result and one next action.',
                'Save\nRecord only actual evidence, remaining difficulty and next step; allow pause.'])
            cards.append((card,body))
            module['lessons'][index]={k:lesson[k] for k in ('id','title','goal')}
    curriculum(draft)
    return draft,cards


def program(args):
    import course
    import learning_intent as intent
    import study_units
    from learning_tools import read_json
    from profile_storage import checked
    if not getattr(args,'program_file',None):return intent.view(args)
    meta,cards=outline(read_json(args.program_file))
    expected=getattr(args,'expected_revision',None);unit_revision=getattr(args,'expected_unit_revision',None)
    if type(expected) is not int or expected<0 or type(unit_revision) is not int or unit_revision<0:
        raise ValueError('Program requires current intent and unit revisions')
    intent.text(getattr(args,'reason',None),'Reason')
    root=course.root(args);lock=root/'.study-units.lock';checked(lock)
    with file_lock(lock):
        checked(lock)
        journal,state=intent.load(intent.path_for(args));units=study_units.load(root)
        if journal['revision']!=expected or units['revision']!=unit_revision:
            raise ValueError('Program state changed; read intent and units before proposing')
        if len(units['units'])+len(cards)>study_units.MAX_UNITS:
            raise ValueError('Program exceeds the existing unit count limit')
        if any(card['id'] in units['units'] for card,_ in cards):
            raise ValueError('Program unit already exists; preserve partial preparation and review explicitly')
        if state['goal'] is not None and state['goal']['description']!=meta['goal']:
            raise ValueError('Program goal differs from the saved goal; discuss and update intent explicitly')
        # Preflight all sources before writing the first unit.
        for card,_ in cards:
            for source in card['sources']:study_units.evidence(root,source,writing=True,pending=[])
        with tempfile.TemporaryDirectory(prefix='dosuti-program-') as directory:
            for index,(card,body) in enumerate(cards):
                folder=Path(directory);source=folder/(str(index)+'.txt');source.write_text(body,encoding='utf-8')
                lines=len(body.splitlines())
                card['sources']=card['sources']+[dict(kind='text',role='assistant',notes=meta['basis']+'; reviewed teaching outline',
                        path=str(source),start_line=1,end_line=lines)]
                path=folder/'unit.json';path.write_text(json.dumps(card,ensure_ascii=False),encoding='utf-8')
                # The shared source lock is already held; use the same registration implementation.
                study_units.unit(NS(**(vars(args)|dict(unit_file=path,unit_id=None,expected_revision=unit_revision))),sources_locked=True)
                unit_revision+=1
        steps=[];bases=[]
        for module in meta['modules']:
            for lesson in module['lessons']:
                steps.append(module['title']+' / '+lesson['title']+' — '+lesson['goal'])
                bases.append(dict(unit_ids=[lesson['id']]))
        changes=dict(proposal=dict(summary=meta['goal'],steps=steps,step_bases=bases,curriculum=meta))
        if state['goal'] is None:changes['goal']=dict(description=meta['goal'])
        intent.commit(args,changes,sources_locked=True)
    return intent.view(args)
