"""One derived, snapshot-bound search corpus per lecture. Never starts workers."""
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache
from itertools import islice
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace

import evidence_search as es
from evidence_layer import Conflict, encoded, sha
from evidence_store import _open_private, open_catalog
import lecture_ranges as ranges
from lecture_snapshot import Fence
from russian_snowball import stem

APP = 0x4C465431
VERSION = 'lecture-1-' + es.INDEX_FORMAT
DDL = {
    'state': 'CREATE TABLE state(ns TEXT, generation TEXT, snapshot TEXT, digest TEXT)',
    'windows': 'CREATE TABLE windows(n INTEGER PRIMARY KEY, descriptor BLOB)',
    'items': 'CREATE TABLE items(key TEXT PRIMARY KEY, body TEXT)',
    'refs': '''CREATE TABLE refs(n INTEGER, rid TEXT, key TEXT, owner INTEGER,
              metadata BLOB, PRIMARY KEY(n,rid))''',
    'by_key': 'CREATE INDEX by_key ON refs(key,owner,n,rid)',
    'docs': es.DDL,
    'forms': """CREATE VIRTUAL TABLE forms USING fts5(words, tokenize="unicode61 remove_diacritics 0 tokenchars '_'")""",
}


def generation(db, ns, snapshot):
    h = hashlib.sha256(encoded([VERSION,ns,snapshot]))
    for n,descriptor in db.execute('SELECT * FROM windows ORDER BY n'):
        h.update(encoded([n,sha(descriptor)]))
    # Authenticate detail routing without scanning the FTS text on detail reads.
    for row in db.execute('SELECT n,rid,key,owner FROM refs NOT INDEXED ORDER BY n,rid'):
        h.update(encoded(row))
    return h.hexdigest()


def checksum(db, ns, token):
    h = hashlib.sha256(es.checksum(db,ns,token).encode())
    for name,order in [('items','rowid'),('refs','n,rid'),('forms_data','id'),
                       ('forms_idx','segid,term'),('forms_content','id'),
                       ('forms_docsize','id'),('forms_config','k')]:
        h.update(encoded(name))
        for row in db.execute(f'SELECT rowid,* FROM {name} ORDER BY {order}'
                              if name=='items' else f'SELECT * FROM {name} ORDER BY {order}'):
            h.update(encoded([{'blob':sha(v)} if isinstance(v,bytes) else v for v in row]))
    return h.hexdigest()


def check_schema(db):
    schema = dict(db.execute('SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL'))
    shadows = {t+'_'+s for t in ('docs','forms') for s in ('data','idx','config','content','docsize')}
    if set(schema)!=set(DDL)|shadows or any(schema[k]!=v for k,v in DDL.items()):
        raise Conflict('Unexpected lecture search schema')


def state(db, ns):
    check_schema(db)
    rows = db.execute('SELECT * FROM state LIMIT 2').fetchall()
    if len(rows)!=1 or rows[0][0]!=ns:
        raise Conflict('Wrong lecture search namespace')
    return rows[0]


def form(word):
    # Keep identifiers atomic. Short Russian function words stay exact.
    return stem(word) if re.fullmatch('[а-я]{4,128}',word) else word


def prepared_text(body):
    words = tuple(es.tokens(body))
    aliases = tuple(es.aliases(body))
    exact = ' '.join(words)
    alias_text = ' '.join(aliases)
    forms = ' '.join(form(w) for w in words)
    form_aliases = ' '.join(x for x in aliases if not re.fullmatch('[а-я]+',x))
    return exact,alias_text,forms+' '+form_aliases


def put(db, key, body, prepare=prepared_text):
    exact,aliases,forms = prepare(body) if len(body)<=4096 else prepared_text(body)
    rowid = db.execute('INSERT INTO items VALUES(?,?)',(key,body)).lastrowid
    db.execute('INSERT INTO docs(rowid,body,aliases,rid,fingerprint) VALUES(?,?,?,?,?)',
               (rowid,exact,aliases,key,sha(body.encode())))
    db.execute('INSERT INTO forms(rowid,words) VALUES(?,?)',(rowid,forms))


