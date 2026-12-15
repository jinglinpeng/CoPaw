from pathlib import Path
import os, subprocess, sys, platform

here = Path(__file__).resolve().parent
src = Path.cwd() / "src"
root = Path(os.environ["PROBE_DIR"]).resolve()
print("Runtime", platform.platform(), platform.machine(), sys.version, flush=True)


def check(label, script, *args):
    env = os.environ.copy()
    folders = dict(
        QWENPAW_WORKING_DIR="work",
        QWENPAW_BACKUP_DIR="backup",
        QWENPAW_SECRET_DIR="secret",
        QWENPAW_DEPENDENCY_STATE_DIR="deps",
        HOME="home",
        USERPROFILE="home",
        TMP="tmp",
        TEMP="tmp",
        TMPDIR="tmp",
    )
    for folder in (*folders.values(), "artifacts"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    env.update({k: str(root / v) for k, v in folders.items()})
    code = src if label == "fixed" else root / label / "src"
    env.update(
        SOURCE_NAME=label,
        PYTHONPATH=str(code),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    subprocess.run(
        [sys.executable, "-u", str(here / script), *args], env=env, check=True
    )


if sys.argv[1] == "compat":
    for label in ("v1.1.8.post1", "v2.3.0.post1", "parent"):
        check(label, "runbackup.py", "create:" + label)
    check(
        "fixed",
        "runbackup.py",
        "create:fixed",
        "read:v1.1.8.post1",
        "read:v2.3.0.post1",
        "read:parent",
        "read:fixed",
    )
    for label in ("v1.1.8.post1", "v2.3.0.post1", "parent"):
        check(label, "runbackup.py", "read:fixed")
    check("fixed", "edge.py")
else:
    check("parent", "bench.py")
    check("fixed", "bench.py")
