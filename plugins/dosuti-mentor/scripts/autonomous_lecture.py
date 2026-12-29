"""Read-only native Goal handoff and bounded, verified lecture review context.

This module cannot create Goals or certify semantic analysis. The host's real
Goal tools and the existing preparation/review writers perform those operations.
"""
import argparse,json,math,re
from copy import deepcopy
from pathlib import Path


def goal_contract(duration,consent,available,start_lesson):
    if type(duration) not in (int,float) or not math.isfinite(duration) or duration<=0:
        raise ValueError('Require actual finite positive media duration')
    if any(type(x) is not bool for x in (consent,available,start_lesson)):
        raise ValueError('Require explicit boolean host capability and user choices')
    action='manual_only' if not available else 'request_consent' if not consent else 'create_native_goal'
    ending=('После подтверждённой готовности всей лекции перейди к teach-lecture и Learning Block Session через begin-goal с plan_id. '
            'Задай первый фактический вопрос и заверши Goal в момент ожидания ответа ученика; не отвечай за ученика.'
            if start_lesson else 'Не начинай урок без запроса. Заверши Goal после подтверждённой готовности всей лекции.')
    objective=(f'Подготовь выбранную зарегистрированную видеолекцию целиком [0, {duration}] секунд. '
               'Используй autonomous-lecture.md: один worker lecture_ranges.py --goal-events, '
               'анализируй готовые диапазоны по речи, кадрам, OCR, коду и приложениям; '
               'сохраняй review checkpoints и проверь полный план через --goal-finalize. '
               'Не считай worker complete смысловой готовностью. Не выдумывай анализ или подтверждения. '+ending)
    return dict(schema='lecture_goal_contract_v1',action=action,scope=[0,duration],
                native_goal_created=False,objective=objective,requires_actual_host_tools=True,
                automatic_install=False,automatic_replay=False)


def review_bundle(context):
    """Only called after lecture_context.assemble validated packet evidence.

    Equal hashes remove repeated image viewing, not speech, temporal meaning or
    provenance. No persistent seen cache, approval, truncation or readiness flag.
    """
    result=deepcopy(context);frames=result.pop('frames',[]);groups={};unique=[]
    for frame in frames:
        checksum=frame.get('sha256')
        if not isinstance(checksum,str) or not re.fullmatch('[a-f0-9]{64}',checksum):
            raise ValueError('Verified frame SHA256 required')
        if checksum not in groups:groups[checksum]=[];unique.append(frame)
        # Render only unique frames; resolve all temporal/source links through
        # complete occurrence records, including fields unknown to this helper.
        groups[checksum].append(frame)
    result.update(schema='lecture_goal_review_v1',frames=unique,frame_occurrences=groups,
                  teaching_ready=False,semantic_review_required=True,
                  deduplication='exact_frame_bytes_only_all_occurrences_retained')
    if len(json.dumps(result,ensure_ascii=False).encode())>262144:
        raise ValueError('Review context exceeds bound; request a smaller window, never truncate')
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='command',required=True)
    c=sub.add_parser('contract');c.add_argument('--duration',type=float,required=True)
    c.add_argument('--goal-consent',action='store_true');c.add_argument('--native-goals-available',action='store_true');c.add_argument('--start-lesson',action='store_true')
    c=sub.add_parser('review');c.add_argument('--course',type=Path,required=True);c.add_argument('--lesson',required=True)
    c.add_argument('--time',type=float,required=True);c.add_argument('--window',type=float,default=120)
    a=p.parse_args()
    try:
        if a.command=='contract':value=goal_contract(a.duration,a.goal_consent,a.native_goals_available,a.start_lesson)
        else:
            import course
            from lecture_context import assemble
            directory=course.lesson_path(a)
            value=review_bundle(assemble(directory,course.read(directory/'lesson.json'),a.time,a.window))
        print(json.dumps(value,ensure_ascii=False,allow_nan=False))
    except (ValueError,OSError) as e:p.exit(2,str(e)+'\n')

if __name__=='__main__':main()
