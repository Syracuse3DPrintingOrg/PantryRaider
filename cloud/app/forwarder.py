"""The upstream side of the AI proxy.

The proxy endpoint owns entitlement checks, quota gates, and ledger writes;
this module owns only the call to the actual LLM provider. Production runs
GeminiForwarder (Gemini 3.8 Flash over the plain REST API, no SDK); tests
and local dev use StubForwarder. CLOUD_AI_FORWARDER selects which.

Hard rule for every implementation: image bytes are held in memory for the
duration of the upstream call and discarded. They are never written to the
database, logs, or disk.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx

from .config import settings


@dataclass
class ForwardResult:
    """What a forwarder returns: the provider's response payload and the
    tokens the provider's response reported (charged to the account)."""

    result: dict
    tokens: int


class ForwarderError(Exception):
    """An upstream failure, carrying the HTTP status and structured detail
    the proxy endpoint returns to the install. Detail bodies must never
    contain the upstream API key or raw upstream response text."""

    def __init__(self, status: int, detail: dict):
        self.status = status
        self.detail = detail
        super().__init__(detail.get("error", "upstream_error"))


class AIForwarder(ABC):
    @abstractmethod
    async def forward(self, kind: str, image_data: bytes | None,
                      mime_type: str, text: str) -> ForwardResult:
        """Run one proxied AI task.

        kind is 'food', 'receipt', 'enrich', or 'enrich_batch' (the proxy's
        task kinds), or 'recipe' (the portal upload's formatting step); image
        tasks carry the bytes and mime type, enrichment carries text (a JSON
        list of items for enrich_batch). Implementations must not persist the
        image anywhere."""


class StubForwarder(AIForwarder):
    """Deterministic forwarder for tests and local development."""

    # A nominal charge so the ledger, quota gate, and 402 path exercise end
    # to end without an upstream call.
    STUB_TOKENS = 1000

    async def forward(self, kind: str, image_data: bytes | None,
                      mime_type: str, text: str) -> ForwardResult:
        if kind == "recipe":
            # A deterministic, well-formed recipe draft so the portal upload
            # path (and its tests) exercise end to end without an upstream
            # call. Real formatting happens only under the gemini forwarder.
            return ForwardResult(
                result={"text": json.dumps({
                    "title": "Shared Recipe",
                    "ingredients": ["1 cup flour", "2 eggs", "1 pinch salt"],
                    "steps": ["Mix the ingredients.", "Bake until golden."],
                })},
                tokens=self.STUB_TOKENS,
            )
        return ForwardResult(
            result={
                "stub": True,
                "kind": kind,
                "items": [],
                "note": "AI forwarding is not wired up yet.",
            },
            tokens=self.STUB_TOKENS,
        )


# The food, receipt and enrich prompts are verbatim copies of the app's own
# (_FOOD_PROMPT, _RECEIPT_PROMPT and _ENRICH_PROMPT in
# service/app/providers/gemini.py), so a Forager scan asks for exactly the JSON
# a direct Gemini scan asks for and the app reads both replies the same way.
# They are copies, not imports, because this service shares nothing with the
# app at import time. Change them together with the app's, never on their own;
# tests/test_forwarder_prompts.py compares them with the app's file.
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

# A template: the product data fills {info} (see GeminiForwarder._prompt),
# which is why the braces of its JSON example are doubled.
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

