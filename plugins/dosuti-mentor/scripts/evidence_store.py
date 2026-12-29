"""Private, derived macOS evidence snapshots. No course writes or progress data."""
import fcntl
import hashlib
import json
import time
import os
from pathlib import Path
import sqlite3
import stat

from evidence_intake import Reads, asset, build
from evidence_layer import MAX_SOURCES, Catalog, Conflict, MAX_OBJECT, encoded, sha
from safe_zip_import import Directories, identity

# Only the membership and sequence change when an unchanged packet moves.
# Facts are keyed by stable occurrence ID. Sources and edges describe the
# current projection. No API can address a retired object through a new token.
DDL = (
    'CREATE TABLE state(namespace TEXT PRIMARY KEY, scope TEXT, token TEXT, bytes INTEGER, checksum TEXT)',
    'CREATE TABLE inputs(path TEXT PRIMARY KEY, digest TEXT)',
    'CREATE TABLE objects(sha TEXT PRIMARY KEY, body BLOB NOT NULL)',
    'CREATE TABLE sources(id TEXT PRIMARY KEY,key TEXT,version TEXT,kind TEXT,header TEXT REFERENCES objects,collections TEXT)',
    '''CREATE TABLE facts(id TEXT PRIMARY KEY,source TEXT,collection TEXT,ordinal INTEGER,
       kind TEXT,t0 REAL,t1 REAL,raw TEXT REFERENCES objects,image TEXT REFERENCES objects,
       preview TEXT, UNIQUE(source,collection,ordinal))''',
    'CREATE TABLE positions(seq INTEGER PRIMARY KEY, id TEXT UNIQUE REFERENCES facts)',
    'CREATE VIEW records AS SELECT p.seq,f.* FROM positions p JOIN facts f ON f.id=p.id',
    '''CREATE TRIGGER add_record INSTEAD OF INSERT ON records BEGIN
       INSERT INTO facts VALUES(NEW.id,NEW.source,NEW.collection,NEW.ordinal,NEW.kind,
           NEW.t0,NEW.t1,NEW.raw,NEW.image,NEW.preview);
       INSERT INTO positions(id) VALUES(NEW.id); END''',
    '''CREATE TABLE edges(id TEXT PRIMARY KEY,src TEXT REFERENCES facts,dst TEXT REFERENCES facts,
       kind TEXT,confidence TEXT,origin TEXT REFERENCES objects)''',
    'CREATE TABLE blocks(key TEXT PRIMARY KEY,source TEXT UNIQUE,descriptor BLOB,assets BLOB,links INTEGER)',
    'CREATE TABLE retained(sha TEXT PRIMARY KEY)',
)


def _open_private(root, namespace, *, application=None):
    # The cache is application-owned, never taken from a lesson manifest.
    root = Path(root).absolute()
    if '..' in root.parts:
        raise Conflict('Invalid cache path')
    guard = Directories()
    try:
        parent = guard.pin(root.parent)
        fd = guard.open(parent, root.name, create=True)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Conflict('Require private evidence cache')
        # PRAGMA journal_mode cannot upgrade two simultaneous first openers.
        # Hold only for connection setup. Closing the pinned fd releases flock.
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Conflict('Evidence store initialization busy')
                time.sleep(0.01)
        name = namespace + '.sqlite3'
        for suffix in ('', '-wal', '-shm', '-journal'):
            try:
                entry = os.stat(name + suffix, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
                    or entry.st_uid != os.getuid()):
                raise Conflict('Unsafe SQLite cache entry')
        guard.check()
        if application is None:
            return _connect(root / name)
        return _connect(root / name, application=application)
    finally:
        guard.close()


