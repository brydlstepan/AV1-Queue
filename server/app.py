"""
AV1 Queue - FastAPI & WebSocket Server
Provides local REST API and real-time WebSocket progress stream for the Queue GUI.
"""

import base64
import secrets
import sys
import os
import re
import json
import time
import asyncio
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, Any, List, Optional
import psutil

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "server" / "static"

# Import QueueManager
sys.path.insert(0, str(BASE_DIR))
from core.queue_manager import QueueManager
from core.pipeline import normalize_audio_format
from core.app_settings import JOB_SETTING_KEYS, load_settings, save_settings
from core.presets_store import (
    delete_preset_file,
    load_presets,
    save_preset_file,
)
from core.handbrake_encode import HANDBRAKE_CLI, handbrake_available, handbrake_cli
from core.watch_folder import WatchFolderService
from core.auto_pause import AutoPauseMonitor

# Connected WebSocket clients
active_websockets: List[WebSocket] = []
loop = None
_watch_service: Optional[WatchFolderService] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global loop
    loop = asyncio.get_running_loop()
    try:
        from core.win_process import boost_current_process
        if boost_current_process():
            print("[qos] Server process opted out of Windows EcoQoS / power throttling")
    except Exception as e:
        print(f"[qos] Could not adjust process QoS: {e}")
    if not handbrake_available():
        if handbrake_cli() != HANDBRAKE_CLI:
            print(f"[!] Custom HandBrakeCLI not found: {handbrake_cli()} — fix or clear it in Settings; encodes will fail")
        else:
            print("[!] bin/handbrake/HandBrakeCLI.exe is missing — run setup.bat; encodes will fail until it's installed")
    elif handbrake_cli() != HANDBRAKE_CLI:
        print(f"[!] Using custom HandBrakeCLI (experimental): {handbrake_cli()}")
    _restart_watch_service()
    auto_pause = AutoPauseMonitor(queue_mgr, load_settings)
    auto_pause.start()
    yield
    auto_pause.stop()
    global _watch_service
    if _watch_service is not None:
        _watch_service.stop()
        _watch_service = None


class BasicAuthMiddleware:
    """
    Optional HTTP Basic Auth, gated by AV1QUEUE_USERNAME / AV1QUEUE_PASSWORD.

    Off entirely (zero behavior change) unless both env vars are set — the
    default loopback-only deployment has never needed this. Loopback requests
    are always exempt: the tray launcher and the local browser tab have no way
    to supply credentials, and 127.0.0.1 already means "this machine". This
    only gates the surface AV1QUEUE_HOST opens up (see docs/CONFIGURATION.md "Network access").

    Pure ASGI (not Starlette's BaseHTTPMiddleware) so it can also gate the
    /ws/live websocket handshake, not just HTTP routes.
    """

    def __init__(self, app):
        self.app = app
        self.username = os.environ.get("AV1QUEUE_USERNAME", "")
        self.password = os.environ.get("AV1QUEUE_PASSWORD", "")
        self.enabled = bool(self.username and self.password)

    async def __call__(self, scope, receive, send):
        if not self.enabled or scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_host = client[0] if client else None
        if client_host in ("127.0.0.1", "::1"):
            await self.app(scope, receive, send)
            return

        if self._authorized(scope):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            # Refuse before accept() — no handshake response body to send.
            await send({"type": "websocket.close", "code": 1008})
            return

        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"www-authenticate", b'Basic realm="AV1 Queue"'),
                (b"content-type", b"text/plain"),
            ],
        })
        await send({"type": "http.response.body", "body": b"Unauthorized"})

    def _authorized(self, scope) -> bool:
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"")
        try:
            auth = auth.decode("latin-1")
        except Exception:
            return False
        if not auth.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
        except Exception:
            return False
        user, _, pw = decoded.partition(":")
        return secrets.compare_digest(user, self.username) and secrets.compare_digest(pw, self.password)


app = FastAPI(title="AV1 Queue", lifespan=lifespan)
app.add_middleware(BasicAuthMiddleware)
queue_mgr = QueueManager()