# Forager's own task, not a copy of an app prompt: the shelf-life estimates
# for a whole receipt in one call, where the app used to send one enrich call
# per line. Also a template: the app's JSON list of lines fills {items}. Every
# answer carries its line's index, so the app can match it back even when the
# model skips or reorders a line, and storage_type and shelf_life_days keep
# the enrich prompt's names and wording, so the app reads each answer the way
# it reads an enrich reply.
_ENRICH_BATCH_PROMPT = """
You are estimating how long groceries keep, for a home food inventory.
Each entry below is one grocery item, with an index, a name, and possibly a brand and a category:

{items}

Use your knowledge of each product. Return a JSON object with this exact shape, with one entry per item:
{{
  "items": [
    {{"index": 1, "storage_type": "refrigerated | frozen | room_temp | dry", "shelf_life_days": 7}}
  ]
}}
Copy each item's index into its entry. storage_type is where it is kept before opening: frozen for anything sold frozen, ice cream included; refrigerated for anything sold chilled, like milk, eggs, butter, yogurt and fresh meat; room_temp only for the few foods kept out on a counter, like bananas, tomatoes, avocados, bread and whole garlic; dry for everything else that keeps at room temperature, like oils, canned and boxed food, snacks, spices, onions, potatoes and unchilled drinks.
shelf_life_days is a realistic integer estimate of days from purchase until best-by for that storage.
Return ONLY valid JSON. No markdown, no explanation.
""".strip()

_PROMPTS = {
    "food": _FOOD_PROMPT,
    "receipt": _RECEIPT_PROMPT,
    "enrich": _ENRICH_PROMPT,
    "enrich_batch": _ENRICH_BATCH_PROMPT,
    # Forager's own task (the portal upload's formatting step), not a copy of
    # an app prompt. Its reply is handed back as plain text for
    # recipe_format.parse_recipe_draft.
    "recipe": (
        "A home cook is sharing a recipe. Reformat it into clean, consistent "
        "text. Extract only what is already present: do not add, remove, "
        "substitute, or change any ingredient, quantity, or technique. Fix only "
        "wording, spelling, and layout for clarity, keeping every quantity and "
        "instruction exactly as written. Reply with JSON only, no prose and no "
        "code fence, of the form {\"title\": string, \"ingredients\": [string], "
        "\"steps\": [string]}. Put each ingredient (with its quantity) as one "
        "list item and each instruction as one step. If a part is unreadable or "
        "missing, leave it out rather than inventing it."
    ),
}

# The kinds whose reply is one of the app's JSON shapes: Gemini is asked for
# JSON outright, and the parsed fields ride back alongside the text (see
# _reply_result).
_JSON_KINDS = frozenset({"food", "receipt", "enrich", "enrich_batch"})

# The kinds whose prompt is a template the request's text fills, and the slot
# it fills. The other kinds get their text appended.
_TEMPLATE_SLOTS = {"enrich": "info", "enrich_batch": "items"}

# Output limits per kind, as (maxOutputTokens, thinkingBudget). The cap bounds
# what one call can cost. Gemini counts its thinking toward that cap (a hard
# cutoff that includes thought tokens), so each kind also keeps thinking well
# inside it: a model left to think freely can spend the whole cap before
# writing a word, and the answer comes back cut off. What is left over is many
# times the size of a real answer.
#
# How thinking is limited depends on the model family (see _thinking_config).
# The Gemini 2.5 line takes the token budget below. Gemini 3 and later take a
# thinking level instead: Google keeps thinkingBudget there only for backward
# compatibility, and sending both fields in one request is a 400. Models from
# before thinking, such as gemini-2.0-flash, refuse any thinkingConfig with a
# 400, so they get none.
#
# An enrich_batch answer is about 30 tokens per item, and the proxy takes at
# most 30 items per batch (routers/ai.py MAX_BATCH_ITEMS), so a full batch
# answers in around 900 tokens.
_OUTPUT_LIMITS = {
    "food": (2048, 1024),
    "receipt": (8192, 2048),
    "enrich": (1024, 512),
    "enrich_batch": (4096, 1024),
    "recipe": (8192, 2048),
}

# The thinking level for Gemini 3 and later. Every proxy task is extraction
# or formatting, so "low" is plenty, and gemini-3.8-flash (the default)
# accepts low, medium and high; it rejects "minimal" with an error.
_THINKING_LEVEL = "low"

# Model ids that predate thinking: no thinkingConfig at all.
_NO_THINKING_PREFIXES = ("gemini-1.", "gemini-2.0")

