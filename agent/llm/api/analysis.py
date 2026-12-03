"""Analysis endpoints."""

from decimal import Decimal

from fastapi import APIRouter, HTTPException
from fastapi.encoders import jsonable_encoder

from ...core.logging_config import get_logger
from ..schemas.analysis import AnalysisRequest, AnalysisResponse, ICTPreviewRequest
from ..services.ict_preview import preview
from ..services.strategy_analyzer import strategy_analyzer

router = APIRouter(prefix="/analysis", tags=["analysis"])
logger = get_logger(__name__)


@router.post("/", response_model=AnalysisResponse)
async def analyze_market(request: AnalysisRequest) -> AnalysisResponse:
    logger.info(
        "analysis_request_received",
        symbol=request.symbol,
    )
    try:
        response = await strategy_analyzer.analyze(request)
    except Exception as exc:  # pragma: no cover - FastAPI converts
        logger.exception("analysis_request_failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    logger.info(
        "analysis_request_completed",
        summary_preview=response.summary[:120],
        symbol=response.symbol,
    )
    return response


@router.post("/ict-preview")
def preview_ict(request: ICTPreviewRequest) -> dict:
    """Replay confirmed BTC-SWAP candles through the ICT model to the supplied close."""
    try:
        result = preview(request)
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return jsonable_encoder(result, custom_encoder={Decimal: str})