def broadcast_event(event_type: str, data: Dict[str, Any]):
    """Thread-safe WebSocket broadcaster."""
    if not loop or not active_websockets:
        return
    message = json.dumps({"event": event_type, "data": data})
    for ws in list(active_websockets):
        try:
            asyncio.run_coroutine_threadsafe(ws.send_text(message), loop)
        except Exception:
            # Drop a socket we can no longer schedule a send on, so a long-lived
            # server doesn't accumulate dead entries between receive-loop cleanups.
            if ws in active_websockets:
                active_websockets.remove(ws)


queue_mgr.add_listener(broadcast_event)


def _restart_watch_service():
    """(Re)start the watch-folder service from current settings. Safe to call
    repeatedly — stops any previous observer first."""
    global _watch_service
    if _watch_service is not None:
        _watch_service.stop()
        _watch_service = None
    settings = load_settings()
    if not settings.get("watch_folder_enabled"):
        return
    watch_path = settings.get("watch_folder_path")
    if not watch_path:
        return
    try:
        service = WatchFolderService(
            Path(watch_path),
            queue_mgr,
            load_presets,
            default_preset_id=settings.get("watch_folder_default_preset", ""),
            output_dir=settings.get("watch_folder_output_path") or None,
        )
        service.start()
        _watch_service = service
    except Exception as e:
        print(f"[watch] Failed to start watch folder service: {e}")


# Request Models
class AddJobRequest(BaseModel):
    input_path: str
    output_path: Optional[str] = None
    config: Optional[Dict[str, Any]] = None


class BatchAddRequest(BaseModel):
    paths: List[str]
    config: Optional[Dict[str, Any]] = None


class ActionRequest(BaseModel):
    action: str  # start, pause, resume, stop
    job_id: Optional[str] = None
    # Test Mode fields for apply-test-mode
    test_mode: Optional[bool] = None
    trim_start: Optional[str] = None
    trim_end: Optional[str] = None


class PresetModel(BaseModel):
    id: str
    name: str
    crf: float
    preset: int
    resolution_target: Optional[str] = "source"
    # HandBrake NLMeans denoise preset ("off" = none) and its content tune
    nlmeans: Optional[str] = "off"
    nlmeans_tune: Optional[str] = "none"
    audio_bitrate_51: str
    audio_bitrate_stereo: str
    # Non-default SVT-AV1-Tritium overrides → HandBrake -x encoder options
    svt_params: Optional[Dict[str, Any]] = None


class UpdateJobRequest(BaseModel):
    job_id: str
    config: Optional[Dict[str, Any]] = None
    media_tag: Optional[Dict[str, Any]] = None


class ReorderQueueRequest(BaseModel):
    job_ids: List[str]


class SettingsUpdateRequest(BaseModel):
    autoname_output: Optional[bool] = None
    name_template_movie: Optional[str] = None
    name_template_episode: Optional[str] = None
    svt_lp: Optional[int] = None
    svt_low_memory: Optional[bool] = None
    ssimu2_target: Optional[float] = None
    preserve_dovi_rpu: Optional[bool] = None
    tmdb_lookup: Optional[bool] = None
    tmdb_api_key: Optional[str] = None
    subtitle_search: Optional[bool] = None
    opensubtitles_api_key: Optional[str] = None
    opensubtitles_username: Optional[str] = None
    opensubtitles_password: Optional[str] = None
    watch_folder_enabled: Optional[bool] = None
    watch_folder_autostart: Optional[bool] = None
    watch_folder_path: Optional[str] = None
    watch_folder_output_path: Optional[str] = None
    watch_folder_default_preset: Optional[str] = None
    hour_format: Optional[str] = None
    allow_builtin_preset_edits: Optional[bool] = None
    auto_pause_lock: Optional[bool] = None
    auto_pause_cpu: Optional[bool] = None
    auto_pause_cpu_threshold: Optional[int] = None
    handbrake_cli_path: Optional[str] = None
    # Secret keys (SECRET_SETTINGS) to remove — a blank secret means "keep"
    clear_secrets: Optional[List[str]] = None
    # Pipeline + Test Mode settings (merged, validated in core/app_settings.py).
    # Queued jobs are re-stamped on save and every job re-reads them at start.
    pipeline: Optional[Dict[str, Any]] = None


