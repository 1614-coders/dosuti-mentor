"""Versioned, immutable evidence catalogue. No progress database or filesystem SQL."""
import base64,hashlib,json,math,sqlite3

KINDS={'frame','speech','ocr','code_snapshot','code_stage','review','uncertainty','source'}
MAX_OBJECT=8*1024*1024
MAX_SOURCES=128
class Conflict(ValueError):pass

def encoded(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def sha(raw):return hashlib.sha256(raw).hexdigest()
def bounded(value,budget):
    if len(encoded(value))>budget:raise ValueError('Evidence response exceeds budget; request fewer records or object chunks')
    return value

def time_value(value):
    if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or value<0):raise ValueError('Invalid evidence time')
    return value

class Catalog:
    def __init__(self,scope):
        if not isinstance(scope,str) or not 0<len(scope)<=1024:raise ValueError('Evidence scope required')
        self.scope=scope;self._token=None;self._bytes=0;self._count=0;self._db=sqlite3.connect(':memory:')
        try:
            self._db.execute('PRAGMA temp_store=MEMORY');self._db.execute('PRAGMA foreign_keys=ON')
            if self._db.execute('PRAGMA temp_store').fetchone()[0]!=2:raise ValueError('Memory temp store unavailable')
            self._db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_OBJECT+65536)
            self._db.executescript('''
CREATE TABLE objects(sha TEXT PRIMARY KEY,body BLOB NOT NULL);
CREATE TABLE sources(id TEXT PRIMARY KEY,key TEXT,version TEXT,kind TEXT,header TEXT REFERENCES objects(sha),collections TEXT);
CREATE TABLE records(seq INTEGER PRIMARY KEY,id TEXT UNIQUE,source TEXT REFERENCES sources(id),collection TEXT,ordinal INTEGER,kind TEXT,t0 REAL,t1 REAL,raw TEXT REFERENCES objects(sha),image TEXT REFERENCES objects(sha),preview TEXT,UNIQUE(source,collection,ordinal));
CREATE INDEX record_time ON records(kind,t0,t1,seq);
CREATE TABLE edges(id TEXT PRIMARY KEY,src TEXT REFERENCES records(id),dst TEXT REFERENCES records(id),kind TEXT,confidence TEXT,origin TEXT REFERENCES objects(sha));
''')
            self._db.set_authorizer(lambda action,a,b,db,origin: sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_ATTACH,sqlite3.SQLITE_DETACH) or (action==sqlite3.SQLITE_FUNCTION and (b or '').lower()=='load_extension') else sqlite3.SQLITE_OK)
        except BaseException:self._db.close();raise
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def close(self):self._db.close()
    def _mutable(self):
        if self._token is not None:raise Conflict('Evidence catalogue is sealed')
    def _put(self,raw):
        self._mutable()
        if not isinstance(raw,bytes) or len(raw)>MAX_OBJECT:raise ValueError('Evidence object exceeds bound')
        h=sha(raw);found=self._db.execute('SELECT body FROM objects WHERE sha=?',(h,)).fetchone()
        if found:
            if found[0]!=raw:raise Conflict('Object hash collision')
            return h
        if self._bytes+len(raw)>64*1024*1024:raise ValueError('Evidence catalogue memory budget exceeded')
        self._db.execute('INSERT INTO objects VALUES(?,?)',(h,raw));self._bytes+=len(raw);return h
    def put_object(self,raw):
        """Builder API for exact bytes (e.g. selected code files)."""
        return self._put(raw)
    def source_record_ids(self,source):
        """Builder-local links; sealed consumers use token-checked queries."""
        self._mutable()
        if not self._db.execute('SELECT 1 FROM sources WHERE id=?',(source,)).fetchone():raise ValueError('Unknown evidence source')
        return [row[0] for row in self._db.execute('SELECT id FROM records WHERE source=? ORDER BY seq',(source,))]
    def source(self,key,version,kind,header,collections):
        self._mutable()
        if not isinstance(key,str) or not 0<len(key)<=1024 or not isinstance(version,str) or len(version)!=64 or any(c not in '0123456789abcdef' for c in version):raise ValueError('Invalid evidence source/version')
        if not isinstance(header,dict) or not isinstance(collections,list) or len(set(collections))!=len(collections) or any(not isinstance(x,str) or x in header for x in collections):raise ValueError('Invalid source header/collections')
        identity=sha(encoded([self.scope,key,version]));args=(identity,key,version,kind,sha(encoded(header)),json.dumps(collections))
        found=self._db.execute('SELECT * FROM sources WHERE id=?',(identity,)).fetchone()
        if found:
            if tuple(found)!=args:raise Conflict('Source version reused with different content')
            return identity
        if self._db.execute('SELECT count(*) FROM sources').fetchone()[0]>=MAX_SOURCES:raise ValueError('Too many evidence sources')
        self._put(encoded(header));self._db.execute('INSERT INTO sources VALUES(?,?,?,?,?,?)',args);return identity
    def record(self,source,collection,ordinal,kind,raw,*,start=None,end=None,image=None):
        self._mutable();time_value(start);time_value(end)
        if end is not None and (start is None or end<=start):raise ValueError('Invalid evidence interval')
        if kind not in KINDS or not isinstance(raw,dict) or type(ordinal) is not int or ordinal<0:raise ValueError('Invalid evidence record')
        entry=self._db.execute('SELECT collections FROM sources WHERE id=?',(source,)).fetchone()
        if not entry or collection not in json.loads(entry[0]):raise ValueError('Unknown source collection')
        identity=sha(encoded([source,collection,ordinal]));body=encoded(raw)
        args=(identity,source,collection,ordinal,kind,start,end,sha(body),sha(image) if image is not None else None,str(raw.get('text',''))[:160])
        found=self._db.execute('SELECT id,source,collection,ordinal,kind,t0,t1,raw,image,preview FROM records WHERE id=?',(identity,)).fetchone()
        if found:
            if tuple(found)!=args:raise Conflict('Occurrence identity reused with different evidence')
            return identity
        if self._count>=50000:raise ValueError('Too many evidence records')
        self._put(body)
        if image is not None:self._put(image)
        self._db.execute('INSERT INTO records(id,source,collection,ordinal,kind,t0,t1,raw,image,preview) VALUES(?,?,?,?,?,?,?,?,?,?)',args)
        self._count+=1
        return identity
    def edge(self,src,dst,kind,confidence,origin):
        self._mutable()
        if confidence not in ('candidate','source_assertion','hash_match','assistant_annotation'):raise ValueError('Invalid edge confidence')
        if not isinstance(kind,str) or not 0<len(kind)<=100:raise ValueError('Invalid evidence relation')
        for item in (src,dst):
            if not self._db.execute('SELECT 1 FROM records WHERE id=?',(item,)).fetchone():raise ValueError('Unresolved evidence relation')
        raw=encoded(origin);identity=sha(encoded([src,dst,kind,confidence,sha(raw)]));self._put(raw)
        self._db.execute('INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?,?)',(identity,src,dst,kind,confidence,sha(raw)));return identity
    def _digest(self):
        h=hashlib.sha256(encoded(['evidence_v1',self.scope]))
        for table,order in (('sources','rowid'),('records','seq'),('edges','id')):
            for row in self._db.execute('SELECT * FROM '+table+' ORDER BY '+order):h.update(encoded(list(row)))
        return h.hexdigest()
    def seal(self):
        if self._token is None:
            self._token=self._digest();self._db.commit();self._db.execute('PRAGMA query_only=ON')
        return self._token
    def _check(self,token):
        if self._token is None or token!=self._token:raise Conflict('Evidence snapshot token changed or belongs to another scope')
    def query(self,token,*,kind=None,start=None,end=None,after=0,limit=50,budget=65536,known_objects=()):
        self._check(token);time_value(start);time_value(end)
        if type(after) is not int or after<0 or type(limit) is not int or not 1<=limit<=200 or not 512<=budget<=262144:raise ValueError('Invalid evidence page bounds')
        if kind is not None and kind not in KINDS:raise ValueError('Invalid evidence kind')
        if (start is None)!=(end is None) or start is not None and end<=start:raise ValueError('Invalid evidence query interval')
        sql='SELECT seq,id,source,collection,ordinal,kind,t0,t1,raw,image,preview FROM records WHERE seq>?';params=[after]
        if kind:sql+=' AND kind=?';params.append(kind)
        if start is not None:sql+=' AND (t0 IS NULL OR (t1 IS NULL AND t0>=? AND t0<?) OR (t1>? AND t0<?))';params.extend([start,end,start,end])
        sql+=' ORDER BY seq LIMIT ?';params.append(limit+1)
        rows=self._db.execute(sql,params).fetchall();result=dict(schema='evidence_projection_v1',token=token,records=[],images=[],next_after=None)
        seen=set(known_objects)
        for index,row in enumerate(rows[:limit]):
            seq,identity,source,col,ordinal,k,t0,t1,raw,image,preview=row
            item=dict(id=identity,source=source,collection=col,ordinal=ordinal,kind=k,start=t0,end=t1,raw_object=raw,image_object=image,preview=preview,sequence=seq,in_window=None if start is None or t0 is None else (t0>=start and t0<end if t1 is None else t1>start and t0<end))
            images=list(result['images'])
            if image and image not in seen:images.append(dict(object=image,size=self._db.execute('SELECT length(body) FROM objects WHERE sha=?',(image,)).fetchone()[0]))
            trial=dict(result,records=result['records']+[item],images=images,next_after=seq if index+1<len(rows) else None)
            if len(encoded(trial))>budget:
                if not result['records']:raise ValueError('Evidence page budget too small')
                result['next_after']=result['records'][-1]['sequence'];break
            item['sequence']=seq;result['records'].append(item);result['images']=images;seen.add(image)
        else:
            if len(rows)>limit:result['next_after']=result['records'][-1]['sequence']
        return bounded(result,budget)
    def _body(self,h):
        row=self._db.execute('SELECT body FROM objects WHERE sha=?',(h,)).fetchone()
        if not row:raise ValueError('Unknown evidence object')
        if sha(row[0])!=h:raise Conflict('Evidence object checksum mismatch')
        return row[0]
    def resolve(self,token,identity,budget=262144):
        self._check(token);row=self._db.execute('SELECT source,collection,ordinal,kind,raw,image FROM records WHERE id=?',(identity,)).fetchone()
        if not row:raise ValueError('Unknown evidence record')
        source,col,ordinal,kind,raw,image=row
        relations=self.relations(token,identity)
        return bounded(dict(id=identity,source=source,collection=col,ordinal=ordinal,kind=kind,raw=json.loads(self._body(raw)),image_object=image,edges=relations['edges'],edges_next_after=relations['next_after'],source_info=self.source_info(token,source)),budget)
    def relations(self,token,identity,*,after='',limit=50,budget=65536):
        self._check(token)
        if not isinstance(after,str) or type(limit) is not int or not 1<=limit<=200:raise ValueError('Invalid relation page')
        if not self._db.execute('SELECT 1 FROM records WHERE id=?',(identity,)).fetchone():raise ValueError('Unknown evidence record')
        rows=self._db.execute('SELECT * FROM edges WHERE (src=? OR dst=?) AND id>? ORDER BY id LIMIT ?',(identity,identity,after,limit+1)).fetchall()
        edges=[dict(id=x[0],src=x[1],dst=x[2],kind=x[3],confidence=x[4],origin_object=x[5]) for x in rows[:limit]]
        return bounded(dict(token=token,edges=edges,next_after=edges[-1]['id'] if len(rows)>limit else None),budget)
    def object_chunk(self,token,identity,offset=0,size=65536):
        self._check(token)
        if type(offset) is not int or type(size) is not int or offset<0 or not 1<=size<=65536:raise ValueError('Invalid object chunk bounds')
        raw=self._body(identity)
        if offset>len(raw):raise ValueError('Invalid object offset')
        end=min(len(raw),offset+size)
        return dict(object=identity,total=len(raw),offset=offset,next_offset=end if end<len(raw) else None,base64=base64.b64encode(raw[offset:end]).decode())
    def source_info(self,token,source):
        self._check(token);row=self._db.execute('SELECT key,version,kind,header,collections FROM sources WHERE id=?',(source,)).fetchone()
        if not row:raise ValueError('Unknown evidence source')
        return dict(id=source,key=row[0],version=row[1],kind=row[2],header_object=row[3],collections=json.loads(row[4]))
    def restore_source(self,token,source):
        self._check(token);row=self._db.execute('SELECT header,collections FROM sources WHERE id=?',(source,)).fetchone()
        if not row:raise ValueError('Unknown source')
        result=json.loads(self._body(row[0]))
        for col in json.loads(row[1]):result[col]=[json.loads(self._body(x[0])) for x in self._db.execute('SELECT raw FROM records WHERE source=? AND collection=? ORDER BY ordinal',(source,col))]
        return result
    def stats(self):
        return dict(sources=self._db.execute('SELECT count(*) FROM sources').fetchone()[0],records=self._db.execute('SELECT count(*) FROM records').fetchone()[0],objects=self._db.execute('SELECT count(*) FROM objects').fetchone()[0],object_bytes=self._bytes,image_objects=self._db.execute('SELECT count(DISTINCT image) FROM records WHERE image IS NOT NULL').fetchone()[0])
