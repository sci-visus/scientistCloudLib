"""
ScientistCloud Enhanced Background Service
Handles job processing with improved reliability, monitoring, and error handling.
"""

import os
import sys
import time
import json
import subprocess
import traceback
import urllib.error
import urllib.request
import psutil
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, List
from pymongo import MongoClient
from pymongo import ReturnDocument

# Helper for timezone-aware UTC datetime (replaces deprecated datetime.utcnow())
def utc_now():
    """Get current UTC datetime (timezone-aware)."""
    return datetime.now(timezone.utc)

# Import our job queue manager
# SCLib_JobQueueManager removed - status-based processing uses visstoredatas directly


class SCLib_BackgroundService:
    """
    Enhanced background service for processing ScientistCloud jobs.
    Handles job execution, monitoring, and error recovery.
    """
    
    def __init__(self, settings: Dict[str, Any]):
        """
        Initialize the background service.
        
        Args:
            settings: Configuration settings dictionary
        """
        self.settings = settings
        self.mongo_client = self._get_mongo_connection()
        # job_queue removed - status-based processing uses visstoredatas directly
        self.worker_id = f"sc_worker_{os.getpid()}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        self.running = False
        self.conversion_lease_seconds = int(os.getenv("SC_CONVERSION_LEASE_SECONDS", "180"))
        self.conversion_heartbeat_seconds = int(os.getenv("SC_CONVERSION_HEARTBEAT_SECONDS", "10"))
        
        # Background service is conversion-focused. Upload processing should run in FastAPI
        # to avoid duplicate workers racing on status-based uploads.
        self.enable_upload_processor = str(os.getenv("SC_BG_ENABLE_UPLOAD_PROCESSOR", "false")).lower() in ("1", "true", "yes", "on")
        self.upload_processor = None
        if self.enable_upload_processor:
            try:
                from SCLib_UploadProcessor import get_upload_processor
                self.upload_processor = get_upload_processor()
                print("✅ Upload processor initialized")
            except Exception as e:
                print(f"⚠️ Warning: Could not initialize upload processor: {e}")
                self.upload_processor = None
        
        # Job type handlers
        self.job_handlers = {
            'google_sync': self._handle_google_sync,
            'dataset_conversion': self._handle_dataset_conversion,
            'file_upload': self._handle_file_upload,
            'file_extraction': self._handle_file_extraction,
            'data_compression': self._handle_data_compression,
            'rsync_transfer': self._handle_rsync_transfer
        }
        
        print(f"SC_BackgroundService initialized with worker ID: {self.worker_id}")
    
    def _get_mongo_connection(self) -> MongoClient:
        """Get MongoDB connection."""
        try:
            from SCLib_MongoConnection import get_mongo_connection
            return get_mongo_connection()
        except ImportError:
            # Fallback for direct connection
            mongo_url = os.getenv('MONGO_URL')
            if not mongo_url:
                raise ValueError("MONGO_URL environment variable is required")
            return MongoClient(mongo_url)
    
    def start(self):
        """Start the background service."""
        self.running = True
        print(f"Starting SC_BackgroundService worker {self.worker_id}")
        
        # Start upload processor only when explicitly enabled
        if self.upload_processor:
            try:
                self.upload_processor.start()
                print("✅ Upload processor started")
            except Exception as e:
                print(f"⚠️ Warning: Could not start upload processor: {e}")
        
        try:
            while self.running:
                self._process_jobs()
                self._check_stale_jobs()
                time.sleep(5)  # Check for jobs every 5 seconds
        except KeyboardInterrupt:
            print("Received interrupt signal, shutting down...")
            self.stop()
        except Exception as e:
            print(f"Fatal error in background service: {e}")
            print(traceback.format_exc())
            self.stop()
    
    def stop(self):
        """Stop the background service."""
        self.running = False
        
        # Stop upload processor if available
        if self.upload_processor:
            try:
                self.upload_processor.stop()
                print("✅ Upload processor stopped")
            except Exception as e:
                print(f"⚠️ Warning: Error stopping upload processor: {e}")
        
        print("SC_BackgroundService stopped")
    
    def _process_jobs(self):
        """
        Main job processing loop.
        Queries visstoredatas collection directly by status - no jobs collection needed.
        """
        try:
            # Query datasets that need processing directly from visstoredatas
            db_name = self.settings.get('db_name', 'scientistcloud')
            db = self.mongo_client[db_name]
            datasets_collection = db['visstoredatas']
            
            move = self._claim_next_s3_move(datasets_collection)
            if move:
                self._process_s3_move(move)
                return
            dataset = self._claim_next_conversion_dataset(datasets_collection)
            if dataset:
                self._process_dataset_conversion(dataset)
            else:
                # No datasets need processing, do maintenance
                # Only log every 12 iterations (once per minute) to reduce noise
                if not hasattr(self, '_check_counter'):
                    self._check_counter = 0
                self._check_counter += 1
                if self._check_counter >= 12:
                    print(f"⏳ No datasets queued for conversion (checked {self._check_counter * 5}s ago)")
                    self._check_counter = 0
                self._cleanup_old_datasets()
                
        except Exception as e:
            print(f"Error in job processing: {e}")
            print(traceback.format_exc())

    def _claim_next_conversion_dataset(self, datasets_collection):
        now = utc_now()
        lease_until = now + timedelta(seconds=self.conversion_lease_seconds)
        return datasets_collection.find_one_and_update(
            {
                "status": "conversion queued",
                "$or": [
                    {"conversion_lease_expires_at": {"$exists": False}},
                    {"conversion_lease_expires_at": {"$lte": now}},
                ],
            },
            {
                "$set": {
                    "status": "converting",
                    "conversion_lease_owner": self.worker_id,
                    "conversion_lease_expires_at": lease_until,
                    "conversion_heartbeat_at": now,
                    "updated_at": now,
                }
            },
            sort=[("updated_at", -1)],
            return_document=ReturnDocument.AFTER,
        )

    def _claim_next_s3_move(self, datasets_collection):
        now = utc_now()
        return datasets_collection.find_one_and_update(
            {"status": "s3 move queued"},
            {"$set": {"status": "s3 moving", "updated_at": now}},
            sort=[("updated_at", 1)],
            return_document=ReturnDocument.AFTER,
        )

    def _process_s3_move(self, dataset: Dict[str, Any]) -> None:
        dataset_uuid = dataset.get("uuid")
        print(f"Moving dataset {dataset_uuid} to S3")
        try:
            from .SCLib_S3Move import perform_move
        except ImportError:
            from SCLib_S3Move import perform_move
        db_name = self.settings.get('db_name', 'scientistcloud')
        collection = self.mongo_client[db_name]['visstoredatas']
        try:
            result = perform_move(collection, dataset)
        except Exception as exc:
            print(f"S3 move failed for {dataset_uuid}: {exc}")
            collection.update_one(
                {'uuid': dataset_uuid},
                {'$set': {
                    'status': 's3 move failed',
                    's3_move_error': str(exc),
                    'updated_at': utc_now(),
                }}
            )
            return
        if result.get("ok"):
            print(f"S3 move verified for {dataset_uuid}: {result.get('file_count')} files")
        else:
            print(f"S3 move failed for {dataset_uuid}: {result.get('error')}")

    def _heartbeat_conversion_lease(self, dataset_uuid: str) -> None:
        db_name = self.settings.get('db_name', 'scientistcloud')
        db = self.mongo_client[db_name]
        db['visstoredatas'].update_one(
            {'uuid': dataset_uuid},
            {'$set': {
                'conversion_heartbeat_at': utc_now(),
                'conversion_lease_expires_at': utc_now() + timedelta(seconds=self.conversion_lease_seconds),
                'updated_at': utc_now(),
            }}
        )

    def _release_conversion_lease(self, dataset_uuid: str) -> None:
        db_name = self.settings.get('db_name', 'scientistcloud')
        db = self.mongo_client[db_name]
        db['visstoredatas'].update_one(
            {'uuid': dataset_uuid},
            {'$unset': {
                'conversion_lease_owner': '',
                'conversion_lease_expires_at': '',
            }}
        )
    
    def _process_dataset_conversion(self, dataset: Dict[str, Any]):
        """
        Process a dataset conversion directly from visstoredatas collection.
        No jobs collection needed - dataset status is the source of truth.
        """
        dataset_uuid = dataset['uuid']
        dataset_name = dataset.get('name', 'Unnamed Dataset')
        
        print(f"Processing conversion for dataset {dataset_uuid} ({dataset_name})")
        owner = dataset.get("user_email") or dataset.get("user") or dataset.get("owner") or ""
        try:
            from .SCLib_StoragePolicy import StorageRefused, assert_can_write_local
        except ImportError:
            from SCLib_StoragePolicy import StorageRefused, assert_can_write_local
        try:
            assert_can_write_local(owner, 0)
        except StorageRefused as blocked:
            print(f"Storage blocked for dataset {dataset_uuid}: {blocked}")
            datasets_collection = self.mongo_client[self.settings.get('db_name', 'scientistcloud')]['visstoredatas']
            datasets_collection.update_one(
                {'uuid': dataset_uuid},
                {'$set': {
                    'status': 'storage blocked',
                    'storage_block_code': blocked.code,
                    'conversion_last_error': str(blocked),
                    'updated_at': utc_now(),
                }}
            )
            self._release_conversion_lease(dataset_uuid)
            return
        
        try:
            db_name = self.settings.get('db_name', 'scientistcloud')
            db = self.mongo_client[db_name]
            datasets_collection = db['visstoredatas']
            self._heartbeat_conversion_lease(dataset_uuid)
            
            # Get paths from dataset or environment
            config = self._get_config()
            input_dir = os.getenv('JOB_IN_DATA_DIR', '/mnt/visus_datasets/upload')
            output_dir = os.getenv('JOB_OUT_DATA_DIR', '/mnt/visus_datasets/converted')
            
            input_path = os.path.join(input_dir, dataset_uuid)
            output_path = os.path.join(output_dir, dataset_uuid)

            if self._try_openvisus_resolved_idx_for_linked_remote_idx(
                dataset, dataset_uuid, input_path, output_path, datasets_collection
            ):
                return

            if self._s3_idx_needs_materialization(dataset, input_path):
                if self._reroute_s3_idx_materialization(datasets_collection, dataset, input_path):
                    print(f"↩️ Dataset {dataset_uuid} is linked S3 IDX; queued S3 download before conversion")
                    return
            
            # Check if input directory exists - if not, mark as failed and skip
            if not os.path.exists(input_path):
                print(f"⚠️ Input directory does not exist for dataset {dataset_uuid}: {input_path}")
                print(f"   Dataset may have been deleted. Marking as failed.")
                datasets_collection.update_one(
                    {'uuid': dataset_uuid},
                    {'$set': {
                        'status': 'conversion failed',
                        'conversion_last_error': f'Input directory does not exist: {input_path}',
                        'updated_at': utc_now()
                    }}
                )
                return
            
            # Get sensor type from dataset
            sensor = dataset.get('sensor', 'OTHER')
            conversion_params = dataset.get('conversion_parameters', {})
            
            # Execute conversion
            result = self._handle_dataset_conversion_direct(
                dataset_uuid=dataset_uuid,
                input_path=input_path,
                output_path=output_path,
                sensor=sensor,
                conversion_params=conversion_params,
                heartbeat_callback=lambda: self._heartbeat_conversion_lease(dataset_uuid),
            )

            converted_arco_idx_path = None
            # Hard verification gate: IDX conversions are only "done" when a converted IDX is ARCO.
            if str(sensor or "").strip().upper() == "IDX":
                converted_arco_idx_path = self._find_converted_arco_idx(output_path)
                if not converted_arco_idx_path:
                    raise Exception(
                        f"Converted IDX is not ARCO under {output_path}"
                    )
            if not self._has_success_marker(output_path):
                raise Exception(f"Conversion did not produce _SUCCESS marker under {output_path}")
            
            # Mark as completed
            done_update = {
                'status': 'done',
                'canonical_state': 'ready',
                'updated_at': utc_now(),
                'completed_at': utc_now()
            }
            if converted_arco_idx_path:
                done_update['converted_idx_path'] = converted_arco_idx_path
            datasets_collection.update_one(
                {'uuid': dataset_uuid},
                {'$set': done_update, '$unset': {'conversion_lease_owner': '', 'conversion_lease_expires_at': ''}}
            )
            
            print(f"✅ Dataset {dataset_uuid} conversion completed successfully")
            
        except Exception as e:
            # Handle failure - update dataset status
            print(f"❌ Dataset {dataset_uuid} conversion failed: {e}")
            self._handle_conversion_failure(dataset_uuid, e)
        finally:
            self._release_conversion_lease(dataset_uuid)

    def _find_local_idx(self, path: str) -> Optional[str]:
        """Return the first local .idx descriptor under a directory, if present."""
        if not path or not os.path.isdir(path):
            return None
        for root, _, filenames in os.walk(path):
            for filename in filenames:
                if filename.lower().endswith(".idx"):
                    return os.path.join(root, filename)
        return None

    def _remote_idx_descriptor_link(self, dataset: Dict[str, Any]) -> str:
        """Return a non-empty remote URI only when it points at an .idx object (query stripped for suffix check)."""
        for key in ("google_drive_link", "source_path"):
            raw = str(dataset.get(key) or "").strip()
            if not raw:
                continue
            path_only = raw.split("?", 1)[0].strip().lower()
            if path_only.endswith(".idx"):
                return raw.strip()
        return ""

    def _try_openvisus_resolved_idx_for_linked_remote_idx(
        self,
        dataset: Dict[str, Any],
        dataset_uuid: str,
        input_path: str,
        output_path: str,
        datasets_collection,
    ) -> bool:
        """
        Linked remote .idx (no files under upload/): do **not** write converted/visus.idx.

        Product policy: linked datasets stay remote HTTPS+keys. Mark ready as link-only.
        Returns True when this path handled the job; False to fall through to local convert.
        """
        sensor = str(dataset.get("sensor") or "").strip().upper()
        if sensor != "IDX":
            return False
        remote = self._remote_idx_descriptor_link(dataset)
        if not remote:
            return False
        if self._find_local_idx(input_path):
            return False

        # Opt-in legacy path: write proxy visus.idx under converted/ (not default).
        allow_resolved = str(os.getenv("SCLIB_LINKED_IDX_WRITE_RESOLVED", "")).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if not allow_resolved:
            done_update = {
                "status": "done",
                "canonical_state": "ready",
                "updated_at": utc_now(),
                "completed_at": utc_now(),
                "status_message": (
                    "Linked remote .idx registered (no local mirror under upload/ or converted/). "
                    "Dashboards load from the remote HTTPS link with stored credentials."
                ),
            }
            datasets_collection.update_one(
                {"uuid": dataset_uuid},
                {
                    "$set": done_update,
                    "$unset": {
                        "conversion_lease_owner": "",
                        "conversion_lease_expires_at": "",
                        "error_message": "",
                        "converted_idx_path": "",
                    },
                },
            )
            print(
                f"✅ Linked remote IDX left as link-only (no converted/ write): {dataset_uuid}"
            )
            return True

        print(
            f"Linked remote IDX (no local copy): calling openvisus-resolved-idx for {dataset_uuid}"
        )
        result = self._call_internal_openvisus_resolved_idx(dataset_uuid, dataset)
        if not result.get("success"):
            detail = str(result.get("error") or result.get("body") or result)
            # Production may disable resolved-idx writes. Treat as ready link-only so
            # dashboards (esp. DarkMatter) can load from the remote S3/HTTPS URL.
            if "SCLIB_DISABLE_OPENVISUS_RESOLVED_IDX" in detail or "resolved-idx writes are disabled" in detail.lower():
                done_update = {
                    "status": "done",
                    "canonical_state": "ready",
                    "updated_at": utc_now(),
                    "completed_at": utc_now(),
                    "status_message": (
                        "Linked remote .idx registered (resolved-idx writes disabled on this server). "
                        "Dashboards should load from the remote data link."
                    ),
                    "conversion_last_error": detail[:2000],
                }
                datasets_collection.update_one(
                    {"uuid": dataset_uuid},
                    {
                        "$set": done_update,
                        "$unset": {
                            "conversion_lease_owner": "",
                            "conversion_lease_expires_at": "",
                            "error_message": "",
                        },
                    },
                )
                print(
                    f"✅ Linked remote IDX left as link-only (resolved-idx disabled): {dataset_uuid}"
                )
                return True
            raise Exception(f"openvisus-resolved-idx failed: {detail}")

        os.makedirs(output_path, exist_ok=True)
        marker = os.path.join(output_path, "_SUCCESS.json")
        with open(marker, "w", encoding="utf-8") as f:
            json.dump(
                {"method": "openvisus-resolved-idx", "dataset_uuid": dataset_uuid},
                f,
            )

        resolved_path = (result.get("resolved_idx_path") or "").strip()
        if not resolved_path or not os.path.isfile(resolved_path):
            candidate = os.path.join(output_path, "visus.idx")
            resolved_path = candidate if os.path.isfile(candidate) else ""

        converted_arco_idx_path = self._find_converted_arco_idx(output_path)
        if not converted_arco_idx_path and resolved_path:
            converted_arco_idx_path = resolved_path

        if not converted_arco_idx_path:
            raise Exception(
                f"Resolved idx completed but no converted idx path found under {output_path}"
            )

        done_update = {
            "status": "done",
            "canonical_state": "ready",
            "updated_at": utc_now(),
            "completed_at": utc_now(),
            "converted_idx_path": converted_arco_idx_path,
        }
        datasets_collection.update_one(
            {"uuid": dataset_uuid},
            {"$set": done_update, "$unset": {"conversion_lease_owner": "", "conversion_lease_expires_at": ""}},
        )
        print(f"✅ Linked remote IDX resolved: {converted_arco_idx_path}")
        return True

    def _call_internal_openvisus_resolved_idx(
        self, dataset_uuid: str, dataset: Dict[str, Any]
    ) -> Dict[str, Any]:
        base = os.environ.get("SCLIB_INTERNAL_API_URL", "http://sclib_fastapi:5001").rstrip("/")
        url = f"{base}/api/v1/datasets/s3/openvisus-resolved-idx"
        owner = str(dataset.get("user") or dataset.get("user_email") or "").strip()
        mode = (os.environ.get("LINKED_IDX_RESOLVED_FILENAME_TEMPLATE_MODE") or "proxy").strip() or "proxy"
        payload = {
            "dataset_identifier": dataset_uuid,
            "user_email": owner,
            "output_filename": "visus.idx",
            "filename_template_mode": mode,
            "force_refresh": False,
            "background": False,
            "use_cached_credentials": True,
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        timeout = int(os.environ.get("LINKED_IDX_RESOLVED_IDX_HTTP_TIMEOUT_SECONDS", "7200"))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = (resp.read() or b"").decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            err_body = (e.read() or b"").decode("utf-8", errors="replace")
            return {"success": False, "status_code": e.code, "error": err_body or str(e)}
        except Exception as e:
            return {"success": False, "error": str(e)}

        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return {"success": False, "error": f"Invalid JSON from openvisus-resolved-idx: {body[:500]}"}

        if parsed.get("success") and (parsed.get("status") in (None, "ready") or parsed.get("resolved_idx_path")):
            return {"success": True, **parsed}
        if parsed.get("status") == "pending":
            return {
                "success": False,
                "error": "openvisus-resolved-idx returned pending while background=false; check FastAPI deployment",
            }
        return {"success": False, "body": body[:2000]}

    def _s3_idx_needs_materialization(self, dataset: Dict[str, Any], input_path: str) -> bool:
        """S3 linked-only IDX datasets must be downloaded before local conversion."""
        source_type = str(dataset.get("source_type") or "").strip().lower()
        sensor = str(dataset.get("sensor") or "").strip().upper()
        source_path = str(dataset.get("source_path") or "").strip()
        if source_type != "s3" or sensor != "IDX" or not source_path.startswith("s3://"):
            return False
        return self._find_local_idx(input_path) is None

    def _reroute_s3_idx_materialization(self, datasets_collection, dataset: Dict[str, Any], input_path: str) -> bool:
        """Move linked S3 IDX datasets back to upload processing so files are staged first."""
        dataset_uuid = dataset.get("uuid")
        access_key = str(dataset.get("s3_access_key_id") or "").strip()
        secret_key = str(dataset.get("s3_secret_access_key") or "").strip()
        if not access_key or not secret_key:
            message = (
                "This S3 dataset is linked-only and its files are not staged locally. "
                "Conversion needs saved S3 credentials so ScientistCloud can download the IDX "
                "prefix before converting it. Reconnect the S3 dataset with conversion enabled, "
                "or upload the dataset files first."
            )
            datasets_collection.update_one(
                {"uuid": dataset_uuid},
                {
                    "$set": {
                        "status": "conversion failed",
                        "canonical_state": "failed",
                        "conversion_last_error": message,
                        "error_message": message,
                        "status_message": message,
                        "updated_at": utc_now(),
                    },
                    "$unset": {
                        "conversion_lease_owner": "",
                        "conversion_lease_expires_at": "",
                    },
                },
            )
            print(f"❌ Cannot materialize linked S3 dataset {dataset_uuid}: missing saved S3 credentials")
            return True

        set_data = {
            "status": "uploading",
            "canonical_state": "uploading",
            "convert": True,
            "data_conversion_needed": True,
            "status_message": f"Downloading linked S3 IDX files into {input_path} before conversion.",
            "updated_at": utc_now(),
        }
        if isinstance(dataset.get("files"), list) and dataset.get("files"):
            set_data["files.$[].status"] = "queued"
            set_data["files.$[].error_message"] = ""
            set_data["files.$[].updated_at"] = utc_now()

        update_doc = {
            "$set": set_data,
            "$unset": {
                "error_message": "",
                "conversion_last_error": "",
                "conversion_lease_owner": "",
                "conversion_lease_expires_at": "",
            },
        }
        datasets_collection.update_one({"uuid": dataset_uuid}, update_doc)
        return True
    
    def _get_config(self):
        """Get configuration."""
        try:
            from SCLib_Config import get_config
            return get_config()
        except ImportError:
            # Return minimal config
            class MinimalConfig:
                class server:
                    visus_datasets = '/mnt/visus_datasets'
            return MinimalConfig()
    
    def _handle_dataset_conversion_direct(self, dataset_uuid: str, input_path: str, 
                                         output_path: str, sensor: str, 
                                         conversion_params: Dict[str, Any],
                                         heartbeat_callback=None) -> Dict[str, Any]:
        """Handle dataset conversion directly (no job wrapper)."""
        import json
        
        print(f"Starting dataset conversion: {input_path} -> {output_path} (sensor: {sensor})")
        
        # Use Python conversion script (preferred) or fallback to shell script
        conversion_script = os.path.join(os.path.dirname(__file__), 'scripts', 'run_conversion.py')
        if not os.path.exists(conversion_script):
            # Fallback to shell script for backward compatibility
            conversion_script = os.path.join(os.path.dirname(__file__), 'scripts', 'run_slampy.sh')
            if not os.path.exists(conversion_script):
                conversion_script = os.path.join(os.path.dirname(__file__), '..', 'scripts', 'run_slampy.sh')
        
        # Determine if using Python or shell script
        is_python_script = conversion_script.endswith('.py')
        
        if is_python_script:
            # Use Python script
            cmd = ['python3', conversion_script, input_path, output_path, sensor]
            if conversion_params:
                # Format as JSON string
                params_json = json.dumps(conversion_params)
                cmd.extend(['--params', params_json])
        else:
            # Use shell script (legacy)
            param_string = self._format_conversion_params(conversion_params)
            cmd = ['/bin/bash', conversion_script, input_path, output_path, sensor]
            if param_string:
                cmd.append(param_string)
        
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        stdout_chunks = []
        stderr_chunks = []
        last_heartbeat = time.time()
        while process.poll() is None:
            if heartbeat_callback and (time.time() - last_heartbeat) >= self.conversion_heartbeat_seconds:
                heartbeat_callback()
                last_heartbeat = time.time()
            time.sleep(1)
        stdout, stderr = process.communicate()
        stdout_chunks.append(stdout or "")
        stderr_chunks.append(stderr or "")
        
        if process.returncode == 0:
            return {
                'status': 'success',
                'message': 'Dataset conversion completed',
                'stdout': "".join(stdout_chunks)
            }
        else:
            raise Exception(f"Dataset conversion failed with return code {process.returncode}: {''.join(stderr_chunks)}")

    def _extract_arco_value(self, idx_path: str) -> int:
        """Extract (arco) numeric value from an idx file."""
        try:
            with open(idx_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception as e:
            print(f"❌ Failed reading converted idx {idx_path}: {e}")
            return 0

        for i, line in enumerate(lines):
            s = (line or "").strip()
            if s.lower().startswith("(arco)"):
                rest = s[len("(arco)"):].strip()
                m = re.search(r"(-?\d+)", rest)
                if m:
                    return int(m.group(1))
                for j in range(i + 1, len(lines)):
                    nxt = (lines[j] or "").strip()
                    if not nxt:
                        continue
                    m2 = re.search(r"(-?\d+)", nxt)
                    if m2:
                        return int(m2.group(1))
                    break
                return 0
        return 0

    def _find_converted_arco_idx(self, output_path: str) -> Optional[str]:
        """
        Return absolute path of a converted idx with (arco) > 0.
        Prefer canonical visus.idx when valid; otherwise fallback to any idx.
        """
        canonical = os.path.join(output_path, "visus.idx")
        if os.path.isfile(canonical):
            if self._extract_arco_value(canonical) > 0:
                return canonical
            print(f"❌ Converted visus.idx exists but is not ARCO: {canonical}")

        try:
            candidates = sorted(
                [
                    os.path.join(output_path, name)
                    for name in os.listdir(output_path)
                    if name.lower().endswith(".idx")
                ]
            )
        except Exception:
            candidates = []

        for idx_path in candidates:
            if os.path.isfile(idx_path) and self._extract_arco_value(idx_path) > 0:
                return idx_path

        print(f"❌ Missing ARCO converted idx under {output_path}")
        return None

    def _has_success_marker(self, output_path: str) -> bool:
        marker = os.path.join(output_path, "_SUCCESS.json")
        return os.path.isfile(marker)
    
    def _handle_conversion_failure(self, dataset_uuid: str, error: Exception):
        """Handle conversion failure - update dataset status."""
        try:
            db_name = self.settings.get('db_name', 'scientistcloud')
            db = self.mongo_client[db_name]
            datasets_collection = db['visstoredatas']
            
            # Get current dataset to check retry count
            dataset = datasets_collection.find_one({'uuid': dataset_uuid})
            if not dataset:
                return
            
            # Check retry count (store in dataset document)
            retry_count = dataset.get('conversion_retry_count', 0)
            max_retries = 3
            
            if retry_count < max_retries:
                # Retry - set back to "conversion queued"
                datasets_collection.update_one(
                    {'uuid': dataset_uuid},
                    {'$set': {
                        'status': 'conversion queued',
                        'conversion_retry_count': retry_count + 1,
                        'conversion_last_error': str(error),
                        'canonical_state': 'conversion_queued',
                        'updated_at': utc_now()
                    }}
                )
                print(f"Dataset {dataset_uuid} will be retried (attempt {retry_count + 1}/{max_retries})")
            else:
                # Max retries reached - mark as failed
                datasets_collection.update_one(
                    {'uuid': dataset_uuid},
                    {'$set': {
                        'status': 'conversion failed',
                        'conversion_last_error': str(error),
                        'canonical_state': 'failed',
                        'updated_at': utc_now()
                    }}
                )
                print(f"Dataset {dataset_uuid} conversion failed after {max_retries} attempts")
        except Exception as e:
            print(f"Error handling conversion failure: {e}")
    
    def _cleanup_old_datasets(self):
        """Clean up old processing locks and check for stale conversions."""
        try:
            # Check for datasets stuck in "converting" status for too long (30 minutes)
            # Reduced from 2 hours to catch stuck jobs faster
            db_name = self.settings.get('db_name', 'scientistcloud')
            db = self.mongo_client[db_name]
            datasets_collection = db['visstoredatas']
            
            thirty_minutes_ago = utc_now() - timedelta(minutes=30)
            
            stale_datasets = datasets_collection.find({
                'status': 'converting',
                'updated_at': {'$lt': thirty_minutes_ago}
            })
            
            for dataset in stale_datasets:
                dataset_uuid = dataset['uuid']
                
                # Check if input directory exists
                input_dir = os.getenv('JOB_IN_DATA_DIR', '/mnt/visus_datasets/upload')
                input_path = os.path.join(input_dir, dataset_uuid)
                
                if not os.path.exists(input_path):
                    # Dataset directory doesn't exist - mark as failed
                    print(f"Found stale conversion for dataset {dataset_uuid}, but input directory doesn't exist. Marking as failed.")
                    datasets_collection.update_one(
                        {'uuid': dataset_uuid},
                        {'$set': {
                            'status': 'conversion failed',
                            'conversion_last_error': f'Stale job: input directory does not exist: {input_path}',
                            'canonical_state': 'failed',
                            'updated_at': utc_now()
                        }}
                    )
                else:
                    # Directory exists - reset to queued for retry
                    print(f"Found stale conversion for dataset {dataset_uuid}, resetting to queued")
                    datasets_collection.update_one(
                        {'uuid': dataset_uuid},
                        {'$set': {
                            'status': 'conversion queued',
                            'canonical_state': 'conversion_queued',
                            'updated_at': utc_now()
                        }}
                    )
                self._release_conversion_lease(dataset_uuid)
                        
        except Exception as e:
            print(f"Error cleaning up old datasets: {e}")
    
    def _handle_google_sync(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Handle Google Drive sync job."""
        parameters = job['parameters']
        user_email = parameters['user_email']
        input_dir = parameters['input_dir']
        data_url = parameters['data_url']
        
        print(f"Starting Google Drive sync for {user_email}")
        
        # Run sync process
        sync_script = os.path.join(os.path.dirname(__file__), '..', 'scripts', 'syncGoogleUser.py')
        if not os.path.exists(sync_script):
            sync_script = 'syncGoogleUser.py'  # Fallback
        
        process = subprocess.Popen([
            'python3', sync_script,
            user_email, input_dir, data_url
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        
        stdout, stderr = process.communicate()
        
        if process.returncode == 0:
            return {
                'status': 'success',
                'message': 'Google Drive sync completed',
                'stdout': stdout
            }
        else:
            raise Exception(f"Google Drive sync failed with return code {process.returncode}: {stderr}")
    
    def _handle_dataset_conversion(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """
        Legacy handler for job-based conversion (kept for backward compatibility).
        New code should use _process_dataset_conversion() which works directly with datasets.
        """
        import json
        
        parameters = job['parameters']
        conversion_input = parameters['input_path']
        output_dir = parameters['output_path']
        sensor = parameters['sensor_type']
        conversion_params = parameters.get('conversion_params', {})
        
        return self._handle_dataset_conversion_direct(
            dataset_uuid=job.get('dataset_uuid', 'unknown'),
            input_path=conversion_input,
            output_path=output_dir,
            sensor=sensor,
            conversion_params=conversion_params
        )
    
    def _handle_file_upload(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Handle file upload job."""
        parameters = job['parameters']
        files = parameters.get('files', [])
        destination = parameters['destination']
        
        print(f"Starting file upload to {destination}")
        
        uploaded_files = []
        for file_path in files:
            if os.path.exists(file_path):
                # Implement your upload logic here
                # This is a placeholder - implement based on your upload requirements
                uploaded_files.append(file_path)
            else:
                print(f"Warning: File {file_path} not found")
        
        return {
            'status': 'success',
            'message': f'Uploaded {len(uploaded_files)} files',
            'uploaded_files': uploaded_files
        }
    
    def _handle_file_extraction(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Handle file extraction (unzipping) job."""
        parameters = job['parameters']
        zip_file = parameters['zip_file']
        extract_dir = parameters['extract_dir']
        
        print(f"Starting file extraction: {zip_file} -> {extract_dir}")
        
        # Create extract directory
        os.makedirs(extract_dir, exist_ok=True)
        
        # Run unzip
        process = subprocess.Popen([
            'unzip', '-o', zip_file, '-d', extract_dir
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        
        stdout, stderr = process.communicate()
        
        if process.returncode == 0:
            return {
                'status': 'success',
                'message': 'File extraction completed',
                'extracted_files': self._list_extracted_files(extract_dir)
            }
        else:
            raise Exception(f"File extraction failed with return code {process.returncode}: {stderr}")
    
    def _handle_data_compression(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Handle data compression job."""
        parameters = job['parameters']
        source_dir = parameters['source_dir']
        compression_type = parameters.get('compression_type', 'lz4')
        
        print(f"Starting data compression: {source_dir}")
        
        # Run compression
        compression_script = 'compressDatasets.py'
        if not os.path.exists(compression_script):
            compression_script = os.path.join(os.path.dirname(__file__), '..', 'scripts', 'compressDatasets.py')
        
        process = subprocess.Popen([
            'python3', compression_script, source_dir
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        
        stdout, stderr = process.communicate()
        
        if process.returncode == 0:
            return {
                'status': 'success',
                'message': 'Data compression completed',
                'stdout': stdout
            }
        else:
            raise Exception(f"Data compression failed with return code {process.returncode}: {stderr}")
    
    def _handle_rsync_transfer(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Handle rsync transfer job."""
        parameters = job['parameters']
        source = parameters['source']
        destination = parameters['destination']
        rsync_options = parameters.get('rsync_options', ['-avz'])
        
        print(f"Starting rsync transfer: {source} -> {destination}")
        
        cmd = ['rsync'] + rsync_options + [source, destination]
        
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        
        stdout, stderr = process.communicate()
        
        if process.returncode == 0:
            return {
                'status': 'success',
                'message': 'Rsync transfer completed',
                'stdout': stdout
            }
        else:
            raise Exception(f"Rsync transfer failed with return code {process.returncode}: {stderr}")
    
    def _format_conversion_params(self, conversion_params: Dict[str, Any]) -> str:
        """Format conversion parameters for the conversion script."""
        if not conversion_params:
            return ""
        
        param_parts = []
        for key, value in conversion_params.items():
            if value:  # Only include non-empty values
                param_parts.append(f"{key}={value}")
        
        return ",".join(param_parts)
    
    def _list_extracted_files(self, extract_dir: str) -> List[str]:
        """List files in the extraction directory."""
        extracted_files = []
        for root, dirs, files in os.walk(extract_dir):
            for file in files:
                extracted_files.append(os.path.join(root, file))
        return extracted_files
    
    def _handle_job_failure(self, job: Dict[str, Any], error: Exception):
        """Handle job failure with retry logic (legacy method - not used in status-based processing)."""
        # This method is deprecated - status-based processing handles failures directly in _process_dataset_conversion
        dataset_uuid = job.get('dataset_uuid', job.get('uuid', 'unknown'))
        print(f"Dataset {dataset_uuid} failed: {error}")
        
        # Update dataset status directly in visstoredatas
        db_name = self.settings.get('db_name', 'scientistcloud')
        db = self.mongo_client[db_name]
        datasets_collection = db['visstoredatas']
        
        datasets_collection.update_one(
            {'uuid': dataset_uuid},
            {'$set': {
                'status': 'conversion failed',
                'conversion_last_error': str(error),
                'updated_at': utc_now()
            }}
        )
    
    def _cleanup_job(self, job: Dict[str, Any], lock_file: str):
        """Clean up job resources."""
        # Remove lock file
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except OSError as e:
                print(f"Warning: Could not remove lock file {lock_file}: {e}")
    
    def _check_stale_jobs(self):
        """
        Check for stale conversions (handled in _cleanup_old_datasets now).
        Kept for backward compatibility but functionality moved to dataset-based processing.
        """
        # Stale job checking is now handled in _cleanup_old_datasets()
        pass
    
    def _is_process_running(self, pid: int) -> bool:
        """Check if a process is still running."""
        try:
            process = psutil.Process(pid)
            return process.is_running() and process.status() != 'zombie'
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
    
    def _cleanup_old_jobs(self):
        """
        Legacy method - cleanup is now handled in _cleanup_old_datasets().
        Kept for backward compatibility.
        """
        # Cleanup is handled in _cleanup_old_datasets()
        pass
    
    def get_queue_stats(self) -> Dict[str, Any]:
        """Get current queue statistics (status-based - queries visstoredatas)."""
        db_name = self.settings.get('db_name', 'scientistcloud')
        db = self.mongo_client[db_name]
        datasets_collection = db['visstoredatas']
        
        # Count datasets by status
        stats = {
            'conversion_queued': datasets_collection.count_documents({'status': 'conversion queued'}),
            'converting': datasets_collection.count_documents({'status': 'converting'}),
            'uploading': datasets_collection.count_documents({'status': 'uploading'}),
            'done': datasets_collection.count_documents({'status': 'done'}),
            'failed': datasets_collection.count_documents({'status': {'$in': ['conversion failed', 'failed']}})
        }
        stats['total'] = sum(stats.values())
        return stats
    
    def submit_job(self, dataset_uuid: str, job_type: str, parameters: Dict[str, Any], 
                   priority: int = 2) -> str:
        """Submit a new job (status-based - updates visstoredatas status, no jobs collection)."""
        db_name = self.settings.get('db_name', 'scientistcloud')
        db = self.mongo_client[db_name]
        datasets_collection = db['visstoredatas']
        
        # Update dataset status based on job type
        if job_type == 'dataset_conversion':
            datasets_collection.update_one(
                {'uuid': dataset_uuid},
                {'$set': {'status': 'conversion queued', 'updated_at': utc_now()}}
            )
        elif job_type == 'file_upload':
            datasets_collection.update_one(
                {'uuid': dataset_uuid},
                {'$set': {'status': 'uploading', 'updated_at': utc_now()}}
            )
        
        return f"job_{dataset_uuid}"  # Return synthetic job_id for backward compatibility


def main():
    """Main entry point for the background service."""
    if len(sys.argv) != 2:
        print("Usage: SCLib_BackgroundService.py <settings.json>")
        sys.exit(1)
    
    try:
        # Load settings
        with open(sys.argv[1]) as f:
            settings = json.load(f)
        
        # Create and start service
        service = SCLib_BackgroundService(settings)
        service.start()
        
    except FileNotFoundError:
        print(f"Settings file not found: {sys.argv[1]}")
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"Invalid JSON in settings file: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Error starting background service: {e}")
        print(traceback.format_exc())
        sys.exit(1)


if __name__ == "__main__":
    main()
