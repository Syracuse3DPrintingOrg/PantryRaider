import json
import re
import time

from google import genai
from google.genai import types as genai_types

from .base import (KEY_RATE_LIMITED, KEY_REJECTED, LiveModelMixin, SpareKeysMixin,
                   VisionProvider, format_recipe_for_prompt, parse_json_response,
                   _OPTIMIZE_RECIPE_PROMPT, _PARSE_INGREDIENTS_PROMPT,
                   format_ingredient_lines, _parse_item, _parse_receipt,
                   raise_key_rejected_item, retry_after_seconds)
# The reply parsers live in base.py (no SDK import) so every provider shares
# one implementation. They are re-exported from here because anthropic.py,
# openai.py and ollama.py, and older tests, import them from this module.
from .base import _safe_category, _safe_date, _safe_storage  # noqa: F401
from ..models.food import AnalysisResult

_FOOD_PROMPT = """
Analyze this image of food. Return a JSON object with these exact fields:
{
  "name": "specific food name, e.g. chicken breast, sharp cheddar, roma tomatoes",
  "quantity": 1.0,
  "unit": "lbs | oz | pieces | package | bunch | etc",
  "package_size": "what one package holds as printed on it, e.g. 64 fl oz or 500 g, otherwise null",
  "best_by_date": "YYYY-MM-DD if visible on packaging, otherwise null",
  "storage_type": "refrigerated | frozen | room_temp | dry",
  "category": "Poultry | Meat | Seafood | Dairy | Produce | Grains | Condiments | Beverages | Snacks | Frozen | Canned | Other",
  "brand": "brand name or null",
  "notes": "any other useful details or null",
  "confidence": 0.95
}
storage_type is where it is kept before opening: frozen for anything sold frozen, ice cream included; refrigerated for anything sold chilled, like milk, eggs, butter, yogurt and fresh meat; room_temp only for the few foods kept out on a counter, like bananas, tomatoes, avocados, bread and whole garlic; dry for everything else that keeps at room temperature, like oils, canned and boxed food, snacks, spices, onions, potatoes and unchilled drinks.
Be as specific as possible with the name. If you see a best-by date, use-by date, or sell-by date on packaging, extract it.
quantity is how many packages there are, so a 64 fl oz bottle of milk is quantity 1 with package_size "64 fl oz".
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_RECEIPT_PROMPT = """
Analyze this grocery receipt image. Extract every food or beverage item purchased.
Return a JSON object with these exact fields:
{
  "store": "store name printed on the receipt, or null if not visible",
  "purchase_date": "YYYY-MM-DD date of purchase printed on the receipt, or null if not visible",
  "items": [
    {
      "name": "the name as printed with every word that says which kind it is, but without the brand, which goes in brand; add what the food is when the line gives only a brand or product name, e.g. Marcona almonds, canola oil cooking spray, Chunky Monkey ice cream",
      "code": "the item number printed on the line, usually before the name, digits only, otherwise null",
      "quantity": 1.0,
      "unit": "item | lbs | oz | etc",
      "package_size": "what one unit holds as printed on the line, e.g. 64 oz or 500 g, otherwise null",
      "best_by_date": null,
      "storage_type": "refrigerated | frozen | room_temp | dry",
      "category": "Poultry | Meat | Seafood | Dairy | Produce | Grains | Condiments | Beverages | Snacks | Frozen | Canned | Other",
      "brand": "brand name or null",
      "notes": null,
      "confidence": 0.85
    }
  ]
}
Include only food/beverage items in "items". Skip non-food items, taxes, fees, and totals.
Infer storage_type and category from your knowledge of the product.
storage_type is where it is kept before opening: frozen for anything sold frozen, ice cream included; refrigerated for anything sold chilled, like milk, eggs, butter, yogurt and fresh meat; room_temp only for the few foods kept out on a counter, like bananas, tomatoes, avocados, bread and whole garlic; dry for everything else that keeps at room temperature, like oils, canned and boxed food, snacks, spices, onions, potatoes and unchilled drinks.
Spell out receipt abbreviations, but never shorten a name to a plain food: Marcona almonds are not just almonds.
quantity is how many were bought, so two 24 oz jars are quantity 2 with package_size "24 oz". Food sold by weight, like 1.5 lbs of apples, is quantity 1.5, unit lbs and package_size null.
For purchase_date, convert any printed date into YYYY-MM-DD; use null if no date is legible.
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_ENRICH_PROMPT = """
You are normalizing a grocery product scanned by barcode for a home food inventory.
Open Food Facts returned this raw data (fields may be missing, generic, or badly cased):

{info}

Use your knowledge of the actual product. Return a JSON object with these exact fields:
{{
  "name": "clean display name including brand, e.g. 'Kewpie Mayonnaise', 'Dr Pepper Zero Sugar'",
  "category": "Poultry | Meat | Seafood | Dairy | Produce | Grains | Condiments | Beverages | Snacks | Frozen | Canned | Other",
  "storage_type": "refrigerated | frozen | room_temp | dry",
  "shelf_life_days": 60,
  "brand": "brand name or null"
}}
storage_type is where it is kept before opening: frozen for anything sold frozen, ice cream included; refrigerated for anything sold chilled, like milk, eggs, butter, yogurt and fresh meat; room_temp only for the few foods kept out on a counter, like bananas, tomatoes, avocados, bread and whole garlic; dry for everything else that keeps at room temperature, like oils, canned and boxed food, snacks, spices, onions, potatoes and unchilled drinks. Kewpie mayonnaise is refrigerated even though it is sold unchilled, since it is kept cold at home.
shelf_life_days is a realistic
integer estimate of days from purchase until best-by for that storage.
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_RECIPE_PROMPT = """
Extract the complete recipe from the provided {source}. Transcribe faithfully:
do not invent ingredients or steps that are not present.
Return a JSON object with these exact fields:
{{
  "name": "recipe title",
  "description": "one or two sentence summary",
  "servings": "e.g. '4 servings' or null if not stated",
  "total_time": "e.g. '45 minutes' or null if not stated",
  "ingredients": ["1 cup flour", "2 large eggs", "..."],
  "instructions": ["First step text.", "Second step text.", "..."]
}}
Each ingredient is one string with quantity and name together. Each instruction
is one numbered step's full text, in order.
When the source groups its ingredients under headings (for example "Meat sauce",
"For the topping", "Pasta"), return "ingredients" instead as an ordered list of
section objects, each heading with its own lines:
  "ingredients": [
    {{"section": "Meat sauce", "items": ["1 lb ground beef", "..."]}},
    {{"section": "Topping", "items": ["1 cup breadcrumbs", "..."]}}
  ]
