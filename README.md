# APNG 验片台（APNG Inspector）

给动效师用的受损 APNG 样片核查页：上传后按**原帧号**反复跳看整幅合成 PNG 与缺损原因，
无需先把整片导出成序列或视频。帧级像素块损坏只把该帧 `fcTL` 覆盖的区域标为「未知」
（红/琥珀斜纹），后续帧用 SOURCE 补齐后整幅预览恢复；每帧严格按 APNG 的
`NONE / BACKGROUND / PREVIOUS` dispose 规则保留、清空帧区域或还原画布，未知蒙版同步更新。

本版重点修复 **SOURCE 样片帧控制块（fcTL）处理**：

- **fcTL 块长度正常（26 字节）但 CRC 不符**：控制块里的几何/处置码全部不可信，
  该帧**播放态与「还原后画布」都把整幅画布标为未知**（不再只标解析出的矩形，
  也不会把后续帧的未知像素误显示成透明或上一帧颜色）；其后全幅好帧按原规则覆盖，
  `PREVIOUS` 帧可把整幅未知态还原回来。
- **CRC、帧区域、像素流均正常、仅处置码非法**（如 `dispose=9`）：该帧**播放合成图与
  本帧原始 PNG 照常可看**，网页以琥珀色「fcTL 控制块」卡片指出问题；「还原后画布」
  对帧区域逐像素求**保留 / 清空 / 还原三种合法处置的 RGBA 交集**——三者完全一致的
  像素照常显示（实际只有三重透明黑 `(0,0,0,0)` 能同时满足），其余标未知；区域外沿用原画布。
- 跳查用合成 PNG 走**有界 LRU 缓存**（默认 8 张 / 48 MiB，双上限），同样尺寸的样片
  无论多少帧，额外留存的合成画面与未知状态内存都有与帧数无关的上限；逐帧报告由
  单次前向推演产出，图像端点与报告共用同一套回放步进，两种视图与报告逐项吻合。

后端 FastAPI + 自研 APNG 校验/合成流水线（分块 → CRC → zlib → PNG 扫描线反滤波），
Pillow 负责预览/原始帧 PNG 编码与样片绘制；前端为零依赖原生 HTML/CSS/JS。

支持范围：**非交错、8 位、RGBA（color type 6）、SOURCE 合成**的 APNG；默认图作为首帧
（首个 `fcTL` 位于 `IDAT` 之前）。其他位深/颜色类型/交错会给出明确的不支持错误。

---

## 一、快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 服务监听 `8000` 端口（compose 映射 `8000:8000`），内置健康检查 `GET /healthz`。
- `./samples` 以只读卷挂载到容器 `/app/samples`，镜像内也 COPY 了一份。
- 打开页面后，顶部「内置样片」可一键加载六份样片（两类 fcTL 坏样片 + 像素坏帧叙事 +
  完好对照 + 两类致命负例）；也可以直接上传自己的 `.apng`（支持拖拽到页面）。
- 容器无状态：签名错误/截断等致命错误只拒绝当次请求（HTTP 400），随后加载下一份样片
  不受影响。

本地不用 Docker 运行（Python 3.11+）：

