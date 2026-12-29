"""Resumable semantic preparation for an explicitly authorized native Goal."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys
import uuid

from evidence_intake import Reads, asset, file_stamp, paths
from evidence_layer import encoded, sha
from evidence_search import wire
from lecture_context import interval
from lecture_snapshot import Fence
from safe_material_import import move_exclusive
from safe_zip_import import Directories, identity, new_file
from source_integrity import digest
from storage_lock import file_lock, locked_stream

MAX_DOCUMENT = 512 * 1024
FIELDS = ('speech','frames','ocr','sources','notes','diagnostics','audio')


def review_pages(rows,budget):
    if not 1024 <= budget <= 262144:
        raise ValueError('Invalid review page budget')
    page=[]
    n=0
    size=len(wire(dict(rows=[],page=n,more=True)))+1  # Reserve the byte for false.
    for row in rows:
        row_size=len(encoded(row))
        if size+row_size+bool(page)>budget and page:
            yield page
            n+=1
            page=[]
            size=len(wire(dict(rows=[],page=n,more=True)))+1
        if size+row_size+bool(page)>budget:
            raise ValueError('One evidence row exceeds page budget')
        size+=row_size+bool(page)
        page.append(row)
    yield page


def text(value,max_length):
    if not isinstance(value,str) or not value.strip() or len(value)>max_length:
        raise ValueError('Invalid semantic text')
    return value


def diagnostic_rows(packet, packet_version):
    # Preserve the shape and order of each diagnostic field, including ones
    # introduced by later ASR adapters. Lists are independently citable.
    recognition=packet.get('recognition') or {}
    if not isinstance(recognition,dict):  # Some prepared packages describe the model by name.
        recognition={}
    values=[]
    fields={
        'recognition.assessment':recognition.get('assessment') or {},
        'recognition.diagnostics':recognition.get('diagnostics') or {},
        'asr_quality':{k:v for k,v in packet.get('asr_quality',{}).items() if k!='schema_version' and v},
        'audio_quality':{'warnings':packet['audio_quality']['warnings']}
                         if packet.get('audio_quality',{}).get('warnings') else {},
    }
    for collection,diagnostics in fields.items():
        if not isinstance(diagnostics,dict):
            diagnostics={'value':diagnostics}
        for field,value in sorted(diagnostics.items()):
            if (field=='text_hypothesis' and isinstance(value,str)
                    and value==' '.join(row['text'] for row in packet.get('speech',[]))):
                value=dict(reconstruct_from='speech',separator=' ')
            entries=enumerate(value) if isinstance(value,list) and value else [(None,value)]
            for ordinal,item in entries:
                requires_review=(bool(item) and field not in ('meaning_verified','text_hypothesis',
                    'status','segments','dominant_text_segments'))
                values.append(dict(packet=packet_version,collection=collection,field=field,ordinal=ordinal,
                    value=item,verification='asr_unverified',requires_source=requires_review))
    for i, row in enumerate(packet['speech'] if 'speech' in packet else []):
        warnings=[warning for warning in row.get('asr_warnings',[]) if warning!='asr_unverified']
        if warnings:
            values.append(dict(packet=packet_version,collection='speech',field='asr_warnings',
                               ordinal=i,value=warnings,start=row['start'],end=row['end'],
                               verification='asr_unverified',requires_source=True))
    return values


def validate_confirmations(value, evidence):
    """User-reported wording never substitutes for a required source check."""
    entries = value.get('confirmations', {})
    if not isinstance(entries, dict):
        raise ValueError('Expected confirmations keyed by speech ID')
    for key, entry in entries.items():
        if (not evidence or not evidence.get('audio') or
                not valid_citation(key, value['counts'], {'speech'}) or
                key != f"speech:{int(key.split(':')[1])}" or not isinstance(entry, dict)):
            raise ValueError('Missing original speech or audio')
        fields = {'origin','interval','audio_sha256','clip_sha256','wording','meaning','reason'}
        meaning = entry.get('meaning')
        if meaning == 'non_material':
            fields.add('issue')
            if entry.get('issue') not in ('spelling','punctuation'):
                raise ValueError('Material difference requires semantic review')
        elif meaning == 'source_checked':
            fields.add('claim')
            index = entry.get('claim')
            if type(index) is not int or not 0 <= index < len(value['claims']):
                raise ValueError('Missing technical claim')
            claim = value['claims'][index]
            if claim['verification'] != 'source_checked' or key not in claim['basis']:
                raise ValueError('Technical meaning needs a separate linked source check')
        elif meaning != 'unresolved' or not value['blocking']:
            raise ValueError('Unresolved meaning must block readiness')
        if set(entry) != fields or entry['origin'] != 'user_reply':
            raise ValueError('Invalid wording provenance')
        text(entry['wording'], 2000)
        text(entry['reason'], 2000)
        digest(entry['clip_sha256'])
        audio = evidence['audio'][0]
        span = entry['interval']
        if (entry['audio_sha256'] != audio['sha256'] or not isinstance(span,list)
                or len(span) != 2 or any(type(x) not in (int,float) for x in span)):
            raise ValueError('Invalid audio binding')
        start, end = evidence['speech_times'][int(key.split(':')[1])]
        if not audio['coverage'][0] <= span[0] <= start < end <= span[1] <= audio['coverage'][1]:
            raise ValueError('Clip must cover selected speech')


def validate_review(value,token,core,counts,required_checks=(),*,evidence=None,verify_audio=False):
    required={'token','core','counts','summary','claims','uncertainties','blocking'}
    if set(value)-{'diagnostics','confirmations'} != required:
        raise ValueError('Invalid semantic review fields')
    if (value['token'],value['core'],value['counts']) != (token,core,counts):
        raise ValueError('Review must bind the current range and all modalities')
    text(value['summary'],8000)
    if counts['speech'] and not (value['uncertainties'] or value['blocking']):
        raise ValueError('Retain recognition uncertainty in the review')
    for name in ('uncertainties','blocking'):
        if not isinstance(value[name],list):
            raise ValueError('Review diagnostics must be lists')
        for item in value[name]:
            text(item,2000)
    claims=value['claims']
    if not isinstance(claims,list) or not claims:
        raise ValueError('At least one documented observation is required')
    for claim in claims:
        if set(claim)!={'text','basis','verification'} or not isinstance(claim['basis'],list) or not claim['basis']:
            raise ValueError('Invalid semantic claim')
        text(claim['text'],4000)
        modalities=[]
        for item in claim['basis']:
            if not isinstance(item,str):
                raise ValueError('Invalid evidence citation')
            kind,_,n=item.partition(':')
            if kind not in counts or not n.isascii() or not n.isdecimal() or len(n)>8 or int(n)>=counts[kind]:
                raise ValueError('Evidence citation unavailable')
            modalities.append(kind)
        check=claim['verification']
        if (check not in ('asr_unverified','source_checked','uncertain') or
                check=='source_checked' and not set(modalities).intersection({'frames','sources'})):
            raise ValueError('A source-checked claim requires a frame or supplied source')

    validate_confirmations(value,evidence)
    reviews=value.get('diagnostics',{})
    if not isinstance(reviews,dict) or set(reviews)!={f'diagnostics:{i}' for i in range(counts.get('diagnostics',0))}:
        raise ValueError('Each ASR diagnostic requires its own review')
    if evidence is not None:
        evidence=dict(evidence,source_text={})
    for diagnostic_id,item in reviews.items():
        if not isinstance(item,dict) or set(item)-{'source_check'}!={'status','reason','basis'}:
            raise ValueError('Invalid ASR diagnostic review')
        text(item['reason'],2000)
        if item['status'] not in ('resolved','non_material','unresolved') or not isinstance(item['basis'],list):
            raise ValueError('Invalid ASR diagnostic status')
        if item['status']=='unresolved' and not value['blocking']:
            raise ValueError('Unresolved diagnostic must block readiness')
        if item['status']=='resolved' or item['status']=='non_material' and diagnostic_id in required_checks:
            if item.get('source_check',{}).get('finding')=='context':
                check_context_decision(diagnostic_id,item,counts,evidence,reviews)
            else:
                check_diagnostic(diagnostic_id,item,counts,evidence)
        elif 'source_check' in item:
            raise ValueError('Source check requires a closed material diagnostic')
        if not all(valid_citation(citation,counts,{'frames','sources','audio','speech','ocr','notes'})
                   for citation in item['basis']):
            raise ValueError('Invalid ASR diagnostic citation')
    if verify_audio and (value.get('confirmations') or any('source_check' in item for item in reviews.values())):
        original=evidence['audio'][0]
        with Reads() as reads:
            reads.read(original['path'],expected=original['sha256'],retain=False)


def valid_citation(citation,counts,kinds):
    if not isinstance(citation,str):
        return False
    kind,_,number=citation.partition(':')
    return (kind in kinds and number.isascii() and number.isdecimal() and len(number)<=8
            and int(number)<counts.get(kind,0))


def diagnostic_span(row,core,coverage):
    for value in (row,row['value']):
        if isinstance(value,dict) and {'asr_start','asr_end'} <= value.keys():
            value=dict(start=value['asr_start'],end=value['asr_end'])
        if isinstance(value,dict) and {'start','end'} <= value.keys():
            try:
                start,end=interval(value,'Diagnostic interval')
            except ValueError:
                break
            start,end=max(start,coverage[0]),min(end,coverage[1])
            if start<end:
                return start,end
    return tuple(core)


def check_context_decision(diagnostic_id,item,counts,evidence,reviews):
    """Validate a mentor's scoped impact assessment, never certify unheard audio."""
    check=item['source_check']
    if (item['status']!='non_material' or not evidence or
            set(check)!={'finding','assessment','observation','impact','contradictions'}):
        raise ValueError('Context assessment only supports scoped non-material decisions')
    text(check['observation'],2000);text(check['impact'],2000)
    if check['contradictions']!=[]:
        raise ValueError('Substantial contradictions must remain unresolved')
    rows=evidence.get('diagnostic_rows',[])
    n=int(diagnostic_id.split(':')[1])
    if n>=len(rows):
        raise ValueError('Missing source diagnostic')
    row=rows[n]
    if check['assessment']=='aggregate':
        if (row.get('collection')!='audio_quality' or row.get('field')!='warnings'
                or row.get('value')!='asr_intervals_require_review'):
            raise ValueError('Unknown aggregate warning requires source evidence')
        children=[f'diagnostics:{i}' for i,r in enumerate(rows)
                  if r.get('field')=='review_intervals']
        if not children or any(reviews[c]['status']=='unresolved' for c in children):
            raise ValueError('Aggregate cannot hide an unresolved interval')
        return
    if (check['assessment']!='non_material_gap' or row.get('field')!='review_intervals'
            or not isinstance(row.get('value'),dict)
            or row['value'].get('reason')!='coverage_unverified'):
        raise ValueError('Material ASR issues require source evidence')
    start,end=evidence['diagnostic_spans'][n]
    speech=evidence['speech_times']
    # Require the nearest boundary context rather than an arbitrary citation.
    candidates=[]
    before=[i for i,(a,b) in enumerate(speech) if b<=start]
    after=[i for i,(a,b) in enumerate(speech) if a>=end]
    if before:candidates.append(max(before,key=lambda i:speech[i][1]))
    if after:candidates.append(min(after,key=lambda i:speech[i][0]))
    intersect=[i for i,(a,b) in enumerate(speech) if a<end and b>start]
    required={f'speech:{i}' for i in candidates+intersect}
    if not required or not required<=set(item['basis']):
        raise ValueError('Read the immediate speech context of the gap')
    if not all(min(abs(speech[i][0]-end),abs(speech[i][1]-start))<=10
               for i in candidates+intersect):
        raise ValueError('Speech evidence is too remote from the gap')
    if not any(valid_citation(c,counts,{'frames'}) and
               start-10<=evidence['frames'][int(c.split(':')[1])]<=end+10
               for c in item['basis']):
        raise ValueError('A nearby original frame is required for context assessment')


