# -*- coding: utf-8 -*-
"""Isolated GitHub runner only. All data is generated, no user backups."""
from collections import deque
import asyncio
import os
import time
import inspect
import json
import threading
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
import numpy as np
import psutil
from qwenpaw.app.chats.transcript_catalog import TranscriptCatalog
from qwenpaw.checkpoints.service import CheckpointService
from qwenpaw.checkpoints.runtime import CheckpointRuntime
from qwenpaw.checkpoints.policy import session_key

root = Path(os.environ["BENCH"]).resolve()
out = root / "results"
out.mkdir(parents=True, exist_ok=True)
who = dict(session_id="session-1", user_id="test-user", channel="console")
side = os.environ["SIDE"]

MiB = 1024**2
GiB = 1024**3
now = time.monotonic
data = dict(
    side=side,
    base=os.getenv("BASE"),
    candidate=os.getenv("FIX"),
    source=inspect.getfile(CheckpointService),
    cpus=len(os.sched_getaffinity(0)),
    ram_GiB=round(psutil.virtual_memory().total / GiB, 2),
    git=subprocess.check_output(["git", "--version"], text=True).strip(),
    disk_free_GiB=round(shutil.disk_usage(root).free / GiB, 2),
)
assert (
    Path(data["source"])
    .resolve()
    .is_relative_to(Path(os.environ["SOURCE"]).resolve())
), data
assert data["disk_free_GiB"] >= (45 if side == "seed" else 12), data


def log(k, v):
    print(k, json.dumps(v), flush=True)
    data[k] = v
    (out / "report.json").write_text(json.dumps(data, indent=2))


print(data, flush=True)


def write(p, text):
    c = TranscriptCatalog(p)
    c.replace_runtime_state(
        **who,
        state={
            "agent": {
                "state": {
                    "context": [
                        {
                            "id": "msg-" + text,
                            "role": "user",
                            "content": [{"type": "text", "text": text}],
                        },
                    ],
                },
            },
        },
        context_generation=0,
        current_usage=None,
    )
    c.close()


def read(p):
    c = TranscriptCatalog(p)
    text = c.read_runtime_state(**who).state["agent"]["state"]["context"][-1][
        "content"
    ][0]["text"]
    c.close()
    return text


def size(r):
    d = dict(
        line.split(": ", 1)
        for line in r.run_git("count-objects", "-v").splitlines()
    )
    return dict(
        objects=int(d["count"]),
        packed=int(d["in-pack"]),
        packs=int(d["packs"]),
        loose_MiB=round(int(d["size"]) / 1024, 2),
        pack_MiB=round(int(d["size-pack"]) / 1024, 2),
        total_MiB=round(
            sum(int(d[k]) for k in ("size", "size-pack", "size-garbage"))
            / 1024,
            2,
        ),
    )


def check_objects(r, oids):
    lines = r.run_git(
        "cat-file",
        "--batch-check",
        input_text="\n".join(oids.values()) + "\n",
    ).splitlines()
    return dict(
        zip(oids, (not x.endswith(" missing") for x in lines), strict=True),
    )


def git_slow(r, *args):
    cmd = r._git_command(*args)
    subprocess.run(
        cmd,
        cwd=r.workspace_dir,
        env=r._git_env(),
        check=True,
        timeout=1800,
    )


