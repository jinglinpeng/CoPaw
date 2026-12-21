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
    hubs,release,custom,general=[asyncio.Event() for _ in range(4)]
    original=PluginLoader.load_all_plugins
    async def load(loader,*args,**kwargs):
        if kwargs.get('types')==['hub']:
            assert 'markets' in kwargs['capabilities']
            hubs.set()
            await release.wait()
            if case=='failed':raise RuntimeError('simulated marketplace boot failure')
        elif kwargs.get('types') is None:
            general.set()
            await asyncio.Event().wait()
        return await original(loader,*args,**kwargs)
    async def agents(registry,on_core_ready,startup_display):
        if case=='disabled': return {}
        on_core_ready({'default':True})
        await custom.wait()
        return {'default':True}
    with patch.object(WorkspaceRegistry,'start_all_configured_agents',agents), patch.object(PluginLoader,'load_all_plugins',load), patch.object(skills,'_run_hub_install_task',new_callable=AsyncMock) as install, patch.object(skills,'import_pool_skill_from_hub',new_callable=AsyncMock) as pool:
        async with lifespan(app):
            await asyncio.wait_for(hubs.wait(),40)
            assert not app.state.market_ready.is_set()
            if case=='slow':
                await disconnect('/api/skills/hub/install/start')
                await disconnect('/api/skills/pool/import')
            release.set()
            await asyncio.wait_for(app.state.market_ready.wait(),30)
            assert app.state.market_startup_failed == (case=='failed')
            if case!='failed':
                keys={r.key for r in await get_market_providers(Request({'type':'http','app':app}))}
                assert {'qwenpaw','modelscope','aliyun','clawhub'} <= keys,keys
            if case!='disabled':assert not general.is_set()
            custom.set()
            await asyncio.wait_for(general.wait(),10)
            assert not skills._hub_install_tasks
            install.assert_not_awaited()
            pool.assert_not_awaited()
            print('MARKET_GATE_OK',case,flush=True)
asyncio.run(run(sys.argv[1]))