def check_diagnostic(diagnostic_id,item,counts,evidence):
    if item.get('source_check',{}).get('finding')=='indirect':
        from semantic_asr import validate_indirect
        return validate_indirect(diagnostic_id,item,counts,evidence)
    check=item.get('source_check')
    if not evidence or not isinstance(check,dict) or set(check)-{'attachments'}!={'from','to','finding','observation'}:
        raise ValueError('Resolved diagnostic requires original audio and a scoped source evidence check')
    basis=item['basis']
    if not any(valid_citation(c,counts,{'audio'}) for c in basis) or not evidence['audio']:
        raise ValueError('Resolved diagnostic requires original audio')
    coverage=evidence['audio'][0]['coverage']
    start,end=evidence['diagnostic_spans'][int(diagnostic_id.partition(':')[2])]
    left,right=interval(dict(start=check['from'],end=check['to']),'Reviewed interval')
    if not coverage[0]<=left<=start<end<=right<=coverage[1]:
        raise ValueError('Original audio review does not cover the diagnostic interval')
    if check['finding'] not in ('heard','silence'):
        raise ValueError('Inaudible or conflicting evidence must stay unresolved')
    observation=text(check['observation'],2000)
    if observation.strip().casefold()==item['reason'].strip().casefold():
        raise ValueError('Record a concrete observation separately from the decision')
    for citation in basis:
        if valid_citation(citation,counts,{'frames','ocr'}):
            kind,_,number=citation.partition(':')
            timestamps=evidence['frames'] if kind=='frames' else evidence['ocr_times']
            if not start<=timestamps[int(number)]<=end:
                raise ValueError('Visual evidence is outside the diagnostic interval')
        if valid_citation(citation,counts,{'speech'}):
            first,last=evidence['speech_times'][int(citation.partition(':')[2])]
            if min(end,last)<=max(start,first):
                raise ValueError('Speech evidence is outside the diagnostic interval')

    attachments=check.get('attachments',{})
    sources={c for c in basis if valid_citation(c,counts,{'sources'})}
    if not isinstance(attachments,dict) or set(attachments)!=sources or sources and check['finding']!='heard':
        raise ValueError('Explain and quote each attached source cited for the diagnostic')
    for citation,link in attachments.items():
        if not isinstance(link,dict) or set(link)!={'quote','anchor','relevance'}:
            raise ValueError('Invalid attached source evidence check')
        quote=text(link['quote'],2000)
        anchor=text(link['anchor'],200)
        text(link['relevance'],2000)
        if anchor not in quote or anchor not in observation:
            raise ValueError('Source quotation must share the observed term or identifier')
        entry=evidence['sources'][int(citation.partition(':')[2])]
        if 'path' not in entry:
            raise ValueError('Attached source bytes unavailable')
        if entry['sha256'] not in evidence['source_text']:
            with Reads() as reads:
                raw=reads.read(entry['path'],expected=entry['sha256'])
            evidence['source_text'][entry['sha256']]=raw.decode('utf-8')
        if quote not in evidence['source_text'][entry['sha256']]:
            raise ValueError('Quotation not found in the verified attached source')


