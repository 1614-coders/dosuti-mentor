"""Bounded independent ASR evidence in the existing semantic review journal."""
import argparse
import json
import math
import os
import time
import tempfile
import wave
from pathlib import Path

from evidence_intake import Reads
from evidence_layer import encoded, sha
from lecture_snapshot import Fence
from goal_preparation import selected, range_evidence, journal, load, save
from preparation_control import check_cancel

POLICY=dict(engine='faster_whisper',model='small',device='cpu',compute_type='int8',
            cpu_threads=2,beam_size=5,vad_filter=False,condition_on_previous_text=False)

def check_record(record, token, audio, start, end):
    if (record.get('schema')!='independent_asr_v1' or record.get('token')!=token
            or record.get('audio_sha256')!=audio['sha256']
            or record.get('interval')!=[start,end] or record.get('verified') is not False):
        raise ValueError('Independent ASR evidence is stale or outside the diagnostic interval')
    if not record.get('secondary'):
        raise ValueError('Independent ASR is empty; omission remains unresolved')
    for row in record['secondary']:
        if (not all(type(row[k]) in (int,float) and math.isfinite(row[k]) for k in ('start','end'))
                or not start<=row['start']<row['end']<=end or not isinstance(row['text'],str)):
            raise ValueError('Invalid independent ASR segment')
    return record


def recognize(args):
    from model_readiness import inspect_model,model_lock
    if not (math.isfinite(args.start) and math.isfinite(args.end) and
            0<=args.start<args.end and args.end-args.start<=60):
        raise ValueError('Independent check requires one interval of at most 60 seconds')
    directory=args.course.absolute()/'lessons'/args.lesson
    with Fence() as fence,fence.collecting(),Reads() as reads:
        data,fragment=selected(directory,reads,args.packet)
        descriptor,rows=range_evidence(directory,data,fragment,args.core,reads,materialize=True)
        if descriptor['token']!=args.token:
            raise ValueError('Semantic range changed')
        folder=Path(fragment['folder'])
        manifest,_=reads.json(folder/'manifest.json')
        packet,_=reads.json(folder/'tutor_packet.json',args.packet)
        origin=packet['coverage']['start']
        stop=packet['coverage']['end']
        if not origin<=args.start<args.end<=stop:
            raise ValueError('Independent interval outside packet audio')
        audio=folder/'audio.wav'
        checksum=manifest['audio_sha256']
        # Read through the same pinned fd whose bytes were verified.
        reads.read(audio,expected=checksum,retain=False)
        fd=fence.names[str(audio.absolute())]
        os.lseek(fd,0,os.SEEK_SET)
        with os.fdopen(os.dup(fd),'rb') as stream,wave.open(stream,'rb') as wav:
            if (wav.getnchannels(),wav.getsampwidth(),wav.getframerate())!=(1,2,16000):
                raise ValueError('Expected original mono 16 kHz PCM')
            left=int((args.start-origin)*16000);right=int((args.end-origin)*16000)
            wav.setpos(left);raw=wav.readframes(right-left)
            if len(raw)!=(right-left)*2:raise ValueError('Truncated original audio')
        with model_lock(args.model_path):
            identity=inspect_model(args.model_path)
            request=dict(token=args.token,audio_sha256=checksum,interval=[args.start,args.end],
                         model_sha256=identity['fingerprint'],policy=POLICY,language=args.language)
            name='asr-'+sha(encoded(request))+'.json'
            with journal(directory,create=True) as (guard,parent):
                try:record=load(parent,name)
                except FileNotFoundError:record=None
                if record is None:
                    check_cancel();begin=time.monotonic()
                    import sys
                    from preparation_control import run
                    request_file=None
                    with tempfile.TemporaryDirectory(prefix='semantic-asr-') as tmp:
                        request_file=Path(tmp)/'request.json'
                        excerpt=Path(tmp)/'audio.wav'
                        with wave.open(str(excerpt),'wb') as wav:
                            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(raw)
                        request_file.write_text(json.dumps(dict(audio=str(excerpt),origin=args.start,
                            start=args.start,end=args.end,model_path=str(args.model_path),language=args.language)))
                        result=run([sys.executable,'-B',str(Path(__file__)), '--decode',str(request_file)],
                                   check=True,capture_output=True,timeout=180)
                        secondary=json.loads(result.stdout)
                    record=dict(request,schema='independent_asr_v1',verified=False,
                        primary=[row for row in packet['speech'] if row['end']>args.start and row['start']<args.end],
                        secondary=secondary,elapsed=time.monotonic()-begin,
                        warning='Agreement is not semantic verification; retain both hypotheses')
                    check_record(record,args.token,dict(sha256=checksum),args.start,args.end)
                    if inspect_model(args.model_path)['fingerprint']!=identity['fingerprint']:
                        raise ValueError('Independent ASR model changed')
                    check_cancel()
                    save(guard,parent,name,record,check=fence.check)
                check_record(record,args.token,dict(sha256=checksum),args.start,args.end)
                check_cancel()
                fence.check()
        return dict(file=name,sha256=sha(encoded(record)),record=record)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course',type=Path,required=True)
    p.add_argument('--lesson',required=True)
    p.add_argument('--packet',required=True)
    p.add_argument('--token',required=True)
    p.add_argument('--core',type=float,nargs=2,required=True)
    p.add_argument('--start',type=float,required=True)
    p.add_argument('--end',type=float,required=True)
    p.add_argument('--model-path',type=Path,required=True)
    p.add_argument('--language',choices=('ru','en'),default=None)
    a=p.parse_args()
    from course import slug
    from source_integrity import digest
    slug(a.lesson);digest(a.packet);digest(a.token)
    from preparation_thermal import ACTIVE
    thermal=ACTIVE.set(True)
    try:
        check_cancel()
        print(json.dumps(recognize(a),ensure_ascii=False))
    finally:
        ACTIVE.reset(thermal)



