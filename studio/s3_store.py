"""S3-backed gallery store for the KinoProof gallery on the NUC MinIO.

The studio publishes runs here and the public gallery reads from it through
small public routes on the studio server. Credentials come from the process
environment (a mode 600 env file on the server) and are never logged, returned
or written into published objects.

boto3 is imported lazily so local tests can use the same interface with a fake
store. The server itself stays importable without boto3.
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path

CONTENT_TYPES = {
    ".json": "application/json; charset=utf-8",
    ".mp4": "video/mp4",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".jsonl": "application/x-ndjson; charset=utf-8",
}


class StoreError(Exception):
    """Raised when the gallery storage cannot be reached or refuses a call."""


def content_type_for(name: str) -> str:
    suffix = Path(str(name)).suffix.lower()
    if suffix in CONTENT_TYPES:
        return CONTENT_TYPES[suffix]
    return mimetypes.guess_type(str(name))[0] or "application/octet-stream"


class GalleryStore:
    """Minimal S3 object store wrapper with logical keys (prefix applied here)."""

    def __init__(self, endpoint: str | None = None, bucket: str | None = None,
                 access_key: str | None = None, secret_key: str | None = None,
                 region: str | None = None, prefix: str | None = None, client=None):
        self.endpoint = (endpoint if endpoint is not None else os.environ.get("STUDIO_S3_ENDPOINT", "")).rstrip("/")
        self.bucket = bucket if bucket is not None else os.environ.get("STUDIO_S3_BUCKET", "")
        self.access_key = access_key if access_key is not None else os.environ.get("STUDIO_S3_ACCESS_KEY", "")
        self.secret_key = secret_key if secret_key is not None else os.environ.get("STUDIO_S3_SECRET_KEY", "")
        self.region = region or os.environ.get("STUDIO_S3_REGION", "us-east-1")
        self.prefix = (prefix if prefix is not None else os.environ.get("STUDIO_S3_PREFIX", "")).strip("/")
        self._client = client

    def configured(self) -> bool:
        if not self.bucket:
            return False
        return self._client is not None or bool(self.endpoint and self.access_key and self.secret_key)

    def _key(self, key: str) -> str:
        key = str(key).lstrip("/")
        return f"{self.prefix}/{key}" if self.prefix else key

    def _scrub(self, text: str) -> str:
        text = str(text)
        for secret in (self.secret_key, self.access_key):
            if secret:
                text = text.replace(secret, "[redacted]")
        return text[:200]

    def client(self):
        if self._client is None:
            if not self.configured():
                raise StoreError("Gallery storage is not configured.")
            try:
                import boto3
                from botocore.config import Config
            except ImportError:
                raise StoreError("The gallery client library (boto3) is not installed.") from None
            self._client = boto3.client(
                "s3", endpoint_url=self.endpoint,
                aws_access_key_id=self.access_key, aws_secret_access_key=self.secret_key,
                region_name=self.region,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                              connect_timeout=4, read_timeout=20, retries={"max_attempts": 1}),
            )
        return self._client

    @staticmethod
    def _missing(exc: Exception) -> bool:
        code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", "")) if hasattr(exc, "response") else ""
        return code in ("NoSuchKey", "404", "NotFound")

    def _fail(self, exc: Exception) -> StoreError:
        return StoreError(self._scrub(f"Gallery storage error: {type(exc).__name__}: {exc}"))

    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        try:
            self.client().put_object(Bucket=self.bucket, Key=self._key(key), Body=data,
                                     ContentType=content_type or content_type_for(key))
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._fail(exc) from None

    def put_file(self, key: str, path: Path, content_type: str | None = None) -> None:
        path = Path(path)
        try:
            with path.open("rb") as fh:
                self.client().put_object(Bucket=self.bucket, Key=self._key(key), Body=fh,
                                         ContentType=content_type or content_type_for(path.name))
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._fail(exc) from None

    def get_bytes(self, key: str) -> bytes:
        try:
            resp = self.client().get_object(Bucket=self.bucket, Key=self._key(key))
            return resp["Body"].read()
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._missing(exc):
                raise KeyError(key) from None
            raise self._fail(exc) from None

    def stat(self, key: str) -> dict:
        try:
            resp = self.client().head_object(Bucket=self.bucket, Key=self._key(key))
            return {"size": int(resp.get("ContentLength") or 0),
                    "content_type": resp.get("ContentType") or content_type_for(key)}
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._missing(exc):
                raise KeyError(key) from None
            raise self._fail(exc) from None

    def open_range(self, key: str, start: int, end: int):
        """Return a streaming body for bytes start..end (inclusive)."""
        try:
            resp = self.client().get_object(Bucket=self.bucket, Key=self._key(key),
                                            Range=f"bytes={start}-{end}")
            return resp["Body"]
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._missing(exc):
                raise KeyError(key) from None
            raise self._fail(exc) from None

    def list_keys(self, prefix: str) -> list[str]:
        logical_prefix = str(prefix).lstrip("/")
        full_prefix = self._key(logical_prefix)
        keys: list[str] = []
        try:
            client = self.client()
            token = None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": full_prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                resp = client.list_objects_v2(**kwargs)
                for item in resp.get("Contents") or []:
                    key = str(item.get("Key") or "")
                    if self.prefix and key.startswith(self.prefix + "/"):
                        key = key[len(self.prefix) + 1:]
                    keys.append(key)
                if not resp.get("IsTruncated"):
                    break
                token = resp.get("NextContinuationToken")
                if not token:
                    break
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._fail(exc) from None
        return keys

    def delete(self, key: str) -> None:
        try:
            self.client().delete_object(Bucket=self.bucket, Key=self._key(key))
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._fail(exc) from None


__all__ = ["GalleryStore", "StoreError", "content_type_for"]
