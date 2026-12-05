# 有声胶片返扫单服务

给一卷有声胶片补扫，按班次余量开返扫单、领装片、回报两路读成的格，并标出可交片的镜头。

## 启动

```bash
docker compose up --build
```

- 服务地址 <http://localhost:8000>，交互文档 <http://localhost:8000/docs>
- SQLite 账本落在命名卷 `scan-data` 的 `/data/scan.db`
- 本地不起 Docker 时：`pip install -r requirements.txt && python run.py`，
  可用 `SCAN_DB_PATH` 指定库文件位置

## 业务约定

| 概念 | 约定 |
| --- | --- |
| 班次 | 开班时填 `max_loads`（装片次数上限）和 `max_frames`（扫描格数上限） |
| 返扫单 | 一张单对应一卷胶片，带固定偏移 `offset`；声带格号 = 画格号 + `offset` |
| 镜头 | 画格一段 `[pic_start, pic_end]`，声带段由偏移推出；可带已读成的画格/声带格 |
| 一趟（装片） | 只扫一段连续画格，同一段里同时读画面与声带；扫过的空档也计格 |
| 领单扣账 | 立刻扣该段全部格数 + 一次装片；回报失败也照扣，不退还 |
| 顺序 | 每张单同时只能有一趟未回报；上一趟回报后才能领下一趟 |
| 回报 | `pic_read` / `sound_read` 分别填本趟两路读成的格号 |
| 幂等 | 同一回报重传返回原回执（`duplicate: true`），不重复入账 |
| 改报 | 同一趟提交不同内容返回 409 |
| 重排 | 计划按实际读成的格和班次余量重算；补不齐时 `feasible=false` 并列出缺格 |
| 可交片 | 单个镜头画面与对应声带都读齐即 `deliverable`，其余镜头继续待扫 |
| 接卷 | `POST /api/orders/{order_id}/handover` 填返扫单号、交出班次 `from_shift_id`、接手班次 `to_shift_id` |
| 接卷退回 | 接手班已有同卷单（`TAKEOVER_REEL_EXISTS`）、或交出班次与该卷当前班次不符（`FROM_SHIFT_MISMATCH`）一律 409 退回，原单照常办理 |
| 单号 | 沿用原单号：接卷成功后返回的 `order.id` 即接手班可继续使用的单号，只把所属班次改为接手班 |
| 旧趟未报 | 不挡接卷；旧趟仍凭原趟号（scan id）回报，重传返回原回执，账仍记在原班 |
| 接后领单 | 接手班等旧趟报完，再按实际缺格和本班余量领；交接过的单领单 body 须填当前班次 `shift_id`，旧班请求 409 退回 |
| 未交接单 | 领单仍可不带 `shift_id`，按原格式办理 |
| 记账归属 | 每趟记 `charged_shift_id`，一趟只扣领成时所属的班；各趟在订单详情 `charges_by_shift` 可查，旧账不随卷转移，扫坏也照扣 |

## 接卷演示（在 /docs）

场景：早班领了一趟没回报就下班，夜班接卷，迟报旧趟后再按缺格领单。

1. `POST /api/shifts` 开两个班：早班 `{"label":"早班","max_loads":3,"max_frames":40}`、
   夜班 `{"label":"夜班","max_loads":2,"max_frames":20}`，记下两个 `id`（下文以 `1`、`2` 代）。
2. `POST /api/orders?shift_id=1` 建单：
   `{"reel_code":"R-001","offset":5,"shots":[{"code":"A","pic_start":100,"pic_end":109,"pre_read_pic":[100],"pre_read_sound":[105]}]}`
3. `POST /api/orders/1/claims`（body 用 `{}`）早班领一趟，拿到 `scan_id`，**先不回报**。
4. `POST /api/orders/1/handover` 接卷：
   `{"from_shift_id":1,"to_shift_id":2}`。返回的 `order.id` 仍是 `1`，即夜班可用的单号；
   `handover.open_scan` 标出未报的旧趟。
   - 再发一次同样的接卷请求会 409（`FROM_SHIFT_MISMATCH`，当前班次已是夜班）。
5. 夜班此时领单会被挡：`POST /api/orders/1/claims`，body
   `{"shift_id":2}` → 409 `PREVIOUS_SCAN_OPEN`。
6. 旧趟迟报：`POST /api/scans/{第3步的scan_id}/report`，
   `{"pic_read":[101,102,103,104,105],"sound_read":[106,107,108,109,110]}`；
   回执里 `charged.shift_id` 仍是早班。同一 body 再发一次得到 `duplicate: true` 的原回执。
7. `GET /api/orders/1/plan` 看重排后的缺格（只剩 106-109 段）与夜班余量。
8. 旧班领单退回：`POST /api/orders/1/claims` body `{"shift_id":1}` → 409 `SHIFT_NOT_CURRENT`；
   夜班领单：body `{"shift_id":2}` → 201，`scan.charged_shift_id` 为夜班。
9. `GET /api/orders/1` 看 `charges_by_shift`：两班各扣多少一目了然，旧账留在早班。

`scripts/demo.py` 用标准库把上述流程（含两个退回示例）跑一遍并打印关键回执：

```bash
python scripts/demo.py --base-url http://localhost:8000
```

## 持久化与升级

- SQLite 账本在命名卷 `scan-data` 的 `/data/scan.db`，容器重启后接着办。
- 旧版库（无接卷字段）启动时自动迁移：补 `orders.original_shift_id / handover_count`、
  `scans.charged_shift_id`（旧趟回填为原所属班）和 `handovers` 交接流水表。

## 基础流程（在 /docs）

1. `POST /api/shifts` 开班：`{"max_loads": 3, "max_frames": 40}`
2. `POST /api/orders?shift_id=1` 建单：一卷胶片、一个偏移、若干镜头。
   例：`{"reel_code": "R-001", "offset": 5, "shots": [{"code": "A", "pic_start": 100, "pic_end": 104, "pre_read_pic": [100], "pre_read_sound": [105]}]}`
3. `GET /api/orders/1/plan` 看各趟扫幅与两项用量。
4. `POST /api/orders/1/claims` 领一趟（未交接的单无 body 也可）。
5. `POST /api/scans/{scan_id}/report` 回报两路读成的格，例如
   `{"pic_read": [101, 102, 103, 104], "sound_read": [106, 107, 108, 109]}`
6. 回到第 3 步确认该镜头变为 `deliverable`、或继续领下一趟。