def validate_indirect(diagnostic_id,item,counts,evidence):
    """Validate provenance and scope, never certify the meaning of model prose."""
    from source_integrity import digest
    from goal_preparation import text,valid_citation
    check=item['source_check']
    common={'finding','issue','observation','visual','quote','contradictions'}
    if set(check) not in (common|{'file','sha256'},common|{'parts'}):
        raise ValueError('Invalid indirect semantic check')
    if check['issue'] not in ('technical_term','negation','omission','contradiction','spelling','punctuation'):
        raise ValueError('Unknown semantic issue')
    if item['status']=='non_material' and check['issue'] not in ('spelling','punctuation'):
        raise ValueError('Substantial meaning cannot be dismissed as non-material')
    if check['contradictions']!=[]:
        raise ValueError('Unresolved substantial contradictions must block readiness')
    text(check['observation'],2000)
    citation=check['visual']
    if citation not in item['basis'] or not valid_citation(citation,counts,{'ocr'}):
        raise ValueError('Indirect check requires a cited OCR observation from an original frame')
    n=int(citation.partition(':')[2]);row=evidence['ocr_rows'][n]
    start,end=evidence['diagnostic_spans'][int(diagnostic_id.partition(':')[2])]
    if not start<=row['time']<=end:
        raise ValueError('Indirect visual evidence outside diagnostic interval')
    quote=text(check['quote'],2000)
    if quote not in row['text'] or quote not in check['observation']:
        raise ValueError('Indirect quotation must match the OCR and the observation')
    frames=[]
    for citation in item['basis']:
        if valid_citation(citation,counts,{'frames'}):
            selected=evidence['frame_rows'][int(citation.partition(':')[2])]
            if not start<=selected['approx_seconds']<=end:
                raise ValueError('Visual evidence outside diagnostic interval')
            frames.append(selected)
        elif valid_citation(citation,counts,{'ocr'}):
            line=evidence['ocr_rows'][int(citation.partition(':')[2])]
            if not start<=line['time']<=end:
                raise ValueError('Visual evidence outside diagnostic interval')
    if not any(frame['id']==row['frame'] and frame['approx_seconds']==row['time'] for frame in frames):
        raise ValueError('OCR origin belongs to a different original frame')
    validate_parts(check,evidence,start,end)
    # Keep uncertainty explicit even when the mentor reports corroboration.
    if 'indirect' not in check['observation'].casefold():
        raise ValueError('Observation must explicitly label indirect verification')

