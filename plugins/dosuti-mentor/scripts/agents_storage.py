"""macOS pinned AGENTS publication, adapted from the Stage A.2 fixture prototype.
Existing-file replacement requires explicit cooperative editing agreement.
No claim of identity-CAS against editors ignoring that agreement. No retries.
"""
import ctypes as C
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid

MAX=32768
lib=C.CDLL('/usr/lib/libSystem.B.dylib',use_errno=True)
lib.fcopyfile.argtypes=[C.c_int,C.c_int,C.c_void_p,C.c_uint32];lib.fcopyfile.restype=C.c_int
lib.fchflags.argtypes=[C.c_int,C.c_uint32];lib.fchflags.restype=C.c_int
lib.flistxattr.argtypes=[C.c_int,C.c_void_p,C.c_size_t,C.c_int];lib.flistxattr.restype=C.c_ssize_t
lib.fgetxattr.argtypes=[C.c_int,C.c_char_p,C.c_void_p,C.c_size_t,C.c_uint32,C.c_int];lib.fgetxattr.restype=C.c_ssize_t
lib.acl_get_fd_np.argtypes=[C.c_int,C.c_int];lib.acl_get_fd_np.restype=C.c_void_p
lib.acl_to_text.argtypes=[C.c_void_p,C.POINTER(C.c_ssize_t)];lib.acl_to_text.restype=C.c_void_p
lib.acl_free.argtypes=[C.c_void_p];lib.acl_free.restype=C.c_int
class Conflict(ValueError):pass
class PublishError(Exception):
 def __init__(self,cause,receipt,cleanup_errors):
  super().__init__(str(cause));self.cause=cause;self.receipt=receipt;self.cleanup_errors=cleanup_errors

def new_id():return uuid.uuid4().hex

def native_ok(result):
 if result<0:raise OSError(C.get_errno(),os.strerror(C.get_errno()))
 return result

def metadata(fd):
 s=os.fstat(fd);n=native_ok(lib.flistxattr(fd,None,0,0))
 if n>65536:raise Conflict('xattr name budget exceeded')
 buf=C.create_string_buffer(n);native_ok(lib.flistxattr(fd,buf,n,0));attrs={};total=0
 for name in buf.raw.split(b'\0'):
  if not name:continue
  length=native_ok(lib.fgetxattr(fd,name,None,0,0,0));total+=length
  if length>1048576 or total>4194304:raise Conflict('xattr value budget exceeded')
  b=C.create_string_buffer(length);native_ok(lib.fgetxattr(fd,name,b,length,0,0));attrs[name.decode()]=b.raw.hex()
 acl=lib.acl_get_fd_np(fd,0x100)
 if not acl:
  if C.get_errno()==errno.ENOENT:
   return dict(mode=stat.S_IMODE(s.st_mode),uid=s.st_uid,gid=s.st_gid,flags=s.st_flags,mtime_ns=s.st_mtime_ns,acl=None,xattrs=attrs)
  raise OSError(C.get_errno(),'acl_get_fd_np')
 text=None
 try:
  length=C.c_ssize_t();text=lib.acl_to_text(acl,C.byref(length))
  if not text:raise OSError(C.get_errno(),'acl_to_text')
  acl_text=C.string_at(text,length.value).decode()
 finally:
  if text:lib.acl_free(text)
  lib.acl_free(acl)
 return dict(mode=stat.S_IMODE(s.st_mode),uid=s.st_uid,gid=s.st_gid,flags=s.st_flags,mtime_ns=s.st_mtime_ns,acl=acl_text,xattrs=attrs)

def read(fd):
 info=os.fstat(fd)
 if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>MAX:raise Conflict('ordinary single-link bounded file required')
 os.lseek(fd,0,os.SEEK_SET);raw=b''
 while len(raw)<=MAX:
  chunk=os.read(fd,min(4096,MAX+1-len(raw)))
  if not chunk:break
  raw+=chunk
 if len(raw)>MAX:raise Conflict('file exceeds budget')
 return raw

def snap(fd):
 raw=read(fd);s=os.fstat(fd)
 return dict(identity=[s.st_dev,s.st_ino],sha256=hashlib.sha256(raw).hexdigest(),metadata=metadata(fd))

