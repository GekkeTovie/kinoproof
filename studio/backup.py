#!/usr/bin/env python3
"""Back up the KinoProof studio store, server config and S3 gallery.

Runs from a systemd user timer on the VPS. The tarball contains the studio
store and mode-600 env files, so it is written with mode 600 (umask 077) into
a mode-700 backup directory. The gallery mirror copies changed objects from
the S3 bucket into a local folder so published runs survive a lost bucket.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from s3_store import GalleryStore, StoreError  # noqa: E402


def make_backup(store: Path | str, out: Path | str, configs: list[str] | None = None,
                gallery=None, stamp: str | None = None, keep: int = 7,
                mirror: bool = False) -> dict:
    store = Path(store)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out, 0o700)
    except OSError:
        pass
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    archive = out / f"kinoproof-{stamp}.tar.gz"
    tmp = archive.with_name(archive.name + ".tmp")
    old_umask = os.umask(0o077)
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            if store.exists():
                tar.add(store, arcname="store")
            used: set[str] = set()
            for raw in configs or []:
                path = Path(raw)
                if not path.is_file():
                    continue
                name = path.name
                if name in used:
                    name = f"{path.parent.name}-{name}"
                used.add(name)
                tar.add(path, arcname=f"config/{name}")
        os.chmod(tmp, 0o600)
        os.replace(tmp, archive)
    finally:
        os.umask(old_umask)
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    result = {"archive": str(archive), "removed_archives": prune_backups(out, keep)}
    if mirror:
        store_obj = gallery if gallery is not None else GalleryStore()
        if store_obj.configured():
            try:
                result["gallery"] = mirror_gallery(store_obj, out / "gallery")
            except StoreError as exc:
                result["gallery_error"] = str(exc)
        else:
            result["gallery_error"] = "gallery storage is not configured"
    return result


def prune_backups(out: Path | str, keep: int = 7) -> int:
    out = Path(out)
    keep = max(1, int(keep))
    archives = sorted(out.glob("kinoproof-*.tar.gz"))
    removed = 0
    for old in archives[:-keep]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def mirror_gallery(gallery, dest: Path | str, prefix: str = "gallery/") -> dict:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    keys = gallery.list_keys(prefix)
    written = 0
    total = 0
    for key in keys:
        rel = str(key).lstrip("/")
        if ".." in Path(rel).parts or rel.startswith("/"):
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        size = int(gallery.stat(key).get("size") or 0)
        total += size
        if target.exists() and target.stat().st_size == size:
            continue
        data = gallery.get_bytes(key)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        written += 1
    manifest = dest / ".mirror.json"
    manifest.write_text(json.dumps({"keys": len(keys), "bytes": total, "written": written,
                                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                                   indent=2), encoding="utf-8")
    return {"keys": len(keys), "bytes": total, "written": written}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--keep", type=int, default=7)
    ap.add_argument("--config", action="append", default=[], help="config file to include in the archive")
    ap.add_argument("--gallery", action="store_true", help="mirror the S3 gallery bucket")
    args = ap.parse_args()
    result = make_backup(args.store, args.out, configs=args.config, keep=args.keep, mirror=args.gallery)
    print(json.dumps(result))
    return 1 if result.get("gallery_error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