class RangeDescriptor(dict):
    """The validation basis is local to this operation and stays off the wire."""


def validate_blocks(receipts,blocks,duration):
    if not isinstance(blocks,list) or not blocks:
        raise ValueError('Teaching blocks are required')
    ordered=sorted(receipts,key=lambda k:receipts[k]['core'])
    previous=0
    for token in ordered:
        item=receipts[token]
        if item['core'][0]!=previous or item['blocking']:
            raise ValueError('Unresolved review or incomplete semantic coverage')
        previous=item['core'][1]
    if previous!=duration:
        raise ValueError('Semantic coverage does not reach the full lecture')
    seen=[]
    for block in blocks:
        if set(block)!={'title','explanation','question','ranges'} or not isinstance(block['ranges'],list) or not block['ranges']:
            raise ValueError('Invalid learning block')
        text(block['title'],400)
        text(block['explanation'],8000)
        text(block['question'],2000)
        seen.extend(block['ranges'])
    if seen!=ordered:
        raise ValueError('Blocks must cover every reviewed range exactly once in order')


def shared_sources(data,reads,directory, materialize=False):
    """Use registered local snapshots. Unsupported assets stay explicit."""
    result=[]
    code = [data.get('code',{})]+list(data.get('code_repositories',{}).values())
    for item in code:
        for version in [item]+item.get('history',[]):
            if version.get('status')!='provided':
                continue
            inventory=version['inventory']
            from hashlib import sha256
            if sha256(json.dumps(inventory,sort_keys=True).encode()).hexdigest()!=version['content_sha256']:
                raise ValueError('Registered code inventory changed')
            for name, info in sorted(inventory.items()):
                path=asset(version['snapshot'],name)
                result.append(source_entry(reads,path,digest(info['sha256']),name,'code',materialize))
    for item in data.get('resources',{}).get('items',[]):
        origin=item.get('origin',{})
        path=origin.get('raw_file')
        checksum=origin.get('sha256') or item.get('sha256')
        if not path or not checksum:
            result.append(dict(kind='unavailable', name=item.get('id','resource'),diagnostic='resource bytes unavailable'))
            continue
        result.append(source_entry(reads,Path(path),digest(checksum),str(item.get('id','resource')),'resource',materialize))
        if item.get('extracted_file'):
            result.append(source_entry(reads,Path(item['extracted_file']),digest(item['text_sha256']),
                                       str(item.get('id','resource')),'resource_text',materialize))
    homework=data.get('homework',{})
    if homework.get('status')=='provided':
        if homework.get('file') and homework.get('sha256'):
            result.append(source_entry(reads,Path(homework['file']),digest(homework['sha256']),
                                       'homework','homework',materialize))
        else:
            result.append(dict(kind='unavailable',name='homework',diagnostic='homework bytes unavailable'))
    return result


