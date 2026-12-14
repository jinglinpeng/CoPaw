"""Provision native dependencies and verified test data on ephemeral runners."""
from pathlib import Path
import hashlib, os, shutil, subprocess, sys

work = Path(os.environ["RUNNER_TEMP"])/"probe"
(work/"cache"/"whisper").mkdir(parents=True,exist_ok=True)
data = work/"data"
Path("evidence").mkdir(exist_ok=True)
mac = sys.platform == "darwin"
windows = sys.platform == "win32"
def run(*cmd):
    subprocess.run(cmd,check=True)
def get(url,dest,sha):
    run("curl.exe" if windows else "/usr/bin/curl","-fsSL","--retry","3","-o",dest,url)
    assert hashlib.sha256(dest.read_bytes()).hexdigest()==sha, dest
if mac:
    app = work/"QwenPaw Desktop.app"
    run("ditto","-x","-k",next(Path("release").glob("*-macOS.zip")),work)
    py=app/"Contents/Resources/binaries/python-runtime/python/bin/python3"
    if not Path("/opt/homebrew/bin/ffmpeg").is_file():
        run("/opt/homebrew/bin/brew","install","ffmpeg")
elif windows:
    app=Path(os.environ["NATIVE_EXE"])
    py=app.parent/"binaries/python-runtime/python/python.exe"
    import imageio_ffmpeg
    (work/"bin").mkdir(exist_ok=True)
    shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(),work/"bin/ffmpeg.exe")
else:
    app=Path("/usr/bin/qwenpaw-desktop")
    candidates=[p for p in Path('/usr/lib').glob('*/binaries/python-runtime/python/bin/python3') if p.is_file()]
    if not candidates:
        candidates=list(Path('/usr/lib').rglob('binaries/python-runtime/python/bin/python3'))
    py=candidates[0]
print("Native app",app,"bundled Python",py,flush=True)
assert app.exists() and py.is_file()
(work/"app.txt").write_text(str(app))
ffmpeg = Path('/opt/homebrew/bin/ffmpeg') if mac else work/'bin/ffmpeg.exe' if windows else Path('/usr/bin/ffmpeg')
assert ffmpeg.is_file()
os.environ['REAL_FFMPEG'] = str(ffmpeg)
run("rustc", "--edition=2021", Path(__file__).with_name("trace.rs"), "-o", work/("trace.exe" if windows else "trace"))
if not windows and not mac:
    # Preserve desktop utilities while excluding /usr/bin/ffmpeg and /bin/ffmpeg from PATH.
    mirror = work/'without-ffmpeg'
    mirror.mkdir()
    for entry in Path('/usr/bin').iterdir():
        if entry.name != 'ffmpeg' and not entry.is_dir():
            (mirror/entry.name).symlink_to(entry)
get("https://raw.githubusercontent.com/openai/whisper/v20250625/tests/jfk.flac",Path("evidence/jfk.flac"),"63a4b1e4c1dc655ac70961ffbf518acd249df237e5a0152faae9a4a836949715")
sha="ed3a0b6b1c0edf879ad9b11b1af5a0e6ab5db9205f891f668f8b0e6c6326e34e"
get(f"https://openaipublic.azureedge.net/main/whisper/models/{sha}/base.pt",work/"cache/whisper/base.pt",sha)
bucket=subprocess.check_output([py,"-c",'import platform, sys; print(f"py{sys.version_info.major}.{sys.version_info.minor}-{platform.system().lower()}-{platform.machine().lower()}")'],text=True).strip()
print("Plugin runtime",bucket,flush=True)
site=data/"plugin_runtime"/bucket/"site"
site.mkdir(exist_ok=True,parents=True)
packages=["torch==2.7.1"] if mac else ["torch==2.7.1+cpu","--index","https://download.pytorch.org/whl/cpu","--index-strategy","unsafe-best-match"]
run("uv","pip","install","--python",py,"--target",site,"openai-whisper==20250625",*packages)
if mac:
    (work/"old").mkdir(exist_ok=True)
    run("cp","-Rc",data/"plugin_runtime",work/"old")
    (work/"priority").mkdir(exist_ok=True)
    run("cp","-Rc",data/"plugin_runtime",work/"priority")
    old=work/"old/plugins/local-whisper"
    old.mkdir(parents=True,exist_ok=True)
    for name in ("plugin.py","plugin.json","README.md"):
        shutil.copy2(Path('baseline/plugins/transcription/local-whisper')/name,old/name)
else:
    for kind in ('both','priority'):
        shutil.copytree(data/'plugin_runtime', work/kind/'plugin_runtime',copy_function=os.link)
