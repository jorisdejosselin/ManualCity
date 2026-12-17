import io

import cv2
import numpy as np
from PIL import Image

from app import scan


def photo(tilt: bool = True) -> bytes:
    """A white sheet with drawings, slightly skewed, on a wooden-brown table."""
    img = np.full((1200, 900, 3), (40, 90, 150), np.uint8)
    img += np.random.default_rng(1).integers(0, 30, img.shape, dtype=np.uint8)
    sheet = np.array([[180, 150], [720, 120], [760, 1060], [150, 1090]] if tilt else
                     [[150, 150], [750, 150], [750, 1050], [150, 1050]], np.int32)
    cv2.fillPoly(img, [sheet], (235, 238, 240))
    cv2.rectangle(img, (300, 400), (550, 650), (30, 30, 30), 6)
    cv2.putText(img, "1.", (230, 300), cv2.FONT_HERSHEY_SIMPLEX, 3, (20, 20, 20), 8)
    buf = io.BytesIO()
    Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def test_detects_the_sheet():
    corners = scan.detect(photo())
    expected = [[180 / 900, 150 / 1200], [720 / 900, 120 / 1200], [760 / 900, 1060 / 1200], [150 / 900, 1090 / 1200]]
    assert corners is not None
    for (x, y), (ex, ey) in zip(corners, expected):
        assert abs(x - ex) < 0.03 and abs(y - ey) < 0.03


def test_scan_makes_a_white_page_pdf():
    img, found = scan.scan_page(photo())
    assert found and max(img.size) == scan.LONG_SIDE
    pixels = np.asarray(img)
    assert np.median(pixels) > 240  # the paper is white, the table is gone
    assert pixels.min() < 80  # the drawing is kept
    pdf, missed = scan.scan([photo(), photo(tilt=False)])
    assert pdf.startswith(b"%PDF") and missed == 0


def test_manual_corners_override_detection():
    img, found = scan.scan_page(photo(), corners=[[0.5, 0.5], [0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    assert found


def test_scan_endpoint_attaches_to_parent(client, pdf):
    parent = client.post("/api/manuals", files={"file": ("s.pdf", pdf(["Stove manual text"]), "application/pdf")},
                         data={"title": "Stove", "category": "Kitchen"}).json()
    r = client.post("/api/scans", files=[("photos", ("a.jpg", photo(), "image/jpeg")),
                                         ("photos", ("b.jpg", photo(False), "image/jpeg"))],
                    data={"title": "Installation sheet", "parent_id": str(parent["id"]),
                          "description": "Feet height adjustment drawings"})
    assert r.status_code == 201, r.text
    m = r.json()
    assert m["pages"] == 2 and m["parent_id"] == parent["id"] and m["category"] == "Kitchen"
    assert client.get(f"/api/manuals/{parent['id']}").json()["extras"][0]["id"] == m["id"]
    assert client.get("/api/search", params={"q": "feet height"}).json()["hits"][0]["manual_id"] == m["id"]
    bad = client.post("/api/scans", files=[("photos", ("x.jpg", b"not an image", "image/jpeg"))])
    assert bad.status_code == 400