@app.get("/api/presets")
async def get_presets():
    return load_presets()


@app.post("/api/presets/save")
async def save_preset(preset: PresetModel):
    presets = load_presets()
    incoming = preset.model_dump()
    # Fields that affect queued job snapshots (must match frontend PRESET_SYNC_KEYS)
    sync_keys = (
        "name", "crf", "preset", "resolution_target", "nlmeans", "nlmeans_tune",
        "audio_bitrate_51", "audio_bitrate_stereo", "svt_params",
    )
    # Only overwrite fields the client actually submitted — the editor's
    # payload doesn't always include every field, and blindly overwriting
    # with model defaults would silently wipe values already stored on the
    # preset for any field it omits.
    fields_set = preset.model_fields_set
    allow_builtin = bool(load_settings().get("allow_builtin_preset_edits"))

    existing = next((p for p in presets if p.get("id") == preset.id), None)
    is_new = existing is None
    was_builtin = bool(existing and existing.get("builtin"))
    preset_changed = False

    if existing:
        old = dict(existing)
        merged = dict(existing)
        for key in fields_set:
            merged[key] = incoming.get(key)
        if merged.get("svt_params") is None:
            merged["svt_params"] = existing.get("svt_params") or {}
        for key in sync_keys:
            if key == "svt_params":
                if (old.get("svt_params") or {}) != (merged.get("svt_params") or {}):
                    preset_changed = True
                    break
            elif old.get(key) != merged.get(key):
                preset_changed = True
                break
        to_save = merged
    else:
        if incoming.get("svt_params") is None:
            incoming["svt_params"] = {}
        to_save = incoming

    try:
        save_preset_file(
            to_save,
            is_new=is_new,
            was_builtin=was_builtin,
            allow_builtin_edits=allow_builtin,
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if preset_changed:
        queue_mgr.mark_preset_stale(preset.id)
    return {"status": "ok", "presets": load_presets()}


@app.post("/api/presets/delete")
async def delete_preset(req: ActionRequest):
    if not req.job_id:
        raise HTTPException(status_code=400, detail="Missing preset id")
    allow_builtin = bool(load_settings().get("allow_builtin_preset_edits"))
    try:
        delete_preset_file(req.job_id, allow_builtin_edits=allow_builtin)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"status": "ok", "presets": load_presets()}


HISTORY_DIR = BASE_DIR / "history"
HISTORY_DIR.mkdir(parents=True, exist_ok=True)

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _history_path(job_id: Optional[str]) -> Path:
    """Resolve a history record path, rejecting anything that escapes HISTORY_DIR."""
    if not job_id or not _JOB_ID_RE.match(str(job_id)):
        raise HTTPException(status_code=400, detail="Invalid job_id")
    target = (HISTORY_DIR / f"{job_id}.json").resolve()
    if target.parent != HISTORY_DIR.resolve():
        raise HTTPException(status_code=400, detail="Invalid job_id")
    return target


class OpenPathRequest(BaseModel):
    path: str


@app.get("/api/history")
async def get_history():
    items = []
    for f in HISTORY_DIR.glob("*.json"):
        try:
            with open(f, "r", encoding="utf-8") as hf:
                items.append(json.load(hf))
        except Exception:
            pass
    items.sort(key=lambda x: x.get("completed_at", 0), reverse=True)
    return items


def _remove_history_file(target: Path) -> Optional[str]:
    """
    Delete a history record. Returns None on success, else the reason it failed.
    Retried briefly: on Windows a file that was only just written can be locked
    for a moment by antivirus / the search indexer, and the callers used to
    swallow that error — leaving the record behind with no sign of why.
    """
    last = None
    for attempt in range(6):
        try:
            target.unlink(missing_ok=True)
            return None
        except OSError as e:
            last = e
            try:
                os.chmod(target, 0o666)  # a read-only flag also blocks the delete
            except OSError:
                pass
            time.sleep(0.15 * (attempt + 1))
    print(f"[history] could not delete {target.name}: {last}")
    return str(last)