def _connect(path, *, application=0x45564431):
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    try:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_OBJECT + 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.set_authorizer(lambda action, a, b, schema, origin: sqlite3.SQLITE_DENY
                          if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
                          or (action == sqlite3.SQLITE_FUNCTION and (b or '').lower() == 'load_extension')
                          else sqlite3.SQLITE_OK)
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA cache_size=-4096')
        db.execute('PRAGMA mmap_size=0')
        db.execute('PRAGMA temp_store=FILE')
        db.execute('BEGIN')
        actual_id = db.execute('PRAGMA application_id').fetchone()[0]
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if (actual_id, version) == (0, 0):
            if db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
                raise Conflict('Foreign SQLite file')
        elif (actual_id, version) != (application, 1):
            raise Conflict('Unknown evidence store format')
        db.rollback()
        if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
            raise Conflict('SQLite WAL unavailable')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA fullfsync=ON')
        if (db.execute('PRAGMA synchronous').fetchone()[0] != 2
                or db.execute('PRAGMA fullfsync').fetchone()[0] != 1
                or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1):
            raise Conflict('SQLite durability unavailable')
        return db
    except BaseException:
        db.close()
        raise


class _Locals:
    """Resolve packet-local references only when notes actually contain links."""
    def __init__(self, db, sid):
        self.db, self.sid, self.mapping = db, sid, None

    def rows(self):
        for rid, col, n, body, t, image in self.db.execute(
                'SELECT id,collection,ordinal,body,t0,image FROM facts '
                'JOIN objects ON raw=sha WHERE source=? ORDER BY facts.rowid', (self.sid,)):
            raw = json.loads(body)
            local = raw.get('id', ('f' if col == 'frames' else 's') + f'{n+1:05d}')
            yield rid, col, local, raw, t, image

    def get(self, key):
        if self.mapping is None:
            self.mapping = {(col, local): rid for rid, col, local, *_ in self.rows()}
        return self.mapping.get(key)


