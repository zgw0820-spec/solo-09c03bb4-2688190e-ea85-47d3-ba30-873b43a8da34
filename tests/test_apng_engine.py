"""APNG 引擎单元测试：签名/截断致命错误、帧级损坏隔离、dispose 与未知蒙版。"""

from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image

import generate_samples as gen
from app import apng

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"


def read_sample(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


# ---------------------------------------------------------------------------
# 容器级致命错误
# ---------------------------------------------------------------------------

def test_bad_signature_raises_fatal() -> None:
    with pytest.raises(apng.APNGError) as ei:
        apng.analyze(b"NOTPNG!!" + b"\x00" * 64, "bad.apng")
    assert ei.value.code == "bad_signature"
    assert "签名" in ei.value.message


def test_empty_file_raises() -> None:
    with pytest.raises(apng.APNGError) as ei:
        apng.analyze(b"", "empty.apng")
    assert ei.value.code == "bad_signature"


def test_truncated_sample_raises_truncated_chunk() -> None:
    with pytest.raises(apng.APNGError) as ei:
        apng.analyze(read_sample("truncated.apng"), "truncated.apng")
    err = ei.value
    assert err.code == "truncated_chunk"
    assert err.chunk == "fdAT"
    assert err.declared_length == 4096
    assert err.missing and err.missing > 0
    assert "截断" in err.message


def test_truncated_header_raises() -> None:
    data = bytearray(gen.SIG) + gen.ihdr(16, 16)
    # 只留下 3 字节块头
    data += b"\x00\x00\x00"
    with pytest.raises(apng.APNGError) as ei:
        apng.analyze(bytes(data), "h.apng")
    assert ei.value.code == "truncated_chunk_header"


def test_unsupported_format_rejected() -> None:
    # 8 位 RGB（color type 2）非交错 -> 不在支持范围。
    ihdr_rgb = gen.chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
    data = gen.SIG + ihdr_rgb + gen.chunk(b"IEND", b"")
    with pytest.raises(apng.APNGError) as ei:
        apng.analyze(data, "rgb.png")
    assert ei.value.code == "unsupported_format"


# ---------------------------------------------------------------------------
# 正常样片：全部帧 OK，三种 dispose 语义正确
# ---------------------------------------------------------------------------

def test_normal_sample_all_frames_ok() -> None:
    an = apng.analyze(read_sample("normal.apng"), "normal.apng")
    assert an.width == gen.NORMAL_W and an.height == gen.NORMAL_H
    assert an.actl_frames == 5
    assert len(an.frames) == 5
    assert all(f.status == "ok" for f in an.frames)
    report = apng.build_report(an)
    assert report["summary"]["damaged_frames"] == 0
    assert report["summary"]["frames_with_unknown_display"] == 0
    assert report["summary"]["frames_with_unknown_post"] == 0


def test_normal_dispose_semantics_pixels() -> None:
    an = apng.analyze(read_sample("normal.apng"), "normal.apng")
    W, H = gen.NORMAL_W, gen.NORMAL_H

    def pixel(canvas: bytes, x: int, y: int) -> tuple[int, int, int, int]:
        off = (y * W + x) * 4
        return tuple(canvas[off : off + 4])  # type: ignore[return-value]

    # 帧 #1 KEEP：A 槽位变成橙色并在后续保留。
    c1, _ = apng.compose_state(an, 1, "display")
    ax, ay, aw, ah = gen.SLOT_A
    assert pixel(c1, ax + 3, ay + 3) == gen.NORMAL_COLOR_A

    # 帧 #2 BACKGROUND：播放态 B 为绿色；应用 dispose 后 B 被清空为透明。
    c2, _ = apng.compose_state(an, 2, "display")
    bx, by, bw, bh = gen.SLOT_B
    assert pixel(c2, bx + 3, by + 3) == gen.NORMAL_COLOR_B
    p2, m2 = apng.compose_state(an, 2, "post")
    assert pixel(p2, bx + bw // 2, by + bh // 2) == (0, 0, 0, 0)
    assert m2[(by + bh // 2) * W + (bx + bw // 2)] == 0

    # 帧 #3 PREVIOUS：播放态 C 为紫色；还原后 C 回到帧 #0 底图渐变。
    c3, _ = apng.compose_state(an, 3, "display")
    cx, cy, cw, ch = gen.SLOT_C
    assert pixel(c3, cx + 3, cy + 3) == gen.NORMAL_COLOR_C
    p3, _ = apng.compose_state(an, 3, "post")
    assert pixel(p3, cx + cw // 2, cy + ch // 2) == (26, 49, 89, 255)
    # B 槽位在 #2 已清空，PREVIOUS 快照（#3 渲染前）里仍是清空态。
    assert pixel(p3, bx + bw // 2, by + bh // 2) == (0, 0, 0, 0)
    # A 槽位 KEEP 始终保留橙色。
    assert pixel(p3, ax + aw // 2, ay + ah // 2) == gen.NORMAL_COLOR_A

    # 帧 #4 全幅 SOURCE 替换。
    c4, _ = apng.compose_state(an, 4, "display")
    assert pixel(c4, 5, 5) == gen.NORMAL_F4_COLOR


def test_preview_png_is_valid_and_sized() -> None:
    an = apng.analyze(read_sample("normal.apng"), "normal.apng")
    png = apng.render_view_png(an, 0, "display")
    assert png[:8] == apng.PNG_SIGNATURE
    img = Image.open(io.BytesIO(png))
    assert img.size == (gen.NORMAL_W, gen.NORMAL_H)
    assert img.format == "PNG"


# ---------------------------------------------------------------------------
# 关键叙事样片：坏帧标区域 -> 全幅补齐 -> PREVIOUS 还原后局部仍缺损
# ---------------------------------------------------------------------------

def test_damaged_restore_scenario() -> None:
    an = apng.analyze(read_sample("damaged_restore.apng"), "damaged_restore.apng")
    assert len(an.frames) == 3
    f1 = an.frames[1]
    assert f1.status == "damaged"
    assert f1.error_stage == "inflate"
    assert "解压" in (f1.error_message or "")

    report = apng.build_report(an)
    by, bx = gen.DAM_BAD_RECT[1], gen.DAM_BAD_RECT[0]
    bw, bh = gen.DAM_BAD_RECT[2], gen.DAM_BAD_RECT[3]
    expected_rect = {"x": bx, "y": by, "width": bw, "height": bh}

    r1 = report["frames"][1]
    assert r1["unknown_display"] == [expected_rect]
    assert r1["unknown_post"] == [expected_rect]

    # 帧 #2 播放态：全幅 SOURCE 补齐，未知区域消失。
    r2 = report["frames"][2]
    assert r2["status"] == "ok"
    assert r2["control"]["dispose"] == apng.DISPOSE_PREVIOUS
    assert r2["unknown_display"] == []
    # 应用 PREVIOUS 还原后：坏区重新成为未知。
    assert r2["unknown_post"] == [expected_rect]

    # 像素级核对。
    x, y = gen.DAM_F0_SAMPLE
    cd, md = apng.compose_state(an, 2, "display")
    off = (y * gen.DAM_W + x) * 4
    assert tuple(cd[off : off + 4]) == gen.DAM_F2_COLOR
    assert md[y * gen.DAM_W + x] == 0

    cp, mp = apng.compose_state(an, 2, "post")
    assert mp[y * gen.DAM_W + x] == 1
    # 整个坏矩形蒙版全覆盖。
    region_mask = mp[by * gen.DAM_W + bx : (by + bh) * gen.DAM_W + bx]
    # 逐行统计更稳妥：
    count = sum(
        mp[yy * gen.DAM_W + xx]
        for yy in range(by, by + bh)
        for xx in range(bx, bx + bw)
    )
    assert count == bw * bh

    # 渲染图：播放态该点为补齐帧颜色；还原态该点为红/琥珀斜纹占位。
    img_d = Image.open(io.BytesIO(apng.render_view_png(an, 2, "display"))).convert("RGBA")
    assert img_d.getpixel((x, y)) == gen.DAM_F2_COLOR
    img_p = Image.open(io.BytesIO(apng.render_view_png(an, 2, "post"))).convert("RGBA")
    hx, hy, hb, ha = img_p.getpixel((x, y))
    assert ha == 255
    # 采样点 (66,54) 落在琥珀条纹（((x+y)//7)&1 == 1）上，红/绿通道特征明显。
    assert hx > 200
    assert 150 < hy < 220
    assert hb < 90
    assert hx - hy > 40


def test_bad_signature_sample_file() -> None:
    with pytest.raises(apng.APNGError) as ei:
        apng.analyze(read_sample("bad_signature.apng"), "bad_signature.apng")
    assert ei.value.code == "bad_signature"


# ---------------------------------------------------------------------------
# CRC 坏块：帧级失败隔离，后续全幅帧恢复
# ---------------------------------------------------------------------------

def _solid_image(w: int, h: int, color) -> Image.Image:
    return Image.new("RGBA", (w, h), color)


def test_crc_failure_is_frame_local_and_later_frame_recovers() -> None:
    W, H = 120, 80
    data = bytearray(gen.SIG)
    data += gen.ihdr(W, H)
    data += gen.actl(3, 0)

    # 帧 #0：全幅蓝色好帧（IDAT 默认首帧）。
    f0 = _solid_image(W, H, (30, 80, 200, 255))
    data += gen.fctl(0, W, H, 0, 0, dispose=apng.DISPOSE_NONE)
    data += gen.idat(f0)

    # 帧 #1：局部 40×40，fdAT 的 CRC 被破坏。
    bad = _solid_image(40, 40, (220, 40, 40, 255))
    comp = zlib.compress(gen._raw_scanlines(bad), 9)
    bad_fdat = gen.chunk(b"fdAT", struct.pack(">I", 2) + comp)
    data += gen.fctl(1, 40, 40, 10, 10, dispose=apng.DISPOSE_NONE)
    # 翻转 fdAT 末尾 CRC 一个字节，制造块校验失败（分块长度仍完整）。
    data += bad_fdat[:-1] + bytes([bad_fdat[-1] ^ 0xFF])

    # 帧 #2：全幅绿色好帧 SOURCE，应把未知区域补齐。
    f2 = _solid_image(W, H, (20, 180, 90, 255))
    data += gen.fctl(3, W, H, 0, 0, dispose=apng.DISPOSE_NONE)
    data += gen.fdat(4, f2)
    data += gen.chunk(b"IEND", b"")

    an = apng.analyze(bytes(data), "crc-case.apng")
    assert len(an.frames) == 3  # 解析未中断
    f1 = an.frames[1]
    assert f1.status == "damaged"
    assert f1.error_stage == "crc"
    assert any(not c.crc_ok for c in f1.data_chunks)

    report = apng.build_report(an)
    assert report["frames"][1]["unknown_display"] == [{"x": 10, "y": 10, "width": 40, "height": 40}]
    assert report["frames"][2]["unknown_display"] == []

    canvas, mask = apng.compose_state(an, 2, "display")
    off = (30 * W + 30) * 4
    assert tuple(canvas[off : off + 4]) == (20, 180, 90, 255)
    assert mask[30 * W + 30] == 0


def test_mask_rects_merges_component() -> None:
    mask = bytearray(16 * 16)
    for y in range(2, 5):
        for x in range(3, 7):
            mask[y * 16 + x] = 1
    rects = apng.mask_rects(mask, 16, 16)
    assert rects == [apng.Rect(3, 2, 4, 3)]
