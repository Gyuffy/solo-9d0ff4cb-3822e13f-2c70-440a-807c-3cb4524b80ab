# 绘图仪串稿排障 API（Plotter Cross-Draft Troubleshooting）

制版员把甲稿、乙稿同时发往**同一台绘图仪的两个队列**：甲稿还没画完，纸上就多出乙稿的一笔。
本项目实现一个排障 API，并内置**两台本地模拟绘图仪**，完整覆盖：

1. 按队列名提交图稿，每笔给出起止坐标；
2. 可在**指定一笔落纸后暂停**，再让设备续画（用于确定性复现）；
3. 接口只依据**实际落笔记录**，指出串稿的**机号、纸号、涉及图稿、首处串笔位置**；
4. **在线启用修复**：服务进程不重启、继续接单，另一台机照常出图；
   - 没串稿的图留在原纸上续画；
   - 串稿纸标废，画在上面的每个图稿各用**新纸按原笔序完整重画一次**；
   - 换纸时仍在排队的旧笔画被 **paper epoch 屏障**拦截，绝不混进新图；
   - 修复后同机并发来稿，每稿各出一张干净图；
5. **切回原模式**后，用全新稿可再次重现串笔（新纸号、新事件）；
6. **联版二进制包（PLT-PACK/1）**：`POST /api/pack` 把底版与多份平移子稿
   （可附裁切线等笔或直传）编成紧凑二进制包；`GET /api/papers/{id}/pack`
   按落笔把无串稿、未标废、作业均完结的非空纸导成同格式包；
   `POST /api/queues/{name}/import` 解包按序入队、笔序坐标往返一致；
   坏魔数/截断/越界/校验错/空稿/非有限坐标/超展开限/同号异笔整包 4xx 零入队。

服务为 **Python 3.11 标准库零依赖**实现，可通过 **Docker Compose** 一键启动。

---

## 一、快速开始（Docker Compose）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up -d --build          # 构建并后台启动 API + 两台模拟绘图仪
docker compose ps                     # 看到 plotter-troubleshoot-api 为 healthy
curl -s http://localhost:8080/health  # 健康检查
```

启动后：

- API 根目录（接口目录）：<http://localhost:8080/>
- 健康检查：`GET http://localhost:8080/health`
- 串稿诊断：`GET http://localhost:8080/api/diagnosis`

运行内置的**端到端故事线自检**（容器内跑完整任务剧本，默认含重置共 104 项断言）：

```bash
docker compose --profile test run --rm selftest
# 或在宿主机直接跑（先启动服务）：
python3 scripts/selftest.py --base-url http://localhost:8080
```

联版二进制包能力另有 **139 项 HTTP 断言**与 **RSS 坏包风暴压力**：

```bash
docker compose --profile test run --rm pack-selftest   # 打包/导包/往返/九类坏包/复用/互通
docker compose --profile test run --rm pack-rss        # 修复模式首笔暂停 + 300 坏包风暴，RSS 增量 ≤32 MiB
# 宿主机：
python3 scripts/make_samples.py --check                # 生成 samples/ 全部合法/损坏/膨胀样包
python3 scripts/pack_selftest.py --base-url http://localhost:8080
python3 scripts/pack_rss_stress.py                     # 自起干净服务做 RSS 压力
```

一键全量验证（单元测试 19 项 + 故事线自检 + 联版包自检 + RSS 压力）：

```bash
bash scripts/verify.sh          # 默认 8080，可传端口：bash scripts/verify.sh 9000
```

查看日志 / 停止：

```bash
docker compose logs -f plotter-api
docker compose down
```

> Compose 只暴露 `8080` 端口；容器内服务监听 `0.0.0.0:8080`。
> 自检容器通过 compose 内网访问 `http://plotter-api:8080`，并等待 API 健康后才运行。

## 二、本地直接运行（无需 Docker、无需安装依赖）

```bash
cd /workspace          # 本仓库根目录
python3 -m app.server  # 默认 0.0.0.0:8080；可用 PORT=9000 或 PORTS=8080,8000 覆盖
```

一键验证（生成样包 + 单元测试 19 项 + 启动服务 + 故事线自检 + 联版包自检 + RSS 压力）：

```bash
bash scripts/verify.sh          # 默认 8080，可传端口：bash scripts/verify.sh 9000
python3 -m unittest discover -s tests -v   # 全部单元测试（引擎 6 项 + 联版包 13 项）
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8080` | 监听端口（`PORTS` 可逗号分隔监听多个） |
| `PLOTTER_STROKE_DELAY_MS` | `20` | 每笔模拟运笔耗时；自检/压测可调 `0` |

---

## 三、预置拓扑（两台模拟绘图仪 + 三个命名队列）

| 机号 | 名称 | 角色 | 队列 | 绑定 |
| --- | --- | --- | --- | --- |
| `M1` | 一号绘图仪 `Plotter-01` | **串稿发生机**：两个队列共用同一张机器纸（原模式缺陷） | `jia`（甲稿队列）、`yi`（乙稿队列） | M1 |
| `M2` | 二号绘图仪 `Plotter-02` | 对照机：修复期间始终照常出图 | `bing`（丙稿队列） | M2 |

