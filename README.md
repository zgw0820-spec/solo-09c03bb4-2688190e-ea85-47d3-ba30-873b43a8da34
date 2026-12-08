# APNG 验片台（APNG Inspector）

给动效师用的受损 APNG 样片核查页：上传后按**原帧号**反复跳看整幅合成 PNG 与缺损原因，
无需先把整片导出成序列或视频。帧级像素块损坏只把该帧 `fcTL` 覆盖的区域标为「未知」
（红/琥珀斜纹），后续帧用 SOURCE 补齐后整幅预览恢复；每帧严格按 APNG 的
`NONE / BACKGROUND / PREVIOUS` dispose 规则保留、清空帧区域或还原画布，未知蒙版同步更新。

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
- 打开页面后，顶部「内置样片」可一键加载四份样片；也可以直接上传自己的 `.apng`
  （支持拖拽到页面）。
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
| `normal.apng` | 正常 | 360×240，5 帧，全部 CRC/解压/滤波通过。`#0` 默认全幅底图；`#1` 局部橙块 `KEEP(NONE)`；`#2` 局部绿块 `BACKGROUND`（播放后 B 区清空为透明）；`#3` 局部紫块 `PREVIOUS`（还原后 C 区回到底图、B 区仍清空、A 区橙色保留）；`#4` 全幅 SOURCE 终帧。 |
| `damaged_restore.apng` | 关键叙事 | 320×200，3 帧。`#0` 完好全幅底图；`#1` 局部矩形 `(60,48,150×104)` 的 **zlib 像素流被截断**（分块长度与 CRC 仍合法）→ 校验失败，仅该矩形标未知；`#2` 是**全幅 SOURCE 好帧且 dispose=PREVIOUS**：播放态整幅完整（坏区被补齐），切到「还原后画布」会还原到 `#1` 之后的快照，**局部坏区重新以斜纹显示为未知**。 |
| `truncated.apng` | 致命负例 | 签名/IHDR/acTL/首帧完整，随后一个 `fdAT` 声明长度 4096 但实际只写 16 字节、无 CRC → 接口返回 400 `truncated_chunk`，消息含块类型、声明长度、文件总长与缺失字节数。 |
| `bad_signature.apng` | 致命负例 | 前 8 字节被替换为 `NOTPNG!!` → 接口返回 400 `bad_signature`，并打印实际文件头十六进制。 |

样片由 `samples/generate_samples.py` 用标准库 + Pillow 确定性生成，生成后会调用
`app.apng` 引擎自检；删除或修改样片后可重新运行该脚本重建。

### 建议的人工核查动线（对应验收叙事）

1. 打开「坏帧·全幅补齐·还原缺损」样片，帧列表中 `#1` 带红色「缺损」徽标。
2. 选中 `#1`：主图整幅合成画面中 `(60,48,150×104)` 为红/琥珀斜纹，右侧「缺损诊断」
   给出 `inflate` 阶段原因与覆盖区域；「问题帧清单」可点击跳转。
3. 按 `→` 或输入帧号跳到 `#2`，默认「播放态整幅」：全幅好帧 SOURCE 覆盖画布，
   未知框消失、预览恢复完整 —— 即「坏帧后全幅帧可看」。
4. 把视图切换为「还原后画布」：`#2` 的 `DISPOSE_OP_PREVIOUS` 生效，画布还原到
   `#2` 渲染前（即 `#1` 之后）的状态，同一局部矩形再次标为未知 —— 即
   「还原后局部帧仍缺损」，该局部帧需要重导。
5. 点击「截断样片」或「坏签名负例」：页面顶部红色横幅显示错误码与原因；
   再点「正常样片」，5 帧报告正常加载，验证失败不污染后续检查。
6. 加载 `normal.apng`，在 `#2/#3` 上切换两种画布模式，核对清空与还原行为。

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
`bad_fctl`、`empty_file`、`image_too_large` 等；帧级错误阶段：`crc / inflate /
scanline_length / bad_filter / bad_region / out_of_canvas / no_data / bad_fdat`。

报告中每帧包含：`index/ordinal`、`control`（几何、延迟毫秒、dispose/blend 标签、
CRC）、`region`、`status`、`error{stage,message}`、`data_chunks`（偏移/长度/CRC）、
`unknown_display`、`unknown_post`（矩形列表）及汇总计数。

会话保存在进程内存（最多 16 个，LRU 淘汰），重启即清空；上传大小上限 32 MiB，
画布上限 4096×4096、帧数上限 500。

---

## 四、实现要点

1. **严格分块解析**（`app/apng.py:parse_container`）：校验 8 字节 PNG 签名；逐块读取
   长度/类型/CRC；块头不足或 `声明长度 + 块尾 > 文件长度` 立即抛 `APNGError`
   （带偏移、声明长度、缺失字节数）。IHDR 校验目标 profile，`acTL` 帧数与实际
   `fcTL` 数不一致只告警。
2. **帧组装与像素校验**：`fcTL` 建立帧；`IDAT` 归入默认首帧（无 `fcTL` 时建隐式整幅
   帧，兼容普通 PNG）；`fdAT` 剥去 4 字节序列号后拼接。每帧依次做数据块 CRC →
   `zlib` 解压（含 `eof` 完整性）→ 扫描线长度校验 → 0–4 滤波器反滤波（Sub/Up/
   Average/Paeth，bpp=4）。任一环节失败只把该帧标记为 `damaged` 并记录阶段与中文原因，
   解析继续后续帧。
