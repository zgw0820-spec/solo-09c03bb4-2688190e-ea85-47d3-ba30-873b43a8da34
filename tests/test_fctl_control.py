"""fcTL 控制块新语义测试：

* fcTL 长度正常但 CRC 不符 -> 该帧播放态/还原态整幅画布未知；
  后续全幅 SOURCE+PREVIOUS 好帧播放补齐、还原后整幅未知复现。
* CRC/区域/像素流均正常、仅处置码非法 -> 播放图与原始帧可看；
  还原后按保留/清空/还原三假设的 RGBA 交集决定像素或未知。
* 逐帧报告的矩形/像素计数必须与 compose_state 重放完全吻合。
* 跳查图像缓存为有界 LRU，内存上限与帧数无关。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import generate_samples as gen
from app import apng
from app.main import IMAGE_CACHE_MAX_BYTES, IMAGE_CACHE_MAX_ENTRIES, BoundedImageCache, app

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"

client = TestClient(app)


def read_sample(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


# ---------------------------------------------------------------------------
# 坏样片一：fcTL CRC 不符 -> 两视图整幅未知
# ---------------------------------------------------------------------------

def test_bad_fctl_crc_sample_full_canvas_unknown_both_views() -> None:
    an = apng.analyze(read_sample("bad_fctl_crc.apng"), "bad_fctl_crc.apng")
    W, H = gen.FCC_W, gen.FCC_H
    assert len(an.frames) == 3

    f1 = an.frames[1]
    assert f1.status == "damaged"
    # 帧错误阶段沿用既有 CRC 词汇（crc），更细的控制块区分放在 control_issue。
    assert f1.error_stage == "crc"
    assert f1.control is not None
    assert f1.control.crc_ok is False
    assert f1.control.crc_stored != f1.control.crc_calc
    assert f1.control_issue is not None
    assert f1.control_issue["code"] == apng.CONTROL_FCTL_CRC
    # fcTL 本身长度确实正常（26 字节）。
    assert f1.control_issue["chunk_length"] == 26

    full_rect = {"x": 0, "y": 0, "width": W, "height": H}
    report = apng.build_report(an)
    r1 = report["frames"][1]
    assert r1["unknown_display"] == [full_rect]
    assert r1["unknown_post"] == [full_rect]
    assert r1["unknown_pixels_display"] == W * H
    assert r1["unknown_pixels_post"] == W * H
    assert report["summary"]["fctl_crc_frames"] == 1

    # 直接重放：两种视图的蒙版都是整幅全覆盖。
    _, md = apng.compose_state(an, 1, "display")
    _, mp = apng.compose_state(an, 1, "post")
    assert sum(md) == W * H
    assert sum(mp) == W * H

    # 两视图渲染图都是合法整幅 PNG。
    for mode in ("display", "post"):
        png = apng.render_view_png(an, 1, mode)
        assert png[:8] == apng.PNG_SIGNATURE
        img = Image.open(io.BytesIO(png))
        assert img.size == (W, H)

    # 帧 #2：全幅 SOURCE 好帧 + PREVIOUS。
    r2 = report["frames"][2]
    assert r2["status"] == "ok"
    assert r2["control"]["dispose"] == apng.DISPOSE_PREVIOUS
    assert r2["unknown_display"] == []
    assert r2["unknown_post"] == [full_rect]

    # 播放态：整幅被补齐色覆盖，包括原坏矩形之外的点。
    c2d, m2d = apng.compose_state(an, 2, "display")
    x, y = 10, 10  # 位于 #1 坏 fcTL 区域 (70,46,170x108) 之外
    off = (y * W + x) * 4
    assert tuple(c2d[off : off + 4]) == gen.FCC_F2_COLOR
    assert m2d[y * W + x] == 0

    # 还原态：PREVIOUS 恢复 #2 播放前（即 #1 步进后）的整幅未知蒙版。
    c2p, m2p = apng.compose_state(an, 2, "post")
    assert sum(m2p) == W * H
    assert m2p[y * W + x] == 1
    img_p = Image.open(io.BytesIO(apng.render_view_png(an, 2, "post"))).convert("RGBA")
    px = img_p.getpixel((x, y))
    assert px[0] > 200 and px[2] < 120  # 红/琥珀斜纹


def test_bad_fctl_crc_api_flow_and_raw_conflict() -> None:
    r = client.post("/api/inspect/sample/bad_fctl_crc.apng")
    assert r.status_code == 200, r.text
    aid = r.json()["analysis_id"]
    report = r.json()["report"]
    assert report["summary"]["control_issue_frames"] == 1
    assert report["frames"][1]["control"]["crc_ok"] is False

    for mode in ("display", "post"):
        img = client.get(f"/api/analysis/{aid}/frames/1/image?mode={mode}")
        assert img.status_code == 200
        assert img.headers["content-type"] == "image/png"
        assert img.content[:8] == apng.PNG_SIGNATURE

    # fcTL 不可信时原始像素端点按 409 拒绝并说明控制块原因。
    raw = client.get(f"/api/analysis/{aid}/frames/1/raw")
    assert raw.status_code == 409
    assert "CRC" in str(raw.json())

    # #2 两种视图都可取。
    assert client.get(f"/api/analysis/{aid}/frames/2/image?mode=display").status_code == 200
    assert client.get(f"/api/analysis/{aid}/frames/2/image?mode=post").status_code == 200


# ---------------------------------------------------------------------------
# 坏样片二：仅处置码非法 -> 播放/原始可看，post 三处置交集
# ---------------------------------------------------------------------------

def test_bad_dispose_sample_intersection_post() -> None:
    an = apng.analyze(read_sample("bad_dispose.apng"), "bad_dispose.apng")
    W, H = gen.BD_W, gen.BD_H
    assert len(an.frames) == 4

    f1 = an.frames[1]
    assert f1.status == "ok"  # 像素流水线完全正常
    assert f1.pixels is not None
    assert len(f1.pixels) == gen.BD_HOLE[2] * gen.BD_HOLE[3] * 4
    assert f1.control is not None
    assert f1.control.crc_ok is True
    assert f1.control.dispose == gen.BD_BAD_DISPOSE == 9
    assert f1.control.dispose_valid is False
    assert f1.control_issue is not None
    assert f1.control_issue["code"] == apng.CONTROL_ILLEGAL_DISPOSE
    assert f1.control_issue["value"] == 9

    report = apng.build_report(an)
    r1 = report["frames"][1]
    assert r1["status"] == "ok"
    assert r1["error"] is None
    assert r1["control_issue"]["code"] == "illegal_dispose"
    assert report["summary"]["illegal_dispose_frames"] == 1
    # 播放态没有任何未知；还原态整帧区域成为一个连通未知分量（包围透明交集窗）。
    assert r1["unknown_display"] == []
    assert r1["unknown_pixels_display"] == 0
    assert r1["unknown_post"] == [{"x": gen.BD_HOLE[0], "y": gen.BD_HOLE[1],
                                   "width": gen.BD_HOLE[2], "height": gen.BD_HOLE[3]}]
    # 区域 150*110=16500；白色描边围住的内部透明交集为 40*24=960 像素。
    assert r1["unknown_pixels_post"] == gen.BD_HOLE[2] * gen.BD_HOLE[3] - 40 * 24

    rx, ry, _, _ = gen.BD_HOLE
    ax, ay, aw, ah = gen.BD_AGREE
    agree_x = rx + ax + aw // 2
    agree_y = ry + ay + ah // 2
    agree_off = (agree_y * W + agree_x) * 4

    cd, md = apng.compose_state(an, 1, "display")
    # 播放态：交集窗本身就是帧内透明像素 -> 透明，蒙版已知。
    assert tuple(cd[agree_off : agree_off + 4]) == (0, 0, 0, 0)
    assert md[agree_y * W + agree_x] == 0

    cp, mp = apng.compose_state(an, 1, "post")
    # 还原后：保留=帧透明(0,0,0,0)、清空=(0,0,0,0)、还原=底图透明窗(0,0,0,0)
    # -> 三者 RGBA 一致，照常显示为透明且不标未知。
    assert tuple(cp[agree_off : agree_off + 4]) == (0, 0, 0, 0)
    assert mp[agree_y * W + agree_x] == 0

    # 帧内不透明洋红像素：三种处置结果不一致 -> 还原后标未知。
    ox, oy = rx + 6, ry + 6
    o_off = (oy * W + ox) * 4
    assert tuple(cd[o_off : o_off + 4]) == gen.BD_MAGENTA
    assert mp[oy * W + ox] == 1

    # 区域外沿用原画布：(10,10) 是 #0 不透明深蓝底，不在帧区域内。
    out_x, out_y = 10, 10
    out_off = (out_y * W + out_x) * 4
    assert tuple(cp[out_off : out_off + 4]) == gen.BD_BASE
    assert mp[out_y * W + out_x] == 0

    # 渲染 PNG 与上述像素结论一致。
    img_post = Image.open(io.BytesIO(apng.render_view_png(an, 1, "post"))).convert("RGBA")
    assert img_post.getpixel((agree_x, agree_y)) == (0, 0, 0, 0)
    hatch = img_post.getpixel((ox, oy))
    assert hatch[0] > 200 and hatch[1] < 170 and hatch[2] < 120
    img_disp = Image.open(io.BytesIO(apng.render_view_png(an, 1, "display"))).convert("RGBA")
    assert img_disp.getpixel((ox, oy)) == gen.BD_MAGENTA

    # 原始帧 PNG 仍是完整 150×110 区域，可正常解码。
    raw_png = apng.build_frame_png(f1.pixels, f1.control.width, f1.control.height)
    raw_img = Image.open(io.BytesIO(raw_png))
    assert raw_img.size == (gen.BD_HOLE[2], gen.BD_HOLE[3])
    assert raw_img.format == "PNG"


def test_bad_dispose_followups_clear_and_previous() -> None:
    an = apng.analyze(read_sample("bad_dispose.apng"), "bad_dispose.apng")
    W, H = gen.BD_W, gen.BD_H
    report = apng.build_report(an)

    # 帧 #2 BACKGROUND：播放态绿槽，还原后清空为透明已知。
    bx, by, bw, bh = gen.BD_SLOT_B
    gx, gy = bx + 6, by + 6
    c2d, m2d = apng.compose_state(an, 2, "display")
    assert tuple(c2d[(gy * W + gx) * 4 : (gy * W + gx) * 4 + 4]) == gen.BD_GREEN
    cx, cy = bx + bw // 2, by + bh // 2
    c2p, m2p = apng.compose_state(an, 2, "post")
    assert tuple(c2p[(cy * W + cx) * 4 : (cy * W + cx) * 4 + 4]) == (0, 0, 0, 0)
    assert m2p[cy * W + cx] == 0
    assert report["frames"][2]["unknown_post"] == []

    # 帧 #3 PREVIOUS：播放态紫槽；还原后回到 #3 播放前的 #0 底图深蓝。
    qx, qy, qw, qh = gen.BD_SLOT_C
    px, py = qx + 10, qy + qh - 10  # 避开文字与边框
    c3d, _ = apng.compose_state(an, 3, "display")
    assert tuple(c3d[(py * W + px) * 4 : (py * W + px) * 4 + 4]) == gen.BD_PURPLE
    c3p, m3p = apng.compose_state(an, 3, "post")
    assert tuple(c3p[(py * W + px) * 4 : (py * W + px) * 4 + 4]) == gen.BD_BASE
    assert m3p[py * W + px] == 0
    assert report["frames"][3]["unknown_post"] == []


def test_bad_dispose_api_raw_and_images() -> None:
    r = client.post("/api/inspect/sample/bad_dispose.apng")
    assert r.status_code == 200, r.text
    aid = r.json()["analysis_id"]

    raw = client.get(f"/api/analysis/{aid}/frames/1/raw")
    assert raw.status_code == 200
    assert raw.headers["content-type"] == "image/png"
    img = Image.open(io.BytesIO(raw.content))
    assert img.size == (gen.BD_HOLE[2], gen.BD_HOLE[3])

    for mode in ("display", "post"):
        resp = client.get(f"/api/analysis/{aid}/frames/1/image?mode={mode}")
        assert resp.status_code == 200
        assert resp.content[:8] == apng.PNG_SIGNATURE


# ---------------------------------------------------------------------------
# 逐帧报告必须与任意重放结果一致（两种视图）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "name",
    ["normal.apng", "damaged_restore.apng", "bad_fctl_crc.apng", "bad_dispose.apng"],
)
def test_report_rects_and_counts_match_replay(name: str) -> None:
    an = apng.analyze(read_sample(name), name)
    W, H = an.width, an.height
    report = apng.build_report(an)
    assert len(report["frames"]) == an.frame_count
    for f in report["frames"]:
        i = f["index"]
        _, md = apng.compose_state(an, i, "display")
        _, mp = apng.compose_state(an, i, "post")
        assert [r.as_dict() for r in apng.mask_rects(md, W, H)] == f["unknown_display"], name
        assert [r.as_dict() for r in apng.mask_rects(mp, W, H)] == f["unknown_post"], name
        assert sum(md) == f["unknown_pixels_display"], name
        assert sum(mp) == f["unknown_pixels_post"], name


def test_samples_list_includes_two_control_bad_samples_and_control() -> None:
    r = client.get("/api/samples")
    assert r.status_code == 200
    ids = {s["id"] for s in r.json()["samples"]}
    assert {
        "normal.apng",
        "bad_fctl_crc.apng",
        "bad_dispose.apng",
        "damaged_restore.apng",
        "truncated.apng",
        "bad_signature.apng",
    } <= ids
    kinds = {s["id"]: s["kind"] for s in r.json()["samples"]}
    assert kinds["bad_fctl_crc.apng"] == "control"
    assert kinds["bad_dispose.apng"] == "control"
    assert kinds["normal.apng"] == "normal"


# ---------------------------------------------------------------------------
# 跳查缓存有界：内存上限与帧数无关
# ---------------------------------------------------------------------------

def test_bounded_image_cache_lru_entry_and_byte_limits() -> None:
    cache = BoundedImageCache(max_entries=3, max_bytes=10_000)
    for i in range(5):
        cache.put((i, "display"), b"x" * 100)
    assert len(cache) == 3  # 条目上限
    assert cache.get((0, "display")) is None  # 最旧被淘汰
    assert cache.get((4, "display")) == b"x" * 100
    # 字节预算：单条 400B、预算 1000B，插入第三条后必须淘汰到 <= 预算。
    cache2 = BoundedImageCache(max_entries=100, max_bytes=1000)
    cache2.put(("a", "display"), b"a" * 400)
    cache2.put(("b", "display"), b"b" * 400)
    cache2.put(("c", "display"), b"c" * 400)
    assert cache2.byte_size() <= 1000
    assert cache2.get(("a", "display")) is None
    assert cache2.get(("c", "display")) == b"c" * 400


def _build_many_frames_apng(frame_count: int, w: int = 96, h: int = 64) -> bytes:
    """同样尺寸、帧号很多的 SOURCE 全幅样片（每帧不同纯色）。"""
    data = bytearray(gen.SIG)
    data += gen.ihdr(w, h)
    data += gen.actl(frame_count, 0)
    seq = 0
    for i in range(frame_count):
        color = ((i * 37) & 255, (i * 91) & 255, (i * 173) & 255, 255)
        img = Image.new("RGBA", (w, h), color)
        if i == 0:
            data += gen.fctl(seq, w, h, 0, 0, dispose=apng.DISPOSE_NONE)
            seq += 1
            data += gen.idat(img)
        else:
            data += gen.fctl(seq, w, h, 0, 0, dispose=apng.DISPOSE_NONE)
            seq += 1
            data += gen.fdat(seq, img)
            seq += 1
    data += gen.chunk(b"IEND", b"")
    return bytes(data)


def test_image_cache_memory_bound_independent_of_frame_count() -> None:
    frame_count = 48
    payload = _build_many_frames_apng(frame_count)
    r = client.post(
        "/api/inspect",
        files={"file": ("many_frames.apng", payload, "image/apng")},
    )
    assert r.status_code == 200, r.text
    aid = r.json()["analysis_id"]
    assert r.json()["report"]["summary"]["total_frames"] == frame_count

    # 动效师反复跳看任意原帧、两种视图各取一次：96 个不同缓存键。
    for i in range(frame_count):
        for mode in ("display", "post"):
            resp = client.get(f"/api/analysis/{aid}/frames/{i}/image?mode={mode}")
            assert resp.status_code == 200
    # 再反复跳几轮（命中 LRU/重渲染路径）。
    for i in list(range(0, frame_count, 7)) + list(range(frame_count - 1, -1, -5)):
        for mode in ("display", "post"):
            assert client.get(f"/api/analysis/{aid}/frames/{i}/image?mode={mode}").status_code == 200

    from app.main import SESSIONS

    session = SESSIONS[aid]
    assert len(session.image_cache) <= IMAGE_CACHE_MAX_ENTRIES
    assert session.image_cache.byte_size() <= IMAGE_CACHE_MAX_BYTES
    # 缓存里至多保留最近访问的若干键，而不是 2*frame_count 张合成图。
    assert len(session.image_cache) < 2 * frame_count