```bash
pip install -r requirements.txt
python samples/generate_samples.py   # 样片已随仓提供，仅在想重新生成时执行
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

开发/测试依赖：`pip install -r requirements-dev.txt`，然后 `python -m pytest tests/ -q`。

---

## 二、随附样片（`samples/`）

| 文件 | 类型 | 内容与预期 |
| --- | --- | --- |
| `normal.apng` | 完好对照 | 360×240，5 帧，全部 CRC/解压/滤波通过。`#0` 默认全幅底图；`#1` 局部橙块 `KEEP(NONE)`；`#2` 局部绿块 `BACKGROUND`（播放后 B 区清空为透明）；`#3` 局部紫块 `PREVIOUS`（还原后 C 区回到底图、B 区仍清空、A 区橙色保留）；`#4` 全幅 SOURCE 终帧。 |
| `bad_fctl_crc.apng` | **fcTL 坏样片①（CRC）** | 320×200，3 帧。`#0` 完好全幅底图；`#1` 局部矩形 `(70,46,170×108)` 的像素流与 fdAT CRC 全正常，但 **fcTL 长度仍为 26 字节、存储 CRC 被翻转一个字节**（实算 `0x6CE96D92` ≠ 存储 `0x6CE96D6D`）→ `#1` 播放态/还原态未知矩形均为**整幅 `(0,0,320×200)`、64000 像素全覆盖**，raw 端点 409；`#2` 全幅 SOURCE 好帧且 `dispose=PREVIOUS`：播放态 `(10,10)` 为补齐色 `(13,128,128,255)`、无未知，切还原后整幅重新以斜纹标未知。 |
| `bad_dispose.apng` | **fcTL 坏样片②（非法处置码）** | 360×240，4 帧。`#0` 全幅深蓝底图，在 `(40,64,150×110)` 留一块全透明窗；`#1` 帧区域与该窗重合，帧内为洋红不透明面板 + 一个 `(24,30,44×28)` 相对位置的透明子矩形，**fcTL 的 `dispose=9` 非法但 CRC/区域/像素流全部正常** → `#1` 状态仍为 `ok`、播放图洋红面板正常、`/raw` 返回 150×110 PNG；还原后仅内部 40×24=960 个三处置一致的透明像素照常（`(86,108)` 为 `(0,0,0,0)`、蒙版已知），其余 15540 像素标未知，外接矩形 `(40,64,150×110)`；区域外 `(10,10)` 保持底图 `(24,44,86,255)`。`#2` 绿槽 `BACKGROUND` 播放绿、还原清空；`#3` 紫槽 `PREVIOUS` 播放紫、还原回 `#0` 底图（且 `#2` 清空的 B 槽在 `#3` 还原态仍为透明）。 |
| `damaged_restore.apng` | 像素坏帧叙事 | 320×200，3 帧。`#0` 完好全幅底图；`#1` 局部矩形 `(60,48,150×104)` 的 **zlib 像素流被截断**（分块长度与 CRC 仍合法）→ 校验失败，仅该矩形标未知；`#2` 是**全幅 SOURCE 好帧且 dispose=PREVIOUS**：播放态整幅完整（坏区被补齐），切到「还原后画布」会还原到 `#1` 之后的快照，**局部坏区重新以斜纹显示为未知**。 |
| `truncated.apng` | 致命负例 | 签名/IHDR/acTL/首帧完整，随后一个 `fdAT` 声明长度 4096 但实际只写 16 字节、无 CRC → 接口返回 400 `truncated_chunk`，消息含块类型、声明长度、文件总长与缺失字节数。 |
| `bad_signature.apng` | 致命负例 | 前 8 字节被替换为 `NOTPNG!!` → 接口返回 400 `bad_signature`，并打印实际文件头十六进制。 |

样片由 `samples/generate_samples.py` 用标准库 + Pillow 确定性生成，生成后会调用
`app.apng` 引擎自检；删除或修改样片后可重新运行该脚本重建（既有四份样片重新生成后
与基线逐字节一致；两份新样片的几何/颜色常量同时被 `tests/test_fctl_control.py` 断言）。

### 建议的人工核查动线（对应验收叙事）

1. 打开「fcTL CRC 不符·整幅未知」样片 `bad_fctl_crc.apng`：帧列表 `#1` 为红色
   「fcTL CRC坏」徽标、琥珀红点；选中 `#1`，默认「播放态整幅」即**整幅红/琥珀斜纹**，
   右侧诊断卡标题为「fcTL 帧控制块 CRC 不符 `fctl_crc`」，列出 26 字节长度与
   存储/实算 CRC（`0x6CE96D6D` vs `0x6CE96D92`），未知清单为 `320×200 @ (0,0)`、
   64000 像素；切「还原后画布」仍是整幅未知。
2. 在 `bad_fctl_crc` 跳到 `#2`：播放态是全幅青色对勾好帧（`(10,10)` 为
   `(13,128,128,255)`）、无未知框；切「还原后画布」，因 `#2` 是 PREVIOUS，
   整幅斜纹复现（`(10,10)` 呈红条纹 `(227,87,75,255)`）。
3. 打开「非法处置码」样片 `bad_dispose.apng`：`#1` 是琥珀色「处置码非法」徽标
   （状态仍为正常帧）。选中 `#1` 的播放态：洋红面板与透明交集窗正常显示，
   点「本帧原始像素 PNG」可打开 150×110 原始帧（HTTP 200）；诊断卡是琥珀色
   「fcTL 处置码非法 `illegal_dispose` dispose=9」并列出三种处置交集规则。