class Snapshot(Catalog):
    def __init__(self, db, namespace, scope):
        self._db, self.namespace, self.scope = db, namespace, scope
        self._token = None
        self._bytes = self._count = self.reused = self.read_bytes = 0
        self.mode = 'cold'

    def _check_structure(self):
        db = self._db
        schema = [row[0] for row in db.execute(
            'SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL')]
        if sorted(schema) != sorted(DDL):
            raise Conflict('Unknown evidence schema or index')
        # Unlike quick_check, this checks agreement between tables and indexes.
        if db.execute('PRAGMA integrity_check(1)').fetchone() != ('ok',):
            raise Conflict('Physical evidence storage damage')

    def _checksum(self, token, size):
        # Frame each table and row unambiguously. Hash object bytes directly,
        # without expanding images into hex or collecting the catalogue in RAM.
        h = hashlib.sha256(encoded(['projection-v2', self.namespace, self.scope, token, size]))
        for table in ('inputs', 'sources', 'facts', 'positions', 'edges',
                      'blocks', 'retained', 'objects'):
            h.update(encoded(table))
            for row in self._db.execute(
                    f'SELECT rowid,* FROM {table} NOT INDEXED ORDER BY rowid'):
                if table == 'objects':
                    rowid, key, body = row
                    if not isinstance(body, bytes):
                        raise Conflict('Invalid evidence object type')
                    h.update(encoded([rowid, key, len(body)]))
                    h.update(body)
                elif table == 'blocks':
                    rowid, key, source, descriptor, assets, links = row
                    if not isinstance(descriptor, bytes) or not isinstance(assets, bytes):
                        raise Conflict('Invalid packet descriptor type')
                    h.update(encoded([rowid, key, source, sha(descriptor), sha(assets), links]))
                else:
                    h.update(encoded(row))
        return 'v2:' + h.hexdigest()

    def _state(self, *, repair=False):
        self._check_structure()
        rows = self._db.execute('SELECT * FROM state NOT INDEXED LIMIT 2').fetchall()
        if len(rows) != 1 or rows[0][:2] != (self.namespace, self.scope):
            raise Conflict('Unexpected evidence namespace')
        _, _, token, size, checksum = rows[0]
        if not repair and self._checksum(token, size) != checksum:
            raise Conflict('Evidence projection or manifest damaged or unsealed; use --rebuild')
        return token, size

    def current(self):
        db = self._db
        if not db.execute('PRAGMA user_version').fetchone()[0]:
            return False
        token, size = self._state()
        self.mode = 'incremental'
        with Reads() as reads:
            for path, digest in db.execute('SELECT * FROM inputs'):
                try:
                    actual = reads.read(path, retain=False)
                except FileNotFoundError:
                    reads.absent.append(path)
                    actual = None
                if actual != digest:
                    return False
        self.read_bytes = reads.read_bytes
        self._token, self._bytes = token, size
        self.mode = 'hit'
        db.execute('PRAGMA query_only=ON')
        return True

    def start(self, scope):
        if self.scope != scope:
            raise Conflict('Course changed before evidence ingestion')
        db = self._db
        if not db.execute('PRAGMA user_version').fetchone()[0]:
            for statement in DDL:
                db.execute(statement)
            db.execute('PRAGMA application_id=0x45564431')
            db.execute('PRAGMA user_version=1')
        for table in ('edges', 'positions', 'retained', 'inputs', 'state', 'sources'):
            db.execute('DELETE FROM ' + table)
        if self.mode == 'rebuild':
            for table in ('blocks', 'facts', 'objects'):
                db.execute('DELETE FROM ' + table)
        else:
            db.execute('DELETE FROM facts WHERE source NOT IN (SELECT source FROM blocks)')
        return self

    def _put(self, raw):
        # Track non-record objects (e.g. code BLOBs) for this generation.
        # publish() also checks the total after including shared packet bodies.
        key = super()._put(raw)
        self._db.execute('INSERT OR IGNORE INTO retained VALUES(?)', (key,))
        return key

    def invalidate(self, packet_key, version):
        # A new manifest may describe the same packet bytes. Revalidate all
        # assets before making this block eligible under the new key.
        sid = sha(encoded([self.scope, packet_key, version]))
        if self._db.execute('SELECT 1 FROM sources WHERE id=?', (sid,)).fetchone():
            raise Conflict('Duplicate packet in snapshot')
        self._db.execute('DELETE FROM blocks WHERE source=?', (sid,))
        self._db.execute('DELETE FROM facts WHERE source=?', (sid,))

    def remember(self, key, sid, packet, inventory):
        assets = {}
        links = False
        for col in ('speech', 'frames'):
            for row in packet[col]:
                if col == 'frames':
                    assets[row['file']] = inventory[row['file']]
                links |= bool(row.get('frame_ids') or row.get('speech_ids'))
        descriptor = self._db.execute('SELECT * FROM sources WHERE id=?', (sid,)).fetchone()
        self._db.execute('INSERT INTO blocks VALUES(?,?,?,?,?)',
                         (key, sid, encoded(descriptor), encoded(assets), links))

    def reuse(self, key, folder, reads, locals_by_source, links, frame_info, need_frames):
        db = self._db
        row = db.execute('SELECT source,descriptor,assets,links FROM blocks WHERE key=?', (key,)).fetchone()
        if not row:
            return None
        sid, descriptor, assets, has_links = row
        for name, digest in json.loads(assets).items():
            reads.read(asset(folder, name), expected=digest, retain=False)
        if db.execute('SELECT 1 FROM sources WHERE id=?', (sid,)).fetchone():
            raise Conflict('Duplicate packet in snapshot')
        if db.execute('SELECT count(*) FROM sources').fetchone()[0] >= MAX_SOURCES:
            raise Conflict('Too many evidence sources')
        db.execute('INSERT INTO sources VALUES(?,?,?,?,?,?)', json.loads(descriptor))
        self._count += db.execute('INSERT INTO positions(id) SELECT id FROM facts '
                                  "WHERE source=? ORDER BY collection='frames',ordinal", (sid,)).rowcount
        if self._count > 50000:
            raise Conflict('Too many evidence records')
        local = locals_by_source[sid] = _Locals(db, sid)
        if need_frames or has_links:
            for rid, col, name, raw, t, image in local.rows():
                if need_frames and image:
                    frame_info(folder, 'packet', rid, t, image, name)
                if raw.get('frame_ids') or raw.get('speech_ids'):
                    links.append((rid, raw, local, sid))
        self.reused += 1
        return sid

    def publish(self, reads):
        db = self._db
        db.execute('DELETE FROM blocks WHERE source NOT IN (SELECT id FROM sources)')
        db.execute('DELETE FROM facts WHERE id NOT IN (SELECT id FROM positions)')
        for field in ('raw', 'image'):
            db.execute(f'INSERT OR IGNORE INTO retained SELECT {field} FROM facts WHERE {field} IS NOT NULL')
        db.execute('INSERT OR IGNORE INTO retained SELECT header FROM sources')
        db.execute('DELETE FROM objects WHERE sha NOT IN (SELECT sha FROM retained)')
        self._bytes = db.execute('SELECT coalesce(sum(length(body)),0) FROM objects').fetchone()[0]
        if self._bytes > 64*1024*1024:
            raise Conflict('Evidence object budget exceeded')
        db.executemany('INSERT INTO inputs VALUES(?,?)',
                       ((path, info[1]) for path, info in reads.observed.items()))
        db.executemany('INSERT OR IGNORE INTO inputs VALUES(?,NULL)',
                       ((str(path),) for path in reads.absent))
        token = self._digest()
        db.execute('INSERT INTO state VALUES(?,?,?,?,?)',
                   (self.namespace, self.scope, token, self._bytes,
                    self._checksum(token, self._bytes)))
        db.commit()
        self.pin(token)

    def pin(self, token):
        db = self._db
        db.execute('BEGIN')
        if self._state()[0] != token:
            raise Conflict('Concurrent publication changed snapshot')
        self._token = token
        db.execute('PRAGMA query_only=ON')