# One code fence around the whole reply, stripped the way the app strips it
# (parse_json_response in service/app/providers/base.py).
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def _thinking_config(model: str, kind: str) -> dict | None:
    """The thinkingConfig that keeps thinking inside the output cap for this
    model, or None for a model that does not think."""
    name = (model or "").strip().lower()
    if name.startswith("models/"):
        name = name[len("models/"):]
    if name.startswith(_NO_THINKING_PREFIXES):
        return None
    if name.startswith("gemini-2.5"):
        return {"thinkingBudget": _OUTPUT_LIMITS[kind][1]}
    # Gemini 3, 4 and the -latest aliases, which point at current models.
    return {"thinkingLevel": _THINKING_LEVEL}


def _generation_config(kind: str, model: str = "") -> dict:
    """The generationConfig for one task kind on one model."""
    config: dict = {"maxOutputTokens": _OUTPUT_LIMITS[kind][0]}
    thinking = _thinking_config(model, kind)
    if thinking is not None:
        config["thinkingConfig"] = thinking
    if kind in _JSON_KINDS:
        config["responseMimeType"] = "application/json"
    return config


def _parse_reply(reply: str):
    """The reply's JSON value, or None when it is not JSON.

    Also None when the value holds NaN or an out-of-range number (json reads
    1e999 as infinity), or a string with half of a surrogate pair ("\\ud800"
    decodes to one, and UTF-8 cannot encode it): the proxy answers in strict
    UTF-8 JSON, which cannot carry those, and the app still gets the reply as
    text. The check renders the value the way the response will."""
    body = reply.strip()
    fenced = _FENCE_RE.match(body)
    if fenced:
        body = fenced.group(1)
    try:
        value = json.loads(body)
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        return None
    return value


def _reply_result(kind: str, reply: str) -> dict:
    """The result payload for one model reply.

    It always carries the reply as "text", which the app parses itself. For
    the JSON kinds the parsed fields ride along at the top level as well,
    because app releases from before that change read the fields directly
    and never look at "text"; a receipt that comes back as a bare list is
    wrapped as {"items": [...]}, the shape those releases expect."""
    if kind in _JSON_KINDS:
        parsed = _parse_reply(reply)
        if isinstance(parsed, dict):
            return {**parsed, "text": reply}
        if isinstance(parsed, list) and kind == "receipt":
            return {"items": parsed, "text": reply}
    return {"text": reply}


_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