Use the flat string list when the source has no such headings, and never invent a
heading that is not written on the source.
When the handwriting or print is ambiguous, prefer the most common, plausible
cooking ingredient or term over a literal misreading (for example, read an
unclear "sappron sheds" as "saffron threads"). Spell well-known ingredients the
standard way, and spell each one the same way every time it appears, in both the
ingredients and the instructions. If part is still illegible, make your best
guess and keep going.
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_GENERATE_RECIPE_PROMPT = """
Write a complete, accurate recipe for "{name}".
Return a JSON object with these exact fields:
{{
  "name": "recipe title",
  "description": "one or two sentence summary",
  "servings": "e.g. '4 servings'",
  "total_time": "e.g. '45 minutes'",
  "ingredients": ["1 cup flour", "2 large eggs", "..."],
  "instructions": ["First step text.", "Second step text.", "..."]
}}
Each ingredient is one string with quantity and name together.
Each instruction is one numbered step's full text, in order.
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_SUGGEST_INVENTORY_PROMPT = """
I have the following ingredients available:
{items}
{preferences_block}
Suggest up to {limit} recipes I could make primarily with these ingredients
plus common pantry staples. Prioritize recipes that use the most of the
listed items, especially ones expiring soon. Avoid listing obvious single-item
dishes.
Return a JSON object:
{{
  "suggestions": [
    {{"name": "recipe name", "description": "one-sentence description", "uses": ["item1", "item2"]}}
  ]
}}
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_HEALTH_CACHE_TTL = 3600  # seconds: avoid hammering the API on every /health poll


