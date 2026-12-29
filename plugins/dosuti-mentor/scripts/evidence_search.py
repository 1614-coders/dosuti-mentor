"""Local FTS5 projection. Search is not a lecture coverage or readiness check."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import unicodedata

from evidence_layer import Conflict, encoded, sha
from evidence_store import _open_private, open_catalog

APP = 0x46545331
INDEX_FORMAT = 'fts-v2-nfc-' + unicodedata.unidata_version
DDL = """CREATE VIRTUAL TABLE docs USING fts5(body, aliases, rid UNINDEXED,
 fingerprint UNINDEXED, tokenize="unicode61 remove_diacritics 0 tokenchars '_'")"""
STATE = 'CREATE TABLE state(namespace TEXT, token TEXT, digest TEXT)'
WORD = re.compile(r'[^\W_]+(?:_[^\W_]+)*')
CAMEL = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')



def wire(value):
    return encoded(value) + b'\n'


def folded_forms(canonical):
    expanded = canonical.casefold()
    composed = unicodedata.normalize('NFC', expanded)
    # ё -> е is a one-to-one substitution, so offsets still refer to composed.
    return expanded, composed, composed.replace('ё','е')


def fold(text):
    return folded_forms(unicodedata.normalize('NFC', text))[2]


def tokens(text):
    # Split after composition on both sides, including case-fold expansions.
    return (match[0] for match in WORD.finditer(fold(text)))


def alias_parts(canonical):
    """Yield the same identifier pieces for indexing and locating a hit."""
    for match in WORD.finditer(canonical):
        name = match[0]
        if len(name) > 1024:
            continue
        parts = CAMEL.split(name)
        if len(parts) == 1 and '_' not in name:
            continue
        offset = match.start()
        for part in parts:
            for piece in re.finditer('[^_]+', part):
                yield piece[0], offset + piece.start()
            offset += len(part)


def aliases(body):
    for part, _ in alias_parts(unicodedata.normalize('NFC', body)):
        yield from tokens(part)


def expression(query):
    if not isinstance(query,str) or len(query)>512:
        raise ValueError('Search requires at most 512 characters')
    terms = list(dict.fromkeys(tokens(query)))
    if not 1 <= len(terms) <= 16:
        raise ValueError('Require 1–16 literal search terms')
    return ' AND '.join('"'+term+'"' for term in terms)


def strings(value):
    if isinstance(value,str):
        yield value
    elif isinstance(value,list):
        for item in value:
            yield from strings(item)
    elif isinstance(value,dict):
        for key,item in value.items():
            if key not in ('id','frame_ids','speech_ids','sha256','source_sha256',
                           'code_sha256','content_object','version','frames'):
                yield from strings(item)


def terms(c, start, end):
    result = {}
    for sid,header in c._db.execute("SELECT id,header FROM sources WHERE kind='registry'"):
        data = json.loads(c._body(header))
        for key,note in data.get('term_notes',{}).items():
            if note['start'] < end and note['end'] > start:
                rid = sha(encoded(['term',c.scope,key,note]))
                result[rid] = (sid,key,note)
    return result


def entries(c, notes):
    for rid,raw in c._db.execute("""SELECT id,raw FROM records
            WHERE kind IN ('speech','ocr','review','uncertainty','code_stage')
            OR (kind='code_snapshot' AND collection='files') ORDER BY seq"""):
        yield rid,raw
    for rid in notes:
        yield rid,rid


def text_for(c, notes, rid, raw):
    if rid in notes:
        note = notes[rid][2]
        return '\n'.join(note.get(k,'') for k in ('term','asr_text','notes'))
    value = json.loads(c._body(raw))
    if 'content_object' in value and 'file' in value:
        kind = c._db.execute('SELECT kind FROM records WHERE id=?',(rid,)).fetchone()[0]
        if kind == 'code_snapshot':
            return value['file']+'\n'+c._body(value['content_object']).decode('utf-8-sig')
    return '\n'.join(strings(value))


def insert(db, rid, fingerprint, body):
    db.execute('INSERT INTO docs VALUES(?,?,?,?)',
               (' '.join(tokens(body)),' '.join(aliases(body)),rid,fingerprint))


def checksum(db, namespace, token):
    # Cover FTS5's postings, stored text, config, sizes and mapping, not just hits.
    h = hashlib.sha256(encoded([namespace,token]))
    for table,order in [('docs_data','id'),('docs_idx','segid,term'),
                        ('docs_content','id'),('docs_docsize','id'),('docs_config','k')]:
        h.update(encoded(table))
        # Frame the two high-cardinality tables in SQLite, one JSON array
        # per row. Include storage class for hex() to distinguish text/blobs.
        if table in ('docs_content','docs_docsize'):
            fields = 'id,c0,c1,c2,c3' if table=='docs_content' else 'id,typeof(sz),hex(sz)'
            for (raw,) in db.execute(f'SELECT CAST(json_array({fields}) AS BLOB) FROM {table} ORDER BY id'):
                h.update(raw)
            continue
        for row in db.execute(f'SELECT * FROM {table} ORDER BY {order}'):
            h.update(encoded([{'blob':sha(v)} if isinstance(v,bytes) else v for v in row]))
    return h.hexdigest()


def sync(db, c, notes, namespace, token, rebuild):
    if not db.execute('PRAGMA user_version').fetchone()[0]:
        db.execute(STATE)
        db.execute(DDL)
        db.execute(f'PRAGMA application_id={APP}')
        db.execute('PRAGMA user_version=1')
    else:
        schema = dict(db.execute("SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL"))
        if not rebuild and db.execute('PRAGMA integrity_check(1)').fetchone() != ('ok',):
            raise Conflict('Physical search storage damage')
        if (schema.get('state') != STATE or schema.get('docs') != DDL or
                set(schema) != {'state','docs','docs_content','docs_data','docs_config',
                                'docs_docsize','docs_idx'}):
            raise Conflict('Unknown search schema')
        state = db.execute('SELECT * FROM state LIMIT 2').fetchall()
        if len(state)!=1 or state[0][0]!=namespace:
            raise Conflict('Wrong search namespace')
        _,old,digest = state[0]
        if rebuild:
            db.execute('DROP TABLE docs')
            db.execute(DDL)
        else:
            if checksum(db,namespace,old)!=digest:
                raise Conflict('Damaged search index; use --rebuild')
            if old == token:
                return
    previous = {rid:(rowid,fp) for rowid,rid,fp in db.execute('SELECT rowid,rid,fingerprint FROM docs')}
    for rid,fp in entries(c,notes):
        prior = previous.pop(rid,None)
        if prior and prior[1]==fp:
            continue
        if prior:
            db.execute('DELETE FROM docs WHERE rowid=?',(prior[0],))
        insert(db,rid,fp,text_for(c,notes,rid,fp))
    db.executemany('DELETE FROM docs WHERE rowid=?',((v[0],) for v in previous.values()))
    # FTS5 flushes pending postings at xSavepoint before sealing shadow tables.
    db.execute("SAVEPOINT postings")
    db.execute("RELEASE postings")
    db.execute("INSERT INTO docs(docs) VALUES('integrity-check')")
    db.execute('DELETE FROM state')
    db.execute('INSERT INTO state VALUES(?,?,?)',(namespace,token,checksum(db,namespace,token)))


def original_span(source, canonical, start, end):
    """Trace NFC back through composition, including reordered marks and Jamo."""
    if source == canonical:
        return start, end
    # Canonical ordering never swaps two identical decomposed characters.
    # Locate their occurrence ranks without allocating a map for the whole file.
    needed = Counter(unicodedata.normalize('NFD', canonical[start:end]))
    skip = Counter(ch for ch in unicodedata.normalize('NFD', canonical[:start]) if ch in needed)
    first = None
    for pos, char in enumerate(source):
        for unit in unicodedata.normalize('NFD', char):
            if unit not in needed:
                continue
            if skip[unit]:
                skip[unit] -= 1
                continue
            if first is None:
                first = pos
            needed[unit] -= 1
            if not needed[unit]:
                del needed[unit]
            if not needed:
                return first, pos + 1
    raise Conflict('Unmappable normalized evidence span')


def locate(canonical, wanted):
    """Return coordinates in NFC text for a token in the indexed body."""
    expanded, composed, folded = folded_forms(canonical)
    for match in WORD.finditer(folded):
        if match[0] not in wanted:
            continue
        start, end = original_span(expanded, composed, *match.span())
        if len(expanded) == len(canonical):
            return start, end
        offset = 0
        for pos, char in enumerate(canonical):
            stop = offset + len(char.casefold())
            if offset <= start < stop:
                first = pos
            if stop >= end:
                return first, pos + 1
            offset = stop
    return None


def excerpt(body, query):
    wanted = set(tokens(query))
    canonical = unicodedata.normalize('NFC', body)
    span = locate(canonical, wanted)
    if span is None:
        for part, offset in alias_parts(canonical):
            local = locate(part, wanted)
            if local is not None:
                span = offset + local[0], offset + local[1]
                break
    if span is None:
        raise Conflict('No source token for search hit')
    start, end = original_span(body, canonical, *span)
    if end - start > 240:
        raise ValueError('Matched token exceeds excerpt limit')
    # text_for joins separate fields with LF. Do not quote adjacent metadata.
    left = max(body.rfind('\n', 0, start) + 1, start - 64, end - 240)
    return body[left:left+240].partition('\n')[0]


def describe(c, notes, token, rid, fp):
    if rid in notes:
        sid,key,note = notes[rid]
        return dict(id=rid,source=sid,kind='term',key=key,start=note['start'],end=note['end'],
                    status='interpretation_requires_review',related=[])
    row = c._db.execute('SELECT source,kind,t0,t1,raw FROM records WHERE id=?',(rid,)).fetchone()
    if not row or row[4]!=fp:
        raise Conflict('Search hit no longer matches Evidence')
    sid,kind,start,end,_ = row
    links = c.relations(token,rid,limit=3)
    related = []
    for edge in links['edges']:
        peer = edge['dst'] if edge['src']==rid else edge['src']
        k,a,b = c._db.execute('SELECT kind,t0,t1 FROM records WHERE id=?',(peer,)).fetchone()
        related.append(dict(id=peer,kind=k,start=a,end=b,relation=edge['kind'],
                            direction='out' if edge['src']==rid else 'in',confidence=edge['confidence']))
    return dict(id=rid,source=sid,kind=kind,start=start,end=end,related=related,
                more_links=bool(links['next_after']))


def search(c, query, *, root, start=0, end=1e30, token=None, limit=8, budget=4096, rebuild=False):
    match = expression(query)
    if not 1<=limit<=50 or not 256<=budget<=262144 or not 0<=start<end:
        raise ValueError('Invalid limits')
    if token is None:
        token = c.seal()
    c._check(token)
    namespace = sha(encoded([INDEX_FORMAT,getattr(c,'namespace',c.scope),c.scope,float(start),float(end)]))
    notes = terms(c,start,end)
    result = dict(token=token,hits=[],more=False)
    with closing(_open_private(root,namespace,application=APP)) as db:
        db.execute('BEGIN IMMEDIATE')
        sync(db,c,notes,namespace,token,rebuild)
        rows = db.execute("""SELECT rid,fingerprint
            FROM docs WHERE docs MATCH ? ORDER BY bm25(docs,1.0,0.4),rid LIMIT ?""",(match,limit+1))
        for rid,fp in rows:
            if len(result['hits'])==limit:
                result['more']=True
                break
            hit = describe(c,notes,token,rid,fp)
            hit['excerpt'] = excerpt(text_for(c,notes,rid,fp),query)
            trial = dict(result,hits=result['hits']+[hit])
            if len(wire(trial))>budget:
                if not result['hits']:
                    raise ValueError('Budget too small for one search hit')
                result['more']=True
                break
            result=trial
        rows.close()
        db.commit()
    return result


def detail(c, token, identity, start, end, budget):
    c._check(token)
    if not 256 <= budget <= 262144:
        raise ValueError('Invalid detail budget')
    notes = terms(c,start,end)
    if identity in notes:
        sid,key,note = notes[identity]
        value = dict(token=token,kind='term',id=identity,source=sid,key=key,
                     status='interpretation_requires_review',raw=note)
    else:
        value = dict(c.resolve(token,identity,budget=budget),token=token)
    if len(wire(value)) > budget:
        raise ValueError('Detail exceeds byte budget')
    return value


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--course',required=True,type=Path)
    parser.add_argument('--lesson',required=True)
    parser.add_argument('--start',type=float,required=True)
    parser.add_argument('--end',type=float,required=True)
    parser.add_argument('--ocr-key',action='append',default=[])
    operation=parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--query')
    operation.add_argument('--detail')
    parser.add_argument('--token')
    parser.add_argument('--budget',type=int,default=4096)
    parser.add_argument('--limit',type=int,default=8)
    parser.add_argument('--rebuild',action='store_true')
    a=parser.parse_args()
    try:
        root=Path.home()/'.dosuti-search-v1'
        course=a.course.expanduser().absolute()
        if root.is_relative_to(course) or course.is_relative_to(root):
            raise Conflict('Separate course and search cache required')
        with open_catalog(course,a.lesson,start=a.start,end=a.end,ocr_keys=a.ocr_key) as c:
            if a.detail is not None:
                if not a.token or a.rebuild:
                    raise ValueError('Detail requires token and no rebuild')
                value=detail(c,a.token,a.detail,a.start,a.end,a.budget)
            else:
                value=search(c,a.query,root=root,start=a.start,end=a.end,token=a.token,
                             limit=a.limit,budget=a.budget,rebuild=a.rebuild)
        sys.stdout.buffer.write(wire(value))
        return 0
    except (ValueError,TypeError,KeyError,OSError,sqlite3.Error,MemoryError) as error:
        print(json.dumps(dict(error='search_failed',message=str(error)),ensure_ascii=False),file=sys.stderr)
        return 2


if __name__=='__main__':
    sys.exit(main())
