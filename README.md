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

## 演示（在 /docs）

1. `POST /api/shifts` 开班：
   `{"max_loads": 3, "max_frames": 40}`
2. `POST /api/orders?shift_id=1` 建单：一卷胶片、一个偏移、若干镜头。
   例：`{"reel_code": "R-001", "offset": 5, "shots": [{"code": "A", "pic_start": 100, "pic_end": 104, "pre_read_pic": [100], "pre_read_sound": [105]}]}`
3. `GET /api/orders/1/plan` 看各趟扫幅与两项用量。
4. `POST /api/orders/1/claims` 领一趟（无 body 也可）。
5. `POST /api/scans/{scan_id}/report` 回报两路读成的格，例如
   `{"pic_read": [101, 102, 103, 104], "sound_read": [106, 107, 108, 109]}`
6. 回到第 3 步确认该镜头变为 `deliverable`、或继续领下一趟。

`scripts/demo.py` 用 httpx 把上述流程跑一遍并打印关键回执，可作命令行演示：

```bash
python scripts/demo.py --base-url http://localhost:8000
```