def source_entry(reads,path,checksum,name,kind,materialize):
    entry=dict(kind=kind,name=name,path=str(path),sha256=checksum)
    if materialize:
        reads.read(path,expected=checksum,retain=False)
    return entry


def range_evidence(directory,data,fragment,core,reads,*,materialize=False,shared=None,known_frames=(),known_shared=None):
    folder=Path(fragment['folder'])
    if folder.parent!=directory/'prepared':
        raise ValueError('Invalid packet path')
    packet,pv=reads.json(folder/'tutor_packet.json',digest(fragment['packet_sha256']))
    manifest,mv=reads.json(folder/'manifest.json')
    bounds=interval(packet['coverage'],'Packet coverage')
    if (packet['source_sha256']!=data['video']['sha256'] or manifest['source_sha256']!=packet['source_sha256']
            or len(core)!=2 or not bounds[0]<=core[0]<core[1]<=bounds[1]):
        raise ValueError('Packet scope or source changed')
    if packet.get('visual_gaps'):
        raise ValueError('Unresolved visual intervals in range')
    notes,nv=reads.json(folder/'visual_notes.json')
    speech=packet['speech']
    diagnostics=diagnostic_rows(packet,pv)
    audio=[]
    if manifest.get('audio_sha256'):
        audio=[dict(path=str(folder/'audio.wav'),sha256=digest(manifest['audio_sha256']),
                    coverage=list(bounds),kind='original_pcm')]
    from screen_ocr import engine, signature
    vision=engine()
    prefix='p'+sha(folder.relative_to(directory).as_posix().encode())[:16]
    frames,ocr,ocr_versions,ocr_times=[],[],[],[]
    notes_rows=[]
    for kind in ('observations','uncertainties'):
        for item in notes.get(kind,[]):
            notes_rows.append(dict(kind=kind,value=item))
    from evidence_intake import read_ocr_review
    seen=set(known_frames)
    verified_frames=set()
    ocr_count=0
    for frame in packet['frames']:
        path=asset(folder,frame['file'])
        checksum=digest(manifest['evidence_sha256'][frame['file']])
        binding=dict(lesson=directory.name,video_sha256=packet['source_sha256'],
                     frame_id=prefix+':'+frame['id'],frame_sha256=checksum,frame_seconds=frame['approx_seconds'])
        key=signature(dict(binding=binding,region=None,engine=vision))
        candidate, version=reads.json(directory/'evidence'/'ocr'/(key+'.json'))
        if candidate['binding']!=binding or signature({k:v for k,v in candidate.items() if k!='sha256'})!=candidate['sha256']:
            raise ValueError('OCR candidate changed')
        review,review_version=read_ocr_review(reads,directory,key)
        ocr_versions.append((version,review_version))
        if review is not None:
            notes_rows.extend(dict(kind='ocr_review',frame=frame['id'],value=item) for item in review['events'])
        ocr_count+=len(candidate['lines'])
        ocr_times.extend([frame['approx_seconds']]*len(candidate['lines']))
        if materialize:
            if (path,checksum) not in verified_frames:
                reads.read(path,expected=checksum,retain=False)
                verified_frames.add((path,checksum))
        ocr.extend(dict(line,time=frame['approx_seconds'],frame=frame['id']) for line in candidate['lines'])
        frames.append(dict(frame,sha256=checksum,absolute_path=str(path),open_image=checksum not in seen))
        seen.add(checksum)
    sources=shared_sources(data,reads,directory) if shared is None else shared
    shared_digest=sha(encoded(sources))
    if materialize:
        for entry in sources:
            if 'path' in entry:
                reads.read(entry['path'],expected=entry['sha256'],retain=False)
    if any(entry['kind']=='unavailable' for entry in sources):
        raise ValueError('A registered attachment has no verified local bytes')
    counts=dict(speech=len(speech),frames=len(frames),ocr=ocr_count,sources=len(sources),notes=len(notes_rows),diagnostics=len(diagnostics),audio=len(audio))
    token=sha(encoded(['semantic-range-v4',str(directory),core,pv,mv,nv,ocr_versions,sources,
                       data['video'],data.get('code_stages',{}),data.get('term_notes',{})]))
    descriptor=RangeDescriptor(token=token,core=core,packet=pv,counts=counts,shared=shared_digest,
                    required_checks=[f'diagnostics:{i}' for i,row in enumerate(diagnostics) if row['requires_source']])
    descriptor.evidence=dict(directory=directory,token=token,ocr_rows=ocr,frame_rows=frames,diagnostic_spans=[diagnostic_span(row,core,bounds) for row in diagnostics],
                             audio=audio,sources=sources,diagnostic_rows=diagnostics,
                             speech_times=[(row['start'],row['end']) for row in speech],
                             frames=[frame['approx_seconds'] for frame in frames],ocr_times=ocr_times)
    rows=[]
    if materialize:
        for entry in audio:
            reads.read(entry['path'],expected=entry['sha256'],retain=False)
        for kind, values in zip(FIELDS,(speech,frames,ocr,sources,notes_rows,diagnostics,audio)):
            if kind=='sources' and known_shared==descriptor['shared']:
                continue
            if kind=='frames':
                values=[{k:v for k,v in frame.items() if k!='absolute_path' or frame['open_image']} for frame in values]
            rows.extend(dict(id=f'{kind}:{i}',value=value) for i,value in enumerate(values))
    return descriptor,rows


