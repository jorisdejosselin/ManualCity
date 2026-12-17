"""Turn phone photos of paper pages into a clean, searchable PDF.

Each photo: find the sheet (largest four-cornered shape), straighten it, even out the lighting so the
paper becomes white, then let Tesseract add an invisible text layer (Dutch and English). Without
Tesseract installed the PDF is made without text.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps
from pypdf import PdfWriter

LONG_SIDE = 2339  # A4 at 200 dpi
DPI = 200
OCR_LANGS = os.environ.get("OCR_LANGS", "eng")  # --psm 11 (sparse text) also reads labels scattered between drawings


class ScanError(ValueError):
    pass


def load(data: bytes) -> np.ndarray:
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except Exception as exc:
        raise ScanError("That file is not an image I can read.") from exc
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)


def find_page(img: np.ndarray) -> np.ndarray | None:
    """Corners of the sheet of paper (tl, tr, br, bl) in full-size coordinates, or None.

    GrabCut separates the page (assumed to be roughly in the middle of the photo) from the table
    around it; the outline of that shape is then simplified to four corners.
    """
    h, w = img.shape[:2]
    scale = 500 / max(h, w)
    small = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    mask = np.zeros((sh, sw), np.uint8)
    rect = (int(sw * 0.04), int(sh * 0.04), int(sw * 0.92), int(sh * 0.92))
    try:
        cv2.grabCut(small, mask, rect, np.zeros((1, 65)), np.zeros((1, 65)), 5, cv2.GC_INIT_WITH_RECT)
    except cv2.error:
        return None
    fg = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    hull = cv2.convexHull(max(contours, key=cv2.contourArea))
    if cv2.contourArea(hull) < 0.15 * sh * sw:
        return None
    peri = cv2.arcLength(hull, True)
    for eps in (0.02, 0.03, 0.05, 0.08):
        approx = cv2.approxPolyDP(hull, eps * peri, True)
        if len(approx) == 4:
            return order(approx.reshape(4, 2).astype(np.float32)) / scale
    return None


def order(pts: np.ndarray) -> np.ndarray:
    s, d = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]], dtype=np.float32)


def straighten(img: np.ndarray, quad: np.ndarray) -> np.ndarray:
    tl, tr, br, bl = quad
    width = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    height = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    dst = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], dtype=np.float32)
    return cv2.warpPerspective(img, cv2.getPerspectiveTransform(quad, dst), (width, height), flags=cv2.INTER_CUBIC)


def whiten(img: np.ndarray) -> np.ndarray:
    """Grayscale with shadows and paper tint removed: background white, ink dark, greys kept."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    k = max(31, (min(gray.shape) // 6) | 1)
    background = cv2.medianBlur(cv2.dilate(gray, np.ones((7, 7), np.uint8)), k)
    norm = cv2.divide(gray, background, scale=255)
    lo, hi = np.percentile(norm, 1), 250.0
    out = np.clip((norm.astype(np.float32) - lo) * 255.0 / max(hi - lo, 1), 0, 255).astype(np.uint8)
    return out


def scan_page(data: bytes, corners: list[list[float]] | None = None) -> tuple[Image.Image, bool]:
    """A cleaned page image, and whether the sheet's edges were found.

    corners, if given, are the sheet's four corners as fractions (0..1) of the photo's width and
    height, in any order; otherwise they are detected.
    """
    img = load(data)
    if corners:
        h, w = img.shape[:2]
        quad = order(np.array([[x * w, y * h] for x, y in corners], dtype=np.float32))
    else:
        quad = find_page(img)
    if quad is not None:
        img = straighten(img, quad)
    page = whiten(img)
    h, w = page.shape
    f = LONG_SIDE / max(h, w)
    page = cv2.resize(page, (round(w * f), round(h * f)), interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
    return Image.fromarray(page), quad is not None


def has_ocr() -> bool:
    return shutil.which("tesseract") is not None


def to_pdf(pages: list[Image.Image]) -> bytes:
    if not pages:
        raise ScanError("No photos were given.")
    if not has_ocr():
        buf = io.BytesIO()
        pages[0].save(buf, "PDF", resolution=DPI, save_all=True, append_images=pages[1:])
        return buf.getvalue()
    writer = PdfWriter()
    with tempfile.TemporaryDirectory() as tmp:
        for i, page in enumerate(pages):
            src = Path(tmp) / f"p{i}.jpg"
            page.save(src, "JPEG", quality=82, dpi=(DPI, DPI))
            out = Path(tmp) / f"p{i}"
            subprocess.run(["tesseract", str(src), str(out), "-l", OCR_LANGS, "--dpi", str(DPI), "--psm", "11", "pdf"],
                           check=True, capture_output=True, timeout=300)
            writer.append(str(out) + ".pdf")
        buf = io.BytesIO()
        writer.write(buf)
    return buf.getvalue()


def detect(data: bytes) -> list[list[float]] | None:
    """Detected corners as fractions of the photo (tl, tr, br, bl), for a corner editor."""
    img = load(data)
    quad = find_page(img)
    if quad is None:
        return None
    h, w = img.shape[:2]
    return [[round(float(x) / w, 4), round(float(y) / h, 4)] for x, y in quad]


def scan(photos: list[bytes], corners: list | None = None) -> tuple[bytes, int]:
    """PDF bytes and the number of photos whose sheet edges were not found (kept uncropped)."""
    corners = corners or []
    results = [scan_page(p, corners[i] if i < len(corners) else None) for i, p in enumerate(photos)]
    return to_pdf([img for img, _ in results]), sum(1 for _, found in results if not found)
