"""Pinned macOS journal publication. No pathname fallback and no candidate cleanup."""
from contextlib import contextmanager
import hashlib,json,os,stat,sys,uuid
from pathlib import Path


class CommitInterrupted(RuntimeError):
    def __init__(self,cause,outcome,receipt,cleanup_errors=(),*,observation=None,durability=None):
        self.cause=cause;self.outcome=outcome;self.receipt=receipt;self.cleanup_errors=tuple(cleanup_errors)
        self.observation=observation;self.durability=durability
        super().__init__('Block write interrupted: '+outcome+'; recover before any retry')


def interruption_details(error):
    def detail(e):return dict(type=type(e).__name__,message=str(e),errno=getattr(e,'errno',None))
    result=dict(error='block_commit_interrupted',saved=False,outcome=error.outcome,receipt=error.receipt,
                cause=detail(error.cause),cleanup_errors=[detail(e) for e in error.cleanup_errors])
    for key in ('observation','durability'):
        value=getattr(error,key,None)
        if value is not None:result[key]=value
    return result


class Transaction:
    def __init__(self):self.receipt=None;self.outcome='not_submitted';self.failures=[];self.candidate=None
    def failed(self,e):
        if not any(x is e for x in self.failures):self.failures.append(e)
    def observed_receipt(self,receipt):
        self.receipt=receipt
        if getattr(self,'durability',None)!='confirmed':
            self.outcome='unknown';self.observation='observed';self.durability='unconfirmed'
    def interruption(self):
        primary=self.failures[0]
        if isinstance(primary,CommitInterrupted):
            # Outer lock/FD cleanup must retain the inner publication facts.
            cause=primary.cause;cleanup=list(primary.cleanup_errors)
            for error in self.failures[1:]:
                if error is not primary and not any(error is e for e in cleanup):cleanup.append(error)
            return CommitInterrupted(cause,primary.outcome,primary.receipt,cleanup,
                                     observation=primary.observation,durability=primary.durability)
        return CommitInterrupted(primary,self.outcome,self.receipt,self.failures[1:],
                                 observation=getattr(self,'observation',None),
                                 durability=getattr(self,'durability',None))
    @contextmanager
    def scope(self,cm):
        obj=cm.__enter__()
        try:yield obj
        except BaseException as e:
            self.failed(e)
            try:cm.__exit__(type(e),e,e.__traceback__)
            except BaseException as cleanup:self.failed(cleanup)
            raise
        else:
            try:cm.__exit__(None,None,None)
            except BaseException as e:self.failed(e);raise


