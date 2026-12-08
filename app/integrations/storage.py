"""Private document storage: local folder (simulation/test) or a private Supabase Storage bucket.

Object names are generated from the SHA-256 of the content - original filenames are never
used as paths. Writes are idempotent (same content -> same object).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

import httpx

from app.config import Settings


class Storage(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes, content_type: str) -> str: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...


def object_key(sha256: str, ext: str) -> str:
    ext = ext if ext in {"pdf", "doc", "docx", "bin"} else "bin"
    return f"attachments/{sha256[:2]}/{sha256}.{ext}"


class LocalStorage(Storage):
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root not in p.parents:
            raise ValueError("storage key escapes storage root")
        return p

    def put(self, key: str, data: bytes, content_type: str) -> str:
        p = self._path(key)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(p)
        return key

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        p = self._path(key)
        if p.exists():
            p.unlink()


class SupabaseStorage(Storage):
    def __init__(self, url: str, service_key: str, bucket: str):
        self.base = url.rstrip("/") + "/storage/v1"
        self.bucket = bucket
        self.headers = {"Authorization": f"Bearer {service_key}", "apikey": service_key}
        self.client = httpx.Client(timeout=60)

    def ensure_private_bucket(self) -> None:
        r = self.client.get(f"{self.base}/bucket/{self.bucket}", headers=self.headers)
        if r.status_code == 200:
            if r.json().get("public"):
                raise RuntimeError(f"Supabase bucket '{self.bucket}' is PUBLIC; resumes must be private.")
            return
        r = self.client.post(f"{self.base}/bucket", headers=self.headers,
                             json={"id": self.bucket, "name": self.bucket, "public": False})
        r.raise_for_status()

    def put(self, key: str, data: bytes, content_type: str) -> str:
        r = self.client.post(f"{self.base}/object/{self.bucket}/{key}", content=data,
                             headers={**self.headers, "Content-Type": content_type, "x-upsert": "true"})
        r.raise_for_status()
        return key

    def get(self, key: str) -> bytes:
        r = self.client.get(f"{self.base}/object/{self.bucket}/{key}", headers=self.headers)
        r.raise_for_status()
        return r.content

    def delete(self, key: str) -> None:
        self.client.request("DELETE", f"{self.base}/object/{self.bucket}", headers=self.headers,
                            json={"prefixes": [key]})


def build_storage(settings: Settings) -> Storage:
    if settings.storage_backend == "supabase":
        st = SupabaseStorage(settings.supabase_url, settings.supabase_service_role_key, settings.supabase_bucket)
        st.ensure_private_bucket()
        return st
    return LocalStorage(settings.local_storage_dir)