def _image_part(image_data: bytes, mime_type: str):
    """An inline image for a generate_content call."""
    return genai_types.Part.from_bytes(data=image_data, mime_type=mime_type)


def _api_error_code(exc: Exception) -> int | None:
    """The HTTP status of a google-genai APIError, or None for anything else."""
    try:
        from google.genai import errors
    except ImportError:
        return None
    if not isinstance(exc, errors.APIError):
        return None
    try:
        return int(exc.code)
    except (TypeError, ValueError):
        return None


def key_error_kind(exc: Exception) -> str | None:
    """What a google-genai error means for the key that made the call.

    Gemini answers a bad key with 400 API_KEY_INVALID rather than 401, and a
    key it has blocked (reported as leaked, say) with a 403 that names the key.
    """
    code = _api_error_code(exc)
    if code == 429:
        return KEY_RATE_LIMITED
    if code == 401:
        return KEY_REJECTED
    text = str(exc)
    if code == 400 and ("API_KEY_INVALID" in text or "API key not valid" in text):
        return KEY_REJECTED
    if code == 403 and "API key" in text:
        return KEY_REJECTED
    return None


_RETRY_DELAY = re.compile(r"""['"]retryDelay['"]\s*:\s*['"](\d+(?:\.\d+)?)s['"]""")


def rate_limit_wait(exc: Exception) -> float:
    """Seconds to wait after a Gemini 429: the retryDelay the error carries,
    else the reply's Retry-After header, else a short pause (capped)."""
    found = _RETRY_DELAY.search(str(getattr(exc, "details", "") or ""))
    if found:
        return retry_after_seconds({"retry-after": found.group(1)})
    headers = getattr(getattr(exc, "response", None), "headers", None)
    try:
        return retry_after_seconds(headers or {})
    except Exception:
        return retry_after_seconds({})


def _raise_key_rejected_item(key: str, has_spare: bool) -> None:
    """Tell the owner in the Review inbox that Gemini refused a key."""
    raise_key_rejected_item("gemini", "Gemini", key, has_spare)


# How long one call to Gemini may take, in milliseconds (the SDK's unit). The
# same two minutes the OpenAI provider allows.
_REQUEST_TIMEOUT_MS = 120_000


