"""Zotero JavaScript execution bridge.

Two transport modes (auto-selected):
1. HTTP mode (preferred): POST to /cli-bridge/eval on Zotero's HTTP server.
   Zero UI, instant response, returns structured data.
   The endpoint is registered automatically by the CLI Bridge Zotero plugin.

2. AppleScript mode (deprecated, macOS-only fallback): GUI automation of
   Zotero's "Run JavaScript" dialog. Used only when the plugin is not
   installed and the platform is macOS.

Requirements: Zotero 7+ running with the CLI Bridge plugin installed.
              Install via: zotero-cli app install-plugin

Usage::

    # Preferred: explicit port from runtime discovery
    bridge = JSBridgeClient(port=runtime.environment.port)
    bridge.search_fulltext("NAFLD", library_id=1)

    # Backward-compatible: uses default port 23119
    from cli_anything.zotero.core.jsbridge import execute_js
    execute_js("return Zotero.version")
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import warnings
from typing import Any

_DEFAULT_PORT = 23119

_LOCALE = os.environ.get("ZOTERO_LOCALE", "en")


def _js(value: Any) -> str:
    """Render a Python value as a JavaScript literal (via JSON).

    Safer than hand-escaping quotes: backslashes, newlines and quotes in
    tags, field values or note HTML cannot break out of the string. U+2028 and
    U+2029 are escaped because older JS engines reject them in string literals.
    """
    return (
        json.dumps(value, ensure_ascii=False)
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )

_MENU_PATHS = {
    "en": 'click menu item "Run JavaScript" of menu "Developer" of menu item "Developer" of menu "Tools" of menu bar 1',
    "zh": 'click menu item "Run JavaScript" of menu "开发者" of menu item "开发者" of menu "工具" of menu bar 1',
}

# Registration JS — adds the /cli-bridge/eval HTTP endpoint to Zotero
_REGISTER_JS = (
    "var ep = function() {}; "
    "ep.prototype = {supportedMethods: ['POST'], supportedDataTypes: ['text/plain'], "
    "permitBookmarklet: false, "
    "init: async function(options) { "
    "try { var result = await eval('(async () => {' + options.data + '})()'); "
    "return [200, 'application/json', JSON.stringify(result)]; "
    "} catch(e) { return [500, 'application/json', JSON.stringify({error: e.message})]; } "
    "}}; "
    "Zotero.Server.Endpoints['/cli-bridge/eval'] = ep; "
    "return 'registered';"
)


# ── Private transport helpers ────────────────────────────────────────

def _check_applescript_platform() -> None:
    if sys.platform != "darwin":
        raise RuntimeError(
            "AppleScript is not available on this platform. "
            "Install the CLI Bridge plugin: zotero-cli app install-plugin"
        )


def _bridge_url(port: int) -> str:
    return f"http://localhost:{port}/cli-bridge/eval"


def _bridge_endpoint_active(port: int) -> bool:
    try:
        req = urllib.request.Request(
            _bridge_url(port),
            data=b"return 'ping';",
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _format_bridge_error(err: Any) -> str:
    """Normalize bridge/plugin error payloads into a non-empty string."""
    if err is None:
        return "unknown bridge error"
    if isinstance(err, str):
        text = err.strip()
        return text or "unknown bridge error"
    if isinstance(err, dict):
        for key in ("error", "message", "raw", "name"):
            value = err.get(key)
            if value:
                return str(value)
        try:
            dumped = json.dumps(err, ensure_ascii=False)
        except Exception:
            dumped = str(err)
        return dumped if dumped and dumped != "{}" else "unknown bridge error"
    return str(err)


def _execute_http(code: str, *, port: int, timeout: int = 30) -> dict:
    try:
        req = urllib.request.Request(
            _bridge_url(port),
            data=code.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = body
            return {"ok": True, "data": data, "error": None}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(body)
        except json.JSONDecodeError:
            return {"ok": False, "data": None, "error": body or f"HTTP {e.code}"}
        # Plugin may return {error, name, stack, raw} — keep structured fields
        message = _format_bridge_error(err if isinstance(err, dict) else {"error": err})
        payload: dict[str, Any] = {"ok": False, "data": None, "error": message}
        if isinstance(err, dict):
            if err.get("name"):
                payload["error_name"] = err.get("name")
            if err.get("stack"):
                payload["error_stack"] = err.get("stack")
            if err.get("raw") and err.get("raw") != message:
                payload["error_raw"] = err.get("raw")
        return payload
    except TimeoutError as e:
        return {"ok": False, "data": None, "error": f"timed out: {e}"}
    except Exception as e:
        # urllib timeout often surfaces as URLError/timeout subclass
        msg = str(e)
        if "timed out" in msg.lower() or "timeout" in msg.lower():
            return {"ok": False, "data": None, "error": f"timed out: {msg}"}
        return {"ok": False, "data": None, "error": msg}


def _execute_applescript(code: str, *, wait_seconds: int = 3, capture: bool = True) -> dict:
    _check_applescript_platform()

    temp_dir: str | None = None
    result_file: str | None = None
    try:
        if capture:
            temp_dir = tempfile.mkdtemp(prefix="zotero-cli-js-")
            try:
                os.chmod(temp_dir, 0o700)
            except OSError:
                pass
            result_file = os.path.join(temp_dir, "result.json")
            js_code = _inject_result_capture(code, result_file)
        else:
            js_code = code

        menu_click = _MENU_PATHS.get(_LOCALE, _MENU_PATHS["en"])

        applescript = f'''
on run argv
    set jsPayload to item 1 of argv
    tell application "Zotero" to activate
    delay 0.5
    -- Close any existing Run JavaScript window first
    tell application "System Events"
        tell process "zotero"
            set winNames to name of every window
            repeat with w in winNames
                if w contains "JavaScript" or w contains "javascript" then
                    keystroke "w" using command down
                    delay 0.3
                end if
            end repeat
        end tell
    end tell
    delay 0.3
    tell application "System Events"
        tell process "zotero"
            {menu_click}
        end tell
    end tell
    delay 1.5
    tell application "System Events"
        keystroke "a" using command down
        delay 0.3
        set the clipboard to jsPayload
        keystroke "v" using command down
        delay 0.5
        keystroke "r" using command down
    end tell
    delay {int(wait_seconds)}
    tell application "System Events"
        tell process "zotero"
            keystroke "w" using command down
        end tell
    end tell
end run
'''
        subprocess.run(
            ["osascript", "-e", applescript, js_code],
            capture_output=True, text=True, timeout=int(wait_seconds) + 15,
        )
        if capture and result_file is not None:
            return _read_result(result_file)
        return {"ok": True, "error": None}
    except subprocess.TimeoutExpired:
        return {"ok": False, "data": None, "error": "AppleScript timed out"}
    except Exception as e:
        return {"ok": False, "data": None, "error": str(e)}
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _inject_result_capture(code: str, result_file: str) -> str:
    return (
        f"var __r = await (async () => {{ {code} }})(); "
        f"await Zotero.File.putContentsAsync({_js(result_file)}, JSON.stringify(__r)); "
        f"return __r;"
    )


def _read_result(result_file: str) -> dict:
    try:
        with open(result_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {"ok": True, "data": data, "error": None}
    except FileNotFoundError:
        return {"ok": True, "data": None, "error": None}
    except json.JSONDecodeError:
        try:
            with open(result_file, "r", encoding="utf-8") as f:
                raw = f.read()
            return {"ok": True, "data": raw, "error": None}
        except Exception as e:
            return {"ok": True, "data": None, "error": f"JSON decode error: {e}"}


# ── Client class ─────────────────────────────────────────────────────

class JSBridgeClient:
    """A JS Bridge client bound to a specific Zotero HTTP port.

    All JS Bridge operations go through ``execute_js``, which uses the port
    established at construction time.  This ensures Connector, Local API,
    and JS Bridge always talk to the same Zotero instance.
    """

    def __init__(self, port: int = _DEFAULT_PORT) -> None:
        self.port = port

    # ── Core ──────────────────────────────────────────────────────

    def bridge_endpoint_active(self) -> bool:
        return _bridge_endpoint_active(self.port)

    def ensure_bridge(self) -> dict:
        if self.bridge_endpoint_active():
            return {"ok": True, "data": "HTTP bridge already active", "error": None}

        if sys.platform == "darwin":
            warnings.warn(
                "AppleScript bridge registration is deprecated. "
                "Install the CLI Bridge plugin instead: "
                "zotero-cli app install-plugin",
                DeprecationWarning,
                stacklevel=2,
            )
            _execute_applescript(_REGISTER_JS, wait_seconds=4, capture=True)
            if self.bridge_endpoint_active():
                return {"ok": True, "data": "HTTP bridge registered via AppleScript (deprecated)", "error": None}
            return {"ok": False, "data": None, "error": "Failed to register HTTP bridge"}

        return {
            "ok": False,
            "data": None,
            "error": (
                "JS Bridge endpoint not available. "
                "Install the CLI Bridge plugin: zotero-cli app install-plugin, "
                "then restart Zotero."
            ),
        }

    def execute_js(self, code: str, *, wait_seconds: int = 3, capture: bool = True) -> dict:
        """Execute JavaScript in Zotero via HTTP bridge (or AppleScript fallback)."""
        if self.bridge_endpoint_active():
            return _execute_http(code, port=self.port, timeout=max(wait_seconds, 10))

        reg = self.ensure_bridge()
        if reg["ok"] and self.bridge_endpoint_active():
            return _execute_http(code, port=self.port, timeout=max(wait_seconds, 10))

        if sys.platform == "darwin":
            return _execute_applescript(code, wait_seconds=wait_seconds, capture=capture)

        return reg

    def execute_js_http_required(self, code: str, *, wait_seconds: int = 3) -> dict:
        """Execute JavaScript only through the installed HTTP bridge plugin.

        DOCX zoterify uses this stricter path because GUI fallback cannot safely
        drive Zotero's word-processor integration state.
        """
        if not self.bridge_endpoint_active():
            return {
                "ok": False,
                "data": None,
                "error": (
                    "CLI Bridge endpoint is not active. Run: zotero-cli app install-plugin, "
                    "restart Zotero, then verify with: zotero-cli app plugin-status"
                ),
            }
        return _execute_http(code, port=self.port, timeout=max(wait_seconds, 10))

    # ── Item operations ───────────────────────────────────────────

    def attach_pdf(self, item_key: str, pdf_path: str, *, library_id: int = 1) -> dict:
        abs_path = os.path.abspath(pdf_path)
        if not os.path.isfile(abs_path):
            return {"ok": False, "error": f"File not found: {abs_path}"}
        key_js = _js(str(item_key))
        path_js = _js(abs_path)
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({int(library_id)}, {key_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
            f"var att = await Zotero.Attachments.importFromFile({{file: {path_js}, parentItemID: item.id}}); "
            f"return 'OK: ' + att.key + ' attached to ' + item.getField('title').substring(0,60);"
        )
        return self.execute_js(js, wait_seconds=4)

    def find_pdf(self, item_key: str, *, library_id: int = 1, timeout: int = 30) -> dict:
        key_js = _js(str(item_key))
        lib_js = int(library_id)
        timeout_s = int(timeout)
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({lib_js}, {key_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
            f"var att = await Zotero.Attachments.addAvailablePDF(item); "
            f"return att ? 'FOUND: ' + att.key : 'NOT_FOUND: no PDF available for ' + item.getField('title').substring(0,60);"
        )
        result = self.execute_js(js, wait_seconds=timeout_s)

        if result.get("ok") or (result.get("error") and "timed out" not in str(result.get("error", "")).lower()):
            return result

        check_js = (
            f"var item = Zotero.Items.getByLibraryAndKey({lib_js}, {key_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
            f"var aids = item.getAttachments(); "
            f"for (var id of aids) {{ var a = Zotero.Items.get(id); "
            f"  if (a && a.attachmentContentType === 'application/pdf') "
            f"    return 'FOUND: ' + a.key; }} "
            f"return 'TIMEOUT: PDF lookup timed out after {timeout_s}s and no PDF attachment found yet. "
            f"Zotero may still be downloading — retry shortly or check Zotero manually.';"
        )
        return self.execute_js(check_js, wait_seconds=10)

    def update_item_fields(self, item_key: str, fields_dict: dict[str, str], *, library_id: int = 1) -> dict:
        if not fields_dict:
            return {"ok": False, "error": "No fields provided"}
        # Values travel as JSON literals: quotes, backslashes and newlines survive.
        set_lines = " ".join(
            f"item.setField({_js(str(k))}, {_js(str(v))});" for k, v in fields_dict.items()
        )
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({int(library_id)}, {_js(item_key)}); "
            f"if (!item) {{ return 'ERROR: item ' + {_js(item_key)} + ' not found'; }} "
            f"{set_lines} "
            f"await item.saveTx(); "
            f"return 'OK: updated ' + item.getField('title').substring(0,60);"
        )
        return self.execute_js(js, wait_seconds=4)

    def manage_tags(self, item_key: str, add_tags: list[str], remove_tags: list[str], *, library_id: int = 1) -> dict:
        if not add_tags and not remove_tags:
            return {"ok": False, "error": "No tags to add or remove"}
        tag_lines = "".join(f"item.addTag({_js(t)}); " for t in add_tags)
        tag_lines += "".join(f"item.removeTag({_js(t)}); " for t in remove_tags)
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({int(library_id)}, {_js(item_key)}); "
            f"if (!item) {{ return 'ERROR: item ' + {_js(item_key)} + ' not found'; }} "
            f"{tag_lines}"
            f"await item.saveTx(); "
            f"return 'OK: tags updated for ' + item.getField('title').substring(0,60);"
        )
        return self.execute_js(js, wait_seconds=4)

    def manage_tags_many(self, entries: list[dict], *, library_id: int = 1) -> dict:
        """Add/remove tags on many items in ONE bridge round-trip.

        ``entries`` is a list of ``{"key": str, "add": [str], "remove": [str]}``.
        Each item is saved in its own transaction, so one missing or failing
        item does not roll back the others. ``data`` is a list with one
        ``{"key", "ok", "changed", "title"|"error"}`` per entry, in order.
        """
        payload = [
            {"key": str(e["key"]), "add": list(e.get("add") or []), "remove": list(e.get("remove") or [])}
            for e in entries
        ]
        js = (
            f"var LIB = {int(library_id)}; var entries = {_js(payload)}; var out = []; "
            "for (var e of entries) { try { "
            "  var item = Zotero.Items.getByLibraryAndKey(LIB, e.key); "
            "  if (!item) { out.push({key: e.key, ok: false, error: 'item not found'}); continue; } "
            "  for (var t of e.add) { item.addTag(t); } "
            "  for (var t of e.remove) { item.removeTag(t); } "
            "  var changed = item.hasChanged(); "
            "  if (changed) { await item.saveTx(); } "
            "  out.push({key: e.key, ok: true, changed: changed, "
            "    title: (item.getField('title') || '').substring(0, 60)}); "
            "} catch (err) { out.push({key: e.key, ok: false, error: String((err && err.message) || err)}); } } "
            "return out;"
        )
        # Generous timeout: a few hundred saves can take several seconds.
        return self.execute_js(js, wait_seconds=max(10, len(payload) // 10))

    def item_pdf_summary(self, item_key: str, *, library_id: int = 1) -> dict:
        """``{key, title, DOI, hasPdf}`` for one item, read from the live library.

        ``data`` is null when the item does not exist.
        """
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({int(library_id)}, {_js(item_key)}); "
            "if (!item || !item.isRegularItem()) { return null; } "
            "var hasPdf = item.getAttachments().some(function (id) { "
            "  var a = Zotero.Items.get(id); return a && a.attachmentContentType === 'application/pdf'; }); "
            "return {key: item.key, title: item.getField('title') || '', "
            "  DOI: item.getField('DOI') || '', hasPdf: hasPdf};"
        )
        return self.execute_js(js, wait_seconds=4)

    def add_child_note(self, parent_key: str, note_html: str, *, library_id: int = 1) -> dict:
        """Create a child note under ``parent_key`` without a SQLite lookup.

        Resolving the parent in Zotero itself means an item imported moments
        ago (still only in Zotero's write-ahead log) is found too.
        """
        js = (
            f"var parent = Zotero.Items.getByLibraryAndKey({int(library_id)}, {_js(parent_key)}); "
            f"if (!parent) {{ return {{ok: false, code: 'NOT_FOUND', error: 'parent item not found'}}; }} "
            "if (!parent.isRegularItem()) { return {ok: false, code: 'NOT_REGULAR_ITEM', "
            "  error: 'child notes can only be attached to top-level bibliographic items'}; } "
            f"var note = new Zotero.Item('note'); note.libraryID = {int(library_id)}; "
            f"note.parentItemID = parent.id; note.setNote({_js(note_html)}); "
            "await note.saveTx(); "
            "return {ok: true, key: note.key, itemID: note.id, "
            "  parentItemKey: parent.key, title: (parent.getField('title') || '').substring(0, 60)};"
        )
        return self.execute_js(js, wait_seconds=5)

    def delete_item(self, item_key: str, *, library_id: int = 1, permanent: bool = False) -> dict:
        """Move an item to the trash, or (``permanent=True``) erase it outright.

        The default is the trash, matching what "delete" does in the Zotero UI:
        the item keeps its key, stays recoverable via ``restore_item``, and is
        purged only when the user empties the trash. ``permanent=True`` calls
        ``eraseTx()``, which bypasses the trash and cannot be undone.
        """
        key_js = _js(str(item_key))
        lib_js = int(library_id)
        if permanent:
            js = (
                f"var item = Zotero.Items.getByLibraryAndKey({lib_js}, {key_js}); "
                f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
                f"var title = item.getField('title').substring(0,60); "
                f"await item.eraseTx(); "
                f"return 'ERASED: ' + title;"
            )
            return self.execute_js(js, wait_seconds=4)
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({lib_js}, {key_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
            f"var title = item.getField('title').substring(0,60); "
            f"if (item.deleted) {{ return 'ALREADY_TRASHED: ' + title; }} "
            f"item.deleted = true; "
            f"await item.saveTx(); "
            f"return 'TRASHED: ' + title;"
        )
        return self.execute_js(js, wait_seconds=4)

    def restore_item(self, item_key: str, *, library_id: int = 1) -> dict:
        """Restore a trashed item (the counterpart to a default ``delete``)."""
        key_js = _js(str(item_key))
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({int(library_id)}, {key_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
            f"var title = item.getField('title').substring(0,60); "
            f"if (!item.deleted) {{ return 'NOT_TRASHED: ' + title; }} "
            f"item.deleted = false; "
            f"await item.saveTx(); "
            f"return 'RESTORED: ' + title;"
        )
        return self.execute_js(js, wait_seconds=4)

    def find_duplicates(
        self,
        *,
        limit: int = 50,
        library_id: int = 1,
        year_tolerance: int = 1,
        timeout: int = 60,
    ) -> dict:
        """Find duplicate clusters using public Zotero APIs only.

        Replaces a call to the private ``Zotero.Duplicates._findDuplicates()``,
        which under Zotero 9.0.6 resolves to ``undefined`` without throwing and
        left the CLI reporting ``count: 0`` at exit 0 on a library that had
        duplicates. See ``core/duplicates.py`` for the matching rules.

        Returns the ``result_payload`` shape directly (not a transport envelope);
        callers should use ``results.exit_code_for`` rather than ``emit_js``.
        """
        from cli_anything.zotero.core import duplicates as duplicates_mod

        return duplicates_mod.find_duplicates(
            self,
            library_id=library_id,
            limit=limit,
            year_tolerance=year_tolerance,
            timeout=timeout,
        )

    def get_annotations(self, item_key: str, *, library_id: int = 1) -> dict:
        key_js = _js(str(item_key))
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({int(library_id)}, {key_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {key_js} + ' not found'; }} "
            f"if (item.isAttachment && item.isAttachment()) {{ "
            f"  var parent = Zotero.Items.get(item.parentItemID); "
            f"  if (!parent) {{ return 'ERROR: attachment has no parent item'; }} "
            f"  item = parent; "
            f"}} "
            f"var attIDs = item.getAttachments(); "
            f"var allAnnots = []; "
            f"for (var aid of attIDs) {{ "
            f"  var att = Zotero.Items.get(aid); "
            f"  if (att && att.isPDFAttachment && att.isPDFAttachment()) {{ "
            f"    try {{ var annots = att.getAnnotations(); "
            f"      allAnnots = allAnnots.concat(annots.map(a => ({{type: a.annotationType, "
            f"        text: (a.annotationText || '').substring(0, 200), "
            f"        comment: a.annotationComment || '', color: a.annotationColor || '', "
            f"        page: a.annotationPageLabel || ''}})));  "
            f"    }} catch(e) {{}} "
            f"  }} "
            f"}} "
            f"return {{count: allAnnots.length, annotations: allAnnots}};"
        )
        return self.execute_js(js, wait_seconds=5)

    # ── Import operations ─────────────────────────────────────────

    @staticmethod
    def _build_post_import_js(collection_key: str | None, tags: list[str] | None, library_id: int) -> str:
        parts: list[str] = []
        if collection_key:
            parts.append(
                f"var col = Zotero.Collections.getByLibraryAndKey({int(library_id)}, {_js(str(collection_key))}); "
                "if (col) { item.addToCollection(col.id); }"
            )
        if tags:
            for t in tags:
                parts.append(f"item.addTag({_js(str(t))});")
        if collection_key or tags:
            parts.append("await item.saveTx();")
        return " ".join(parts)

    def import_from_doi(self, doi: str, *, collection_key: str | None = None, tags: list[str] | None = None, library_id: int = 1) -> dict:
        """Import by DOI via Zotero Translate.Search.

        Returns a transport envelope ``{ok, data, error}``. On HTTP success,
        ``data`` is a structured payload::

            {ok, code?, key?, title?, DOI?, source?, error?}

        Callers should inspect ``data.ok`` (application-level), not only transport ``ok``.
        """
        doi_js = _js(str(doi))
        lib_js = int(library_id)
        post_import_js = self._build_post_import_js(collection_key, tags, lib_js)
        js = (
            "try { "
            f"var __doi = {doi_js}; "
            "var translate = new Zotero.Translate.Search(); "
            "translate.setIdentifier({DOI: __doi}); "
            "var translators = await translate.getTranslators(); "
            "if (!translators || !translators.length) { "
            "  return {ok:false, code:'NO_TRANSLATOR', error:'No DOI translators available for ' + __doi, DOI: __doi}; "
            "} "
            "translate.setTranslator(translators); "
            f"var items = await translate.translate({{libraryID: {lib_js}}}); "
            "if (!items || !items.length) { "
            "  return {ok:false, code:'TRANSLATOR_EMPTY', error:'No items returned from any translator for DOI ' + __doi, DOI: __doi}; "
            "} "
            "var item = items[0]; "
            f"{post_import_js} "
            "return {ok:true, code:'IMPORTED', key: item.key, title: item.getField('title'), DOI: item.getField('DOI') || __doi, source:'zotero-translator'}; "
            "} catch (e) { "
            "  return {ok:false, code:'TRANSLATOR_ERROR', error: (e && (e.message || e.toString && e.toString()) || String(e)), "
            "          name: e && e.name || null, stack: e && e.stack ? String(e.stack).slice(0,500) : null}; "
            "}"
        )
        return self.execute_js(js, wait_seconds=45)

    def import_from_pmid(self, pmid: str, *, collection_key: str | None = None, tags: list[str] | None = None, library_id: int = 1) -> dict:
        pmid_js = _js(str(pmid))
        lib_js = int(library_id)
        post_import_js = self._build_post_import_js(collection_key, tags, lib_js)
        js = (
            "try { "
            f"var __pmid = {pmid_js}; "
            "var translate = new Zotero.Translate.Search(); "
            "translate.setIdentifier({PMID: __pmid}); "
            "var translators = await translate.getTranslators(); "
            "if (!translators || !translators.length) { "
            "  return {ok:false, code:'NO_TRANSLATOR', error:'No PMID translators available for ' + __pmid, PMID: __pmid}; "
            "} "
            "translate.setTranslator(translators); "
            f"var items = await translate.translate({{libraryID: {lib_js}}}); "
            "if (!items || !items.length) { "
            "  return {ok:false, code:'TRANSLATOR_EMPTY', error:'No items returned from any translator for PMID ' + __pmid, PMID: __pmid}; "
            "} "
            "var item = items[0]; "
            f"{post_import_js} "
            "return {ok:true, code:'IMPORTED', key: item.key, title: item.getField('title'), DOI: item.getField('DOI') || '', source:'zotero-translator'}; "
            "} catch (e) { "
            "  return {ok:false, code:'TRANSLATOR_ERROR', error: (e && (e.message || e.toString && e.toString()) || String(e)), "
            "          name: e && e.name || null, stack: e && e.stack ? String(e.stack).slice(0,500) : null}; "
            "}"
        )
        return self.execute_js(js, wait_seconds=45)

    def find_items_by_doi(self, doi: str, *, library_id: int = 1, limit: int = 20) -> dict:
        """Search library items by DOI field (via Zotero.Search)."""
        js = (
            "var s = new Zotero.Search(); "
            f"s.libraryID = {int(library_id)}; "
            f"s.addCondition('DOI', 'is', {_js(str(doi))}); "
            "var ids = await s.search(); "
            "var items = await Zotero.Items.getAsync(ids); "
            f"return items.slice(0, {int(limit)}).filter(i => i.isRegularItem()).map(i => ({{"
            "key: i.key, title: i.getField('title'), DOI: i.getField('DOI'), "
            "date: i.getField('date')"
            "}));"
        )
        return self.execute_js(js, wait_seconds=10)

    def list_items_missing_pdf(self, collection_key: str, *, library_id: int = 1) -> dict:
        """Return regular items in a collection that lack a PDF attachment."""
        col_js = _js(str(collection_key))
        js = (
            f"var c = Zotero.Collections.getByLibraryAndKey({int(library_id)}, {col_js}); "
            f"if (!c) {{ return {{ok:false, error:'collection ' + {col_js} + ' not found'}}; }} "
            "var ids = c.getChildItems(true); "
            "var items = ids.map(id => Zotero.Items.get(id)).filter(i => i && i.isRegularItem && i.isRegularItem()); "
            "var missing = []; "
            "for (var item of items) { "
            "  var aids = item.getAttachments(); "
            "  var hasPdf = false; "
            "  for (var aid of aids) { "
            "    var a = Zotero.Items.get(aid); "
            "    if (a && a.attachmentContentType === 'application/pdf') { hasPdf = true; break; } "
            "  } "
            "  if (!hasPdf) { "
            "    missing.push({key: item.key, title: item.getField('title'), DOI: item.getField('DOI') || ''}); "
            "  } "
            "} "
            "return {ok:true, total: items.length, missing: missing, missing_count: missing.length};"
        )
        return self.execute_js(js, wait_seconds=15)

    # ── Search operations ─────────────────────────────────────────

    def search_fulltext(self, query: str, *, limit: int = 10, library_id: int = 1) -> dict:
        js = (
            "var s = new Zotero.Search(); "
            f"s.libraryID = {int(library_id)}; "
            f"s.addCondition('fulltextContent', 'contains', {_js(str(query))}); "
            "var ids = await s.search(); "
            "var items = await Zotero.Items.getAsync(ids); "
            f"return items.slice(0, {int(limit)}).map(i => ({{key: i.key, title: i.getField('title'), date: i.getField('date')}}));"
        )
        return self.execute_js(js, wait_seconds=8)

    def search_annotations(self, query: str = "", *, colors: list[str] | None = None, limit: int = 20, library_id: int = 1) -> dict:
        if query:
            search_cond = f"s.addCondition('annotationText', 'contains', {_js(str(query))});"
        else:
            search_cond = "s.addCondition('itemType', 'is', 'annotation');"

        color_filter = "true"
        if colors:
            color_list = _js([str(c) for c in colors])
            color_filter = f"{color_list}.includes(a.annotationColor)"

        js = (
            f"var s = new Zotero.Search(); s.libraryID = {int(library_id)}; "
            f"{search_cond} "
            "var ids = await s.search(); "
            "var annots = await Zotero.Items.getAsync(ids); "
            f"var filtered = annots.filter(a => {color_filter}); "
            f"return filtered.slice(0, {int(limit)}).map(a => {{ "
            "var parent = Zotero.Items.get(a.parentItemID); "
            "var grandparent = parent ? Zotero.Items.get(parent.parentItemID) : null; "
            "var title = grandparent ? grandparent.getField('title').substring(0,60) : (parent ? parent.getField('title').substring(0,60) : ''); "
            "return {type: a.annotationType, text: (a.annotationText || '').substring(0,200), "
            "comment: a.annotationComment || '', color: a.annotationColor || '', "
            "page: a.annotationPageLabel || '', parentTitle: title}; });"
        )
        return self.execute_js(js, wait_seconds=8)

    # ── Collection operations ─────────────────────────────────────

    def add_to_collection(self, item_key: str, collection_key: str, *, library_id: int = 1) -> dict:
        item_js = _js(str(item_key))
        col_js = _js(str(collection_key))
        lib_js = int(library_id)
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({lib_js}, {item_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {item_js} + ' not found'; }} "
            f"var col = Zotero.Collections.getByLibraryAndKey({lib_js}, {col_js}); "
            f"if (!col) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
            "item.addToCollection(col.id); "
            "await item.saveTx(); "
            "return 'OK: added ' + item.getField('title').substring(0,60) + ' to ' + col.name;"
        )
        return self.execute_js(js, wait_seconds=5)

    def remove_from_collection(self, item_key: str, collection_key: str, *, library_id: int = 1) -> dict:
        item_js = _js(str(item_key))
        col_js = _js(str(collection_key))
        lib_js = int(library_id)
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({lib_js}, {item_js}); "
            f"if (!item) {{ return 'ERROR: item ' + {item_js} + ' not found'; }} "
            f"var col = Zotero.Collections.getByLibraryAndKey({lib_js}, {col_js}); "
            f"if (!col) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
            "item.removeFromCollection(col.id); "
            "await item.saveTx(); "
            "return 'OK: removed ' + item.getField('title').substring(0,50) + ' from ' + col.name;"
        )
        return self.execute_js(js, wait_seconds=4)

    def create_collection(self, name: str, *, parent_key: str | None = None, library_id: int = 1) -> dict:
        lib_js = int(library_id)
        parent_js = ""
        if parent_key:
            parent_js = (
                f"var parent = Zotero.Collections.getByLibraryAndKey({lib_js}, {_js(str(parent_key))}); "
                "if (parent) { col.parentID = parent.id; } "
            )
        js = (
            "var col = new Zotero.Collection(); "
            f"col.name = {_js(str(name))}; "
            f"col.libraryID = {lib_js}; "
            f"{parent_js}"
            "await col.saveTx(); "
            f"return {{key: col.key, id: col.id, name: col.name, libraryID: {lib_js}}};"
        )
        return self.execute_js(js, wait_seconds=4)

    def delete_collection(
        self,
        collection_key: str,
        *,
        delete_items: bool = False,
        library_id: int = 1,
        permanent: bool = False,
    ) -> dict:
        """Move a collection to the trash, or (``permanent=True``) erase it.

        Default is the trash, matching the Zotero UI: Zotero moves the
        collection and all of its subcollections to the trash together.
        ``delete_items`` also trashes the items in the collection and in every
        subcollection rather than leaving them in the library; it is honoured
        on both paths.
        """
        col_js = _js(str(collection_key))
        lib_js = int(library_id)
        if permanent:
            erase = (
                "await col.eraseTx();"
                if delete_items
                else "await col.eraseTx({deleteItems: false});"
            )
            js = (
                f"var col = Zotero.Collections.getByLibraryAndKey({lib_js}, {col_js}); "
                f"if (!col) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
                "var name = col.name; "
                f"{erase} "
                "return 'ERASED: collection ' + name;"
            )
            return self.execute_js(js, wait_seconds=4)
        # Same call the Zotero UI makes (collectionTree.deleteSelection): saving
        # with deleted=true runs Zotero.Collection.trash(), which trashes every
        # subcollection and, with deleteItems, every item at any depth.
        delete_items_js = "true" if delete_items else "false"
        js = (
            f"var col = Zotero.Collections.getByLibraryAndKey({lib_js}, {col_js}); "
            f"if (!col) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
            "var name = col.name; "
            "if (col.deleted) { return 'ALREADY_TRASHED: collection ' + name; } "
            "var subs = col.getDescendents(false, 'collection', false).length; "
            f"var itemIDs = {delete_items_js} "
            "? Array.from(new Set(col.getDescendents(false, 'item', false).map(d => d.id))) : []; "
            "col.deleted = true; "
            f"await col.saveTx({{ deleteItems: {delete_items_js} }}); "
            "var trashed = itemIDs.filter(id => { var i = Zotero.Items.get(id); return i && i.deleted; }).length; "
            "return 'TRASHED: collection ' + name "
            "+ (subs ? ' (+' + subs + ' subcollections)' : '') "
            "+ (trashed ? ' (+' + trashed + ' items)' : '');"
        )
        return self.execute_js(js, wait_seconds=8)

    def restore_collection(self, collection_key: str, *, library_id: int = 1) -> dict:
        """Restore a trashed collection together with its trashed subcollections.

        Matches the Zotero UI's "Restore to Library", which brings the
        subcollections back with the collection. Items trashed through
        ``delete --delete-items`` stay in the trash, as they do in the UI;
        restore them with ``restore_item``.
        """
        col_js = _js(str(collection_key))
        js = (
            f"var col = Zotero.Collections.getByLibraryAndKey({int(library_id)}, {col_js}); "
            f"if (!col) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
            "var name = col.name; "
            "if (!col.deleted) { return 'NOT_TRASHED: collection ' + name; } "
            "var subs = col.getDescendents(false, 'collection', true) "
            ".map(d => Zotero.Collections.get(d.id)).filter(c => c && c.deleted); "
            "await Zotero.DB.executeTransaction(async () => { "
            "col.deleted = false; await col.save(); "
            "for (var c of subs) { c.deleted = false; await c.save(); } "
            "}); "
            "return 'RESTORED: collection ' + name "
            "+ (subs.length ? ' (+' + subs.length + ' subcollections)' : '');"
        )
        return self.execute_js(js, wait_seconds=8)

    def update_collection(self, collection_key: str, *, name: str | None = None, parent_key: str | None = None, library_id: int = 1) -> dict:
        lib_js = int(library_id)
        set_lines = ""
        if name:
            set_lines += f"col.name = {_js(str(name))}; "
        if parent_key:
            set_lines += (
                f"var parent = Zotero.Collections.getByLibraryAndKey({lib_js}, {_js(str(parent_key))}); "
                "if (parent) { col.parentID = parent.id; } "
            )
        if not set_lines:
            return {"ok": False, "data": None, "error": "No changes specified (use --name or --parent)"}
        col_js = _js(str(collection_key))
        js = (
            f"var col = Zotero.Collections.getByLibraryAndKey({lib_js}, {col_js}); "
            f"if (!col) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
            f"{set_lines}"
            "await col.saveTx(); "
            "return 'OK: updated collection ' + col.name;"
        )
        return self.execute_js(js, wait_seconds=4)

    def collection_stats(self, collection_key: str, *, library_id: int = 1) -> dict:
        col_js = _js(str(collection_key))
        js = (
            f"var c = Zotero.Collections.getByLibraryAndKey({int(library_id)}, {col_js}); "
            f"if (!c) {{ return 'ERROR: collection ' + {col_js} + ' not found'; }} "
            "var ids = c.getChildItems(true); "
            "var items = ids.map(id => Zotero.Items.get(id)).filter(i => i && !i.isAttachment() && !i.isNote()); "
            "var total = items.length; "
            "var withPDF = items.filter(i => i.getAttachments().some(aid => { "
            "var a = Zotero.Items.get(aid); return a && a.attachmentContentType === 'application/pdf'; })).length; "
            "var years = {}; var journals = {}; "
            "items.forEach(i => { var y = (i.getField('date') || '').substring(0,4); if (y) years[y] = (years[y]||0) + 1; "
            "var j = i.getField('publicationTitle') || ''; if (j) journals[j] = (journals[j]||0) + 1; }); "
            "return {total: total, withPDF: withPDF, noPDF: total - withPDF, byYear: years, "
            "topJournals: Object.entries(journals).sort((a,b)=>b[1]-a[1]).slice(0,10).map(e=>({journal:e[0],count:e[1]}))};"
        )
        return self.execute_js(js, wait_seconds=8)

    def find_pdfs_in_collection(
        self,
        collection_key: str,
        *,
        library_id: int = 1,
        timeout_per_item: int = 45,
        limit: int | None = None,
    ) -> dict:
        """Find PDFs for items missing attachments, one item at a time.

        Avoids a single long-lived JS call that times out on larger collections.
        Returns a transport envelope whose ``data`` is a progress summary.
        """
        listed = self.list_items_missing_pdf(collection_key, library_id=library_id)
        if not listed.get("ok"):
            return listed
        payload = listed.get("data")
        if not isinstance(payload, dict) or payload.get("ok") is False:
            err = None
            if isinstance(payload, dict):
                err = payload.get("error")
            return {
                "ok": False,
                "data": None,
                "error": err or listed.get("error") or "failed to list items missing PDFs",
            }
        missing = list(payload.get("missing") or [])
        if limit is not None:
            missing = missing[: max(0, int(limit))]

        details: list[dict[str, Any]] = []
        found = 0
        for entry in missing:
            key = entry.get("key")
            title = (entry.get("title") or "")[:60]
            if not key:
                details.append({"key": None, "title": title, "status": "ERROR", "error": "missing item key"})
                continue
            result = self.find_pdf(key, library_id=library_id, timeout=timeout_per_item)
            status = "ERROR"
            message = None
            att_key = None
            if result.get("ok"):
                data = result.get("data")
                text = data if isinstance(data, str) else str(data)
                if isinstance(text, str) and text.startswith("FOUND:"):
                    status = "FOUND"
                    found += 1
                    att_key = text.split("FOUND:", 1)[-1].strip()
                elif isinstance(text, str) and text.startswith("NOT_FOUND"):
                    status = "NOT_FOUND"
                    message = text
                elif isinstance(text, str) and text.startswith("TIMEOUT"):
                    status = "TIMEOUT"
                    message = text
                else:
                    status = "UNKNOWN"
                    message = text
            else:
                message = result.get("error") or "find_pdf failed"
                if message and "timed out" in str(message).lower():
                    status = "TIMEOUT"
            details.append(
                {
                    "key": key,
                    "title": title,
                    "DOI": entry.get("DOI") or "",
                    "status": status,
                    "attachment_key": att_key,
                    "message": message,
                }
            )

        summary = {
            "ok": True,
            "collection": collection_key,
            "total_in_collection": payload.get("total"),
            "checked": len(missing),
            "found": found,
            "not_found": sum(1 for d in details if d["status"] == "NOT_FOUND"),
            "timeouts": sum(1 for d in details if d["status"] == "TIMEOUT"),
            "errors": sum(1 for d in details if d["status"] == "ERROR"),
            "details": details,
            "strategy": "per-item",
            "timeout_per_item": timeout_per_item,
        }
        return {"ok": True, "data": summary, "error": None}

    # ── Misc ──────────────────────────────────────────────────────

    def trigger_sync(self) -> dict:
        js = "await Zotero.Sync.Runner.sync(); return 'Sync completed';"
        return self.execute_js(js, wait_seconds=30)


# ── Backward-compatible module-level API ─────────────────────────────
#
# These free functions create a default client using ZOTERO_HTTP_PORT
# or 23119.  New code should prefer JSBridgeClient(port=...) directly.

def _default_port() -> int:
    env_port = os.environ.get("ZOTERO_HTTP_PORT", "").strip()
    if env_port:
        try:
            return int(env_port)
        except ValueError:
            pass
    return _DEFAULT_PORT


def bridge_endpoint_active() -> bool:
    return _bridge_endpoint_active(_default_port())


def ensure_bridge() -> dict:
    return JSBridgeClient(_default_port()).ensure_bridge()


def execute_js(code: str, *, wait_seconds: int = 3, capture: bool = True) -> dict:
    return JSBridgeClient(_default_port()).execute_js(code, wait_seconds=wait_seconds, capture=capture)
