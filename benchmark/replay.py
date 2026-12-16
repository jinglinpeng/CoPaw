"""Runner-only what-if measurements. Never edit the bundled application."""
from pathlib import Path
from collections import Counter
from functools import lru_cache
from statistics import median
import ast, hashlib, json, os, platform, subprocess, sys, time

app = Path(os.environ['PROBE_APP'])
base = {'Darwin':app.parents[1]/'Resources','Linux':Path('/usr/lib/QwenPaw Desktop'),'Windows':app.parent}[platform.system()].resolve()
binary = base/'binaries/qwenpaw-backend'/('qwenpaw-backend.exe' if os.name=='nt' else 'qwenpaw-backend')
frozen = binary.parent/'_internal'
manifest = json.loads((base/'binaries/channel-runtime/runtime.json').read_text(encoding='utf-8'))
runtime = (base/manifest['python_executable']).resolve()
assert runtime.is_relative_to(base) and runtime.is_file()
out = Path('native-results')
out.mkdir(exist_ok=True)
data = out/'replay.json'
if len(sys.argv)==1:
    from PyInstaller.archive.readers import CArchiveReader
    lines=next(Path('prior').rglob('trace-A-imports.tsv')).read_text(encoding='utf-8').splitlines()
    loads = [x.split('\t') for x in lines[2:]]
    totals = Counter()
    for name,own,total in loads: totals[name.split('.')[0]]+=int(own)
    print('IMPORTS',lines[:2], 'self_ms',[(k, round(v/1e6,1)) for k,v in totals.most_common(16)])
    print('OWN',[(k,round(int(v)/1e6,1)) for k,v,t in loads[:12]])
    a = CArchiveReader(str(binary))
    pyz = a.open_embedded_archive(next(x for x in a.toc if x.lower().endswith('.pyz')))
    modules = [(name,pyz.toc[name][0]) for name,_,_ in loads if name in pyz.toc and pyz.toc[name][0] in (0,1)]
    print('ORIGINS',len(loads),len(modules),frozen.is_dir(),manifest['python']['version'])
    assert frozen.is_dir() and len(modules)>700
    data.write_text(json.dumps(modules),encoding='utf-8')
    proc=subprocess.run([str(runtime),'-I','-S','-u',__file__,'child'])
    if proc.returncode:
        print('Runner interpreter fallback',proc.returncode)
        subprocess.run([sys.executable,'-I','-S','-u',__file__,'child'],check=True)
    sys.exit(0)

print('REPLAY_PY',sys.version,sys.executable)
def extract(filename,*names):
    tree=ast.parse((Path('src/qwenpaw/plugins')/filename).read_text(encoding='utf-8'))
    tree.body=[n for n in tree.body if getattr(n,'name',None) in names]
    assert len(tree.body)==len(names)
    exec(compile(tree,filename,'exec'),globals())
extract('python_backend.py','_PathResolver','_host_file_witness')
extract('channel_bootstrap.py','_bundle_dependency_fingerprint','dependency_metadata_identity')
rows=[]
for name,pkg in json.loads(data.read_text(encoding='utf-8')):
    path=frozen.joinpath(*name.split('.'))
    src=path/'__init__.py' if pkg else path.with_suffix('.py')
    rows.append((str(src),(str(path),) if pkg else ()))
print('TREE',len(rows),'missing',sum(not Path(src).exists() for src,loc in rows),'parents',len({os.path.dirname(p) for p,_ in rows}))

def resolve(faster):
    old=_PathResolver()
    dirs={}
    def one(p):
        # Only synthetic frozen origins; existing entries including leaf links use the original resolver.
        if faster:
            try: p.lstat()
            except FileNotFoundError:
                parent=p.parent
                if parent not in dirs: dirs[parent]=parent.resolve()
                return str(dirs[parent]/p.name)
        return old(p)
    return [one(Path(src)) for src,loc in rows]

def witness(faster):
    parents={}
    def one(value):
        p=Path(value)
        if p.exists():return _host_file_witness(value)[0]
        # Experiment assumes a stable bundle for one pass and no concurrent path changes.
        if p.parent not in parents:parents[p.parent]=_host_file_witness(p.parent)[0]
        return parents[p.parent]
    if faster: return [tuple(one(x) for x in dict.fromkeys((src,*loc))) for src,loc in rows]
    return [_host_file_witness(src,loc) for src,loc in rows]

def measure(tag,fn):
    def timed(flag):
        t=time.perf_counter()
        res=fn(flag)
        return res,round((time.perf_counter()-t)*1000,2)
    orig,initial=timed(False)
    candidate,c1=timed(True)
    diff=sum(x!=y for x,y in zip(orig,candidate))
    if diff:print('MISMATCH',tag,diff,next((x,y) for x,y in zip(orig,candidate) if x!=y))
    trials=[]
    for i in range(8):
        d={}
        for opt in ((False,True) if i%2==0 else (True,False)):
            result,ms=timed(opt)
            assert result==(candidate if opt else orig)
            d[opt]=ms
        trials.append([d[False],d[True]])
    print('PAIRS',tag,json.dumps(dict(initial=initial,baseline=median(x for x,y in trials),changed=median(y for x,y in trials),
            delta=median(x-y for x,y in trials),win=sum(x>y for x,y in trials),diff=diff,pairs=trials)))
    return orig

sites=[(base/p).resolve() for p in manifest['dependency_paths']]
major,minor=manifest['python']['version'][:2]
extra=runtime.parent/'Lib/site-packages' if os.name=='nt' else runtime.parent.parent/f'lib/python{major}.{minor}/site-packages'
if extra.is_dir() and extra.resolve() not in sites:sites.append(extra.resolve())
assert all(p.is_relative_to(base) and p.is_dir() for p in sites)
print('SITES',[(str(p.relative_to(base)),len(list(p.glob('*.dist-info')))) for p in sites])
def fingerprints(uncached):
    if uncached:_bundle_dependency_fingerprint.cache_clear()
    return [dependency_metadata_identity(sites,'immutable')]
measure('metadata-hash-cache-vs-full',fingerprints)
print('CACHE',_bundle_dependency_fingerprint.cache_info())
measure('resolve',resolve)
ref=measure('witness',witness)
print('WITNESSES',len({w[0] for group in ref for w in group}),Counter(w[0] for group in ref for w in group).most_common(3))
