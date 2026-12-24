import asyncio
import logging
from datetime import date
from io import BytesIO
from fastapi import APIRouter, UploadFile, File, HTTPException, Depends
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from ..config import settings
from ..database import get_db
from ..models.food import AnalysisResult
from ..services.defaults import apply_defaults, propose_review_best_by, resolve_rule_days
from ..services.barcode import (lookup_barcode, resolve_receipt_codes, BarcodeNotFound,
                                BarcodeServiceError, BarcodeStoreLocal)
from ..services.shelf_life import parse_llm_shelf_life, apply_shelf_life
from ..services import usage
from ..services.grocy import GrocyClient
from ..dependencies import get_vision_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/analyze", tags=["analyze"])


def _shelf_life_info(item) -> dict:
    """What the provider is told about an item it estimates."""
    return {"product_name": item.name, "brand": item.brand,
            "category": item.category.value}


async def _llm_shelf_life(item) -> None:
    """When enabled, ask the AI provider to estimate this item's shelf life and
    storage, overriding the generic category default (FoodAssistant-ft92).

    Skipped for an item that already carries a best-before date read off the
    packaging: real printed data wins over an estimate. Also skipped once the
    monthly AI budget is reached. Any provider error, or an answer that cannot
    be read, is swallowed so intake never breaks; the caller then falls back
    to defaults.
    """
    if item.best_by_date is not None:
        return
    if usage.over_budget():
        return
    try:
        from ..dependencies import get_enrich_provider
        raw = await get_enrich_provider().enrich_product({
            **_shelf_life_info(item),
            "note": "Estimate the typical home shelf life in days from purchase "
                    "and the best storage location for this item.",
        })
        apply_shelf_life(item, parse_llm_shelf_life(raw))
    except Exception as e:
        logger.warning("LLM shelf-life estimate failed, using defaults: %s", e)


async def _batch_shelf_lives(items) -> bool:
    """Estimate every item through the enrich provider's batch path, which
    answers a whole receipt in a few calls. Forager has one: its proxy allows
    30 requests a minute per install, so one call per line left the end of a
    long receipt with no estimate.

    Returns False when the provider has no batch path (a direct key, or a
    Forager from before it), and the caller then asks line by line. Like the
    per-line path, a failure costs only the estimates."""
    if usage.over_budget():
        return True
    try:
        from ..dependencies import get_enrich_provider
        batch = getattr(get_enrich_provider(), "estimate_shelf_lives", None)
        if batch is None:
            return False
        answers = await batch([_shelf_life_info(item) for item in items])
    except Exception as e:
        logger.warning("Batch shelf-life estimate failed, using defaults: %s", e)
        return True
    if answers is None:
        return False
    for item, raw in zip(items, answers):
        try:
            apply_shelf_life(item, parse_llm_shelf_life(raw))
        except Exception as e:
            logger.warning("LLM shelf-life estimate unusable, using defaults: %s", e)
    return True


# A long receipt gets an estimate for its first 60 lines; the rest keep the
# category default. One call per line runs four at a time.
_SHELF_LIFE_MAX_ITEMS = 60
_SHELF_LIFE_CONCURRENCY = 4


async def _estimate_shelf_lives(items) -> None:
    """Estimate the first _SHELF_LIFE_MAX_ITEMS items that have no printed
    date: in a few batch calls when the provider can, otherwise one
    _llm_shelf_life call per item with at most _SHELF_LIFE_CONCURRENCY in
    flight. Each call checks the budget before it starts, so once the budget
    runs out the remaining items keep their defaults."""
    todo = [item for item in items[:_SHELF_LIFE_MAX_ITEMS] if item.best_by_date is None]
    if not todo or await _batch_shelf_lives(todo):
        return
    gate = asyncio.Semaphore(_SHELF_LIFE_CONCURRENCY)

    async def one(item) -> None:
        async with gate:
            await _llm_shelf_life(item)

    await asyncio.gather(*(one(item) for item in todo))

async def _remember_places(items) -> None:
    """Items Grocy already has go where those products live (see
    GrocyClient.remember_places). Best effort: with Grocy unreachable, the
    AI's own guess of where each one goes stands."""
    try:
        await GrocyClient().remember_places(items)
    except Exception as e:  # noqa: BLE001 - never costs the scan
        logger.warning("Could not look up where known products live: %s", e)


_ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp", "image/heic"}
_BUDGET_MSG = ("AI token budget reached for this month. Raise it in "
               "Settings, Scanning & AI, or wait for the next month.")


def _check_budget():
    if usage.over_budget():
        raise HTTPException(429, detail=_BUDGET_MSG)


# Phone photos are 4000px+; vision LLM cost scales with size. Receipts get a
# higher cap so fine print stays legible on tall, narrow images.
_MAX_DIM_FOOD = 1280
_MAX_DIM_RECEIPT = 2048


def _downscale(data: bytes, mime: str, max_dim: int = _MAX_DIM_FOOD) -> tuple[bytes, str]:
    # PIL imports lazily: it costs real time on a Pi boot and only photo
    # analysis needs it here (FoodAssistant-7dt9).
    from PIL import Image
    try:
        img = Image.open(BytesIO(data))
        if max(img.size) <= max_dim:
            return data, mime
        img.thumbnail((max_dim, max_dim))
        buf = BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=85)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        # Unreadable by Pillow (e.g. HEIC without plugin): send as-is
        return data, mime


