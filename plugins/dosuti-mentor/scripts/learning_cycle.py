"""Explicit project onboarding coordinator; normal continuation stays on the read-only router."""
import argparse,hashlib,json,os,sys
from pathlib import Path
from types import SimpleNamespace as NS
import project_mentor


def checked_policy(project,workspace_root=None,expected=None):
    p=project_mentor.probe(project,workspace_root=workspace_root,explicit=True)
    if p['root_status']!='confirmed' or p['identity_status']=='conflict' or p['binding_status']!='unchanged':
        raise ValueError('Confirm project root, identity and bindings first')
    if expected is not None and any(p[k]!=expected[k] for k in ('project_id','directory','revision','settings_sha256','mode')):
        raise ValueError('Project policy changed; read the connection menu again')
    return p


def choose_mode(project,mode,expected,*,workspace_root=None,consent=False):
    if not isinstance(expected,dict):raise ValueError('Fresh policy preview required')
    p=checked_policy(project,workspace_root,expected)
    return project_mentor.set_mode(project,mode,workspace_root=workspace_root,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=consent)


def catalog(project,home,profile='default'):
    p=checked_policy(project,project)
    if p['mode'] in ('off','unconfigured'):raise ValueError('Choose an enabled mentor mode before reading course catalog')
    from course_catalog import list_courses
    return list_courses(home=home,project=project,profile=profile)


def connect(project,chat,home,*,workspace_root=None):
    p=checked_policy(project,workspace_root);base=dict(policy=p,saved=False,integration_ready=False)
    if p['mode']=='unconfigured':return dict(base,status='choose_mode')
    if p['mode']=='off':return dict(base,status='off')
    from managed_storage import safe,validate
    from mentor_context import binding
    from learning_start import existing
    import connection
    from learning_tools import preferences
    home=validate(safe(home));project=Path(p['root']);connected=binding(project,chat,home)
    explicit=existing(project,chat)
    project_key='project-'+hashlib.sha256(os.path.normcase(str(project)).encode()).hexdigest()[:32]
    key=chat if explicit is not None else ('context-'+hashlib.sha256((project_key+':'+chat).encode()).hexdigest()[:32] if chat else project_key)
    location=project if explicit is not None else home
    revision=connection.status(location,key)['revision']
    base.update(connection_revision=revision,home=str(home),project=str(project),chat=chat)
    if not connected['enabled']:
        return dict(base,status='choose_course',catalog=catalog(project,home),binding=None)
    if connected['course_status']!='available':return dict(base,status='unavailable',diagnostic=connected.get('error'),binding=connected.get('binding'))
    b=connected['binding'];prefs=preferences(NS(course=Path(b['course_path']),profile=b['profile'],learner_home=home,
                                              profiles_dir=Path(b['profiles_dir']) if b.get('profiles_dir') else None))
    return dict(base,status='connected',binding=b,preferences=prefs)


def choose_course(project,chat,home,menu,*,choice,course=None,profile=None,consent=False):
    if not consent:raise PermissionError('Explicit existing/new course choice required')
    p=checked_policy(project,project,menu['policy'])
    if p['mode'] in ('off','unconfigured'):raise ValueError('Choose an enabled mentor mode before selecting a course')
    from learning_start import start
    start(Path(p['root']),chat,home,choice=choice,course=course,profile=profile,expected_revision=menu['connection_revision'])
    return connect(project,chat,home,workspace_root=project)


def preferences(project,chat,home,menu,*,answers_file=None,updates=(),course_settings=None,expected_revision,consent=False):
    if not consent:raise PermissionError('Explicit preference answers/change required')
    p=checked_policy(project,project,menu['policy'])
    if p['mode'] in ('off','unconfigured'):raise ValueError('Mentor is disabled')
    fresh=connect(project,chat,home,workspace_root=project)
    if fresh.get('binding')!=menu.get('binding') or fresh.get('connection_revision')!=menu.get('connection_revision'):
        raise ValueError('Course binding changed; read the menu again')
    if not fresh.get('binding'):raise ValueError('Choose a course first')
    b=fresh['binding']
    from learning_tools import settings
    settings(NS(course=Path(b['course_path']),profile=b['profile'],learner_home=home,
                profiles_dir=Path(b['profiles_dir']) if b.get('profiles_dir') else None,
                scope='profile',set=list(updates),reset=False,onboarding=None,onboarding_file=answers_file,
                course_settings=course_settings,expected_revision=expected_revision))
    return connect(project,chat,home,workspace_root=project)