@app.post("/api/history/delete")
async def delete_history_item(req: ActionRequest):
    target = _history_path(req.job_id)
    err = await asyncio.get_running_loop().run_in_executor(None, _remove_history_file, target)
    if err:
        raise HTTPException(status_code=500, detail=f"Could not delete the history record: {err}")
    return {"status": "ok"}


@app.post("/api/history/requeue")
async def requeue_history_item(req: ActionRequest):
    target = _history_path(req.job_id)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="History record not found")
    try:
        with open(target, "r", encoding="utf-8") as f:
            item = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not read history record: {e}")
    input_path = item.get("input_path")
    if not input_path or not Path(input_path).is_file():
        raise HTTPException(status_code=400, detail="Original source file no longer exists")
    try:
        # The record's naming (title, IMDb id, manual edits) comes back with it
        job = await asyncio.to_thread(
            queue_mgr.add_job, input_path, config=item.get("config"), media_tag=item.get("media_tag"),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    # A copy goes back to the queue; the history record stays as the record of the finished encode.
    return {"status": "ok", "job": job}


async def require_json_post(request: Request) -> None:
    """Guard for POST endpoints that take no body. Every other POST declares a
    JSON model, which a cross-site page can't send without a CORS preflight; a
    bodyless one has nothing to stop a page you happen to have open from firing
    it at 127.0.0.1 (loopback needs no login). Demanding the JSON content type
    makes the browser preflight those too, which this server never answers."""
    if "application/json" not in request.headers.get("content-type", "").lower():
        raise HTTPException(status_code=415, detail="Content-Type must be application/json")


@app.post("/api/history/clear", dependencies=[Depends(require_json_post)])
async def clear_history():
    for f in HISTORY_DIR.glob("*.json"):
        try:
            f.unlink()
        except Exception:
            pass
    return {"status": "ok"}


def _resolved_user_path(raw: Optional[str]) -> Path:
    """Resolve a user-supplied path; reject empty / null-byte paths."""
    if raw is None or not str(raw).strip() or "\x00" in str(raw):
        raise HTTPException(status_code=400, detail="Invalid path")
    return Path(str(raw).strip()).expanduser().resolve()


@app.post("/api/open_folder")
async def open_in_explorer(req: OpenPathRequest):
    p = _resolved_user_path(req.path)
    if not p.exists():
        p = p.parent
    if p.exists():
        # Explorer requires "/select,<path>" as a single token (no space
        # after the comma) — splitting it into two argv items stops Explorer
        # from highlighting the target file.
        if p.is_file():
            subprocess.Popen(["explorer.exe", f"/select,{p}"])
        else:
            subprocess.Popen(["explorer.exe", str(p)])
        return {"status": "ok"}
    raise HTTPException(status_code=404, detail="Path does not exist")


@app.get("/")
async def get_index():
    return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)


@app.get("/api/queue")
async def get_queue():
    return {
        "is_running": queue_mgr.is_running,
        "is_paused": queue_mgr.is_paused,
        "auto_pause_reason": queue_mgr.auto_pause_reason,
        "current_job_id": queue_mgr.current_job_id,
        "jobs": queue_mgr.jobs
    }


@app.post("/api/queue/add")
async def add_job(req: AddJobRequest):
    try:
        # Probe (+ TMDB lookup) can take seconds — keep it off the event loop
        job = await asyncio.to_thread(queue_mgr.add_job, req.input_path, req.output_path, req.config)
        return {"status": "ok", "job": job}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/queue/batch_add")
async def batch_add_jobs(req: BatchAddRequest):
    added = []
    errors = []
    for p in req.paths:
        try:
            job = await asyncio.to_thread(queue_mgr.add_job, p, config=req.config)
            added.append(job)
        except Exception as e:
            errors.append({"path": p, "error": str(e)})
    return {"status": "ok", "added": len(added), "errors": errors, "jobs": added}


