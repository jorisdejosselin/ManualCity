"""One library of manuals: PDF files and thumbnails on disk, everything about them in an index (app.index)."""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError
import pypdfium2 as pdfium
from pypdf import PdfReader

from app.db import storable
from app.index import FIELDS, MAX_QUERY_WORDS, PostgresIndex, SqliteIndex, words_of

class ManualError(ToolError, ValueError):
    """A problem the caller can fix: bad input, not a PDF, duplicate, unknown id."""


@dataclass
class Extracted:
    pages: list[str]
    outline: list[tuple[int, int, str]]  # (depth, page, title)


def extract_pdf(data: bytes) -> Extracted:
    if not data.startswith(b"%PDF"):
        raise ManualError("That file is not a PDF.")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        pages = []
        for page in reader.pages:
            try:
                text = page.extract_text() or ""
            except Exception:  # one broken page should not lose the manual
                text = ""
            pages.append(_clean(text))
    except ManualError:
        raise
    except Exception as exc:
        raise ManualError(f"Could not read the PDF: {exc}") from exc
    return Extracted(pages=pages, outline=_outline(reader))


def _clean(text: str) -> str:
    text = storable(text.replace("\x00", ""))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _outline(reader: PdfReader) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []

    def walk(items, depth):
        for item in items:
            if isinstance(item, list):
                walk(item, depth + 1)
                continue
            try:
                page = reader.get_destination_page_number(item)
            except Exception:
                page = None
            title = " ".join(_clean(str(getattr(item, "title", "") or "")).split())
            if title and page is not None and page >= 0:
                out.append((depth, page + 1, title))
            if len(out) >= 400:
                return

    try:
        walk(reader.outline, 0)
    except Exception:
        return []
    return out


