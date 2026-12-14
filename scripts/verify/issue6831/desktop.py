"""Check the status and transcription endpoints served by the actual Tauri release package."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib import error, request

kind = sys.argv[1]
work = Path(os.environ['RUNNER_TEMP'])/'probe'
app_arg = (work/'app.txt').read_text()
data_arg = work/{'legacy':'old','priority':'priority','fixed':'data'}[kind]
mac = sys.platform=='darwin'
windows = sys.platform=='win32'

app = Path(app_arg).resolve()
data = Path(data_arg).resolve()
evidence = Path('evidence') / kind
evidence.mkdir(exist_ok=True,parents=True)
if mac:
    limited = '/usr/bin:/bin:/usr/sbin:/sbin'
    assert platform.machine() == 'arm64'
    assert Path('/opt/homebrew/bin/ffmpeg').is_file()
    assert shutil.which('ffmpeg', path=limited) is None
    formula = '/opt/homebrew/opt/ffmpeg/bin'
    assert os.access(formula + '/ffmpeg',os.X_OK)
    if kind == 'priority':
        limited += ':/opt/homebrew/bin'
        assert shutil.which('ffmpeg',path=limited) == '/opt/homebrew/bin/ffmpeg'
else:
    limited = os.environ['PATH']
    if windows:
        limited = str(work/'bin') + os.pathsep + limited
    assert shutil.which('ffmpeg',path=limited)
assert not data.joinpath('runtime/shared/runtime.json').exists(), 'Must start cold'
sample = evidence.parent/'jfk.flac'
assert sample.read_bytes().startswith(b'fLaC')

def run(*args):
    return subprocess.check_output(args, text=True).strip()

def save(name, val):
    (evidence/f'{name}.json').write_text(json.dumps(val,indent=2)+'\n')

# Run the installed application through LaunchServices with a Finder-style PATH.
# Restrict what is inherited by the app; keep build credentials out of its environment.
app_env = {'PATH':limited, 'QWENPAW_WORKING_DIR':str(data),'XDG_CACHE_HOME':str(data.parent/'cache'),
           'QWENPAW_TELEMETRY_DISABLED':'1','NUMBA_CACHE_DIR':str(data.parent/'numba')}
if mac:
    subprocess.run(['/usr/bin/open','-n',str(app),*[part for k,v in app_env.items() for part in ('--env',f'{k}={v}')]],check=True)
else:
    child=subprocess.Popen([str(app)],env={**os.environ,**app_env},stdout=(work/'stdout.log').open('w'),stderr=(work/'stderr.log').open('w'))
runtime_file = data/'runtime/shared/runtime.json'
for _ in range(180):
    if runtime_file.exists():
        runtime = json.loads(runtime_file.read_text())
        port = int(runtime['port'])
        try:
            with request.urlopen(f'http://127.0.0.1:{port}/api/version',timeout=2) as res:
                if res.status==200: break
        except OSError:
            pass
    time.sleep(1)
else:
    raise RuntimeError('No ready shared desktop backend after cold start')
base=f'http://127.0.0.1:{port}/api/workspace/'
if mac:
    pid = run('/usr/sbin/lsof','-nP',f'-iTCP:{port}','-sTCP:LISTEN','-t').splitlines()[0]
    cmd_env=run('/bin/ps','eww','-p',pid,'-o','command=')
    path_match=re.search(r'(?:^|\s)PATH=(.*?)(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)',cmd_env)
    assert path_match, 'PATH not found for backend'
    backend_path=path_match.group(1)
    suffix = limited if kind=='priority' else limited + ':' + formula
    expected = str(app/'Contents/Resources/binaries/qwenpaw-backend') + ':' + suffix
    print('Backend PATH:',backend_path,flush=True)
    assert backend_path==expected,(backend_path,expected)
    ffmpeg=shutil.which('ffmpeg',path=backend_path)
    assert ffmpeg == ('/opt/homebrew/bin/ffmpeg' if kind=='priority' else formula + '/ffmpeg'),ffmpeg
else:
    assert child.poll() is None,child.returncode
    ffmpeg=shutil.which('ffmpeg',path=limited)
launch={'arch':platform.machine(),'os':platform.platform(),'app':app.name,'ffmpeg':ffmpeg,
    'ffmpeg_version':run(ffmpeg,'-version').splitlines()[0],
    'audio_sha256':hashlib.sha256(sample.read_bytes()).hexdigest()}
if mac:
    launch.update(inherited_path=limited,backend_path=backend_path)
print('Cold start:',launch,flush=True)
save('launch',launch)

def api(name,method='GET',payload=None):
    headers={}
    if payload is not None:
        payload=json.dumps(payload).encode()
        headers['Content-Type']='application/json'
    req=request.Request(base+name,data=payload,method=method,headers=headers)
    with request.urlopen(req,timeout=120) as resp:
        return json.load(resp)

initial=api('local-whisper-status')
save('initial', initial)
assert initial['ffmpeg_installed'],initial
api('transcription-provider-type','PUT',{'transcription_provider_type':'local_whisper'})
if kind=='legacy':
    old_file = data/'plugins/local-whisper/plugin.py'
    assert old_file.exists()
    print('Expect activation of 1.0.0 on startup, without installation or repair.',flush=True)
else:
    deadline = time.monotonic() + 240
    while True:
        try:
            api('local-whisper-install','POST')
            break
        except error.HTTPError as exc:
            detail = json.loads(exc.read())['detail']
            if exc.code != 503 or detail != 'Backend is still starting; retry shortly' or time.monotonic() >= deadline:
                raise RuntimeError(f'Install returned HTTP {exc.code}: {detail}') from exc
            time.sleep(2)
for _ in range(90):
    state=api('local-whisper-status')
    save('settings', state)
    if state.get('state') in {'failed','needs_confirmation'}:
        raise RuntimeError('Unexpected installation state: '+str(state))
    if state.get('plugin_status')=='active' and state.get('whisper_installed') and state['state'] != 'installing': break
    if state.get('error') and state['state'] == 'missing':
        raise RuntimeError('Plugin installation failed: '+str(state))
    time.sleep(2)
else: raise RuntimeError('Local Whisper plugin not ready: '+str(state))
assert state['ffmpeg_installed'],state
assert state['available'] and state['state']=='ready',state
manifest = data/'plugins/local-whisper/plugin.json'
assert manifest.is_file(), str(manifest)
version = json.loads(manifest.read_text())['version']
print('Plugin version:',version,'Status:',state['state'], 'available:',state['available'],flush=True)
assert version=='1.0.0',version
digest=hashlib.sha256((manifest.parent/'plugin.py').read_bytes().replace(b'\r\n',b'\n')).hexdigest()
print("plugin.py sha256",digest,flush=True)
assert digest=='c0fd8c78275e6cff6187338b94323e3beedc8a5f1df4f313bb2c9adfc21548f6'
result=subprocess.run(['curl.exe' if windows else '/usr/bin/curl','--silent','--show-error','--max-time','240','--output',str(evidence/'response.json'),
          '--write-out','%{http_code}','--form',f'file=@{sample};type=audio/flac',base+'transcribe'],capture_output=True,text=True,check=True)
code=int(result.stdout)
response=json.loads((evidence/'response.json').read_text())
print('Transcription',code,response,flush=True)
if code!=200:
    for log in (data/'desktop.log',work/'stderr.log',data/'runtime/shared/launcher.log'):
        if log.is_file():
            lines=log.read_text(encoding='utf8',errors='replace').splitlines()[-400:]
            for line in lines:
                if any(word in line.lower() for word in ['transcription local_whisper','importerror:', 'oserror:', 'ffmpeg is not installed','runtimeerror:']):
                    print(line[:440],flush=True)
save('result',{'plugin':version,'plugin_sha256':digest,'kind':kind,'http':code,'body':response})
assert code==200 and 'your country can do for you' in response['text'].lower(), response