class GeminiForwarder(AIForwarder):
    """Forwards proxy tasks to the Gemini REST API (generateContent).

    Plain httpx against v1beta, no Google SDK. The API key travels only in
    the x-goog-api-key request header, never in the URL or any error body.
    Token counts come from the response's usageMetadata (prompt plus
    candidates), so the ledger records what Google actually charged.

    The result is the reply text as {"text": ...}; for the food, receipt,
    enrich and enrich_batch kinds, whose reply Gemini is asked to give as
    JSON, the parsed fields come back beside it (see _reply_result).
    """

    def __init__(self, api_key: str, model: str = "gemini-3.8-flash",
                 timeout: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._api_key = api_key
        self._model = model
        self._timeout = timeout
        self._transport = transport  # tests inject a MockTransport

    async def forward(self, kind: str, image_data: bytes | None,
                      mime_type: str, text: str) -> ForwardResult:
        if not self._api_key:
            raise ForwarderError(503, {
                "error": "upstream_unconfigured",
                "message": "The AI service is not configured yet. "
                           "Try again later.",
            })
        # An unknown kind is treated as enrichment, the same fallback the
        # prompt has always had.
        task = kind if kind in _PROMPTS else "enrich"
        parts: list[dict] = [{"text": self._prompt(task, text)}]
        if image_data is not None:
            parts.append({"inline_data": {
                "mime_type": mime_type or "image/jpeg",
                "data": base64.b64encode(image_data).decode("ascii"),
            }})
        url = f"{_GEMINI_BASE}/models/{self._model}:generateContent"
        request = {
            "headers": {"x-goog-api-key": self._api_key},
            "json": {"contents": [{"parts": parts}],
                     "generationConfig": _generation_config(task, self._model)},
            "timeout": self._timeout,
        }
        try:
            if self._transport is not None:
                # Tests hand in a mock transport; that client is theirs alone.
                async with httpx.AsyncClient(transport=self._transport) as client:
                    resp = await client.post(url, **request)
            else:
                resp = await _upstream_client().post(url, **request)
        except httpx.TimeoutException:
            raise ForwarderError(504, {
                "error": "upstream_timeout",
                "message": "The AI service took too long to answer. "
                           "Try again.",
            })
        except httpx.HTTPError:
            raise ForwarderError(502, {
                "error": "upstream_unreachable",
                "message": "The AI service could not be reached. Try again.",
            })

        if resp.status_code == 429:
            raise ForwarderError(429, {
                "error": "upstream_rate_limited",
                "message": "The AI service is busy. Try again in a minute.",
            })
        if resp.status_code != 200:
            # Deliberately no upstream body in the detail: it is not useful
            # to the install and must never echo credentials.
            raise ForwarderError(502, {
                "error": "upstream_error",
                "upstream_status": resp.status_code,
                "message": "The AI service returned an error. Try again.",
            })

        try:
            payload = resp.json()
            candidates = payload.get("candidates") or []
            # A part marked "thought" is the model's reasoning, not the
            # answer. Gemini sends those only when asked (includeThoughts),
            # which this request never does, but they never belong in a reply.
            text_out = "".join(
                p.get("text", "")
                for p in ((candidates[0].get("content") or {}).get("parts") or [])
                if not p.get("thought")
            ) if candidates else ""
        except (ValueError, AttributeError, IndexError, TypeError):
            raise ForwarderError(502, {
                "error": "upstream_error",
                "message": "The AI service sent an unreadable response. "
                           "Try again.",
            })

        # Thinking tokens bill at the output rate, so they count toward the
        # plan quota and the spend estimate like the answer does.
        meta = payload.get("usageMetadata") or {}
        tokens = int(meta.get("promptTokenCount") or 0) + \
            int(meta.get("candidatesTokenCount") or 0) + \
            int(meta.get("thoughtsTokenCount") or 0)
        if not tokens:
            tokens = int(meta.get("totalTokenCount") or 0)
        return ForwardResult(result=_reply_result(task, text_out), tokens=tokens)

    @staticmethod
    def _prompt(kind: str, text: str) -> str:
        """The task prompt carrying the request's text. Enrichment puts the
        product data in the prompt's {info} slot, where the app's own Gemini
        provider puts it, and a batch puts its list of items in {items}; the
        other kinds get their text appended."""
        if kind not in _PROMPTS:
            kind = "enrich"
        slot = _TEMPLATE_SLOTS.get(kind)
        if slot:
            return _PROMPTS[kind].format(**{slot: text})
        prompt = _PROMPTS[kind]
        if text:
            prompt = f"{prompt}\n\n{text}"
        return prompt


_stub = StubForwarder()

# One upstream client for the process, so calls reuse its TLS context and its
# kept-alive connections to Google. A client per call rebuilt the SSL context
# (loading the CA bundle) and a fresh connection pool every time, on the event
# loop, which under load was most of what held the loop up. The client belongs
# to the loop it was made on; a new loop (a test client, a restart) gets its
# own. No connection cap: the proxy already limits calls per kitchen, and a
# cap here would turn a busy minute into pool timeouts.
_shared: dict = {"client": None, "loop": None}


def _upstream_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _shared["client"]
    if client is None or client.is_closed or _shared["loop"] is not loop:
        client = httpx.AsyncClient(limits=httpx.Limits(
            max_connections=None, max_keepalive_connections=20))
        _shared["client"], _shared["loop"] = client, loop
    return client


def get_forwarder() -> AIForwarder:
    """The forwarder CLOUD_AI_FORWARDER selects: gemini in production,
    stub everywhere else."""
    if settings.ai_forwarder == "gemini":
        return GeminiForwarder(api_key=settings.gemini_api_key,
                               model=settings.gemini_model,
                               timeout=settings.forward_timeout_seconds)
    return _stub