def describe_batch(c, notes, token, entries):
    """Resolve metadata in bounded batches without changing source ordering."""
    c._check(token)
    iterator=iter(entries)
    while batch:=list(islice(iterator,128)):
        identities=[rid for rid,fp in batch if rid not in notes]
        records={}
        links={rid:[] for rid in identities}
        if identities:
            marks=','.join('?' for _ in identities)
            records={row[0]:row[1:] for row in c._db.execute(
                'SELECT id,source,kind,t0,t1,raw FROM records WHERE id IN ('+marks+')',identities)}
            # Keep the first four edges in exactly the same order as relations.
            for edge in c._db.execute('SELECT * FROM edges WHERE src IN ('+marks+') OR dst IN ('+marks+') ORDER BY id',identities+identities):
                for rid in {edge[1],edge[2]} & links.keys():
                    if len(links[rid])<4:
                        links[rid].append(edge)
            peers={edge[2] if edge[1]==rid else edge[1] for rid,edges in links.items() for edge in edges[:3]}
            if peers:
                peer_marks=','.join('?' for _ in peers)
                related={row[0]:row[1:] for row in c._db.execute(
                    'SELECT id,kind,t0,t1 FROM records WHERE id IN ('+peer_marks+')',sorted(peers))}
        for rid,fp in batch:
            if rid in notes:
                yield es.describe(c,notes,token,rid,fp)
                continue
            row=records.get(rid)
            if not row or row[4]!=fp:
                raise Conflict('Search hit no longer matches Evidence')
            sid,kind,start,end,_=row
            evidence=[]
            for edge in links[rid][:3]:
                peer=edge[2] if edge[1]==rid else edge[1]
                k,a,b=related[peer]
                evidence.append(dict(id=peer,kind=k,start=a,end=b,relation=edge[3],
                                     direction='out' if edge[1]==rid else 'in',confidence=edge[4]))
            yield dict(id=rid,source=sid,kind=kind,start=start,end=end,related=evidence,
                       more_links=len(links[rid])>3)