队列可通过 `POST /api/queues` 动态创建并绑定任意机号。

### 两种运行模式

- **`original`（原模式 / 串稿模式，默认）**：每台机持有一张“共享纸”，该机所有队列的所有作业都把笔画写到同一张纸上。两个队列并发时，甲稿未完成，乙稿的笔就会出现在同一张纸 → 串稿。
- **`repaired`（修复模式 / 隔离模式）**：每个图稿作业在首次落笔时绑定一张**专属新纸**（`kind=job`；修复重画为 `kind=redraw`），一纸一稿，从物理台账上杜绝串稿。

模式是**进程内热切换**，不重启服务、不断开接单；切换到 `original` 时会为每台机新装一张共享纸，因此“切回原模式用新稿重现”不会被历史纸张干扰。

### 执行与暂停模型

- 每台绘图仪一个调度线程，按**笔画粒度轮转**调度该机上所有作业；每笔执行（模拟运笔）后写一条 `PenRecord`（实际落笔记录，全局递增 `seq`）。
- 提交时可带 `pause_after: k`（**零基**笔画序号）：画完第 `k` 笔（即第 `k+1` 笔落纸）后，**该作业**进入 `paused`，调度器转而服务其它队列的作业——这正是“甲稿暂停后乙稿一笔落上同纸”的确定性来源。
- 也可事后武装：`POST /api/jobs/{job_id}/pause-after {"stroke_index": k}`；作业级 `pause/resume`，整机级 `POST /api/machines/M1/pause|resume`。

### 换纸屏障（旧排队笔画不混新图）

每张纸有 `epoch`，每个作业记录自己绑定的 `paper_id/paper_epoch`。修复时：

1. 串稿纸置 `scrapped`（记录与证据全部保留）；
2. 纸上每个图稿的旧在途作业置 `superseded`；其**尚未画的排队笔画**仍会被调度到，但在落笔前被屏障判定拦截（原因 `job-superseded-by-redraw` / `paper-scrapped` / `paper-epoch-barrier` 等），逐条写入 `GET /api/blocked`；
3. 同时为每个涉事图稿创建 `redraw` 作业，在**全新纸**上按原笔画顺序完整重画。

因此旧笔画既不会写到废纸上，更不会出现在新图上；新纸上只有重画稿自己的完整笔序。

---

## 四、API 参考

所有请求/响应均为 JSON（`Content-Type: application/json`）。错误形如
`{"ok": false, "error": {"code": "not_found", "message": "..."}}`，状态码：
`200/201` 成功，`400` 参数错误，`404` 路径/队列/机号/作业/纸不存在。

### 1. 健康与总览

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 接口目录与预置拓扑 |
| `GET /health` | `{status, mode, uptime_s, machines, queues, records}` |
| `GET /api/state` | 全量快照：机、队列、纸（含图稿集合/记录数）、作业、最近事件 |
| `GET /api/events?limit=100` | 引擎事件流（提交、落笔、暂停、修复、拦截等） |
| `POST /api/reset` | 重置为初始拓扑（测试/反复演练用） |

### 2. 绘图仪与队列

```bash
GET  /api/machines                 # 两台模拟绘图仪状态
GET  /api/machines/M1              # 单机详情（含其纸张、作业）
POST /api/machines/M1/pause        # 整机暂停调度（闸门）
POST /api/machines/M1/resume       # 整机续画

GET  /api/queues                   # 队列列表
POST /api/queues                    # 新建队列 {"name":"q-new","machine_id":"M1","label":"..."}
```

### 3. 按队列名提交图稿（核心）

```bash
curl -s -X POST http://localhost:8080/api/queues/jia/submit \
  -H 'Content-Type: application/json' \
  -d '{
    "artwork_id": "jia-001",
    "name": "甲稿",
    "pause_after": 1,
    "strokes": [
      {"x1": 0,   "y1": 0,  "x2": 100, "y2": 0},
      {"x1": 100, "y1": 0,  "x2": 100, "y2": 60},
      {"x1": 100, "y1": 60, "x2": 0,   "y2": 60},
      {"x1": 0,   "y1": 60, "x2": 0,   "y2": 0}
    ]
  }'
```

笔画坐标支持三种写法：

- 对象：`{"x1":0,"y1":0,"x2":10,"y2":0}`（也接受 `{"start":{"x":0,"y":0},"end":{"x":10,"y":0}}`）；
- 四元数组：`[0, 0, 10, 0]`。

字段：

- `strokes`：必填、非空；每笔是一条从 `(x1,y1)` 到 `(x2,y2)` 的线段（一笔 = 一次落笔记录）；
- `artwork_id`：可选，缺省自动生成（`art-00001`…）；重画复用同一图稿对象；
- `name`：可选图稿名；
- `pause_after`：可选，零基笔画序号；画完该笔后该作业暂停；
- `pause_after_stroke_id`：可选，如 `"st-01"`（默认笔画 id 为 `st-00…`）。

返回 `201`：