def seed(s):
    r = s.repository
    obj = r.git_dir / "objects"
    gen = np.random.default_rng(9411)
    gen_bytes = lambda n: gen.integers(0, 256, n, dtype=np.uint8).tobytes()
    tmp = root / "pieces"
    tmp.mkdir()
    test_ids = {}
    expired_refs = []

    def snap(pairs, keep=None):
        tree = r.run_git(
            "mktree",
            input_text="".join(f"100644 blob {v}\t{k}\n" for k, v in pairs),
        )
        item = s.create_snapshot_unlocked(
            "snap" if keep else "auto",
            **who,
            name=keep,
            message="historical state",
            query_override=None,
            tree_override=tree,
        )
        if keep is None:
            timestamp = 1700000000000 + len(expired_refs)
            old = f"refs/auto/{session_key(**who)}/{timestamp}"
            r.run_git("update-ref", old, item.commit)
            r.run_git("update-ref", "-d", item.ref)
            expired_refs.append(old)
        return item

    # Skip initial compression when seeding high-entropy test objects.
    def store(paths):
        return r.run_git(
            "-c",
            "core.looseCompression=0",
            "hash-object",
            "-w",
            "--no-filters",
            "--stdin-paths",
            input_text="".join(str(f) + "\n" for f in paths),
        ).splitlines()

    def random_blobs(n, sz):
        files = [tmp / str(i) for i in range(n)]
        for f in files:
            with open(f, "wb") as stream:
                for pos in range(0, sz, 4 * MiB):
                    stream.write(gen_bytes(min(4 * MiB, sz - pos)))
        ids = store(files)
        for f in files:
            f.unlink()
        assert len(ids) == n
        return ids

    pack = []
    for j in range(40):
        blob = random_blobs(1, 200 * MiB)[0]
        pack.append((f"archive{j}.bin", blob))
    snap(pack)
    test_ids["expired_packed"] = pack[0][1]
    git_slow(
        r,
        "-c",
        "pack.compression=0",
        "-c",
        "pack.window=0",
        "repack",
        "-ad",
    )
    log("prepacked", size(r))
    db = tmp / "history.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("CREATE TABLE messages(content BLOB)")
    for i in range(154):
        conn.execute("INSERT INTO messages VALUES (?)", (gen_bytes(MiB),))
    conn.commit()
    for i in range(40):
        with conn.blobopen("messages", "content", i % (154) + 1) as b:
            b.seek((i * 8192) % MiB)
            b.write(gen_bytes(8192))
        conn.commit()
        oid = store([db])[0]
        snap([("history.sqlite", oid)], f"history-{i:02d}" if i % 2 else None)
        test_ids["kept_db" if i % 2 else "expired_db"] = oid
    conn.close()
    log("db_bytes", db.stat().st_size)
    # Each group costs two trees and a commit.
    saved = s.create_snapshot_unlocked(
        "snap",
        **who,
        name="safe",
        message="safe",
        query_override=None,
    )
    data_count = 12064 - size(r)["objects"] - 25
    target = 30413 * MiB
    sz = (target - size(r)["loose_MiB"] * MiB) / data_count
    block = max(256, int(sz) - 2048)
    idx = 0
    for group in range(8):
        batch = []
        n = data_count // 8 + int(group < data_count % 8)
        for pos in range(0, n, 48):
            ids = random_blobs(min(n - pos, 48), block)
            for oid in ids:
                batch.append((f"f{idx:06d}.bin", oid))
                idx += 1
        snap(batch, "retained-files" if group == 0 else None)
        test_ids["kept_file" if group == 0 else "expired_file"] = batch[-1][1]
        print("seed group", group, size(r), flush=True)
    # Restore the real work tree in the index and keep a normal named snapshot.
    r.run_git("read-tree", saved.tree)
    r.set_session_head(session_key(**who), saved.commit)
    missing = 12064 - size(r)["objects"] - 1
    for i in range(missing):
        r.run_git("hash-object", "-w", "--stdin", input_text=f"old orphan-{i}")
    old = time.time() - 30 * 86400
    for path in obj.glob("*/*"):
        if path.is_file() and (
            len(path.parent.name) == 2 or path.parent.name == "pack"
        ):
            os.utime(path, (old, old))
    test_ids["recent_orphan"] = r.run_git(
        "hash-object",
        "-w",
        "--stdin",
        input_text="recent-unreachable",
    )
    count17 = len(list((obj / "17").glob("*")))
    log("sample_bucket", count17)
    assert count17 > 27, count17
    log("oids", test_ids)
    log("refs_expiring", len(expired_refs))
    return saved, test_ids, expired_refs


