"""Local disk quota, free-space watermark, and S3 rate consent.

S3 access keys live only on the MongoDB user_profile document. This module
reads them into memory for a move and does not write them to disk.
"""

from __future__ import annotations

import os
import re
import shutil
from typing import Any, Dict, Optional

TB_BYTES = 10 ** 12
GIB = 1024 ** 3

DEFAULT_QUOTA_BYTES = 100 * GIB
DEFAULT_FREE_MIN_BYTES = 20 * GIB
DEFAULT_USD_PER_TB_MONTH = 10.0
DEFAULT_RATE_VERSION = "2026-12-10usd-tb"


class StorageRefused(Exception):
    """A new local write is not allowed."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def quota_bytes() -> int:
    raw = os.getenv("SC_LOCAL_QUOTA_BYTES", "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_QUOTA_BYTES


def free_min_bytes() -> int:
    raw = os.getenv("SC_DISK_FREE_MIN_BYTES", "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_FREE_MIN_BYTES


def usd_per_tb_month() -> float:
    raw = os.getenv("SC_S3_USD_PER_TB_MONTH", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_USD_PER_TB_MONTH
    except ValueError:
        value = DEFAULT_USD_PER_TB_MONTH
    return value if value >= 0 else DEFAULT_USD_PER_TB_MONTH


def rate_version() -> str:
    return os.getenv("SC_S3_RATE_VERSION", DEFAULT_RATE_VERSION).strip() or DEFAULT_RATE_VERSION


def visus_root() -> str:
    return os.getenv("VISUS_DATASETS", "/mnt/visus_datasets")


def upload_root() -> str:
    return os.getenv("JOB_IN_DATA_DIR", os.path.join(visus_root(), "upload"))


def converted_root() -> str:
    return os.getenv("JOB_OUT_DATA_DIR", os.path.join(visus_root(), "converted"))


def disk_free_bytes() -> Optional[int]:
    path = visus_root()
    probe = path if os.path.isdir(path) else os.path.dirname(path) or "/"
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return None


def monthly_usd(local_bytes: int, price: Optional[float] = None) -> float:
    rate = usd_per_tb_month() if price is None else price
    return round((max(0, int(local_bytes)) / TB_BYTES) * rate, 4)


def stored_bytes(doc: Dict[str, Any]) -> int:
    """Bytes recorded on a dataset. total_size is GiB, matching update_dataset_sizes."""
    if doc.get("local_bytes") not in (None, ""):
        try:
            return max(0, int(doc.get("local_bytes")))
        except (TypeError, ValueError):
            pass
    for key in ("total_size", "data_size"):
        try:
            gb = float(doc.get(key))
        except (TypeError, ValueError):
            continue
        if gb > 0:
            return int(gb * GIB)
    for key in ("raw_size", "total_size_bytes", "file_size", "size_bytes"):
        try:
            raw = int(doc.get(key))
        except (TypeError, ValueError):
            continue
        if raw > 0:
            return raw
    return 0


def counts_as_local(doc: Dict[str, Any]) -> bool:
    if (doc.get("storage_backend") or "local") == "s3" and doc.get("s3_verify"):
        return False
    return True


def owner_email(doc: Dict[str, Any]) -> str:
    for key in ("user_email", "user", "owner"):
        value = doc.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def quota_headroom(used_bytes: int, incoming_bytes: int, limit: Optional[int] = None) -> int:
    cap = quota_bytes() if limit is None else int(limit)
    return cap - (max(0, int(used_bytes)) + max(0, int(incoming_bytes)))


def consent_is_current(consent: Optional[Dict[str, Any]], endpoint: str, bucket: str) -> bool:
    if not isinstance(consent, dict):
        return False
    if (consent.get("rate_version") or "") != rate_version():
        return False
    if (consent.get("endpoint") or "") != (endpoint or ""):
        return False
    if (consent.get("bucket") or "") != (bucket or ""):
        return False
    try:
        accepted_rate = float(consent.get("usd_per_tb_month"))
    except (TypeError, ValueError):
        return False
    return accepted_rate == usd_per_tb_month()


def inventory_problems(local: Dict[str, Dict[str, Any]], remote: Dict[str, Dict[str, Any]]) -> Dict[str, list]:
    """Return keys that are missing or whose size or sha256 does not match."""
    missing = []
    mismatched = []
    for key, meta in sorted(local.items()):
        found = remote.get(key)
        if not found:
            missing.append(key)
            continue
        if int(found.get("size") or -1) != int(meta.get("size") or -2):
            mismatched.append(key)
            continue
        if (found.get("sha256") or "") != (meta.get("sha256") or ""):
            mismatched.append(key)
    return {"missing": missing, "mismatched": mismatched}


def public_s3(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    src = settings or {}
    return {
        "endpoint": (src.get("endpoint") or "").strip(),
        "region": (src.get("region") or "").strip(),
        "bucket": (src.get("bucket") or "").strip(),
        "prefix": (src.get("prefix") or "").strip().strip("/"),
        "access_key_id": (src.get("access_key_id") or "").strip(),
        "has_secret": bool(src.get("secret_access_key")),
    }


def settings_complete(settings: Optional[Dict[str, Any]]) -> bool:
    pub = public_s3(settings)
    return bool(pub["endpoint"] and pub["bucket"] and pub["access_key_id"] and pub["has_secret"])


def _collections():
    try:
        from .SCLib_MongoConnection import mongo_collection_by_type_context
    except ImportError:
        from SCLib_MongoConnection import mongo_collection_by_type_context
    return mongo_collection_by_type_context


def _email_query(email: str) -> Dict[str, Any]:
    pattern = {"$regex": f"^{re.escape(email)}$", "$options": "i"}
    return {"$or": [{"user": pattern}, {"user_email": pattern}, {"owner": pattern}, {"email": pattern}]}


def user_local_bytes(email: str) -> int:
    email = (email or "").strip().lower()
    if not email:
        return 0
    total = 0
    with _collections()("visstoredatas") as collection:
        cursor = collection.find(
            _email_query(email),
            {
                "user": 1, "user_email": 1, "owner": 1,
                "storage_backend": 1, "s3_verify": 1, "local_bytes": 1,
                "total_size": 1, "data_size": 1, "raw_size": 1,
                "total_size_bytes": 1, "file_size": 1, "size_bytes": 1,
            },
        )
        for doc in cursor:
            if owner_email(doc) != email:
                continue
            if counts_as_local(doc):
                total += stored_bytes(doc)
    return total


def assert_can_write_local(email: str, incoming_bytes: int) -> None:
    free = disk_free_bytes()
    minimum = free_min_bytes()
    if free is not None and free < minimum:
        raise StorageRefused(
            "disk_full",
            "The server does not have enough free disk for new data. "
            "Move a dataset to S3 or delete local files, then try again.",
        )
    incoming = max(0, int(incoming_bytes or 0))
    if free is not None and incoming > free:
        raise StorageRefused(
            "disk_full",
            "This upload is larger than the free space left on the server.",
        )
    used = user_local_bytes(email)
    if quota_headroom(used, incoming) < 0:
        raise StorageRefused(
            "over_quota",
            "This account is over its local storage quota. "
            "Accept the S3 rate and move a dataset off the server before uploading more.",
        )


def load_s3_settings(email: str) -> Dict[str, Any]:
    """Full settings, including the secret. Callers must not log or return this."""
    email = (email or "").strip().lower()
    with _collections()("user_profile") as collection:
        doc = collection.find_one(
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
            {"preferences.s3": 1, "email": 1},
        )
    prefs = (doc or {}).get("preferences") or {}
    s3 = prefs.get("s3") if isinstance(prefs.get("s3"), dict) else {}
    return dict(s3)


def save_s3_settings(email: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Merge S3 settings onto the user profile. Blank secret keeps the stored one."""
    email = (email or "").strip().lower()
    if not email:
        raise ValueError("email is required")
    current = load_s3_settings(email)
    merged = dict(current)
    for key in ("endpoint", "region", "bucket", "prefix", "access_key_id"):
        if key in fields and fields[key] is not None:
            merged[key] = str(fields[key]).strip()
    secret = fields.get("secret_access_key")
    if isinstance(secret, str) and secret.strip():
        merged["secret_access_key"] = secret.strip()
    merged["prefix"] = (merged.get("prefix") or "").strip().strip("/")
    with _collections()("user_profile") as collection:
        existing = collection.find_one(
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
            {"email": 1},
        )
        stored_email = (existing or {}).get("email") or email
        collection.update_one(
            {"email": stored_email},
            {"$set": {"preferences.s3": merged}},
            upsert=True,
        )
    return public_s3(merged)


def rate_quote(local_bytes: int, settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    pub = public_s3(settings)
    return {
        "rate_version": rate_version(),
        "usd_per_tb_month": usd_per_tb_month(),
        "local_bytes": int(local_bytes),
        "estimated_monthly_usd": monthly_usd(local_bytes),
        "endpoint": pub["endpoint"],
        "bucket": pub["bucket"],
        "prefix": pub["prefix"],
        "s3_ready": settings_complete(settings),
    }
