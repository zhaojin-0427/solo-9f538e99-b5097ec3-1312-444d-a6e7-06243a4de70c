from __future__ import annotations

from typing import Any

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import db, service
from .service import ApiError


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="有声胶片返扫单服务",
    version="1.0.0",
    description=(
        "给一卷有声胶片补扫，按班次余量生成返扫单并跟踪可交片的镜头。\n\n"
        "**演示路径**：`POST /api/shifts` 开班 → `POST /api/orders` 建单 → "
        "`POST /api/orders/{order_id}/plan` 看计划 → "
        "`POST /api/orders/{order_id}/claims` 领一趟 → "
        "`POST /api/scans/{scan_id}/report` 回报，再领下一趟。\n\n"
        "**接卷（班次交接）**：`POST /api/orders/{order_id}/handover` 填返扫单号、"
        "交出班次与接手班次；接手班已有同卷单、或交出班次与该卷当前班次不符则退回，"
        "原单照常办理。沿用原单号，接卷成功即给出接手班可用的单号。\n\n"
        "记账规则：领单即扣全段格数与一次装片，失败不退还；上一趟回报后才能领下一趟；"
        "同一回报重传只入账一次，同趟改报退回。每趟记在领成时所属的班，"
        "旧账不随卷转移；旧趟未报仍凭原趟号回报，重传返回原回执。"
    ),
    openapi_tags=[
        {"name": "班次", "description": "开班时填装片次数和扫描格数的上限"},
        {"name": "返扫单", "description": "录入胶片、镜头格号范围、已读格与固定声画偏移"},
        {"name": "接卷", "description": "两班交接一卷未扫完的胶片，沿用原单号"},
        {"name": "领单", "description": "按实际读成与余量重排，列扫幅与两项用量"},
        {"name": "回报", "description": "分别填两路读成的格，同一回报幂等"},
    ],
)


@app.exception_handler(ApiError)
async def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc.payload()})


# ---------------------------------------------------------------------------
# request models
# ---------------------------------------------------------------------------


class ShiftIn(BaseModel):
    label: str | None = Field(None, description="班次标签，例如 2026-12-04 早班")
    max_loads: int = Field(..., ge=0, description="本班次最多装片次数")
    max_frames: int = Field(..., ge=0, description="本班次最多扫描格数（按画格计）")


class ShotIn(BaseModel):
    code: str = Field(..., description="镜头编号")
    pic_start: int = Field(..., ge=0, description="画格起始号")
    pic_end: int = Field(..., ge=0, description="画格结束号（含）")
    pre_read_pic: list[int] = Field(default_factory=list, description="已读成的画格号")
    pre_read_sound: list[int] = Field(default_factory=list, description="已读成的声带格号")


class OrderIn(BaseModel):
    reel_code: str = Field(..., min_length=1, description="胶片编号")
    offset: int = Field(..., description="声带相对画面的固定偏移：声带格号 = 画格号 + offset")
    shots: list[ShotIn] = Field(..., min_length=1, description="镜头清单")


class ClaimIn(BaseModel):
    note: str | None = Field(None, description="装片备注")
    shift_id: int | None = Field(
        None,
        description=(
            "领单所属班次。交接过的单必填且须为当前班次，旧班请求退回；"
            "未交接的单可不填，仍按原格式领"
        ),
    )


class HandoverIn(BaseModel):
    from_shift_id: int = Field(..., description="交出班次 ID（须与该卷当前班次一致）")
    to_shift_id: int = Field(..., description="接手班次 ID（该班不能已有同卷单）")
    note: str | None = Field(None, description="交接备注")


class ReportIn(BaseModel):
    pic_read: list[int] = Field(default_factory=list, description="本趟画格读成的格号")
    sound_read: list[int] = Field(default_factory=list, description="本趟声带读成的格号")
    failed: bool = Field(False, description="本趟是否判为失败；失败照扣且不退还")
    note: str | None = Field(None, description="回报备注")


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------


@app.post("/api/shifts", tags=["班次"], status_code=201, summary="开班")
def create_shift(body: ShiftIn) -> dict[str, Any]:
    return service.create_shift(body.label, body.max_loads, body.max_frames)


@app.get("/api/shifts/{shift_id}", tags=["班次"], summary="查班次余额")
def get_shift(shift_id: int) -> dict[str, Any]:
    return service.get_shift(shift_id)


@app.post("/api/orders", tags=["返扫单"], status_code=201, summary="录入胶片与镜头")
def create_order(body: OrderIn, shift_id: int) -> dict[str, Any]:
    """`shift_id` 走 query 参数；已读格按镜头范围校验，声带格由偏移推出。"""
    return service.create_order(
        shift_id,
        body.reel_code,
        body.offset,
        [s.model_dump() for s in body.shots],
    )


@app.get("/api/orders/{order_id}", tags=["返扫单"], summary="查返扫单、可交片镜头与缺格")
def get_order(order_id: int) -> dict[str, Any]:
    return service.get_order(order_id)


@app.post(
    "/api/orders/{order_id}/handover",
    tags=["接卷"],
    status_code=201,
    summary="接卷：把一卷未扫完的胶片交给下一班（沿用原单号）",
)
def handover(order_id: int, body: HandoverIn) -> dict[str, Any]:
    """接手班已有同卷单、或交出班次与该卷当前班次不符时 409 退回，原单照常办理。

    旧趟未报也可以交接：旧趟仍用原趟号回报，重传返回原回执；接卷成功后
    返回的 `order.id` 就是接手班可继续使用的单号。
    """
    return service.handover_reel(
        order_id, body.from_shift_id, body.to_shift_id, body.note
    )


@app.get("/api/orders/{order_id}/plan", tags=["领单"], summary="重排并列出各趟扫幅与两项用量")
def get_plan(order_id: int) -> dict[str, Any]:
    return service.get_plan(order_id)


@app.post("/api/orders/{order_id}/claims", tags=["领单"], status_code=201, summary="领一趟")
def claim(order_id: int, body: ClaimIn | None = None) -> dict[str, Any]:
    """按计划取最早一趟；立即扣全段格数与一次装片。上一趟未回报则 409。

    交接过的单须在 body 里填当前班次 `shift_id`，旧班请求 409 退回；
    未交接的单 body 可只装备注或留空，按原格式办理。
    """
    return service.claim(
        order_id,
        body.note if body else None,
        body.shift_id if body else None,
    )


@app.get("/api/scans/{scan_id}", tags=["回报"], summary="查一趟")
def get_scan(scan_id: int) -> dict[str, Any]:
    return service.get_scan(scan_id)


@app.post("/api/scans/{scan_id}/report", tags=["回报"], summary="回报两路读成的格")
def report(scan_id: int, body: ReportIn) -> dict[str, Any]:
    """同一回报重传返回原回执且不重复入账；改报返回 409。"""
    return service.report_scan(
        scan_id, body.pic_read, body.sound_read, body.failed, body.note
    )
