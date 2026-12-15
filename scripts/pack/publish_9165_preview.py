"""One-off preview for the fork. No production or root-level destination."""
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.request

from check_plugin_versions import _archive_identity, check_release
from patch_main_index import patch_index

ROOT = Path("dist/plugins")
BUCKET = "qwenpawtest"
ENDPOINT = "oss-cn-beijing.aliyuncs.com"
CDN = f"https://{BUCKET}.{ENDPOINT}"
PREFIX = "previews/pr-9165/7de5c3867/"
# Content identities from a clean build of 7de5c3867, independent of ZIP times.
EXPECTED = {
    "qwenpaw-harness-claude-code-1.0.4": "989af9c78eae5311efa333370d7af5653c103cecb31c1c4a88ce29d4909f0d3a",
    "qwenpaw-harness-codex-1.1.2": "c38d3c30e170c38f7ded4d20a9b5b2d60d6f67636a4dd670d5f8bb1e329d8ad6",
}


def validate():
    index = json.loads((ROOT / "index.json").read_bytes())
    if set(index["files"]) != set(EXPECTED):
        raise ValueError("Unexpected catalog")
    for name, digest in EXPECTED.items():
        entry = index["files"][name]
        plugin, version = name.rsplit("-", 1)
        rel = f"harness/{plugin}/{name}.zip"
        payload = (ROOT / rel).read_bytes()
        identity = _archive_identity(payload, "harness")
        if (identity["plugin_id"] != plugin or identity["version"] != version
                or identity["content_sha256"] != digest
                or entry["url"] != "/files/plugins/" + rel
                or entry["sha256"] != hashlib.sha256(payload).hexdigest()):
            raise ValueError(f"Unexpected build for {name}: {identity}")
        print("Verified clean build contents", name, digest)
    return index


class PreviewStore:
    def __init__(self, index):
        import oss2
        if os.environ["TEST_BUCKET"] != BUCKET or os.environ["TEST_CDN"].rstrip("/") != CDN:
            raise ValueError("Refusing non-test repository configuration")
        self.allowed = {"metadata/index.json", "metadata/plugins/index.json"}
        for entry in index["files"].values():
            self.allowed.add(entry["url"][1:])
            self.allowed.add("metadata/plugins/release-identities/harness/"
                             + entry["plugin_id"] + "/" + entry["version"] + ".json")
        self.missing = oss2.exceptions.NoSuchKey
        self.bucket = oss2.Bucket(
            oss2.Auth(os.environ["OSS_ACCESS_KEY_ID"], os.environ["OSS_ACCESS_KEY_SECRET"]),
            "https://" + ENDPOINT, BUCKET,
        )

    def read(self, key):
        if key not in self.allowed or ".." in key or key.startswith("/"):
            raise ValueError("Unexpected preview key")
        try:
            return self.bucket.get_object(PREFIX + key).read()
        except self.missing:
            return None

    def create(self, key, data, *, public=False):
        old = self.read(key)
        if old is not None:
            return old
        headers = {"x-oss-forbid-overwrite": "true", "Content-Type":
                   "application/zip" if key.endswith(".zip") else "application/json"}
        if public:
            headers["x-oss-object-acl"] = "public-read"
        self.bucket.put_object(PREFIX + key, data, headers=headers)
        if self.read(key) != data:
            raise ValueError("Upload verification failed: " + key)
        print("Created", PREFIX + key)
        return data


def publish():
    store = PreviewStore(validate())
    check_release(ROOT, store, publish=True)
    index = validate()
    for entry in index["files"].values():
        with urllib.request.urlopen(CDN + "/" + PREFIX + entry["url"][1:], timeout=30) as r:
            if hashlib.sha256(r.read()).hexdigest() != entry["sha256"]:
                raise ValueError("Public package checksum mismatch")
    for key, record in [
        ("metadata/plugins/index.json", index),
        ("metadata/index.json", patch_index({"version": "1.0"})),
    ]:
        data = store.create(key, json.dumps(record, indent=2).encode(), public=True)
        old = json.loads(data)
        if old.get("products") != record.get("products") or old.get("files", {}).keys() != record.get("files", {}).keys():
            raise ValueError("Unexpected preview index")
        for name, row in record.get("files", {}).items():
            if old["files"][name]["sha256"] != row["sha256"] or old["files"][name]["url"] != row["url"]:
                raise ValueError("Conflicting preview index")
        with urllib.request.urlopen(CDN + "/" + PREFIX + key, timeout=30) as r:
            if r.read() != data:
                raise ValueError("Public index mismatch")
        print("Verified", CDN + "/" + PREFIX + key)


if __name__ == "__main__":
    if sys.argv[1:] == ["--publish"]:
        publish()
    else:
        validate()
