"""Copy buttons work on a page opened over plain http.

Most kitchens open the app at http://<address>:9284, where the browser
offers no navigator.clipboard. A script that calls it unguarded throws and
the button does nothing, so every script that copies must either go through
copyText (setup/helpers.js) or carry the document.execCommand fallback and
check what it returns.
"""
import re
from pathlib import Path

JS = Path(__file__).parent.parent / "service" / "app" / "static" / "js"
_OWN = [p for p in JS.rglob("*.js") if "vendor" not in p.parts]


def test_every_clipboard_write_has_the_plain_http_fallback():
    for path in _OWN:
        text = path.read_text()
        if "navigator.clipboard.writeText" not in text:
            continue
        assert "execCommand" in text, f"{path.name} copies with no fallback"


def test_no_copy_ignores_what_exec_command_returns():
    bare = re.compile(r"^\s*(try\s*\{\s*)?document\.execCommand\(\s*[\"']copy[\"']\s*\)", re.M)
    for path in _OWN:
        assert not bare.search(path.read_text()), (
            f"{path.name} calls execCommand('copy') and ignores the result")