def continue_learning(project,chat,home=None,*,intent,explicit=False,workspace_root=None):
    from mentor_router import route
    return route(project,workspace_root=workspace_root,chat=chat,home=home,intent=intent,explicit=explicit)


def read_input(path):
    """Bounded no-follow preview input, including a nonblocking special-file refusal."""
    import stat
    path=Path(path).absolute();parent=project_mentor.open_directory(path.parent)
    try:
        fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>1_048_576:
                raise ValueError('Preview input must be an ordinary single-link bounded JSON file')
            raw=b''
            while len(raw)<=1_048_576:
                chunk=os.read(fd,min(65536,1_048_577-len(raw)))
                if not chunk:break
                raw+=chunk
            after=os.fstat(fd)
            if len(raw)>1_048_576 or (info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise ValueError('Preview input changed while reading')
            return json.loads(raw)
        finally:os.close(fd)
    finally:os.close(parent)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--action',choices=['connect','choose-mode','choose-course','preferences','signal-preview','signal-apply','signal-restore','continue'],required=True)
    p.add_argument('--project',type=Path,required=True);p.add_argument('--workspace-root',type=Path)
    p.add_argument('--chat');p.add_argument('--home',type=Path,required=True);p.add_argument('--accepted-file',type=Path)
    p.add_argument('--mode',choices=['primary','on-demand','off']);p.add_argument('--choice',choices=['new','existing','none']);p.add_argument('--course',type=Path)
    p.add_argument('--answers-file',type=Path);p.add_argument('--set',action='append',default=[]);p.add_argument('--course-settings',choices=['keep','change']);p.add_argument('--expected-revision',type=int)
    p.add_argument('--intent',default='continue');p.add_argument('--explicit',action='store_true');p.add_argument('--consent',action='store_true');p.add_argument('--cooperative',action='store_true');a=p.parse_args()
    try:
        accepted=read_input(a.accepted_file) if a.accepted_file else None
        if a.action=='connect':result=connect(a.project,a.chat,a.home,workspace_root=a.workspace_root)
        elif a.action=='choose-mode':result=choose_mode(a.project,a.mode,accepted.get('policy',accepted) if isinstance(accepted,dict) else accepted,workspace_root=a.workspace_root,consent=a.consent)
        elif a.action=='choose-course':result=choose_course(a.project,a.chat,a.home,accepted,choice=a.choice,course=a.course,consent=a.consent)
        elif a.action=='preferences':result=preferences(a.project,a.chat,a.home,accepted,answers_file=a.answers_file,updates=a.set,course_settings=a.course_settings,expected_revision=a.expected_revision,consent=a.consent)
        elif a.action.startswith('signal'):
            import project_signal
            if a.action=='signal-preview':result=project_signal.preview(a.project,a.home)
            elif a.action=='signal-restore':result=project_signal.restore(a.project,a.home,accepted,consent=a.consent,cooperative=a.cooperative)
            else:result=project_signal.apply(a.project,a.home,accepted,consent=a.consent,cooperative=a.cooperative)
        else:result=continue_learning(a.project,a.chat,a.home,intent=a.intent,explicit=a.explicit,workspace_root=a.workspace_root)
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    except BaseException as e:
        import project_signal
        if isinstance(e,project_mentor.CommitInterrupted):
            data=dict(error='project_write_not_confirmed',outcome=e.outcome,receipt=e.receipt,
                      cause=project_mentor.error_details(e.cause),
                      cleanup_errors=[project_mentor.error_details(v) for v in e.cleanup_errors],saved=False)
        elif isinstance(e,project_mentor.CleanupFailure):
            data=dict(error='project_write_not_submitted',outcome='not_submitted',receipt=None,
                      cause=project_mentor.error_details(e.cause),
                      cleanup_errors=[project_mentor.error_details(v) for v in e.cleanup_errors],saved=False)
        elif isinstance(e,project_signal.PublishError):
            from project_mentor import error_details
            data=dict(error='project_signal_interrupted',cause=error_details(e.cause),cleanup_errors=[error_details(v) for v in e.cleanup_errors],receipt=e.receipt,saved=False)
        elif isinstance(e,(ValueError,OSError,RuntimeError,PermissionError)):
            data=dict(error=type(e).__name__,message=str(e),saved=False)
        else:raise
        print(json.dumps(data,ensure_ascii=False),file=sys.stderr);return 2


if __name__=='__main__':sys.exit(main())
