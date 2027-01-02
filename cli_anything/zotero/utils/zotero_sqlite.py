from __future__ import annotations

import hashlib
import html
import json
import os
import random
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlparse


KEY_ALPHABET = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"
NOTE_PREVIEW_LENGTH = 160
_TAG_RE = re.compile(r"<[^>]+>")


class AmbiguousReferenceError(RuntimeError):
    """Raised when a bare Zotero key matches records in multiple libraries."""


SNAPSHOT_ENV = "CLI_ANYTHING_ZOTERO_SQLITE_SNAPSHOT"
CACHE_DIR_ENV = "CLI_ANYTHING_ZOTERO_CACHE_DIR"
_SNAPSHOT_THREAD_LOCK = threading.Lock()


class StandaloneSnapshotError(RuntimeError):
    """Raised when a standalone --data-dir snapshot check fails."""


class ReadOnlyConnection(sqlite3.Connection):
    """Read-only SQLite connection carrying WAL snapshot/staleness state."""

    using_snapshot: bool = False
    potentially_stale: bool = False
    degraded_reason: str | None = None


@contextmanager
def _snapshot_lock(root: Path) -> Iterator[None]:
    with _SNAPSHOT_THREAD_LOCK:
        if os.name == "nt":
            yield
            return
        import fcntl

        lock_path = root / ".snapshot.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def snapshot_root() -> Path:
    """Per-user cache directory for database snapshots."""
    override = os.environ.get(CACHE_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "cli-anything-zotero" / "cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "cli-anything-zotero"


def _file_sig(path: Path) -> list[int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return [st.st_size, st.st_mtime_ns]


def wal_snapshot(path: Path, *, attempts: int = 3) -> Path | None:
    """Return a private copy of ``path`` with its write-ahead log folded in.

    Zotero 10 runs its database in WAL mode under an EXCLUSIVE lock, so no
    other process can open it normally, and an ``immutable=1`` read of the main
    file does not see anything still in ``zotero.sqlite-wal`` -- typically the
    item imported a moment ago. Copying both files and checkpointing the copy
    gives a consistent, current view. A WAL frame cut off mid-write fails its
    checksum and is ignored, so a copy taken while Zotero writes still holds
    every committed transaction up to that point.

    Returns None when there is no WAL to fold in. The copy is rebuilt only when
    either source file's size or mtime changed, and it is retried when the
    source changes during the copy.
    """
    wal = path.with_name(path.name + "-wal")
    if not (_file_sig(wal) or [0])[0]:
        return None
    root = snapshot_root() / hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
    snap = root / "zotero.sqlite"
    meta = root / "source.json"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)  # the copy holds the whole library
    except OSError:
        pass
    with _snapshot_lock(root):
        for _ in range(attempts):
            sig = [_file_sig(path), _file_sig(wal)]
            if sig[0] is None:
                return None
            if not (sig[1] or [0])[0]:
                return None  # Zotero checkpointed and truncated the WAL meanwhile
            try:
                if snap.exists() and meta.exists() and json.loads(meta.read_text(encoding="utf-8")) == sig:
                    return snap
            except (OSError, ValueError):
                pass
            build = Path(tempfile.mkdtemp(prefix="build-", dir=root))
            try:
                shutil.copyfile(path, build / "zotero.sqlite")
                shutil.copyfile(wal, build / "zotero.sqlite-wal")
                if [_file_sig(path), _file_sig(wal)] != sig:
                    continue  # Zotero wrote during the copy; take it again
                conn = sqlite3.connect(build / "zotero.sqlite", isolation_level=None)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("PRAGMA journal_mode=DELETE")
                finally:
                    conn.close()
                meta_tmp = build / "source.json"
                meta_tmp.write_text(json.dumps(sig), encoding="utf-8")
                meta.unlink(missing_ok=True)
                os.replace(build / "zotero.sqlite", snap)
                os.replace(meta_tmp, meta)
                return snap
            finally:
                shutil.rmtree(build, ignore_errors=True)
    return None


def connect_readonly(sqlite_path: Path | str) -> sqlite3.Connection:
    path = Path(sqlite_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Zotero database not found: {path}")
    wal = path.with_name(path.name + "-wal")
    target = path
    using_snapshot = False
    potentially_stale = False
    degraded_reason: str | None = None
    if os.environ.get(SNAPSHOT_ENV, "").strip() == "0":
        if (_file_sig(wal) or [0])[0]:
            potentially_stale = True
            degraded_reason = "snapshot_disabled_with_active_wal"
    else:
        try:
            snap = wal_snapshot(path)
            if snap is not None:
                target = snap
                using_snapshot = True
            elif (_file_sig(wal) or [0])[0]:
                potentially_stale = True
                degraded_reason = "snapshot_unavailable_with_active_wal"
        except Exception as exc:
            target = path  # never worse than reading the main file alone
            if (_file_sig(wal) or [0])[0]:
                potentially_stale = True
                degraded_reason = f"snapshot_error:{type(exc).__name__}"
    uri = target.as_uri() + "?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=1.0, factory=ReadOnlyConnection)
    connection.row_factory = sqlite3.Row
    connection.using_snapshot = using_snapshot
    connection.potentially_stale = potentially_stale
    connection.degraded_reason = degraded_reason
    return connection


def connect_writable(sqlite_path: Path | str) -> sqlite3.Connection:
    path = Path(sqlite_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Zotero database not found: {path}")
    connection = sqlite3.connect(path, timeout=30.0)
    connection.row_factory = sqlite3.Row
    return connection


def _as_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _is_numeric_ref(value: Any) -> bool:
    try:
        int(str(value))
        return True
    except (TypeError, ValueError):
        return False


def normalize_library_ref(library_ref: str | int) -> int:
    text = str(library_ref).strip()
    if not text:
        raise RuntimeError("Library reference must not be empty")
    upper = text.upper()
    if upper.startswith("L") and upper[1:].isdigit():
        return int(upper[1:])
    if text.isdigit():
        return int(text)
    raise RuntimeError(f"Unsupported library reference: {library_ref}")


def _timestamp_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def generate_object_key(length: int = 8) -> str:
    chooser = random.SystemRandom()
    return "".join(chooser.choice(KEY_ALPHABET) for _ in range(length))


def backup_database(sqlite_path: Path | str) -> Path:
    source = Path(sqlite_path).resolve()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    backup = source.with_name(f"{source.stem}.backup-{timestamp}{source.suffix}")
    shutil.copy2(source, backup)
    return backup


def note_html_to_text(note_html: str | None) -> str:
    if not note_html:
        return ""
    text = re.sub(r"(?i)<br\s*/?>", "\n", note_html)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"(?i)</div\s*>", "\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def note_preview(note_html: str | None, limit: int = NOTE_PREVIEW_LENGTH) -> str:
    text = note_html_to_text(note_html)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def fetch_libraries(sqlite_path: Path | str) -> list[dict[str, Any]]:
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(
            """
            SELECT libraryID, type, editable, filesEditable, version, storageVersion, lastSync, archived
            FROM libraries
            ORDER BY libraryID
            """
        ).fetchall()
    return _as_dicts(rows)


def resolve_library(sqlite_path: Path | str, ref: str | int) -> Optional[dict[str, Any]]:
    library_id = normalize_library_ref(ref)
    with closing(connect_readonly(sqlite_path)) as conn:
        row = conn.execute(
            """
            SELECT libraryID, type, editable, filesEditable, version, storageVersion, lastSync, archived
            FROM libraries
            WHERE libraryID = ?
            """,
            (library_id,),
        ).fetchone()
    return dict(row) if row else None


def _default_library_id_on_conn(conn: sqlite3.Connection) -> Optional[int]:
    rows = conn.execute(
        """
        SELECT libraryID, type
        FROM libraries
        ORDER BY libraryID
        """
    ).fetchall()
    if not rows:
        return None
    for row in rows:
        if row["type"] == "user":
            return int(row["libraryID"])
    return int(rows[0]["libraryID"])


def default_library_id(sqlite_path: Path | str) -> Optional[int]:
    with closing(connect_readonly(sqlite_path)) as conn:
        return _default_library_id_on_conn(conn)


def fetch_collections(sqlite_path: Path | str, library_id: int | None = None) -> list[dict[str, Any]]:
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                c.collectionID,
                c.key,
                c.collectionName,
                c.parentCollectionID,
                c.libraryID,
                c.version,
                COUNT(ci.itemID) AS itemCount
            FROM collections c
            LEFT JOIN collectionItems ci ON ci.collectionID = c.collectionID
            WHERE (? IS NULL OR c.libraryID = ?)
            GROUP BY c.collectionID, c.key, c.collectionName, c.parentCollectionID, c.libraryID, c.version
            ORDER BY c.collectionName COLLATE NOCASE
            """,
            (library_id, library_id),
        ).fetchall()
    return _as_dicts(rows)


def find_collections(sqlite_path: Path | str, query: str, *, library_id: int | None = None, limit: int = 20) -> list[dict[str, Any]]:
    query = query.strip()
    if not query:
        return []
    needle = query.lower()
    like_query = f"%{needle}%"
    prefix_query = f"{needle}%"
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                c.collectionID,
                c.key,
                c.collectionName,
                c.parentCollectionID,
                c.libraryID,
                c.version,
                COUNT(ci.itemID) AS itemCount
            FROM collections c
            LEFT JOIN collectionItems ci ON ci.collectionID = c.collectionID
            WHERE (? IS NULL OR c.libraryID = ?) AND LOWER(c.collectionName) LIKE ?
            GROUP BY c.collectionID, c.key, c.collectionName, c.parentCollectionID, c.libraryID, c.version
            ORDER BY
                CASE
                    WHEN LOWER(c.collectionName) = ? THEN 0
                    WHEN LOWER(c.collectionName) LIKE ? THEN 1
                    ELSE 2
                END,
                INSTR(LOWER(c.collectionName), ?),
                c.collectionName COLLATE NOCASE,
                c.collectionID
            LIMIT ?
            """,
            (library_id, library_id, like_query, needle, prefix_query, needle, int(limit)),
        ).fetchall()
    return _as_dicts(rows)


def build_collection_tree(collections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[int, dict[str, Any]] = {}
    roots: list[dict[str, Any]] = []
    for collection in collections:
        node = {**collection, "children": []}
        by_id[int(collection["collectionID"])] = node
    for collection in collections:
        node = by_id[int(collection["collectionID"])]
        parent_id = collection["parentCollectionID"]
        if parent_id is None:
            roots.append(node)
            continue
        parent = by_id.get(int(parent_id))
        if parent is None:
            roots.append(node)
        else:
            parent["children"].append(node)
    return roots


def _ambiguous_reference(ref: str | int, kind: str, rows: list[sqlite3.Row]) -> None:
    libraries = sorted({int(row["libraryID"]) for row in rows if "libraryID" in row.keys()})
    library_text = ", ".join(f"L{library_id}" for library_id in libraries) or "multiple libraries"
    raise AmbiguousReferenceError(
        f"Ambiguous {kind} reference: {ref}. Matches found in {library_text}. "
        "Set the library with `session use-library <id>` and retry."
    )


def resolve_collection(sqlite_path: Path | str, ref: str | int, *, library_id: int | None = None) -> Optional[dict[str, Any]]:
    with closing(connect_readonly(sqlite_path)) as conn:
        if _is_numeric_ref(ref):
            row = conn.execute(
                "SELECT c.collectionID, c.key, c.collectionName, c.parentCollectionID, c.libraryID, c.version, "
                "COUNT(ci.itemID) AS itemCount FROM collections c "
                "LEFT JOIN collectionItems ci ON ci.collectionID = c.collectionID "
                "WHERE c.collectionID = ? GROUP BY c.collectionID",
                (int(ref),),
            ).fetchone()
        else:
            params: list[Any] = [str(ref)]
            sql = (
                "SELECT c.collectionID, c.key, c.collectionName, c.parentCollectionID, c.libraryID, c.version, "
                "COUNT(ci.itemID) AS itemCount FROM collections c "
                "LEFT JOIN collectionItems ci ON ci.collectionID = c.collectionID "
                "WHERE c.key = ?"
            )
            if library_id is not None:
                sql += " AND c.libraryID = ?"
                params.append(int(library_id))
            sql += " GROUP BY c.collectionID ORDER BY c.libraryID, c.collectionID"
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return None
            if len(rows) > 1 and library_id is None:
                _ambiguous_reference(ref, "collection", rows)
            row = rows[0]
    return dict(row) if row else None


def fetch_item_collections(sqlite_path: Path | str, ref: str | int) -> list[dict[str, Any]]:
    item = resolve_item(sqlite_path, ref)
    if not item:
        return []
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(
            """
            SELECT c.collectionID, c.key, c.collectionName, c.parentCollectionID, c.libraryID
            FROM collectionItems ci
            JOIN collections c ON c.collectionID = ci.collectionID
            WHERE ci.itemID = ?
            ORDER BY c.collectionName COLLATE NOCASE, c.collectionID
            """,
            (int(item["itemID"]),),
        ).fetchall()
    return _as_dicts(rows)


def _fetch_item_fields(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT f.fieldName, v.value
        FROM itemData d
        JOIN fields f ON f.fieldID = d.fieldID
        JOIN itemDataValues v ON v.valueID = d.valueID
        WHERE d.itemID = ?
        ORDER BY f.fieldName COLLATE NOCASE
        """,
        (item_id,),
    ).fetchall()
    return {row["fieldName"]: row["value"] for row in rows}


def _fetch_item_creators(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.creatorID, c.firstName, c.lastName, c.fieldMode, ic.creatorTypeID, ic.orderIndex
        FROM itemCreators ic
        JOIN creators c ON c.creatorID = ic.creatorID
        WHERE ic.itemID = ?
        ORDER BY ic.orderIndex
        """,
        (item_id,),
    ).fetchall()
    return _as_dicts(rows)


def _fetch_item_tags(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT t.tagID, t.name, it.type
        FROM itemTags it
        JOIN tags t ON t.tagID = it.tagID
        WHERE it.itemID = ?
        ORDER BY t.name COLLATE NOCASE
        """,
        (item_id,),
    ).fetchall()
    return _as_dicts(rows)


def _base_item_select() -> str:
    return """
        SELECT
            i.itemID,
            i.key,
            i.libraryID,
            i.itemTypeID,
            it.typeName,
            i.dateAdded,
            i.dateModified,
            i.version,
            COALESCE(
                (
                    SELECT v.value
                    FROM itemData d
                    JOIN fields f ON f.fieldID = d.fieldID
                    JOIN itemDataValues v ON v.valueID = d.valueID
                    WHERE d.itemID = i.itemID AND f.fieldName = 'title'
                    LIMIT 1
                ),
                n.title,
                ''
            ) AS title,
            (
                SELECT v.value
                FROM itemData d
                JOIN fields f ON f.fieldID = d.fieldID
                JOIN itemDataValues v ON v.valueID = d.valueID
                WHERE d.itemID = i.itemID AND f.fieldName = 'DOI'
                LIMIT 1
            ) AS DOI,
            (
                SELECT v.value
                FROM itemData d
                JOIN fields f ON f.fieldID = d.fieldID
                JOIN itemDataValues v ON v.valueID = d.valueID
                WHERE d.itemID = i.itemID AND f.fieldName = 'date'
                LIMIT 1
            ) AS date,
            EXISTS (
                SELECT 1
                FROM itemAttachments ia
                WHERE ia.parentItemID = i.itemID
                  AND (
                    LOWER(COALESCE(ia.contentType, '')) = 'application/pdf'
                    OR LOWER(COALESCE(ia.path, '')) LIKE '%.pdf'
                  )
            ) AS hasPdf,
            n.parentItemID AS noteParentItemID,
            n.note AS noteContent,
            a.parentItemID AS attachmentParentItemID,
            an.parentItemID AS annotationParentItemID,
            an.text AS annotationText,
            an.comment AS annotationComment,
            a.linkMode,
            a.contentType,
            a.path AS attachmentPath
        FROM items i
        JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
        LEFT JOIN itemNotes n ON n.itemID = i.itemID
        LEFT JOIN itemAttachments a ON a.itemID = i.itemID
        LEFT JOIN itemAnnotations an ON an.itemID = i.itemID
    """


def _normalize_item(conn: sqlite3.Connection, row: sqlite3.Row, include_related: bool = False) -> dict[str, Any]:
    item = dict(row)
    # SQLite may return 0/1 for EXISTS; normalize for agents.
    has_pdf = item.get("hasPdf")
    item["hasPdf"] = bool(has_pdf) if has_pdf is not None else False
    if item.get("DOI") is None:
        item["DOI"] = ""
    if getattr(conn, "potentially_stale", False):
        item["potentiallyStale"] = True
    item["fields"] = _fetch_item_fields(conn, int(row["itemID"])) if include_related else {}
    item["creators"] = _fetch_item_creators(conn, int(row["itemID"])) if include_related else []
    item["tags"] = _fetch_item_tags(conn, int(row["itemID"])) if include_related else []
    item["isAttachment"] = row["typeName"] == "attachment"
    item["isNote"] = row["typeName"] == "note"
    item["isAnnotation"] = row["typeName"] == "annotation"
    item["parentItemID"] = row["attachmentParentItemID"] or row["noteParentItemID"] or row["annotationParentItemID"]
    item["noteText"] = note_html_to_text(row["noteContent"])
    item["notePreview"] = note_preview(row["noteContent"])
    return item


def fetch_items(
    sqlite_path: Path | str,
    *,
    library_id: int | None = None,
    collection_id: int | None = None,
    parent_item_id: int | None = None,
    tag: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    where = ["1=1"]
    params: list[Any] = []
    if library_id is not None:
        where.append("i.libraryID = ?")
        params.append(library_id)
    if collection_id is not None:
        where.append("EXISTS (SELECT 1 FROM collectionItems ci WHERE ci.itemID = i.itemID AND ci.collectionID = ?)")
        params.append(collection_id)
    if parent_item_id is None:
        where.append("COALESCE(a.parentItemID, n.parentItemID, an.parentItemID) IS NULL")
    else:
        where.append("COALESCE(a.parentItemID, n.parentItemID, an.parentItemID) = ?")
        params.append(parent_item_id)
    if tag is not None:
        where.append(
            """
            EXISTS (
                SELECT 1
                FROM itemTags it2
                JOIN tags t2 ON t2.tagID = it2.tagID
                WHERE it2.itemID = i.itemID AND (t2.name = ? OR t2.tagID = ?)
            )
            """
        )
        params.extend([tag, int(tag) if _is_numeric_ref(tag) else -1])
    sql = _base_item_select() + f"\nWHERE {' AND '.join(where)}\nORDER BY i.dateModified DESC, i.itemID DESC"
    if limit is not None:
        sql += f"\nLIMIT {int(limit)}"
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_normalize_item(conn, row, include_related=False) for row in rows]


def _find_items_by_title_on_conn(
    conn: sqlite3.Connection,
    query: str,
    *,
    library_id: int | None = None,
    collection_id: int | None = None,
    limit: int = 20,
    exact_title: bool = False,
    metadata_only: bool = False,
) -> list[dict[str, Any]]:
    query = query.strip()
    if not query:
        return []
    title_expr = """
        LOWER(
            COALESCE(
                (
                    SELECT v.value
                    FROM itemData d
                    JOIN fields f ON f.fieldID = d.fieldID
                    JOIN itemDataValues v ON v.valueID = d.valueID
                    WHERE d.itemID = i.itemID AND f.fieldName = 'title'
                    LIMIT 1
                ),
                n.title,
                ''
            )
        )
    """
    where = ["1=1"]
    params: list[Any] = []
    if library_id is not None:
        where.append("i.libraryID = ?")
        params.append(library_id)
    if collection_id is not None:
        where.append("EXISTS (SELECT 1 FROM collectionItems ci WHERE ci.itemID = i.itemID AND ci.collectionID = ?)")
        params.append(collection_id)
    where.append("COALESCE(a.parentItemID, n.parentItemID, an.parentItemID) IS NULL")
    if metadata_only:
        where.append("it.typeName NOT IN ('note', 'annotation', 'attachment')")
        where.append(f"INSTR({title_expr}, ?) > 0")
        params.append(query.lower())
    elif exact_title:
        where.append(f"{title_expr} = ?")
        params.append(query.lower())
    else:
        where.append(f"{title_expr} LIKE ?")
        params.append(f"%{query.lower()}%")
    columns = "key, typeName, title, DOI, date" if metadata_only else "*"
    sql = (
        f"SELECT {columns} FROM ("
        + _base_item_select()
        + f"\nWHERE {' AND '.join(where)}\n) AS base\n"
        + """
        ORDER BY
            CASE
                WHEN LOWER(title) = ? THEN 0
                WHEN LOWER(title) LIKE ? THEN 1
                ELSE 2
            END,
            INSTR(LOWER(title), ?),
            dateModified DESC,
            itemID DESC
        LIMIT ?
        """
    )
    params.extend([query.lower(), f"{query.lower()}%", query.lower(), int(limit)])
    rows = conn.execute(sql, params).fetchall()
    if metadata_only:
        return _as_dicts(rows)
    return [_normalize_item(conn, row, include_related=False) for row in rows]


def find_items_by_title(
    sqlite_path: Path | str,
    query: str,
    *,
    library_id: int | None = None,
    collection_id: int | None = None,
    limit: int = 20,
    exact_title: bool = False,
    metadata_only: bool = False,
) -> list[dict[str, Any]]:
    query = query.strip()
    if not query:
        return []
    with closing(connect_readonly(sqlite_path)) as conn:
        return _find_items_by_title_on_conn(
            conn,
            query,
            library_id=library_id,
            collection_id=collection_id,
            limit=limit,
            exact_title=exact_title,
            metadata_only=metadata_only,
        )


def _check_no_snapshot_sidecars(db: Path) -> None:
    for suffix in ("-wal", "-journal"):
        sidecar = db.with_name(db.name + suffix)
        if sidecar.is_symlink() or sidecar.exists():
            raise StandaloneSnapshotError("Use a closed snapshot without journals")


def query_standalone_snapshot_metadata(
    db_path: Path | str,
    query: str,
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Query standalone snapshot metadata on a single pinned read-only open."""
    db = Path(os.path.abspath(os.fspath(Path(db_path))))
    if db.parent.is_symlink() or db.is_symlink():
        raise StandaloneSnapshotError("Expected a standalone SQLite snapshot")
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(db, open_flags)
    except OSError as exc:
        raise StandaloneSnapshotError("Expected a standalone SQLite snapshot") from exc

    conn: sqlite3.Connection | None = None
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode):
            raise StandaloneSnapshotError("Expected a standalone SQLite snapshot")
        _check_no_snapshot_sidecars(db)

        uri = db.as_uri() + "?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0, factory=ReadOnlyConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA schema_version").fetchone()

        try:
            st_after = os.lstat(db)
        except OSError as exc:
            raise StandaloneSnapshotError("Expected a standalone SQLite snapshot") from exc
        if (
            stat.S_ISLNK(st_after.st_mode)
            or (st_after.st_dev, st_after.st_ino) != (st_fd.st_dev, st_fd.st_ino)
        ):
            raise StandaloneSnapshotError("Expected a standalone SQLite snapshot")
        _check_no_snapshot_sidecars(db)

        library = _default_library_id_on_conn(conn)
        if library is None:
            raise StandaloneSnapshotError("No library in snapshot")
        return _find_items_by_title_on_conn(
            conn,
            query,
            library_id=library,
            limit=limit,
            metadata_only=True,
        )
    finally:
        if conn is not None:
            conn.close()
        os.close(fd)


def resolve_item(sqlite_path: Path | str, ref: str | int, *, library_id: int | None = None) -> Optional[dict[str, Any]]:
    params: list[Any]
    if _is_numeric_ref(ref):
        where = "i.itemID = ?"
        params = [int(ref)]
    else:
        where = "i.key = ?"
        params = [str(ref)]
        if library_id is not None:
            where += " AND i.libraryID = ?"
            params.append(int(library_id))
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(_base_item_select() + f"\nWHERE {where}\nORDER BY i.libraryID, i.itemID", params).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and library_id is None and not _is_numeric_ref(ref):
            _ambiguous_reference(ref, "item", rows)
        return _normalize_item(conn, rows[0], include_related=True)


def fetch_item_children(sqlite_path: Path | str, ref: str | int) -> list[dict[str, Any]]:
    item = resolve_item(sqlite_path, ref)
    if not item:
        return []
    return fetch_items(sqlite_path, parent_item_id=int(item["itemID"]))


def fetch_item_notes(sqlite_path: Path | str, ref: str | int) -> list[dict[str, Any]]:
    children = fetch_item_children(sqlite_path, ref)
    return [child for child in children if child["typeName"] == "note"]


def fetch_item_attachments(sqlite_path: Path | str, ref: str | int) -> list[dict[str, Any]]:
    children = fetch_item_children(sqlite_path, ref)
    return [child for child in children if child["typeName"] == "attachment"]


def resolve_attachment_real_path(item: dict[str, Any], data_dir: Path | str) -> Optional[str]:
    raw_path = item.get("attachmentPath")
    if not raw_path:
        return None
    raw_path = str(raw_path)
    data_dir = Path(data_dir)
    if raw_path.startswith("storage:"):
        filename = raw_path.split(":", 1)[1]
        return str((data_dir / "storage" / item["key"] / filename).resolve())
    if raw_path.startswith("file://"):
        parsed = urlparse(raw_path)
        decoded_path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            normalized_unc_path = decoded_path.replace("/", "\\")
            unc_path = f"\\\\{parsed.netloc}{normalized_unc_path}"
            return str(PureWindowsPath(unc_path))
        if re.match(r"^/[A-Za-z]:", decoded_path):
            return str(PureWindowsPath(decoded_path.lstrip("/")))
        return decoded_path if os.name != "nt" else str(PureWindowsPath(decoded_path))
    path = Path(raw_path)
    if path.is_absolute():
        return str(path)
    return str((data_dir / raw_path).resolve())


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return the column names of a table, tolerating schema drift across Zotero versions."""
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def fetch_saved_searches(sqlite_path: Path | str, library_id: int | None = None) -> list[dict[str, Any]]:
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(
            """
            SELECT savedSearchID, savedSearchName, clientDateModified, libraryID, key, version
            FROM savedSearches
            WHERE (? IS NULL OR libraryID = ?)
            ORDER BY savedSearchName COLLATE NOCASE
            """,
            (library_id, library_id),
        ).fetchall()
        searches = _as_dicts(rows)
        # Zotero 10 dropped savedSearchConditions.required; keep the key for output stability.
        has_required = "required" in _table_columns(conn, "savedSearchConditions")
        required_column = "required" if has_required else "NULL AS required"
        for search in searches:
            condition_rows = conn.execute(
                f"""
                SELECT searchConditionID, condition, operator, value, {required_column}
                FROM savedSearchConditions
                WHERE savedSearchID = ?
                ORDER BY searchConditionID
                """,
                (search["savedSearchID"],),
            ).fetchall()
            search["conditions"] = _as_dicts(condition_rows)
    return searches


def resolve_saved_search(sqlite_path: Path | str, ref: str | int, *, library_id: int | None = None) -> Optional[dict[str, Any]]:
    searches = fetch_saved_searches(sqlite_path, library_id=library_id)
    if _is_numeric_ref(ref):
        for search in searches:
            if str(search["savedSearchID"]) == str(ref):
                return search
        return None

    matches = [search for search in searches if search["key"] == str(ref)]
    if not matches:
        return None
    if len(matches) > 1 and library_id is None:
        libraries = sorted({int(search["libraryID"]) for search in matches})
        library_text = ", ".join(f"L{library_id_value}" for library_id_value in libraries)
        raise AmbiguousReferenceError(
            f"Ambiguous saved search reference: {ref}. Matches found in {library_text}. "
            "Set the library with `session use-library <id>` and retry."
        )
    return matches[0]


def fetch_tags(sqlite_path: Path | str, library_id: int | None = None) -> list[dict[str, Any]]:
    with closing(connect_readonly(sqlite_path)) as conn:
        rows = conn.execute(
            """
            SELECT t.tagID, t.name, COUNT(it.itemID) AS itemCount
            FROM tags t
            JOIN itemTags it ON it.tagID = t.tagID
            JOIN items i ON i.itemID = it.itemID
            WHERE (? IS NULL OR i.libraryID = ?)
            GROUP BY t.tagID, t.name
            ORDER BY t.name COLLATE NOCASE
            """,
            (library_id, library_id),
        ).fetchall()
    return _as_dicts(rows)


def fetch_tag_items(sqlite_path: Path | str, tag_ref: str | int, library_id: int | None = None) -> list[dict[str, Any]]:
    tag_name: str | None = None
    with closing(connect_readonly(sqlite_path)) as conn:
        if _is_numeric_ref(tag_ref):
            row = conn.execute("SELECT name FROM tags WHERE tagID = ?", (int(tag_ref),)).fetchone()
        else:
            row = conn.execute("SELECT name FROM tags WHERE name = ?", (str(tag_ref),)).fetchone()
        if row:
            tag_name = row["name"]
    if tag_name is None:
        return []
    return fetch_items(sqlite_path, library_id=library_id, tag=tag_name)


def create_collection_record(
    sqlite_path: Path | str,
    *,
    name: str,
    library_id: int,
    parent_collection_id: int | None = None,
) -> dict[str, Any]:
    if not name.strip():
        raise RuntimeError("Collection name must not be empty")
    backup_path = backup_database(sqlite_path)
    timestamp = _timestamp_text()
    with closing(connect_writable(sqlite_path)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                INSERT INTO collections (
                    collectionName,
                    parentCollectionID,
                    clientDateModified,
                    libraryID,
                    key,
                    version,
                    synced
                )
                VALUES (?, ?, ?, ?, ?, 0, 0)
                """,
                (name.strip(), parent_collection_id, timestamp, int(library_id), generate_object_key()),
            )
            collection_id = int(cursor.lastrowid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    created = resolve_collection(sqlite_path, collection_id)
    assert created is not None
    created["backupPath"] = str(backup_path)
    return created


def add_item_to_collection_record(
    sqlite_path: Path | str,
    *,
    item_id: int,
    collection_id: int,
) -> dict[str, Any]:
    backup_path = backup_database(sqlite_path)
    with closing(connect_writable(sqlite_path)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM collectionItems WHERE collectionID = ? AND itemID = ?",
                (int(collection_id), int(item_id)),
            ).fetchone()
            created = False
            order_index = None
            if not existing:
                row = conn.execute(
                    "SELECT COALESCE(MAX(orderIndex), -1) + 1 AS nextIndex FROM collectionItems WHERE collectionID = ?",
                    (int(collection_id),),
                ).fetchone()
                order_index = int(row["nextIndex"]) if row else 0
                conn.execute(
                    "INSERT INTO collectionItems (collectionID, itemID, orderIndex) VALUES (?, ?, ?)",
                    (int(collection_id), int(item_id), order_index),
                )
                created = True
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "backupPath": str(backup_path),
        "created": created,
        "collectionID": int(collection_id),
        "itemID": int(item_id),
        "orderIndex": order_index,
    }


def move_item_between_collections_record(
    sqlite_path: Path | str,
    *,
    item_id: int,
    target_collection_id: int,
    source_collection_ids: list[int],
) -> dict[str, Any]:
    backup_path = backup_database(sqlite_path)
    with closing(connect_writable(sqlite_path)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM collectionItems WHERE collectionID = ? AND itemID = ?",
                (int(target_collection_id), int(item_id)),
            ).fetchone()
            added_to_target = False
            if not existing:
                row = conn.execute(
                    "SELECT COALESCE(MAX(orderIndex), -1) + 1 AS nextIndex FROM collectionItems WHERE collectionID = ?",
                    (int(target_collection_id),),
                ).fetchone()
                next_index = int(row["nextIndex"]) if row else 0
                conn.execute(
                    "INSERT INTO collectionItems (collectionID, itemID, orderIndex) VALUES (?, ?, ?)",
                    (int(target_collection_id), int(item_id), next_index),
                )
                added_to_target = True

            removed = 0
            for source_collection_id in source_collection_ids:
                if int(source_collection_id) == int(target_collection_id):
                    continue
                cursor = conn.execute(
                    "DELETE FROM collectionItems WHERE collectionID = ? AND itemID = ?",
                    (int(source_collection_id), int(item_id)),
                )
                removed += int(cursor.rowcount)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "backupPath": str(backup_path),
        "itemID": int(item_id),
        "targetCollectionID": int(target_collection_id),
        "removedCount": removed,
        "addedToTarget": added_to_target,
    }
