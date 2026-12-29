"""Read-only, pinned legacy material intake. Never opens SQLite on a path."""
from copy import deepcopy
import hashlib,json,os,stat,sys,platform
from pathlib import Path,PurePosixPath
from evidence_layer import Catalog,encoded,sha,MAX_OBJECT,time_value
from safe_zip_import import Directories,identity

from lecture_snapshot import active


def file_stamp(info):
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)

class Reads:
    def __init__(self, *, watch_absence=True):
        self.guard=Directories();self.parents={};self.observed={};self.absent=[];self.read_bytes=0
        self.watch_absence=watch_absence
    def __enter__(self):
        if sys.platform!='darwin' or platform.machine()!='arm64':raise ValueError('Evidence intake requires macOS')
        return self
    def __exit__(self,*args):
        try:
            if args[0] is None:
                for name,(token,checksum,retain) in list(self.observed.items()):
                    self.read(name,expected=checksum,retain=retain,again=True)
                for path in self.absent:
                    try:self.read(path,retain=False)
                    except FileNotFoundError:pass
                    else:raise ValueError('Previously absent evidence appeared during read')
                self.guard.check()
        finally:self.guard.close()
    def read(self,path,expected=None,retain=True,again=False):
        path=Path(path).expanduser().absolute()
        if '..' in path.parts:raise ValueError('Evidence path may not contain parent traversal')
        name=str(path);parent=str(path.parent)
        if parent not in self.parents:self.parents[parent]=self.guard.pin(path.parent)
        directory=self.parents[parent];self.guard.check()
        fence = active.get()
        if fence is not None:
            for ancestor in self.guard.fds:
                fence.watch(ancestor, directory=True)
            self.guard.check()
        try:
            fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        except FileNotFoundError:
            if fence is not None:
                if self.watch_absence == 'selected':
                    fence.expect_absent(directory, path.name)
                elif self.watch_absence:
                    fence.watch(directory, directory=True, missing=True)
                    fence.check_absent(directory, path.name)
            raise
        try:
            if fence is not None:
                pinned = fence.bind(name, fd)
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1:raise ValueError('Evidence must be an ordinary single-link file')
            if retain and before.st_size>MAX_OBJECT:raise ValueError('Evidence input exceeds object bound')
            if fence is not None and not retain and fence.video and fence.video[:2] == (name, pinned):
                fence.check_events()
                checksum = fence.video[2]
                if expected is not None and expected != checksum:
                    raise ValueError('Evidence SHA256 changed')
                if identity(os.stat(path.name,dir_fd=directory,follow_symlinks=False)) != identity(before):
                    raise ValueError('Lecture snapshot video replaced')
                self.observed[name] = ((before.st_dev,before.st_ino,before.st_size,
                                        before.st_mtime_ns,before.st_ctime_ns),checksum,False)
                return checksum
            if fence is not None and not retain:
                prior=fence.verified_hashes.get((name,pinned))
                if prior is not None and prior[0]==file_stamp(before):
                    fence.check_events()
                    if identity(os.stat(path.name,dir_fd=directory,follow_symlinks=False))!=identity(before):
                        raise ValueError('Lecture snapshot entry replaced')
                    checksum=prior[1]
                    if expected is not None and checksum!=expected:
                        raise ValueError('Evidence SHA256 changed')
                    self.observed[name]=(file_stamp(before),checksum,False)
                    return checksum
            h=hashlib.sha256();parts=[];count=0
            while True:
                b=os.read(fd,65536)
                if not b:break
                h.update(b);count+=len(b);self.read_bytes+=len(b)
                if retain:
                    if count>MAX_OBJECT:raise ValueError('Evidence input exceeds object bound')
                    parts.append(b)
            after=os.fstat(fd);entry=os.stat(path.name,dir_fd=directory,follow_symlinks=False)
            if file_stamp(before)!=file_stamp(after) or identity(entry)!=identity(after):raise ValueError('Evidence changed during read')
            checksum=h.hexdigest()
            if expected is not None and checksum!=expected:raise ValueError('Evidence SHA256 changed')
            if name in self.observed and self.observed[name][:2]!=(file_stamp(before),checksum):raise ValueError('Evidence snapshot changed')
            if fence is not None:
                fence.check_events()
                fence.verified_hashes[(name,pinned)]=(file_stamp(before),checksum)
            self.observed[name]=(file_stamp(before),checksum,retain)
            self.guard.check();return b''.join(parts) if retain else checksum
        finally:os.close(fd)
    def json(self,path,expected=None):
        raw=self.read(path,expected);value=json.loads(raw)
        if not isinstance(value,dict):raise ValueError('Evidence document must be an object')
        return value,sha(raw)