def open_catalog(course, lesson, *, start, end, ocr_keys=(), cache=None, rebuild=False):
    """Own a read transaction until Catalog.close. Recheck after writer admission."""
    from course import slug
    root = Path(course).expanduser().absolute()
    with Reads() as reads:
        info, _ = reads.json(root / 'course.json')
        scope = slug(info['id']) + '/' + slug(lesson) + '/' + str(identity(os.fstat(reads.parents[str(root)])))
    from evidence_layer import time_value
    if time_value(start) is None or time_value(end) is None or end <= start:
        raise ValueError('Require a finite evidence window')
    keys = tuple(ocr_keys)
    bounds = [int(x) if int(x) == x else x for x in (start, end)]
    namespace = sha(encoded(['store-v1', scope, str(root), bounds, keys]))
    private = Path(cache).absolute() if cache is not None else Path.home()/'.dosuti-evidence-v1'
    if private.is_relative_to(root) or root.is_relative_to(private):
        raise Conflict('Evidence cache and course must be separate')
    db = _open_private(private, namespace)
    try:
        catalog = Snapshot(db, namespace, scope)
        if rebuild:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('PRAGMA user_version').fetchone()[0]:
                catalog._state(repair=True)
            catalog.mode = 'rebuild'
            return build(root, lesson, start=start, end=end, ocr_keys=keys, _store=catalog)
        db.execute('BEGIN')
        if catalog.current():
            return catalog
        db.rollback()
        db.execute('BEGIN IMMEDIATE')
        if catalog.current():
            db.rollback()
            catalog.pin(catalog.seal())
            return catalog
        return build(root, lesson, start=start, end=end, ocr_keys=keys, _store=catalog)
    except BaseException:
        db.close()
        raise
