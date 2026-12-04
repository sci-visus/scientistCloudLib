"""
Central OpenVisus dataset resolution for ScientistCloud dashboards.

Dashboards receive portal parameters (uuid, server, name) and call
``resolve_openvisus_load_target()`` — they should not reimplement Mongo lookups,
converted/ vs remote policy, or direct-HTTPS vs materialized-idx logic.

Future: optional HTTP ``GET /api/v1/datasets/{uuid}/openvisus-load-target`` in
SCLib FastAPI so non-Python viewers use the same rules.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import requests

from .SCDash_dataset_resolver import (
    is_remote_dataset_identifier,
    resolve_local_idx_file,
)


def redact_url_secrets(url: object) -> str:
    """Mask credential-like query params / s3 userinfo for logs."""
    out = str(url or "").strip()
    if not out:
        return out
    if out.lower().startswith("s3://"):
        rest = out[5:]
        if "@" in rest:
            _userinfo, _, hostpath = rest.partition("@")
            out = f"s3://...@{hostpath}"
    for param in (
        "secret_key",
        "access_key",
        "secret_access_key",
        "access_key_id",
        "password",
        "token",
        "api_key",
        "apikey",
        "signature",
        "x-amz-signature",
        "x-amz-security-token",
        "x-amz-credential",
        "awsaccesskeyid",
    ):
        out = re.sub(
            rf"([?&]{re.escape(param)}=)[^&]*",
            r"\1...",
            out,
            flags=re.I,
        )
    return out


def is_s3_uri(url: object) -> bool:
    return isinstance(url, str) and url.strip().lower().startswith("s3://")


def is_http_remote(url: object) -> bool:
    if not isinstance(url, str):
        return False
    lower = url.strip().lower()
    return lower.startswith("http://") or lower.startswith("https://") or lower.startswith("pelican://")


def _server_is_remote(server: object) -> bool:
    return str(server or "").strip().lower() in ("true", "%20true", " true")


def prefer_direct_remote_openvisus() -> bool:
    """
    Whether to LoadDataset the remote HTTPS/S3 idx URL with query credentials.

    Default **True**: same as notebook ``ov.LoadDataset(https://…idx?access_key&secret_key)``.
    Never create converted/visus.idx proxy stubs for linked data.

    Legacy proxy path only if ``SC_OPENVISUS_USE_RESOLVED_IDX=1`` (and API allow-list).
    """
    if os.getenv("SC_OPENVISUS_USE_RESOLVED_IDX", "").lower() in ("1", "true", "yes", "on"):
        return False
    if os.getenv("SC_OPENVISUS_DIRECT_REMOTE", "1").lower() in ("0", "false", "no", "off"):
        return False
    return True


def normalize_remote_openvisus_url(url: str) -> str:
    """Append /visus.idx only when the URL path has no .idx filename."""
    candidate = str(url or "").strip()
    if not candidate:
        return candidate
    lower = candidate.lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return candidate
    parts = urlsplit(candidate)
    provided_name = os.path.basename(parts.path or "").strip()
    if re.search(r"\.idx$", provided_name, re.IGNORECASE):
        return candidate
    normalized_path = (parts.path or "").rstrip("/") + "/visus.idx"
    return urlunsplit((parts.scheme, parts.netloc, normalized_path, parts.query, parts.fragment))


def http_object_url_to_s3_uri(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    if parts.scheme not in ("http", "https"):
        return ""
    path_parts = [segment for segment in (parts.path or "").split("/") if segment]
    if len(path_parts) < 2:
        return ""
    return f"s3://{path_parts[0]}/{'/'.join(path_parts[1:])}"


def _valid_email_or_none(value: object) -> Optional[str]:
    if not value:
        return None
    candidate = str(value).strip()
    if not candidate:
        return None
    if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", candidate):
        return candidate
    return None


@dataclass
class OpenVisusLoadTarget:
    """What OpenVisus LoadDataset / setDataset should use."""

    load_url: str
    portal_uuid: str
    server: str
    name: str
    prefer_direct_remote: bool = True

    @property
    def is_remote(self) -> bool:
        return is_remote_dataset_identifier(self.load_url)

    @property
    def is_s3(self) -> bool:
        return is_s3_uri(self.load_url)


def _remote_from_mongo_document(
    document: dict,
    *,
    portal_uuid: str,
    name: str,
) -> Tuple[str, str]:
    """Return (load_url, display_uuid) preferring HTTPS google_drive_link."""
    source_path = str(document.get("source_path") or "").strip()
    source_type = str(document.get("source_type") or "").strip().lower()
    google_drive_link = str(document.get("google_drive_link") or "").strip()

    if google_drive_link.startswith(("http://", "https://")):
        return google_drive_link, google_drive_link
    if source_type == "s3" and is_s3_uri(source_path):
        return source_path, source_path
    if is_s3_uri(name):
        return name.strip(), name.strip()
    if google_drive_link:
        return google_drive_link, google_drive_link
    return portal_uuid, portal_uuid


def resolve_openvisus_load_target(
    *,
    portal_uuid: str,
    server: str,
    name: str,
    collection: Any = None,
    save_dir: Optional[str] = None,
    base_dir: Optional[str] = None,
    deploy_server: Optional[str] = None,
    local_dev_path: Optional[str] = None,
    log: Optional[Any] = None,
) -> OpenVisusLoadTarget:
    """
    Resolve how a dashboard should load data for OpenVisus.

    Args:
        portal_uuid: Dataset UUID from the portal (?uuid=).
        server: Portal ``server`` flag (``true`` = remote/S3-backed).
        name: Dataset display name / remote path hint from portal.
        collection: MongoDB ``visstoredatas`` collection (optional).
        save_dir / base_dir: Per-dataset upload/converted paths when known.
        deploy_server: Portal base URL for mod_visus fallback.
        local_dev_path: When set (SC_DASHBOARD_LOCAL_DEV), use this directory.
        log: Optional callable for debug lines (e.g. print).
    """
    _log = log or (lambda _msg: None)
    portal_uuid = str(portal_uuid or "").strip()
    name = str(name or "").strip()
    server = str(server or "").strip()
    prefer_direct = prefer_direct_remote_openvisus()

    if local_dev_path:
        path = str(local_dev_path).strip()
        _log(f"[SCLib][OpenVisus] local dev path: {path}")
        return OpenVisusLoadTarget(
            load_url=path,
            portal_uuid=portal_uuid or "local",
            server=server,
            name=name,
            prefer_direct_remote=prefer_direct,
        )

    load_url: Optional[str] = None
    display_uuid = portal_uuid

    # 1) On-disk: upload/<uuid> then converted/<uuid> (skips proxy visus.idx stubs).
    # 2) Link-only (no real local idx): remote HTTPS from Mongo / portal uuid.
    # 3) Upload without idx yet: mod_visus fallback or uuid.
    local_idx = resolve_local_idx_file(
        portal_uuid,
        converted_dir=save_dir,
        upload_dir=base_dir,
    )
    if local_idx:
        load_url = local_idx
        _log(f"[SCLib][OpenVisus] prefer local idx upload→converted (over server={server}): {load_url}")
    elif _server_is_remote(server) or is_remote_dataset_identifier(portal_uuid):
        load_url = portal_uuid
        if collection is not None and portal_uuid and "http" not in portal_uuid:
            _log(f"[SCLib][OpenVisus] Mongo lookup uuid={portal_uuid}")
            document = collection.find_one({"uuid": portal_uuid})
            if document:
                load_url, display_uuid = _remote_from_mongo_document(
                    document, portal_uuid=portal_uuid, name=name
                )
                _log(
                    "[SCLib][OpenVisus] remote from Mongo (direct LoadDataset, no proxy idx): "
                    f"{redact_url_secrets(load_url)}"
                )
            else:
                alt = collection.find_one({"google_drive_link": portal_uuid})
                if alt:
                    _log("[SCLib][OpenVisus] matched google_drive_link field")
                    load_url = portal_uuid
        elif portal_uuid and "http" in portal_uuid:
            load_url = portal_uuid
        _log(f"[SCLib][OpenVisus] link-only remote load_url={redact_url_secrets(load_url)}")
    else:
        if is_remote_dataset_identifier(name):
            if collection is not None and portal_uuid and not is_remote_dataset_identifier(portal_uuid):
                try:
                    remote_doc = collection.find_one({"uuid": portal_uuid})
                    if remote_doc and remote_doc.get("google_drive_link"):
                        load_url = str(remote_doc.get("google_drive_link")).strip()
                        _log(f"[SCLib][OpenVisus] server=false + remote name → google_drive_link")
                    else:
                        load_url = name
                except Exception as ex:
                    _log(f"[SCLib][OpenVisus] Mongo fallback failed: {ex}")
                    load_url = name
            else:
                load_url = portal_uuid if is_remote_dataset_identifier(portal_uuid) else name
        if load_url is None:
            if deploy_server and "localhost" in (deploy_server or ""):
                load_url = f"http://host.docker.internal/mod_visus?dataset={portal_uuid}"
            elif deploy_server:
                load_url = f"{deploy_server.rstrip('/')}/mod_visus?dataset={portal_uuid}"
            else:
                load_url = portal_uuid
                _log("[SCLib][OpenVisus] no local idx; using uuid as last resort")

    load_url = str(load_url or portal_uuid).strip()
    return OpenVisusLoadTarget(
        load_url=load_url,
        portal_uuid=portal_uuid,
        server=server,
        name=name,
        prefer_direct_remote=prefer_direct,
    )


def resolve_openvisus_resolved_idx_via_api(
    *,
    dataset_identifier=None,
    s3_uri=None,
    user_email=None,
    access_key="",
    secret_key="",
    endpoint_url="",
    region_name="us-east-1",
    cache_credentials=True,
    use_cached_credentials=True,
    filename_template_mode: str = "proxy",
    force_refresh: bool = False,
) -> Tuple[str, dict]:
    """
    Legacy: POST openvisus-resolved-idx to write converted/visus.idx proxy stubs.

    **Disabled by default.** Linked/remote OpenVisus loads must use
    ``LoadDataset(https://…idx?access_key&secret_key)`` directly.
    Opt in only with ``SCLIB_ALLOW_PROXY_RESOLVED_IDX=1``.
    """
    _ = (
        dataset_identifier,
        s3_uri,
        user_email,
        access_key,
        secret_key,
        endpoint_url,
        region_name,
        cache_credentials,
        use_cached_credentials,
        filename_template_mode,
        force_refresh,
    )
    if str(os.getenv("SCLIB_ALLOW_PROXY_RESOLVED_IDX", "")).strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        raise RuntimeError(
            "Proxy visus.idx creation is disabled. Use LoadDataset on the remote HTTPS .idx "
            "with credentials (set SCLIB_ALLOW_PROXY_RESOLVED_IDX=1 only for legacy debugging)."
        )
    dataset_api_base = (
        os.getenv("SCLIB_DATASET_URL")
        or os.getenv("SCLIB_API_URL")
        or "http://sclib_fastapi:5001"
    ).rstrip("/")
    endpoint = f"{dataset_api_base}/api/v1/datasets/s3/openvisus-resolved-idx"
    payload = {
        "dataset_identifier": dataset_identifier,
        "s3_uri": s3_uri,
        "user_email": _valid_email_or_none(user_email),
        "access_key_id": access_key or None,
        "secret_access_key": secret_key or None,
        "endpoint_url": endpoint_url or None,
        "region_name": region_name or "us-east-1",
        "path_style": True,
        "cache_credentials": bool(cache_credentials),
        "use_cached_credentials": bool(use_cached_credentials),
        "output_filename": "visus.idx",
        "filename_template_mode": filename_template_mode or "proxy",
        "force_refresh": bool(force_refresh),
    }
    last_detail = "Resolved idx endpoint returned no path"
    for _ in range(15):
        response = requests.post(endpoint, json=payload, timeout=30)
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except Exception:
                detail = response.text
            raise RuntimeError(detail or f"HTTP {response.status_code}")
        data = response.json()
        resolved_idx_path = str(data.get("resolved_idx_path") or "").strip()
        status = str(data.get("status") or "").lower()
        if data.get("success") and resolved_idx_path:
            return resolved_idx_path, data
        if status == "pending" and resolved_idx_path:
            time.sleep(1.0)
            continue
        last_detail = str(data.get("detail") or last_detail)
        break
    raise RuntimeError(last_detail)


_RANGE_MODES = {"metadata", "user", "dynamic", "dynamic-acc"}
_COLORMAPS = {"linear", "log"}
_OWNER_FIELDS = ("user", "user_email", "owner", "user_id")


def _clean_unit_pair(value: object):
    """A saved slice zoom, as fractions of the plot. Empty or inverted spans drop out."""
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        lo = float(value[0])
        hi = float(value[1])
    except (TypeError, ValueError):
        return None
    if lo != lo or hi != hi:
        return None
    lo = min(max(lo, 0.0), 1.0)
    hi = min(max(hi, 0.0), 1.0)
    if hi < lo:
        lo, hi = hi, lo
    if hi - lo < 1e-6:
        return None
    return [lo, hi]


def _clean_slice_box(value: object):
    if not isinstance(value, dict):
        return None
    horizontal = _clean_unit_pair(value.get("x"))
    vertical = _clean_unit_pair(value.get("y"))
    if not horizontal or not vertical:
        return None
    return {"x": horizontal, "y": vertical}


def _clean_gaussians(value: object):
    """Opacity bumps from the volume transfer-function editor."""
    if not isinstance(value, list):
        return None
    gaussians = []
    for item in value[:12]:
        if not isinstance(item, dict):
            continue
        try:
            position = float(item.get("position"))
            height = float(item.get("height"))
            width = float(item.get("width"))
            x_bias = float(item.get("xBias", 0) or 0)
            y_bias = float(item.get("yBias", 0) or 0)
        except (TypeError, ValueError):
            continue
        numbers = (position, height, width, x_bias, y_bias)
        if any(number != number or abs(number) > 1e6 for number in numbers):
            continue
        gaussians.append({
            "position": position,
            "height": height,
            "width": width,
            "xBias": x_bias,
            "yBias": y_bias,
        })
    return gaussians or None


def _clean_polyline(value: object):
    """Slice line corners as fractions of the displayed slice."""
    if not isinstance(value, list):
        return None
    points = []
    for item in value[:64]:
        if not isinstance(item, dict):
            continue
        try:
            row = float(item.get("row"))
            col = float(item.get("col"))
        except (TypeError, ValueError):
            continue
        if row != row or col != col or row < -0.05 or row > 1.05 or col < -0.05 or col > 1.05:
            continue
        points.append({"row": min(max(row, 0.0), 1.0), "col": min(max(col, 0.0), 1.0)})
    if len(points) < 2:
        return None
    return points


def _clean_depth_box(value: object):
    """Depth-plot offsets, in the order the axis was drawn."""
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        start = float(value[0])
        end = float(value[1])
    except (TypeError, ValueError):
        return None
    if start != start or end != end or abs(start) > 1e12 or abs(end) > 1e12:
        return None
    if start == end:
        return None
    return [start, end]


def normalize_view_prefs(raw: object) -> Optional[dict]:
    """Keep the saved slice / volume fields and drop anything else."""
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    if raw.get("direction") is not None:
        try:
            direction = int(raw["direction"])
        except (TypeError, ValueError):
            direction = None
        if direction in (0, 1, 2):
            out["direction"] = direction
    for key in ("offset", "range_min", "range_max"):
        if raw.get(key) is None or raw.get(key) == "":
            continue
        try:
            out[key] = float(raw[key])
        except (TypeError, ValueError):
            pass
    if raw.get("timestep") is not None:
        try:
            out["timestep"] = int(raw["timestep"])
        except (TypeError, ValueError):
            pass
    if raw.get("resolution") is not None:
        try:
            out["resolution"] = int(raw["resolution"])
        except (TypeError, ValueError):
            pass
    if raw.get("num_refinements") is not None:
        try:
            refinements = int(raw["num_refinements"])
        except (TypeError, ValueError):
            refinements = None
        if refinements is not None and 0 <= refinements <= 8:
            out["num_refinements"] = refinements
    palette = raw.get("palette")
    if isinstance(palette, str) and palette.strip():
        out["palette"] = palette.strip()[:80]
    field = raw.get("field")
    if isinstance(field, str) and field.strip():
        out["field"] = field.strip()[:120]
    colormap = str(raw.get("colormap") or "").strip().lower()
    if colormap in _COLORMAPS:
        out["colormap"] = colormap
    range_mode = str(raw.get("range_mode") or "").strip().lower()
    if range_mode in _RANGE_MODES:
        out["range_mode"] = range_mode
    if raw.get("auto_res") is not None:
        auto_res = raw.get("auto_res")
        if isinstance(auto_res, str):
            out["auto_res"] = auto_res.strip().lower() in ("1", "true", "yes", "on")
        else:
            out["auto_res"] = bool(auto_res)
    transfer = raw.get("transfer_function")
    if isinstance(transfer, dict):
        clean_tf: dict = {}
        if isinstance(transfer.get("palette"), str) and transfer["palette"].strip():
            clean_tf["palette"] = transfer["palette"].strip()[:80]
        window = transfer.get("window")
        if isinstance(window, (list, tuple)) and len(window) == 2:
            try:
                clean_tf["window"] = [float(window[0]), float(window[1])]
            except (TypeError, ValueError):
                pass
        opacity = transfer.get("opacity")
        if isinstance(opacity, list):
            nodes = []
            for node in opacity[:32]:
                if not isinstance(node, (list, tuple)) or len(node) != 2:
                    continue
                try:
                    nodes.append([float(node[0]), min(1.0, max(0.0, float(node[1])))])
                except (TypeError, ValueError):
                    continue
            if nodes:
                clean_tf["opacity"] = nodes
        gaussians = _clean_gaussians(transfer.get("gaussians"))
        if gaussians:
            clean_tf["gaussians"] = gaussians
        preset = transfer.get("preset")
        if isinstance(preset, str) and preset.strip():
            clean_tf["preset"] = preset.strip()[:80]
        for key in ("shadow", "edge"):
            value = transfer.get(key)
            if value is None or value == "":
                continue
            clean_tf[key] = str(value).strip()[:16]
        if transfer.get("user_preset") is not None:
            flag = transfer.get("user_preset")
            if isinstance(flag, str):
                clean_tf["user_preset"] = flag.strip().lower() in ("1", "true", "yes", "on")
            else:
                clean_tf["user_preset"] = bool(flag)
        if clean_tf:
            out["transfer_function"] = clean_tf
    if out.get("range_min") is not None and out.get("range_max") is not None:
        if out["range_min"] > out["range_max"]:
            out["range_min"], out["range_max"] = out["range_max"], out["range_min"]
    window = (out.get("transfer_function") or {}).get("window")
    if isinstance(window, list) and window[0] > window[1]:
        out["transfer_function"]["window"] = [window[1], window[0]]
    slice_box = _clean_slice_box(raw.get("slice_box"))
    if slice_box:
        out["slice_box"] = slice_box
    depth_box = _clean_depth_box(raw.get("depth_box"))
    if depth_box:
        out["depth_box"] = depth_box
    if raw.get("depth_axis") is not None:
        try:
            depth_axis = int(raw["depth_axis"])
        except (TypeError, ValueError):
            depth_axis = None
        if depth_axis in (0, 1, 2):
            out["depth_axis"] = depth_axis
    polyline = _clean_polyline(raw.get("polyline"))
    if polyline:
        out["polyline"] = polyline
    if raw.get("depth_zero_top") is not None:
        flag = raw.get("depth_zero_top")
        if isinstance(flag, str):
            out["depth_zero_top"] = flag.strip().lower() in ("1", "true", "yes", "on", "top")
        else:
            out["depth_zero_top"] = bool(flag)
    return out or None


def view_prefs_to_openvisus_config(url: str, prefs: Optional[dict]) -> dict:
    """Config dict openvisuspy already applies inside setDataset."""
    entry: dict = {"name": url, "url": url}
    prefs = prefs or {}
    if prefs.get("timestep") is not None:
        entry["timestep"] = int(prefs["timestep"])
    if prefs.get("palette"):
        entry["palette"] = prefs["palette"]
    if prefs.get("colormap") in _COLORMAPS:
        entry["color-mapper-type"] = prefs["colormap"]
    if prefs.get("resolution") is not None:
        entry["resolution"] = int(prefs["resolution"])
    if prefs.get("auto_res") is not None:
        entry["view-dep"] = bool(prefs["auto_res"])
    if prefs.get("num_refinements") is not None:
        entry["num-refinements"] = int(prefs["num_refinements"])
    if prefs.get("field"):
        entry["field"] = prefs["field"]
    # A saved user range must stay in user mode. Dynamic mode overwrites min/max
    # from whichever slice loads next.
    if (
        prefs.get("range_mode") == "user"
        and prefs.get("range_min") is not None
        and prefs.get("range_max") is not None
    ):
        entry["palette-range"] = [float(prefs["range_min"]), float(prefs["range_max"])]
    return {"datasets": [entry]}


def user_owns_dataset(document: Optional[dict], user_email: object) -> bool:
    """True when the session email is the dataset owner. Public sessions are not."""
    if not isinstance(document, dict) or not user_email:
        return False
    email = str(user_email).strip().lower()
    if "@" not in email:
        return False
    for field in _OWNER_FIELDS:
        value = document.get(field)
        if isinstance(value, str) and value.strip().lower() == email:
            return True
    return False


def find_dataset_document(collection: Any, portal_uuid: object, projection: Any = None):
    """
    The portal document for a dashboard id.

    Owner pages pass the Mongo uuid. A public page for a linked IDX passes the
    remote URL as ``uuid`` and omits the Mongo id, so also match the stored link.
    """
    if collection is None or not portal_uuid:
        return None
    key = str(portal_uuid).strip()
    if not key:
        return None
    try:
        document = collection.find_one({"uuid": key}, projection)
        if document:
            return document
        if "://" not in key:
            return None
        for field in ("google_drive_link", "download_url", "viewer_url"):
            document = collection.find_one({field: key}, projection)
            if document:
                return document
    except Exception:
        return None
    return None


def load_dataset_view_prefs(collection: Any, portal_uuid: object) -> Optional[dict]:
    """Read view_prefs from visstoredatas. Missing or invalid prefs return None."""
    document = find_dataset_document(collection, portal_uuid, {"view_prefs": 1})
    if not document:
        return None
    return normalize_view_prefs(document.get("view_prefs"))


def save_dataset_view_prefs(
    collection: Any,
    portal_uuid: object,
    prefs: object,
    user_email: object,
) -> Tuple[bool, str]:
    """Owner-only write of view_prefs. Returns (ok, message)."""
    normalized = normalize_view_prefs(prefs)
    if not normalized:
        return False, "Nothing to save"
    if collection is None or not portal_uuid:
        return False, "Dataset is not available"
    try:
        document = find_dataset_document(collection, portal_uuid)
    except Exception as ex:
        return False, f"Could not read dataset: {ex}"
    if not document:
        return False, "Dataset not found"
    if not user_owns_dataset(document, user_email):
        return False, "Only the dataset owner can save the default view"
    try:
        collection.update_one(
            {"uuid": document.get("uuid") or str(portal_uuid)},
            {"$set": {"view_prefs": normalized}},
        )
    except Exception as ex:
        return False, f"Could not save the default view: {ex}"
    return True, "Saved default view"


def apply_openvisus_view_prefs(view: Any, prefs: Optional[dict], log: Optional[Any] = None) -> None:
    """
    Apply direction, offset, and user range after the slice layout exists.

    openvisuspy resets direction to Z and the offset to the middle of the volume
    while it loads, and child slices are created later by getMainLayout().
    Call this after that layout.
    """
    _log = log or (lambda _msg: None)
    prefs = normalize_view_prefs(prefs)
    if not prefs:
        return

    def _call(label: str, fn) -> None:
        try:
            fn()
        except Exception as ex:
            _log(f"[SCLib][OpenVisus] could not apply {label}: {ex}")

    if prefs.get("timestep") is not None and hasattr(view, "setTimestep"):
        _call("timestep", lambda: view.setTimestep(int(prefs["timestep"])))
    if prefs.get("palette") and hasattr(view, "setPalette"):
        _call("palette", lambda: view.setPalette(prefs["palette"]))
    if prefs.get("colormap") and hasattr(view, "setColorMapperType"):
        _call("colormap", lambda: view.setColorMapperType(prefs["colormap"]))
    if prefs.get("auto_res") is not None and hasattr(view, "setViewDependent"):
        _call("auto res", lambda: view.setViewDependent(bool(prefs["auto_res"])))
    if prefs.get("resolution") is not None and hasattr(view, "setResolution"):
        _call("resolution", lambda: view.setResolution(int(prefs["resolution"])))
    if prefs.get("field") and hasattr(view, "setField"):
        _call("field", lambda: view.setField(prefs["field"]))
    if prefs.get("direction") is not None and hasattr(view, "setDirection"):
        _call("direction", lambda: view.setDirection(int(prefs["direction"])))
    if prefs.get("offset") is not None and hasattr(view, "setOffset") and hasattr(view, "getOffsetStartEnd"):
        def _apply_offset() -> None:
            start, end, _step = view.getOffsetStartEnd()
            value = float(prefs["offset"])
            lo, hi = (start, end) if start <= end else (end, start)
            if lo != hi:
                value = min(max(value, float(lo)), float(hi))
            else:
                value = float(lo)
            view.setOffset(value)
        _call("offset", _apply_offset)
    if (
        prefs.get("range_mode") == "user"
        and prefs.get("range_min") is not None
        and prefs.get("range_max") is not None
        and hasattr(view, "setPaletteRange")
    ):
        _call(
            "range",
            lambda: view.setPaletteRange([float(prefs["range_min"]), float(prefs["range_max"])]),
        )
        if hasattr(view, "setPaletteRangeMode"):
            _call("range mode", lambda: view.setPaletteRangeMode("user"))


def openvisus_set_dataset(
    view,
    target: OpenVisusLoadTarget,
    *,
    user_email=None,
    view_prefs: Optional[dict] = None,
    log: Optional[Any] = None,
) -> None:
    """
    Call openvisuspy ``view.setDataset`` using SCLib load policy.

    ``view_prefs`` supplies timestep, palette, colormap, resolution, and a
    user color range. Direction and offset are applied separately with
    ``apply_openvisus_view_prefs`` after the slice widgets exist.
    """
    _log = log or (lambda _msg: None)
    url = target.load_url

    # Remote / linked: LoadDataset(HTTPS idx with keys) only — never rewrite filename_template
    # via openvisus-resolved-idx / object-proxy access stubs.
    if target.is_remote or target.is_s3 or is_http_remote(url):
        normalized = normalize_remote_openvisus_url(url)
        _log(f"[SCLib][OpenVisus] setDataset direct remote (no idx rewrite): {redact_url_secrets(normalized)}")
    else:
        normalized = url
        _log(f"[SCLib][OpenVisus] setDataset: {redact_url_secrets(normalized)}")

    prefs = normalize_view_prefs(view_prefs)
    if prefs and hasattr(view, "setConfig"):
        config = view_prefs_to_openvisus_config(normalized, prefs)
        try:
            _log("[SCLib][OpenVisus] setDataset with saved view prefs")
            view.setConfig(config)
            return
        except Exception as ex:
            _log(f"[SCLib][OpenVisus] saved view config failed, loading dataset only: {ex}")
            if hasattr(view, "setDataset"):
                try:
                    view.setDataset(normalized, force=True)
                    return
                except TypeError:
                    pass
    view.setDataset(normalized)
