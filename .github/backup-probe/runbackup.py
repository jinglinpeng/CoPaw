from pathlib import Path
import os, sys, json, zipfile, sqlite3, threading, shutil, hashlib, importlib.util

root = Path(os.environ["PROBE_DIR"]).resolve()
version = os.environ["SOURCE_NAME"]
if version == "v1.1.8.post1":
    # Only exception definitions are needed, so do not boot the legacy A2A server.
    name = "agentscope_runtime.engine.schemas.exception"
    spec = importlib.util.spec_from_file_location(
        name,
        Path(os.environ["PYTHONPATH"])
        / "agentscope_runtime/engine/schemas/exception.py",
    )
    sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules[name])
import qwenpaw
from qwenpaw.backup._ops import restore, storage, create
from qwenpaw.backup._utils.signing import verify_signature
from qwenpaw.backup.models import (
    BackupMeta,
    BackupScope,
    RestoreBackupRequest,
    BackupValidationError,
)
from qwenpaw.constant import (
    WORKING_DIR as work,
    SECRET_DIR as secret,
    BACKUP_DIR as backup,
)

if version == "v1.1.8.post1":
    name = "qwenpaw.agents.utils.file_handling"
    spec = importlib.util.spec_from_file_location(
        name, Path(os.environ["PYTHONPATH"]) / "qwenpaw/agents/utils/file_handling.py"
    )
    sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules[name])
from qwenpaw.agents.skill_system.store import get_skill_pool_dir

assert (
    Path(os.environ["PYTHONPATH"]).resolve() in Path(create.__file__).resolve().parents
)
assert (work, secret, backup, get_skill_pool_dir()) == (
    root / "work",
    root / "secret",
    root / "backup",
    root / "work/skill_pool",
)
print("using", version, create.__file__)
from contextlib import closing

ws = work / "workspaces" / "default"
skill = get_skill_pool_dir() / "perf-check" / "SKILL.md"
marker = secret / "fake-credential.txt"
config = work / "config.json"
note = ws / "记录 📎.txt"
db = ws / "sample.sqlite"
artifact = root / "artifacts"
image = ws / "attachment.bin"
blob = bytes(range(256)) * 4096
cfg = {
    "agents": {
        "language": "en",
        "active_agent": "default",
        "profiles": {"default": {"id": "default", "workspace_dir": str(ws)}},
    }
}
scope = BackupScope(
    include_agents=True,
    include_global_config=True,
    include_skill_pool=True,
    include_secrets=True,
)
req = RestoreBackupRequest(
    mode="full",
    agent_ids=["default"],
    include_agents=True,
    include_global_config=True,
    include_secrets=True,
    include_skill_pool=True,
)


def seed():
    ws.mkdir(exist_ok=True, parents=True)
    skill.parent.mkdir(exist_ok=True, parents=True)
    secret.mkdir(exist_ok=True)
    config.write_text(json.dumps(cfg))
    skill.write_text("synthetic skill")
    marker.write_text("synthetic marker")
    note.write_text("示例内容")
    image.write_bytes(blob)
    (ws / "z-empty").write_bytes(b"")
    (ws / "agent.json").write_text(
        json.dumps({"id": "default", "name": "Example", "workspace_dir": str(ws)})
    )
    (ws / "chats.json").write_text(json.dumps({"chats": []}))
    with closing(sqlite3.connect(db)) as con:
        con.execute("create table if not exists test(x text)")
        con.execute("delete from test")
        con.execute("insert into test values ('preserved')")
        con.commit()


def write(label):
    seed()
    meta = BackupMeta(id="sample-" + label, name="Synthetic " + label, scope=scope)
    module = create
    events = []
    if hasattr(module, "create_backup"):
        module.create_backup(meta, ["default"], events.append, threading.Event())
    else:
        module._create_with_progress(
            meta, ["default"], events.append, threading.Event()
        )
        assert events[-2]["type"] == "done", events
    src = backup / (meta.id + ".zip")
    with zipfile.ZipFile(src) as z:
        assert z.testzip() is None
        assert z.namelist().count("meta.json") == 1
        assert verify_signature(z, BackupMeta.model_validate_json(z.read("meta.json")))
        print(
            "CREATED",
            label,
            len(z.namelist()),
            "entries. meta position",
            z.namelist().index("meta.json"),
        )
    src.replace(artifact / (label + ".zip"))


def read(label):
    seed()
    path = artifact / (label + ".zip")
    tmp = backup / "input.tmp"
    shutil.copyfile(path, tmp)
    meta = storage._import_sync(tmp, overwrite=True)
    assert not meta.accepted_via_trust and meta.signature
    assert meta.id in [m.id for m in storage._list_sync()]
    assert storage._detail_sync(meta.id).workspace_stats["default"]["name"] == "Example"
    assert storage._export_sync(meta.id)[0].read_bytes() == path.read_bytes()
    marker.write_text("changed")
    note.write_text("changed")
    skill.write_text("changed")
    image.write_bytes(b"changed")
    (ws / "chats.json").write_text('{"chats":[{}]}')
    (ws / "z-empty").write_bytes(b"changed")
    config.write_text(json.dumps({"agents": dict(cfg["agents"], language="zh")}))
    with closing(sqlite3.connect(db)) as con:
        con.execute("delete from test")
        con.commit()
    restore.preflight_restore(meta.id, req)
    restored = restore._restore_sync(meta.id, req)
    assert restored.signature == meta.signature
    assert marker.read_text() == "synthetic marker"
    assert skill.read_text() == "synthetic skill"
    assert note.read_text() == "示例内容"
    assert image.read_bytes() == blob
    assert (ws / "z-empty").read_bytes() == b""
    assert json.loads((ws / "chats.json").read_text())["chats"] == []
    assert json.loads(config.read_text())["agents"]["language"] == "en"
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("select x from test").fetchall() == [("preserved",)]
        assert con.execute("pragma integrity_check").fetchone() == ("ok",)
    assert (backup / (meta.id + ".zip")).read_bytes() == path.read_bytes()
    print("PASS import/list/detail/export/preflight/full restore", label, "->", version)


for op in sys.argv[1:] if __name__ == "__main__" else []:
    method, label = op.split(":")
    (write if method == "create" else read)(label)
