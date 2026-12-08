"""APNG 解析、像素块校验与按帧合成引擎。

设计要点
--------
* 容器级错误（文件签名错误、数据块头/数据截断、IHDR 缺失或格式不支持）
  抛出 :class:`APNGError`，由 API 层转为 400，且不影响下一份样片。
* 帧级像素块校验（数据块 CRC、zlib 解压、扫描线长度、PNG 滤波器）失败时
  只把该帧 ``fcTL`` 覆盖的矩形记为 ``unknown``，其余帧继续解析。
* 合成严格遵守 APNG 的 dispose 规则：
  - 0 NONE（保留画布）
  - 1 BACKGROUND（清空帧区域为透明）
  - 2 PREVIOUS（还原到本帧渲染前的画布快照）
  未知蒙版与画布同步更新。
* 目标格式：8 位、RGBA（color type 6）、非交错；合成以 SOURCE 为主，
  同时保守实现 OVER。

Pillow 仅用于预览 PNG / 原始帧 PNG 的编码与样片绘制；像素解码走本模块的
严格流水线，以便把损坏隔离到单帧区域。
"""

from __future__ import annotations

import dataclasses
import hashlib
import struct
import zlib
from dataclasses import dataclass, field
from typing import Optional

from PIL import Image, ImageDraw

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 本验片台支持的画布/帧数上限，防止异常文件耗尽内存。
MAX_DIMENSION = 4096
MAX_FRAMES = 500
MAX_CHUNKS = 20000

DISPOSE_NONE = 0
DISPOSE_BACKGROUND = 1
DISPOSE_PREVIOUS = 2
LEGAL_DISPOSES = (DISPOSE_NONE, DISPOSE_BACKGROUND, DISPOSE_PREVIOUS)

BLEND_SOURCE = 0
BLEND_OVER = 1

# fcTL 控制块问题代码（与像素流水线阶段区分，前端据此指出“控制块”问题）。
CONTROL_FCTL_CRC = "fctl_crc"          # fcTL 长度正常但 CRC 不符：整块不可信
CONTROL_ILLEGAL_DISPOSE = "illegal_dispose"  # 处置码不在 0/1/2：像素仍可用
CONTROL_BAD_REGION = "bad_region"
CONTROL_OUT_OF_CANVAS = "out_of_canvas"

DISPOSE_LABELS = {
    DISPOSE_NONE: "保留 NONE",
    DISPOSE_BACKGROUND: "清空 BACKGROUND",
    DISPOSE_PREVIOUS: "还原 PREVIOUS",
}
BLEND_LABELS = {
    BLEND_SOURCE: "SOURCE 替换",
    BLEND_OVER: "OVER 阿尔法合成",
}