4. 在 `bad_dispose #1` 切「还原后画布」：洋红区域全部斜纹，唯独中央 40×24
   透明交集窗透出页面深色棋盘底（PNG 中为 `(0,0,0,0)`，`(86,108)` 蒙版已知）；
   右侧未知清单给出 `150×110 @ (40,64)` 外接矩形与精确 `15540` 个未知像素。
   再跳 `#2`（BACKGROUND）核对绿槽清空、`#3`（PREVIOUS）核对紫槽还原与 B 槽
   保持清空；可用 `←/→`、Home/End、帧号输入反复跳任意原帧。
5. 打开「坏帧·全幅补齐·还原缺损」样片，帧列表中 `#1` 带红色「缺损」徽标：
   选中 `#1`，主图 `(60,48,150×104)` 为斜纹，诊断给出 `inflate` 原因；跳 `#2`
   播放态完整、切还原后局部坏区复现（旧像素坏帧叙事不回归）。
6. 点击「截断样片」或「坏签名负例」：页面顶部红色横幅显示错误码与原因；
   再点「正常样片」，5 帧报告正常加载、徽标全「正常」，验证失败不污染后续检查，
   并在 `#2/#3` 切换两种画布模式核对清空与还原。

键盘：`←/→` 翻帧，`Home/End` 首/末帧；帧号输入框支持回车跳转。也支持把文件拖进页面。

---

## 三、页面与 API

### 页面

- `GET /`：验片页（`static/index.html` + `app.js` + `styles.css`，无外部 CDN 依赖）。
- 顶部：上传按钮、拖拽上传、内置样片 chips、服务健康状态。
- 左栏：原帧号跳转（0 起，含默认首帧；同时展示 APNG `fcTL.sequence`）、帧列表
  （状态点/区域/dispose/延迟）、文件信息（尺寸、帧数、循环、SHA-256、警告）。
- 中栏：`播放态整幅`（合成到当前帧、应用当前帧 dispose 之前）与
  `还原后画布`（应用当前帧 dispose 之后）两种模式；未知区域虚线框、本帧 `fcTL`
  区域蓝框的 SVG 叠加；当前帧元信息标签；缺损诊断卡；本帧原始区域 PNG 链接。
- 右栏：当前视图未知矩形清单（坐标/像素数）、问题帧清单（点击跳帧）、叙事操作提示。

### API

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查。 |
| `GET /api/samples` | 列出 `samples/` 下的 `*.apng` 及元信息。 |
| `GET /api/samples/{id}/download` | 下载内置样片（路径限定在 samples 目录）。 |
| `POST /api/inspect` | `multipart/form-data` 字段 `file` 上传；成功返回 `{analysis_id, report}`。 |
| `POST /api/inspect/sample/{id}` | 直接检查内置样片；致命错误返回 400。 |
| `GET /api/analysis/{aid}` | 取回报告。 |
| `GET /api/analysis/{aid}/frames/{i}/image?mode=display\|post` | 当前帧整幅合成预览 PNG（未知区已烤入斜纹），结果按会话缓存。 |
| `GET /api/analysis/{aid}/frames/{i}/raw` | 该帧自身 `fcTL` 区域的原始 RGBA PNG；坏帧返回 409 与原因。 |

错误体统一为 `{"error": {"code": ..., "message": ..., ...细节}}`（帧原始像素 409 除外，
沿用 FastAPI `detail`）。致命错误码：`bad_signature`、`truncated_chunk_header`、
`truncated_chunk`、`missing_ihdr`、`bad_ihdr`、`ihdr_crc`、`unsupported_format`、
`bad_fctl`、`empty_file`、`image_too_large` 等；帧 `error.stage` 沿用既有词汇
（fcTL CRC 与数据块 CRC 均为 `crc`，另有 `inflate / scanline_length / bad_filter /
bad_region / out_of_canvas / no_data / bad_fdat`）；更细的 fcTL 控制块问题由
`control_issue.code` 区分：`fctl_crc`（fcTL 长度正常但 CRC 不符）、
`illegal_dispose`（仅处置码非法）、`bad_region / out_of_canvas`。

