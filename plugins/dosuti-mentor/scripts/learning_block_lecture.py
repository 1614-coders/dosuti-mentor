"""Legacy lecture adapter for one LBS engine over pinned SQLite images."""
from contextlib import contextmanager
from copy import deepcopy
import json,os,uuid
import learning_block_events as be
from learning_block_store import PinnedJournal
TABLE='mentor_learning_blocks'
SCHEMA='legacy_lbs_v1'

def _decode(raw):
    from project_mentor import decode
    if not isinstance(raw,str) or len(raw.encode())>16_000_000:raise ValueError('Legacy metadata exceeds bound')
    value=decode(raw.encode())
    required = {'schema', 'journal', 'cursor', 'external_cursor_revision', 'progress_event_ids'}
    if not isinstance(value, dict) or set(value) - {'cursor_block_id'} != required or value['schema'] != SCHEMA:
        raise ValueError('Unknown legacy block metadata; preserve database')
    if value.get('cursor_block_id') is not None:
        from course import slug
        slug(value['cursor_block_id'])
    j=value['journal'];cursor=value['cursor']
    if not isinstance(j,dict) or set(j)!={'schema','revision','events'} or j['schema']!='unit_learning_v4' or type(j['revision']) is not int or j['revision']<0 or not isinstance(j['events'],list):raise ValueError('Invalid legacy LBS journal')
    if not isinstance(cursor,dict) or set(cursor)!={'revision','state'} or type(cursor['revision']) is not int or cursor['revision']<0:raise ValueError('Invalid transactional cursor')
    if type(value['external_cursor_revision']) is not int or value['external_cursor_revision']<0:raise ValueError('Invalid legacy cursor epoch')
    if not isinstance(value['progress_event_ids'],list) or any(type(i) is not int or i<1 for i in value['progress_event_ids']):raise ValueError('Invalid legacy progress receipt IDs')
    return value

def metadata(connection):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone():return None
    row=connection.execute(f'SELECT payload FROM {TABLE} WHERE id=1').fetchone()
    if row is None:raise ValueError('Activated legacy block metadata is missing; preserve database')
    return _decode(row[0])

def selection(value):
    from unit_learning import text
    from course import slug
    from lecture_context import number
    if not isinstance(value,dict) or set(value)!={'lesson','start','end','topic','goal','criteria'}:raise ValueError('Lecture selection requires lesson/start/end/topic/goal/criteria')
    slug(value['lesson']);slug(value['topic']);text(value['goal'],'block goal')
    if number(value['start'],'start')<0 or number(value['end'],'end')<=value['start']:raise ValueError('Invalid lecture interval')
    if not isinstance(value['criteria'],list) or not 1<=len(value['criteria'])<=50:raise ValueError('Explicit block criteria required')
    for c in value['criteria']:text(c,'criterion')
    return deepcopy(value)

def read_cursor(args):
    import course
    from legacy_image import has_lecture_intent, matches_pre_activation, unactivated_absence
    root = course.root(args)
    data = None
    try:
        with course.read_progress_database(args) as con:
            data = metadata(con) if con is not None else None
            intent = has_lecture_intent(root, args.profile)
            if data:
                if not intent:
                    raise ValueError('Activated SQLite without recovery evidence; preserve profile')
                return deepcopy(data['cursor'])
            if intent and not (unactivated_absence(root,args.profile,intent) if con is None
                               else matches_pre_activation(con,intent)):
                raise ValueError('Activation outcome unknown; do not use historical cursor')
    except ValueError:
        # Without activation evidence the old JSON has independent authority,
        # except when the SQLite snapshot itself proved activation.
        if not has_lecture_intent(root, args.profile) and data is None:
            return None
        raise
    return None



def save_cursor(args,value,expected,legacy):
    """Called under lesson/cursor locks; authority decision under profile lock."""
    from legacy_image import writer
    import course
    with writer(course.root(args),args.profile,'resume-'+uuid.uuid4().hex,dict(cursor=value),publish_on_exit=False) as tx:
        data=metadata(tx.connection)
        if data is None:
            return legacy(tx)
        if data['cursor']['revision']!=expected:raise ValueError('Checkpoint changed in another chat')
        data['cursor']=dict(revision=expected+1,state=value);data['external_cursor_revision']+=1
        data['cursor_block_id'] = None
        tx.connection.execute(f'UPDATE {TABLE} SET payload=? WHERE id=1',(json.dumps(data,ensure_ascii=False),))
        tx.publish()


