"""FastAPI 验片页后端：上传 APNG、按原帧号取合成预览与原始帧。

所有检查都在请求内完成；容器级错误返回 400 且不建立会话，因此上传下一份
样片不受上一份失败影响。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import apng
from .apng import APNGError, Analysis, build_frame_png, build_report, render_view_png

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(os.environ.get("APNG_STATIC_DIR", str(BASE_DIR / "static")))
SAMPLES_DIR = Path(os.environ.get("APNG_SAMPLES_DIR", str(BASE_DIR / "samples")))
MAX_UPLOAD_BYTES = int(os.environ.get("APNG_MAX_UPLOAD_BYTES", str(32 * 1024 * 1024)))
MAX_SESSIONS = 16

SAMPLE_META: dict[str, dict] = {
    "normal.apng": {
        "title": "正常样片 normal.apng",
        "kind": "normal",
        "description": "5 帧 8 位 RGBA 非交错 SOURCE；覆盖 NONE / BACKGROUND / PREVIOUS 三种 dispose。",
    },
    "damaged_restore.apng": {
        "title": "坏帧·全幅补齐·还原缺损 damaged_restore.apng",
        "kind": "damaged",
        "description": "帧 #1 像素块截断失败（区域标未知）；帧 #2 全幅 SOURCE 补齐；帧 #2 为 PREVIOUS，还原后 #1 局部区域仍缺损。",
    },
    "truncated.apng": {
        "title": "截断样片 truncated.apng",
        "kind": "fatal",
        "description": "末个数据块声明长度超出文件结尾，应报“数据块截断”，整份拒绝但不影响后续检查。",
    },
    "bad_signature.apng": {
        "title": "坏签名负例 bad_signature.apng",
        "kind": "fatal",
        "description": "文件头不是 PNG 签名，应报“文件签名错误”。",
    },
}

app = FastAPI(
    title="APNG 验片台",
    version="1.0.0",
    description="核查受损 APNG 样片：按原帧号跳看整幅合成 PNG 与缺损原因，未知区域随 APNG dispose 规则更新。",
)


@dataclass
class Session:
    aid: str
    filename: str
    analysis: Analysis
    report: dict
    created_at: float = field(default_factory=time.time)
    image_cache: dict[tuple[int, str], bytes] = field(default_factory=dict)


SESSIONS: dict[str, Session] = {}
SESS_LOCK = threading.Lock()


def _error(status: int, err: APNGError | HTTPException | dict) -> JSONResponse:
    if isinstance(err, APNGError):
        return JSONResponse(status_code=status, content={"error": err.to_dict()})
    if isinstance(err, HTTPException):
        return JSONResponse(
            status_code=err.status_code,
            content={"error": {"code": "http_error", "message": str(err.detail)}},
        )
    return JSONResponse(status_code=status, content={"error": err})


def _store_session(filename: str, data: bytes) -> Session:
    analysis = apng.analyze(data, filename=filename)
    report = build_report(analysis)
    aid = uuid.uuid4().hex
    session = Session(aid=aid, filename=filename, analysis=analysis, report=report)
    with SESS_LOCK:
        SESSIONS[aid] = session
        # 简单 LRU：超出上限时淘汰最旧会话。
        if len(SESSIONS) > MAX_SESSIONS:
            oldest = min(SESSIONS.values(), key=lambda s: s.created_at)
            SESSIONS.pop(oldest.aid, None)
    return session


def _read_upload(upload: UploadFile) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = upload.file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"上传文件超过上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB。",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _resolve_sample(sample_id: str) -> Path:
    # 只允许 samples 目录下的纯文件名，杜绝路径穿越。
    if not sample_id or "/" in sample_id or "\\" in sample_id or ".." in sample_id:
        raise HTTPException(status_code=400, detail=f"非法样片标识：{sample_id!r}")
    path = (SAMPLES_DIR / sample_id).resolve()
    try:
        path.relative_to(SAMPLES_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="样片路径越界。")
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"样片不存在：{sample_id}")
    return path


@app.get("/healthz", tags=["meta"])
def healthz() -> dict:
    return {"status": "ok", "service": "apng-inspector", "version": app.version}


@app.get("/api/samples", tags=["samples"])
def list_samples() -> dict:
    samples = []
    if SAMPLES_DIR.is_dir():
        for path in sorted(SAMPLES_DIR.glob("*.apng")):
            meta = SAMPLE_META.get(
                path.name,
                {"title": path.name, "kind": "sample", "description": "内置样片。"},
            )
            samples.append(
                {
                    "id": path.name,
                    "file": path.name,
                    "size": path.stat().st_size,
                    **meta,
                }
            )
    return {"samples": samples, "samples_dir": str(SAMPLES_DIR)}


@app.get("/api/samples/{sample_id}/download", tags=["samples"])
def download_sample(sample_id: str) -> FileResponse:
    path = _resolve_sample(sample_id)
    return FileResponse(
        str(path),
        media_type="image/apng",
        filename=path.name,
    )


@app.post("/api/inspect", tags=["inspect"])
def inspect_upload(file: UploadFile = File(...)) -> JSONResponse:
    filename = file.filename or "upload.apng"
    try:
        data = _read_upload(file)
    except HTTPException as exc:
        return _error(exc.status_code, exc)
    if not data:
        return _error(
            400,
            APNGError("empty_file", "上传内容为空，无法检查。"),
        )
    try:
        session = _store_session(filename, data)
    except APNGError as exc:
        return _error(400, exc)
    except Exception as exc:  # noqa: BLE001 - 任何意外都不能拖垮服务/后续检查
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": f"解析失败：{exc}"}},
        )
    return JSONResponse(status_code=200, content={"analysis_id": session.aid, "report": session.report})


@app.post("/api/inspect/sample/{sample_id}", tags=["inspect"])
def inspect_sample(sample_id: str) -> JSONResponse:
    path = _resolve_sample(sample_id)
    try:
        data = path.read_bytes()
        session = _store_session(path.name, data)
    except APNGError as exc:
        return _error(400, exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": f"样片解析失败：{exc}"}},
        )
    return JSONResponse(status_code=200, content={"analysis_id": session.aid, "report": session.report})


@app.get("/api/analysis/{aid}", tags=["analysis"])
def get_report(aid: str) -> dict:
    session = SESSIONS.get(aid)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在或已过期，请重新上传。")
    return {"analysis_id": aid, "report": session.report}


def _get_session(aid: str) -> Session:
    session = SESSIONS.get(aid)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在或已过期，请重新上传样片。")
    return session


@app.get("/api/analysis/{aid}/frames/{index}/image", tags=["frames"])
def frame_image(aid: str, index: int, mode: str = "display") -> Response:
    session = _get_session(aid)
    if mode not in ("display", "post"):
        raise HTTPException(status_code=400, detail="mode 只能是 display 或 post。")
    if index < 0 or index >= session.analysis.frame_count:
        raise HTTPException(
            status_code=404,
            detail=f"帧号 {index} 越界：共 {session.analysis.frame_count} 帧（原帧号 0–{session.analysis.frame_count - 1}）。",
        )
    cache_key = (index, mode)
    png = session.image_cache.get(cache_key)
    if png is None:
        png = render_view_png(session.analysis, index, mode)
        session.image_cache[cache_key] = png
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/analysis/{aid}/frames/{index}/raw", tags=["frames"])
def frame_raw(aid: str, index: int) -> Response:
    session = _get_session(aid)
    frames = session.analysis.frames
    if index < 0 or index >= len(frames):
        raise HTTPException(status_code=404, detail=f"帧号 {index} 越界。")
    frame = frames[index]
    if frame.status != "ok" or frame.pixels is None or frame.control is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "frame_pixel_unavailable",
                "message": f"帧 #{index} 像素块校验失败：{frame.error_message}",
                "stage": frame.error_stage,
            },
        )
    png = build_frame_png(frame.pixels, frame.control.width, frame.control.height)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