3. **合成与未知状态机**：维护画布 RGBA 与等大布尔蒙版；SOURCE 按区域逐行替换并把
   覆盖像素的未知位清零；OVER 保守处理（源 alpha=255 才完全确定，部分透明且目标未知
   时保持未知）。坏帧只把 `fcTL` 矩形置未知、不写颜色。dispose：`NONE` 保持；
   `BACKGROUND` 清空矩形为 `(0,0,0,0)` 并把蒙版清为已知；`PREVIOUS` 恢复渲染前的
   画布与蒙版快照。`compose_state(analysis, i, mode)` 可重放到任意帧的播放态/还原态，
   报告用一次逐帧推演产出全部矩形，图像端点按需渲染并缓存。
4. **未知可视化**：`build_preview_png` 用 Pillow 把蒙版像素渲染成红/琥珀对角斜纹
   （`((x+y)//7)&1`）后与画布 alpha 合成；前端再用 SVG 叠加虚线未知框与蓝色帧区域框，
   坐标随 `viewBox` 与图片显示尺寸对齐。
5. **服务与前端**：同步路由跑在 FastAPI 线程池，解析不阻塞事件循环；每个请求独立，
   致命错误不建立会话、不影响后续上传；前端无构建步骤、无外部资源。

---

## 五、交付前实测记录（本环境）

- 依赖：本机 Python 3.11 以用户级安装 FastAPI 0.165.2 / Uvicorn 0.56.0 /
  Pillow 13.0.0 / python-multipart / pytest 9.2 / httpx 0.29；容器目标为
  `python:3.12-slim`，`requirements.txt` 锁定同一组版本。
- **自动化测试：`python -m pytest tests/ -q` → 21 passed**
  （引擎 12 项：签名/空文件/截断/块头截断/格式拒绝、正常样片全部 dispose 像素断言、
  预览 PNG 有效性、关键叙事蒙版与渲染像素、坏签名样片、CRC 坏块帧级隔离+后续全幅恢复、
  蒙版连通域；API 9 项：健康页/静态/样片列表与路径守卫/下载、上传报告与逐帧 PNG/raw、
  截断+坏签名 400 后正常上传 200、空上传 400、叙事样片端到端、未知样片 404）。
- **真实 uvicorn 试跑关键操作**（`uvicorn app.main:app --host 127.0.0.1 --port 8000`）：
  - `GET /healthz` → 200；`GET /api/samples` → 4 份样片。
  - 叙事样片 `POST /api/inspect/sample/damaged_restore.apng` → 200；
    报告 `#1 damaged/inflate`、未知矩形 `{60,48,150,104}`；`#2 display` 无未知、
    `#2 post` 未知矩形复现；帧图 `mode=display/post` 均 200 `image/png`；
    `#1/raw` → 409 带中文原因。
  - `truncated.apng` 上传 → 400 `truncated_chunk`（缺 4084 字节）；
    `bad_signature.apng` → 400 `bad_signature`（文件头 `4e 4f 54 50 4e 47 21 21`）；
    随后 `normal.apng` 上传 → 200、5 帧；逐帧图像全部 200。
  - 像素核对（Pillow 打开服务返回 PNG）：叙事样片帧 `#2` 播放态在 `(66,54)` 等于
    补齐色 `(13,128,128,255)`；还原态同点为琥珀斜纹 `(249,195,26,255)`，坏区
    15600 像素蒙版全覆盖；正常样片 `#2 post` 的 B 槽中心 alpha=0（清空），
    `#3 post` 的 C 槽中心还原为底图 `(26,49,89,255)`、A 槽保持橙色。
  - 对渲染图做了人工目视检查：完整补齐帧、还原后斜纹坏区、正常样片三槽位与
    清空/还原结果均符合预期。
- **前端接线冒烟**：因环境无浏览器，使用 jsdom 24 加载真实 `static/index.html` 与
  `app.js`，`fetch` 打到正在运行的 uvicorn，模拟点样片、跳帧、切模式、按钮/末帧禁用、
  负例横幅与关闭，**27 项断言全部通过**。该冒烟过程中发现并修复了两个真实前端问题：
  `els` 漏映射 `overlaySvg` 导致 `selectFrame` 中断、`scrollIntoView` 在部分环境缺失
  未加守卫；另加了图片请求序号防竞态与加载圈居中。
- **Compose/Docker**：本沙箱未安装 docker CLI 且无 Docker 守护进程（也无
  `/var/run/docker.sock`），因此未在本机实际 `docker compose build/up`；
  已用 PyYAML 校验 `docker-compose.yml` 结构与端口/卷/构建上下文，并逐项核对
  `Dockerfile` 指令；应用已用与容器 `CMD` 相同的 `uvicorn app.main:app` 方式实跑验证。

---

## 六、余项与限制

1. 本沙箱无 Docker 运行时，镜像构建与 `docker compose up` 的端到端容器验证需在
   装有 Docker/Compose 的环境执行（配置已按标准写法提供，依赖均有对应 wheel）。
2. 解码器只保证题目要求的 8-bit RGBA、非交错、SOURCE profile；遇到其他格式会返回
   `unsupported_format` 而不是尝试通用解码（避免损坏语义下的误判）。OVER 合成做了
   保守实现，但随附样片全部为 SOURCE。
3. 会话与图像缓存为进程内存、单 uvicorn worker；多副本/重启场景需改为共享存储或
   重新上传（验片本身是一次性上传+反复跳看，单进程足够）。
4. 未做真实浏览器截图/视觉回归；前端经 jsdom 接线冒烟与静态语法检查，建议在
   目标浏览器中按「人工核查动线」再点一遍。
5. 样片为程序化生成的确定性夹具；若后续要扩充真实受损样片，可直接放入
   `samples/`（`.apng`），`/api/samples` 会自动列出（未知文件使用通用描述）。