@app.post("/api/queue/remove")
async def remove_job(req: ActionRequest):
    if not req.job_id:
        raise HTTPException(status_code=400, detail="Missing job_id")
    success = queue_mgr.remove_job(req.job_id)
    return {"status": "ok", "success": success}


@app.post("/api/queue/update")
async def update_job(req: UpdateJobRequest):
    if not req.job_id:
        raise HTTPException(status_code=400, detail="Missing job_id")
    try:
        job = queue_mgr.update_job(
            req.job_id,
            config_updates=req.config or {},
            media_tag_updates=req.media_tag,
        )
        return {"status": "ok", "job": job}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/queue/reorder")
async def reorder_queue(req: ReorderQueueRequest):
    if not req.job_ids:
        raise HTTPException(status_code=400, detail="Missing job_ids")
    jobs = queue_mgr.reorder_jobs(req.job_ids)
    return {"status": "ok", "jobs": jobs}


@app.post("/api/queue/requeue")
async def requeue_job(req: ActionRequest):
    if not req.job_id:
        raise HTTPException(status_code=400, detail="Missing job_id")
    try:
        job = queue_mgr.requeue_job(req.job_id)
        return {"status": "ok", "job": job}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/queue/action")
async def queue_action(req: ActionRequest):
    act = req.action.lower()
    if act == "start":
        # Off the event loop: start may wait a few seconds for a stopping worker
        try:
            await asyncio.to_thread(queue_mgr.start_queue)
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))
    elif act == "pause":
        queue_mgr.pause_queue()
    elif act == "resume":
        queue_mgr.resume_queue()
    elif act == "stop":
        queue_mgr.stop_queue()
    elif act == "apply-test-mode":
        if req.test_mode is None:
            raise HTTPException(status_code=400, detail="test_mode required")
        tm = {"test_mode": bool(req.test_mode)}
        if tm["test_mode"]:
            tm["trim_start"] = req.trim_start or "01:01:10"
            tm["trim_end"] = req.trim_end or "01:01:30"
        updated = queue_mgr.apply_test_mode_to_queued(tm)
        return {
            "status": "ok",
            "updated": len(updated),
            "is_running": queue_mgr.is_running,
            "is_paused": queue_mgr.is_paused,
            "auto_pause_reason": queue_mgr.auto_pause_reason,
        }
    else:
        raise HTTPException(status_code=400, detail=f"Unknown action {act}")
    return {"status": "ok", "is_running": queue_mgr.is_running, "is_paused": queue_mgr.is_paused,
            "auto_pause_reason": queue_mgr.auto_pause_reason}


@app.get("/api/probe")
async def probe_file(
    path: str = Query(...),
    audio_format: str = Query("opus"),
):
    p = _resolved_user_path(path)
    if not p.exists():
        raise HTTPException(status_code=404, detail="File not found")

    def _probe():
        # ffprobe + frame sampling: seconds on a large / network file
        raw = queue_mgr.pipeline.hdr_processor.probe_video_streams(p)
        media = queue_mgr.pipeline.probe_media(p, probe=raw)
        hdr = queue_mgr.pipeline.hdr_processor.analyze_hdr_and_dovi(p, probe=raw)
        prioritized_audio = queue_mgr.pipeline.select_and_prioritize_audio(
            media["audio_tracks"],
            audio_format=normalize_audio_format(audio_format),
        )
        return {
            "media": media,
            "hdr": hdr,
            "prioritized_audio": prioritized_audio
        }

    return await asyncio.to_thread(_probe)


_GPU_POLL_SECONDS = 6.0
_gpu_cache = {"at": 0.0, "value": None}


