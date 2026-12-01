"""Copy a dataset to the owner's S3 and delete local files only after verification.

Credentials are read from MongoDB into the boto3 client and are not written
to a file, the dataset document, or the log.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .SCLib_StoragePolicy import (
    converted_root,
    inventory_problems,
    load_s3_settings,
    public_s3,
    settings_complete,
    upload_root,
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def local_inventory(dataset_uuid: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Path]]:
    """Map s3 key suffix -> {size, sha256} and the local path for each file."""
    inventory: Dict[str, Dict[str, Any]] = {}
    paths: Dict[str, Path] = {}
    roots = (("upload", Path(upload_root()) / dataset_uuid),
             ("converted", Path(converted_root()) / dataset_uuid))
    for label, root in roots:
        if not root.is_dir():
            continue
        for file_path in root.rglob("*"):
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(root).as_posix()
            key = f"{label}/{relative}"
            inventory[key] = {"size": file_path.stat().st_size, "sha256": _sha256_file(file_path)}
            paths[key] = file_path
    return inventory, paths


def dataset_prefix(settings: Dict[str, Any], dataset_uuid: str) -> str:
    base = (settings.get("prefix") or "").strip().strip("/")
    return f"{base}/{dataset_uuid}".strip("/") if base else dataset_uuid


def object_key(prefix: str, relative: str) -> str:
    return f"{prefix}/{relative}"


def _client(settings: Dict[str, Any]):
    import boto3
    from botocore.config import Config

    endpoint = (settings.get("endpoint") or "").strip()
    return boto3.client(
        "s3",
        endpoint_url=endpoint or None,
        region_name=(settings.get("region") or "us-east-1").strip() or "us-east-1",
        aws_access_key_id=settings.get("access_key_id"),
        aws_secret_access_key=settings.get("secret_access_key"),
        config=Config(s3={"addressing_style": "path"} if endpoint else {}),
    )


def _remote_inventory(client, bucket: str, prefix: str) -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix.rstrip("/") + "/"):
        for item in page.get("Contents") or []:
            key = item["Key"]
            relative = key[len(prefix.rstrip("/") + "/"):]
            if not relative or relative.endswith("/"):
                continue
            head = client.head_object(Bucket=bucket, Key=key)
            meta = head.get("Metadata") or {}
            found[relative] = {
                "size": int(item.get("Size") or 0),
                "sha256": (meta.get("sha256") or "").strip(),
                "key": key,
            }
    return found


def _upload_missing(client, bucket: str, prefix: str, local: Dict[str, Dict[str, Any]],
                    paths: Dict[str, Path], remote: Dict[str, Dict[str, Any]]) -> None:
    problems = inventory_problems(local, remote)
    needed = set(problems["missing"]) | set(problems["mismatched"])
    for relative in sorted(needed):
        key = object_key(prefix, relative)
        extra = {"Metadata": {"sha256": local[relative]["sha256"]}}
        try:
            client.upload_file(
                str(paths[relative]), bucket, key,
                ExtraArgs={**extra, "ChecksumAlgorithm": "SHA256"},
            )
        except Exception:
            client.upload_file(str(paths[relative]), bucket, key, ExtraArgs=extra)


def _idx_uri(bucket: str, prefix: str, local: Dict[str, Dict[str, Any]]) -> str:
    idx = [key for key in local if key.endswith("/visus.idx") or key.endswith("visus.idx")]
    chosen = sorted(idx)[0] if idx else ""
    if chosen:
        return f"s3://{bucket}/{object_key(prefix, chosen)}"
    return f"s3://{bucket}/{prefix}/"


def _delete_local(dataset_uuid: str) -> None:
    for root in (Path(upload_root()) / dataset_uuid, Path(converted_root()) / dataset_uuid):
        if root.is_dir():
            shutil.rmtree(root)


def perform_move(collection, dataset: Dict[str, Any]) -> Dict[str, Any]:
    """Copy, verify, record, then delete local files. Leave locals if verify fails."""
    dataset_uuid = dataset["uuid"]
    email = ""
    for key in ("user_email", "user", "owner"):
        value = dataset.get(key)
        if isinstance(value, str) and value.strip():
            email = value.strip().lower()
            break
    settings = load_s3_settings(email)
    if not settings_complete(settings):
        _fail(collection, dataset_uuid, "S3 settings are incomplete")
        return {"ok": False, "error": "S3 settings are incomplete"}

    local, paths = local_inventory(dataset_uuid)
    if not local:
        _fail(collection, dataset_uuid, "No local files to move")
        return {"ok": False, "error": "No local files to move"}

    bucket = public_s3(settings)["bucket"]
    prefix = dataset_prefix(settings, dataset_uuid)
    endpoint = public_s3(settings)["endpoint"]
    client = _client(settings)
    try:
        remote = _remote_inventory(client, bucket, prefix)
        _upload_missing(client, bucket, prefix, local, paths, remote)
        remote = _remote_inventory(client, bucket, prefix)
        problems = inventory_problems(local, remote)
        if problems["missing"] or problems["mismatched"]:
            message = (
                f"S3 verify failed: {len(problems['missing'])} missing, "
                f"{len(problems['mismatched'])} mismatched. Local files were kept."
            )
            _fail(collection, dataset_uuid, message, problems)
            return {"ok": False, "error": message, **problems}

        uri = _idx_uri(bucket, prefix, local)
        total = sum(int(item["size"]) for item in local.values())
        verified = {
            "file_count": len(local),
            "total_bytes": total,
            "verified_at": datetime.now(timezone.utc),
            "endpoint": endpoint,
            "bucket": bucket,
            "prefix": prefix,
        }
        collection.update_one(
            {"uuid": dataset_uuid},
            {"$set": {"s3_verify": verified, "updated_at": datetime.now(timezone.utc)}},
        )
        remote_again = _remote_inventory(client, bucket, prefix)
        recheck = inventory_problems(local, remote_again)
        if recheck["missing"] or recheck["mismatched"]:
            _fail(collection, dataset_uuid, "S3 verify failed on the second check. Local files were kept.", recheck)
            return {"ok": False, "error": "second verify failed", **recheck}
    finally:
        client.close()
        settings.clear()
    _delete_local(dataset_uuid)
    collection.update_one(
        {"uuid": dataset_uuid},
        {"$set": {
            "google_drive_link": uri,
            "storage_backend": "s3",
            "status": dataset.get("status_before_s3_move") or "done",
            "updated_at": datetime.now(timezone.utc),
        },
         "$unset": {"s3_move_error": "", "s3_move_problems": ""}},
    )
    return {"ok": True, "uri": uri, "file_count": len(local), "total_bytes": total}


def abort_partial(collection, dataset: Dict[str, Any]) -> Dict[str, Any]:
    """Delete this move's S3 prefix. Does not remove local files."""
    dataset_uuid = dataset["uuid"]
    email = ""
    for key in ("user_email", "user", "owner"):
        value = dataset.get(key)
        if isinstance(value, str) and value.strip():
            email = value.strip().lower()
            break
    settings = load_s3_settings(email)
    if not settings_complete(settings):
        return {"ok": False, "error": "S3 settings are incomplete"}
    if (dataset.get("storage_backend") == "s3" and dataset.get("s3_verify")
            and not local_inventory(dataset_uuid)[0]):
        return {"ok": False, "error": "Dataset is already on S3 and the local copy is gone"}
    bucket = public_s3(settings)["bucket"]
    prefix = dataset_prefix(settings, dataset_uuid)
    client = _client(settings)
    deleted = 0
    try:
        remote = _remote_inventory(client, bucket, prefix)
        keys = [{"Key": item["key"]} for item in remote.values()]
        for start in range(0, len(keys), 1000):
            batch = keys[start:start + 1000]
            if batch:
                client.delete_objects(Bucket=bucket, Delete={"Objects": batch})
                deleted += len(batch)
    finally:
        client.close()
        settings.clear()
    collection.update_one(
        {"uuid": dataset_uuid},
        {"$set": {"status": dataset.get("status_before_s3_move") or "done", "updated_at": datetime.now(timezone.utc)},
         "$unset": {"s3_verify": "", "s3_move_error": "", "s3_move_problems": ""}},
    )
    return {"ok": True, "deleted": deleted}


def _fail(collection, dataset_uuid: str, message: str, problems: Dict[str, List[str]] = None) -> None:
    payload = {
        "status": "s3 move failed",
        "s3_move_error": message,
        "updated_at": datetime.now(timezone.utc),
    }
    if problems is not None:
        payload["s3_move_problems"] = {
            "missing": len(problems.get("missing") or []),
            "mismatched": len(problems.get("mismatched") or []),
        }
    collection.update_one({"uuid": dataset_uuid}, {"$set": payload})
