from runbackup import *
import errno
from unittest.mock import patch

seed()
existing = {f: hashlib.sha256(f.read_bytes()).hexdigest() for f in backup.glob("*.zip")}
assert len(existing) == 4
name, module = version, create
for case in [
    "cancel-signing",
    "signing-error",
    "write-error",
    "publish-error",
    "cancel-publish",
]:
    stop = threading.Event()
    meta = BackupMeta(id=f"check-{name}-{case}", name="probe", scope=scope)
    dest = backup / (meta.id + ".zip")
    real_replace = Path.replace
    real_write = zipfile.ZipFile.writestr

    def moving(p, target):
        if target == dest and case == "publish-error":
            raise PermissionError("publish error")
        ret = real_replace(p, target)
        if target == dest and case == "cancel-publish":
            stop.set()
        return ret

    def writing(zf, entry, *a, **kw):
        if case == "write-error" and entry == "meta.json":
            raise OSError(errno.ENOSPC, "simulated write error")
        return real_write(zf, entry, *a, **kw)

    sigmod = module
    real_sign = sigmod.compute_signature

    def signing(*args, **kw):
        if case == "signing-error":
            raise OSError("simulated signing failure")
        if case == "cancel-signing":
            stop.set()
        return real_sign(*args, **kw)

    with patch.object(sigmod, "compute_signature", signing), patch.object(
        Path, "replace", moving
    ), patch.object(zipfile.ZipFile, "writestr", writing):
        try:
            module.create_backup(meta, ["default"], lambda _: None, stop)
            status = "success"
        except module.BackupCancelled:
            status = "cancelled"
        except OSError:
            status = "failed"
    tmp = list(backup.glob(meta.id + "*.tmp"))
    print(name, case, status, "published", dest.exists(), "tmp", len(tmp))
    assert not tmp
    assert (
        status == ("cancelled" if case.startswith("cancel") else "failed")
        and not dest.exists()
    )
    assert all(
        hashlib.sha256(p.read_bytes()).hexdigest() == v for p, v in existing.items()
    )
bad = backup / "invalid.tmp"
with zipfile.ZipFile(artifact / "fixed.zip") as z, zipfile.ZipFile(
    bad, "w", zipfile.ZIP_DEFLATED
) as out:
    for file in z.namelist():
        out.writestr(
            file, b"changed" if file.endswith("attachment.bin") else z.read(file)
        )
try:
    storage._import_sync(bad, overwrite=True)
    raise AssertionError("should have rejected modified data")
except BackupValidationError as e:
    print("tampered data", e.code)
    assert e.code == "backup_signature_mismatch"
bad.unlink()
assert all(hashlib.sha256(p.read_bytes()).hexdigest() == v for p, v in existing.items())
print("Existing 4 archives still byte-identical")
