"""Bounded macOS policy signal. No learning reads, routing execution or writes."""
import json
from pathlib import Path
import sys
import mentor_context
import project_mentor

MAX_INPUT=65536
EVENTS=('SessionStart','UserPromptSubmit')
HINTS={
    'primary': 'For learning requests use skills/mentor-router/SKILL.md, the existing mentor_router -> mentor_context workflow. Ordinary work/smalltalk must not load learning state. Host integration is not verified; do not claim primary is fully active.',
    'on-demand': 'Only an explicit mentor request may use skills/mentor-router/SKILL.md and its existing mentor_context workflow. Otherwise do not load learning state or start teaching.',
    'off': 'Do not load learning state or invoke learning workflows. Only explicit mode reconfiguration may enable mentoring; never change policy automatically.',
    'unconfigured': 'Do not load learning state or start onboarding. Only explicit connection via skills/start-learning/SKILL.md offers the three project modes; do not configure or start teaching automatically.',
}


def signal(event):
    if sys.platform!='darwin':raise RuntimeError('This hook candidate is macOS-only')
    if not isinstance(event,dict) or event.get('hook_event_name') not in EVENTS:
        raise ValueError('Unsupported hook event')
    cwd=event.get('cwd')
    if not isinstance(cwd,str) or not cwd or not Path(cwd).is_absolute():
        raise ValueError('Absolute event cwd required')
    # Never infer a confirmed workspace from event cwd. Reuse the read-only
    # project-policy probe; no binding/course/journal context is requested here.
    p=mentor_context.policy(Path(cwd))
    policy={key:p[key] for key in ('mode','project_id','revision','root_status','identity_status','binding_status')}
    if p['root_status']!='confirmed' or p['identity_status']=='conflict' or p['binding_status']!='unchanged':
        hint='Confirm project root, identity and bindings before learning. Do not read learning state, guess a course or change settings.'
    else:hint=HINTS[p['mode']]
    context='DoSuti Mentor policy '+json.dumps(policy,separators=(',',':'))+'. '+hint
    if len(context.encode('utf-8'))>1000:raise ValueError('Policy signal exceeds context budget')
    return {'hookSpecificOutput':{'hookEventName':event['hook_event_name'],'additionalContext':context}}


def main():
    try:
        raw=sys.stdin.buffer.read(MAX_INPUT+1)
        if len(raw)>MAX_INPUT:raise ValueError('Hook input exceeds budget')
        # Same strict JSON object decoder: duplicate keys/invalid values refuse.
        event=project_mentor.decode(raw)
        print(json.dumps(signal(event),ensure_ascii=False));return 0
    except (ValueError,OSError,RuntimeError,TypeError) as error:
        # Do not echo prompts, transcripts, malformed settings or learner data.
        print(json.dumps(dict(error='mentor_hook_unavailable',cause_type=type(error).__name__,
                              message='Policy signal unavailable; do not assume mentoring is enabled. No learning action was run.')),
              file=sys.stderr)
        return 2


if __name__=='__main__':sys.exit(main())
