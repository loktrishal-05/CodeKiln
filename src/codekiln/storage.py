"""Publish and fetch sealed packages using host-side object storage."""

import hashlib
import ntpath
import re
import sys
from collections.abc import Iterable, Iterator
from contextlib import closing
from importlib import import_module
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Any, Protocol, cast
from urllib.parse import unquote, urlsplit

from codekiln.packaging.packager import verify_manifest

_MANIFEST = "manifest.sha256"


class StorageError(ValueError):
    pass


class Store(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def list(self, prefix: str) -> Iterable[str]: ...


class MemoryStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def list(self, prefix: str) -> Iterator[str]:
        return (key for key in self.objects if key.startswith(prefix))


class S3Store:
    def __init__(self, client: Any, bucket: str, prefix: str) -> None:
        self.client = client
        self.bucket = bucket
        prefix = prefix.strip("/")
        self.prefix = f"{prefix}/" if prefix else ""

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=data)

    def get(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=self.prefix + key)
        with closing(response["Body"]) as body:
            return cast(bytes, body.read())

    def list(self, prefix: str) -> Iterator[str]:
        pages = self.client.get_paginator("list_objects_v2")
        for page in pages.paginate(Bucket=self.bucket, Prefix=self.prefix + prefix):
            for item in page.get("Contents", []):
                key: str = item["Key"]
                yield key.removeprefix(self.prefix)


def open_s3(url: str, endpoint_url: str | None = None) -> S3Store:
    try:
        location = urlsplit(url)
        if (location.scheme != "s3"
                or not re.fullmatch(r"[A-Za-z0-9](?:[\w.-]*[A-Za-z0-9])?", location.netloc, re.ASCII)
                or any(c.isspace() or c in "\\?#" for c in url)):
            raise ValueError
    except ValueError:
        raise StorageError("invalid S3 URL; expected s3://bucket/prefix") from None

    if endpoint_url is not None:
        try:
            endpoint = urlsplit(endpoint_url)
            if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname
                    or endpoint.port == 0 or endpoint.username is not None
                    or any(c.isspace() or c in "\\?#" for c in endpoint_url)):
                raise ValueError
        except ValueError:
            raise StorageError("invalid endpoint URL; expected an HTTP or HTTPS URL") from None

    try:
        boto3 = import_module("boto3")
    except ImportError:
        raise StorageError('S3 support is not installed; run pip install "codekiln[s3]"') from None
    return S3Store(boto3.client("s3", endpoint_url=endpoint_url), location.netloc,
                   unquote(location.path))


def _path_parts(path: str) -> list[str]:
    parts = path.split("/")
    for part in parts:
        if sys.version_info >= (3, 13):
            reserved = ntpath.isreserved(part)
        else:
            reserved = PureWindowsPath(part).is_reserved()
        if (not part or part in {".", ".."} or part.endswith((" ", ".")) or reserved
                or any(c in '\\:<>"|?*' or ord(c) < 32 for c in part)):
            raise StorageError("unsafe package path")
    return parts


def _package_prefix(name: str) -> str:
    if len(_path_parts(name)) != 1:
        raise StorageError("expected a single package name")
    return f"{name}/"


def _secret(path: Path) -> bool:
    return any(part.lower() == ".env" or part.lower().startswith(".env.")
               or part.lower().endswith((".key", ".pem")) for part in path.parts)


def _verify(root: Path, *, strict: bool = False) -> None:
    try:
        valid = verify_manifest(root, strict=strict)
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise StorageError("package manifest verification failed")


def upload_package(store: Store, package_dir: Path) -> None:
    prefix = _package_prefix(package_dir.absolute().name)
    if package_dir.is_symlink() or package_dir.is_junction():
        raise StorageError("expected a package directory, not a directory link")
    root = package_dir.resolve()
    files: dict[str, Path] = {}
    skipped: set[str] = set()
    for path in root.rglob("*"):
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise StorageError("package link escapes the package directory")
        if path.is_file():
            relative = path.relative_to(root)
            key = relative.as_posix()
            if _secret(relative) or _secret(resolved.relative_to(root)):
                skipped.add(key)
            else:
                _path_parts(key)
                files[key] = resolved

    _verify(root, strict=True)  # nothing unlisted (not even __pycache__) may ride along under the seal
    if _MANIFEST not in files:
        raise StorageError("package manifest cannot be uploaded")
    manifest = files.pop(_MANIFEST).read_bytes()
    expected = {key: digest for line in manifest.decode().splitlines()
                for digest, key in [line.split("  ", 1)]}
    hosted = {key: digest for key, digest in expected.items() if key not in skipped}
    if hosted.keys() != files.keys():
        raise StorageError("package manifest verification failed")
    blobs: dict[str, bytes] = {}
    for key, path in sorted(files.items()):  # check every file before the first byte leaves the machine
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != hosted[key]:
            raise StorageError("package manifest verification failed")
        blobs[key] = data
    for key, data in blobs.items():
        store.put(prefix + key, data)
    if hosted != expected:
        manifest = "".join(f"{digest}  {key}\n" for key, digest in sorted(hosted.items())).encode()
    store.put(prefix + _MANIFEST, manifest)


def download_package(store: Store, name: str, dest: Path) -> None:
    prefix = _package_prefix(name)
    if (dest.is_symlink() or dest.is_junction()
            or (dest.exists() and (not dest.is_dir() or any(dest.iterdir())))):
        raise StorageError("destination must be a new or empty directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        staging = Path(tmp) / "package"
        staging.mkdir()
        for key in store.list(prefix):
            if not key.startswith(prefix):
                raise StorageError("object key is outside the package prefix")
            path = staging.joinpath(*_path_parts(key[len(prefix):]))
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as file:
                file.write(store.get(key))
        _verify(staging, strict=True)
        if dest.exists():
            dest.rmdir()  # Windows cannot replace even an empty directory.
        staging.rename(dest)