报告中每帧包含：`index/ordinal`、`control`（几何、延迟毫秒、dispose/blend 标签、
`dispose_valid`、`crc_ok` 与存储/实算 CRC）、`region`、`status`（`ok|damaged`；
仅处置码非法时像素仍为 `ok`）、`error{stage,message}`、`control_issue{code,message,...}`
（fcTL 控制块问题，前端据此出独立的红/琥珀诊断卡、帧徽标与问题清单条目）、
`data_chunks`（偏移/长度/CRC）、`unknown_display`、`unknown_post`（4-连通分量
外接矩形列表）、`unknown_pixels_display/post`（蒙版精确像素数）；汇总含
`damaged_frames / control_issue_frames / fctl_crc_frames / illegal_dispose_frames`
与各视图含未知的帧数。

会话保存在进程内存（最多 16 个，LRU 淘汰），重启即清空；上传大小上限 32 MiB，
画布上限 4096×4096、帧数上限 500。**帧图像缓存为每会话有界 LRU**：默认最多
`APNG_IMAGE_CACHE_ENTRIES=8` 张、总字节 `APNG_IMAGE_CACHE_BYTES=48 MiB`（均可经
环境变量调整），条目数与字节数双上限、LRU 淘汰；重放画布/蒙版是请求内临时缓冲，
用完即释放。因此同尺寸样片反复跳查时，额外留存的合成画面与未知状态内存有与
帧数无关的上限（`tests/test_fctl_control.py::test_image_cache_memory_bound_independent_of_frame_count`
以 48 帧 × 两视图共 96+ 次请求验证缓存条目不超过 8）。

---

## 四、实现要点

1. **严格分块解析**（`app/apng.py:parse_container`）：校验 8 字节 PNG 签名；逐块读取
   长度/类型/CRC；块头不足或 `声明长度 + 块尾 > 文件长度` 立即抛 `APNGError`
   （带偏移、声明长度、缺失字节数）。IHDR 校验目标 profile，`acTL` 帧数与实际
   `fcTL` 数不一致只告警。
2. **帧组装与像素校验**：`fcTL` 建立帧（长度必须 26，否则按容器级 `bad_fctl` 拒绝）；
   `IDAT` 归入默认首帧（无 `fcTL` 时建隐式整幅帧，兼容普通 PNG）；`fdAT` 剥去 4 字节
   序列号后拼接。每帧依次做 **fcTL CRC 校验 → 帧区域合法性 → 数据块 CRC → zlib 解压
   （含 `eof` 完整性）→ 扫描线长度校验 → 0–4 滤波器反滤波（Sub/Up/Average/Paeth，
   bpp=4）**。fcTL CRC 不符时帧 `error.stage="crc"` 且 `control_issue.code="fctl_crc"`
   （控制块不可信，合成器整幅置未知）；
   像素环节失败只把该帧标记为 `damaged` 并记录阶段与中文原因，解析继续后续帧；
   全部通过后若 `dispose` 不在 0/1/2，只登记 `control_issue=illegal_dispose`，
   帧状态保持 `ok`（播放图与 raw 仍可用）。
3. **合成与未知状态机**（`app/apng.py:_Replay`）：维护画布 RGBA 与等大布尔蒙版，
   一次前向步进同时产出每帧播放态/还原态快照，报告矩形与图像端点共用该步进。
   SOURCE 按区域逐行替换并把覆盖像素的未知位清零；OVER 保守处理（源 alpha=255 才完全
   确定，部分透明且目标未知时保持未知）。三类控制/像素异常分别处理：
   - `fctl_crc`：不渲染该帧、不执行其 dispose，直接把**整幅蒙版置 1**（两视图相同）；
   - 像素流损坏：只把 `fcTL` 矩形置未知、不写颜色，dispose 仍按可信控制块执行；
   - `illegal_dispose`：播放态按正常 SOURCE 渲染；还原态由 `_illegal_dispose_post`
     对区域内每像素比较 NONE 保留（渲染后）/BACKGROUND 清空 `(0,0,0,0)`/PREVIOUS
     还原（渲染前快照）三种 RGBA，三者一致才已知并照常显示，否则置未知；区域外不动。
     时间线对非法处置按确定的播放态（等价 NONE）继续，保证后续好帧有唯一起点。
   合法 dispose：`NONE` 保持；`BACKGROUND` 清空矩形为 `(0,0,0,0)` 并把蒙版清为已知；
   `PREVIOUS` 恢复渲染前的画布与蒙版快照（因此 fcTL 坏帧留下的整幅未知可被后续
   PREVIOUS 帧还原）。`compose_state(analysis, i, mode)` 重放任意帧；
   `simulate_frame_rects` 单次遍历产出全部矩形与精确像素计数（替代旧的 O(N²) 逐帧重放）。
   图像 PNG 在 `Session.image_cache`（`BoundedImageCache`，8 条/48 MiB LRU）中有界缓存。