def parent(root):
 path=Path(root)
 if not path.is_absolute():raise ValueError('absolute physical fixture path required')
 fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
 try:
  for name in path.parts[1:]:
   nxt=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=nxt
  return fd
 except BaseException:os.close(fd);raise

def identity(fd):s=os.fstat(fd);return [s.st_dev,s.st_ino]
def fresh_parent(root,pinned):
 fd=parent(root)
 try:
  if identity(fd)!=identity(pinned):raise Conflict('parent directory changed')
 finally:os.close(fd)
def leaf(pfd,name,flags=os.O_RDONLY):return os.open(name,flags|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=pfd)
def inspect(root):
 p=parent(root)
 try:
  fd=leaf(p,'AGENTS.md')
  try:return snap(fd)
  finally:os.close(fd)
 finally:os.close(p)
def write_all(fd,data,write_fn=os.write):
 while data:
  n=write_fn(fd,data)
  if n<=0 or n>len(data):raise OSError(errno.EIO,'invalid/zero write')
  data=data[n:]
def copy_metadata(source,dest):
 native_ok(lib.fcopyfile(source,dest,None,7))
 # fcopyfile can add UF_HIDDEN to tracked dot-file destinations. Restore the
 # complete original flags on this exclusively owned destination FD, then
 # retain strict metadata/readback equality. Failure remains fail-closed.
 native_ok(lib.fchflags(dest,os.fstat(source).st_flags))

def publish(root,new,expected,*,backup_root,expected_snapshot=None,consent=False,cooperative=False,fault=lambda point:None,write_fn=os.write,expected_identity=None):
 if not consent:raise PermissionError('explicit consent and preview required')
 if not cooperative:raise PermissionError('automatic existing-file replacement requires cooperative editing agreement')
 if not isinstance(new,bytes) or len(new)>MAX:raise ValueError('bounded bytes required')
 handles=[];pfd=bfd=lock=source=backup=stage=None;receipt=None;cause=None;cleanup=[];result=None;locked=False
 def own(fd):handles.append(fd);return fd
 try:
  pfd=own(parent(root));bfd=own(parent(backup_root));lock=own(leaf(pfd,'.dosuti-agents.lock',os.O_RDWR))
  info=os.fstat(lock)
  if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise Conflict('invalid cooperative lock')
  fault('before_lock');fcntl.flock(lock,fcntl.LOCK_EX);locked=True
  try:source=own(leaf(pfd,'AGENTS.md'));old=snap(source)
  except FileNotFoundError:old=None
  if (old['sha256'] if old else None)!=expected or (expected_snapshot!=old) or (expected_identity is not None and (not old or old['identity']!=expected_identity)):raise Conflict('revision/identity/metadata conflict')
  if old and old['metadata']['flags'] & 0x60006:raise Conflict('immutable/append flags require explicit manual review')
  if new==(read(source) if source is not None else b''):result={'state':'unchanged'}
  else:
   token=new_id();backup_name='.dosuti-agents-backup-'+token;stage_name='.dosuti-agents-stage-'+token
   saved=None
   if source is not None:
    backup=own(os.open(backup_name,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=bfd))
    write_all(backup,read(source),write_fn);copy_metadata(source,backup);fault('backup_flush');os.fsync(backup)
    saved=snap(backup)
    if saved['sha256']!=old['sha256'] or saved['metadata']!=old['metadata']:raise Conflict('backup bytes/metadata mismatch')
   else:backup_name=None
   stage=own(os.open(stage_name,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=pfd))
   fault('stage_write');write_all(stage,new,write_fn);fault('metadata');copy_metadata(source,stage) if source is not None else None;fault('stage_flush');os.fsync(stage)
   staged=snap(stage)
   if staged['sha256']!=hashlib.sha256(new).hexdigest() or (old and staged['metadata']!=old['metadata']):raise Conflict('stage bytes/metadata mismatch')
   receipt=dict(schema='dosuti_agents_receipt_v1',state='prepared',parent=identity(pfd),backup_root=str(backup_root),backup_parent=identity(bfd),original=old,backup=backup_name,backup_snapshot=saved,stage=stage_name,published=staged)
   # Immutable pre-publication receipt: recovery observes identities, never blindly replays.
   rfd=own(os.open('.dosuti-agents-receipt-'+token+'.json',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=bfd));write_all(rfd,json.dumps(receipt).encode());os.fsync(rfd);os.fsync(bfd);os.fsync(pfd)
   fault('before_cas');fresh_parent(root,pfd)
   fresh_parent(backup_root,bfd)
   try:current=own(leaf(pfd,'AGENTS.md'));current_snapshot=snap(current)
   except FileNotFoundError:current_snapshot=None
   if current_snapshot!=old or (source is not None and snap(source)!=old):raise Conflict('source changed during preparation')
   check_stage=own(leaf(pfd,stage_name))
   if snap(check_stage)!=staged:raise Conflict('owned stage entry changed')
   fault('before_replace');receipt['state']='publication_unverified'
   if old is None:
    from safe_material_import import move_exclusive
    move_exclusive(pfd,stage_name,pfd,'AGENTS.md')
   else:os.replace(stage_name,'AGENTS.md',src_dir_fd=pfd,dst_dir_fd=pfd)
   receipt['state']='published_unverified';fault('after_replace');os.fsync(pfd)
   fresh_parent(root,pfd);verified=own(leaf(pfd,'AGENTS.md'));fault('verification')
   if snap(verified)!=staged:raise Conflict('post-publication verification mismatch')
   receipt['state']='confirmed';result=receipt
 except BaseException as e:cause=e
 finally:
  # All stage/read/receipt handles close before lock release. No pending I/O exists here.
  for fd in reversed(handles):
   if fd in (lock,pfd,bfd):continue
   try:os.close(fd)
   except BaseException as e:cleanup.append(e)
  if locked:
   try:fcntl.flock(lock,fcntl.LOCK_UN)
   except BaseException as e:cleanup.append(e)
  for fd in [lock,bfd,pfd]:
   if fd is not None:
    try:os.close(fd)
    except BaseException as e:cleanup.append(e)
 if cause is not None or cleanup:raise PublishError(cause or cleanup[0],receipt,cleanup) from cause
 return result