class PinnedJournal:
    def __init__(self,course,folder,state):self.course=Path(course);self.folder=Path(folder);self.state=state
    def __enter__(self):
        if sys.platform!='darwin':raise ValueError('Learning blocks require macOS; no fallback')
        from safe_zip_import import Directories
        self.guard=Directories()
        try:
            self.root=self.guard.pin(self.course);self.parent=self.guard.pin(self.folder);self.guard.check()
        except BaseException as e:
            self.state.failed(e)
            try:self.guard.close()
            except BaseException as cleanup:self.state.failed(cleanup)
            raise
        return self
    def __exit__(self,*args):self.guard.close()
    def read_at(self,parent,name,missing=False):
        self.guard.check()
        try:fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
        except FileNotFoundError:
            if missing:return None,None
            raise
        try:
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size>2_000_000:raise ValueError('Journal object must be an ordinary bounded single-link file')
            parts=[];size=0
            while True:
                chunk=os.read(fd,65536)
                if not chunk:break
                size+=len(chunk)
                if size>2_000_000:raise ValueError('Journal file exceeds bound')
                parts.append(chunk)
            after=os.fstat(fd)
            if (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise ValueError('Journal changed while reading')
        finally:os.close(fd)
        self.guard.check();return b''.join(parts),(before.st_dev,before.st_ino)
    def write_file(self,parent,name,raw):
        fd=os.open(name,os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=parent)
        failure=None
        try:
            offset=0
            while offset<len(raw):
                count=os.write(fd,raw[offset:])
                if count<=0:raise OSError('Zero/short journal write')
                offset+=count
            os.fsync(fd);os.lseek(fd,0,os.SEEK_SET);read=[]
            while True:
                chunk=os.read(fd,65536)
                if not chunk:break
                read.append(chunk)
            if b''.join(read)!=raw:raise OSError('Journal readback mismatch')
            info=os.fstat(fd);identity=(info.st_dev,info.st_ino)
        except BaseException as e:failure=e;self.state.failed(e);raise
        finally:
            try:os.close(fd)
            except BaseException as e:
                self.state.failed(e)
                if failure is None:raise
        self.guard.check();return identity
    def segment(self,raw):
        name=hashlib.sha256(raw).hexdigest()+'.json'
        try:os.mkdir('unit-learning-segments',0o700,dir_fd=self.parent)
        except FileExistsError:pass
        os.fsync(self.parent);self.guard.check();parent=self.guard.pin(self.folder/'unit-learning-segments')
        old,_=self.read_at(parent,name,missing=True)
        if old is not None:
            if old!=raw:raise ValueError('Existing immutable segment differs; preserve it')
            os.fsync(parent);return name[:-5]
        self.write_file(parent,name,raw);os.fsync(parent);return name[:-5]
    def replace(self,name):
        self.guard.check()
        os.replace(name,'unit-learning.json',src_dir_fd=self.parent,dst_dir_fd=self.parent)
    def publish(self,data,receipt):
        from learning_segments import encoded
        raw=encoded(data);old,previous=self.read_at(self.parent,'unit-learning.json',missing=True)
        name='unit-learning.json.'+uuid.uuid4().hex+'.tmp'
        self.state.candidate=name;new=self.write_file(self.parent,name,raw)
        self.state.receipt=receipt
        def observe():
            found,identity=self.read_at(self.parent,'unit-learning.json',missing=True)
            if identity==new and found==raw:return 'confirmed'
            if identity==previous and found==old:return 'not_submitted'
            return 'unknown'
        try:
            self.state.outcome='unknown';self.replace(name)
            self.state.outcome=observe()
            if self.state.outcome!='confirmed':raise OSError('Block publication not confirmed')
            os.fsync(self.parent);self.guard.check()
        except BaseException as e:
            self.state.failed(e)
            try:self.state.outcome=observe()
            except BaseException as observation:self.state.failed(observation)
            raise


def append_many(store,events,expected_revision,receipt):
    """Immutable segments first; one manifest publication is the sole commit point."""
    from learning_segments import encoded,LIMIT,MAX_SEGMENTS
    raw,_=store.read_at(store.parent,'unit-learning.json',missing=True)
    previous=json.loads(raw) if raw is not None else dict(schema='unit_learning_v2',revision=0,events=[])
    if previous['revision']!=expected_revision:raise ValueError('Journal revision conflict')
    segments=list(previous.get('segments',[]));tail=list(previous['events'])+events
    data=dict(schema='unit_learning_v5' if segments else 'unit_learning_v4',revision=events[-1]['revision'],events=tail)
    if segments:data['segments']=segments
    while len(encoded(data))>LIMIT:
        if len(segments)>=MAX_SEGMENTS:raise ValueError('Learning segment limit reached')
        chunk=[];size=0
        for e in tail:
            cost=len(encoded(e))+10
            if chunk and size+cost>600_000:break
            chunk.append(e);size+=cost
        checksum=store.segment(encoded(chunk));segments.append(dict(sha256=checksum,count=len(chunk)));tail=tail[len(chunk):]
        data=dict(schema='unit_learning_v5',revision=events[-1]['revision'],segments=segments,events=tail)
    store.publish(data,receipt)
