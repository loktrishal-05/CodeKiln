import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.packaging.packager import verify_manifest, write_manifest
from codekiln.storage import MemoryStore, S3Store, StorageError, download_package, upload_package


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.last_body = None

    def put_object(self, *, Bucket, Key, Body):
        self.objects[Bucket, Key] = Body

    def get_object(self, *, Bucket, Key):
        self.last_body = BytesIO(self.objects[Bucket, Key])
        return {"Body": self.last_body}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix):
        yield {}
        for bucket, key in self.objects:
            if bucket == Bucket and key.startswith(Prefix):
                yield {"Contents": [{"Key": key}]}


@pytest.fixture
def package(tmp_path: Path) -> Path:
    root = tmp_path / "test-task"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "data.bin").write_bytes(b"\x00\xff\r\n")
    (root / "instruction.md").write_bytes(b"Build a feature.\n")
    write_manifest(root)
    return root


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_round_trip(package: Path, tmp_path: Path):
    store = MemoryStore()
    upload_package(store, package)
    assert list(store.objects)[-1] == f"{package.name}/manifest.sha256"
    dest = tmp_path / "empty"
    dest.mkdir()
    download_package(store, package.name, dest)
    assert _files(dest) == _files(package)


@pytest.mark.parametrize("manifest", [False, True])
def test_upload_refuses_tampering(package: Path, manifest: bool):
    store = MemoryStore()
    filename = "manifest.sha256" if manifest else "instruction.md"
    (package / filename).write_bytes(b"tampered")
    with pytest.raises(StorageError, match="manifest verification failed"):
        upload_package(store, package)
    assert not store.objects


def test_download_removes_partial_package(package: Path, tmp_path: Path):
    store = MemoryStore()
    upload_package(store, package)
    store.put(f"{package.name}/tests/data.bin", b"tampered")
    dest = tmp_path / "partial"
    with pytest.raises(StorageError, match="manifest verification failed"):
        download_package(store, package.name, dest)
    assert not dest.exists()
    assert set(tmp_path.iterdir()) == {package}


def test_tampered_hosted_object_is_rejected_on_download(package: Path, tmp_path: Path):
    store = MemoryStore()
    upload_package(store, package)
    store.put(f"{package.name}/tests/data.bin", b"tampered")
    with pytest.raises(StorageError, match="manifest verification failed"):
        download_package(store, package.name, tmp_path / "partial")
    assert not (tmp_path / "partial").exists()


@pytest.mark.parametrize("smuggled", ["tests/manifest.sha256", "__pycache__/x.pyc", "tests/__pycache__/y.pyc", "extra.txt"])
def test_upload_refuses_any_unlisted_file_even_ones_the_local_seal_ignores(package: Path, smuggled: str):
    path = package / smuggled
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"smuggled after sealing")
    store = MemoryStore()
    with pytest.raises(StorageError, match="manifest verification failed"):
        upload_package(store, package)
    assert store.objects == {}  # nothing left the machine


@pytest.mark.parametrize("key", ["../outside", "nest/../../outside", "/absolute", "C:/drive",
                                 "C:drive", r"nest\..\outside", "file:stream", ".. /outside"])
def test_download_rejects_unsafe_keys(package: Path, tmp_path: Path, key: str):
    store = MemoryStore()
    upload_package(store, package)
    store.put(f"{package.name}/{key}", b"unsafe")
    dest = tmp_path / "partial"
    with pytest.raises(StorageError, match="unsafe package path"):
        download_package(store, package.name, dest)
    assert not dest.exists()
    assert not (tmp_path / "outside").exists()


def test_download_keeps_existing_files(tmp_path: Path):
    dest = tmp_path / "existing"
    dest.mkdir()
    marker = dest / "keep.txt"
    marker.write_bytes(b"keep")
    with pytest.raises(StorageError, match="new or empty directory"):
        download_package(MemoryStore(), "task", dest)
    assert marker.read_bytes() == b"keep"