```json
{"ok": true, "job": {
  "job_id": "job-00001", "artwork_id": "jia-001", "queue_name": "jia",
  "machine_id": "M1", "state": "queued", "total_strokes": 4,
  "drawn_count": 0, "paper_id": "P-M1-0001", "paper_epoch": 1,
  "pause_after": 1, "kind": "normal"}}
```

别名提交：`POST /api/submit` 或 `POST /api/jobs`，body 中用 `"queue": "jia"` 指定队列。

### 4. 作业控制与查询

```bash
GET  /api/jobs                       # 作业列表（摘要）
GET  /api/jobs/job-00001             # 详情：笔画、落笔记录、屏障事件
POST /api/jobs/job-00001/pause-after  {"stroke_index": 2}   # 事后武装暂停点
POST /api/jobs/job-00001/pause      # 下一笔前暂停
POST /api/jobs/job-00001/resume      # 续画
POST /api/jobs/job-00001/cancel     # 取消（剩余笔画由屏障拦截留痕）
```

作业状态机：`queued → running → paused → running … → done`；修复时旧作业转为
`superseded`（其排队笔画被屏障拦截），手动取消为 `cancelled`。

### 5. 纸张与实际落笔台账

```bash
GET /api/papers                       # 全部纸号：id、机号、kind、status、artwork_ids、记录数
GET /api/papers/P-M1-0001            # 纸张详情 + 该纸全部落笔记录 + 拦截事件
GET /api/records?paper_id=P-M1-0001   # 落笔台账，可按 machine_id/paper_id/job_id/artwork_id 过滤、limit
GET /api/blocked                      # 换纸屏障拦截的旧笔画
GET /api/artworks                     # 图稿清单（含完整笔画定义）
```

一条落笔记录（诊断的事实来源）示例：

```json
{
  "seq": 3, "record_id": "rec-000003", "ts": "2026-12-09T17:30:00.123Z",
  "machine_id": "M1", "paper_id": "P-M1-0001", "paper_epoch": 1,
  "job_id": "job-00002", "artwork_id": "yi-001", "queue_name": "yi",
  "stroke_index": 0, "stroke_id": "st-00",
  "x1": 10.0, "y1": 10.0, "x2": 40.0, "y2": 10.0,
  "start": {"x": 10.0, "y": 10.0}, "end": {"x": 40.0, "y": 10.0},
  "location": {"x": 10.0, "y": 10.0}, "kind": "normal", "status": "drawn"
}
```

### 6. 串稿诊断（排障结论）

```bash
GET /api/diagnosis            # 别名：/api/diagnose、/api/diagnostics、/api/incidents
GET /api/diagnosis?machine_id=M1
```

诊断算法**只读取落笔台账**：按 `(machine_id, paper_id)` 分组，一张纸上出现 ≥2 个
`artwork_id` 即判定串稿；以该纸第一笔的图稿为“原画图稿”，第一条属于其它图稿的记录即
**首处串笔**。返回：

```json
{
  "ok": true, "mode": "original", "incident_count": 1,
  "latest": {
    "incident_id": "X-P-M1-0001",
    "machine_id": "M1", "machine_name": "一号绘图仪",
    "paper_id": "P-M1-0001", "paper_status": "active",
    "primary_artwork_id": "jia-001",
    "artworks": [
      {"artwork_id": "jia-001", "name": "甲稿", "queue_names": ["jia"],
       "job_ids": ["job-00001"], "stroke_count_on_paper": 2, "total_strokes": 4},
      {"artwork_id": "yi-001", "name": "乙稿", "queue_names": ["yi"],
       "job_ids": ["job-00002"], "stroke_count_on_paper": 1, "total_strokes": 3}
    ],
    "involved_artwork_ids": ["jia-001", "yi-001"],
    "first_cross_stroke": {"artwork_id": "yi-001", "stroke_index": 0,
                           "x1": 10, "y1": 10, "x2": 40, "y2": 10,
                           "location": {"x": 10, "y": 10}},
    "first_cross_position": {"x": 10.0, "y": 10.0},
    "primary_strokes_before_cross": 2, "primary_total_strokes": 4,
    "primary_unfinished_when_crossed": true,
    "intruder_stroke_count": 1
  },
  "summary": {"cross_paper_count": 1, "machine_ids": ["M1"],
              "artwork_ids": ["jia-001", "yi-001"]}
}
```

四个必答要素直接对应字段：**机号** `machine_id`、**纸号** `paper_id`、
**涉及图稿** `artworks / involved_artwork_ids`、**首处串笔位置**
`first_cross_position`（及完整 `first_cross_stroke`）。

### 7. 在线修复与模式切换

```bash
POST /api/repair/enable     # 热启用修复（别名 /api/repair/on、POST /api/repair）
POST /api/repair/disable    # 切回原模式并换新共享纸（别名 /api/repair/off）
POST /api/mode  {"mode": "repaired"}    # repaired 等价于启用修复
POST /api/mode  {"mode": "original"}
GET  /api/repair/status
```

`/api/repair/enable` 的处理与返回：

