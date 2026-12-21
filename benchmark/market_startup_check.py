"""Fork-only smoke checks of market readiness and HTTP disconnect boundaries."""
import asyncio
import json
import sys
from unittest.mock import AsyncMock, patch

from qwenpaw.app._app import app, lifespan
from qwenpaw.app.workspace_registry import WorkspaceRegistry
from qwenpaw.app.routers import skills
from qwenpaw.app.routers.market import get_market_providers
from qwenpaw.plugins.loader import PluginLoader
from starlette.requests import Request

async def disconnect(path):
    events=asyncio.Queue()
    waiting=asyncio.Event()
    async def receive():
        if events.empty(): waiting.set()
        return await events.get()
    async def send(message):
        pass
    body=json.dumps({'provider_key':'qwenpaw','bundle_url':'https://example.invalid/skill'}).encode()
    request={'type':'http','method':'POST','path':path,'root_path':'','http_version':'1.1',
             'headers':[(b'content-type',b'application/json'),(b'host',b'127.0.0.1')],'client':('127.0.0.1',12345),
             'query_string':b'', 'scheme':'http','server':('127.0.0.1',8088),'asgi':{'version':'3.0','spec_version':'2.3'}}
    events.put_nowait({'type':'http.request','body':body,'more_body':False})
    task=asyncio.create_task(app(request,receive,send))
    await asyncio.wait_for(waiting.wait(),5)
    assert not task.done()
    events.put_nowait({'type':'http.disconnect'})
    await asyncio.wait_for(task,5)
    print('DISCONNECTED_BEFORE_REGISTRATION',path,flush=True)

async def run(case):
    from fastapi import HTTPException
    core,custom,general,release,ready_for_core = [asyncio.Event() for _ in range(5)]
    original=PluginLoader.load_all_plugins
    calls=[]
    async def load(loader,*args,**kwargs):
        kinds=kwargs.get('types')
        if 'hub' in (kinds or ()) or 'markets' in (kwargs.get('capabilities') or ()):
            calls.append('early')
        if kinds is None:
            calls.append('general')
            general.set()
            await release.wait()
            if case=='failed':
                raise RuntimeError('simulated phase two failure')
        return await original(loader,*args,**kwargs)
    async def agents(registry,on_core_ready,startup_display):
        ready_for_core.set()
        await core.wait()
        if case=='disabled':return {}
        on_core_ready({'default':True})
        await custom.wait()
        return {'default':True}
    def request():
        return asyncio.create_task(get_market_providers(Request({'type':'http','app':app})))
    expected={'qwenpaw','modelscope','aliyun','clawhub'}
    with patch.object(WorkspaceRegistry,'start_all_configured_agents',agents), patch.object(PluginLoader,'load_all_plugins',load), patch.object(skills,'_run_hub_install_task',new_callable=AsyncMock) as install, patch.object(skills,'import_pool_skill_from_hub',new_callable=AsyncMock) as pool:
        async with lifespan(app):
            await asyncio.wait_for(ready_for_core.wait(),40)
            queries=[]
            if case in ('early','disabled','failed'):
                queries.extend(request() for _ in range(4))
                await asyncio.sleep(.05)
                assert not calls and all(not t.done() for t in queries)
            core.set()
            if case!='disabled':
                await asyncio.wait_for(app.state.startup_ready.wait(),5)
                if case=='disconnect':
                    await disconnect('/api/skills/hub/install/start')
                    await disconnect('/api/skills/pool/import')
                if case=='late':
                    queries.extend(request() for _ in range(4))
                await asyncio.sleep(.1)
                assert not calls and not app.state.market_ready.is_set()
                assert all(not t.done() for t in queries)
            custom.set()
            await asyncio.wait_for(general.wait(),10)
            if case=='during':
                queries.extend(request() for _ in range(4))
            await asyncio.sleep(.05)
            assert not app.state.market_ready.is_set() and all(not t.done() for t in queries)
            release.set()
            await asyncio.wait_for(app.state.market_ready.wait(),40)
            assert app.state.market_startup_failed == (case=='failed')
            for t in queries+[request()]:
                try:
                    rows=await asyncio.wait_for(t,5)
                except HTTPException as exc:
                    assert case=='failed' and exc.status_code==503
                else:
                    assert case!='failed' and expected <= {r.key for r in rows}
            assert calls==['general'],calls
            assert not skills._hub_install_tasks
            install.assert_not_awaited()
            pool.assert_not_awaited()
            print('MARKET_GATE_OK',case,calls,flush=True)
asyncio.run(run(sys.argv[1]))