def read_ocr_review(reads,directory,key):
    from source_integrity import digest
    path = directory/'evidence'/'ocr'/(digest(key)+'.review.json')
    try:
        return reads.json(path)
    except FileNotFoundError:
        reads.absent.append(path)
        return None,None


def asset(folder,name):
    if not isinstance(name,str) or not name or Path(name).is_absolute() or '..' in PurePosixPath(name).parts or '\\' in name:raise ValueError('Unsafe evidence asset path')
    return Path(folder)/name

def paths(data,root):
    from storage_paths import path_fields
    result=deepcopy(data);anchors=result.get('storage_paths')
    if anchors is None:return result
    if not isinstance(anchors,dict) or anchors.get('version')!=1 or not isinstance(anchors.get('anchors'),list):raise ValueError('Invalid lesson anchors')
    allowed=set(path_fields(result));seen=set()
    for item in anchors['anchors']:
        keys=tuple(item['keys'])
        if keys not in allowed or keys in seen:raise ValueError('Invalid/duplicate lesson path anchor')
        seen.add(keys);value=str(asset(root,item['relative']));target=result
        for key in keys[:-1]:target=target[key]
        target[keys[-1]]=value
    return result

def build(course,lesson,*,start,end,ocr_keys=(),_store=None):
    """Return a sealed snapshot. Callers own/close the returned in-memory Catalog."""
    from course import slug
    from source_integrity import source_matches,digest
    from lecture_context import interval
    root=Path(course).expanduser().absolute();directory=root/'lessons'/slug(lesson)
    time_value(start);time_value(end)
    if start is None or end is None or end<=start:raise ValueError('Require a finite evidence window')
    catalog=None
    try:
        with Reads() as reads:
            course_data,_=reads.json(root/'course.json');raw_registry,registry_version=reads.json(directory/'lesson.json')
            if raw_registry.get('id')!=lesson:raise ValueError('Lesson identity differs from selection')
            data=paths(raw_registry,root);video_hash=digest(data['video']['sha256'])
            slug(course_data['id'])
            root_identity=identity(os.fstat(reads.parents[str(root)]))
            scope=(str(course_data['id'])+'/'+lesson+'/'+str(root_identity))
            catalog=Catalog(scope) if _store is None else _store.start(scope)
            registry=catalog.source('lesson.json',registry_version,'registry',raw_registry,[])
            original='pinned_hash_only_original_unavailable'
            video=data['video'].get('path')
            from storage_paths import source_kind
            if not video and source_kind(data['video']['source'])=='local':video=data['video']['source']
            if video:
                try:reads.read(video,expected=video_hash,retain=False);original='original_bytes_rechecked'
                except FileNotFoundError:reads.absent.append(video)
            vs=catalog.source('video',video_hash,'video',dict(registration=data['video'],integrity=original),[])
            frames=[];local_links=[];source_locals={}
            need_frames=bool(ocr_keys or any(s.get('frames') for s in data.get('code_stages',{}).values()))
            def frame_info(folder,kind,rid,t0,image_hash,local_id):
                try:relative=Path(folder).relative_to(directory).as_posix()
                except ValueError:relative=str(folder)
                prefix=('v' if kind=='screen' else 'p')+sha(relative.encode())[:16]
                frames.append(dict(id=rid,time=t0,sha=image_hash,local=local_id,folder=folder,legacy_id=prefix+':'+local_id))
            def document(key,version,kind,value,collections,folder=None,inventory=None,reference_local=None):
                sid=catalog.source(key,version,kind,{k:v for k,v in value.items() if k not in collections},list(collections))
                local={}
                previous_name=previous_image=None
                for col,k in collections.items():
                    entries=value[col]
                    if not isinstance(entries,list):raise ValueError('Evidence collection must be an array')
                    for n,raw in enumerate(entries):
                        if not isinstance(raw,dict):raise ValueError('Evidence record must be an object')
                        image=None;t0=t1=None
                        if k=='frame':
                            t0=raw.get('approx_seconds');time_value(t0)
                            if t0 is None:raise ValueError('Frame time required')
                            digest((inventory or {}).get(raw.get('file')))
                            if _store is not None and previous_name==raw['file']:
                                image=previous_image
                            else:
                                image=reads.read(asset(folder,raw['file']),expected=inventory[raw['file']])
                                previous_name,previous_image=raw['file'],image
                            if raw.get('sha256') is not None and digest(raw['sha256'])!=sha(image):raise ValueError('Frame record hash differs from image bytes')
                        elif k=='speech':t0,t1=interval(raw,'Speech interval')
                        elif isinstance(raw.get('range'),list) and len(raw['range'])==2:t0,t1=raw['range']
                        rid=catalog.record(sid,col,n,k,raw,start=t0,end=t1,image=image)
                        local_id=raw.get('id',('f' if k=='frame' else 's')+f'{n+1:05d}')
                        if not isinstance(local_id,str) or not local_id:raise ValueError('Invalid local evidence ID')
                        if (col,local_id) in local:raise ValueError('Duplicate local evidence ID')
                        local[(col,local_id)]=rid
                        if need_frames and image is not None:
                            frame_info(folder,kind,rid,t0,sha(image),local_id)
                        if raw.get('frame_ids') or raw.get('speech_ids'):
                            local_links.append((rid,raw,reference_local if reference_local is not None else local,sid))
                if kind=='packet':source_locals[sid]=local
                return sid
            for fragment in data.get('prepared_fragments',[]):
                left,right=interval(fragment.get('coverage'),'Packet interval')
                if left>=end or right<start:continue
                folder=Path(fragment['folder'])
                version=digest(fragment['packet_sha256'])
                manifest,mversion=reads.json(folder/'manifest.json')
                source_matches(manifest,video_hash);source_matches(fragment,video_hash)
                try:key=folder.relative_to(root).as_posix()
                except ValueError:key=str(folder)
                catalog.source(key+'/manifest.json',mversion,'manifest',manifest,[])
                packet_key=key+'/tutor_packet.json'
                block=sha(encoded([packet_key,version,mversion,video_hash,left,right]))
                ps=None
                if _store is not None:
                    ps=_store.reuse(block,folder,reads,source_locals,local_links,frame_info,need_frames)
                if ps is None:
                    if _store is not None:_store.invalidate(packet_key,version)
                    packet,_=reads.json(folder/'tutor_packet.json',version)
                    source_matches(packet,video_hash)
                    if interval(packet.get('coverage'),'Packet coverage')!=(left,right):raise ValueError('Packet coverage changed')
                    if not isinstance(packet.get('frames'),list) or not isinstance(packet.get('speech'),list):raise ValueError('Packet collections must be arrays')
                    for row in packet['frames']:
                        if not left<=row['approx_seconds']<=right:raise ValueError('Frame outside packet')
                    for row in packet['speech']:
                        a,b=interval(row,'Speech interval')
                        if a<left or b>right:raise ValueError('Speech outside packet')
                    ps=document(packet_key,version,'packet',packet,{'speech':'speech','frames':'frame'},folder,manifest.get('evidence_sha256'))
                    if _store is not None:
                        _store.remember(block,ps,packet,manifest.get('evidence_sha256',{}))
                    del packet
                else:
                    reads.read(folder/'tutor_packet.json',expected=version,retain=False)
                transcript=asset(folder,'transcript.json');reads.read(transcript,expected=digest(manifest.get('evidence_sha256',{}).get('transcript.json')))
                notes,nversion=reads.json(folder/'visual_notes.json')
                cols={k:kind for k,kind in [('observations','review'),('uncertainties','uncertainty')] if k in notes}
                document(key+'/visual_notes.json',nversion,'notes',notes,cols,reference_local=source_locals.pop(ps))
            for scan in data.get('screen_scans',[]):
                left,right=scan['requested_interval']
                if left>=end or right<=start:continue
                folder=Path(scan['folder']);receipt,version=reads.json(folder/'screen.json',digest(scan['receipt_sha256']))
                source_matches(receipt,video_hash)
                if receipt.get('schema_version')!=1 or receipt.get('requested_interval')!=[left,right] or not isinstance(receipt.get('frames'),list) or receipt.get('sample_count')!=len(receipt['frames']):raise ValueError('Screen receipt scope/count changed')
                for frame in receipt['frames']:
                    if not left<=frame['approx_seconds']<right:raise ValueError('Screen frame outside source interval')
                inventory={x['file']:digest(x['sha256']) for x in receipt['frames']}
                document(str(folder)+'/screen.json',version,'screen',receipt,{'frames':'frame'},folder,inventory)
            unresolved=[]
            for rid,raw,local,sid in local_links:
                for field,col in [('frame_ids','frames'),('speech_ids','speech')]:
                    for key in raw.get(field,[]):
                        other=local.get((col,key))
                        if other:catalog.edge(rid,other,'source_reference','candidate' if raw.get('frame_alignment',{}).get('kind')=='temporal_samples_only' else 'source_assertion',dict(field=field,source=sid,local_id=key))
                        else:unresolved.append(dict(record=rid,field=field,local_id=key,source=sid))
            if unresolved:
                ds=catalog.source('intake-diagnostics',sha(encoded(unresolved)),'diagnostics',{},['unresolved'])
                for n,item in enumerate(unresolved):
                    dr=catalog.record(ds,'unresolved',n,'uncertainty',item)
                    catalog.edge(dr,item['record'],'unresolved_reference','candidate',item)
            # Code metadata/version and selected historical files. No code execution.
            snapshots=[]
            for name,code in [('default',data.get('code',{}))]+list(data.get('code_repositories',{}).items()):
                snapshots.extend((name,x) for x in [code]+code.get('history',[]) if x.get('status')=='provided' or x.get('snapshot'))
            code_records={}
            for name,code in snapshots:
                version=digest(code['content_sha256'])
                if not isinstance(code.get('inventory'),dict) or sha(json.dumps(code['inventory'],sort_keys=True).encode())!=version:raise ValueError('Code inventory/version changed')
                sid=catalog.source('code/'+name+'/'+version,sha(encoded(code)),'code',{},['snapshots','files'])
                catalog.record(sid,'snapshots',0,'code_snapshot',code)
                selected=[]
                for stage in data.get('code_stages',{}).values():
                    if stage.get('code_sha256')==version and stage.get('start',end)<end and stage.get('end',start)>start:selected.append(stage['file'])
                # Rank in the complete versioned inventory, never in the window.
                ranks={path:i for i,path in enumerate(sorted(code['inventory']))}
                for file in dict.fromkeys(selected):
                    info=code.get('inventory',{}).get(file)
                    if not info:raise ValueError('Code snapshot has no selected inventory entry')
                    raw=reads.read(asset(code['snapshot'],file),expected=digest(info['sha256']))
                    if len(raw)!=info['size']:raise ValueError('Code file size changed')
                    obj=catalog.put_object(raw);rid=catalog.record(sid,'files',ranks[file],'code_snapshot',dict(file=file,content_object=obj,version=version))
                    code_records[(version,file)]=rid
            ss=catalog.source('code_stages',sha(encoded(data.get('code_stages',{}))),'code_stages',{},['stages'])
            stale_stages=[]
            stages=data.get('code_stages',{})
            stage_ranks={key:i for i,key in enumerate(sorted(stages))}
            for key,stage in stages.items():
                # Mapping order can change without changing its canonical hash.
                ordinal=stage_ranks[key]
                rid=catalog.record(ss,'stages',ordinal,'code_stage',stage,start=stage['start'],end=stage['end'])
                if stage.get('source_sha256')!=video_hash:
                    stale_stages.append(dict(record=rid,reason='stage_video_version_differs',expected=video_hash,actual=stage.get('source_sha256')))
                    continue
                target=code_records.get((stage.get('code_sha256'),stage.get('file')))
                if target:catalog.edge(rid,target,'code_version','source_assertion',dict(match=stage.get('match'),verification='assistant_annotation_not_independent_proof'))
                for row in stage.get('frames',[]):
                    matches=[f for f in frames if f['time']==row['time'] and f['sha']==row['sha256']]
                    if not matches:stale_stages.append(dict(record=rid,reason='stage_frame_not_in_selected_evidence',basis=row))
                    for f in matches:catalog.edge(rid,f['id'],'screen_code','assistant_annotation',dict(match=stage.get('match'),basis=row))
            if stale_stages:
                ds=catalog.source('stage-diagnostics',sha(encoded(stale_stages)),'diagnostics',{},['uncertainties'])
                for n,item in enumerate(stale_stages):
                    dr=catalog.record(ds,'uncertainties',n,'uncertainty',item)
                    catalog.edge(dr,item['record'],'stale_source','candidate',item)
            for key in ocr_keys:
                digest(key);candidate,version=reads.json(directory/'evidence/ocr'/(key+'.json'))
                from screen_ocr import signature,observations,region
                body={k:v for k,v in candidate.items() if k!='sha256'}
                b=candidate['binding'];region(candidate['region']);observations(candidate['lines'])
                if candidate.get('schema')!='screen_ocr_v1' or candidate.get('verification')!='ocr_candidate_only' or signature(body)!=candidate.get('sha256') or signature(dict(binding=b,region=candidate['region'],engine=candidate['engine']))!=key:raise ValueError('OCR candidate integrity changed')
                if b['video_sha256']!=video_hash or b['lesson']!=lesson:raise ValueError('OCR belongs to another source')
                matched=[x for x in frames if x['sha']==b['frame_sha256'] and x['time']==b['frame_seconds'] and x['legacy_id']==b['frame_id']]
                if not matched:raise ValueError('OCR frame/version unavailable')
                sid=document('ocr/'+key,version,'ocr',candidate,{'lines':'ocr'})
                for rid in catalog.source_record_ids(sid):
                    for f in matched:catalog.edge(rid,f['id'],'ocr_of','candidate',dict(engine=candidate['engine'],region=candidate['region'],binding=b))
                review,rv=read_ocr_review(reads,directory,key)
                if review is not None:
                    from ocr_review import validate
                    if review.get('schema')!='ocr_review_v1' or type(review.get('revision')) is not int or not isinstance(review.get('events'),list) or len(review['events'])!=review['revision'] or not 0<=review['revision']<=100:raise ValueError('Invalid OCR review history')
                    for n,event in enumerate(review['events'],1):
                        validate(event['value'])
                        if event['revision']!=n or event['candidate_sha256']!=candidate['sha256'] or signature({k:v for k,v in event.items() if k!='sha256'})!=event['sha256']:raise ValueError('OCR review integrity changed')
                    rs=document('ocr/'+key+'/review',rv,'ocr_review',review,{'events':'review'})
                    targets=catalog.source_record_ids(sid)
                    for rid in catalog.source_record_ids(rs):
                        for target in targets:catalog.edge(rid,target,'manual_transcription_of','assistant_annotation',dict(candidate_sha256=candidate['sha256']))
            reads.guard.check()
        if _store is None:catalog.seal()
        else:_store.publish(reads)
        catalog.read_bytes=reads.read_bytes
        return catalog
    except BaseException:
        if catalog is not None and _store is None:catalog.close()
        raise