1. 进程内把模式切到 `repaired`（HTTP 服务与两台调度线程继续运行）；
2. 重新诊断所有串稿纸；未处置的串稿纸 → `scrapped`；
3. 纸上每个图稿的旧在途作业 → `superseded`（排队旧笔画交由屏障拦截并留痕）；
4. 每个涉事图稿创建 `redraw` 作业与全新 `redraw` 纸，按原笔序完整重画；接口会等待
   重画完成后返回每个重画作业的终态；
5. 其它纸张/机台（如 M2 的干净作业）完全不动。

返回节选：

```json
{
  "ok": true, "mode": "repaired",
  "scrapped_papers": [{"paper_id": "P-M1-0001", "status": "scrapped",
                       "scrap_reason": "cross-draft: 2 个图稿共用该纸；首处串笔 seq=3"}],
  "cancelled_or_superseded_jobs": [
    {"job_id": "job-00001", "artwork_id": "jia-001", "remaining_queued": 2},
    {"job_id": "job-00002", "artwork_id": "yi-001", "remaining_queued": 2}],
  "redraw_jobs": [
    {"job_id": "job-00003", "artwork_id": "jia-001", "paper_id": "P-M1-0002",
     "state": "done", "drawn_count": 4, "total_strokes": 4},
    {"job_id": "job-00004", "artwork_id": "yi-001", "paper_id": "P-M1-0003",
     "state": "done", "drawn_count": 3, "total_strokes": 3}],
  "barrier": {"blocked_stroke_events": 4,
              "note": "旧作业换纸前仍在排队的笔画被 epoch/纸张状态屏障拦截，未写入任何新纸。"}
}
```

> 重复调用 `enable` 是幂等的：已 `remediated` 的废纸不会重复重画；需要干净演练请先
> `POST /api/reset`。

---

## 五、完整复现剧本（curl，可直接照做）

```bash
B=http://localhost:8080
curl -s -X POST $B/api/reset >/dev/null

# ① 对照机 M2 的干净丙稿：画 1 笔后暂停（修复期间它留在原纸）
curl -s -X POST $B/api/queues/bing/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"C","pause_after":0,
  "strokes":[[0,0,50,0],[50,0,50,50],[50,50,0,50]]}'

# ② 甲稿 A 发往 M1 的 jia 队列，画完第 2 笔（index=1）后暂停
curl -s -X POST $B/api/queues/jia/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"A","name":"甲稿","pause_after":1,
  "strokes":[[0,0,100,0],[100,0,100,60],[100,60,0,60],[0,60,0,0]]}'
# 轮询直到 A 的 state=paused：
curl -s $B/api/jobs | python3 -m json.tool

# ③ 乙稿 B 发往同一台 M1 的 yi 队列，第 1 笔落在同一张纸（串笔发生）
curl -s -X POST $B/api/queues/yi/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"B","name":"乙稿","pause_after":0,
  "strokes":[{"x1":10,"y1":10,"x2":40,"y2":10},
             {"x1":40,"y1":10,"x2":40,"y2":40},
             {"x1":40,"y1":40,"x2":10,"y2":40}]}'

# ④ 排障结论：机号 M1 / 纸号 P-M1-0001 / 图稿 A,B / 首串位置 (10,10)
curl -s $B/api/diagnosis | python3 -m json.tool

# ⑤ 在线启用修复（标废 + 新纸原序重画 + 屏障拦截旧笔画）
curl -s -X POST $B/api/repair/enable | python3 -m json.tool
curl -s $B/api/blocked | python3 -m json.tool      # 旧排队笔画拦截记录
curl -s $B/api/papers | python3 -m json.tool        # P-M1-0001 scrapped；P-M1-0002/0003 redraw complete

# ⑥ 丙稿 C 在 M2 原纸续画完成（没串稿的图留在原纸）
JOB_C=$(curl -s $B/api/jobs | python3 -c "import sys,json;print([j['job_id'] for j in json.load(sys.stdin)['jobs'] if j['artwork_id']=='C'][0])")
curl -s -X POST $B/api/jobs/$JOB_C/resume

# ⑦ 修复后同机并发新稿 D/E：各得一张干净图
curl -s -X POST $B/api/queues/jia/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"D","pause_after":1,
  "strokes":[[0,0,12,0],[12,0,12,8],[12,8,0,8]]}'
curl -s -X POST $B/api/queues/yi/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"E",
  "strokes":[[20,20,30,20],[30,20,30,30],[30,30,20,30]]}'

# ⑧ 切回原模式，用新稿 A2/B2 重现串笔（新事件 X-P-M1-0006，首串 (5,5)）
curl -s -X POST $B/api/mode -H 'Content-Type: application/json' -d '{"mode":"original"}'
curl -s -X POST $B/api/queues/jia/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"A2","pause_after":0,
  "strokes":[[0,0,9,0],[9,0,9,9],[9,9,0,9]]}'
curl -s -X POST $B/api/queues/yi/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"B2","pause_after":0,
  "strokes":[[5,5,6,5],[6,5,6,6]]}'
curl -s $B/api/diagnosis | python3 -m json.tool
```

以上剧本已由 `scripts/selftest.py` 自动化（含轮询与 104 项断言），
`docker compose --profile test run --rm selftest` 可在容器内一键核验。

