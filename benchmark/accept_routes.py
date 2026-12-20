import sys
from qwenpaw.app._app import app
from starlette.routing import Match, compile_path
from pathlib import Path
import fastapi, json, os, re, hashlib
def name(item):
    if item is None:
        return None
    return getattr(item,'__module__','')+'.'+getattr(item,'__qualname__',type(item).__qualname__)
def walk(router, prefix=''):
    for r in router.routes:
        if getattr(r,'original_router',None) is not None:
            yield from walk(r.original_router,prefix+r.include_context.prefix)
        elif hasattr(r,'path'):
            yield prefix+r.path,sorted(getattr(r,'methods',()) or ()),str(getattr(r,'name',None)),name(getattr(r,'endpoint',None))
routes=list(walk(app.router))
paths={'/api/not-present','/api/auth/status','/api/skills','/api/agents/default/tools','/api/agents/default/chats','/api/console/chat','/api/tool-calls','/api/loops','/api/version','/api/healthz','/api/coding-mode'}
for path,_,_,_ in routes:
    for test in ('42','sample'):
        paths.add(re.sub(r'\{([^}]+)\}',lambda m:'0a000000-0000-0000-0000-000000000001' if ':uuid' in m[1] else test,path))
def first(method,path):
    scope={'type':'websocket' if method=='WS' else 'http','path':path,'method':method,'headers':[],'app':app,'root_path':'','query_string':b''}
    partial=None
    for r in app.router.routes:
        match, child=r.matches(scope)
        if match!=Match.NONE:
            selected=r
            while hasattr(selected,'original_router'):
                nested,child,selected,context=selected._match(scope)
                assert nested==match,(method,path,nested,match)
            item=[str(match),name(child.get('endpoint') or getattr(selected,'endpoint',None)),getattr(selected,'name',None)]
            if match==Match.FULL:return item
            if partial is None:partial=item
    return partial
answers={m+' '+p:first(m,p) for p in sorted(paths) for m in ('GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS','WS')}
print("MATCHES",len(routes),len(answers),answers['GET /api/auth/status'],flush=True)
assert len(routes)>500 and len(answers)>4000 and answers['GET /api/auth/status'][1]
encoded=lambda x:json.dumps(x,sort_keys=True,ensure_ascii=True,separators=(',',':'))
schema=app.openapi()
print('ROUTES',fastapi.__version__,len(routes),len(paths),len(answers),'OpenAPI',len(schema['paths']),'auth',answers['GET /api/auth/status'],flush=True)
data={'matches':answers,'routes':sorted(routes,key=encoded),'openapi':schema}
for key,val in data.items():print('HASH',key,hashlib.sha256(encoded(val).encode()).hexdigest())

target=Path(sys.argv[1])
if target.exists():
    old=json.loads(target.read_text())
    changed=[k for k in set(answers)|set(old["matches"]) if answers.get(k)!=old["matches"].get(k)]
    print("CHANGED_HANDLERS",len(changed),sorted(changed)[:10])
    def diff(x,y,name):
        if isinstance(x,dict) and isinstance(y,dict):
            for k in sorted(set(x)|set(y)):
                diff(x.get(k),y.get(k),name+"/"+k)
        elif isinstance(x,list) and isinstance(y,list) and len(x)==len(y):
            for i,(a,b) in enumerate(zip(x,y)):
                diff(a,b,name+"/"+str(i))
        elif x!=y:
            print("DIFF",name,str(x)[:120],str(y)[:120])
    diff(old,json.loads(encoded(data)),"")
    assert old==json.loads(encoded(data))
    print("IDENTICAL_API_AND_MATCHES")
else:
    target.write_text(encoded(data))
    if target.name=="baseline-776.json":
        alt=json.loads(target.with_name("baseline-0.json").read_text())
        varying=[k for k,p in schema['paths'].items() if p!=alt["openapi"]["paths"].get(k)]
        print("UNMODIFIED_ACROSS_SEEDS",len(varying),sorted(varying)[:12],alt["matches"]==answers)
