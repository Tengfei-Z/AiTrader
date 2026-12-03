"""Read-only paper state from the confirmed Silver Bullet replay."""

from dataclasses import asdict
from datetime import datetime, timedelta

from ...backtest.ict import LONG, MINUTE, Bar
from ...backtest.mentorship import NEW_YORK, local_ms
from ...backtest.replay import Contract, Costs, CrossMarginSizing
from ...backtest.silver_bullet import (
    STRUCTURAL_STOP_10X_LEVERAGE, STRUCTURAL_STOP_10X_PROFILE, STRUCTURAL_STOP_10X_RULES,
    SilverBulletReplay, monthly_targets,
)
from ..schemas.analysis import ICTPreviewRequest


def preview(request: ICTPreviewRequest) -> dict:
    instrument = request.instrument
    contract = Contract(instrument.tickSz, instrument.lotSz, instrument.minSz, instrument.ctVal * instrument.ctMult)
    if contract.minimum % contract.lot:
        raise ValueError("The minimum order size must align with the contract step")
    margin = CrossMarginSizing.from_position_tiers(
        STRUCTURAL_STOP_10X_LEVERAGE, [tier.model_dump() for tier in request.cross_tiers],
    )
    start = request.start_ms
    warmup = request.candles[0][0]
    end = request.candles[-1][0] + MINUTE
    previous_ny_day = datetime.fromtimestamp(start // 1000, NEW_YORK).date() - timedelta(days=1)
    if start % MINUTE or not warmup <= local_ms(previous_ny_day) < start < end:
        raise ValueError("The replay needs an aligned start minute and a full preceding New York day of warmup")

    bars = []
    for index, (ts, opening, high, low, close, _) in enumerate(request.candles):
        if ts % MINUTE or ts != warmup + index * MINUTE:
            raise ValueError("Candles must be continuous, ascending and aligned to one minute")
        prices = (opening, high, low, close)
        if any(price % contract.tick for price in prices) or not low <= min(opening, close) <= max(opening, close) <= high:
            raise ValueError(f"Invalid tick price or OHLC at {ts}")
        bars.append(Bar(ts, *(int(price / contract.tick) for price in prices)))

    funding = {}
    for ts, rate, mark in request.funding or ():
        if ts % MINUTE or not warmup <= ts < end or ts in funding:
            raise ValueError(f"Duplicate, unaligned or out-of-range funding at {ts}")
        funding[ts] = rate, mark

    costs = Costs()
    replay = SilverBulletReplay(contract, costs, request.equity_usdt, STRUCTURAL_STOP_10X_RULES, cross_margin=margin)
    stats = replay.run(bars, funding, warmup, start, end, finalize=False)
    position = replay.position
    order = position.order if position is not None else replay.order
    active = None
    if order is not None:
        signal = order.signal
        assert signal.model_details is not None
        ttl = STRUCTURAL_STOP_10X_RULES.order_ttl_minutes
        assert ttl is not None
        order_deadline = min(signal.model_details["entry_deadline_ms"],
                             signal.confirmed + ttl * MINUTE)
        state = "open_position" if position is not None else ("expiry_due" if end >= order_deadline else "paper_limit")
        scheduled_exit = None
        if position is not None and position.market_exit_on_open is not None:
            scheduled_exit = {"reason": position.market_exit_on_open, "eligible_from_ms": end}
        active = {
            "state": state,
            "side": "long" if signal.setup.side == LONG else "short",
            "signal_ms": signal.confirmed,
            "entry_window": signal.model_details["entry_window"],
            "entry_price": contract.price(signal.entry),
            "initial_stop_price": contract.price(signal.setup.stop),
            "current_stop_price": contract.price(position.stop) if position is not None else contract.price(signal.setup.stop),
            "current_target_price": contract.price(position.target if position is not None else order.initial_target),
            "second_target_price": contract.price(signal.second_target) if signal.second_target is not None else None,
            "contracts": order.quantity,
            "planned_first_take_contracts": order.first_take_quantity,
            "remaining_contracts": position.remaining if position is not None else None,
            "filled_at_ms": position.filled_at if position is not None else None,
            "entry_deadline_ms": order_deadline,
            "position_deadline_ms": signal.model_details["position_deadline_ms"],
            "scheduled_market_exit": scheduled_exit,
        }
    return {
        "mode": "paper_replay",
        "profile": STRUCTURAL_STOP_10X_PROFILE,
        "symbol": instrument.instId,
        "leverage": margin.leverage,
        "max_contracts": margin.max_contracts,
        "as_of_ms": end,
        "initial_equity_usdt": replay.initial,
        "marked_equity_usdt": replay.equity_at_close(bars[-1].close),
        "funding_input_supplied": request.funding is not None,
        "costs": asdict(costs),
        "fills": stats["fills"],
        "closed_trades": stats["closed_trades"],
        "monthly_equity": stats["monthly_equity"],
        "monthly_targets": monthly_targets(stats["monthly_equity"]),
        "monthly_target_locked": replay.month_target_locked,
        "active": active,
        "events": replay.events,
        "trades": replay.trades,
    }