class Measure:
    """Sample all Git processes on this VM, including detached workers."""

    def __init__(self):
        self.stop = threading.Event()
        self.t = threading.Thread(target=self.sample, daemon=True)
        self.metrics = dict(
            peak_cpu_pct=0,
            cpu_seconds=0,
            peak_rss_MiB=0,
            peak_anon_MiB=0,
            peak_pack_threads=0,
            min_available_MiB=1e9,
            peak_extra_MiB=0,
            disk_reads_MiB=0,
            disk_writes_MiB=0,
            graph_ms=[],
            saw_packer=False,
        )
        self.live = False
        self.last_busy = now()
        self.started = now()
        self.initial_free = shutil.disk_usage(root).free
        self.t.start()

    def sample(self):
        prev = {}
        timeseries = deque()
        stats = self.metrics
        while True:
            start = now()
            total = anon = cpu = reads = writes = 0
            busy = False
            for proc in psutil.process_iter(["pid", "name"]):
                if not (proc.info["name"] or "").startswith("git"):
                    continue
                try:
                    cmd = proc.cmdline()
                    if not cmd:
                        continue
                    packer = any("pack-objects" in a for a in cmd[:5])
                    if packer:
                        stats["saw_packer"] = True
                        stats["peak_pack_threads"] = max(
                            stats["peak_pack_threads"],
                            proc.num_threads(),
                        )
                    if packer or any(
                        a
                        in (
                            "repack",
                            "gc",
                            "prune",
                            "prune-packed",
                            "multi-pack-index",
                            "commit-graph",
                            "maintenance",
                        )
                        for a in cmd
                    ):
                        busy = True
                    times = proc.cpu_times()
                    io = proc.io_counters()
                    v = (
                        times.user + times.system,
                        io.read_bytes,
                        io.write_bytes,
                    )
                    old = prev.get(proc.pid, (0, 0, 0))
                    cpu += max(0, v[0] - old[0])
                    reads += max(0, v[1] - old[1])
                    writes += max(0, v[2] - old[2])
                    prev[proc.pid] = v
                    total += proc.memory_info().rss
                    for line in (
                        Path(f"/proc/{proc.pid}/status")
                        .read_text()
                        .splitlines()
                    ):
                        if line.startswith("RssAnon:"):
                            anon += int(line.split()[1]) * 1024
                except (psutil.Error, OSError, ValueError):
                    pass
            self.live = busy
            if busy:
                self.last_busy = now()
            stats["cpu_seconds"] += cpu
            timeseries.append((start, stats["cpu_seconds"]))
            while len(timeseries) > 1 and start - timeseries[1][0] >= 1:
                timeseries.popleft()
            span = start - timeseries[0][0]
            if span >= 1:
                stats["peak_cpu_pct"] = max(
                    stats["peak_cpu_pct"],
                    (stats["cpu_seconds"] - timeseries[0][1]) * 100 / span,
                )
            stats["peak_rss_MiB"] = max(stats["peak_rss_MiB"], total / MiB)
            stats["peak_anon_MiB"] = max(stats["peak_anon_MiB"], anon / MiB)
            stats["min_available_MiB"] = min(
                stats["min_available_MiB"],
                psutil.virtual_memory().available / MiB,
            )
            stats["peak_extra_MiB"] = max(
                stats["peak_extra_MiB"],
                (self.initial_free - shutil.disk_usage(root).free) / MiB,
            )
            stats["disk_reads_MiB"] += reads / MiB
            stats["disk_writes_MiB"] += writes / MiB
            if self.stop.wait(0.25):
                break

    def end(self, name):
        assert self.t.is_alive()
        self.stop.set()
        self.t.join()
        vals = {
            k: (round(v, 2) if type(v) is float else v)
            for k, v in self.metrics.items()
        }
        vals["active_seconds"] = round(
            max(self.last_busy - self.started, 0),
            2,
        )
        log(name, vals)