class GeminiProvider(SpareKeysMixin, LiveModelMixin, VisionProvider):
    key_provider_slug = "gemini"
    key_provider_name = "Gemini"

    def __init__(self, api_key: str, model: str = "gemini-3.8-flash",
                 extra_keys: list[str] | None = None):
        # Spare keys to fall back to (see SpareKeysMixin). A 429 waits as
        # asked and retries the same key before a spare; a refused key is
        # marked bad and the owner is told in the inbox.
        self._init_keys(api_key, extra_keys)
        # Each client carries its own key, so two providers never share one.
        self.client = self._make_client(api_key)
        self.model = model
        self._config = genai_types.GenerateContentConfig(
            response_mime_type="application/json")
        self._health_ok: bool | None = None
        self._health_ts: float = 0.0

    def _make_client(self, key: str):
        # The SDK waits forever unless told otherwise, and a stalled
        # connection would hold the scan that asked open with it.
        return genai.Client(
            api_key=key,
            http_options=genai_types.HttpOptions(timeout=_REQUEST_TIMEOUT_MS))

    def _report_rejected_key(self, key: str, has_spare: bool) -> None:
        _raise_key_rejected_item(key, has_spare)

    async def _gen(self, parts):
        """Call the model and record the tokens it reports (Pantry Raider)."""
        async def generate(client):
            return await client.aio.models.generate_content(
                model=self.model, contents=parts, config=self._config)

        response = await self._call_with_spare_keys(generate, key_error_kind,
                                                    wait_for=rate_limit_wait)
        try:
            from ..services import usage
            usage.record_response("gemini", response)
        except Exception:
            pass
        return response

    async def analyze_food(self, image_data: bytes, mime_type: str) -> AnalysisResult:
        image_part = _image_part(image_data, mime_type)
        response = await self._gen([_FOOD_PROMPT, image_part])
        raw = response.text
        data = parse_json_response(raw)
        item = _parse_item(data, default_confidence=0.8)
        return AnalysisResult(items=[item], image_type="food", raw_response=raw)

    async def analyze_receipt(self, image_data: bytes, mime_type: str) -> AnalysisResult:
        image_part = _image_part(image_data, mime_type)
        response = await self._gen([_RECEIPT_PROMPT, image_part])
        raw = response.text
        data = parse_json_response(raw)
        return _parse_receipt(data, default_confidence=0.8, raw=raw)

    async def extract_receipt_prices(self, image_data: bytes,
                                     mime_type: str) -> str | None:
        from ..services.receipt import build_prices_prompt
        image_part = _image_part(image_data, mime_type)
        response = await self._gen([build_prices_prompt(), image_part])
        return response.text

    async def enrich_product(self, info: dict) -> dict | None:
        prompt = _ENRICH_PROMPT.format(info=json.dumps(info, ensure_ascii=False))
        response = await self._gen([prompt])
        return parse_json_response(response.text)

    async def identify_barcode(self, barcode: str) -> dict | None:
        from .base import BARCODE_IDENTIFY_PROMPT
        response = await self._gen([BARCODE_IDENTIFY_PROMPT.format(barcode=barcode)])
        return parse_json_response(response.text)

    async def extract_recipe(self, image_data: bytes | None = None,
                             mime_type: str | None = None,
                             page_text: str | None = None) -> dict | None:
        if image_data is not None:
            parts = [_RECIPE_PROMPT.format(source="photo (recipe card, cookbook page, or handwritten note)"),
                     _image_part(image_data, mime_type)]
        else:
            prompt = _RECIPE_PROMPT.format(source="webpage text below")
            parts = [f"{prompt}\n\n--- PAGE TEXT ---\n{page_text}"]
        response = await self._gen(parts)
        return parse_json_response(response.text)

    async def generate_recipe(self, name: str, extra_instructions: str = "") -> dict | None:
        prompt = _GENERATE_RECIPE_PROMPT.format(name=name)
        if extra_instructions.strip():
            prompt += "\n\nAdditional instructions from the user (follow these):\n" + extra_instructions.strip() + "\n"
        response = await self._gen([prompt])
        return parse_json_response(response.text)

    async def optimize_recipe(self, recipe: dict) -> dict | None:
        prompt = _OPTIMIZE_RECIPE_PROMPT.format(recipe=format_recipe_for_prompt(recipe))
        response = await self._gen([prompt])
        return parse_json_response(response.text)

    async def parse_ingredients(self, lines: list[str]) -> list[dict] | None:
        prompt = _PARSE_INGREDIENTS_PROMPT.format(lines=format_ingredient_lines(lines))
        response = await self._gen([prompt])
        return parse_json_response(response.text).get("ingredients", [])

    async def estimate_nutrition(self, name: str, servings: float = 1.0) -> dict | None:
        from .base import NUTRITION_PROMPT, nutrition_fields
        response = await self._gen(
            [NUTRITION_PROMPT.format(name=name, servings=servings)])
        return nutrition_fields(parse_json_response(response.text))

    async def suggest_from_inventory(self, items: list[str], limit: int = 8,
                                      preferences: str = "") -> list[dict] | None:
        pref_block = f"\nMy food preferences / restrictions:\n{preferences}\n" if preferences.strip() else ""
        prompt = _SUGGEST_INVENTORY_PROMPT.format(
            items="\n".join(f"- {i}" for i in items), limit=limit,
            preferences_block=pref_block)
        response = await self._gen([prompt])
        return parse_json_response(response.text).get("suggestions", [])

    async def health_check(self) -> bool:
        # Metadata lookup, not a billed generation; cached to keep /health cheap.
        now = time.monotonic()
        if self._health_ok is not None and now - self._health_ts < _HEALTH_CACHE_TTL:
            return self._health_ok
        try:
            await self.client.aio.models.get(model=self.model)
            self._health_ok = True
        except Exception:
            self._health_ok = False
        self._health_ts = now
        return self._health_ok