class LegacyJournal(PinnedJournal):
    lecture=True
    def __init__(self,args,state,chosen,block_id):
        from learning_tools import learner
        super().__init__(args.course,learner(args),state)
        self.args=args;self.chosen=selection(chosen) if isinstance(chosen,dict) else None
        self.block_id=block_id;self.con=None;self.tx=None
    def __enter__(self):
        from safe_zip_import import Directories
        self.guard=Directories()
        try:
            self.root=self.guard.pin(self.course);fd=self.root
            for name in ('learners',self.folder.name):fd=self.guard.open(fd,name,create=self.chosen is not None)
            self.parent=fd
            if self.chosen:lesson=self.chosen['lesson']
            else:
                import course
                from unit_learning import replay_events
                with course.read_progress_database(self.args) as con:m=metadata(con) if con else None
                if m is None:raise ValueError('No activated legacy Learning Block authority')
                j=m['journal'];b=replay_events(j['schema'],j['revision'],j['events']).get('_blocks',{}).get(self.block_id)
                if b is None:raise ValueError('Unknown legacy block')
                self.chosen=selection(b['basis']['lecture']['selection']);lesson=self.chosen['lesson']
            self.lesson_fd=self.guard.pin(self.course/'lessons'/lesson);self.guard.check()
        except BaseException:
            self.__exit__(None,None,None);raise
        return self
    def __exit__(self,*args):
        while self.guard.fds:
            fd=self.guard.fds.pop()
            try:os.close(fd)
            except BaseException as e:self.state.failed(e)
    @contextmanager
    def transaction(self):
        import course
        from legacy_image import writer
        from learning_tools import read_json
        with writer(self.course,self.args.profile,'lecture-'+uuid.uuid4().hex,dict(operation='lecture'),state=self.state,publish_on_exit=False,confirm_read=True,expected_directories=(os.fstat(self.root),os.fstat(self.parent))) as tx:
            self.tx=tx;self.con=tx.connection
            course.initialize_progress(self.con);course.migrate_progress(self.con)
            data=metadata(self.con)
            self.data=data if data is not None else dict(schema=SCHEMA,journal=dict(schema='unit_learning_v4',revision=0,events=[]),cursor=read_json(self.folder/'cursor.json',dict(revision=0,state=None)),external_cursor_revision=0,progress_event_ids=[])
            try:yield self
            finally:self.con=None
    def verify_db(self):
        self.guard.check()
        if self.tx and not self.tx.published:self.tx.check_source()
    def journal(self):
        if self.tx and self.tx.published:
            from legacy_image import reader
            with reader(self.course,self.args.profile) as con:self.data=metadata(con)
        from unit_learning import replay_events
        j=self.data['journal'];return replay_events(j['schema'],j['revision'],j['events'])
    def commit(self):
        self.verify_db()
        self.tx.publish(self.state.receipt,activation=True,
                        publication_guard=getattr(self,'check_goal',None))

    def external_progress(self):
        excluded=set(self.data['progress_event_ids'])
        return be.digest([dict(x) for x in self.con.execute('SELECT * FROM events ORDER BY id') if x['id'] not in excluded])

    def context(self,p,connected,session,home,instance=None):
        import course,learning_tools,study_units,learning_intent,project_mentor
        config=self.chosen;lesson=self.course/'lessons'/config['lesson'];raw=course.read(lesson/'lesson.json')
        source,material=study_units.video_source(self.course,dict(kind='video',role='teacher',notes='Selected existing lecture block',lesson=config['lesson'],start=config['start'],end=config['end']),writing=True)
        context=material['context'];prefs=learning_tools.preferences(self.args);intent=learning_intent.view(self.args)
        provenance=dict(selection=config,source=source,evidence_sha256=be.digest(context),lesson_sha256=course.file_hash(lesson/'lesson.json'))
        c=dict(status='ready',binding=connected['binding'],course_identity=project_mentor.identity(self.root),current_lesson=dict(kind='lecture',unit='lecture-'+be.digest(config['lesson'])[:32],lesson_id=instance),unit_sha256=be.digest(provenance),preferences=prefs,lecture=provenance,material=context,
               revisions=dict(policy=p['revision'],settings_sha256=p['settings_sha256'],connection=connected['revision'],journal=self.data['journal']['revision'],intent=intent['revision'],preferences={k:v['revision'] for k,v in prefs['layers'].items()},external_progress=self.external_progress(),external_cursor=self.data['external_cursor_revision']))
        rows=[x for x in course.read_progress(self.args)['progress'] if x['lesson']==config['lesson']]
        rows=course.visible_progress(rows,{config['lesson']:raw})
        c['legacy_progress']=dict(count=len(rows),recent=rows[-5:],selected_topic=next((x for x in rows if x['topic']==config['topic']),None))
        c['checkpoint']=learning_tools.cursor(self.args)
        c['intent']=intent;return c

    def unit(self,c):
        return dict(id=c['current_lesson']['unit'],title=self.chosen['goal'],criteria=self.chosen['criteria'],content_sha256=c['unit_sha256'],stale=False)

    def context_event(self,b,j,c):
        return ('lesson_context',dict(id=b['lesson_id'],kind='continuation',topic=self.chosen['topic'],goal=self.chosen['goal'],plan=[self.chosen['goal']],basis=dict(intent_revision=c['intent']['revision'],goal_revision=c['intent']['goal_revision'],learning_goal=c['intent']['goal'],plan_revision=(c['intent']['plan'] or {}).get('accepted_revision'),unit_learning_revision=j['revision'],diagnostic_revision=c['intent']['learning_progress']['diagnostic']['revision'],criteria={str(i):'not_assessed' for i in range(1,len(self.chosen['criteria'])+1)})))

    def publish_events(self,events,expected,receipt):
        import course,learning_tools
        from legacy_image import retire_pre_activation
        self.tx.prepare_activation()
        if self.data['journal']['revision']!=expected:raise ValueError('Legacy journal revision conflict')
        self.data=deepcopy(self.data);self.data['journal']['events']+=events;self.data['journal']['revision']=events[-1]['revision']
        marker=events[-1]['value'];action=marker['action'];packet=marker.get('packet',{})
        if action in ('flush','pause','end','result'):
            cp=packet.get('checkpoint')
            if cp is not None:
                state=dict(lesson=self.chosen['lesson'],time=self.chosen['end'],topic=self.chosen['topic'],recap=cp['recap'],next_step=cp['next_step'],pending_question=(packet['final_task']['question'] if action=='flush' else cp['pending_question'] or ''),misconceptions=[],source_sha256=marker['receipt']['scope_hash'],packet_hashes=[])
                raw=course.read(self.course/'lessons'/self.chosen['lesson']/'lesson.json');state.update(source_sha256=raw['video']['sha256'],packet_hashes=learning_tools.evidence_signature(self.course/'lessons'/self.chosen['lesson'],raw),updated=course.now())
                self.data['cursor']=dict(revision=self.data['cursor']['revision']+1,state=state)
                self.data['cursor_block_id'] = marker['block_id']
            elif (action == 'result' and self.data['cursor']['state'] is not None
                  and self.data.get('cursor_block_id') == marker['block_id']):
                self.data['cursor']=deepcopy(self.data['cursor']);self.data['cursor']['revision']+=1;self.data['cursor']['state'].update(pending_question='',next_step='Review the actual practice result',updated=course.now())
        if action=='result':
            stage='practice_checked' if packet['stage']=='solved_independently' else 'needs_review';details=json.dumps(dict(block_id=marker['block_id'],commit_id=marker['commit_id'],answer=packet['answer'],assessment=packet['stage'],details=packet['details']),ensure_ascii=False);now=course.now();key=(self.chosen['lesson'],self.chosen['topic'])
            old=self.con.execute('SELECT stage,homework_revision FROM progress WHERE lesson=? AND topic=?',key).fetchone()
            if old is None or old['homework_revision'] is None and old['stage']!='homework_passed':
                self.con.execute('INSERT INTO progress(lesson,topic,stage,details,updated,homework_revision) VALUES (?,?,?,?,?,NULL) ON CONFLICT(lesson,topic) DO UPDATE SET stage=excluded.stage,details=excluded.details,updated=excluded.updated',(*key,stage,details,now))
            cur=self.con.execute('INSERT INTO events(lesson,topic,stage,details,created,homework_revision) VALUES (?,?,?,?,?,NULL)',(*key,stage,details,now));self.data['progress_event_ids'].append(cur.lastrowid)
        self.con.execute(f'CREATE TABLE IF NOT EXISTS {TABLE} (id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL)')
        payload=json.dumps(self.data,ensure_ascii=False,allow_nan=False)
        if len(payload.encode())>16_000_000:raise ValueError('Legacy block journal size limit; preserve database')
        self.con.execute(f'INSERT INTO {TABLE}(id,payload) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',(payload,))
        # Once activated, no later image may claim the pre-activation lineage.
        retire_pre_activation(self.tx)
        self.state.receipt=receipt;self.commit()

def summaries(args):
    """Only selected course/profile metadata; never material text or an inventory scan."""
    import course
    from unit_learning import replay_events
    with course.read_progress_database(args) as con:
        m=metadata(con) if con is not None else None
    if m is None:return []
    j=m['journal'];states=replay_events(j['schema'],j['revision'],j['events']).get('_blocks',{})
    return [dict(block_id=key,backend='lecture',status=b['status'],owner_session=b['basis']['session'],revision=b['revision'],lesson=b['basis']['lecture']['selection']['lesson'],start=b['basis']['lecture']['selection']['start'],end=b['basis']['lecture']['selection']['end'],requires_material_revalidation=True,recovery='chat_history_only') for key,b in states.items() if b['status'] in ('open','practice_pending','paused')]
