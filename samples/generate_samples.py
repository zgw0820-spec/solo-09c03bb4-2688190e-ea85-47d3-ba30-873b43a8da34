#!/usr/bin/env python3
"""生成 APNG 验片台附带的样片。

产出（与本脚本同目录）：
  normal.apng            正常样片：5 帧，8 位 RGBA / 非交错 / SOURCE，
                         覆盖 NONE、BACKGROUND、PREVIOUS 三种 dispose。
  damaged_restore.apng   关键叙事样片：
                           #0 全幅底图（完好）
                           #1 局部矩形像素块损坏（zlib 流截断，CRC 仍合法）
                              -> 该区域标记未知
                           #2 全幅 SOURCE 好帧 -> 播放态整幅恢复
                              但其 dispose=PREVIOUS，应用还原后画布回到
                              #1 之后的状态 -> 局部坏区仍为未知
  truncated.apng         文件级数据块截断：fdAT 声明 4096 字节但只写 16 字节。
  bad_signature.apng     签名错误负例。

仅依赖标准库 + Pillow（绘制）。生成后用 app.apng 引擎做一次自检。
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from app import apng  # noqa: E402

SIG = b"\x89PNG\r\n\x1a\n"
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_PATH_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = FONT_PATH if bold else FONT_PATH_REG
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + ctype
        + data
        + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
    )


def ihdr(w: int, h: int) -> bytes:
    return chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))


def actl(num_frames: int, num_plays: int = 0) -> bytes:
    return chunk(b"acTL", struct.pack(">II", num_frames, num_plays))


def fctl(
    seq: int,
    w: int,
    h: int,
    x: int,
    y: int,
    delay_num: int = 30,
    delay_den: int = 100,
    dispose: int = apng.DISPOSE_NONE,
    blend: int = apng.BLEND_SOURCE,
) -> bytes:
    data = struct.pack(
        ">IIIIIHHBB",
        seq,
        w,
        h,
        x,
        y,
        delay_num,
        delay_den,
        dispose,
        blend,
    )
    return chunk(b"fcTL", data)


def idat(img: Image.Image) -> bytes:
    return chunk(b"IDAT", zlib.compress(_raw_scanlines(img), 9))


def fdat(seq: int, img: Image.Image, *, truncate_stream: bool = False) -> bytes:
    comp = zlib.compress(_raw_scanlines(img), 9)
    if truncate_stream:
        # 保留完整 fdAT 分块与正确 CRC，但截断内部 zlib 流，
        # 使像素流水线在 inflate 阶段失败（帧级损坏，而非容器截断）。
        comp = comp[: max(12, len(comp) // 3)]
    return chunk(b"fdAT", struct.pack(">I", seq) + comp)


def _raw_scanlines(img: Image.Image) -> bytes:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.tobytes()
    stride = w * 4
    out = bytearray()
    for row in range(h):
        out.append(0)  # filter None
        out.extend(pixels[row * stride : (row + 1) * stride])
    return bytes(out)


def text_center(draw: ImageDraw.ImageDraw, box, text: str, size: int, fill=(255, 255, 255, 255)) -> None:
    x0, y0, x1, y1 = box
    f = font(size)
    try:
        bbox = draw.textbbox((0, 0), text, font=f)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = x0 + (x1 - x0 - tw) / 2 - bbox[0]
        ty = y0 + (y1 - y0 - th) / 2 - bbox[1]
    except Exception:
        tx, ty = x0 + 6, y0 + (y1 - y0 - size) / 2
    draw.text((tx, ty), text, font=f, fill=fill)


def fit_font(draw: ImageDraw.ImageDraw, text: str, max_width: int, start_size: int = 20,
             bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """从 start_size 向下缩，直到文字宽度不超过 max_width。"""
    size = start_size
    while size >= 9:
        f = font(size, bold=bold)
        try:
            bbox = draw.textbbox((0, 0), text, font=f)
            if bbox[2] - bbox[0] <= max_width:
                return f
        except Exception:
            return f
        size -= 1
    return font(9, bold=bold)


def text_center_fit(draw: ImageDraw.ImageDraw, box, text: str, start_size: int,
                    fill=(255, 255, 255, 255), pad: int = 10) -> None:
    x0, y0, x1, y1 = box
    f = fit_font(draw, text, max(20, x1 - x0 - pad), start_size)
    try:
        bbox = draw.textbbox((0, 0), text, font=f)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = x0 + (x1 - x0 - tw) / 2 - bbox[0]
        ty = y0 + (y1 - y0 - th) / 2 - bbox[1]
    except Exception:
        tx, ty = x0 + 6, y0 + (y1 - y0 - start_size) / 2
    draw.text((tx, ty), text, font=f, fill=fill)


def text_left_fit(draw: ImageDraw.ImageDraw, xy, text: str, max_width: int, start_size: int,
                  fill=(255, 255, 255, 255)) -> None:
    x, y = xy
    f = fit_font(draw, text, max_width, start_size)
    draw.text((x, y), text, font=f, fill=fill)


def vertical_gradient(w: int, h: int, top, bottom) -> Image.Image:
    img = Image.new("RGBA", (w, h))
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(4))
        for x in range(w):
            px[x, y] = color
    return img


# ---------------------------------------------------------------------------
# 正常样片
# ---------------------------------------------------------------------------

NORMAL_W, NORMAL_H = 360, 240
SLOT_A = (20, 64, 100, 72)    # x,y,w,h  f1 KEEP 橙色
SLOT_B = (130, 64, 100, 72)   # f2 BACKGROUND 绿色
SLOT_C = (240, 64, 100, 72)   # f3 PREVIOUS 紫色
NORMAL_COLOR_A = (245, 158, 11, 255)
NORMAL_COLOR_B = (34, 197, 94, 255)
NORMAL_COLOR_C = (168, 85, 247, 255)
NORMAL_F4_COLOR = (10, 16, 40, 255)


def build_normal() -> bytes:
    out = bytearray(SIG)
    out += ihdr(NORMAL_W, NORMAL_H)
    out += actl(5, 0)

    seq = 0
    # 帧 #0：默认图 / 首帧，全幅底图（IDAT，前置 fcTL）。
    base = vertical_gradient(NORMAL_W, NORMAL_H, (38, 70, 120, 255), (10, 20, 48, 255))
    d = ImageDraw.Draw(base)
    text_left_fit(d, (16, 12), "NORMAL  #0  DEFAULT FIRST FRAME", 286, 18,
                  fill=(235, 245, 255, 255))
    for (x, y, w, h), label in ((SLOT_A, "A"), (SLOT_B, "B"), (SLOT_C, "C")):
        d.rectangle([x, y, x + w - 1, y + h - 1], outline=(180, 200, 230, 255), width=2)
        d.text((x + 6, y + 4), label, font=font(14), fill=(200, 215, 240, 255))
    d.rectangle([20, 156, 340, 220], fill=(18, 32, 66, 255), outline=(90, 120, 180, 255), width=2)
    text_center_fit(d, (20, 156, 340, 220), "BASE CANVAS  (full frame, SOURCE)", 19,
                    (190, 215, 255, 255))
    d.ellipse([314, 12, 346, 44], fill=(250, 204, 21, 255))
    out += fctl(seq, NORMAL_W, NORMAL_H, 0, 0, delay_num=100, delay_den=100, dispose=apng.DISPOSE_NONE)
    seq += 1
    out += idat(base)

    # 帧 #1：局部 A，KEEP(NONE)。
    f1 = Image.new("RGBA", (SLOT_A[2], SLOT_A[3]), NORMAL_COLOR_A)
    d = ImageDraw.Draw(f1)
    d.rectangle([0, 0, SLOT_A[2] - 1, SLOT_A[3] - 1], outline=(120, 53, 15, 255), width=3)
    text_center_fit(d, (0, 0, SLOT_A[2], SLOT_A[3]), "F1 KEEP", 21, (40, 20, 0, 255))
    out += fctl(seq, SLOT_A[2], SLOT_A[3], SLOT_A[0], SLOT_A[1], dispose=apng.DISPOSE_NONE)
    seq += 1
    out += fdat(seq, f1)
    seq += 1

    # 帧 #2：局部 B，BACKGROUND（播放后清空 B 区域）。
    f2 = Image.new("RGBA", (SLOT_B[2], SLOT_B[3]), NORMAL_COLOR_B)
    d = ImageDraw.Draw(f2)
    d.rectangle([0, 0, SLOT_B[2] - 1, SLOT_B[3] - 1], outline=(6, 78, 59, 255), width=3)
    text_center_fit(d, (0, 0, SLOT_B[2], SLOT_B[3]), "F2 CLEAR", 21, (5, 46, 22, 255))
    out += fctl(seq, SLOT_B[2], SLOT_B[3], SLOT_B[0], SLOT_B[1], dispose=apng.DISPOSE_BACKGROUND)
    seq += 1
    out += fdat(seq, f2)
    seq += 1

    # 帧 #3：局部 C，PREVIOUS（播放后还原到 #2 处置后的画布快照）。
    f3 = Image.new("RGBA", (SLOT_C[2], SLOT_C[3]), NORMAL_COLOR_C)
    d = ImageDraw.Draw(f3)
    d.rectangle([0, 0, SLOT_C[2] - 1, SLOT_C[3] - 1], outline=(76, 29, 149, 255), width=3)
    text_center_fit(d, (0, 0, SLOT_C[2], SLOT_C[3]), "F3 PREV", 21, (250, 240, 255, 255))
    out += fctl(seq, SLOT_C[2], SLOT_C[3], SLOT_C[0], SLOT_C[1], dispose=apng.DISPOSE_PREVIOUS)
    seq += 1
    out += fdat(seq, f3)
    seq += 1

    # 帧 #4：全幅 SOURCE 终帧。
    f4 = Image.new("RGBA", (NORMAL_W, NORMAL_H), NORMAL_F4_COLOR)
    d = ImageDraw.Draw(f4)
    d.ellipse([130, 70, 230, 170], fill=(16, 185, 129, 255))
    d.line([158, 122, 176, 140, 206, 104], fill=(255, 255, 255, 255), width=10, joint="curve")
    text_center_fit(d, (0, 180, NORMAL_W, 222), "F4 FULL REPLACE  DONE", 22,
                    (226, 232, 240, 255))
    out += fctl(seq, NORMAL_W, NORMAL_H, 0, 0, delay_num=60, delay_den=100, dispose=apng.DISPOSE_NONE)
    seq += 1
    out += fdat(seq, f4)
    seq += 1

    out += chunk(b"IEND", b"")
    return bytes(out)


# ---------------------------------------------------------------------------
# 坏帧 + 全幅补齐 + 还原后局部缺损
# ---------------------------------------------------------------------------

DAM_W, DAM_H = 320, 200
DAM_BAD_RECT = (60, 48, 150, 104)  # x, y, w, h —— 帧 #1 覆盖区域
DAM_F0_SAMPLE = (66, 54)            # 位于坏区内、f0 背景处的稳定采样点
DAM_F2_COLOR = (13, 128, 128, 255)  # 帧 #2 全幅底色


def build_damaged_restore() -> bytes:
    out = bytearray(SIG)
    out += ihdr(DAM_W, DAM_H)
    out += actl(3, 0)

    seq = 0
    # 帧 #0：完好全幅底图。
    f0 = vertical_gradient(DAM_W, DAM_H, (173, 216, 255, 255), (214, 238, 255, 255))
    d = ImageDraw.Draw(f0)
    d.ellipse([270, 18, 306, 54], fill=(250, 204, 21, 255))
    d.rectangle([0, 150, DAM_W, DAM_H], fill=(76, 175, 80, 255))
    text_left_fit(d, (14, 10), "DAMAGED SAMPLE  #0 BASE", DAM_W - 120, 17,
                  fill=(20, 40, 80, 255))
    out += fctl(seq, DAM_W, DAM_H, 0, 0, delay_num=100, delay_den=100, dispose=apng.DISPOSE_NONE)
    seq += 1
    out += idat(f0)

    # 帧 #1：局部坏帧。fcTL/分块/CRC 全部合法，仅内部 zlib 像素流截断。
    bx, by, bw, bh = DAM_BAD_RECT
    f1 = Image.new("RGBA", (bw, bh), (220, 38, 38, 255))
    d = ImageDraw.Draw(f1)
    d.rectangle([0, 0, bw - 1, bh - 1], outline=(127, 29, 29, 255), width=4)
    d.polygon([(bw // 2, 14), (bw - 24, 78), (24, 78)], fill=(254, 226, 226, 255))
    text_center_fit(d, (0, 34, bw, 98), "F1 BAD PIXEL BLOCK", 18, (127, 29, 29, 255))
    out += fctl(
        seq, bw, bh, bx, by,
        delay_num=50, delay_den=100,
        dispose=apng.DISPOSE_NONE, blend=apng.BLEND_SOURCE,
    )
    seq += 1
    out += fdat(seq, f1, truncate_stream=True)
    seq += 1

    # 帧 #2：全幅好帧 SOURCE 补齐整幅；dispose=PREVIOUS，
    # 播放态完整，还原后回到帧 #1 后的画布（坏区仍未知）。
    f2 = Image.new("RGBA", (DAM_W, DAM_H), DAM_F2_COLOR)
    d = ImageDraw.Draw(f2)
    d.ellipse([236, 56, 300, 120], fill=(16, 185, 129, 255))
    d.line([252, 88, 266, 102, 288, 74], fill=(255, 255, 255, 255), width=8, joint="curve")
    text_center_fit(d, (0, 126, DAM_W, 176), "F2 FULL FRAME RECOVERED", 21,
                    (224, 242, 242, 255))
    d.text((14, 10), "PREVIOUS DISPOSE", font=font(15), fill=(190, 240, 235, 255))
    out += fctl(
        seq, DAM_W, DAM_H, 0, 0,
        delay_num=80, delay_den=100,
        dispose=apng.DISPOSE_PREVIOUS, blend=apng.BLEND_SOURCE,
    )
    seq += 1
    out += fdat(seq, f2)
    seq += 1

    out += chunk(b"IEND", b"")
    return bytes(out)


def build_truncated() -> bytes:
    """文件级截断：完整签名/IHDR/acTL/首帧，随后一个 fdAT 声明 4096 但只有 16 字节。"""
    normal = build_normal()
    # 直接构造确定性的截断文件，避免依赖 normal 的具体切分点。
    out = bytearray(SIG)
    out += ihdr(NORMAL_W, NORMAL_H)
    out += actl(2, 0)

    base = vertical_gradient(NORMAL_W, NORMAL_H, (30, 60, 110, 255), (8, 16, 40, 255))
    d = ImageDraw.Draw(base)
    d.text((16, 10), "TRUNCATED SAMPLE  #0", font=font(18), fill=(235, 245, 255, 255))
    out += fctl(0, NORMAL_W, NORMAL_H, 0, 0, dispose=apng.DISPOSE_NONE)
    out += idat(base)

    # 伪 fdAT 头：长度字段声明 4096，类型 fdAT，数据只给 16 字节且没有 CRC。
    out += struct.pack(">I", 4096) + b"fdAT" + b"\x00" * 16
    return bytes(out)


def build_bad_signature(normal_bytes: bytes) -> bytes:
    return b"NOTPNG!!" + normal_bytes[len(SIG):]


def main() -> int:
    HERE.mkdir(parents=True, exist_ok=True)
    normal = build_normal()
    damaged = build_damaged_restore()
    truncated = build_truncated()
    bad_sig = build_bad_signature(normal)

    files = {
        "normal.apng": normal,
        "damaged_restore.apng": damaged,
        "truncated.apng": truncated,
        "bad_signature.apng": bad_sig,
    }
    for name, data in files.items():
        path = HERE / name
        path.write_bytes(data)
        print(f"wrote {name:28s} {len(data):8d} bytes")

    # 自检：用引擎跑一遍，确认预期行为。
    print("\n-- engine self-check --")
    for name in ("normal.apng", "damaged_restore.apng"):
        an = apng.analyze((HERE / name).read_bytes(), filename=name)
        rep = apng.build_report(an)
        print(
            f"{name}: frames={rep['summary']['total_frames']} "
            f"ok={rep['summary']['ok_frames']} damaged={rep['summary']['damaged_frames']} "
            f"unknown_disp={rep['summary']['frames_with_unknown_display']} "
            f"unknown_post={rep['summary']['frames_with_unknown_post']}"
        )
        for fr in rep["frames"]:
            if fr["status"] != "ok":
                print(f"  frame #{fr['index']} damaged: {fr['error']['stage']}: {fr['error']['message']}")
            print(
                f"  frame #{fr['index']}: disp_rects={fr['unknown_display']} "
                f"post_rects={fr['unknown_post']} dispose={fr['control']['dispose']}"
            )
    for name in ("truncated.apng", "bad_signature.apng"):
        try:
            apng.analyze((HERE / name).read_bytes(), filename=name)
            print(f"{name}: UNEXPECTEDLY ACCEPTED")
        except apng.APNGError as exc:
            print(f"{name}: rejected code={exc.code} :: {exc.message[:110]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