def _query_gpu():
    """nvidia-smi is a process spawn; the UI polls system stats every 2s, so this
    is throttled rather than run on every request."""
    now = time.monotonic()
    if _gpu_cache["value"] is not None and now - _gpu_cache["at"] < _GPU_POLL_SECONDS:
        return _gpu_cache["value"]
    gpu_info = None
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2
        )
        if res.returncode == 0:
            parts = [p.strip() for p in res.stdout.strip().split(",")]
            if len(parts) >= 5:
                gpu_info = {
                    "name": parts[0],
                    "utilization": float(parts[1]),
                    "temp": float(parts[2]),
                    "mem_used_mb": float(parts[3]),
                    "mem_total_mb": float(parts[4])
                }
    except Exception:
        pass
    _gpu_cache["at"] = now
    _gpu_cache["value"] = gpu_info
    return gpu_info


@app.get("/api/system")
async def get_system_stats():
    cpu_pct = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()
    gpu_info = _query_gpu()
    return {
        "cpu_percent": cpu_pct,
        "cpu_logical": psutil.cpu_count(logical=True) or 0,
        "cpu_physical": psutil.cpu_count(logical=False) or 0,
        "ram_percent": ram.percent,
        "ram_used_gb": round(ram.used / (1024**3), 1),
        "ram_total_gb": round(ram.total / (1024**3), 1),
        "gpu": gpu_info,
        "handbrake_available": handbrake_available(),
        # lets the UI tell a restarted server from the one it was talking to
        "pid": os.getpid(),
    }


@app.post("/api/server/restart", dependencies=[Depends(require_json_post)])
async def restart_server():
    """
    Kill this server process and start a fresh one (sidebar restart button).
    The replacement is launched first; if that fails the server stays up. A
    running encode dies with the process and is marked "Interrupted — ready to
    retry" when the new server loads the queue.
    """
    from core.server_restart import schedule_exit, spawn_replacement

    try:
        new_pid = spawn_replacement()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not start the replacement server: {e}")
    schedule_exit(queue_mgr.pipeline.kill_all_processes)
    return {"status": "restarting", "old_pid": os.getpid(), "new_pid": new_pid}


@app.get("/api/settings")
async def get_settings():
    return {"status": "ok", "settings": _public_settings(load_settings())}


# Never sent to the browser: the UI only learns whether each one is saved
# (settings.secrets_set) and can replace or clear it, not read it back.
SECRET_SETTINGS = ("tmdb_api_key", "opensubtitles_api_key", "opensubtitles_password")


def _public_settings(data: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(data)
    out["secrets_set"] = {k: bool(str(out.get(k) or "").strip()) for k in SECRET_SETTINGS}
    for k in SECRET_SETTINGS:
        out[k] = ""
    return out


def _validated_handbrake_cli_path(raw: Any, request: Request) -> str:
    """Settings → Custom HandBrakeCLI: blank, or an existing .exe file. Whatever
    is saved here gets executed for every encode, so only a loopback client (the
    machine itself) may change it — a remote user signed in with Basic Auth
    could otherwise make the server run any program on its disk."""
    value = str(raw or "").strip().strip('"')
    current = str(load_settings().get("handbrake_cli_path") or "").strip()
    if value == current:
        return value
    client_host = request.client.host if request.client else None
    if client_host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="Custom HandBrakeCLI can only be changed from this PC")
    if not value:
        return ""
    path = _resolved_user_path(value)
    if path.suffix.lower() != ".exe" or not path.is_file():
        raise HTTPException(status_code=400, detail=f"Custom HandBrakeCLI must be an existing .exe file: {path}")
    return str(path)