class Store:
    def __init__(self, data_dir: Path, quota: int | None = None, index: SqliteIndex | PostgresIndex | None = None):
        """quota: the most bytes of PDFs this library may hold; None for no limit.
        index: where the metadata and text are kept; manuals.db in the data directory by default."""
        self.data_dir = Path(data_dir)
        self.quota = quota
        self.files = self.data_dir / "files"
        self.files.mkdir(parents=True, exist_ok=True)
        self.thumbs = self.data_dir / "thumbs"
        self.thumbs.mkdir(exist_ok=True)
        self._lock = threading.Lock()
        self.index = index or SqliteIndex(self.data_dir / "manuals.db")

    def path(self, manual_id: int) -> Path:
        return self.files / f"{manual_id}.pdf"

    def used(self) -> int:
        """Bytes of PDFs in this library."""
        return self.index.used()

    def close(self) -> None:
        self.index.close()

    def destroy(self) -> None:
        """Remove the whole library."""
        with self._lock:
            self.index.destroy()
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def thumbnail(self, manual_id: int) -> Path:
        """A JPEG of the first page, made on first use and kept."""
        thumb = self.thumbs / f"{manual_id}.jpg"
        if not thumb.exists():
            self.get(manual_id)
            pdf = pdfium.PdfDocument(str(self.path(manual_id)))
            try:
                page = pdf[0]
                image = page.render(scale=480 / page.get_width()).to_pil().convert("RGB")
                tmp = thumb.with_suffix(".tmp")
                image.save(tmp, "JPEG", quality=80)
                tmp.replace(thumb)
            finally:
                pdf.close()
        return thumb

    # ---- writing -------------------------------------------------------------

    def add(self, data: bytes, *, title: str = "", filename: str = "", parent_id: int | None = None,
            **meta: str) -> dict:
        """Add a PDF. With parent_id it becomes an extra of that manual (an installation sheet, a scan of
        a leaflet), taking over the parent's brand, model and category where none are given."""
        extracted = extract_pdf(data)
        digest = hashlib.sha256(data).hexdigest()
        filename = storable(filename)
        title = storable(title or "").strip() or Path(filename).stem.replace("_", " ").strip() or "Untitled manual"
        meta = {k: storable(meta.get(k) or "").strip() for k in FIELDS if k != "title"}
        if parent_id:
            parent = self.get(parent_id)
            if parent["parent_id"]:
                parent_id = parent["parent_id"]
            for k in ("brand", "model", "category"):
                meta[k] = meta[k] or parent[k]
        manual = {
            "title": title, **meta, "parent_id": parent_id or None, "filename": filename, "sha256": digest,
            "size": len(data), "pages": len(extracted.pages), "text_pages": sum(1 for p in extracted.pages if len(p) > 10),
            "outline": "\n".join(f"{d}\t{p}\t{t}" for d, p, t in extracted.outline), "added_at": time.time()}
        with self._lock, self.index.writing():
            existing = self.index.by_hash(digest)
            if existing:
                raise ManualError(f"This PDF is already in the collection as #{existing['id']} \"{existing['title']}\".")
            if self.quota is not None and self.used() + len(data) > self.quota:
                raise ManualError(
                    f"This would take your library over its {self.quota // 1024 // 1024} MB limit "
                    f"({self.used() // 1024 // 1024} MB used). Delete manuals you no longer need first.")
            manual_id = self.index.insert(manual, extracted.pages)
            self.path(manual_id).write_bytes(data)
            (self.thumbs / f"{manual_id}.jpg").unlink(missing_ok=True)
        return self.get(manual_id)

    def update(self, manual_id: int, parent_id: int | None = None, **changes: str | None) -> dict:
        """Change fields; parent_id makes it an extra of another manual, 0 makes it a manual of its own."""
        changes = {k: storable(v).strip() for k, v in changes.items() if k in FIELDS and v is not None}
        if "title" in changes and not changes["title"]:
            raise ManualError("A manual needs a title.")
        self.get(manual_id)
        values: dict = dict(changes)
        if parent_id is not None:
            if parent_id:
                if parent_id == manual_id or self.get(parent_id)["parent_id"] or self.extras(manual_id):
                    raise ManualError("An extra belongs to a main manual, and a manual with extras cannot become one.")
            values["parent_id"] = parent_id or None
        if values:
            with self._lock, self.index.writing():
                self.index.update(manual_id, values)
        return self.get(manual_id)

    def delete(self, manual_id: int) -> dict:
        manual = self.get(manual_id)
        with self._lock:  # also for the files: a new manual may get this number
            with self.index.writing():
                self.index.delete(manual_id)
            self.path(manual_id).unlink(missing_ok=True)
            (self.thumbs / f"{manual_id}.jpg").unlink(missing_ok=True)
        return manual

    # ---- reading -------------------------------------------------------------

    def get(self, manual_id: int) -> dict:
        manual = self.index.get(manual_id)
        if not manual:
            raise ManualError(f"There is no manual #{manual_id}.")
        return _public(manual)

    def outline(self, manual_id: int) -> list[dict]:
        self.get(manual_id)
        out = []
        for line in filter(None, self.index.outline(manual_id).split("\n")):
            depth, page, title = line.split("\t", 2)
            out.append({"depth": int(depth), "page": int(page), "title": title})
        return out

    def list(self, query: str = "", category: str = "") -> list[dict]:
        return [_public(m) for m in self.index.list(words_of(query)[:MAX_QUERY_WORDS], storable(category))]

    def extras(self, manual_id: int) -> list[dict]:
        return [_public(m) for m in self.index.extras(manual_id)]

    def categories(self) -> list[str]:
        return self.index.categories()

    def pages(self, manual_id: int, start: int, end: int) -> list[dict]:
        self.get(manual_id)
        return self.index.pages(manual_id, start, end)

    def search(self, query: str, limit: int = 10, manual_id: int | None = None) -> list[dict]:
        """Full-text search over every page, best matches first.

        All words must appear on a page; if nothing matches, any word will do.
        Words in a manual's title, brand, model or category also count, so
        "dishwasher descale" finds the descaling page of the dishwasher manual.
        """
        limit = max(1, min(limit, 50))
        words = list(dict.fromkeys(words_of(query)))[:MAX_QUERY_WORDS]
        if not words:
            return []
        only = None if manual_id is None else [manual_id]
        with self.index.reading():
            hits = []
            if only is None and len(words) > 1:
                hits = self._search_named(words, limit)
            hits = (hits or self.index.search(words, False, only, limit)
                    or (self.index.search(words, True, only, limit) if len(words) > 1 else []))
            titles: dict[int, str] = {}
            for mid, _, _ in hits:
                if mid not in titles:
                    m = self.get(mid)
                    titles[mid] = f"{self.get(m['parent_id'])['title']} · {m['title']}" if m["parent_id"] else m["title"]
        return [{"manual_id": mid, "title": titles[mid], "page": max(1, page), "snippet": text}
                for mid, page, text in hits]

    def _search_named(self, words: list[str], limit: int) -> list[tuple[int, int, str]]:
        """Take the words that name a manual as the choice of manual, and look for the others in it."""
        named: set[int] | None = None
        others = []
        for word in words:
            ids = self.index.named(word)
            both = ids if named is None else named & ids
            if both:
                named = both
            else:
                others.append(word)
        if named is None:
            return []
        return self.index.search(others or words, False, sorted(named), limit)


def _public(manual: dict) -> dict:
    return {**manual, "scanned": manual["pages"] > 0 and manual["text_pages"] < max(1, manual["pages"] // 4)}
