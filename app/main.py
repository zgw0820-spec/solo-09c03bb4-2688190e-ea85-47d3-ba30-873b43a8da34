"""FastAPI 验片页后端：上传 APNG、按原帧号取合成预览与原始帧。

所有检查都在请求内完成；容器级错误返回 400 且不建立会话，因此上传下一份
样片不受上一份失败影响。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import OrderedDict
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

# 跳查用合成 PNG 的有界缓存：条目数与总字节双上限，淘汰采用 LRU。
# 同样尺寸的样片无论多少帧，为反复跳看额外留存的合成画面内存都有固定上限，
# 不随帧数线性增长；未命中时由 compose_state 按需重放（临时画布用完即释放）。
IMAGE_CACHE_MAX_ENTRIES = int(os.environ.get("APNG_IMAGE_CACHE_ENTRIES", "8"))
IMAGE_CACHE_MAX_BYTES = int(os.environ.get("APNG_IMAGE_CACHE_BYTES", str(48 * 1024 * 1024)))

SAMPLE_META: dict[str, dict] = {
    "normal.apng": {
        "title": "正常样片 normal.apng",
        "kind": "normal",
        "description": "5 帧 8 位 RGBA 非交错 SOURCE；覆盖 NONE / BACKGROUND / PREVIOUS 三种 dispose。完好对照。",
    },
    "bad_fctl_crc.apng": {
        "title": "fcTL CRC 不符·整幅未知 bad_fctl_crc.apng",
        "kind": "control",
        "description": "帧 #1 的 fcTL 块长度正常（26 字节）但 CRC 不符：播放态与还原后都把整幅画布标未知；帧 #2 全幅 SOURCE 好帧且 dispose=PREVIOUS，播放补齐、还原后整幅未知复现。",
    },
    "bad_dispose.apng": {
        "title": "非法处置码·三处置交集 bad_dispose.apng",
        "kind": "control",
        "description": "帧 #1 的 fcTL CRC、帧区域与像素流均正常，仅 dispose=9 非法：播放图与原始帧可看；还原后帧区域内仅在保留/清空/还原下 RGBA 一致的透明像素照常，其余标未知。其后 #2 演示 BACKGROUND 清空、#3 演示 PREVIOUS 还原。",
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


class BoundedImageCache(OrderedDict):
    """按 ``(帧号, 视图)`` 缓存渲染好的 PNG 字节。

    继承 :class:`OrderedDict` 以保持字典访问兼容，另加条目数/总字节双上限与
    LRU 淘汰；所有读写经同一把锁，可在线程池路由中安全使用。
    """

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        super().__init__()
        self.max_entries = max(1, max_entries)
        self.max_bytes = max(1, max_bytes)
        self.used_bytes = 0
        self._lock = threading.Lock()

    def get(self, key: tuple[int, str], default=None):  # type: ignore[override]
        with self._lock:
            value = super().get(key, None)
            if value is not None:
                self.move_to_end(key)
            return value if value is not None else default

    def put(self, key: tuple[int, str], value: bytes) -> None:
        with self._lock:
            old = super().get(key)
            if old is not None:
                self.used_bytes -= len(old)
            self[key] = value
            self.move_to_end(key)
            self.used_bytes += len(value)
            # 先按条目数、再按总字节淘汰最久未用；单张超大图也不会让上限失效。
            while len(self) > 0 and (
                len(self) > self.max_entries or self.used_bytes > self.max_bytes
            ):
                evicted_key, evicted = self.popitem(last=False)
                self.used_bytes -= len(evicted)
                if evicted_key == key and len(self) == 0:
                    break

    def byte_size(self) -> int:
        with self._lock:
            return self.used_bytes


app = FastAPI(
    title="APNG 验片台",
    version="1.1.0",
    description="核查受损 APNG 样片：按原帧号跳看整幅合成 PNG 与缺损原因；严格处理 fcTL CRC 与非法处置码。",
)


@dataclass
class Session:
    aid: str
    filename: str
    analysis: Analysis
    report: dict
    created_at: float = field(default_factory=time.time)
    image_cache: BoundedImageCache = field(
        default_factory=lambda: BoundedImageCache(IMAGE_CACHE_MAX_ENTRIES, IMAGE_CACHE_MAX_BYTES)
    )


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
        session.image_cache.put(cache_key, png)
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