class Index:
    def __init__(self,db,ns,rebuild,ocr):
        self.db,self.ns,self.ocr = db,ns,ocr
        self.n = self.inserted = self.reused = 0
        self.scope = self.token = None
        self.prepare_text = lru_cache(maxsize=512)(prepared_text)
        if db.execute('PRAGMA user_version').fetchone()[0]:
            _,old,snapshot,digest = state(db,ns)
            if rebuild:
                for table in ('docs','forms','refs','items','windows','state'):
                    db.execute('DROP TABLE '+table)
            else:
                if (generation(db,ns,snapshot)!=old or
                        db.execute('PRAGMA integrity_check(1)').fetchone()!=('ok',) or
                        checksum(db,ns,old)!=digest):
                    raise Conflict('Corrupt lecture index, rebuild required')
                return
        for sql in DDL.values():
            db.execute(sql)
        db.execute(f'PRAGMA application_id={APP}')
        db.execute('PRAGMA user_version=1')

    def keys(self,n):
        return sorted(set(self.ocr.get(n,())))

    def add(self,c,span,packet,*,ocr_only=False):
        if self.scope is None:
            self.scope = c.scope
        if c.scope!=self.scope or self.token is not None:
            raise Conflict('Invalid scope or closed generation')
        db,n,t = self.db,self.n,c.seal()
        self.n += 1
        descriptor = dict(scope=c.scope,token=t,core=[span.a,span.b],window=span.window,
                          packet=packet,ocr=self.keys(n))
        if ocr_only:
            descriptor['ocr_only'] = True
        desc = encoded(descriptor)
        if db.execute('SELECT descriptor FROM windows WHERE n=?',(n,)).fetchone()==(desc,):
            self.reused += 1
            return
        db.execute('DELETE FROM refs WHERE n=?',(n,))
        db.execute('INSERT OR REPLACE INTO windows VALUES(?,?)',(n,desc))
        notes = es.terms(c,span.a,span.b)
        video = c._db.execute("SELECT version FROM sources WHERE kind='video'").fetchone()
        counts = {}
        if ocr_only:
            entries = c._db.execute('''SELECT r.id,r.raw FROM records r JOIN sources s ON r.source=s.id
                WHERE s.kind IN ('ocr','ocr_review') ORDER BY r.seq''')
        else:
            entries = es.entries(c,notes)
        from itertools import tee
        entries,metadata_entries=tee(entries)
        for (rid,fp),meta in zip(entries,describe_batch(c,notes,t,metadata_entries)):
            key = rid
            if meta['kind']=='speech':
                raw = json.loads(c._body(fp))
                # Same lecture, exact time and speech. Do not lose repeated
                # occurrences inside a packet or merge merely similar wording.
                basis = sha(encoded([c.scope,video,meta['start'],meta['end'],raw['text']]))
                pair = (meta['source'],basis)
                ordinal = counts.get(pair,0)
                counts[pair] = ordinal+1
                key = sha(encoded(['speech',basis,ordinal]))
                body = raw['text']
            else:
                body = es.text_for(c,notes,rid,fp)
            prior = db.execute('SELECT body FROM items WHERE key=?',(key,)).fetchone()
            if prior is None:
                put(db,key,body,self.prepare_text)
                self.inserted += 1
            elif prior[0]!=body:
                raise Conflict('Logical identity collision')
            owner = meta['start'] is not None and span.owns(meta['start'])
            db.execute('INSERT INTO refs VALUES(?,?,?,?,?)',(n,rid,key,int(not owner),encoded(meta)))

    def seal(self,snapshot):
        if not snapshot or not self.n or set(self.ocr)-set(range(self.n)):
            raise Conflict('Missing coverage or invalid OCR window')
        db = self.db
        db.execute('DELETE FROM refs WHERE n>=?',(self.n,))
        db.execute('DELETE FROM windows WHERE n>=?',(self.n,))
        self.token = generation(db,self.ns,snapshot)
        if self.reused==self.n and db.execute('SELECT generation FROM state').fetchone()==(self.token,):
            return
        for (rowid,) in db.execute('SELECT rowid FROM items WHERE NOT EXISTS (SELECT 1 FROM refs WHERE refs.key=items.key)').fetchall():
            for table in ('docs','forms','items'):
                db.execute(f'DELETE FROM {table} WHERE rowid=?',(rowid,))
        db.execute('SAVEPOINT postings')
        db.execute('RELEASE postings')
        for table in ('docs','forms'):
            db.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
        db.execute('DELETE FROM state')
        db.execute('INSERT INTO state VALUES(?,?,?,?)',
                   (self.ns,self.token,snapshot,checksum(db,self.ns,self.token)))

    def query(self,q,limit=8,budget=4096):
        if not self.token or not 1<=limit<=50 or not 256<=budget<=262144:
            raise ValueError('Invalid generation or search limits')
        exact = es.expression(q)
        words = list(dict.fromkeys(es.tokens(q)))
        stems = {form(w) for w in words if re.fullmatch('[а-я]{4,128}',w)}
        expanded = ' AND '.join('"'+form(w)+'"' for w in words)
        result = dict(generation=self.token,hits=[],morphology=[],more=False)
        for group in ('hits','morphology'):
            if group=='hits':
                rows = self.db.execute('''SELECT rowid FROM docs WHERE docs MATCH ?
                    ORDER BY bm25(docs,1.0,0.4),
                    (SELECT rid FROM refs WHERE key=docs.rid ORDER BY owner,n,rid LIMIT 1) LIMIT ?''',(exact,limit+1))
            elif stems:
                rows = self.db.execute('''SELECT forms.rowid FROM forms JOIN items ON items.rowid=forms.rowid
                    WHERE forms MATCH ? AND forms.rowid NOT IN (SELECT rowid FROM docs WHERE docs MATCH ?)
                    ORDER BY bm25(forms),items.key LIMIT ?''',(expanded,exact,limit+1))
            else:
                continue
            for (rowid,) in rows:
                if len(result[group])==limit:
                    result['more']=True
                    break
                key,body = self.db.execute('SELECT key,body FROM items WHERE rowid=?',(rowid,)).fetchone()
                n,meta = self.db.execute('SELECT n,metadata FROM refs WHERE key=? ORDER BY owner,n,rid LIMIT 1',(key,)).fetchone()
                hit = json.loads(meta)
                hit.update(window=n,count=self.db.execute('SELECT count(*) FROM refs WHERE key=?',(key,)).fetchone()[0])
                term=q
                if group=='morphology':
                    term=next((v for v in es.tokens(body) if form(v) in stems and
                               any(w!=v and form(w)==form(v) for w in words)),None)
                    if not term:
                        raise Conflict('Unverified morphological match')
                    hit.update(basis='russian_snowball',matched=term)
                hit['excerpt']=es.excerpt(body,term)
                result[group].append(hit)
                if len(es.wire(result))>budget:
                    result[group].pop()
                    if not result['hits'] and not result['morphology']:
                        raise ValueError('Budget too small for one hit')
                    result['more']=True
                    return result
        return result


@contextmanager
def open_index(root, ns, rebuild=False, ocr=None):
    with closing(_open_private(root,sha(encoded([VERSION,ns])),application=APP)) as db:
        db.execute('BEGIN IMMEDIATE')
        index=Index(db,ns,rebuild,ocr or {})
        yield index
        if not index.token:
            raise Conflict('No sealed generation')
        db.commit()


def namespace(args,root):
    course = args.course.expanduser().absolute()
    if root.is_relative_to(course) or course.is_relative_to(root):
        raise Conflict('Separate lecture index and course required')
    return sha(encoded([str(course),args.lesson]))


