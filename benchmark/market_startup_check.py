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
    hubs,release,core,custom,general,ready_for_core=[asyncio.Event() for _ in range(6)]
    original=PluginLoader.load_all_plugins
    calls=[]
    async def load(loader,*args,**kwargs):
        if kwargs.get('types')==['hub']:
            assert 'markets' in kwargs['capabilities']
            calls.append('hub')
            hubs.set()
            await release.wait()
            if case=='failed':raise RuntimeError('simulated marketplace boot failure')
        elif kwargs.get('types') is None:
            calls.append('general')
            general.set()
            if case not in ('normal','disabled'):
                await asyncio.Event().wait()
        return await original(loader,*args,**kwargs)
    async def agents(registry,on_core_ready,startup_display):
        ready_for_core.set()
        await core.wait()
        if case=='disabled': return {}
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
            if case in ('early','disabled'):
                queries.append(request())
                await asyncio.wait_for(app.state.market_requested.wait(),5)
                assert not queries[0].done() and not calls
            core.set()
            if case!='disabled':
                await asyncio.wait_for(app.state.startup_ready.wait(),5)
            if case in ('normal','disabled'):
                await asyncio.sleep(.1)
                assert 'hub' not in calls
                custom.set()
                await asyncio.wait_for(app.state.market_ready.wait(),30)
                assert calls==['general'],calls
                assert not app.state.market_startup_failed
                assert expected <= {r.key for r in await request()}
                for t in queries:assert expected <= {r.key for r in await t}
            else:
                if case=='disconnect':
                    await disconnect('/api/skills/hub/install/start')
                    await disconnect('/api/skills/pool/import')
                if case=='late':
                    await asyncio.sleep(.1)
                    assert not calls
                queries.extend(request() for _ in range(4))
                await asyncio.wait_for(hubs.wait(),5)
                await asyncio.sleep(.05)
                assert all(not q.done() for q in queries)
                assert calls==['hub'] and not app.state.market_ready.is_set()
                release.set()
                await asyncio.wait_for(app.state.market_ready.wait(),30)
                assert app.state.market_startup_failed == (case=='failed')
                for q in queries:
                    if case!='failed':
                        assert expected <= {r.key for r in await q}
                    else:
                        try:await q
                        except HTTPException as exc:assert exc.status_code==503
                        else:raise AssertionError('failure not propagated')
                assert not general.is_set()
                custom.set()
                await asyncio.wait_for(general.wait(),10)
                assert calls==['hub','general'],calls
            assert not skills._hub_install_tasks
            install.assert_not_awaited()
            pool.assert_not_awaited()
            print('MARKET_GATE_OK',case,calls,flush=True)
asyncio.run(run(sys.argv[1]))
