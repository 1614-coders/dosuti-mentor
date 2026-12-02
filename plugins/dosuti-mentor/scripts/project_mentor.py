"""Bounded, read-only project policy probe and explicit cooperative settings CAS.
No course/profile imports or reads; no hook/router/teaching implementation.
Directory identity is a local locator, not proof against malicious same-user edits.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid
from storage_lock import file_lock

KEY='dosuti_mentor_project'
SCHEMA='project_mentor_v1'
MODES=('primary','on-demand','off')
CHOICES=['Основной наставник — рекомендуется.','По запросу.','Не использовать в этом проекте.']
MAX_SETTINGS=900_000

class Conflict(ValueError):
    """Fresh read/explicit root or independent workspace decision required."""

class CommitInterrupted(Exception):
    def __init__(self,cause,receipt,outcome,cleanup_errors=()):
        super().__init__('Project settings publication requires inspection; do not replay automatically')
        self.cause=cause;self.receipt=receipt;self.outcome=outcome;self.cleanup_errors=list(cleanup_errors)


class CleanupFailure(Exception):
    def __init__(self,cause,cleanup):
        super().__init__('Project operation and cleanup both failed')
        self.cause=cause;self.cleanup_errors=list(cleanup)


@contextmanager
def shared_lock(path,parent):
    primary=None
    try:
        with file_lock(path,directory_fd=parent,create_parent=False) as held:
            try:yield held
            except BaseException as error:
                primary=error;raise
    except BaseException as error:
        if primary is not None and error is not primary:
            raise CleanupFailure(primary,[error]) from primary
        raise


def physical(path):
    path=Path(path).expanduser()
    if '..' in path.parts:raise ValueError('Parent traversal is not a confirmed physical project path')
    return Path(os.path.abspath(path))


def open_directory(path):
    """Pin every component; deliberately reject user symlinks, never resolve them."""
    path=physical(path);fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in path.parts[1:]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=child
        return fd
    except BaseException:
        os.close(fd);raise


def identity(fd):
    info=os.fstat(fd)
    return dict(device=info.st_dev,inode=info.st_ino)


def locate(cwd=None,workspace_root=None):
    cwd=physical(cwd if cwd is not None else os.getcwd())
    fd=open_directory(cwd);os.close(fd)
    boundary=physical(workspace_root) if workspace_root is not None else None
    if boundary is not None:
        fd=open_directory(boundary);os.close(fd)
        if not cwd.is_relative_to(boundary):raise Conflict('cwd is outside confirmed workspace')
    # Detect nearest Git/worktree root, without executing Git/config or walking inventory.
    current=cwd;git_root=None
    for _ in range(64):
        try:entry=(current/'.git').lstat()
        except FileNotFoundError:entry=None
        if entry is not None:
            if not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode)):raise Conflict('Invalid Git root marker')
            git_root=current;break
        if current==boundary or current==current.parent or current==Path.home():break
        current=current.parent
    else:raise Conflict('Project root discovery depth exceeded')
    stop=git_root or boundary or cwd
    current=cwd
    for _ in range(64):
        fd=open_directory(current)
        try:
            for name in ('.dosuti-mentor.json','.lecture-tutor.json'):
                try:os.stat(name,dir_fd=fd,follow_symlinks=False)
                except FileNotFoundError:continue
                return current,('confirmed' if git_root or boundary else 'confirmation_required')
        finally:os.close(fd)
        if current==stop:break
        current=current.parent
    return stop,('confirmed' if git_root or boundary else 'confirmation_required')


def decode(raw):
    def unique(pairs):
        value={}
        for key,item in pairs:
            if key in value:raise ValueError('Duplicate settings key')
            value[key]=item
        return value
    value=json.loads(raw.decode('utf-8-sig'),object_pairs_hook=unique,
                     parse_constant=lambda value:(_ for _ in ()).throw(ValueError('Non-JSON constant')))
    if not isinstance(value,dict):raise ValueError('Project settings must be an object; preserve before repair')
    return value


def read_settings(fd):
    found=[]
    for name in ('.dosuti-mentor.json','.lecture-tutor.json'):
        # O_NONBLOCK prevents FIFO open from waiting for a writer. Checking the
        # returned descriptor below (not a pathname precheck) also rejects a
        # non-regular entry swapped in immediately before open, before reading.
        try:file=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        except FileNotFoundError:continue
        try:
            info=os.fstat(file)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>MAX_SETTINGS:
                raise ValueError('Settings must be a bounded ordinary single-link file')
            raw=b''
            while len(raw)<=MAX_SETTINGS:
                chunk=os.read(file,min(65536,MAX_SETTINGS+1-len(raw)))
                if not chunk:break
                raw+=chunk
            if len(raw)>MAX_SETTINGS:raise ValueError('Project settings too large')
            after=os.fstat(file)
            if (info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise Conflict('Settings changed during read')
            found.append((name,decode(raw),hashlib.sha256(raw).hexdigest(),identity(file)))
        finally:os.close(file)
    if len(found)>1:raise Conflict('Ambiguous current and legacy settings; preserve both before explicit adoption')
    return found[0] if found else ('.dosuti-mentor.json',{},None,None)


def policy(data):
    if KEY not in data:return None
    p=data[KEY]
    if (not isinstance(p,dict) or set(p)!={'schema','revision','project_id','mode','directory','binding_review_required'}
            or p['schema']!=SCHEMA or type(p['revision']) is not int or p['revision']<1
            or p['mode'] not in MODES or type(p['binding_review_required']) is not bool or not isinstance(p['directory'],dict)
            or set(p['directory'])!={'device','inode'}
            or any(type(p['directory'][k]) is not int or p['directory'][k]<0 for k in ('device','inode'))):
        raise ValueError('Invalid project mentor policy; preserve settings before repair')
    if not isinstance(p['project_id'],str):raise ValueError('Invalid project UUID')
    try:u=uuid.UUID(p['project_id'])
    except (ValueError,AttributeError) as e:raise ValueError('Invalid project UUID') from e
    if str(u)!=p['project_id'] or u.version!=4:raise ValueError('Project identity requires a canonical UUID4')
    return p


def view(root,root_status,fd,read,explicit):
    name,data,sha,_=read;p=policy(data);status='valid' if p and p['directory']==identity(fd) else 'conflict' if p else 'unconfigured'
    mode=p['mode'] if p else 'unconfigured'
    return dict(schema='project_mentor_probe_v1',root=str(root),root_status=root_status,
                mode=mode,effective_mode=mode if status!='conflict' else None,directory=identity(fd),
                identity_status=status,project_id=p['project_id'] if p else None,
                revision=p['revision'] if p else 0,settings_sha256=sha,settings_file=name,
                binding_status='selection_required' if p and p['binding_review_required'] else 'unchanged',
                integration_ready=False,integration_status='not_verified' if mode=='primary' else 'not_required',
                action='identity_choice_required' if status=='conflict' else 'choose_mode' if explicit and not p else 'configured' if explicit else 'noop',
                choices=list(CHOICES) if explicit and not p else [])


def probe(cwd=None,*,workspace_root=None,explicit=False):
    root,confirmed=locate(cwd,workspace_root);fd=open_directory(root)
    try:return view(root,confirmed,fd,read_settings(fd),explicit)
    finally:os.close(fd)


def write_all(fd,raw):
    while raw:
        n=os.write(fd,raw)
        if n<=0:raise OSError('Zero settings write')
        raw=raw[n:]


def check_parent(root,fd):
    fresh=open_directory(root)
    try:
        if identity(fresh)!=identity(fd):raise Conflict('Project directory changed; no publication')
    finally:os.close(fresh)


def set_mode(cwd,mode,*,expected_revision,expected_sha256,consent=False,workspace_root=None,independent=False,confirm_bindings=False,expected_directory=None,fault=lambda point:None):
    if not consent:raise PermissionError('Explicit project mode choice required')
    if mode not in MODES:raise ValueError('Unknown mentor mode')
    if type(expected_revision) is not int or expected_revision<0:raise ValueError('Expected policy revision required')
    if expected_sha256 is not None and (not isinstance(expected_sha256,str) or len(expected_sha256)!=64):raise ValueError('Expected settings hash required')
    root,confirmed=locate(cwd,workspace_root)
    if confirmed!='confirmed':raise Conflict('Confirm this non-Git project root before writing')
    if root.is_relative_to(Path(__file__).absolute().parents[1]):raise Conflict('Project policy must stay outside the plugin')
    parent=open_directory(root);attempted=False;receipt=None;outcome='not_submitted';error=None;cleanup=[]
    try:
        if expected_directory!=identity(parent):raise Conflict('Project directory differs from the confirmed probe')
        initial=read_settings(parent);policy(initial[1]);name=initial[0]
        lock=root/Path(name).with_suffix('.lock')
        with shared_lock(lock,parent) as held_lock:
            lock_info=os.stat(lock.name,dir_fd=parent,follow_symlinks=False)
            if identity(held_lock.fileno())!=dict(device=lock_info.st_dev,inode=lock_info.st_ino):raise Conflict('Project lock changed')
            check_parent(root,parent);fresh=read_settings(parent)
            if fresh[0]!=name:raise Conflict('Settings location changed while waiting for lock')
            p=policy(fresh[1]);revision=p['revision'] if p else 0
            if revision!=expected_revision or fresh[2]!=expected_sha256:raise Conflict('Project settings changed; read policy again')
            conflict=p is not None and p['directory']!=identity(parent)
            if conflict and not independent:raise Conflict('Copied or moved identity is ambiguous; explicitly choose an independent project')
            if independent and not conflict:raise Conflict('Independent adoption requires an identity conflict')
            identifier=str(uuid.uuid4()) if p is None or independent else p['project_id']
            data=dict(fresh[1]);data[KEY]=dict(schema=SCHEMA,revision=revision+1,project_id=identifier,mode=mode,directory=identity(parent),
                                         binding_review_required=False if confirm_bindings else True if independent else p['binding_review_required'] if p else False)
            raw=(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            if len(raw)>MAX_SETTINGS:raise ValueError('Project settings too large')
            stage='.mentor-settings-'+uuid.uuid4().hex+'.tmp'
            fd=os.open(stage,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=parent)
            try:
                write_all(fd,raw);os.fsync(fd);os.lseek(fd,0,os.SEEK_SET)
                if os.read(fd,len(raw)+1)!=raw:raise OSError('Settings stage readback mismatch')
                staged_identity=identity(fd)
            finally:os.close(fd)
            receipt=dict(schema='project_settings_receipt_v1',root=str(root),file=name,stage=stage,
                         sha256=hashlib.sha256(raw).hexdigest(),identity=staged_identity,revision=revision+1,project_id=identifier)
            fault('before_publish');check_parent(root,parent)
            if read_settings(parent)!=fresh:raise Conflict('Settings changed before publication')
            # Compatible cooperative connection lock. No strict namespace CAS
            # against a malicious same-user writer ignoring that lock is promised.
            attempted=True;outcome='unverified'
            if fresh[2] is None:
                from safe_material_import import move_exclusive
                move_exclusive(parent,stage,parent,name)
            else:os.replace(stage,name,src_dir_fd=parent,dst_dir_fd=parent)
            fault('after_publish');os.fsync(parent);check_parent(root,parent)
            fault('verification');final=read_settings(parent)
            if final[2]!=receipt['sha256'] or final[3]!=staged_identity:raise Conflict('Settings commit verification mismatch')
            result=view(root,confirmed,parent,final,True);outcome='confirmed'
    except BaseException as caught:
        if isinstance(caught,CleanupFailure):
            error=caught.cause;cleanup.extend(caught.cleanup_errors)
        else:error=caught
    finally:
        try:os.close(parent)
        except BaseException as caught:
            if error is None:error=caught
            else:cleanup.append(caught)
    if error is not None:
        if attempted:raise CommitInterrupted(error,receipt,outcome,cleanup) from error
        if cleanup:raise CleanupFailure(error,cleanup) from error
        raise error
    return result


def error_details(error):
    """Local CLI diagnostics: primary and cleanup causes stay separate."""
    return dict(type=type(error).__name__,message=str(error),
                errno=getattr(error,'errno',None),winerror=getattr(error,'winerror',None))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cwd',type=Path);parser.add_argument('--workspace-root',type=Path)
    parser.add_argument('--explicit',action='store_true');parser.add_argument('--set-mode',choices=MODES)
    parser.add_argument('--expected-revision',type=int);parser.add_argument('--expected-sha256')
    parser.add_argument('--consent',action='store_true');parser.add_argument('--independent',action='store_true')
    parser.add_argument('--confirm-bindings',action='store_true')
    parser.add_argument('--expected-device',type=int);parser.add_argument('--expected-inode',type=int)
    args=parser.parse_args()
    try:
        if args.set_mode:
            result=set_mode(args.cwd,args.set_mode,expected_revision=args.expected_revision,
                            expected_sha256=args.expected_sha256,consent=args.consent,
                            workspace_root=args.workspace_root,independent=args.independent,confirm_bindings=args.confirm_bindings,
                            expected_directory=dict(device=args.expected_device,inode=args.expected_inode))
        else:result=probe(args.cwd,workspace_root=args.workspace_root,explicit=args.explicit)
        print(json.dumps(result,ensure_ascii=False))
    except CommitInterrupted as e:
        print(json.dumps(dict(error='project_write_not_confirmed',outcome=e.outcome,receipt=e.receipt,
                              cause=error_details(e.cause),cleanup_errors=[error_details(error) for error in e.cleanup_errors])),
              file=__import__('sys').stderr);raise SystemExit(2)
    except CleanupFailure as e:
        print(json.dumps(dict(error='project_write_not_submitted',outcome='not_submitted',receipt=None,
                              cause=error_details(e.cause),cleanup_errors=[error_details(error) for error in e.cleanup_errors])),
              file=__import__('sys').stderr);raise SystemExit(2)
    except (ValueError,OSError) as e:
        print(json.dumps(dict(error=type(e).__name__,reason=str(e))),file=__import__('sys').stderr);raise SystemExit(2)

if __name__=='__main__':main()