4. **未知可视化**：`build_preview_png` 用 Pillow 把蒙版像素渲染成红/琥珀对角斜纹
   （`((x+y)//7)&1`）后与画布 alpha 合成；前端再用 SVG 叠加虚线未知框与蓝色帧区域框，
   坐标随 `viewBox` 与图片显示尺寸对齐。
5. **服务与前端**：同步路由跑在 FastAPI 线程池，解析不阻塞事件循环；每个请求独立，
   致命错误不建立会话、不影响后续上传；前端无构建步骤、无外部资源。

---

## 五、交付前实测记录（本环境，本轮 fcTL 修复后）

- 依赖：在 `/tmp/apngvenv` 用 `get-pip` 引导的 Python 3.11 虚拟环境安装
  `requirements.txt` + `requirements-dev.txt` 锁定版本：FastAPI 0.165.2 /
  Uvicorn 0.56.0 / Pillow 13.0.0 / python-multipart 0.0.34 / pytest 9.2.0 /
  httpx 0.29.0；容器目标为 `python:3.12-slim`。
- **自动化测试：`python -m pytest tests/ -q` → 33 passed**（基线 21 项全部不回归；
  新增 `tests/test_fctl_control.py` 12 项）。新增覆盖：
  - `bad_fctl_crc.apng` 报告/重放/渲染：帧 `error.stage="crc"`、
    `control_issue.code="fctl_crc"`、CRC 存储≠实算、
    `#1` 两视图未知均为整幅 320×200/64000 像素、`#2` 播放补齐色与还原整幅斜纹、
    raw 409、API 流程；
  - `bad_dispose.apng` 三处置交集：`dispose=9` 但 `status=ok`、raw 为 150×110、
    交集窗 `(86,108)=(0,0,0,0)` 且蒙版已知、洋红点 `(46,70)` post 未知、
    区域外 `(10,10)` 保持 `(24,44,86,255)`、精确未知像素 15540、`#2` 清空/`#3` 还原；
  - 六份样片逐帧 `unknown_display/post` 矩形与像素计数和 `compose_state` 重放
    完全一致（报告↔视图吻合）；
  - `BoundedImageCache` 条目/字节双上限单元测试，以及 48 帧同尺寸样片经 API
    取 96+ 张双视图后缓存条目 `≤ 8`、字节 `≤ 48 MiB`（内存上限与帧数无关）。
- **真实 uvicorn 试跑**（与容器 `CMD` 相同：
  `/tmp/apngvenv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`，
  最终代码树重启后复测）：
  - `GET /healthz` → 200，版本 `1.1.0`；`GET /api/samples` → 六份样片，
    两份新样片 `kind=control`。
  - 独立脚本 `/tmp/verify_web.py` 对在线服务做 **45 项断言全部通过**：两份新样片
    报告字段、双视图 PNG 尺寸/像素、raw 200/409、旧 `damaged_restore` 叙事回归、
    `truncated`/`bad_signature` 400 后 `normal` 200、静态页与新前端字符串。
    关键实测像素（Pillow 打开服务返回 PNG）：
    - `bad_fctl_crc #1` display/post 在旧矩形外点 `(10,10)` 均为红条纹
      `(227,87,75,255)`（整幅未知，旧实现只会标 `(70,46,170×108)`）；
    - `bad_fctl_crc #2` display `(10,10)=(13,128,128,255)` 补齐色，
      post `(10,10)=(227,87,75,255)` 整幅还原未知；
    - `bad_dispose #1` post 交集窗中心 `(86,108)=(0,0,0,0)`、洋红点
      `(46,70)=(230,73,65,255)` 斜纹、区域外 `(10,10)=(24,44,86,255)`；
      display `(46,70)=(219,39,119,255)`；`#2 post (265,99)=(0,0,0,0)`；
      `#3 post (265,175)=(24,44,86,255)` 还原底图、`(265,99)` 仍为清空透明。
  - 对关键渲染图做了目视检查（含把透明 PNG 合成到页面深色舞台 `#0c1220` 上）：
    fcTL-CRC 帧整幅斜纹、全幅好帧完整、非法处置帧「洋红区斜纹 + 中央透明交集窗」、
    BACKGROUND 清空槽在后续 PREVIOUS 还原态中仍为深色空槽，均与预期一致。