async def wait_for_gc(m, s, r, trace, mode):
    last = 0
    tick = 0
    idle = 0
    while True:
        elapsed = now() - m.started
        assert elapsed < 2700, "Git did not finish within 45 minutes"
        busy = (
            (r.git_dir / "gc.pid").exists()
            or getattr(s, "_compacting", False)
            or m.live
        )
        if busy:
            idle = 0
            if elapsed > last + 0.1:
                t = now()
                assert len(await s.graph_entries()) >= 2
                m.metrics["graph_ms"].append(round((now() - t) * 1000, 1))
                last = elapsed + 15
            if elapsed > tick:
                print(
                    mode,
                    "Git maintenance active for",
                    round(elapsed, 1),
                    "s; peak RSS MiB",
                    round(m.metrics["peak_rss_MiB"]),
                    flush=True,
                )
                tick = elapsed + 45
        else:
            idle += 1
            if idle >= 8:
                break
        await asyncio.sleep(0.25)
    m.end(mode)
    assert "pack-objects" in trace.read_text(), trace.read_text()[-1500:]
    assert not (r.git_dir / "gc.pid").exists()
    assert (
        not (r.git_dir / "gc.log").exists()
        or not (r.git_dir / "gc.log").read_text()
    ), (r.git_dir / "gc.log").read_text()