def test_skips_sealed_secrets(package: Path, tmp_path: Path):
    for name in (".env", ".env.local", ".ENV.production", "tests/private.key", "tests/cert.PEM"):
        (package / name).write_bytes(b"private")
    original_manifest = write_manifest(package).read_bytes()
    store = MemoryStore()
    upload_package(store, package)
    dest = tmp_path / "filtered"
    download_package(store, package.name, dest)
    assert set(_files(dest)) == {"instruction.md", "tests/data.bin", "manifest.sha256"}
    assert verify_manifest(dest) and (package / "manifest.sha256").read_bytes() == original_manifest


@pytest.mark.parametrize("directory", [False, True])
def test_upload_rejects_escaping_symlink(package: Path, tmp_path: Path, directory: bool):
    target = tmp_path / "outside"
    if directory:
        target.mkdir()
    else:
        target.write_bytes(b"private")
    try:
        (package / "escape").symlink_to(target, target_is_directory=directory)
    except OSError as e:
        if getattr(e, "winerror", None) != 1314:
            raise
        pytest.skip("Windows symlink creation requires Developer Mode or elevated privileges")
    write_manifest(package)
    store = MemoryStore()
    with pytest.raises(StorageError, match="link escapes"):
        upload_package(store, package)
    assert not store.objects


def test_s3_store_with_fake_client(package: Path, tmp_path: Path):
    client = FakeS3()
    store = S3Store(client, "bucket", "/releases/team/")
    upload_package(store, package)
    client.put_object(Bucket="other", Key=f"releases/team/{package.name}/foo", Body=b"other")
    client.put_object(Bucket="bucket", Key=f"releases/other/{package.name}/foo", Body=b"other")
    assert list(client.objects)[:3] == [
        ("bucket", f"releases/team/{package.name}/{key}")
        for key in ("instruction.md", "tests/data.bin", "manifest.sha256")
    ]
    dest = tmp_path / "fetched"
    download_package(store, package.name, dest)
    assert _files(dest) == _files(package)
    assert client.last_body.closed


def test_cli_round_trip_and_verification_errors(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeS3()
    endpoints = []

    def client(service, *, endpoint_url):
        assert service == "s3"
        endpoints.append(endpoint_url)
        return fake

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=client))
    runner = CliRunner()
    url = "s3://bucket/releases"
    endpoint = "https://storage.example"
    other = tmp_path / "second-task"
    other.mkdir()
    (other / "instruction.md").write_bytes(b"Another feature.\n")
    write_manifest(other)
    publish = ["publish", str(package), "--to", url, "--endpoint-url", endpoint]
    dest = tmp_path / "fetched"
    fetch = ["fetch", package.name, "--from", url, "--dest", str(dest)]
    assert runner.invoke(app, ["publish", str(package), str(other), *publish[2:]]).exit_code == 0
    assert ("bucket", "releases/second-task/manifest.sha256") in fake.objects
    assert runner.invoke(app, fetch).exit_code == 0
    assert endpoints == [endpoint, None] and _files(dest) == _files(package)
    (package / "instruction.md").write_bytes(b"tampered")
    result = runner.invoke(app, publish)
    assert result.exit_code == 2 and "manifest verification failed" in result.output
    fake.objects["bucket", f"releases/{package.name}/instruction.md"] = b"tampered"
    result = runner.invoke(app, [*fetch[:-1], str(tmp_path / "partial")])
    assert result.exit_code == 2 and "manifest verification failed" in result.output


@pytest.mark.parametrize("args, message", [
    (["publish", "task", "--to", "https://bucket"], "invalid S3 URL"),
    (["fetch", "task", "--from", "s3://", "--dest", "out"], "invalid S3 URL"),
    (["fetch", "task", "--from", "s3://user:private@bucket", "--dest", "out"], "invalid S3 URL"),
    (["publish", "task", "--to", "s3://bucket", "--endpoint-url", "bad"], "invalid endpoint URL"),
    (["publish", "task", "--to", "s3://bucket"], "codekiln[s3]"),
])
def test_cli_configuration_errors(monkeypatch: pytest.MonkeyPatch, args: list[str], message: str):
    monkeypatch.setitem(sys.modules, "boto3", None)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2 and message in result.output
    assert "private" not in result.output
