import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

suite = "tests/integration/test_shell_and_search_branches.py"
stage = sys.argv[1]
evidence = Path(tempfile.mkdtemp(prefix="9074-"))
env = {**os.environ, "FIXTURE_EVIDENCE_DIR": str(evidence),
       "PYTHONPATH": str(Path(".github/qa9074").resolve()) + os.pathsep + str(Path("src").resolve())}
if os.name == "nt":
    # Standard Windows PowerShell ordinarily has neither of the Unix helpers.
    entries = env["PATH"].split(os.pathsep)
    env["PATH"] = os.pathsep.join(p for p in entries if p and
        not any((Path(p) / tool).is_file() for tool in ("printf.exe", "true.exe")))
    native = shutil.which("powershell.exe", path=env["PATH"])
    assert native
    probe = subprocess.run([native, "-NoProfile", "-Command",
        "Get-Command printf,true -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name"],
        env=env, capture_output=True, text=True)
    assert not probe.stdout.strip(), probe.stdout
    env["SHELL"] = "cmd.exe" if stage == "inherited-cmd" else "powershell.exe"
    print("Host shell:", env["SHELL"], "; PowerShell Get-Command found neither printf nor true.", flush=True)

cmd = [sys.executable, "-m", "pytest", "-p", "observe_result", "-q", "--tb=short",
       "--junitxml", str(evidence/"tests.xml"), suite]
if stage != "integrated":
    cmd += ["-k", "success_with_stderr or no_output_command"]
code = subprocess.run(cmd, env=env).returncode
tests = ET.parse(evidence/"tests.xml").getroot().find(".//testsuite")
print("PYTEST",stage, {k:tests.get(k) for k in ("tests","failures","errors","skipped")}, flush=True)
assert tests.get("errors") == "0"
for node in tests.findall("testcase"):
    if "success_with_stderr" in node.get("name") or "no_output_command" in node.get("name"):
        print("ORIGINAL ASSERTIONS", stage, node.get("name"), "FAIL" if node.find("failure") is not None else "PASS", flush=True)

def texts(obj):
    if isinstance(obj, list):
        return [v for item in obj for v in texts(item)]
    if isinstance(obj, dict):
        return texts(obj.get("text",obj.get("content",[])))
    if isinstance(obj,str):
        if obj.lstrip().startswith(("[{","{\"")):
            try:
                return texts(json.loads(obj))
            except ValueError:
                pass
        return [obj.replace("\r\n","\n").strip()]
    return []

for case, expect in (("stderr","ok-line\n[stderr]\nwarn-line"),("silent","Command executed successfully (no output).")):
    messages = texts(json.loads((evidence/(case+".json")).read_text(encoding="utf-8")))
    assert messages, case + ": no tool-role message captured"
    print("ACTUAL TOOL RESULT",stage,case,repr(messages[-1][:1600]),flush=True)
    normalized = ["\n".join(line.strip() for line in m.splitlines() if line.strip()) for m in messages]
    proven = any(expect in m and "CommandNotFoundException" not in m and "Command failed with exit code" not in m for m in normalized)
    print("EXPECTED TOOL OUTPUT",stage,case,proven,flush=True)
    assert proven == (stage != "baseline"), (case, messages)
if stage == "baseline":
    assert code in (0,1)
else:
    assert code == 0