def _apply_defaults_all(items, db: Session) -> list:
    return [apply_defaults(item, db) for item in items]


_NO_AI = {"detail": "AI provider not configured", "setup_url": "/setup"}

# Honest JSON detail for any analyze failure that is not already a clean
# HTTPException. Without this, a provider network error, a model reply that is
# not valid JSON, or a field the parser cannot coerce escapes as Starlette's
# default 500, whose body is PLAIN TEXT ("Internal Server Error"). A browser
# fetch then fails JSON.parse on it and the page shows the raw "SyntaxError:
# The string did not match the expected pattern" (FoodAssistant-3w02). Every
# path through this router must answer JSON so the page can show a real message.
_ANALYZE_FAIL_MSG = (
    "The image could not be analyzed. The AI service may have returned an "
    "unexpected reply or be briefly unavailable. Try again in a moment."
)


@router.post("/food", response_model=AnalysisResult)
async def analyze_food(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    provider=Depends(get_vision_provider),
):
    """Analyze a photo of one or more food items."""
    if file.content_type not in _ALLOWED_MIME:
        raise HTTPException(400, f"Unsupported image type: {file.content_type}")
    _check_budget()
    data, mime = await run_in_threadpool(
        _downscale, await file.read(), file.content_type)
    try:
        result = await provider.analyze_food(data, mime)
        if settings.llm_expiry_effective() and settings.ai_configured():
            await _estimate_shelf_lives(result.items)
        await _remember_places(result.items)
        result.items = await run_in_threadpool(
            _apply_defaults_all, result.items, db)
        return result
    except NotImplementedError:
        raise HTTPException(503, detail=_NO_AI)
    except HTTPException:
        # A provider already mapped its failure to a user-facing JSON error
        # (budget/quota 429, unreachable-cloud 502): pass it through untouched.
        raise
    except Exception:
        logger.exception("Food photo analysis failed")
        raise HTTPException(502, detail=_ANALYZE_FAIL_MSG)


@router.get("/barcode/{barcode}", response_model=AnalysisResult)
async def analyze_barcode(barcode: str, db: Session = Depends(get_db)):
    """Look up a barcode in Open Food Facts and return a food item with defaults applied."""
    try:
        item = await lookup_barcode(barcode, db)
    except BarcodeStoreLocal as e:
        raise HTTPException(422, str(e) + ". Take a photo of the item instead.")
    except BarcodeNotFound as e:
        raise HTTPException(404, str(e))
    except BarcodeServiceError as e:
        raise HTTPException(502, str(e))
    return AnalysisResult(items=[item], image_type="barcode")


@router.post("/receipt", response_model=AnalysisResult)
async def analyze_receipt(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    provider=Depends(get_vision_provider),
):
    """Parse a receipt image and return all food items with defaults applied."""
    if file.content_type not in _ALLOWED_MIME:
        raise HTTPException(400, f"Unsupported image type: {file.content_type}")
    _check_budget()
    data, mime = await run_in_threadpool(
        _downscale, await file.read(), file.content_type, _MAX_DIM_RECEIPT)
    try:
        result = await provider.analyze_receipt(data, mime)
        await resolve_receipt_codes(result.items, db)
        if settings.llm_expiry_effective() and settings.ai_configured():
            await _estimate_shelf_lives(result.items)
        await _remember_places(result.items)
        result.items = await run_in_threadpool(
            _apply_defaults_all, result.items, db)
        return result
    except NotImplementedError:
        raise HTTPException(503, detail=_NO_AI)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Receipt analysis failed")
        raise HTTPException(502, detail=_ANALYZE_FAIL_MSG)


class BestByRequest(BaseModel):
    name: str = Field("", max_length=200)
    category: str = Field("", max_length=60)
    from_storage: str = Field("", max_length=40)
    to_storage: str = Field("", max_length=40)
    best_by_date: str | None = Field(None, max_length=10)
    hand_set: bool = False


@router.post("/best-by")
async def best_by_for_storage(body: BestByRequest, db: Session = Depends(get_db)):
    """The best-by date an item on the Add page's review list should carry
    after its storage area is changed there.

    The list holds items that are not saved anywhere yet, each with a date
    estimated for the storage the scan guessed. Changing the storage follows
    the same rule as the Review page (propose_review_best_by): an estimated
    date is worked out again from the new area's shelf-life rule, and a date
    typed by hand is only ever extended. ``best_by_date`` comes back null
    when the date should stay as it is.
    """
    try:
        old = date.fromisoformat(body.best_by_date) if body.best_by_date else None
    except ValueError:
        old = None

    def _propose():
        days = resolve_rule_days(db, body.name, body.category, body.to_storage)
        return propose_review_best_by(old, body.hand_set and old is not None,
                                      body.from_storage, body.to_storage, days)

    proposal = await run_in_threadpool(_propose)
    return {"best_by_date": proposal.isoformat() if proposal else None}
