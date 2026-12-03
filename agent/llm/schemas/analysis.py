"""Pydantic schemas for analysis endpoints."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field


class AnalysisRequest(BaseModel):
    symbol: str | None = None


class AnalysisResponse(BaseModel):
    summary: str
    created_at: datetime
    symbol: str | None = None


MarketTimestamp = Annotated[int, Field(ge=946_684_800_000, lt=4_102_444_800_000)]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
ConfirmedMinute = tuple[MarketTimestamp, PositiveDecimal, PositiveDecimal, PositiveDecimal, PositiveDecimal, Literal["1"]]
Funding = tuple[MarketTimestamp, Annotated[Decimal, Field(allow_inf_nan=False)], PositiveDecimal]


class ICTInstrument(BaseModel):
    instId: Literal["BTC-USDT-SWAP"]
    tickSz: PositiveDecimal
    lotSz: PositiveDecimal
    minSz: PositiveDecimal
    ctVal: PositiveDecimal
    ctMult: PositiveDecimal


class ICTCrossTier(BaseModel):
    instFamily: Literal["BTC-USDT"]
    maxSz: PositiveDecimal
    maxLever: PositiveDecimal
    imr: PositiveDecimal


class ICTPreviewRequest(BaseModel):
    start_ms: MarketTimestamp
    equity_usdt: PositiveDecimal
    instrument: ICTInstrument
    cross_tiers: list[ICTCrossTier] = Field(min_length=1, max_length=200)
    candles: list[ConfirmedMinute] = Field(min_length=1, max_length=60 * 24 * 60)
    funding: list[Funding] | None = Field(default=None, max_length=60 * 24)
    # 全仓杠杆倍数；缺省 5X 与当前月度验收目标一致。
    # ICT Tide 基础杠杆 10X；月内动态调度 1X（亏损）/20X（盈利）。
    cross_leverage: PositiveDecimal = Decimal(10)
