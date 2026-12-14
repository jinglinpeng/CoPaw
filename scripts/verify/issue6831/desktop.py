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
data_arg = work/{'legacy':'old','fixed':'data'}.get(kind,kind)
mac = sys.platform=='darwin'
windows = sys.platform=='win32'

app = Path(app_arg).resolve()
data = Path(data_arg).resolve()
evidence = Path('evidence') / kind
evidence.mkdir(exist_ok=True,parents=True)
exe = 'ffmpeg.exe' if windows else 'ffmpeg'
tracer = work/('trace.exe' if windows else 'trace')
preferred = work/'preferred'
def place(directory):
    target = directory/exe
    if not directory.exists():
        directory.mkdir(exist_ok=True,parents=True)
    assert not os.path.lexists(target), target
    if directory==Path('/usr/local/bin') and not os.access(directory,os.W_OK):
        subprocess.run(['sudo','install','-m','755',str(tracer),str(target)],check=True)
    else:
        shutil.copy2(tracer,target)

def key(path):
    return os.path.normcase(os.path.normpath(str(path).removeprefix('\\\\?\\')))

if mac:
    limited = '/usr/bin:/bin:/usr/sbin:/sbin'
    assert platform.machine() == 'arm64'
    assert Path('/opt/homebrew/bin/ffmpeg').is_file()
    primary, secondary = Path('/opt/homebrew/bin'),Path('/usr/local/bin')
else:
    if windows:
        primary=Path(os.environ['ProgramFiles'])/'WinGet/Links'
        secondary=Path(os.environ['LOCALAPPDATA'])/'Microsoft/WinGet/Links'
        limited=os.pathsep.join(p for p in os.environ['PATH'].split(os.pathsep) if p and
            key(p) not in (key(primary),key(secondary)) and not shutil.which('ffmpeg',path=p))
    else:
        primary, secondary = Path('/usr/local/bin'),Path.home()/'.local/bin'
        limited = str(work/'without-ffmpeg')+':/usr/sbin:/sbin'
    if kind == 'missing':
        place(secondary)
    elif kind == 'fixed':
        place(primary)
assert not shutil.which('ffmpeg',path=limited),limited
if kind == 'both':
    limited += os.pathsep + str(secondary)
    expected_tool = secondary/exe
    assert key(shutil.which('ffmpeg',path=limited))==key(expected_tool)
elif kind == 'priority':
    place(preferred)
    limited = os.pathsep.join([str(preferred),limited,str(primary).lower() if windows else str(primary)])
    expected_tool=preferred/exe
    assert key(shutil.which('ffmpeg',path=limited))==key(expected_tool)
else:
    expected_tool=None if kind=='missing' else primary/exe
print('Expected FFmpeg from',expected_tool,flush=True)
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
           'WHISPER_PROBE':str(evidence.resolve()),
           'QWENPAW_TELEMETRY_DISABLED':'1','NUMBA_CACHE_DIR':str(data.parent/'numba')}
if mac:
    subprocess.run(['/usr/bin/open','-n',str(app),*[part for k,v in app_env.items() for part in ('--env',f'{k}={v}')]],check=True)
else:
    child=subprocess.Popen([str(app)],env={**os.environ,**app_env},stdout=(work/(kind+'-stdout.log')).open('w'),stderr=(work/(kind+'-stderr.log')).open('w'))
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
    suffix = limited
    for d in (primary, secondary):
        if d.is_dir() and str(d) not in limited.split(':'):
            suffix += ':'+str(d)
    expected = str(app/'Contents/Resources/binaries/qwenpaw-backend') + ':' + suffix
    print('Backend PATH:',backend_path,flush=True)
    assert backend_path==expected,(backend_path,expected)
    ffmpeg=shutil.which('ffmpeg',path=backend_path)
    assert ffmpeg == str(expected_tool),ffmpeg
else:
    assert child.poll() is None,child.returncode
    ffmpeg=str(expected_tool) if expected_tool else None
launch={'arch':platform.machine(),'os':platform.platform(),'app':app.name,'ffmpeg':ffmpeg,
    'ffmpeg_version':run(ffmpeg,'-version').splitlines()[0] if ffmpeg else None,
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
if kind=='missing':
    assert (secondary/exe).exists() and not initial['ffmpeg_installed'],initial
    print('PASS: user-only FFmpeg outside the launcher PATH remains outside backend discovery')
    sys.exit(0)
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
if not mac or kind=='priority':
    actual=(evidence/'selected.txt').read_text()
    search=(evidence/'search.txt').read_text().split(os.pathsep)
    print('Actual FFmpeg during decoding:',actual,flush=True)
    print('Tool directories:',[p for p in search if key(p) in (key(preferred),key(primary),key(secondary))],flush=True)
    save('trace',{'actual':actual,'expected':str(expected_tool),'dirs':[p for p in search if key(p) in (key(preferred),key(primary),key(secondary))]})
    assert key(actual)==key(expected_tool), (actual,expected_tool)
    entries=[key(p) for p in search]
    assert entries.count(key(primary))==1
    assert entries.count(key(secondary))==int(kind=='both')
    if kind=='both':
        assert entries.index(key(secondary))<entries.index(key(primary))
    if kind=='priority':
        assert entries.index(key(preferred))<entries.index(key(primary))
