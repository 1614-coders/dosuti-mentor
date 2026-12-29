"""Publish bounded Vision candidates for verified frame occurrences."""
from collections import OrderedDict, defaultdict
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import uuid

from evidence_intake import Reads, asset, read_ocr_review
from evidence_layer import Conflict, MAX_SOURCES, sha
from native_cache import executable
from preparation_control import check_cancel, run
from safe_zip_import import new_file
from screen_ocr import engine, MAX_OUTPUT, observations, SCHEMA, signature, vision_lines

BATCH = 8
CACHE_IMAGES = 32


def evidence_groups(directory,keys,base_sources):
    capacity = MAX_SOURCES - base_sources
    groups = [[]]
    used = 0
    with Reads() as reads:
        for key in sorted(set(keys)):
            check_cancel()
            review,_ = read_ocr_review(reads,directory,key)
            cost = 1 + (review is not None)
            if cost > capacity:
                raise Conflict('OCR candidate and review cannot fit with existing evidence sources')
            if used + cost > capacity:
                groups.append([])
                used = 0
            groups[-1].append(key)
            used += cost
    return groups


def publish(fd, directory, name, candidate):
    staging = '.ocr-'+uuid.uuid4().hex
    with os.fdopen(new_file(fd,staging),'wb') as stream:
        raw = json.dumps(candidate,ensure_ascii=False,allow_nan=False).encode()
        if len(raw) > MAX_OUTPUT:
            raise ValueError('OCR candidate exceeds the output bound')
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    # No replacement, including when a manual OCR CLI wins the same key.
    try:
        try:
            os.link(staging,name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        os.unlink(staging,dir_fd=fd)
    return directory/name


def cached(reads, path, body):
    try:
        value, _ = reads.json(path)
    except FileNotFoundError:
        return None
    content = {k:v for k,v in value.items() if k!='sha256'}
    if content.keys() != (body | {'lines':[]}).keys() or any(content[k]!=v for k,v in body.items()):
        raise ValueError('OCR candidate binding changed')
    if signature(content) != value.get('sha256'):
        raise ValueError('OCR candidate content changed')
    return observations(content['lines'])


def recognize(binary, requests):
    with tempfile.TemporaryDirectory(prefix='lecture-vision-') as tmp:
        folder=Path(tmp)
        inputs=[]
        for key,image in requests.items():
            path=folder/(key+'.jpg')
            path.write_bytes(image)
            inputs.append(dict(id=key,path=str(path)))
        request = folder/'input.json'
        request.write_text(json.dumps(inputs))
        result = run([str(binary),str(request)],check=True,capture_output=True,timeout=60)
        outputs = json.loads(result.stdout)
        if not isinstance(outputs,list) or len(outputs)!=len(inputs) or {v['id'] for v in outputs}!=requests.keys():
            raise ValueError('Unexpected Vision batch response')
        return {v['id']:v for v in outputs}


def collect(args, directory, results):
    """The range lock serializes callers. Read-only inspection never runs Vision."""
    by_window, gaps, failures, recent = defaultdict(list), [], [], OrderedDict()
    identity = engine()
    path = directory/'evidence'/'ocr'
    with ExitStack() as stack:
        binary = None
        for n, (span, settings, _, fragment) in enumerate(results):
            if fragment is None:
                continue
            with Reads() as reads:
                folder = Path(fragment['folder'])
                if folder.parent != directory/'prepared':
                    raise ValueError('Invalid OCR preparation directory')
                packet,_ = reads.json(folder/'tutor_packet.json', fragment['packet_sha256'])
                manifest,_ = reads.json(folder/'manifest.json')
                gaps.extend(packet.get('visual_gaps', []))
                prefix = 'p'+sha(folder.relative_to(directory).as_posix().encode())[:16]
                keys = []
                for frame in packet['frames']:
                    image_hash=manifest['evidence_sha256'][frame['file']]
                    binding=dict(lesson=directory.name,video_sha256=settings['source_sha256'],
                        frame_id=prefix+':'+frame['id'],frame_sha256=image_hash,frame_seconds=frame['approx_seconds'])
                    body=dict(schema=SCHEMA,binding=binding,region=None,engine=identity,
                              verification='ocr_candidate_only')
                    key=signature(dict(binding=binding,region=None,engine=identity))
                    keys.append((frame,key,body))
                for i in range(0,len(keys),BATCH):
                    check_cancel()
                    pending, images = [], {}
                    with Reads() as evidence:
                        for frame,key,body in keys[i:i+BATCH]:
                            target=path/(key+'.json')
                            lines=cached(evidence,target,body)
                            if lines is not None:
                                by_window[n].append(key)
                                continue
                            digest=body['binding']['frame_sha256']
                            if args.inspect:
                                failures.append(dict(time=frame['approx_seconds'],sha256=digest,reason='missing_ocr_candidate'))
                                continue
                            raw=evidence.read(asset(folder,frame['file']), expected=digest)
                            if digest not in recent:
                                images[digest]=raw
                            pending.append((key,body))
                        if images:
                            if binary is None:
                                source=Path(__file__).parent/'native/vision.swift'
                                binary=stack.enter_context(executable(source))
                            outputs=recognize(binary,images)
                            for digest,value in outputs.items():
                                if value.get('error'):
                                    recent[digest]=(None,value['error'])
                                else:
                                    try:
                                        lines,_ = vision_lines(value['lines'])
                                    except ValueError as exc:
                                        recent[digest]=(None,str(exc))
                                    else:
                                        recent[digest]=(lines,None)
                        if pending:
                            if engine()!=identity:
                                raise ValueError('OCR engine changed during preparation')
                            fd=evidence.guard.pin(directory)
                            for component in ('evidence','ocr'):
                                fd=evidence.guard.open(fd,component,create=True)
                            for key,body in pending:
                                digest=body['binding']['frame_sha256']
                                lines, error=recent[digest]
                                recent.move_to_end(digest)
                                if error is not None:
                                    failures.append(dict(time=body['binding']['frame_seconds'],sha256=digest,reason=error))
                                    continue
                                content=dict(body,lines=lines)
                                evidence.guard.check()
                                target=publish(fd,path,key+'.json',dict(content,sha256=signature(content)))
                                if cached(evidence,target,body)!=lines:
                                    raise ValueError('Concurrent OCR result differs')
                                by_window[n].append(key)
                        while len(recent)>CACHE_IMAGES:
                            recent.popitem(last=False)
    return dict(by_window), gaps, failures
