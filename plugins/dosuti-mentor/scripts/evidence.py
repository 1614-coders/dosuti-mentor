"""Selective material evidence reads; no progress/Goals writes or execution."""
import argparse,json,sys,sqlite3
from pathlib import Path
from evidence_store import open_catalog
from evidence_layer import encoded

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course',type=Path,required=True);p.add_argument('--lesson',required=True)
    p.add_argument('--start',type=float,required=True);p.add_argument('--end',type=float,required=True)
    p.add_argument('--ocr-key',action='append',default=[])
    p.add_argument('--relations');p.add_argument('--edge-after',default='');p.add_argument('--token');p.add_argument('--record');p.add_argument('--object');p.add_argument('--source')
    p.add_argument('--offset',type=int,default=0);p.add_argument('--size',type=int,default=32768)
    p.add_argument('--kind');p.add_argument('--after',type=int);p.add_argument('--limit',type=int,default=50)
    p.add_argument('--budget',type=int,default=65536);p.add_argument('--known-object',action='append',default=[])
    p.add_argument('--rebuild',action='store_true',help='Rebuild a known private projection from verified inputs')
    a=p.parse_args()
    try:
        if a.rebuild and (a.token is not None or a.after is not None or a.record or a.object
                          or a.source or a.relations or a.offset or a.edge_after):
            raise ValueError('Rebuild requires a fresh initial request')
        if sum(x is not None for x in (a.record,a.object,a.source,a.relations))>1:raise ValueError('Choose one evidence lookup')
        if any(x is not None for x in (a.record,a.object,a.source,a.relations)) and not a.token:raise ValueError('Detail requires the projection snapshot token')
        if (a.after is not None or a.edge_after or a.offset) and not a.token:
            raise ValueError('Continuation requires the original snapshot token')
        with open_catalog(a.course,a.lesson,start=a.start,end=a.end,ocr_keys=a.ocr_key,rebuild=a.rebuild) as catalog:
            token=a.token or catalog.seal()
            if a.relations:value=catalog.relations(token,a.relations,after=a.edge_after,limit=a.limit,budget=a.budget)
            elif a.record:value=catalog.resolve(token,a.record,budget=a.budget)
            elif a.object:value=catalog.object_chunk(token,a.object,a.offset,a.size)
            elif a.source:value=catalog.source_info(token,a.source)
            else:
                if not 512<=a.budget<=262144:raise ValueError('Invalid evidence page budget')
                value=catalog.query(token,kind=a.kind,start=a.start,end=a.end,after=a.after or 0,
                                    limit=a.limit,budget=max(512,a.budget-1),known_objects=a.known_object)
            wire=encoded(value)+b'\n'
            if len(wire)>a.budget:raise ValueError('Evidence response exceeds byte budget')
        sys.stdout.buffer.write(wire)
        return 0
    except (ValueError,OSError,MemoryError,KeyError,TypeError,sqlite3.Error) as error:
        print(json.dumps(dict(error='evidence_read_failed',cause=type(error).__name__,message=str(error),saved=False),ensure_ascii=False),file=sys.stderr)
        return 2
if __name__=='__main__':raise SystemExit(main())