def validate_parts(check,evidence,start,end):
    """Verify a gap-free union of bounded receipts, not the truth of their text."""
    from source_integrity import digest
    from goal_preparation import text
    multipart='parts' in check
    parts=check['parts'] if multipart else [dict(file=check['file'],sha256=check['sha256'])]
    if not isinstance(parts,list) or not 1<=len(parts)<=128:
        raise ValueError('Indirect check requires 1 to 128 bounded parts')
    if not evidence['audio']:
        raise ValueError('Original audio unavailable')
    audio=evidence['audio'][0]
    covered=start;previous=-math.inf;seen=set()
    for part in parts:
        fields={'file','sha256','observation'} if multipart else {'file','sha256'}
        if not isinstance(part,dict) or set(part)!=fields:
            raise ValueError('Invalid independent ASR part')
        if multipart:
            text(part['observation'],2000)
        name=part['file']
        if not isinstance(name,str) or not name.startswith('asr-') or not name.endswith('.json'):
            raise ValueError('Invalid independent ASR receipt name')
        digest(name[4:-5]);digest(part['sha256'])
        if name in seen:
            raise ValueError('Duplicate independent ASR part')
        seen.add(name)
        with Reads() as reads:
            record,_=reads.json(evidence['directory']/'.lecture-understanding'/name)
        if sha(encoded(record))!=part['sha256']:
            raise ValueError('Independent ASR receipt changed')
        span=record.get('interval')
        if (not isinstance(span,list) or len(span)!=2 or
                not all(type(v) in (int,float) and math.isfinite(v) for v in span)):
            raise ValueError('Invalid independent ASR interval')
        left,right=span
        if not 0<=left<right or right-left>60:
            raise ValueError('Independent ASR part exceeds bounded interval')
        if 'coverage' in audio and not audio['coverage'][0]<=left<right<=audio['coverage'][1]:
            raise ValueError('Independent ASR part outside original audio')
        check_record(record,evidence['token'],audio,left,right)
        if left<previous or left>covered or right<=covered or left>=end:
            raise ValueError('Independent ASR parts do not cover diagnostic in order')
        previous=left;covered=right
    if covered<end:
        raise ValueError('Independent ASR parts do not cover diagnostic')


def decode(path):
    import numpy as np
    from faster_whisper import WhisperModel
    request=json.loads(Path(path).read_text())
    with wave.open(request['audio'],'rb') as wav:
        left=int((request['start']-request['origin'])*16000)
        right=int((request['end']-request['origin'])*16000)
        wav.setpos(left)
        pcm=np.frombuffer(wav.readframes(right-left),dtype='<i2').astype(np.float32)/32768
    model=WhisperModel(request['model_path'],device='cpu',compute_type='int8',
                      cpu_threads=2,local_files_only=True)
    segments,_=model.transcribe(pcm,language=request['language'],beam_size=5,
                               vad_filter=False,condition_on_previous_text=False)
    rows=[]
    for row in segments:
        a=max(request['start'],request['start']+row.start)
        b=min(request['end'],request['start']+row.end)
        if b<=a:raise ValueError('Independent segment outside PCM')
        rows.append(dict(start=a,end=b,text=row.text,avg_logprob=row.avg_logprob))
    print(json.dumps(rows,ensure_ascii=False))

if __name__=='__main__':
    import sys
    if len(sys.argv)==3 and sys.argv[1]=='--decode':decode(sys.argv[2])
    else:main()
