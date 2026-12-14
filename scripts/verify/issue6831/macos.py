"""Check the status and transcription endpoints served by the actual macOS .app."""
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

kind, app_arg, data_arg = sys.argv[1:]
app = Path(app_arg).resolve()
data = Path(data_arg).resolve()
evidence = Path('evidence') / kind
evidence.mkdir(exist_ok=True,parents=True)
limited = '/usr/bin:/bin:/usr/sbin:/sbin'
assert platform.machine() == 'arm64'
assert Path('/opt/homebrew/bin/ffmpeg').is_file()
assert shutil.which('ffmpeg', path=limited) is None
ffmpeg_bin = Path('/opt/homebrew/opt/ffmpeg/bin')
if kind=='single':
    import tempfile
    tmp = tempfile.TemporaryDirectory(prefix='qwenpaw-ffmpeg-')
    ffmpeg_bin = Path(tmp.name)
    assert not ffmpeg_bin.stat().st_mode & 0o077
    (ffmpeg_bin/'ffmpeg').symlink_to('/opt/homebrew/bin/ffmpeg')
if kind in ('single','keg'):
    assert ffmpeg_bin.joinpath('ffmpeg').samefile('/opt/homebrew/bin/ffmpeg')
    limited += ':' + str(ffmpeg_bin)
    print('Tools inside appended directory:',sorted(x.name for x in ffmpeg_bin.iterdir()),flush=True)
    if kind=='single':
        assert shutil.which('ffprobe',path=limited) is None
        assert shutil.which('ffplay',path=limited) is None
        assert shutil.which('brew',path=limited) is None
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
subprocess.run(['/usr/bin/open','-n',str(app),*[part for k,v in app_env.items() for part in ('--env',f'{k}={v}')]],check=True)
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
# Look up the listening backend. Never print its complete environment.
pids = run('/usr/sbin/lsof','-nP',f'-iTCP:{port}','-sTCP:LISTEN','-t').splitlines()
backend_pid=pids[0]
cmd_env=run('/bin/ps','eww','-p',backend_pid,'-o','command=')
path_match=re.search(r'(?:^|\s)PATH=(.*?)(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)',cmd_env)
assert path_match, 'PATH not found for backend'
backend_path=path_match.group(1)
assert '/opt/homebrew/bin' not in backend_path.split(':'),backend_path
resolved = shutil.which('ffmpeg',path=backend_path)
assert resolved == (str(ffmpeg_bin/'ffmpeg') if kind in ('single','keg') else None), backend_path
save('launch',{'arch':platform.machine(),'macos':platform.mac_ver()[0],'app':app.name,'launcher':'LaunchServices open -n',
               'listening_pid':backend_pid,'backend_path':backend_path,'resolution_on_backend_path':resolved,
               'brew_ffmpeg':run('/opt/homebrew/bin/ffmpeg','-version').splitlines()[0],
               'audio_sha256':hashlib.sha256(sample.read_bytes()).hexdigest()})
print('Backend PATH:',backend_path, 'resolved ffmpeg:',resolved,flush=True)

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
assert initial['ffmpeg_installed'] == (kind!='baseline'),initial
api('transcription-provider-type','PUT',{'transcription_provider_type':'local_whisper'})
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
for _ in range(300):
    state=api('local-whisper-status')
    save('settings', state)
    if state.get('state') in {'failed','needs_confirmation'}:
        raise RuntimeError('Unexpected installation state: '+str(state))
    if state.get('plugin_status')=='active' and state.get('whisper_installed') and state['state'] != 'installing': break
    if state.get('error') and state['state'] == 'missing':
        raise RuntimeError('Plugin installation failed: '+str(state))
    time.sleep(2)
else: raise RuntimeError('Local Whisper plugin not ready: '+str(state))
assert state['ffmpeg_installed'] == (kind!='baseline'),state
assert state['available'] == (kind!='baseline'),state
manifest = data/'plugins/local-whisper/plugin.json'
assert manifest.is_file(), str(manifest)
version = json.loads(manifest.read_text())['version']
print('Plugin version:',version,'Status:',state['state'], 'available:',state['available'],flush=True)
assert version == ('1.0.1' if kind == 'fixed' else '1.0.0'),version
result=subprocess.run(['/usr/bin/curl','--silent','--show-error','--max-time','240','--output',str(evidence/'response.json'),
          '--write-out','%{http_code}','--form',f'file=@{sample};type=audio/flac',base+'transcribe'],capture_output=True,text=True,check=True)
code=int(result.stdout)
response=json.loads((evidence/'response.json').read_text())
print('Transcription',code,response,flush=True)
save('result',{'plugin':version,'kind':kind,'http':code,'body':response})
if kind=='baseline':
    assert code==503 and response['detail']['code']=='TRANSCRIPTION_UNAVAILABLE'
else:
    assert code==200 and 'your country can do for you' in response['text'].lower(), response

if kind=='single':
    tmp.cleanup()
    assert not ffmpeg_bin.exists()