---

## 六、联版二进制包（PLT-PACK/1）：打包 / 纸张导包 / 解包导入

联版（imposition）常把一份**底版**平移成多份**异位子稿**并补裁切线；旧版只收
单稿 JSON，无法收发二进制包。v1.1 新增一套零依赖二进制包格式与三个端点，
格式实现集中在 `app/packfmt.py`，样包在 `samples/`。

### 6.1 包格式（紧凑、严格、可往返）

```
文件 = Header(24B) || SheetRecords(body) || CRC32(4B, 小端)
Header: magic="PLT-PACK"(8) version=u8(=1) flags=u8(=0)
        sheet_count=u16  body_len=u32  expanded_strokes=u32  reserved=u32
SheetRecord = u32 rec_len || content[rec_len]
content = flags u8(bit0=有平移引用) || coord_mode u8(0=f64 / 1=i32)
        || id_len u16 + artwork_id UTF-8
        || name_len u16 + name UTF-8
        || role u8(0 普通直传 / 1 底版 / 2 平移子稿)
        [|| ref_index u16 || dx f64 || dy f64]     # 仅 flags bit0
        || stroke_count u32
        || 每笔 4 坐标：f64 模式 32 B/笔（IEEE double 逐位往返）；
                        i32 模式 16 B/笔（整数且在 int32 范围时自动选用）
CRC32 覆盖 Header+Body，末尾 4 字节小端；所有长度/索引都做有界检查。
```

平移子稿只在包里存 `ref 底版序号 + (dx,dy)` 与少量**附笔**（裁切线），
展开顺序为「被引用底版按原笔序平移后的全部笔画 → 本稿自带附笔」。
因此 5000 笔底版 + 50 份各附至多 5 笔的子稿，线上只需存 5250 笔显式坐标，
样包 `samples/lianban_big_5000x50.pack` 仅 **87 719 B（85.7 KiB ≤ 192 KiB）**，
展开后 255 250 笔。

限制与拒绝类（全部返回 4xx，错误体仍是
`{"ok":false,"error":{"code":"pack_...","message":...}}`）：

| 坏情况 | 错误码 | 状态 |
| --- | --- | --- |
| 坏魔数 | `pack_bad_magic` | 400 |
| 截断（头/记录/请求体） | `pack_truncated` | 400 |
| 长度/索引越界、记录超长 | `pack_out_of_bounds` / `pack_stroke_limit` | 400 |
| CRC 校验错 / 尾部多余字节 | `pack_checksum_mismatch` / `pack_trailing_bytes` | 400 |
| 版本不支持 / 头标志非法 | `pack_unsupported_version` / `pack_bad_header` | 400 |
| 空包 / 空稿（展开后 0 笔） | `pack_empty_package` / `pack_empty_draft` | 400 |
| NaN/Inf 等非有限坐标、非法平移量 | `pack_non_finite_coordinate` | 400 |
| 展开超 50 万笔（引用膨胀炸弹） | `pack_expansion_limit` | 400 |
| 同 `artwork_id` 异笔（包内或与现态冲突） | `pack_duplicate_artwork_conflict` | 400 |
| 包体超 8 MiB（导入）/ 解析上限 | `pack_too_large` | 413 |
| `pause_after` 越界 | `pack_bad_pause_after` | 400 |

**原子性**：导入先在纯函数层完整解析+跨稿校验，再在引擎同一把锁内做
「与既有图稿的同号异笔预检 → 逐稿入队」；任何一类错误都在创建作业之前抛出，
整包零入队，进程存活、在途运笔与现态不变。同 `artwork_id` 且坐标逐位一致时
复用既有图稿（响应 `reused_artwork_ids`），仍按包内顺序各建一个作业。

### 6.2 `POST /api/pack`：JSON 联版规格 → 二进制包

请求体是 JSON 规格，成功返回 `200` 与二进制
（`Content-Type: application/octet-stream`，魔数 `PLT-PACK`，
响应头 `X-Pack-Sheet-Count / X-Pack-Expanded-Strokes / X-Pack-Media-Type`，
`Content-Disposition: attachment; filename="lianban.pack"`）。
加 `?encoding=base64` 则返回 JSON `{ok, bytes, package_b64, package:{...摘要}}`。

规格支持三种写法（可混用）：

```bash
curl -s -X POST http://localhost:8080/api/pack \
  -H 'Content-Type: application/json' \
  -d @samples/lianban_spec.json -o lianban.pack
```

`lianban_spec.json` 的形态（`base` + `variants`，variant 默认引用底版 index 0）：

```json
{
  "title": "本地联版样包",
  "base": {"artwork_id": "lianban-base", "name": "联版底版",
           "strokes": [[0,0,200,0], "..."]},
  "variants": [
    {"artwork_id": "lianban-v01", "name": "联版子稿-左上",
     "dx": 240, "dy": 0,
     "strokes": [[236,-6,246,-6], "...裁切线附笔..."]},
    {"artwork_id": "lianban-v04-direct", "name": "直传子稿-独立稿",
     "direct": true,
     "strokes": [[0,0,40,0], "...完整直传稿..."]}
  ]
}
```

