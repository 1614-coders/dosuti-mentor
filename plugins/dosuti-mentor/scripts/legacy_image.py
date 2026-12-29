"""macOS SQLite images: memory SQL, pinned publication, no native path connection.

The profile flock serializes application writers. An independent Darwin OFD
lock on the original inode excludes native SQLite writers until publication.
No database, sidecar or temporary file is ever deleted by this module.
"""
from contextlib import contextmanager
import ctypes,fcntl,hashlib,json,os,sqlite3,stat,struct,sys,uuid,time,errno
from contextvars import ContextVar
_ACTIVE=ContextVar("legacy_image_active",default={})
_LAST=ContextVar("legacy_image_last_receipt",default=None)
_EXPECTED_ROOT=ContextVar("legacy_image_expected_root",default=None)
from pathlib import Path
from learning_block_store import Transaction,CommitInterrupted
from safe_zip_import import Directories

NAME='progress.sqlite3'
LIMIT=64*1024*1024
META='_dosuti_image'
COMMITS='_dosuti_image_commits'
PRE_ACTIVATION='_dosuti_lbs_pre_activation'
ACTIVATED_TABLE='mentor_learning_blocks'
# Public Darwin SDK sys/fcntl.h: off_t, off_t, pid_t, short, short.
F_OFD_SETLK=90