- **前端接线冒烟**：jsdom 24.1.3（`/tmp/jsdom-smoke`）加载**正在运行的服务**返回的
  真实 `static/index.html` 与 `app.js`（注入 Node fetch 与 Image onload 桩），
  模拟加载两类新样片、点帧/键盘/输入跳帧、双模式切换、徽标/诊断卡/未知清单/叠加框/
  raw 链接状态、问题清单跳转、负例横幅开关、再切完好对照，**57 项断言全部通过**，
  无未捕获异常；`node --check static/app.js` 通过。
- **样片重建核对**：`python samples/generate_samples.py` 重新生成六份样片；
  `normal/damaged_restore/truncated/bad_signature` 四份与基线提交
  （`git show HEAD:samples/...`）**逐字节一致**，两份新样片为确定性新增。
- **Compose/Docker**：本沙箱仍无 docker CLI/守护进程、无 `/var/run/docker.sock`，
  且 `unshare -Urn` 被拒（无法跑 rootless 嵌套守护进程），因此未实际
  `docker compose build/up`；已用 PyYAML 校验 `docker-compose.yml`（服务/端口/
  只读卷/环境变量/构建上下文）与 `Dockerfile`（基础镜像、依赖安装、COPY、HEALTHCHECK、
  CMD），并以与容器完全相同的 `uvicorn app.main:app` 命令在本机实跑上述全部验证。

---

## 六、余项与限制

1. 本沙箱无 Docker 运行时（无 docker CLI/守护进程、无 socket、用户命名空间被禁），
   镜像构建与 `docker compose up` 的端到端容器验证需在装有 Docker/Compose 的环境执行
   （`docker compose up --build` 即可；配置已按标准写法提供，锁定依赖在
   `python:3.12-slim` 上均有 wheel；应用已用与容器相同的 uvicorn CMD 实跑验证）。
2. 解码器只保证题目要求的 8-bit RGBA、非交错、SOURCE profile；遇到其他格式会返回
   `unsupported_format` 而不是尝试通用解码（避免损坏语义下的误判）。OVER 合成做了
   保守实现，但随附样片全部为 SOURCE。
3. 会话与图像缓存为进程内存、单 uvicorn worker；多副本/重启场景需改为共享存储或
   重新上传（验片本身是一次性上传+反复跳看，单进程足够）。图像缓存已按会话有界
   （8 张/48 MiB LRU），但 16 个会话各自独立计缓存；如需更紧的进程级内存上限可调
   `APNG_IMAGE_CACHE_ENTRIES/BYTES` 或 `MAX_SESSIONS`。
4. 未做真实浏览器截图/视觉回归；前端经 jsdom 24 对真实页面 + 在线服务做了 57 项
   接线断言与 `node --check`，关键渲染 PNG 已用 Pillow 逐像素核对并人工看图；
   建议在目标浏览器中按「人工核查动线」再点一遍（尤其透明交集窗在深色棋盘舞台上
   的观感与 SVG 叠加对齐）。
5. 样片为程序化生成的确定性夹具；若后续要扩充真实受损样片，可直接放入
   `samples/`（`.apng`），`/api/samples` 会自动列出（未知文件使用通用描述）。
6. 非法处置码在 APNG 规范中属于保留值、无定义播放行为；本台的取舍是：播放态按
   已解码像素正常合成（等价把未知处置暂按 NONE 推进时间线），「还原后画布」则按
   题目要求给出三合法处置的 RGBA 交集不确定性视图。若后续拿到明确的参考解码器
   行为，只需调整 `_Replay.step` 中 `illegal_dispose` 分支的时间线推进规则，
   报告与图像端点会自动一致。