- 坐标接受与提交接口相同的三种写法（`x1/y1/x2/y2` 对象、`start/end`、四元数组）；
- 平移量键名 `dx/dy`（别名 `offset_x/offset_y`、`shift_x/shift_y`、`tx/ty`）；
- variant 给 `dx/dy` 即「底版平移 + 可选 `strokes` 附笔」；`"direct": true` 时
  `strokes` 是该子稿的完整直传笔序，不引用底版；
- 通用形态 `{"sheets": [{artwork_id, name, strokes, ref, dx, dy}]}` 中
  `ref` 可为更早稿的序号或 `artwork_id`；顶层只有 `strokes` 时按单稿打包。

### 6.3 `GET /api/papers/{id}/pack`：按落笔台账导成同格式包

只依据**实际落笔记录**（`PenRecord` 按 seq 顺序）把一张纸导成单稿 PLT-PACK 包，
坐标逐笔取自台账，保证与导入往返一致。纸张必须同时满足：

1. 非空（≥1 条落笔）——否则 `409 paper_empty`；
2. 无串稿（纸上只有一个 `artwork_id`）——否则 `409 paper_cross_draft`；
3. 未标废（`status != scrapped`）——否则 `409 paper_scrapped`；
4. 该纸绑定/贡献落笔的作业均为 `done`——否则 `409 paper_jobs_not_finished`；
纸不存在返回 `404`。成功响应与 `/api/pack` 同为二进制包，
文件名 `<paper_id>.pack`，并带 `X-Pack-Record-Count / X-Pack-Artwork-Id`。

```bash
curl -s http://localhost:8080/api/papers/P-M1-0003/pack -o P-M1-0003.pack
# 也支持 ?encoding=base64
```

### 6.4 `POST /api/queues/{name}/import`：解包按序入队

请求体就是 PLT-PACK 二进制包（`--data-binary`，建议
`Content-Type: application/octet-stream`）；可选查询参数 `pause_after=k`
（或请求头 `X-Pause-After`）对**每个**入队作业设置「第 k 笔落纸后暂停」，
语义与单稿提交的 `pause_after` 一致（越界返回 `400 pack_bad_pause_after`）。
队列不存在返回 `404`。成功 `201`：

```json
{"ok": true, "import": {"queue_name": "lianban", "machine_id": "M1",
  "sheet_count": 5, "enqueued": 5, "pause_after": 0,
  "reused_artwork_ids": [],
  "imported": [{"job_id": "job-00007", "artwork_id": "lianban-base",
                "paper_id": "P-M1-0005", "state": "queued",
                "total_strokes": 12, "reused_artwork": false}, "..."]},
 "package": {"format": "PLT-PACK/1", "sheet_count": 5,
             "expanded_stroke_count": 65, "sheets": ["..."]}}
```

导入后的作业与普通提交完全同构：可暂停/续画/取消，可被
`GET /api/diagnosis` 按落笔台账诊断（多稿同机共纸即串稿），
可被 `/api/repair/enable` 标废+新纸原序重画，`POST /api/reset` 可清空重来。
`scripts/pack_selftest.py` 覆盖「打包字节与样包一致 → 导入 → 逐笔坐标比对 →
纸张导包 → 再导入二次往返 → 九类坏包零入队 → 冲突/复用 → 诊断/修复/重置互通」
共 139 项断言。

### 6.5 本地样包与体积 / RSS 指标

`samples/` 内附确定性生成的样包（`python3 scripts/make_samples.py --check`
可重新生成并自检全部坏包错误码）：

- `lianban.pack` / `lianban_spec.json`：本地联版合法样包（底版 + 3 平移子稿
  带裁切线 + 1 直传稿）；
- `lianban_big_5000x50.pack`（+ `.meta.json`）：5000 笔底版派生 50 份异位子稿、
  每份至多 5 笔附笔，**85.7 KiB ≤ 192 KiB**；
- `corrupt_{bad_magic,truncated,checksum,out_of_bounds,version,empty_draft,
  nonfinite,duplicate_id}.pack` 与 `bloat_expansion.pack`：九类损坏/膨胀样包。

RSS 压力（`scripts/pack_rss_stress.py`，可 `--rounds/--workers`）：自起
`PLOTTER_STROKE_DELAY_MS=0` 的干净服务 → 修复模式导入 `lianban.pack?pause_after=0`
（5 个作业各在首笔后暂停，形成在途锚点）→ 6 线程连传 300 个坏包
（九类样包 + 随机变异/截断/追加/垃圾字节）→ 采样 `/health` 的
`rss_kb/rss_hwm_kb`。本机实测：300 请求 0.4 s、全部 4xx、无 5xx、无 Traceback，
锚点作业始终 `paused/drawn_count=1`、落笔数不变，风暴后合法导入仍全部完成；
**峰值 RSS 较空闲 +1.73 MiB、VmHWM +1.71 MiB，远低于 32 MiB 上限**。
`GET /health` 新增 `rss_kb / rss_hwm_kb / jobs` 字段便于外部采样。

---