def encoded(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def digest(value):return hashlib.sha256(encoded(value)).hexdigest()
def identity(info):return (info.st_dev,info.st_ino)


def memory_database(raw=None):
    c=sqlite3.connect(':memory:')
    try:
        if not hasattr(c,'deserialize') or not hasattr(c,'serialize'):raise ValueError('SQLite image API unavailable; no fallback')
        options={r[0] for r in c.execute('PRAGMA compile_options')}
        if 'TEMP_STORE=0' in options:raise ValueError('SQLite cannot guarantee memory temporary storage')
        c.execute('PRAGMA temp_store=MEMORY')
        if c.execute('PRAGMA temp_store').fetchone()[0]!=2:raise ValueError('SQLite memory temporary storage unavailable')
        if raw:
            if raw[:16]!=b'SQLite format 3\0' or raw[18:20]!=b'\1\1':raise ValueError('Invalid or WAL SQLite image; preserve database')
            c.deserialize(raw)
        if c.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Corrupt SQLite image; preserve database')
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' OR upper(sql) LIKE '%VIRTUAL TABLE%'").fetchone():raise ValueError('Unsupported executable SQLite schema; preserve database')
        page_size=c.execute('PRAGMA page_size').fetchone()[0]
        c.execute('PRAGMA max_page_count='+str(LIMIT//page_size))
        c.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,LIMIT)
        def authorize(action,a,b,db,source):
            if action in (sqlite3.SQLITE_ATTACH,sqlite3.SQLITE_DETACH,sqlite3.SQLITE_CREATE_TRIGGER,sqlite3.SQLITE_CREATE_TEMP_TRIGGER,sqlite3.SQLITE_CREATE_VTABLE):return sqlite3.SQLITE_DENY
            if action==sqlite3.SQLITE_FUNCTION and (b or '').lower() in ('load_extension','readfile','writefile'):return sqlite3.SQLITE_DENY
            if action==sqlite3.SQLITE_PRAGMA and b is not None and (a or '').lower() not in ('table_info','table_xinfo','index_info','index_list','foreign_key_list'):return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        c.set_authorizer(authorize);c.row_factory=sqlite3.Row
        return c
    except BaseException:
        c.close();raise


def fingerprint(c):
    """Detect writes bypassing the revision protocol, without a self-hash."""
    def cell(v):
        if v is None:return ['null']
        if isinstance(v,bytes):return ['blob',v.hex()]
        if isinstance(v,float):return ['float',v.hex()]
        return [type(v).__name__,v]
    h=hashlib.sha256()
    schema=c.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT IN (?,?) ORDER BY type,name",(META,COMMITS)).fetchall()
    for row in schema:
        h.update(encoded(list(row)))
        if row['type']=='table':
            name='"'+row['name'].replace('"','""')+'"'
            values=sorted(encoded([cell(x) for x in r]) for r in c.execute('SELECT * FROM '+name))
            for raw in values:h.update(len(raw).to_bytes(8,'big'));h.update(raw)
    return h.hexdigest()


def meta(c):
    if c.execute('SELECT 1 FROM sqlite_master WHERE name=?',(META,)).fetchone() is None:return None
    rows=c.execute('SELECT revision,state_hash FROM '+META).fetchall()
    if len(rows)!=1 or type(rows[0]['revision']) is not int or rows[0]['revision']<1:raise ValueError('Invalid SQLite image metadata')
    if rows[0]['state_hash']!=fingerprint(c):raise ValueError('Incompatible SQLite writer changed data outside the image protocol; preserve database')
    return rows[0]['revision']


def ofd(fd,exclusive):
    # OFD locks survive a close of another FD, unlike process-owned F_SETLK.
    fcntl.fcntl(fd,F_OFD_SETLK,struct.pack('qqihh',0,0,0,fcntl.F_WRLCK if exclusive else fcntl.F_RDLCK,os.SEEK_SET))


def full_sync(fd):
    os.fsync(fd)
    fcntl.fcntl(fd,fcntl.F_FULLFSYNC)


def copy_metadata(source,dest):
    # COPYFILE_ACL|COPYFILE_STAT|COPYFILE_XATTR; both operands already pinned.
    library=ctypes.CDLL('/usr/lib/libSystem.B.dylib',use_errno=True)
    call=library.fcopyfile;call.argtypes=[ctypes.c_int,ctypes.c_int,ctypes.c_void_p,ctypes.c_uint32];call.restype=ctypes.c_int
    if call(source,dest,None,7):raise OSError(ctypes.get_errno(),'Cannot preserve SQLite metadata')
    a,b=os.fstat(source),os.fstat(dest)
    if (a.st_mode,a.st_uid,a.st_gid,a.st_flags)!=(b.st_mode,b.st_uid,b.st_gid,b.st_flags):raise ValueError('SQLite metadata readback mismatch')


@contextmanager
def profile_lock(tx):
    fd=os.open('.legacy-progress.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=tx.parent)
    acquired=False
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError('SQLite lock must be an ordinary single-link file')
        deadline=time.monotonic()+30
        while True:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);acquired=True;break
            except BlockingIOError:
                if time.monotonic()>=deadline:raise TimeoutError('SQLite profile writer is busy')
                time.sleep(.01)
        yield fd
    except BaseException as e:
        tx.state.failed(e);raise
    finally:
        if acquired:
            try:fcntl.flock(fd,fcntl.LOCK_UN)
            except BaseException as e:tx.state.failed(e)
        try:os.close(fd)
        except BaseException as e:tx.state.failed(e)


class ImageTransaction:
    def __init__(self,root,profile,intent,payload,expected=None,state=None,expected_directories=None):
        from course import slug
        if sys.platform!='darwin':raise ValueError('SQLite image storage requires macOS; no fallback')
        self.expected_directories=expected_directories
        self.root=Path(root);self.folder=self.root/'learners'/slug(profile)
        self.intent=intent;self.payload_hash=digest(dict(payload=payload,expected_revision=expected));self.expected=expected;self.state=state or Transaction()
        self.guard=Directories();self.connection=None;self.fd=None;self.stage_fd=None;self.stack=None
        self.receipt=None;self.recovered=False;self.published=False;self.revision=0
        self.old_activated=False;self.required_activated=False;self.required_intent=None
        self.first_submit_fd=None
    def setup(self):
        self.root_fd=self.guard.pin(self.root)
        expected_root=_EXPECTED_ROOT.get()
        if expected_root is not None and identity(os.fstat(self.root_fd))!=expected_root:raise ValueError('Course directory binding changed before writer open')
        if self.expected_directories and identity(os.fstat(self.root_fd))!=identity(self.expected_directories[0]):raise ValueError('Course directory binding changed')
        fd=self.root_fd
        for name in ('learners',self.folder.name):
            fd=self.guard.open(fd,name,create=self.expected_directories is None)
        self.parent=fd;self.guard.check()
        if self.expected_directories and identity(os.fstat(self.parent))!=identity(self.expected_directories[1]):raise ValueError('Profile directory binding changed')
    def sidecars(self):
        for suffix in ('-journal','-wal','-shm'):
            try:os.stat(NAME+suffix,dir_fd=self.parent,follow_symlinks=False)
            except FileNotFoundError:continue
            raise ValueError('SQLite WAL/journal/sidecar present; preserve all files')
    def read(self,write=False):
        self.guard.check();self.sidecars()
        flags=(os.O_RDWR if write else os.O_RDONLY)|os.O_NOFOLLOW|os.O_NONBLOCK
        try:self.fd=os.open(NAME,flags,dir_fd=self.parent)
        except FileNotFoundError:return None,None
        except OSError as e:
            if e.errno in (errno.ELOOP,errno.ENOTDIR):raise ValueError('SQLite path must not be a link') from e
            raise
        before=os.fstat(self.fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size>LIMIT:raise ValueError('SQLite must be a bounded ordinary single-link file')
        try:ofd(self.fd,write)
        except OSError as e:raise ValueError('Incompatible SQLite reader/writer or unavailable OFD lock; no publication') from e
        raw=self.read_fd(self.fd);after=os.fstat(self.fd)
        if (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise ValueError('SQLite changed during snapshot')
        self.guard.check();self.sidecars()
        return raw,identity(before)
    @staticmethod
    def read_fd(fd):
        os.lseek(fd,0,os.SEEK_SET);parts=[];size=0
        while True:
            chunk=os.read(fd,65536)
            if not chunk:break
            size+=len(chunk)
            if size>LIMIT:raise ValueError('SQLite image exceeds memory budget')
            parts.append(chunk)
        return b''.join(parts)
    def initialize(self):
        self.old,self.previous=self.read(write=True)
        if self.old is None:
            intent=lecture_intent(self)
            if intent and not pre_activation_absence(self,intent):
                raise ValueError('SQLite authority is missing or activation is ambiguous; preserve checkpoint')
        self.connection=memory_database(self.old);self.revision=meta(self.connection) or 0
        self.old_activated=bool(self.connection.execute("SELECT 1 FROM sqlite_master WHERE name=?",(ACTIVATED_TABLE,)).fetchone())
        if self.revision:
            row=self.connection.execute('SELECT payload_hash,receipt FROM '+COMMITS+' WHERE intent=?',(self.intent,)).fetchone()
            if row:
                if row['payload_hash']!=self.payload_hash:raise ValueError('Commit ID reused with another payload')
                self.receipt=json.loads(row['receipt']);self.state.observed_receipt(self.receipt)
                self.recovered=True;return
        if self.expected is not None and self.expected!=self.revision:raise ValueError('SQLite image revision conflict')
        self.connection.execute('BEGIN IMMEDIATE')
    def before_publish(self):self.guard.check()
    def replace(self,name):
        if self.previous is None:
            from safe_material_import import move_exclusive
            move_exclusive(self.parent,name,self.parent,NAME)
        else:os.replace(name,NAME,src_dir_fd=self.parent,dst_dir_fd=self.parent)
    def check_source(self):
        self.guard.check();self.sidecars()
        lock=os.stat('.legacy-progress.lock',dir_fd=self.parent,follow_symlinks=False)
        if identity(lock)!=identity(os.fstat(self.lock)):raise ValueError('SQLite profile lock changed')
        try:current=os.stat(NAME,dir_fd=self.parent,follow_symlinks=False)
        except FileNotFoundError:current=None
        if (identity(current) if current else None)!=self.previous:raise ValueError('SQLite identity changed; no publication')
        if self.fd is not None and self.read_fd(self.fd)!=self.old:raise ValueError('SQLite source changed; no publication')
    def observe(self,raw,new):
        # Never route observation through a new pathname connection or redirect.
        try:f=os.open(NAME,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW,dir_fd=self.parent)
        except FileNotFoundError:return 'unknown'
        try:
            info=os.fstat(f)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink not in (1,2):return 'unknown'
            found=self.read_fd(f)
            if identity(info)==new and found==raw:return 'confirmed'
            if identity(info)==self.previous and found==self.old:return 'not_submitted'
            return 'unknown'
        finally:os.close(f)
    def prepare_activation(self):
        """Record intent for an explicit activation, without authorizing submit."""
        return lecture_intent(self,create=True)
    def sync_intent(self):
        intent=lecture_intent(self,sync=True)
        if self.required_activated and not intent:
            raise ValueError('Activated SQLite has no intent evidence; preserve authority')
        return intent
    def sync_latch(self,intent,activation=False):
        if not intent:return
        found=publication_latch(self,intent,create=activation and not self.old_activated,sync=True)
        if self.required_activated and intent['schema']=='legacy_lbs_intent_v2' and not found:
            raise ValueError('Activated SQLite has no submit evidence; preserve authority')
    def verify_first_submit(self):
        entry=os.stat(PUBLICATION_LATCH,dir_fd=self.parent,follow_symlinks=False)
        held=os.fstat(self.first_submit_fd)
        if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink!=1
                or identity(entry)!=identity(held)):
            raise ValueError('First activation submit marker changed; preserve it')

    def cancel_first_submit(self):
        """Cancel our unsubmitted activation under the common profile lock.

        All participating writers hold this lock through directory sync.
        External mutation bypassing that protocol is outside this guarantee.
        """
        self.check_source()
        if lecture_intent(self)!=self.required_intent:
            raise ValueError('First activation intent changed; preserve submit evidence')
        self.verify_first_submit()
        os.unlink(PUBLICATION_LATCH,dir_fd=self.parent)
        os.fsync(self.parent)
        self.guard.check()
    def verify_current(self,fd,raw):
        self.guard.check();self.sidecars()
        lock=os.stat('.legacy-progress.lock',dir_fd=self.parent,follow_symlinks=False)
        if identity(lock)!=identity(os.fstat(self.lock)):raise ValueError('SQLite profile lock changed')
        entry=os.stat(NAME,dir_fd=self.parent,follow_symlinks=False)
        info=os.fstat(fd)
        if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink!=1
                or identity(entry)!=identity(info) or self.read_fd(fd)!=raw):
            raise ValueError('SQLite authority changed while confirming durability')
    def flush_current(self,fd,raw):
        """The single durability acknowledgement, used by publish/retry/recovery."""
        self.verify_current(fd,raw)
        full_sync(fd);os.fsync(self.parent)
        self.verify_current(fd,raw)
        self.state.observation='observed';self.state.durability='confirmed'
        self.state.outcome='confirmed';self.verified_raw=raw
    def confirm_current(self):
        """Sync an observed current image, never reapply its SQL or rename it."""
        if self.fd is None:raise ValueError('No current SQLite image to acknowledge')
        self.state.outcome='unknown';self.state.observation='observed';self.state.durability='unconfirmed'
        self.required_activated=self.old_activated
        self.verify_current(self.fd,self.old)
        intent=self.sync_intent();self.sync_latch(intent)
        self.flush_current(self.fd,self.old)
    def publish(self,receipt=None,*,activation=False,publication_guard=None):
        if self.recovered:
            self.confirm_current();return self.receipt
        if self.published:
            if self.state.durability!='confirmed':raise ValueError('Observed publication requires recovery')
            return self.receipt
        self.connection.execute('CREATE TABLE IF NOT EXISTS '+META+' (revision INTEGER NOT NULL,state_hash TEXT NOT NULL)')
        self.connection.execute('CREATE TABLE IF NOT EXISTS '+COMMITS+' (intent TEXT PRIMARY KEY,payload_hash TEXT NOT NULL,receipt TEXT NOT NULL)')
        self.receipt=receipt or dict(commit_id=self.intent,payload_hash=self.payload_hash,revision=self.revision+1,outcome='confirmed')
        self.state.receipt=self.receipt
        self.state.observation='not_observed';self.state.durability='unconfirmed'
        self.required_activated=bool(self.connection.execute("SELECT 1 FROM sqlite_master WHERE name=?",(ACTIVATED_TABLE,)).fetchone())
        self.required_intent=self.sync_intent()
        preserve_pre_activation(self,self.required_intent)
        state_hash=fingerprint(self.connection)
        self.connection.execute('DELETE FROM '+META)
        self.connection.execute('INSERT INTO '+META+' VALUES(?,?)',(self.revision+1,state_hash))
        self.connection.execute('INSERT INTO '+COMMITS+' VALUES(?,?,?)',(self.intent,self.payload_hash,json.dumps(self.receipt)))
        self.connection.commit();raw=self.connection.serialize()
        if len(raw)>LIMIT:raise MemoryError('SQLite candidate exceeds memory budget')
        with memory_reader(raw) as check:
            if meta(check)!=self.revision+1:raise ValueError('SQLite candidate verification failed')
        connection=self.connection;self.connection=None;connection.close()
        name=NAME+'.'+uuid.uuid4().hex+'.tmp';self.state.candidate=name
        self.stage_fd=os.open(name,os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_RDWR,0o600,dir_fd=self.parent)
        ofd(self.stage_fd,True)
        offset=0
        while offset<len(raw):
            count=os.write(self.stage_fd,raw[offset:])
            if count<=0:raise OSError('Zero SQLite stage write')
            offset+=count
        if self.fd is not None:copy_metadata(self.fd,self.stage_fd)
        full_sync(self.stage_fd)
        if self.read_fd(self.stage_fd)!=raw:raise OSError('SQLite image readback failed')
        new=identity(os.fstat(self.stage_fd));self.check_source();self.before_publish();self.guard.check()
        submitted=False
        sync_attempted=False
        try:
            self.sync_latch(self.required_intent,activation)
            if self.first_submit_fd is not None:
                self.verify_first_submit()
            if publication_guard is not None:
                publication_guard()
            self.state.outcome='unknown'
            submitted=True
            self.replace(name);self.published=True
            observed=self.observe(raw,new)
            if observed!='confirmed':raise OSError('SQLite publication not observed')
            self.state.observation='observed'
            sync_attempted=True;self.flush_current(self.stage_fd,raw)
        except BaseException as e:
            self.state.failed(e)
            if not submitted:
                try:
                    if self.first_submit_fd is not None:
                        self.cancel_first_submit()
                        self.state.outcome='not_submitted'
                except BaseException as cleanup:
                    self.state.failed(cleanup)
                    self.state.outcome='unknown'
                raise
            try:
                observed=self.observe(raw,new)
                if observed=='confirmed':
                    self.published=True;self.state.observation='observed'
                    if not sync_attempted:
                        # Complete interrupted rename once; never retry a failed sync.
                        sync_attempted=True;self.flush_current(self.stage_fd,raw)
                    elif self.state.durability!='confirmed':self.state.outcome='unknown'
                else:
                    self.state.observation='not_observed' if observed=='not_submitted' else 'unknown'
                    self.state.outcome=observed
            except BaseException as observation:
                self.state.failed(observation);self.state.outcome='unknown'
            raise

        return self.receipt
    def close_guard(self):
        while self.guard.fds:
            fd=self.guard.fds.pop()
            try:os.close(fd)
            except BaseException as e:self.state.failed(e)
    def read_document(self,name):return read_document(self,name)
    def publish_document(self,name,value):return publish_document(self,name,value)
    def cleanup(self):
        for attr in ('connection','stage_fd','first_submit_fd','fd'):
            value=getattr(self,attr);setattr(self,attr,None)
            if value is not None:
                try:value.close() if attr=='connection' else os.close(value)
                except BaseException as e:self.state.failed(e)


@contextmanager
def memory_reader(raw):
    c=memory_database(raw)
    try:yield c
    finally:c.close()


@contextmanager
def writer(root,profile,intent,payload,*,expected=None,state=None,publish_on_exit=True,expected_directories=None,confirm_read=False):
    tx=ImageTransaction(root,profile,intent,payload,expected,state,expected_directories)
    failure=None
    try:
        try:tx.setup()
        except OSError as e:
            if e.errno in (errno.ELOOP,errno.ENOTDIR):raise ValueError('Profile path must not contain links') from e
            raise
        with tx.state.scope(profile_lock(tx)) as lock:
            tx.lock=lock
            try:
                tx.guard.check();tx.initialize()
                key=(str(Path(root).absolute()),profile)
                if key in _ACTIVE.get():raise ValueError("Nested SQLite writer is unsupported")
                token=_ACTIVE.set(_ACTIVE.get()|{key:tx})
                try:yield tx
                finally:_ACTIVE.reset(token)
                if publish_on_exit and not tx.recovered and not tx.published:tx.publish()
                elif not tx.published and (tx.recovered or confirm_read):tx.confirm_current()
            except BaseException as e:tx.state.failed(e);raise
            finally:
                tx.cleanup()
                try:tx.guard.check()
                except BaseException as e:tx.state.failed(e)
    except BaseException as e:
        failure=e;tx.state.failed(e)
    finally:
        tx.cleanup()
        if tx.guard.links:
            try:tx.guard.check()
            except BaseException as e:tx.state.failed(e)
        tx.close_guard()
    if tx.state.outcome=='confirmed' and tx.state.receipt is not None:_LAST.set(tx.state.receipt)
    if tx.state.failures:
        if state is not None:raise tx.state.failures[0]
        if tx.state.receipt is not None or len(tx.state.failures)>1 or tx.state.outcome=='unknown':
            raise tx.state.interruption() from tx.state.failures[0]
        raise tx.state.failures[0]


@contextmanager
def reader(root,profile):
    active=_ACTIVE.get().get((str(Path(root).absolute()),profile))
    if active is not None and active.connection is not None:
        yield active.connection;return
    if active is not None and active.published:
        if not hasattr(active,'verified_raw'):raise ValueError('Publication observed but durability is unconfirmed; recover')
        with memory_reader(active.verified_raw) as c:
            meta(c);yield c
        return
    tx=ImageTransaction(root,profile,'read',{})
    try:
        tx.root_fd=tx.guard.pin(tx.root)
        try:tx.parent=tx.guard.pin(tx.folder)
        except FileNotFoundError:
            yield None;return
        raw,_=tx.read()
        if raw is None:yield None;return
        with memory_reader(raw) as c:
            meta(c)
            # The immutable memory snapshot no longer needs a file lock/FD.
            tx.cleanup();yield c
    finally:
        tx.cleanup();tx.close_guard()
        if tx.state.failures:raise tx.state.failures[0]


def recover(root,profile,intent,payload,expected=None):
    # Missing metadata is unknown, never permission to replay. Once metadata
    # exists, re-read exact evidence under the same cooperative writer lock.
    with reader(root,profile) as c:
        if c is None or meta(c) is None:return None
    with writer(root,profile,intent,payload,expected=expected,publish_on_exit=False,confirm_read=True) as tx:
        if tx.recovered:return tx.receipt
        return None


INTENT='.legacy-lbs-intent.json'


def lecture_intent(tx,create=False,*,sync=False):
    """Negative recovery evidence only; never a checkpoint or commit authority.

    It must be durable before the first activation image is published. A v2
    absent origin is usable only before durable publication evidence exists.
    An unreadable or unexpectedly missing established DB never permits fallback.
    The v1 null origin is ambiguous and cannot be upgraded by guessing.
    """
    tx.guard.check()
    raw=encoded(dict(schema='legacy_lbs_intent_v2',profile=tx.folder.name,base_sha256=hashlib.sha256(tx.old).hexdigest() if getattr(tx,'old',None) is not None else None))
    flags=(os.O_RDWR if create or sync else os.O_RDONLY)|os.O_NOFOLLOW|os.O_NONBLOCK
    try:fd=os.open(INTENT,flags,dir_fd=tx.parent)
    except FileNotFoundError:
        if not create:return False
        fd=os.open(INTENT,os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_RDWR,0o600,dir_fd=tx.parent)
        primary=None
        try:
            position=0
            while position<len(raw):
                n=os.write(fd,raw[position:])
                if n<=0:raise OSError('Zero activation intent write')
                position+=n
            full_sync(fd)
            if tx.read_fd(fd)!=raw:raise OSError('Activation intent readback failed')
        except BaseException as e:
            primary=e;tx.state.failed(e);raise
        finally:
            try:os.close(fd)
            except BaseException as cleanup:
                tx.state.failed(cleanup)
                if primary is None:raise
        os.fsync(tx.parent);tx.guard.check();return json.loads(raw)
    primary=None
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>4096:raise ValueError('Unverified activation intent; preserve it')
        found=tx.read_fd(fd)
        value=json.loads(found)
        if (not isinstance(value,dict) or set(value)!={'schema','profile','base_sha256'} or value['schema'] not in ('legacy_lbs_intent_v1','legacy_lbs_intent_v2') or value['profile']!=tx.folder.name or (value['base_sha256'] is not None and (not isinstance(value['base_sha256'],str) or len(value['base_sha256'])!=64))):raise ValueError('Unverified activation intent; preserve it')
        if create or sync:full_sync(fd)
    except BaseException as e:
        primary=e;tx.state.failed(e);raise
    finally:
        try:os.close(fd)
        except BaseException as cleanup:
            tx.state.failed(cleanup)
            if primary is None:raise
    if create or sync:os.fsync(tx.parent)
    tx.guard.check();return value


PUBLICATION_LATCH='.legacy-lbs-submit.json'


def publication_latch(tx,intent,create=False,*,sync=False):
    """Durable evidence that activation could have committed.

    Flush before submitting the DB rename. Only the creating transaction may
    cancel its first-submit marker before entering rename.
    """
    if not intent:raise ValueError('Activation intent is missing')
    raw=encoded(dict(schema='legacy_lbs_submit_v1',intent_hash=digest(intent)))
    tx.guard.check()
    try:fd=os.open(PUBLICATION_LATCH,(os.O_RDWR if create or sync else os.O_RDONLY)|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=tx.parent)
    except FileNotFoundError:
        if not create:return False
        first=tx.previous is None
        try:
            fd=os.open(PUBLICATION_LATCH,os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=tx.parent)
        except OSError:
            if first:
                tx.state.outcome='unknown'
            raise
        if first:
            # Keep ownership pinned through submission or verified cancellation.
            tx.first_submit_fd=fd
        primary=None
        try:
            offset=0
            while offset<len(raw):
                count=os.write(fd,raw[offset:])
                if count<=0:raise OSError('Zero activation publication evidence write')
                offset+=count
            full_sync(fd)
            if tx.read_fd(fd)!=raw:raise OSError('Activation publication evidence readback mismatch')
        except BaseException as e:
            primary=e;tx.state.failed(e);raise
        finally:
            if not first:
                try:os.close(fd)
                except BaseException as cleanup:
                    tx.state.failed(cleanup)
                    if primary is None:raise
        os.fsync(tx.parent);tx.guard.check();return True
    primary=None
    try:
        if sync and tx.previous is None:
            tx.state.outcome='unknown'
            raise ValueError('Unexpected submit evidence for missing SQLite; preserve it')
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>4096:
            raise ValueError('Unverified activation publication evidence; preserve it')
        if tx.read_fd(fd)!=raw:raise ValueError('Activation publication evidence differs; preserve it')
        # Readable bytes do not prove a prior sync succeeded. Every publishing
        # attempt must re-establish file and directory durability, including retry.
        if create or sync:full_sync(fd)
    except BaseException as e:
        primary=e;tx.state.failed(e);raise
    finally:
        try:os.close(fd)
        except BaseException as cleanup:
            tx.state.failed(cleanup)
            if primary is None:raise
    if create or sync:os.fsync(tx.parent)
    tx.guard.check();return True


def pre_activation_absence(tx,intent):
    # A v1 null basis lacks the pre-submit protocol, and is inherently ambiguous.
    # Never infer nonactivation retroactively for such an old pending marker.
    return (intent['schema']=='legacy_lbs_intent_v2' and intent['base_sha256'] is None
            and not publication_latch(tx,intent))


def unactivated_absence(root,profile,intent):
    tx=ImageTransaction(root,profile,'absence probe',{})
    try:
        tx.root_fd=tx.guard.pin(tx.root);tx.parent=tx.guard.pin(tx.folder)
        return pre_activation_absence(tx,intent)
    finally:
        tx.close_guard()
        if tx.state.failures:raise tx.state.failures[0]


def preserve_pre_activation(tx,intent):
    """Carry the proven pre-activation lineage in an ordinary image commit."""
    if not intent:
        return
    matches = (pre_activation_absence(tx, intent) if tx.old is None
               else hashlib.sha256(tx.old).hexdigest() == intent['base_sha256'])
    if not matches:
        return
    # Activation publishes its journal and cursor itself. Only an ordinary
    # image descended from the exact intent basis may establish this evidence.
    if tx.connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (ACTIVATED_TABLE,)).fetchone():
        return
    tx.connection.execute(f'CREATE TABLE {PRE_ACTIVATION} (intent_hash TEXT NOT NULL)')
    tx.connection.execute(f'INSERT INTO {PRE_ACTIVATION} VALUES (?)', (digest(intent),))


def retire_pre_activation(tx):
    """Retire only our validated witness, atomically with LBS activation."""
    if not tx.connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (PRE_ACTIVATION,)).fetchone():
        return
    columns = tx.connection.execute(f'PRAGMA table_info({PRE_ACTIVATION})').fetchall()
    if (len(columns) != 1 or columns[0]['name'] != 'intent_hash'
            or columns[0]['type'].upper() != 'TEXT' or columns[0]['notnull'] != 1):
        raise ValueError('Unverified pre-activation metadata; preserve database')
    rows = tx.connection.execute(f'SELECT intent_hash FROM {PRE_ACTIVATION}').fetchall()
    intent = lecture_intent(tx)
    if not intent or len(rows) != 1 or rows[0][0] != digest(intent):
        raise ValueError('Unverified pre-activation metadata; preserve database')
    tx.connection.execute(f'DROP TABLE {PRE_ACTIVATION}')