@app.post("/api/settings")
async def update_settings(req: SettingsUpdateRequest, request: Request):
    raw = req.model_dump()
    clear_secrets = raw.pop("clear_secrets", None) or []
    updates = {k: v for k, v in raw.items() if v is not None}
    # The UI never has a saved secret to send back, so a blank one means
    # "unchanged"; removing one is the explicit clear_secrets list.
    for k in SECRET_SETTINGS:
        if k in updates and not str(updates[k]).strip():
            del updates[k]
    for k in clear_secrets:
        if k in SECRET_SETTINGS:
            updates[k] = ""
    if "hour_format" in updates:
        fmt = str(updates["hour_format"]).strip()
        if fmt not in ("12", "24"):
            raise HTTPException(status_code=400, detail="hour_format must be '12' or '24'")
        updates["hour_format"] = fmt
    if "auto_pause_cpu_threshold" in updates and not 5 <= updates["auto_pause_cpu_threshold"] <= 95:
        raise HTTPException(status_code=400, detail="auto_pause_cpu_threshold must be 5–95")
    if "handbrake_cli_path" in updates:
        updates["handbrake_cli_path"] = _validated_handbrake_cli_path(updates["handbrake_cli_path"], request)
    try:
        data = save_settings(updates)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    if any(k.startswith("watch_folder_") for k in updates):
        _restart_watch_service()
    if "pipeline" in updates or any(k in updates for k in JOB_SETTING_KEYS):
        # Queued jobs follow the pipeline / naming settings (renamed if needed);
        # a running encode keeps what it started with
        queue_mgr.apply_pipeline_settings_to_queued()
    return {"status": "ok", "settings": _public_settings(data)}


def get_available_drives():
    import string
    from ctypes import windll
    drives = []
    try:
        bitmask = windll.kernel32.GetLogicalDrives()
        for letter in string.ascii_uppercase:
            if bitmask & 1:
                drives.append(f"{letter}:\\")
            bitmask >>= 1
    except Exception:
        drives = ["C:\\", "D:\\", "E:\\"]
    return drives


@app.get("/api/browse")
async def browse_directory(path: Optional[str] = None, dirs_only: bool = False, exe_only: bool = False):
    """File/Directory navigation helper with drive selection (dirs_only: folder
    picker; exe_only: folders + .exe files, for the custom HandBrakeCLI picker)."""
    if not path or path == "" or path == "drives":
        drives = get_available_drives()
        return {
            "current_path": "This PC",
            "parent_path": None,
            "items": [{"name": d, "path": d, "is_dir": True, "size": 0} for d in drives]
        }

    # A bare "E:" means "the current folder on E:" to Windows, not the drive root
    if re.fullmatch(r"[A-Za-z]:", path.strip()):
        path = path.strip() + "\\"
    target = _resolved_user_path(path)
    if not target.exists() or not target.is_dir():
        target = target.parent

    items = []
    try:
        for entry in target.iterdir():
            try:
                is_dir = entry.is_dir()
                if exe_only:
                    is_file_match = entry.suffix.lower() == ".exe"
                else:
                    is_file_match = not dirs_only and entry.suffix.lower() in [".mkv", ".mp4", ".mov", ".avi", ".webm", ".ts", ".m2ts"]
                if is_dir or is_file_match:
                    items.append({
                        "name": entry.name,
                        "path": str(entry.resolve()),
                        "is_dir": is_dir,
                        "size": entry.stat().st_size if not is_dir else 0
                    })
            except Exception:
                pass
    except Exception as e:
        return {"current_path": str(target), "items": [], "error": str(e)}

    # Sort directories first, then alphabetical
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))

    # If at root of a drive, parent goes back to drives list
    parent_p = str(target.parent) if target.parent != target else "drives"

    return {
        "current_path": str(target),
        "parent_path": parent_p,
        "items": items
    }


@app.websocket("/ws/live")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    active_websockets.append(websocket)
    try:
        # Send initial queue snapshot
        await websocket.send_text(json.dumps({
            "event": "initial_state",
            "data": {
                "is_running": queue_mgr.is_running,
                "is_paused": queue_mgr.is_paused,
                "auto_pause_reason": queue_mgr.auto_pause_reason,
                "current_job_id": queue_mgr.current_job_id,
                "jobs": queue_mgr.jobs
            }
        }))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in active_websockets:
            active_websockets.remove(websocket)
    except Exception:
        if websocket in active_websockets:
            active_websockets.remove(websocket)


# UI files change with every pull; make the browser revalidate (cheap 304 via ETag)
# instead of reusing a stale cached app.js / style.css.
NO_CACHE = {"Cache-Control": "no-cache"}


class RevalidatingStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(NO_CACHE)
        return response


# Mount static assets
app.mount("/static", RevalidatingStaticFiles(directory=STATIC_DIR), name="static")