## 七、任务条款 → 实现对照

| 任务要求 | 实现与验证 |
| --- | --- |
| 两台本地模拟绘图仪 | `app/engine.py` 中 `Machine M1/M2`，各带独立调度线程、笔位/起落笔状态；`GET /api/machines` |
| 同一台绘图仪的两个队列 | 预置 `jia`/`yi` 均绑定 `M1`，原模式共用 `M1` 共享纸 `P-M1-0001` |
| 按队列名提交、每笔起止坐标 | `POST /api/queues/{name}/submit`（兼容 `/api/submit`）；坐标三种写法均归一为 `x1/y1/x2/y2` |
| 指定一笔落纸后暂停、再续画 | 提交参数 `pause_after`（零基）/ `POST .../pause-after`；作业 `pause/resume`；整机 `pause/resume` |
| 按实际落笔记录指出机号/纸号/图稿/首串位置 | `GET /api/diagnosis` 仅从 `PenRecord` 台账推导；字段 `machine_id/paper_id/artworks/first_cross_position` |
| 在线启用修复、原进程继续接单 | 模式热切换在同一进程；`ThreadingHTTPServer` 多线程；自检在修复调用期间并发健康探测全部成功，修复后立即接单 |
| 另一台机照常出图 | M2 独立调度线程；丙稿 C 在修复后于**原纸** `P-M2-0001` 续画完成，C2 等新稿正常出图 |
| 没串稿的图留原纸续画 | 纸张按作业绑定，修复只处置诊断出的串稿纸；M2 共享纸/作业不受影响 |
| 串稿纸标废 | 纸状态 `scrapped` + `scrap_reason/scrapped_at`，记录证据保留 |
| 涉事图稿各用新纸按原笔序完整重画 | 每个涉事 `artwork` 生成 `kind=redraw` 作业 + 全新纸，笔画取自原稿完整序列；接口等待完成并逐笔校验坐标/顺序 |
| 换纸时排队旧笔画不混新图 | `paper_id+epoch+status` 屏障；旧作业 `superseded`，残留排队笔画被拦截并在 `/api/blocked` 留痕；新纸记录只含重画稿 |
| 修复后同机并发来稿各一张干净图 | 修复模式一纸一稿；自检 D（暂停在途）+ E 并发，分别得 `P-M1-0004/0005`，记录严格只含本稿；另有 8 作业并发压测通过 |
| 切回原模式新稿重现串笔 | `POST /api/mode original` 新装共享纸 `P-M1-0006`；A2/B2 产生新事件 `X-P-M1-0006`，首串 `(5,5)` |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim，零 pip 依赖，COPY app/scripts/tests/samples）+ `docker-compose.yml`（健康检查 + selftest/pack-selftest/pack-rss 三个 test profile） |
| 底版+多份平移子稿编成二进制包 | `POST /api/pack`（JSON 规格 → PLT-PACK/1 二进制；ref+平移紧凑存储、i32/f64 坐标、CRC32）；`app/packfmt.py` |
| 按落笔导出合格纸为同格式包 | `GET /api/papers/{id}/pack`：非空/无串稿/未标废/作业均 done 四条件，否则 404/409 + 稳定错误码；坐标取自落笔台账 |
| 解包按序入队、往返笔序坐标一致 | `POST /api/queues/{name}/import`（可选 `pause_after`）；`pack_selftest.py` 139 项断言逐笔比对，纸包可二次往返 |
| 九类坏包整包 4xx 零入队 | 坏魔数/截断/越界/CRC/空稿/非有限坐标/超展开限/同号异笔（含与现态冲突）全部在入队前拒绝；同号同笔复用；单元测试 + HTTP 风暴验证计数不变 |
| 互通诊断、修复与重置 | 导入包作业与普通作业同构；pack_selftest 第 8 阶段验证 5 个联版稿被诊断为串稿、修复生成 5 张重画纸且全部 done、reset 恢复种子拓扑 |
| 本地联版与损坏、膨胀样包 | `samples/`：`lianban.pack`、`lianban_spec.json`、`lianban_big_5000x50.pack`（85.7 KiB）、8 个 `corrupt_*`、`bloat_expansion.pack`；`scripts/make_samples.py --check` 再生并校验 |
| 5000×50 包 ≤192 KiB | ref 平移引用 + i32 坐标：87 719 B（85.7 KiB），展开 255 250 笔；`tests/test_pack.py` 与 pack_selftest 双重断言 |
| 坏包风暴 RSS 增量 ≤32 MiB | `scripts/pack_rss_stress.py`：修复模式首笔暂停锚点 + 300 坏包/6 线程；实测峰值 RSS +1.73 MiB、HWM +1.71 MiB，无 5xx/Traceback，锚点状态不变 |

## 八、目录结构

