"""The API reference at /docs, drawn from the app's own routes.

FastAPI's built-in pages load their scripts from a CDN, which this app's
Content-Security-Policy refuses and an offline kitchen cannot reach, so they
were blank. This page needs no script at all: it lists every operation in
the OpenAPI description (still served at /openapi.json) grouped by area.
/redoc answers with the same page.

Access is unchanged: services/access.py treats /docs, /redoc and
/openapi.json as admin pages once a password is set.
"""
from __future__ import annotations

import re
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter(include_in_schema=False)

_METHODS = ("get", "post", "put", "patch", "delete")
_UNTAGGED = "other"
# Pages a browser opens, which nobody scripts against.
_PAGE_PREFIXES = ("/ui", "/screen/", "/setup/wizard")
# Tracker ids in docstrings mean nothing to the reader of this page.
_TRACKER_ID = re.compile(r"\s*\((?:[^()]*?\b)?FoodAssistant-[\w.]+[^()]*\)")


def _is_page(path: str, op: dict) -> bool:
    if path == "/" or path.startswith(_PAGE_PREFIXES):
        return True
    kinds = set()
    for answer in (op.get("responses") or {}).values():
        kinds.update((answer.get("content") or {}).keys())
    return kinds == {"text/html"}


def _first_paragraph(text: str) -> str:
    """The opening paragraph of a docstring, on one line."""
    lines: list[str] = []
    for line in (text or "").strip().splitlines():
        if not line.strip():
            break
        lines.append(line.strip())
    return " ".join(lines)


def operations(schema: dict) -> dict[str, list[dict]]:
    """Every operation in an OpenAPI description, by its first tag."""
    groups: dict[str, list[dict]] = {}
    for path, item in sorted((schema.get("paths") or {}).items()):
        for method in _METHODS:
            op = item.get(method)
            if not isinstance(op, dict) or _is_page(path, op):
                continue
            tag = (op.get("tags") or [_UNTAGGED])[0]
            groups.setdefault(tag, []).append({
                "method": method.upper(), "path": path,
                "text": _TRACKER_ID.sub("", _first_paragraph(op.get("description") or "")
                                        or op.get("summary") or ""),
            })
    return dict(sorted(groups.items()))


def _area_name(tag: str) -> str:
    return tag.replace("-", " ").capitalize()


def render(schema: dict) -> str:
    groups = operations(schema)
    info = schema.get("info") or {}
    title = escape(f"{info.get('title', 'API')} API Reference")
    out = [
        "<!doctype html><html lang=\"en\" data-bs-theme=\"dark\"><head>",
        "<meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
        f"<title>{title}</title>",
        "<link rel=\"stylesheet\" href=\"static/vendor/bootstrap.min.css\">",
        "</head><body><main class=\"container py-4\">",
        f"<h1 class=\"h3\">{title}</h1>",
        f"<p class=\"text-secondary\">Version {escape(str(info.get('version', '')))}. "
        "A script, Home Assistant or another device sends a key in the "
        "<code>X-API-Key</code> header; keys are made in Settings, Security. "
        "The machine-readable description is at "
        "<a href=\"openapi.json\">openapi.json</a>.</p>",
        "<nav aria-label=\"Areas\"><p>",
        " &middot; ".join(f"<a href=\"#{escape(tag)}\">{escape(_area_name(tag))}</a>"
                          for tag in groups),
        "</p></nav>",
    ]
    for tag, ops in groups.items():
        out.append(f"<h2 class=\"h5 mt-4\" id=\"{escape(tag)}\">{escape(_area_name(tag))}</h2>")
        out.append("<table class=\"table table-sm align-middle\"><thead><tr>"
                   "<th scope=\"col\">Method</th><th scope=\"col\">Path</th>"
                   "<th scope=\"col\">Description</th></tr></thead><tbody>")
        for op in ops:
            out.append(f"<tr><td><code>{op['method']}</code></td>"
                       f"<td><code>{escape(op['path'])}</code></td>"
                       f"<td>{escape(op['text'])}</td></tr>")
        out.append("</tbody></table>")
    out.append("</main></body></html>")
    return "".join(out)


@router.get("/docs", response_class=HTMLResponse)
async def api_reference(request: Request):
    return HTMLResponse(render(request.app.openapi()))


@router.get("/redoc")
async def api_reference_alias():
    return RedirectResponse("docs", status_code=307)