async def main():
    shared = root.parent / "seed"
    p = root / "workspace"
    manifest = shared / "sample.json"
    if side == "main":
        # A restore may freshen a pack's mtime. Do not share inodes.
        assert shutil.disk_usage(root).free > 42 * GiB
        shutil.copytree(shared / "workspace", p)
    if side == "fix":
        p = shared / "workspace"
    rt = CheckpointRuntime()
    ws = SimpleNamespace(workspace_dir=p)
    s = await rt.get_for_workspace_async(ws)
    r = s.repository
    note = p / "doc.txt"
    if side == "seed":
        await s.set_auto_enabled(True)
        await s.set_gc_settings(
            gc_keep_days=7,
            gc_keep_count=1,
            pre_restore_retention_days=7,
        )
        config = r.config_file
        config.write_text(
            config.read_text().replace(
                "debounce_seconds = 1.5",
                "debounce_seconds = 0.0",
            ),
        )
        s.policy.reload(force=True)
        write(p, "permanent")
        note.write_text("permanent-note")
        started = now()
        saved, oids, expired = seed(s)
        log("seed_seconds", round(now() - started, 2))
        await rt.flush_and_close_all()
        manifest.write_text(
            json.dumps(
                dict(
                    ref=saved.ref,
                    commit=saved.commit,
                    oids=oids,
                    expired=expired,
                ),
            ),
        )
    sample = json.loads(manifest.read_text())
    saved = SimpleNamespace(ref=sample["ref"], commit=sample["commit"])
    oids = sample["oids"]
    expired = sample["expired"]
    log(
        "identical_refs",
        r.run_git("hash-object", "--stdin", input_text=r.run_git("show-ref")),
    )
    # Allocated blocks can differ between byte-identical ext4 copies.
    # Compare Git object filenames, exact byte lengths, and mtimes.
    objects = r.git_dir / "objects"
    inventory = []
    for f in sorted(objects.glob("*/*")):
        if f.is_file() and (
            len(f.parent.name) == 2 or f.parent.name == "pack"
        ):
            st = f.stat()
            assert st.st_nlink == 1
            inventory.append(
                f"{f.relative_to(objects)} {st.st_size} {st.st_mtime_ns}",
            )
    log(
        "object_inventory",
        r.run_git("hash-object", "--stdin", input_text="\n".join(inventory)),
    )
    log("before", size(r))
    assert 12064 <= data["before"]["objects"] <= 12160, data["before"]
    assert 30200 <= data["before"]["loose_MiB"] <= 30600
    assert 7900 <= data["before"]["pack_MiB"] <= 8100
    pack = next((r.git_dir / "objects/pack").glob("*.pack"))
    log("pack_start_mtime_ns", pack.stat().st_mtime_ns)
    log("pack_inode", pack.stat().st_ino)
    assert pack.stat().st_nlink == 1
    assert time.time() - pack.stat().st_mtime > 29 * 86400
    if side == "seed":
        return
    original = json.loads((shared / "results" / "report.json").read_text())
    assert data["identical_refs"] == original["identical_refs"]
    assert data["object_inventory"] == original["object_inventory"]
    for key in ("objects", "packed", "packs"):
        assert data["before"][key] == original["before"][key]
    assert (
        abs(data["before"]["total_MiB"] - original["before"]["total_MiB"]) < 1
    )
    assert data["pack_start_mtime_ns"] == original["pack_start_mtime_ns"]
    if side == "main":
        assert data["pack_inode"] != original["pack_inode"]
    assert all(check_objects(r, oids).values())
    write(p, "latest")
    note.write_text("latest-note")
    trace = out / "auto.trace"
    r._git_process_env["GIT_TRACE"] = str(trace)
    raw = r.run_git
    calls = []

    def record(*args, **kw):
        t = now()
        result = raw(*args, **kw)
        if "gc" in args:
            calls.append(dict(command=args, seconds=round(now() - t, 3)))
        else:
            assert not any(x.startswith("pack.threads=") for x in args)
        return result

    r.run_git = record
    rt._last_auto_gc[str(s.workspace_dir)] = now() - 1000
    # Ask Linux to discard only the test objects' cached pages on both runs.
    os.sync()
    for f in (r.git_dir / "objects").glob("*/*"):
        if f.is_file():
            with f.open("rb") as stream:
                os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    m = Measure()
    await rt.schedule_auto_snapshot(ws, **who, query_text="latest")
    await asyncio.sleep(0.10)
    await rt.debouncer.wait_all()
    log("auto_return_seconds", round(now() - m.started, 3))
    log("gc_call", list(calls))
    assert len(calls) == 1 and "--auto" in calls[0]["command"]
    assert ("pack.threads=1" in calls[0]["command"]) == (side == "fix")
    await wait_for_gc(m, s, r, trace, "auto")
    log("after_auto", size(r))
    if pack.exists():
        log("pack_before_manual_mtime_ns", pack.stat().st_mtime_ns)
        assert pack.stat().st_mtime_ns == original["pack_start_mtime_ns"]
    log("after_auto_present", check_objects(r, oids))
    live_refs = raw(
        "for-each-ref",
        "--format=%(refname)",
        "refs/auto",
    ).splitlines()
    assert all(ref not in live_refs for ref in expired)
    assert read(p) == "latest" and note.read_text() == "latest-note"
    latest = [e for e in await s.graph_entries() if e.kind == "auto"]
    assert len(latest) == 1
    trace = out / "manual.trace"
    r._git_process_env["GIT_TRACE"] = str(trace)
    preview = await s.gc(**who, compact=True, dry_run=True, all_sessions=True)
    assert not preview.deleted_refs and len(calls) == 1
    m = Measure()
    compact = await s.gc(**who, compact=True, all_sessions=True)
    log("manual_return_seconds", round(now() - m.started, 3))
    assert not compact.deleted_refs
    if side == "fix":
        await wait_for_gc(m, s, r, trace, "manual")
        assert len(calls) == 2 and "--auto" not in calls[-1]["command"]
    else:
        m.end("manual")
        assert len(calls) == 1
    log("calls", calls)
    log("after_manual", size(r))
    present = check_objects(r, oids)
    log("after_manual_present", present)
    assert all(present[k] for k in ("recent_orphan", "kept_db", "kept_file"))
    assert r.ref_exists(saved.ref)
    for target, expected in [
        (saved.commit, "permanent"),
        (latest[0].commit, "latest"),
    ]:
        await s.restore_with_files(
            **who,
            target=target,
            selected_files=("doc.txt",),
        )
        assert read(p) == expected and note.read_text() == expected + "-note"
        print("Restored conversation and file version", expected, flush=True)
    log("restore", "both versions OK")
    if pack.exists():
        log("pack_after_restore_mtime_ns", pack.stat().st_mtime_ns)
    git_slow(r, "fsck", "--full", "--no-dangling")
    log("fsck", "OK")
    await rt.flush_and_close_all()
    if side == "fix":
        assert not any(
            present[k]
            for k in ("expired_packed", "expired_db", "expired_file")
        ), present
    log("complete", True)


asyncio.run(main())