```
/workspace
├── Dockerfile                  # 零依赖 Python 镜像（COPY app/scripts/tests/samples）
├── docker-compose.yml          # plotter-api + selftest/pack-selftest/pack-rss 可选 profile
├── .dockerignore
├── README.md                    # 本文件
├── app/
│   ├── __init__.py             # 版本 1.1.0
│   ├── engine.py               # 领域模型、调度器、落笔台账、诊断、修复/屏障、包导入/纸张导包
│   ├── packfmt.py              # PLT-PACK/1 二进制格式：编码、严格解包、校验、JSON 规格映射
│   ├── api.py                  # 标准库 HTTP 路由与 JSON/二进制协议
│   └── server.py               # 入口（端口/信号/优雅停止）
├── samples/                    # 联版与损坏/膨胀样包（说明见 samples/README.md）
│   ├── lianban_spec.json       # 小联版 JSON 规格
│   ├── lianban.pack            # 本地联版合法包（775 B，5 稿展开 65 笔）
│   ├── lianban_big_5000x50.pack# 5000 底版×50 子稿性能包（87 719 B ≈ 85.7 KiB ≤ 192 KiB）
│   ├── lianban_big.meta.json
│   ├── corrupt_*.pack          # 8 个损坏样包（魔数/截断/CRC/越界/版本/空稿/NaN/同号异笔）
│   └── bloat_expansion.pack    # 引用展开炸弹（超展开限）
├── scripts/
│   ├── selftest.py             # 故事线端到端自检（104 项断言，标准库）
│   ├── pack_fixtures.py        # 小联版 / 5000×50 权威规格夹具
│   ├── make_samples.py         # 确定性生成 samples/ 并 --check 全部坏包错误码
│   ├── pack_selftest.py        # 联版包 HTTP 自检（139 项断言）
│   ├── pack_rss_stress.py      # 坏包风暴 RSS 压力（自起服务，32 MiB 预算）
│   └── verify.sh               # 一键：样包+单测+服务+两类自检+RSS 压力
└── tests/
    ├── __init__.py
    ├── test_engine.py          # 引擎单元测试（6 项）
    └── test_pack.py            # 包格式/原子导入/导包资格单元测试（13 项）
```

## 九、已执行的验证

- `python3 -m unittest discover -s tests`：**19/19 通过**（引擎 6 项 +
  包格式 f64/i32 往返、平移展开、九类坏包错误码、随仓样包一致性、原子导入零入队、
  同号同笔复用、纸张导出四资格 13 项）。
- `python3 scripts/selftest.py`（对真实 HTTP 服务、默认 20ms 运笔节奏；
  `verify.sh` 默认先重置）：**104/104 断言通过**，覆盖原任务书全部条款
  （`--no-reset` 时为 103 项，少一条重置断言）。
- `python3 scripts/pack_selftest.py`（对真实 HTTP 服务）：
  **139/139 断言通过**：`/api/pack` 产物与 `samples/lianban.pack`、
  `lianban_big_5000x50.pack` 逐字节一致，base64 通道可用；大规格 HTTP 响应
  87 719 B ≤ 192 KiB；导入按序入队、逐笔坐标与 stroke_index 全对；
  纸张导包并二次导入往返；空/串稿/标废/未完结/不存在五类 4xx 与稳定错误码；
  9 个坏样包 + 24 个随机变异 + 空体全部 4xx，作业数与落笔数零增长；
  同号异笔与现态冲突整包拒绝且原稿不变、同号同笔复用；导入包贯通诊断→修复→重置。
- `python3 scripts/make_samples.py --check`：11 个样包全部符合预期
  （2 个合法包解析通过；9 个坏包分别命中
  `pack_bad_magic/pack_truncated/pack_checksum_mismatch/pack_out_of_bounds/
  pack_unsupported_version/pack_empty_draft/pack_non_finite_coordinate/
  pack_duplicate_artwork_conflict/pack_expansion_limit`）。
- `python3 scripts/pack_rss_stress.py`：修复模式首笔暂停锚点 + 300 坏包/6 线程，
  0.4 s 完成，全 4xx、0 个 5xx、服务日志无 Traceback；峰值 RSS 较空闲
  **+1.73 MiB**、VmHWM **+1.71 MiB**（上限 32 MiB）；锚点始终
  `paused/drawn_count=1`、记录数不变；风暴后合法导入 5 作业全部完成；
  自起子进程被优雅回收。
- 原有并发压测结论保持有效：修复模式下 8 个作业并发，8 张纸互不相同且各含本稿
  5 笔、坐标顺序全对，0 拦截、0 串稿。
- 服务日志无 Traceback；Dockerfile（python:3.11-slim，零 pip 依赖，构建只复制
  源码与样包）与 docker-compose.yml（含三个 test profile 容器）按 Compose v2
  规范编写。本沙箱无 docker CLI，未在本机执行镜像构建；所有 Python 均在
  Python 3.11.2 直接运行验证。

> 设计说明：服务状态为**进程内内存态**（模拟设备的合理选择）；`POST /api/reset`
> 可随时恢复初始拓扑。PLT-PACK/1 是自描述、带 CRC32 与严格边界检查的开放格式，
> 第三方可直接用 `app/packfmt.py` 或按 `samples/README.md` 的帧规范独立编解码。
> 若验证器需要固定时序，可设置 `PLOTTER_STROKE_DELAY_MS=0` 加快运笔，
> 暂停钩子保证关键交错点确定性。
