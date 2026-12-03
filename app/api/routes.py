"""本地 HTTP 接口。只给本机桌面窗口用。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, StreamingResponse

from app import __version__
from app.core.desktop_save import choose_download_folder
from app.core.editor import EditorError
from app.core.output_save import rendered_output_file, save_rendered_video
from app.core.updates import UpdateError, get_updates
from app.core.ffmpeg import FFmpegError, ffmpeg_available, resolve_bin
from app.core.origin import (
    choose_import_paths,
    desktop_available,
    expand_import_paths,
    is_app_copy,
    remember_origin,
    take_native_drop_paths,
)
from app.core.relay import RelayError
from app.paths import data_dir, exports_dir, video_dir
from app.paths import safe_filename
from app.schemas import (
    AccountAction,
    AccountCodeRequest,
    AccountCredentials,
    AccountOptions,
    AccountTotpRequest,
    CutRequest,
    EditPlanProgress,
    RechargeInfo,
    RechargeOrder,
    RechargeOrderRequest,
    RechargeOrders,
    CutsUpdate,
    JobPublic,
    MasksPublic,
    MasksUpdate,
    RenderRequest,
    StickerPublic,
    MAX_CONCURRENCY,
    SettingPublic,
    SettingUpdate,
)
from app.services.manager import AuthRequired, BusyError, JobNotFound, get_manager

router = APIRouter(prefix="/api")

_JOB_ID = re.compile(r"^[0-9a-f]{32}$")
_ALLOWED = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv", ".mpeg", ".mpg", ".ts"}
_MAX_BYTES = 2 * 1024 * 1024 * 1024
_MAX_BATCH = 20


class BatchFileError(BaseModel):
    filename: str
    detail: str


class BatchCreated(BaseModel):
    jobs: list[JobPublic]
    errors: list[BatchFileError]


class BatchExportRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=20)


class SpeechRetryRequest(BaseModel):
    part: Literal["transcribe", "judge"]


class QueueState(BaseModel):
    paused: bool


class SharedRuleSubmit(BaseModel):
    word: str = ""
    category: str = ""
    description: str = ""


class RuleChangeBody(BaseModel):
    op: str = ""
    target: str = ""
    item_id: str = ""
    before: dict | None = None
    after: dict | None = None


class CompanyRuleSubmit(BaseModel):
    changes: list[RuleChangeBody] = Field(default_factory=list)


_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}


def require_login() -> None:
    try:
        get_manager().ensure_logged_in()
    except AuthRequired as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _check_id(job_id: str) -> str:
    if not _JOB_ID.fullmatch(job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return job_id


async def _state(job_id: str):
    try:
        return await get_manager().get(_check_id(job_id))
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


def _media_type(path: Path) -> str:
    return _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


async def _write_upload(upload: UploadFile, dest: Path) -> None:
    size = 0
    try:
        with dest.open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise HTTPException(status_code=413, detail="视频超过 2GB 限制")
                handle.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if size <= 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="视频文件是空的")


def open_in_file_manager(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
        return
    command = ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reveal_in_file_manager(path: Path) -> None:
    """打开文件所在目录，并选中这个文件。"""
    if not path.is_file():
        raise FileNotFoundError(path)
    if sys.platform == "win32":
        # explorer 的 /select 和路径必须写在同一个参数里。
        subprocess.Popen(["explorer", f"/select,{path}"])
        return
    if sys.platform == "darwin":
        subprocess.Popen(
            ["open", "-R", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    subprocess.Popen(
        ["xdg-open", str(path.parent)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@router.get("/update")
async def update_status(refresh: int = 0) -> dict:
    center = get_updates()
    if refresh:
        return await asyncio.to_thread(center.check)
    return center.snapshot()


@router.post("/update")
async def update_apply() -> dict:
    busy = get_manager().active_job_count() > 0
    try:
        return await asyncio.to_thread(get_updates().start, busy=busy)
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/health")
async def health(request: Request) -> dict:
    payload: dict = {
        "ok": True,
        "version": __version__,
        "data_dir": str(data_dir()),
        "ffmpeg": ffmpeg_available(),
        "mcp": bool(getattr(request.app.state, "mcp_ready", False)),
        "desktop": desktop_available(),
    }
    if payload["ffmpeg"]:
        payload["ffmpeg_path"] = resolve_bin("ffmpeg")
    else:
        payload["ffmpeg_error"] = "未找到 ffmpeg 或 ffprobe"
    return payload


def _shared_proxy(method: str, path: str, body: dict | None = None):
    from app.core.shared_rules import SharedRulesError, admin_shared_request

    token = get_manager().relay_credentials()[0]
    try:
        return admin_shared_request(token, method, path, body)
    except SharedRulesError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None


@router.get("/shared-rules/approved")
async def shared_rules_approved() -> list:
    data = _shared_proxy("GET", "/v1/shared-rules/approved")
    return data if isinstance(data, list) else []


@router.get("/shared-rules/mine")
async def shared_rules_mine() -> list:
    data = _shared_proxy("GET", "/v1/shared-rules/mine")
    return data if isinstance(data, list) else []


@router.post("/shared-rules")
async def shared_rules_submit(body: SharedRuleSubmit) -> dict:
    data = _shared_proxy(
        "POST",
        "/v1/shared-rules",
        {"word": body.word, "category": body.category, "description": body.description},
    )
    return data if isinstance(data, dict) else {}


@router.get("/company-rules")
async def company_rules_effective() -> dict:
    """已通过、正在生效的公司规则。刷新时写入本机设置。"""
    data = _shared_proxy("GET", "/v1/company-rules")
    return data if isinstance(data, dict) else {}


@router.get("/company-rules/submissions")
async def company_rules_mine() -> list:
    data = _shared_proxy("GET", "/v1/company-rules/submissions/mine")
    return data if isinstance(data, list) else []


@router.post("/company-rules/submissions")
async def company_rules_submit(body: CompanyRuleSubmit) -> dict:
    data = _shared_proxy(
        "POST",
        "/v1/company-rules/submissions",
        {"changes": [item.model_dump() for item in body.changes]},
    )
    return data if isinstance(data, dict) else {}


@router.get("/console")
async def console_info(request: Request) -> dict:
    """控制台在另一个本机端口，界面据此决定是否显示入口。"""
    url = str(getattr(request.app.state, "console_url", "") or "")
    return {"enabled": bool(url), "url": url}


@router.get("/settings", response_model=SettingPublic)
async def read_settings() -> SettingPublic:
    return await get_manager().prepare_settings()


@router.put("/settings", response_model=SettingPublic)
async def write_settings(patch: SettingUpdate) -> SettingPublic:
    return await get_manager().update_settings(patch)


def _account_call(exc: RelayError) -> HTTPException:
    status = exc.status if 400 <= exc.status <= 599 else 502
    return HTTPException(status_code=status, detail=str(exc))


def _account_email(value: str) -> str:
    cleaned = value.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", cleaned):
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    return cleaned


@router.get("/account/options", response_model=AccountOptions)
async def account_options() -> AccountOptions:
    return await get_manager().account_options()


@router.post("/account/send-code", response_model=AccountAction)
async def account_send_code(body: AccountCodeRequest) -> AccountAction:
    try:
        return await get_manager().account_send_code(_account_email(body.email))
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post("/account/register", response_model=AccountAction)
async def account_register(body: AccountCredentials) -> AccountAction:
    try:
        return await get_manager().account_register(_account_email(body.email), body.password, body.verify_code.strip())
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post("/account/login", response_model=AccountAction)
async def account_login(body: AccountCredentials) -> AccountAction:
    try:
        return await get_manager().account_login(_account_email(body.email), body.password)
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post("/account/login/2fa", response_model=AccountAction)
async def account_login_2fa(body: AccountTotpRequest) -> AccountAction:
    try:
        return await get_manager().account_login_2fa(body.totp_code)
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post("/account/logout", response_model=AccountAction)
async def account_logout() -> AccountAction:
    try:
        return await get_manager().account_logout()
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post("/account/refresh", response_model=AccountAction)
async def account_refresh() -> AccountAction:
    try:
        return await get_manager().account_refresh()
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.get("/account/recharge", response_model=RechargeInfo, dependencies=[Depends(require_login)])
async def recharge_info() -> RechargeInfo:
    try:
        return await get_manager().recharge_info()
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.get("/account/recharge/orders", response_model=RechargeOrders, dependencies=[Depends(require_login)])
async def list_recharge_orders() -> RechargeOrders:
    try:
        return RechargeOrders(orders=await get_manager().list_recharges())
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post("/account/recharge/orders", response_model=RechargeOrder, dependencies=[Depends(require_login)])
async def create_recharge_order(body: RechargeOrderRequest) -> RechargeOrder:
    try:
        return await get_manager().create_recharge(body.amount, body.payment_type)
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.get("/account/recharge/orders/{order_id}", response_model=RechargeOrder, dependencies=[Depends(require_login)])
async def read_recharge_order(order_id: int) -> RechargeOrder:
    try:
        return await get_manager().recharge_order(order_id)
    except RelayError as exc:
        raise _account_call(exc) from exc


@router.post(
    "/account/recharge/orders/{order_id}/cancel",
    response_model=RechargeOrder,
    dependencies=[Depends(require_login)],
)
async def cancel_recharge_order(order_id: int) -> RechargeOrder:
    try:
        return await get_manager().cancel_recharge(order_id)
    except RelayError as exc:
        raise _account_call(exc) from exc


class ImportRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=_MAX_BATCH)
    fps: float | None = None
    concurrency: int | None = None


@router.post("/jobs", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def create_job(
    file: UploadFile = File(...),
    fps: float | None = Form(default=None),
    concurrency: int | None = Form(default=None),
    origin_path: str = Form(default=""),
) -> JobPublic:
    return await _accept_upload(file, fps, concurrency, origin_path)


@router.post("/jobs/batch", response_model=BatchCreated, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def create_jobs(
    files: list[UploadFile] = File(...),
    fps: float | None = Form(default=None),
    concurrency: int | None = Form(default=None),
    origin_path: list[str] | None = Form(default=None),
) -> BatchCreated:
    if not files:
        raise HTTPException(status_code=400, detail="请选择视频")
    if len(files) > _MAX_BATCH:
        raise HTTPException(status_code=400, detail="一次最多上传 20 个视频")
    jobs: list[JobPublic] = []
    errors: list[BatchFileError] = []
    origins = origin_path or []
    for index, file in enumerate(files):
        origin = origins[index] if index < len(origins) else ""
        try:
            jobs.append(await _accept_upload(file, fps, concurrency, origin))
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            errors.append(BatchFileError(filename=file.filename or "", detail=detail))
    if not jobs and errors:
        raise HTTPException(status_code=400, detail=errors[0].detail)
    return BatchCreated(jobs=jobs, errors=errors)


@router.post("/jobs/import", response_model=BatchCreated, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def import_jobs(body: ImportRequest) -> BatchCreated:
    if body.fps is not None and not 0.5 <= body.fps <= 2:
        raise HTTPException(status_code=400, detail="抽帧 FPS 需要在 0.5 到 2 之间")
    if body.concurrency is not None and not 1 <= body.concurrency <= MAX_CONCURRENCY:
        raise HTTPException(status_code=400, detail=f"并发数需要在 1 到 {MAX_CONCURRENCY} 之间")
    selected, notice = expand_import_paths(body.paths)
    if not selected:
        raise HTTPException(status_code=400, detail=notice or "没有可导入的视频")
    jobs: list[JobPublic] = []
    errors: list[BatchFileError] = []
    for src, _label in selected:
        try:
            jobs.append(await _import_local(src, body.fps, body.concurrency))
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            errors.append(BatchFileError(filename=src.name, detail=detail))
    if not jobs and errors:
        raise HTTPException(status_code=400, detail=errors[0].detail)
    return BatchCreated(jobs=jobs, errors=errors)


async def _import_local(src: Path, fps: float | None, concurrency: int | None) -> JobPublic:
    filename = safe_filename(src.name)
    job_id = uuid.uuid4().hex
    directory = video_dir(job_id)
    dest = directory / filename
    directory.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(src, dest)
        state = await get_manager().create_job(
            dest,
            filename,
            job_id=job_id,
            fps=fps,
            concurrency=concurrency,
            origin_path=str(src.resolve()),
        )
    except BusyError as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AuthRequired as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
    return state.to_public()


async def _accept_upload(
    file: UploadFile,
    fps: float | None,
    concurrency: int | None,
    origin_path: str = "",
) -> JobPublic:
    filename = safe_filename(file.filename or "video.mp4")
    if Path(filename).suffix.lower() not in _ALLOWED:
        raise HTTPException(status_code=400, detail=f"不支持的视频格式：{filename}")
    if fps is not None and not 0.5 <= fps <= 2:
        raise HTTPException(status_code=400, detail="抽帧 FPS 需要在 0.5 到 2 之间")
    if concurrency is not None and not 1 <= concurrency <= MAX_CONCURRENCY:
        raise HTTPException(status_code=400, detail=f"并发数需要在 1 到 {MAX_CONCURRENCY} 之间")
    job_id = uuid.uuid4().hex
    directory = video_dir(job_id)
    dest = directory / filename
    directory.mkdir(parents=True, exist_ok=True)
    try:
        await _write_upload(file, dest)
        state = await get_manager().create_job(
            dest,
            filename,
            job_id=job_id,
            fps=fps,
            concurrency=concurrency,
            origin_path=remember_origin(file.filename or filename, origin_path),
        )
    except BusyError as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AuthRequired as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except HTTPException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
    return state.to_public()


@router.get("/queue", response_model=QueueState, dependencies=[Depends(require_login)])
async def read_queue() -> QueueState:
    return QueueState(paused=get_manager().queue_paused)


@router.post("/queue/pause", response_model=QueueState, dependencies=[Depends(require_login)])
async def pause_queue() -> QueueState:
    return QueueState(paused=await get_manager().pause_queue())


@router.post("/queue/resume", response_model=QueueState, dependencies=[Depends(require_login)])
async def resume_queue() -> QueueState:
    return QueueState(paused=await get_manager().resume_queue())


@router.delete("/queue", dependencies=[Depends(require_login)])
async def clear_queue() -> dict:
    deleted = await get_manager().clear_queue()
    return {"ok": True, "deleted": deleted}


@router.delete("/jobs", dependencies=[Depends(require_login)])
async def delete_all_jobs() -> dict:
    deleted = await get_manager().delete_all()
    return {"ok": True, "deleted": deleted}


@router.get("/jobs", response_model=list[JobPublic], response_model_by_alias=True, dependencies=[Depends(require_login)])
async def list_jobs() -> list[JobPublic]:
    return await get_manager().list_jobs()


@router.get("/jobs/{job_id}", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def read_job(job_id: str) -> JobPublic:
    return (await _state(job_id)).to_public()


@router.get("/jobs/{job_id}/events", dependencies=[Depends(require_login)])
async def job_events(job_id: str) -> StreamingResponse:
    await _state(job_id)

    async def generate():
        async for payload in get_manager().iter_events(job_id):
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/jobs/{job_id}/retry-frames", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def retry_failed_frames(job_id: str) -> JobPublic:
    _check_id(job_id)
    try:
        state = await get_manager().retry_failed_frames(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except BusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="视频文件不存在") from exc
    return state.to_public()


@router.post("/jobs/{job_id}/retry-speech", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def retry_speech(job_id: str, body: SpeechRetryRequest) -> JobPublic:
    _check_id(job_id)
    try:
        state = await get_manager().retry_speech(job_id, body.part)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except BusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="视频文件不存在") from exc
    return state.to_public()


@router.post("/jobs/{job_id}/cancel", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def cancel_job(job_id: str) -> JobPublic:
    _check_id(job_id)
    try:
        state = await get_manager().cancel(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    return state.to_public()


@router.delete("/jobs/{job_id}", dependencies=[Depends(require_login)])
async def delete_job(job_id: str) -> dict:
    _check_id(job_id)
    await get_manager().delete(job_id)
    return {"ok": True}


@router.get("/jobs/{job_id}/media", dependencies=[Depends(require_login)])
async def job_media(job_id: str) -> FileResponse:
    state = await _state(job_id)
    try:
        path = get_manager().media_source(state)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="预览还没准备好") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="视频文件不存在")
    media_type = "video/mp4" if path.name == "preview.mp4" else _media_type(path)
    return FileResponse(
        path,
        media_type=media_type,
        filename=state.filename if path.name != "preview.mp4" else path.name,
        content_disposition_type="inline",
    )


@router.get("/jobs/{job_id}/strip/{index}", dependencies=[Depends(require_login)])
async def job_strip(job_id: str, index: int) -> FileResponse:
    _check_id(job_id)
    try:
        path = await get_manager().strip_image(job_id, index)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="缩略图不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FileResponse(path, media_type="image/jpeg")


@router.get("/jobs/{job_id}/output", dependencies=[Depends(require_login)])
async def job_output(job_id: str) -> FileResponse:
    state = await _state(job_id)
    if not state.output_path:
        raise HTTPException(status_code=404, detail="还没有剪辑结果")
    path = Path(state.output_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="剪辑文件不存在")
    return FileResponse(path, media_type="video/mp4", filename=path.name, content_disposition_type="inline")


@router.post("/jobs/{job_id}/output/save", dependencies=[Depends(require_login)])
async def save_job_output(job_id: str) -> dict:
    _check_id(job_id)
    try:
        state = await get_manager().get(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    source = rendered_output_file(state.id, state.output_path, video_dir(state.id))
    if source is None:
        raise HTTPException(status_code=404, detail="还没有成片")
    result = await asyncio.to_thread(
        save_rendered_video,
        source,
        state.filename,
        choose_folder=choose_download_folder,
        blocked_roots=(data_dir(),),
    )
    if result["cancelled"]:
        return result
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"] or "成片没有保存")
    return result


@router.get("/jobs/{job_id}/export", dependencies=[Depends(require_login)])
async def export_job(job_id: str, fmt: str = "json") -> FileResponse:
    if fmt not in {"json", "xlsx"}:
        raise HTTPException(status_code=400, detail="只支持 json 或 xlsx")
    _check_id(job_id)
    try:
        path = await get_manager().export(job_id, fmt)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    media = (
        "application/json"
        if fmt == "json"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileResponse(path, media_type=media, filename=path.name)


@router.post("/jobs/export", dependencies=[Depends(require_login)])
async def export_jobs(body: BatchExportRequest) -> FileResponse:
    seen: set[str] = set()
    for job_id in body.ids:
        _check_id(job_id)
        seen.add(job_id)
    if len(seen) < 2:
        raise HTTPException(status_code=400, detail="批量导出至少需要 2 个视频")
    try:
        path = await get_manager().export_batch(body.ids)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=path.name,
    )


async def _edit_public(job_id: str, action):
    _check_id(job_id)
    try:
        state = await action()
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except (EditorError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FFmpegError as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
    return state.to_public()


@router.post("/jobs/{job_id}/edit/plan", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def plan_edit(job_id: str, body: CutRequest) -> JobPublic:
    return await _edit_public(job_id, lambda: get_manager().plan_edit(job_id, body.padding_sec))


@router.post(
    "/jobs/{job_id}/edit/plan/background",
    response_model=EditPlanProgress,
    status_code=202,
    dependencies=[Depends(require_login)],
)
async def start_edit_plan(job_id: str, body: CutRequest) -> EditPlanProgress:
    _check_id(job_id)
    try:
        return await get_manager().start_edit_plan(job_id, body.padding_sec)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/jobs/{job_id}/edit/plan/background",
    response_model=EditPlanProgress,
    dependencies=[Depends(require_login)],
)
async def edit_plan_progress(job_id: str) -> EditPlanProgress:
    _check_id(job_id)
    try:
        return await get_manager().edit_plan_progress(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


@router.put("/jobs/{job_id}/cuts", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def update_cuts(job_id: str, body: CutsUpdate) -> JobPublic:
    return await _edit_public(job_id, lambda: get_manager().save_cuts(job_id, body.cuts))


@router.post("/jobs/{job_id}/cut/render", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def render_edit(job_id: str, body: RenderRequest | None = None) -> JobPublic:
    allow = bool(body.allow_uncovered) if body is not None else False
    return await _edit_public(
        job_id, lambda: get_manager().render_edit(job_id, allow_uncovered=allow)
    )


@router.post("/jobs/{job_id}/cut", response_model=JobPublic, response_model_by_alias=True, dependencies=[Depends(require_login)])
async def cut_job(job_id: str, body: CutRequest) -> JobPublic:
    return await _edit_public(
        job_id,
        lambda: get_manager().cut(job_id, body.padding_sec, allow_uncovered=body.allow_uncovered),
    )


_STICKER_LIMIT = 2 * 1024 * 1024


@router.get("/jobs/{job_id}/masks", response_model=MasksPublic, dependencies=[Depends(require_login)])
async def get_masks(job_id: str) -> MasksPublic:
    _check_id(job_id)
    try:
        return await get_manager().get_masks(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


@router.put("/jobs/{job_id}/masks", response_model=MasksPublic, dependencies=[Depends(require_login)])
async def update_masks(job_id: str, body: MasksUpdate) -> MasksPublic:
    _check_id(job_id)
    try:
        return await get_manager().save_masks(job_id, body.masks)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except (EditorError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="贴纸不存在") from exc


@router.post("/stickers", response_model=StickerPublic, dependencies=[Depends(require_login)])
async def upload_sticker(file: UploadFile = File(...)) -> StickerPublic:
    data = await file.read(_STICKER_LIMIT + 1)
    if len(data) > _STICKER_LIMIT:
        raise HTTPException(status_code=400, detail="贴纸不能超过 2MB")
    try:
        sticker_id = get_manager().add_sticker(data)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return StickerPublic(id=sticker_id)


@router.get("/stickers", response_model=list[StickerPublic], dependencies=[Depends(require_login)])
async def list_stickers() -> list[StickerPublic]:
    return [StickerPublic(id=item) for item in get_manager().list_stickers()]


@router.get("/stickers/{sticker_id}", dependencies=[Depends(require_login)])
async def get_sticker(sticker_id: str) -> FileResponse:
    try:
        path = get_manager().sticker_path(sticker_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="贴纸不存在") from exc
    return FileResponse(path, media_type="image/png")


def _original_video(state) -> Path:
    origin = (state.origin_path or "").strip()
    if origin:
        path = Path(origin)
        if path.is_file():
            return path
        raise HTTPException(status_code=404, detail="原来的视频已经不在导入时的位置")
    source = Path(state.source_path)
    if source.is_file() and not is_app_copy(source, state.id):
        return source
    raise HTTPException(status_code=404, detail="没有记下导入时的位置。重新导入后才能打开原来的文件夹")


@router.post("/jobs/{job_id}/reveal", dependencies=[Depends(require_login)])
async def reveal_job_video(job_id: str) -> dict:
    state = await _state(job_id)
    path = _original_video(state)
    try:
        reveal_in_file_manager(path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="原来的视频已经不在导入时的位置") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"无法打开文件夹：{exc}") from exc
    return {"path": str(path)}


class OpenDirRequest(BaseModel):
    target: str = Field(default="exports", pattern="^(exports|data)$")


@router.post("/system/dropped-paths", dependencies=[Depends(require_login)])
async def dropped_paths() -> dict:
    """取走桌面窗口刚记下的拖放路径。审核页在 iframe 里，调用不到 pywebview。"""
    paths = await asyncio.to_thread(take_native_drop_paths)
    return {"paths": paths}


@router.post("/system/choose-import", dependencies=[Depends(require_login)])
async def choose_import() -> dict:
    """在桌面窗口里打开文件和文件夹选择。没有窗口时不弹对话框。"""
    if not desktop_available():
        return {"files": [], "error": ""}
    selected = await asyncio.to_thread(choose_import_paths)
    files, error = expand_import_paths(selected)
    return {
        "files": [{"path": str(path), "label": label} for path, label in files],
        "error": error,
    }


@router.post("/system/open-dir", dependencies=[Depends(require_login)])
async def open_dir(body: OpenDirRequest) -> dict:
    path = data_dir() if body.target == "data" else exports_dir()
    try:
        open_in_file_manager(path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"无法打开文件夹：{exc}") from exc
    return {"path": str(path)}