def validate_request(args, *, detail=False):
    if not 256 <= args.budget <= 262144:
        raise ValueError('Invalid byte budget')
    if detail or args.generation is not None:
        ranges.digest(args.generation, 'Generation')
    if detail:
        ranges.digest(args.detail, 'Record ID')
        if args.rebuild or args.ocr or any(type(n) is not int or not 0 <= n <= sys.maxsize
                                           for n in (args.window, args.occurrence)):
            raise ValueError('Invalid detail selection')
        return
    if not 1 <= args.limit <= 50:
        raise ValueError('Invalid result limit')
    if ranges.parakeet_profile.enabled(args) and args.ocr:
        raise ValueError('Parakeet preparation binds OCR automatically')
    es.expression(args.query)
    args.query.encode("utf-8")
    for n, keys in args.ocr.items():
        if type(n) is not int or not 0 <= n <= sys.maxsize or len(set(keys)) != len(keys):
            raise ValueError('Invalid or duplicate OCR selection')
        for key in keys:
            ranges.digest(key, 'OCR key')


def search(args, *, root=None, cache=None):
    validate_request(args)
    root = root or Path.home()/'.dosuti-lecture-search'
    ns = namespace(args,root)
    directory, cache = ranges.range_inputs(args, cache=cache, search_root=root)
    with ExitStack() as publication, Fence() as fence:
        options = SimpleNamespace(**(vars(args) | dict(inspect=True, details=False)))

        def admit(count, complete):
            if not complete or any(n >= count for n in options.ocr):
                raise Conflict('Missing coverage or invalid OCR window')
            options.evidence_observer = publication.enter_context(
                open_index(root, ns, args.rebuild, options.ocr))

        options.admit_windows = admit
        result = ranges.prepare_ranges(options,directory,cache,fence)
        index = options.evidence_observer
        if not result['technical_complete'] or result.get('catalog_windows',result['ranges'])!=index.n:
            raise Conflict('Incomplete lecture; prepare missing ranges before global search')
        index.seal(result['snapshot'])
        if args.generation is not None and index.token!=args.generation:
            raise Conflict('Lecture generation changed')
        response = index.query(args.query,args.limit,args.budget)
        ranges.capacity(directory,root)
        fence.check()
    return response


def detail(args, *, root=None, cache=None):
    validate_request(args, detail=True)
    root = root or Path.home()/'.dosuti-lecture-search'
    ns = namespace(args,root)
    _, cache = ranges.path_inputs(args, cache, search_root=root, detail=True)
    if not (root/(sha(encoded([VERSION,ns]))+'.sqlite3')).is_file():
        raise Conflict('No published lecture index')
    with closing(_open_private(root,sha(encoded([VERSION,ns])),application=APP)) as db:
        db.execute('BEGIN')
        _,token,snapshot,_ = state(db,ns)
        if args.generation!=token or generation(db,ns,snapshot)!=token:
            raise Conflict('Stale or corrupt generation')
        row = db.execute('''SELECT n,rid FROM refs WHERE key=(SELECT key FROM refs WHERE n=? AND rid=?)
                            ORDER BY owner,n,rid LIMIT 1 OFFSET ?''',
                         (args.window,args.detail,args.occurrence)).fetchone()
        if not row:
            raise Conflict('Unknown occurrence in lecture')
        n,rid = row
        desc = json.loads(db.execute('SELECT descriptor FROM windows WHERE n=?',(n,)).fetchone()[0])
        a,b = desc['window']
        with open_catalog(args.course,args.lesson,start=a,end=b,ocr_keys=desc['ocr'],cache=cache) as c:
            value = es.detail(c,desc['token'],rid,*desc['core'],args.budget)
            value.update(generation=token,window=n,occurrence=args.occurrence)
            if len(es.wire(value))>args.budget:
                raise ValueError('Detail exceeds byte budget')
            return value


def main():
    args = ranges.parse_inputs(__doc__, search=True)
    try:
        ocr = {}
        for pair in args.ocr:
            n, key = pair.split(':', 1)
            if not re.fullmatch('[0-9]+', n):
                raise ValueError('Invalid OCR window')
            ocr.setdefault(int(n), []).append(key)
        args.ocr = ocr
        answer=detail(args) if args.detail is not None else search(args)
        sys.stdout.buffer.write(es.wire(answer))
        return 0
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,MemoryError,sqlite3.Error,OverflowError) as error:
        print(json.dumps(dict(error='lecture_search_failed',message=str(error)),ensure_ascii=False),file=sys.stderr)
        return 2


if __name__=='__main__':
    sys.exit(main())