def matches_pre_activation(connection, intent):
    """Called on a validated snapshot with no activated journal."""
    # An uncommitted memory image may already contain schema initialization.
    # Its origin is the pinned absence validated under the common writer lock.
    for tx in _ACTIVE.get().values():
        if tx.connection is connection and tx.old is None and pre_activation_absence(tx, intent):
            return True
    if hashlib.sha256(connection.serialize()).hexdigest() == intent['base_sha256']:
        return True
    for table in (META, PRE_ACTIVATION):
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            return False
    rows = connection.execute(f'SELECT intent_hash FROM {PRE_ACTIVATION}').fetchall()
    return len(rows) == 1 and rows[0][0] == digest(intent)


def has_lecture_intent(root,profile):
    """Read only the negative activation evidence; no SQLite or file creation."""
    tx=ImageTransaction(root,profile,'intent probe',{})
    try:
        tx.root_fd=tx.guard.pin(tx.root)
        try:tx.parent=tx.guard.pin(tx.folder)
        except FileNotFoundError:return False
        return lecture_intent(tx)
    finally:
        tx.close_guard()
        if tx.state.failures:raise tx.state.failures[0]


@contextmanager
def authority_lock(root,folder,name,create=False):
    """Existing lesson/cursor protocol, opened only through pinned components."""
    from storage_lock import file_lock
    guard=Directories();state=Transaction();errors=state.failures;token=None
    if _EXPECTED_ROOT.get() is None:_LAST.set(None)
    try:
        root_fd=guard.pin(root);parent=root_fd
        for component in Path(folder).relative_to(root).parts:parent=guard.open(parent,component,create=create)
        guard.check();expected=identity(os.fstat(root_fd))
        previous=_EXPECTED_ROOT.get()
        if previous is not None and previous!=expected:raise ValueError('Course identity changed while locking')
        token=_EXPECTED_ROOT.set(expected)
        with state.scope(file_lock(Path(folder)/name,directory_fd=parent)):
            guard.check();yield parent;guard.check()
    except BaseException as e:state.failed(e)
    finally:
        if token is not None:_EXPECTED_ROOT.reset(token)
        while guard.fds:
            fd=guard.fds.pop()
            try:os.close(fd)
            except BaseException as e:state.failed(e)
    if errors:
        if len(errors)>1:
            if not isinstance(errors[0],CommitInterrupted):
                state.receipt=_LAST.get();state.outcome='confirmed' if state.receipt else 'not_submitted'
            raise state.interruption() from errors[0]
        raise errors[0]