class APNGError(Exception):
    """容器级致命错误：整份文件无法按 APNG 检查。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        offset: Optional[int] = None,
        chunk: Optional[str] = None,
        declared_length: Optional[int] = None,
        available: Optional[int] = None,
        missing: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.offset = offset
        self.chunk = chunk
        self.declared_length = declared_length
        self.available = available
        self.missing = missing

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        for key in ("offset", "chunk", "declared_length", "available", "missing"):
            value = getattr(self, key)
            if value is not None:
                d[key] = value
        return d


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    @property
    def area(self) -> int:
        return self.width * self.height


@dataclass
class ChunkInfo:
    type: str
    offset: int
    length: int
    crc_ok: bool
    crc_stored: int
    crc_calc: int


@dataclass
class FrameControl:
    sequence: int
    width: int
    height: int
    x: int
    y: int
    delay_num: int
    delay_den: int
    dispose: int
    blend: int
    crc_ok: bool = True
    crc_stored: int = 0
    crc_calc: int = 0

    @property
    def rect(self) -> Rect:
        return Rect(self.x, self.y, self.width, self.height)

    @property
    def dispose_valid(self) -> bool:
        return self.dispose in LEGAL_DISPOSES

    @property
    def delay_ms(self) -> Optional[int]:
        if self.delay_den == 0:
            # APNG 惯例：分母为 0 时按 100（百分之一秒）处理。
            if self.delay_num == 0:
                return 0
            return self.delay_num * 10
        return round(self.delay_num * 1000 / self.delay_den)

    def control_dict(self) -> dict:
        if self.dispose in DISPOSE_LABELS:
            dispose_label = DISPOSE_LABELS[self.dispose]
        else:
            dispose_label = f"非法处置码 {self.dispose}（合法值仅 0/1/2）"
        return {
            "sequence": self.sequence,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "delay_num": self.delay_num,
            "delay_den": self.delay_den,
            "delay_ms": self.delay_ms,
            "dispose": self.dispose,
            "dispose_valid": self.dispose_valid,
            "dispose_label": dispose_label,
            "blend": self.blend,
            "blend_label": BLEND_LABELS.get(self.blend, f"未知({self.blend})"),
            "crc_ok": self.crc_ok,
            "crc_stored": self.crc_stored,
            "crc_calc": self.crc_calc,
        }


@dataclass
class Frame:
    index: int  # 按 fcTL 出现顺序的原帧号（0 起，默认图为首帧时即默认图）
    control: Optional[FrameControl]
    compressed_parts: list[bytes] = field(default_factory=list)
    data_chunks: list[ChunkInfo] = field(default_factory=list)
    pixels: Optional[bytes] = None  # 解码后的帧区域 RGBA，长度 w*h*4
    status: str = "ok"  # ok | damaged
    error_stage: Optional[str] = None
    error_message: Optional[str] = None
    control_issue: Optional[dict] = None  # fcTL 控制块问题（CRC/非法处置码/区域）
    canvas_width: int = 0
    canvas_height: int = 0

    @property
    def region(self) -> Rect:
        if self.control is not None:
            return self.control.rect
        return Rect(0, 0, 0, 0)

    def mark_damaged(self, stage: str, message: str) -> None:
        self.status = "damaged"
        self.error_stage = stage
        self.error_message = message

    def mark_control_issue(self, code: str, message: str, **extra) -> None:
        self.control_issue = {"code": code, "stage": code, "message": message, **extra}


@dataclass
class IHDR:
    width: int
    height: int
    bit_depth: int
    color_type: int
    compression: int
    filter_method: int
    interlace: int
    crc_ok: bool


@dataclass
class Analysis:
    data: bytes
    filename: str
    sha256: str
    width: int
    height: int
    ihdr: IHDR
    actl_frames: Optional[int]
    actl_plays: Optional[int]
    chunks: list[ChunkInfo]
    frames: list[Frame]
    warnings: list[str] = field(default_factory=list)

    @property
    def frame_count(self) -> int:
        return len(self.frames)


# ---------------------------------------------------------------------------
# 容器解析
# ---------------------------------------------------------------------------

def _chunk_type(raw: bytes) -> str:
    return raw.decode("latin1", errors="replace")


def parse_container(data: bytes) -> tuple[IHDR, Optional[tuple[int, int]], list[ChunkInfo], list[tuple[str, bytes, ChunkInfo]]]:
    """解析 PNG/APNG 分块结构。

    致命的容器问题直接抛 :class:`APNGError`；逐块信息连同 CRC 结果返回。
    """
    if len(data) < len(PNG_SIGNATURE) or data[: len(PNG_SIGNATURE)] != PNG_SIGNATURE:
        head = data[:8].hex(" ") if data else "<空文件>"
        raise APNGError(
            "bad_signature",
            "文件签名错误：不是有效的 PNG/APNG。应以 8 字节签名 "
            "`89 50 4E 47 0D 0A 1A 0A` 开头，实际文件头为 "
            f"`{head}`。",
        )

    pos = len(PNG_SIGNATURE)
    chunks: list[ChunkInfo] = []
    raw_chunks: list[tuple[str, bytes, ChunkInfo]] = []
    ihdr: Optional[IHDR] = None
    actl: Optional[tuple[int, int]] = None
    saw_iend = False

    while pos < len(data):
        if len(chunks) >= MAX_CHUNKS:
            raise APNGError("too_many_chunks", f"数据块数量超过上限 {MAX_CHUNKS}")
        if len(data) - pos < 8:
            raise APNGError(
                "truncated_chunk_header",
                f"数据块头截断：偏移 {pos} 处只剩 {len(data) - pos} 字节，"
                "读取 4 字节长度与 4 字节类型至少需要 8 字节。",
                offset=pos,
                available=len(data) - pos,
            )

        length = struct.unpack(">I", data[pos : pos + 4])[0]
        type_bytes = data[pos + 4 : pos + 8]
        ctype = _chunk_type(type_bytes)
        body_start = pos + 8
        crc_pos = body_start + length
        chunk_end = crc_pos + 4

        if chunk_end > len(data):
            raise APNGError(
                "truncated_chunk",
                f"数据块 {ctype!r} 截断：块声明数据长度 {length} 字节，"
                f"块结束于偏移 {chunk_end}，但文件总共只有 {len(data)} 字节，"
                f"还缺少 {chunk_end - len(data)} 字节。",
                offset=pos,
                chunk=ctype,
                declared_length=length,
                available=max(0, len(data) - body_start),
                missing=chunk_end - len(data),
            )

        chunk_data = data[body_start:crc_pos]
        (crc_stored,) = struct.unpack(">I", data[crc_pos:chunk_end])
        crc_calc = zlib.crc32(type_bytes + chunk_data) & 0xFFFFFFFF
        crc_ok = crc_stored == crc_calc

        info = ChunkInfo(
            type=ctype,
            offset=pos,
            length=length,
            crc_ok=crc_ok,
            crc_stored=crc_stored,
            crc_calc=crc_calc,
        )
        chunks.append(info)
        raw_chunks.append((ctype, chunk_data, info))

        if ctype == "IHDR":
            if length != 13:
                raise APNGError(
                    "bad_ihdr",
                    f"IHDR 数据长度应为 13 字节，实际为 {length} 字节。",
                    offset=pos,
                    chunk="IHDR",
                )
            w, h, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            ihdr = IHDR(w, h, bit_depth, color_type, compression, filter_method, interlace, crc_ok)
            if not crc_ok:
                raise APNGError(
                    "ihdr_crc",
                    "IHDR 块 CRC 校验失败，画布尺寸/颜色格式不可信，无法继续验片。",
                    offset=pos,
                    chunk="IHDR",
                )
        elif ctype == "acTL":
            if length != 8:
                raise APNGError(
                    "bad_actl",
                    f"acTL 数据长度应为 8 字节，实际为 {length} 字节。",
                    offset=pos,
                    chunk="acTL",
                )
            actl_frames, actl_plays = struct.unpack(">II", chunk_data)
            actl = (actl_frames, actl_plays)
        elif ctype == "IEND":
            saw_iend = True
            pos = chunk_end
            break

        pos = chunk_end

    if ihdr is None:
        raise APNGError("missing_ihdr", "文件中缺少 IHDR 块，不是完整的 PNG/APNG。")

    if ihdr.width == 0 or ihdr.height == 0:
        raise APNGError("bad_ihdr", f"IHDR 画布尺寸非法：{ihdr.width}×{ihdr.height}。", chunk="IHDR")
    if ihdr.width > MAX_DIMENSION or ihdr.height > MAX_DIMENSION:
        raise APNGError(
            "image_too_large",
            f"画布尺寸 {ihdr.width}×{ihdr.height} 超过验片上限 {MAX_DIMENSION}。",
            chunk="IHDR",
        )
    if (
        ihdr.bit_depth != 8
        or ihdr.color_type != 6
        or ihdr.compression != 0
        or ihdr.filter_method != 0
        or ihdr.interlace != 0
    ):
        raise APNGError(
            "unsupported_format",
            "本验片台仅支持非交错、8 位、RGBA（color type=6）的 APNG；"
            f"当前文件为 bit_depth={ihdr.bit_depth}, color_type={ihdr.color_type}, "
            f"interlace={ihdr.interlace}。请先用符合要求的配置重导样片。",
            chunk="IHDR",
        )

    if not saw_iend:
        # 结构上能走完但没有 IEND：不一定致命（某些工具省略），给出警告即可。
        pass

    return ihdr, actl, chunks, raw_chunks


def _parse_fctl(data: bytes, info: ChunkInfo) -> FrameControl:
    if len(data) != 26:
        raise APNGError(
            "bad_fctl",
            f"fcTL 数据长度应为 26 字节，实际为 {len(data)} 字节。",
            offset=info.offset,
            chunk="fcTL",
        )
    seq, w, h, x, y, delay_num, delay_den, dispose, blend = struct.unpack(
        ">IIIIIHHBB", data
    )
    return FrameControl(
        sequence=seq,
        width=w,
        height=h,
        x=x,
        y=y,
        delay_num=delay_num,
        delay_den=delay_den,
        dispose=dispose,
        blend=blend,
        crc_ok=info.crc_ok,
        crc_stored=info.crc_stored,
        crc_calc=info.crc_calc,
    )


# ---------------------------------------------------------------------------
# 帧组装与像素解码
# ---------------------------------------------------------------------------

def _unfilter_scanlines(raw: bytes, width: int, height: int, channels: int = 4) -> bytes:
    """对 PNG 扫描线做反滤波，返回紧密排列的 RGBA 字节。"""
    stride = width * channels
    expected = height * (1 + stride)
    if len(raw) != expected:
        raise FrameDecodeError(
            "scanline_length",
            f"像素数据长度校验失败：解压缩后应为 {expected} 字节"
            f"（{height} 行 × (1 滤波字节 + {stride} 像素字节)），实际 {len(raw)} 字节。",
        )

    out = bytearray(height * stride)
    prev = bytearray(stride)
    pos = 0
    for row in range(height):
        filter_type = raw[pos]
        pos += 1
        line = bytearray(raw[pos : pos + stride])
        pos += stride

        if filter_type == 0:  # None
            pass
        elif filter_type == 1:  # Sub
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up = prev[i]
                up_left = prev[i - channels] if i >= channels else 0
                p = left + up - up_left
                pa = abs(p - left)
                pb = abs(p - up)
                pc = abs(p - up_left)
                if pa <= pb and pa <= pc:
                    predictor = left
                elif pb <= pc:
                    predictor = up
                else:
                    predictor = up_left
                line[i] = (line[i] + predictor) & 0xFF
        else:
            raise FrameDecodeError(
                "bad_filter",
                f"第 {row} 条扫描线使用了非法 PNG 滤波器类型 {filter_type}（只允许 0–4）。",
            )

        out[row * stride : (row + 1) * stride] = line
        prev = line

    return bytes(out)


class FrameDecodeError(Exception):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message


def _decode_frame_pixels(frame: Frame) -> None:
    """校验并解码单帧像素；任何失败都记录到 frame 上，不向外抛。"""
    ctrl = frame.control
    if ctrl is None:
        # 没有 fcTL 的裸 IDAT：按整幅画布处理（调用方已把尺寸放到 frame 上）。
        return

    if not ctrl.crc_ok:
        # 块长度为 26（_parse_fctl 已校验）但 CRC 不符：fcTL 里的
        # 几何 / dispose / blend 全部不可信。不能只信解析出的矩形，
        # 合成器会把整幅画布标为未知（播放态与还原态皆是）。
        msg = (
            f"fcTL 帧控制块（序列号 {ctrl.sequence}）长度正常（26 字节）但 CRC 不符："
            f"块内存储 CRC=0x{ctrl.crc_stored:08X}，按类型+数据实算 CRC=0x{ctrl.crc_calc:08X}。"
            "控制块中的帧区域与处置码均不可信，本帧播放态与还原后画布都把整幅画布标记为未知。"
        )
        frame.mark_damaged("crc", msg)
        frame.mark_control_issue(
            CONTROL_FCTL_CRC,
            msg,
            crc_stored=ctrl.crc_stored,
            crc_calc=ctrl.crc_calc,
            chunk_length=26,
        )
        return

    # 帧区域必须落在画布内。
    an_w = frame.canvas_width or (ctrl.x + ctrl.width)
    an_h = frame.canvas_height or (ctrl.y + ctrl.height)
    if ctrl.x < 0 or ctrl.y < 0 or ctrl.width <= 0 or ctrl.height <= 0:
        msg = f"fcTL 帧区域非法：x={ctrl.x}, y={ctrl.y}, w={ctrl.width}, h={ctrl.height}。"
        frame.mark_damaged(CONTROL_BAD_REGION, msg)
        frame.mark_control_issue(CONTROL_BAD_REGION, msg)
        return
    if ctrl.x + ctrl.width > an_w or ctrl.y + ctrl.height > an_h:
        msg = (
            f"帧区域超出画布：区域 (x={ctrl.x}, y={ctrl.y}, w={ctrl.width}, h={ctrl.height})，"
            f"画布 {an_w}×{an_h}。"
        )
        frame.mark_damaged(CONTROL_OUT_OF_CANVAS, msg)
        frame.mark_control_issue(CONTROL_OUT_OF_CANVAS, msg)
        return

    crc_bad = [c for c in frame.data_chunks if not c.crc_ok]
    if crc_bad:
        names = ", ".join(f"{c.type}@偏移{c.offset}" for c in crc_bad[:4])
        frame.mark_damaged(
            "crc",
            f"像素数据块 CRC 校验失败（{len(crc_bad)} 个块：{names}），"
            "块内像素不可信，仅将该帧覆盖区域标记为未知。",
        )
        return

    if not frame.compressed_parts:
        frame.mark_damaged("no_data", "该帧没有任何 IDAT/fdAT 像素数据块。")
        return

    compressed = b"".join(frame.compressed_parts)
    try:
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(compressed)
        raw += decompressor.flush()
        if not decompressor.eof:
            raise FrameDecodeError(
                "inflate",
                "zlib 数据流不完整：解压结束时未到达流末尾（像素块可能被截断或损坏）。",
            )
    except zlib.error as exc:
        frame.mark_damaged(
            "inflate",
            f"像素块 zlib 解压失败：{exc}。帧数据无法还原，覆盖区域标记为未知。",
        )
        return
    except FrameDecodeError as exc:
        frame.mark_damaged(exc.stage, exc.message)
        return

    try:
        pixels = _unfilter_scanlines(raw, ctrl.width, ctrl.height, channels=4)
    except FrameDecodeError as exc:
        frame.mark_damaged(exc.stage, exc.message)
        return

    frame.pixels = pixels
    frame.status = "ok"

    # CRC、帧区域、像素流全部正常，唯独处置码非法：像素与播放态完全可信，
    # 不把帧标为缺损；只登记控制块问题，还原后视图改用三处置交集规则。
    if not ctrl.dispose_valid:
        msg = (
            f"fcTL 处置码（dispose_op）={ctrl.dispose} 非法，APNG 只允许 0=NONE、"
            "1=BACKGROUND、2=PREVIOUS。该帧 CRC、帧区域与像素流均正常，"
            "播放态整幅合成与本帧原始像素仍可查看；“还原后画布”无法确定唯一处置，"
            "帧区域内仅在保留/清空/还原三种假设下 RGBA 完全一致的像素照常显示，"
            "其余标记为未知。"
        )
        frame.mark_control_issue(
            CONTROL_ILLEGAL_DISPOSE,
            msg,
            value=ctrl.dispose,
            legal=list(LEGAL_DISPOSES),
        )


def analyze(data: bytes, filename: str = "upload.apng") -> Analysis:
    """完整解析并校验一份 APNG。容器致命错误抛 :class:`APNGError`。"""
    ihdr, actl, chunks, raw_chunks = parse_container(data)

    frames: list[Frame] = []
    current: Optional[Frame] = None

    for ctype, chunk_data, info in raw_chunks:
        if ctype == "fcTL":
            ctrl = _parse_fctl(chunk_data, info)
            if len(frames) >= MAX_FRAMES:
                raise APNGError("too_many_frames", f"帧数超过上限 {MAX_FRAMES}。", chunk="fcTL")
            frame = Frame(index=len(frames), control=ctrl, canvas_width=ihdr.width, canvas_height=ihdr.height)
            frames.append(frame)
            current = frame
        elif ctype == "IDAT":
            if current is None:
                # 兼容没有前置 fcTL 的普通 PNG / 默认图：按整幅画布建隐式首帧。
                ctrl = FrameControl(
                    sequence=-1,
                    width=ihdr.width,
                    height=ihdr.height,
                    x=0,
                    y=0,
                    delay_num=0,
                    delay_den=100,
                    dispose=DISPOSE_NONE,
                    blend=BLEND_SOURCE,
                )
                frame = Frame(
                    index=0,
                    control=ctrl,
                    canvas_width=ihdr.width,
                    canvas_height=ihdr.height,
                )
                frames.append(frame)
                current = frame
            current.compressed_parts.append(chunk_data)
            current.data_chunks.append(info)
        elif ctype == "fdAT":
            if current is None:
                raise APNGError(
                    "fdat_without_fctl",
                    "遇到 fdAT 数据块，但前面没有对应的 fcTL 帧控制块，APNG 结构顺序非法。",
                    offset=info.offset,
                    chunk="fdAT",
                )
            if len(chunk_data) < 4:
                current.mark_damaged(
                    "bad_fdat",
                    f"fdAT 块 @偏移{info.offset} 长度仅 {len(chunk_data)} 字节，"
                    "缺少 4 字节帧序列号。",
                )
                current.data_chunks.append(info)
                continue
            # fdAT = 4 字节 sequence_number + 帧压缩数据；序列号不参与像素流。
            current.compressed_parts.append(chunk_data[4:])
            current.data_chunks.append(info)

    for frame in frames:
        _decode_frame_pixels(frame)

    warnings: list[str] = []
    if actl is not None:
        declared_frames, plays = actl
        if declared_frames != len(frames):
            warnings.append(
                f"acTL 声明 num_frames={declared_frames}，实际解析到 {len(frames)} 个 fcTL 帧。"
            )
        if plays == 0:
            warnings.append("acTL num_plays=0：无限循环播放。")
    elif len(frames) <= 1:
        warnings.append("文件不含 acTL 动画控制块，按单张 PNG（默认图首帧）检查。")

    sha = hashlib.sha256(data).hexdigest()
    return Analysis(
        data=data,
        filename=filename,
        sha256=sha,
        width=ihdr.width,
        height=ihdr.height,
        ihdr=ihdr,
        actl_frames=actl[0] if actl else None,
        actl_plays=actl[1] if actl else None,
        chunks=chunks,
        frames=frames,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 合成与未知蒙版
# ---------------------------------------------------------------------------

def mask_rects(mask: bytearray, width: int, height: int) -> list[Rect]:
    """把布尔蒙版提取为 4-连通分量的外接矩形列表。"""
    seen = bytearray(width * height)
    rects: list[Rect] = []
    for start in range(width * height):
        if not mask[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        min_x = max_x = start % width
        min_y = max_y = start // width
        while stack:
            idx = stack.pop()
            x = idx % width
            y = idx // width
            if x < min_x:
                min_x = x
            elif x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            elif y > max_y:
                max_y = y
            # 四邻域
            if x > 0:
                n = idx - 1
                if mask[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
            if x + 1 < width:
                n = idx + 1
                if mask[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
            if y > 0:
                n = idx - width
                if mask[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
            if y + 1 < height:
                n = idx + width
                if mask[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
        rects.append(Rect(min_x, min_y, max_x - min_x + 1, max_y - min_y + 1))
    rects.sort(key=lambda r: (r.y, r.x))
    return rects


def _set_mask_rect(mask: bytearray, w: int, rect: Rect, value: int) -> None:
    x0 = max(0, rect.x)
    y0 = max(0, rect.y)
    x1 = min(w, rect.x + rect.width)
    y1 = min(rect.height + rect.y, len(mask) // w)
    if x1 <= x0 or y1 <= y0:
        return
    row_bytes = bytes([value]) * (x1 - x0)
    for y in range(y0, y1):
        start = y * w + x0
        mask[start : start + (x1 - x0)] = row_bytes


def _clear_canvas_rect(canvas: bytearray, mask: bytearray, w: int, rect: Rect) -> None:
    """DISPOSE_BACKGROUND：帧区域还原为透明黑，且成为“已知”状态。"""
    x0 = max(0, rect.x)
    y0 = max(0, rect.y)
    x1 = min(w, rect.x + rect.width)
    h = len(mask) // w
    y1 = min(h, rect.y + rect.height)
    if x1 <= x0 or y1 <= y0:
        return
    for y in range(y0, y1):
        px_start = (y * w + x0) * 4
        px_end = (y * w + x1) * 4
        canvas[px_start:px_end] = b"\x00" * (px_end - px_start)
        m_start = y * w + x0
        mask[m_start : m_start + (x1 - x0)] = b"\x00" * (x1 - x0)


def _alpha_over(dst: bytearray, dst_off: int, src: bytes, src_off: int) -> None:
    """对单个 RGBA 像素做 OVER 合成，结果写回 dst。"""
    sa = src[src_off + 3]
    if sa == 0:
        return
    if sa == 255:
        dst[dst_off : dst_off + 4] = src[src_off : src_off + 4]
        return
    da = dst[dst_off + 3]
    inv = 255 - sa
    out_a = sa + da * inv / 255
    if out_a == 0:
        dst[dst_off : dst_off + 4] = b"\x00\x00\x00\x00"
        return
    for c in range(3):
        sc = src[src_off + c]
        dc = dst[dst_off + c]
        dst[dst_off + c] = int((sc * sa + dc * da * inv / 255) / out_a) & 0xFF
    dst[dst_off + 3] = int(out_a) & 0xFF


def _render_frame(frame: Frame, canvas: bytearray, mask: bytearray, W: int, H: int) -> None:
    """把一帧渲染到画布与未知蒙版上（应用 blend_op，不处理 dispose）。"""
    ctrl = frame.control
    if ctrl is None:
        return
    rect = ctrl.rect
    x0, y0 = rect.x, rect.y
    fw, fh = rect.width, rect.height

    if frame.status != "ok" or frame.pixels is None:
        # 像素块校验失败：只把本帧覆盖区域标为未知，画布旧像素保留（预览会打 hatch）。
        _set_mask_rect(mask, W, rect, 1)
        return

    src = frame.pixels
    if ctrl.blend == BLEND_SOURCE:
        # 源列 [sx0, sx0+copy_w) 映射到画布列 [dx0, dx0+copy_w)；
        # 行按 y0+row 一一对应（越界行跳过）。
        sx0 = max(0, -x0)
        dx0 = max(0, x0)
        copy_w = min(fw - sx0, W - dx0)
        for row in range(fh):
            cy = y0 + row
            if cy < 0 or cy >= H or copy_w <= 0:
                continue
            s_off = (row * fw + sx0) * 4
            d_off = (cy * W + dx0) * 4
            n = copy_w * 4
            canvas[d_off : d_off + n] = src[s_off : s_off + n]
            m_off = cy * W + dx0
            mask[m_off : m_off + copy_w] = b"\x00" * copy_w
        return

    # BLEND_OVER：逐像素阿尔法合成；未知状态按“源是否完全确定结果”更新。
    for row in range(fh):
        cy = y0 + row
        if cy < 0 or cy >= H:
            continue
        for col in range(fw):
            cx = x0 + col
            if cx < 0 or cx >= W:
                continue
            s_off = (row * fw + col) * 4
            d_off = (cy * W + cx) * 4
            sa = src[s_off + 3]
            if sa == 255:
                canvas[d_off : d_off + 4] = src[s_off : s_off + 4]
                mask[cy * W + cx] = 0
            elif sa == 0:
                # 源完全透明：结果就是目标，未知状态不变。
                continue
            else:
                if not mask[cy * W + cx]:
                    _alpha_over(canvas, d_off, src, s_off)
                    mask[cy * W + cx] = 0
                # 目标未知时不伪造颜色，蒙版保持未知。


ViewState = tuple[bytes, bytearray]


def _full_canvas_mask(W: int, H: int) -> bytearray:
    return bytearray(b"\x01" * (W * H))


def _illegal_dispose_post(
    frame: Frame,
    after_canvas: bytearray,
    after_mask: bytearray,
    pre_canvas: bytes,
    pre_mask: bytearray,
    W: int,
    H: int,
) -> ViewState:
    """处置码非法时的“还原后画布”确定性交集。

    对帧区域内每个像素，分别取三种合法处置下的结果 RGBA：
      * NONE 保留   -> 本帧渲染后的画布像素（SOURCE 下即帧像素）；
      * BACKGROUND 清空 -> ``(0,0,0,0)``；
      * PREVIOUS 还原 -> 本帧渲染前的画布快照像素。
    三种结果的 RGBA 完全一致、且保留/还原两端的未知蒙版都为已知时，才视为
    “可确定”，照常显示并把未知位清零；其余像素一律标未知（画布颜色保留保留态，
    预览时被斜纹覆盖）。区域外不做任何改动，沿用渲染前/原画布与原未知状态。
    """
    ctrl = frame.control
    assert ctrl is not None
    rect = ctrl.rect
    x0 = max(0, rect.x)
    y0 = max(0, rect.y)
    x1 = min(W, rect.x + rect.width)
    y1 = min(H, rect.y + rect.height)

    post_canvas = bytearray(after_canvas)
    post_mask = bytearray(after_mask)
    clear_px = b"\x00\x00\x00\x00"

    for y in range(y0, y1):
        row_base = y * W
        for x in range(x0, x1):
            idx = row_base + x
            off = idx * 4
            keep_px = bytes(after_canvas[off : off + 4])
            restore_px = pre_canvas[off : off + 4]
            if (
                after_mask[idx] == 0
                and pre_mask[idx] == 0
                and keep_px == clear_px
                and restore_px == clear_px
            ):
                # 三种处置都只能得到已知的透明黑：这是可确定的同一 RGBA。
                post_canvas[off : off + 4] = clear_px
                post_mask[idx] = 0
            else:
                post_mask[idx] = 1
    return bytes(post_canvas), post_mask


class _Replay:
    """按原帧顺序前向推演画布 RGBA 与未知蒙版。

    一次遍历即可为每帧同时得到播放态 / 还原态快照，报告与图像端点共用
    同一套步进逻辑，保证“两种视图与逐帧报告吻合”。任意目标帧的按需
    重放也走同一个 :meth:`step`。
    """

    def __init__(self, analysis: Analysis) -> None:
        self.W = analysis.width
        self.H = analysis.height
        self.canvas = bytearray(self.W * self.H * 4)
        self.mask = bytearray(self.W * self.H)

    def step(self, frame: Frame) -> tuple[ViewState, ViewState]:
        """推进一帧，返回 ``(display 快照, post 快照)``。

        快照中的 canvas 为 ``bytes``、mask 为独立 ``bytearray``，
        调用方持有后不受后续步进影响。
        """
        W, H = self.W, self.H
        ctrl = frame.control
        dispose = ctrl.dispose if ctrl is not None else DISPOSE_NONE

        # 1) fcTL CRC 不符：控制块不可信，几何/处置一律不采用。
        #    播放态与还原态都把整幅画布标未知，且不写入任何像素。
        if frame.control_issue is not None and frame.control_issue.get("code") == CONTROL_FCTL_CRC:
            self.mask = _full_canvas_mask(W, H)
            disp: ViewState = (bytes(self.canvas), bytearray(self.mask))
            return disp, (bytes(self.canvas), bytearray(self.mask))

        # PREVIOUS 需要渲染前快照；非法处置需要渲染前快照做三处置交集。
        need_previous_snapshot = dispose == DISPOSE_PREVIOUS or dispose not in LEGAL_DISPOSES
        pre_canvas: Optional[bytes] = bytes(self.canvas) if need_previous_snapshot else None
        pre_mask: Optional[bytearray] = bytearray(self.mask) if need_previous_snapshot else None

        # 2) 渲染本帧（像素损坏时只把 fcTL 矩形置未知）。
        _render_frame(frame, self.canvas, self.mask, W, H)
        disp = (bytes(self.canvas), bytearray(self.mask))

        # 3) 应用本帧 dispose，得到还原后视图。
        if dispose == DISPOSE_BACKGROUND and ctrl is not None:
            _clear_canvas_rect(self.canvas, self.mask, W, ctrl.rect)
            post: ViewState = (bytes(self.canvas), bytearray(self.mask))
        elif dispose == DISPOSE_PREVIOUS and pre_canvas is not None and pre_mask is not None:
            self.canvas = bytearray(pre_canvas)
            self.mask = pre_mask
            post = (bytes(self.canvas), bytearray(self.mask))
        elif dispose not in LEGAL_DISPOSES:
            # 非法处置：post 是逐像素三假设交集的不确定性视图；
            # 时间线本身按确定的播放态（等价 NONE 保留）继续，
            # 这样后续好帧的覆盖/清空/PREVIOUS 还原都有唯一起点。
            assert pre_canvas is not None and pre_mask is not None
            post = _illegal_dispose_post(
                frame, self.canvas, self.mask, pre_canvas, pre_mask, W, H
            )
        else:
            # DISPOSE_NONE：还原后即播放态。
            post = disp
        return disp, post


def compose_state(
    analysis: Analysis, target_index: int, mode: str = "display"
) -> tuple[bytes, bytearray]:
    """重放到目标帧，返回该帧 ``display``（播放态）或 ``post``（应用 dispose 后）
    的画布 RGBA 字节与未知蒙版。"""
    replay = _Replay(analysis)
    for k, frame in enumerate(analysis.frames):
        disp, post = replay.step(frame)
        if k == target_index:
            return post if mode == "post" else disp
    raise IndexError(f"帧号 {target_index} 越界：共 {analysis.frame_count} 帧")


def simulate_frame_rects(analysis: Analysis) -> list[dict]:
    """对全部帧做一次前向推演，产出每帧播放态/还原后的未知矩形与像素计数。"""
    W, H = analysis.width, analysis.height
    replay = _Replay(analysis)
    result: list[dict] = []
    for i, frame in enumerate(analysis.frames):
        disp, post = replay.step(frame)
        disp_mask = disp[1]
        post_mask = post[1]
        disp_rects = mask_rects(disp_mask, W, H)
        post_rects = mask_rects(post_mask, W, H)
        result.append(
            {
                "index": i,
                "unknown_display": [r.as_dict() for r in disp_rects],
                "unknown_post": [r.as_dict() for r in post_rects],
                "unknown_pixels_display": sum(disp_mask),
                "unknown_pixels_post": sum(post_mask),
            }
        )
    return result


# ---------------------------------------------------------------------------
# 预览图编码（Pillow）
# ---------------------------------------------------------------------------

_HATCH_A = (231, 76, 60, 235)    # 红
_HATCH_B = (255, 193, 7, 235)    # 琥珀
_HATCH_STEP = 7


def build_preview_png(canvas_rgba: bytes, mask: bytearray, width: int, height: int) -> bytes:
    """把未知蒙版渲染成红/琥珀斜纹占位，返回 PNG 字节。"""
    img = Image.frombytes("RGBA", (width, height), canvas_rgba)
    warn = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    warn_px = warn.load()
    for y in range(height):
        for x in range(width):
            if mask[y * width + x]:
                stripe = ((x + y) // _HATCH_STEP) & 1
                warn_px[x, y] = _HATCH_A if stripe == 0 else _HATCH_B
    composed = Image.alpha_composite(img, warn)
    # 斜纹上再压一层深色交叉线，让“未知”语义更明确。
    draw = ImageDraw.Draw(composed)
    for y in range(0, height, 4):
        for x in range(0, width, 4):
            if mask[y * width + x]:
                draw.point((x, y), fill=(60, 10, 10, 180))
    import io

    buf = io.BytesIO()
    composed.save(buf, format="PNG")
    return buf.getvalue()


def build_frame_png(pixels: bytes, width: int, height: int) -> bytes:
    img = Image.frombytes("RGBA", (width, height), pixels)
    import io

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_view_png(analysis: Analysis, index: int, mode: str = "display") -> bytes:
    canvas, mask = compose_state(analysis, index, mode)
    return build_preview_png(canvas, mask, analysis.width, analysis.height)


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

def build_report(analysis: Analysis) -> dict:
    rects_by_index = {item["index"]: item for item in simulate_frame_rects(analysis)}

    frames_out: list[dict] = []
    ok_count = 0
    damaged_count = 0
    control_issue_count = 0
    fctl_crc_count = 0
    illegal_dispose_count = 0
    for frame in analysis.frames:
        i = frame.index
        rect_info = rects_by_index.get(
            i,
            {
                "unknown_display": [],
                "unknown_post": [],
                "unknown_pixels_display": 0,
                "unknown_pixels_post": 0,
            },
        )
        if frame.status == "ok":
            ok_count += 1
        else:
            damaged_count += 1

        if frame.control_issue is not None:
            control_issue_count += 1
            code = frame.control_issue.get("code")
            if code == CONTROL_FCTL_CRC:
                fctl_crc_count += 1
            elif code == CONTROL_ILLEGAL_DISPOSE:
                illegal_dispose_count += 1

        chunk_summary = [
            {
                "type": c.type,
                "offset": c.offset,
                "length": c.length,
                "crc_ok": c.crc_ok,
            }
            for c in frame.data_chunks
        ]
        item = {
            "index": i,
            "ordinal": i + 1,
            "control": frame.control.control_dict() if frame.control else None,
            "region": frame.region.as_dict(),
            "status": frame.status,
            "error": (
                {"stage": frame.error_stage, "message": frame.error_message}
                if frame.status == "damaged"
                else None
            ),
            "control_issue": frame.control_issue,
            "data_chunks": chunk_summary,
            "compressed_bytes": sum(len(p) for p in frame.compressed_parts),
            "unknown_display": rect_info["unknown_display"],
            "unknown_post": rect_info["unknown_post"],
            "unknown_pixels_display": rect_info.get("unknown_pixels_display", 0),
            "unknown_pixels_post": rect_info.get("unknown_pixels_post", 0),
            "has_unknown_display": bool(rect_info["unknown_display"]),
            "has_unknown_post": bool(rect_info["unknown_post"]),
        }
        frames_out.append(item)

    return {
        "filename": analysis.filename,
        "sha256": analysis.sha256,
        "file_size": len(analysis.data),
        "signature_valid": True,
        "canvas": {"width": analysis.width, "height": analysis.height},
        "apng": {
            "acTL_num_frames": analysis.actl_frames,
            "acTL_num_plays": analysis.actl_plays,
            "frame_count": analysis.frame_count,
            "animated": analysis.actl_frames is not None and analysis.frame_count > 1,
            "profile": "8-bit RGBA / non-interlaced / SOURCE-ready",
        },
        "warnings": analysis.warnings,
        "frames": frames_out,
        "summary": {
            "total_frames": analysis.frame_count,
            "ok_frames": ok_count,
            "damaged_frames": damaged_count,
            "control_issue_frames": control_issue_count,
            "fctl_crc_frames": fctl_crc_count,
            "illegal_dispose_frames": illegal_dispose_count,
            "frames_with_unknown_display": sum(
                1 for f in frames_out if f["has_unknown_display"]
            ),
            "frames_with_unknown_post": sum(1 for f in frames_out if f["has_unknown_post"]),
        },
    }
