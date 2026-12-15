from runbackup import *
from datetime import datetime, timezone
import time, random

if version == "parent":
    seed()
MiB = 1024 * 1024
size = 16 * MiB
count = int(os.environ.get("CHUNKS", 50))
rng = random.Random(4678)
data = (
    b'{"role":"user","content":"A repeatable QwenPaw backup fixture"}\n'
    * (size // 60 + 10)
)[: 10 * MiB]
for i in range(count):
    part = ws / f"data-{i}.bin"
    if version == "parent":
        part.write_bytes(rng.randbytes(6 * MiB) + data)
    assert part.stat().st_size == size
meta = BackupMeta(
    id="measure",
    name="same inputs",
    scope=scope,
    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
)
start = time.perf_counter()
create.create_backup(meta, ["default"], lambda e: None, threading.Event())
total = time.perf_counter() - start
dest = backup / "measure.zip"
with zipfile.ZipFile(dest) as z:
    assert verify_signature(z, meta)
    assert z.namelist().count("meta.json") == 1
    assert (
        sum(name.startswith("data/workspaces/default/data-") for name in z.namelist())
        == count
    )
    for i in range(count):
        part = ws / f"data-{i}.bin"
        assert z.read("data/workspaces/default/" + part.name) == part.read_bytes()
    result = {
        "input_mib": count * 16,
        "elapsed_s": round(total, 3),
        "zip_bytes": dest.stat().st_size,
        "files": len(z.namelist()),
    }
print("PERFORMANCE", version, result)
(root / (version + "-stats.json")).write_text(json.dumps(result))
if version == "parent":
    (root / "reference-hmac").write_text(meta.signature)
else:
    assert (root / "reference-hmac").read_text() == meta.signature
    print("PASS: identical verified HMAC over all payloads and metadata")
    base = json.loads((root / "parent-stats.json").read_text())
    print("DURATION REDUCTION %", round((1 - total / base["elapsed_s"]) * 100, 1))
    for i in range(count):
        (ws / f"data-{i}.bin").unlink()
dest.unlink()