def _document(tx,name):
    tx.guard.check()
    try:fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=tx.parent)
    except FileNotFoundError:return None,None
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>2_000_000:raise ValueError('Checkpoint must be an ordinary bounded single-link file')
        raw=tx.read_fd(fd)
        after=os.fstat(fd)
        if (info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise ValueError('Checkpoint changed while reading')
        return raw,identity(info)
    finally:os.close(fd)


def read_document(tx,name):
    raw,token=_document(tx,name);tx.document_basis=(name,raw,token)
    return json.loads(raw) if raw is not None else None


def publish_document(tx,name,value):
    """Nonactivated legacy checkpoint: same JSON format, pinned atomic boundary."""
    _,old,previous=tx.document_basis;raw=encoded(value)
    tx.receipt=dict(commit_id=tx.intent,payload_hash=digest(value),revision=value['revision'],outcome='confirmed')
    tx.state.receipt=tx.receipt
    stage=name+'.'+uuid.uuid4().hex+'.tmp';tx.state.candidate=stage
    tx.stage_fd=os.open(stage,os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_RDWR,0o600,dir_fd=tx.parent)
    offset=0
    while offset<len(raw):
        n=os.write(tx.stage_fd,raw[offset:])
        if n<=0:raise OSError('Zero checkpoint write')
        offset+=n
    full_sync(tx.stage_fd)
    if tx.read_fd(tx.stage_fd)!=raw:raise OSError('Checkpoint readback mismatch')
    new=identity(os.fstat(tx.stage_fd));tx.guard.check()
    if _document(tx,name)!=(old,previous):raise ValueError('Checkpoint changed before publication')
    def observe():
        found,token=_document(tx,name)
        if found==raw and token==new:return 'confirmed'
        if found==old and token==previous:return 'not_submitted'
        return 'unknown'
    try:
        tx.state.outcome='unknown'
        if previous is None:
            from safe_material_import import move_exclusive
            move_exclusive(tx.parent,stage,tx.parent,name)
        else:os.replace(stage,name,src_dir_fd=tx.parent,dst_dir_fd=tx.parent)
        tx.state.outcome=observe();os.fsync(tx.parent);tx.guard.check()
        if tx.state.outcome!='confirmed':raise OSError('Checkpoint publication unknown')
    except BaseException as e:
        tx.state.failed(e)
        try:tx.state.outcome=observe()
        except BaseException as cleanup:tx.state.failed(cleanup)
        raise