def inspect_receipt(root,receipt):
 pfd=parent(root)
 try:
  if identity(pfd)!=receipt['parent']:return 'unknown_parent'
  fd=leaf(pfd,'AGENTS.md')
  try:s=snap(fd)
  finally:os.close(fd)
  if s==receipt['published']:return 'published_matching'
  if s==receipt['original']:return 'original_matching'
  return 'unknown_foreign_or_changed'
 finally:os.close(pfd)

def restore(root,receipt,*,consent=False,cooperative=False,fault=lambda p:None):
 if not consent or not cooperative:raise PermissionError('explicit recovery with cooperative agreement required')
 if inspect_receipt(root,receipt)!='published_matching':raise Conflict('recovery target not confirmed; preserve unknown data')
 name=receipt['backup']
 if not name or not name.startswith('.dosuti-agents-backup-') or '/' in name:raise Conflict('invalid backup reference')
 pfd=parent(receipt['backup_root'])
 try:
  if identity(pfd)!=receipt['backup_parent']:raise Conflict('backup directory changed')
  fd=leaf(pfd,name)
  try:
   if snap(fd)!=receipt['backup_snapshot']:raise Conflict('backup identity/bytes/metadata changed')
   original=read(fd)
  finally:os.close(fd)
 finally:os.close(pfd)
 return publish(root,original,receipt['published']['sha256'],backup_root=receipt['backup_root'],expected_snapshot=receipt['published'],consent=True,cooperative=True,expected_identity=receipt['published']['identity'],fault=fault)


def prepare(root):
 """Explicit one-time consent/setup fixture step; no replace or retry on collision.
 Persistent lock must exist before concurrent publishers are admitted.
 """
 fd=parent(root)
 try:
  try:lock=os.open('.dosuti-agents.lock',os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
  except FileExistsError:lock=leaf(fd,'.dosuti-agents.lock',os.O_RDWR)
  info=os.fstat(lock)
  if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:os.close(lock);raise Conflict('invalid cooperative lock')
  try:os.fsync(lock)
  finally:os.close(lock)
  os.fsync(fd)
 finally:os.close(fd)
