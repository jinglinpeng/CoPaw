"""Run the Windows shell tool in a process whose stdin pipe stays open."""
import asyncio
import ctypes
from ctypes import wintypes
import json
import msvcrt
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time

CASES = (
    ("normal command", "print(1)", "1"),
    ("stdin reader", "import sys; print('UNEXPECTED_INPUT' if sys.stdin.read() else 'STDIN_EOF')",
     "STDIN_EOF"),
)


def assert_open_stdin_pipe():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    peek = kernel.PeekNamedPipe
    peek.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
        wintypes.LPDWORD, wintypes.LPDWORD,
    ]
    peek.restype = wintypes.BOOL
    available = wintypes.DWORD()
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    assert peek(handle, None, 0, None, ctypes.byref(available), None), ctypes.WinError()
    assert available.value == 0, available.value


def verify_inherited_pipe_can_block(workspace):
    """Control: pass the same still-open stdin handle through to a real reader."""
    program = (
        "from pathlib import Path; import sys; "
        "Path('reader_ready').touch(); print(repr(sys.stdin.read()))"
    )
    with subprocess.Popen(
        [sys.executable, "-c", program],
        cwd=workspace,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as control:
        try:
            deadline = time.monotonic() + 10
            ready = workspace / "reader_ready"
            while not ready.exists() and control.poll() is None and time.monotonic() < deadline:
                time.sleep(.05)
            assert ready.exists(), "The inherited-stdin control did not start"
            try:
                control.wait(timeout=1)
            except subprocess.TimeoutExpired:
                print("CONTROL: reader stays blocked when child inherits the open pipe", flush=True)
            else:
                raise AssertionError(f"Inherited-stdin reader exited: {control.communicate()}")
        finally:
            if control.poll() is None:
                control.kill()
                control.wait(timeout=10)


async def check_tool():
    import qwenpaw
    from qwenpaw.agents.tools.shell import execute_shell_command
    from qwenpaw.sandbox.config import SandboxConfig, SandboxMode

    workspace = Path(os.environ["QWENPAW_WORKING_DIR"])
    workspace.mkdir(parents=True, exist_ok=True)
    assert_open_stdin_pipe()
    verify_inherited_pipe_can_block(workspace)
    interpreters = (sys.executable, os.environ["CHILD_PYTHON_312"], os.environ["CHILD_PYTHON_314"])
    for interpreter in interpreters:
        assert Path(interpreter).is_file(), interpreter
        version = subprocess.check_output([interpreter, "--version"], text=True, timeout=10).strip()
        for route, config in (
            ("Windows host", None),
            ("local sandbox (none)", SandboxConfig(mode=SandboxMode.NONE, workspace_dir=str(workspace))),
        ):
            for scenario, program, expected in CASES:
                assert_open_stdin_pipe()
                started = time.monotonic()
                response = await execute_shell_command(
                    f'"{interpreter}" -c "{program}"',
                    cwd=workspace,
                    timeout=12,
                    sandbox_config=config,
                )
                actual = response.content[0].text.strip()
                proof = {
                    "python": version, "path": route, "case": scenario,
                    "seconds": round(time.monotonic() - started, 3),
                    "output": actual,
                }
                print(json.dumps(proof), flush=True)
                assert actual == expected, proof
    assert_open_stdin_pipe()
    print(f"PASS: 12 shell tool cases on {platform.platform()} ({qwenpaw.__version__})", flush=True)


def run_parent():
    with tempfile.TemporaryDirectory(prefix="qwenpaw-7312-") as temp:
        root = Path(temp)
        env = {
            **os.environ,
            "SHELL": os.environ["ComSpec"],
            "QWENPAW_WORKING_DIR": str(root / "workspace"),
            "QWENPAW_SECRET_DIR": str(root / "secrets"),
            "QWENPAW_DEPENDENCY_STATE_DIR": str(root / "deps"),
        }
        # wait() leaves the parent writer open. communicate() would close it
        # and let an unpatched child receive EOF from the inherited pipe.
        with subprocess.Popen([sys.executable, __file__, "--worker"], env=env,
                              stdin=subprocess.PIPE) as process:
            try:
                status = process.wait(timeout=150)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
            assert status == 0, f"Windows shell test exited with {status}"


if __name__ == "__main__":
    assert sys.platform == "win32", sys.platform
    if "--worker" in sys.argv:
        asyncio.run(check_tool())
    else:
        run_parent()