@contextmanager
def journal(directory, *, create=False):
    guard=Directories()
    try:
        lesson_fd=guard.pin(directory)
        fd=guard.open(lesson_fd,'.lecture-understanding',create=create)
        with file_lock(directory/'.lecture-understanding'/'write.lock',directory_fd=fd):
            guard.check()
            yield guard,fd
            guard.check()
    finally:
        guard.close()


def load(fd,name):
    descriptor=os.open(name,os.O_NOFOLLOW|os.O_NONBLOCK|os.O_RDONLY,dir_fd=fd)
    with os.fdopen(descriptor,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
            raise ValueError('Invalid semantic checkpoint file')
        data=stream.read(MAX_DOCUMENT+1)
    if len(data)>MAX_DOCUMENT:
        raise ValueError('Semantic checkpoint exceeds size limit')
    return json.loads(data)


def save(guard,fd,name,value,*,expected=None,check=lambda:None):
    raw=encoded(value)
    if len(raw)>MAX_DOCUMENT:
        raise ValueError('Semantic checkpoint exceeds size limit')
    try:
        previous=load(fd,name)
    except FileNotFoundError:
        pass
        if expected is not None:
            raise ValueError('Expected semantic checkpoint is missing')
    else:
        if previous==value:
            os.fsync(fd)
            return
        if expected!=sha(encoded(previous)):
            raise ValueError('Semantic checkpoint revision changed')
    stage=uuid.uuid4().hex+'.tmp'
    staged_fd=new_file(fd,stage)
    try:
        with os.fdopen(staged_fd,'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        guard.check()
        check()
        if expected is None:
            move_exclusive(fd,stage,fd,name)
        else:
            if load(fd,name)!=previous:
                raise ValueError('Semantic checkpoint changed before replacement')
            os.replace(stage,name,src_dir_fd=fd,dst_dir_fd=fd)
        os.fsync(fd)
        guard.check()
    finally:
        try:
            os.unlink(stage,dir_fd=fd)
        except FileNotFoundError:
            pass


def read_input():
    raw=sys.stdin.buffer.read(MAX_DOCUMENT+1)
    if len(raw)>MAX_DOCUMENT:
        raise ValueError('Semantic input exceeds bound')
    return json.loads(raw)


def selected(directory,reads,packet):
    data,_=reads.json(directory/'lesson.json')
    data=paths(data,directory.parent.parent)
    rows=[r for r in data['prepared_fragments'] if r['packet_sha256']==packet]
    if len(rows)!=1:
        raise ValueError('Packet is no longer uniquely active')
    return data,rows[0]


def review_registry(directory,packet,fence):
    """Allow adjacent packet registration, while protecting this range's inputs."""
    path=directory/'lesson.json'
    keys=('id','video','code','code_repositories','code_stages','resources','homework','term_notes')

    def read():
        with Reads() as reads:
            data,fragment=selected(directory,reads,packet)
            parent=fence.watch(reads.parents[str(directory)],directory=True)
            stamp=reads.observed[str(path)][0]
        return data,fragment,parent,stamp

    data,fragment,parent,stamp=read()
    basis={key:data.get(key) for key in keys}

    def check():
        nonlocal stamp
        if file_stamp(os.stat(path.name,dir_fd=parent,follow_symlinks=False))!=stamp:
            current,chosen,new_parent,new_stamp=read()
            if chosen!=fragment or new_parent!=parent or any(current.get(key)!=basis[key] for key in keys):
                raise ValueError('Registered review dependencies changed')
            stamp=new_stamp
        fence.check()

    return data,fragment,check


INSPECTION_FIELDS=('model_path','parakeet_worker','parakeet_worker_sha256','asr_profile',
                   'language','prompt','audio_track','audio_channel','frame_every')


def inspection_options(args):
    return {key:str(value.absolute()) if isinstance(value,Path) else value
            for key in INSPECTION_FIELDS if (value:=getattr(args,key,None)) is not None}


def make_plan(directory,result,descriptors,blocks,inspection,read_receipt):
    if not descriptors or not result['technical_complete'] or not result.get('snapshot'):
        raise ValueError('Full technical snapshot is required')
    receipts={}
    for descriptor in descriptors:
        token=descriptor['token']
        receipt=read_receipt(token+'.json')
        validate_review(receipt,token,descriptor['core'],descriptor['counts'],descriptor['required_checks'],
                        evidence=getattr(descriptor,'evidence',None))
        receipts[token]=receipt
    validate_blocks(receipts,blocks,result['duration'])
    value=dict(snapshot=result['snapshot'],review_basis=sha(encoded(receipts)),blocks=blocks,
               duration=result['duration'],lesson=directory.name,meaning_review_reported=True,
               inspection=inspection)
    value['plan_id']=sha(encoded(value))
    return value


def finalize(directory,result,descriptors,blocks,check,inspection):
    with journal(directory) as (guard,fd):
        value=make_plan(directory,result,descriptors,blocks,inspection,lambda name:load(fd,name))
        check()
        save(guard,fd,'plan-'+value['plan_id']+'.json',value,check=check)
    return value


@contextmanager
def goal_handoff(course_root,selection,plan_id):
    from types import SimpleNamespace
    import lecture_ranges
    from course import slug
    digest(plan_id,'Goal plan ID')
    directory=(course_root/'lessons'/slug(selection['lesson'])).absolute()
    plan_path=directory/'.lecture-understanding'/('plan-'+plan_id+'.json')
    with Reads() as reads:
        plan,_=reads.json(plan_path)
    if plan.get('plan_id')!=plan_id or sha(encoded({k:v for k,v in plan.items() if k!='plan_id'}))!=plan_id:
        raise ValueError('Goal plan identity changed')
    inspection=plan['inspection']
    if (not isinstance(inspection,dict) or set(inspection)-set(INSPECTION_FIELDS)
            or inspection.get('asr_profile')!='parakeet'):
        raise ValueError('Goal plan inspection settings are invalid')
    options=dict(audio_track=None,audio_channel=None,inspect=True,cpu_mode='standard',goal_validation=True)
    options.update(inspection)
    for key in ('model_path','parakeet_worker'):
        options[key]=Path(options[key])
    args=SimpleNamespace(course=course_root,lesson=selection['lesson'],**options)
    directory,cache=lecture_ranges.range_inputs(args)
    with Fence() as fence:
        result=lecture_ranges.prepare_ranges(args,directory,cache,fence)
        with journal(directory) as (guard,semantic_fd), fence.collecting():
            lesson_fd=guard.pin(directory)
            with Reads() as reads:
                current,_=reads.json(plan_path)
                if current!=plan:
                    raise ValueError('Goal plan changed during handoff')
                def read_receipt(name):
                    return reads.json(plan_path.with_name(name))[0]
                fresh=make_plan(directory,result,result['semantic_ranges'],plan['blocks'],inspection,read_receipt)
            if fresh!=plan:
                raise ValueError('Goal plan is no longer current')
            ranges={row['token']:row['core'] for row in result['semantic_ranges']}
            first=plan['blocks'][0]['ranges']
            if [selection['start'],selection['end']] != [ranges[first[0]][0],ranges[first[-1]][1]]:
                raise ValueError('Goal entry must match the first reviewed learning block')
            fence.check()

            def publication_guard():
                guard.check()
                for path,parent in ((directory/'.lesson.lock',lesson_fd),
                                    (plan_path.with_name('write.lock'),semantic_fd)):
                    stream=locked_stream(path)
                    bound=os.stat(path.name,dir_fd=parent,follow_symlinks=False)
                    if stream is None or bound.st_nlink!=1 or identity(bound)!=identity(os.fstat(stream.fileno())):
                        raise ValueError('Goal publication lock changed')
                fence.check()

            yield publication_guard


def deliver_pages(rows,args,check):
    pages=list(review_pages(rows,args.budget))
    def deliver(n):
        if type(n) is not int or not 0<=n<len(pages):
            raise ValueError('Review page unavailable')
        response=wire(dict(rows=pages[n],page=n,more=n+1<len(pages)))
        check()
        sys.stdout.buffer.write(response)
        sys.stdout.buffer.flush()
    if args.serve:
        for raw in iter(lambda:sys.stdin.buffer.readline(64),b''):
            if len(raw)==64 or not raw.strip().isascii() or not raw.strip().isdigit():
                raise ValueError('Expected a page number on stdin')
            deliver(int(raw))
    elif args.all_pages:
        if not 0<=args.page<len(pages):
            raise ValueError('Review page unavailable')
        for n in range(args.page,len(pages)):
            deliver(n)
    else:
        deliver(args.page)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['review','save','saved'])
    parser.add_argument('--course',type=Path,required=True)
    parser.add_argument('--lesson',required=True)
    parser.add_argument('--packet',required=True)
    parser.add_argument('--token',required=True)
    parser.add_argument('--core',type=float,nargs=2,required=True)
    parser.add_argument('--page',type=int,default=0)
    delivery=parser.add_mutually_exclusive_group()
    delivery.add_argument('--all-pages',action='store_true')
    delivery.add_argument('--serve',action='store_true')
    parser.add_argument('--budget',type=int,default=65536)
    parser.add_argument('--known-frame',action='append',default=[])
    parser.add_argument('--known-shared',type=digest)
    parser.add_argument('--expected-review',type=digest)
    args=parser.parse_args()
    import course
    directory=course.lesson_path(args)
    try:
        digest(args.packet);digest(args.token)
        if args.expected_review is not None and args.action!='save':
            raise ValueError('--expected-review is only supported when saving')
        if (args.all_pages or args.serve) and args.action!='review':
            raise ValueError('Page delivery mode requires review')
        if args.page<0:
            raise ValueError('Invalid review page')
        with Fence() as fence:
            data,fragment,check=review_registry(directory,args.packet,fence)
            # Relevant absent names stay dependencies across all pages.
            with fence.collecting(), Reads(watch_absence='selected') as reads:
                descriptor,rows=range_evidence(directory,data,fragment,args.core,reads,
                    materialize=args.action=='review',known_frames=map(digest,args.known_frame),
                    known_shared=args.known_shared)
            if descriptor['token']!=args.token:
                raise ValueError('Review inputs changed; obtain a current range event')
            if args.action=='review':
                deliver_pages(rows,args,check)
                return 0
            else:
                with journal(directory,create=args.action=='save') as (guard,fd):
                    name=args.token+'.json'
                    check()
                    if args.action=='save':
                        value=read_input()
                        with fence.collecting():
                            validate_review(value,args.token,args.core,descriptor['counts'],descriptor['required_checks'],
                                            evidence=descriptor.evidence,verify_audio=True)
                        check()
                        save(guard,fd,name,value,expected=args.expected_review,check=check)
                    else:
                        value=load(fd,name)
                        with fence.collecting():
                            validate_review(value,args.token,args.core,descriptor['counts'],descriptor['required_checks'],
                                            evidence=descriptor.evidence)
            check()
        sys.stdout.buffer.write(wire(value))
        return 0
    except (OSError,ValueError,TypeError,KeyError) as error:
        print(str(error),file=sys.stderr)
        return 2


if __name__=='__main__':
    sys.exit(main())
