"""Replay measure() without launching another desktop or changing original records."""
import contextlib,io,json
from pathlib import Path
src=Path('benchmark/native_runner.py').read_text(encoding='utf8')
fn=src[src.index('def measure(i,v,kind):'):src.index('def run(i,v,kind):')]
def problem(label,key,value):
    raise AssertionError([label,key,value])
ENV={}
RUNTIME=Path('no-runtime-in-replay')
def restore():pass
def configure(*a):pass
def window(*a,**kw):return sample['times'],None
def read_last():return sample
def key(r):return (r['kind'],r['i'],r['arm'])
exec(compile(fn,'benchmark/native_runner.py','exec'))
sources=sorted(Path('original').glob('stage-study-*/cold.jsonl'))
assert len(sources)==6,len(sources)
errors=[]
for path in sources:
    p=path.parent
    OUT=Path('checked')/p.name
    OUT.mkdir(parents=True)
    rows=[]
    orig=[json.loads(line) for line in path.read_text(encoding='utf8').splitlines() if line]
    source={key(r):r for r in orig}
    assert len(source)==len(orig)==(25 if '-io-' in p.name else 21)
    entries=[json.loads(line) for line in (p/'samples.jsonl').read_text(encoding='utf8').splitlines() if line]
    by_label={a['label']:a for a in entries}
    for raw in orig:
        kind,i,v=key(raw)
        sample=by_label[f'{kind}-{i}-{v}']
        with contextlib.redirect_stdout(io.StringIO()):measure(i,v,kind)
        fixed=rows[-1]
        assert fixed.keys()==raw.keys()
        diff={k:[raw[k],fixed[k]] for k in fixed if k not in ('lateAio','firstUse') and raw[k]!=fixed[k]}
        if diff:
            print('DIFFERENCE',p.name,sample['label'],diff)
            errors.append(sample['label'])
        assert fixed['firstUse']>0 and fixed['lateAio']==int('U' not in v)
        assert fixed['requests']==1 and fixed['correctModel'] and fixed['httpErrors']==0
        assert fixed['ckInit']==int(kind!='existing')
        assert fixed['postModel']==fixed['model']-fixed['post']
        assert fixed['reply']>=fixed['model'] and fixed['post']<=fixed['at_lease']
        spans=sample['python']
        assert len([k for k in spans if k.startswith('firstUse:')])==1
        assert len([k for k in spans if k.startswith('lateState:')])==1
        print("AUX",p.name,sample['label'],fixed['firstUse'],fixed['lateAio'])
    print("CHECKED",p.name,len(rows),"all fields independently replayed",len(rows[0])-2,"unchanged")
assert not errors,errors
