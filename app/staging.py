"""Hold an uploaded card photo while the user decides how it should be cropped.

Auto-crop is a guess. To let someone correct it, the untouched original has to
stay around between the scan and the save, so the crop can be re-cut from full
resolution each time the corners move rather than recropping a crop.

A staged photo is two files under data/photo-staging:
    <token>.jpg    the original, EXIF-corrected and size-capped
    <token>.json   {"quad": [[x,y] x4] or null}   corners in 0..1 of the original

Tokens are server-generated; anything that isn't one is refused. Stale entries
are swept on startup and on each new scan, so an abandoned form leaves nothing.
"""
import json
import os
import re
import secrets
import time

import cv2
import numpy as np
from PIL import Image

from . import autocrop as autocrop_mod
from . import images
from .db import DATA_DIR

STAGING_DIR = os.path.join(DATA_DIR, "photo-staging")
MAX_EDGE = 2400          # plenty for a card; keeps re-warping fast
MAX_AGE_SECONDS = 6 * 3600
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{10,64}$")


def _paths(token):
    return (os.path.join(STAGING_DIR, f"{token}.jpg"),
            os.path.join(STAGING_DIR, f"{token}.json"))


def valid_token(token):
    return bool(token) and bool(TOKEN_RE.match(token))


def sweep():
    """Drop staged photos older than MAX_AGE_SECONDS."""
    if not os.path.isdir(STAGING_DIR):
        return
    cutoff = time.time() - MAX_AGE_SECONDS
    for fn in os.listdir(STAGING_DIR):
        path = os.path.join(STAGING_DIR, fn)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def _norm_quad(quad, w, h):
    return [[round(float(x) / w, 6), round(float(y) / h, 6)] for x, y in quad]


def _denorm_quad(quad, w, h):
    return np.array([[float(x) * w, float(y) * h] for x, y in quad], dtype="float32")


def stage(raw_bytes, auto_crop=True):
    """Store the original and detect the card. Returns a dict or None.

    {token, quad (normalized or None), rotate, confidence, width, height} --
    quad is the detected card, which the browser shows as draggable corners,
    and confidence is how much evidence stood behind it.
    """
    img = images.decode(raw_bytes)
    if img is None:
        return None
    img.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)

    os.makedirs(STAGING_DIR, exist_ok=True)
    token = secrets.token_urlsafe(12)
    jpg, meta = _paths(token)
    img.save(jpg, "JPEG", quality=92, optimize=True)

    quad, rotate, confidence = None, 0, 0.0
    if auto_crop:
        try:
            found, confidence = autocrop_mod.find_card_scored(
                images._pil_to_bgr(img))
            if found is not None:
                quad = _norm_quad(found, img.width, img.height)
                # A card shot sideways reads as portrait; start it turned back.
                if autocrop_mod.quad_is_portrait(found):
                    rotate = 90
        except Exception:
            quad, confidence = None, 0.0

    _write_meta(token, quad, rotate, confidence)
    return {"token": token, "quad": quad, "rotate": rotate,
            "confidence": round(float(confidence), 3),
            "width": img.width, "height": img.height}


def stage_image(img, quad=None, rotate=0, confidence=1.0, source=""):
    """Stage an image that is already in hand, with a crop already decided.

    Used to reopen a saved card for re-cropping: the photo and the corners it
    was cut at both come from storage rather than from a fresh upload, so
    nothing is detected again and the editor opens where the person left it.
    """
    if img is None:
        return None
    img = img.copy()
    img.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
    os.makedirs(STAGING_DIR, exist_ok=True)
    token = secrets.token_urlsafe(12)
    jpg, _meta = _paths(token)
    try:
        img.save(jpg, "JPEG", quality=92, optimize=True)
    except OSError:
        return None
    _write_meta(token, quad, rotate, confidence, source)
    return token


def load_original(token):
    if not valid_token(token):
        return None
    jpg, _meta = _paths(token)
    if not os.path.isfile(jpg):
        return None
    try:
        return Image.open(jpg).convert("RGB")
    except Exception:
        return None


def _write_meta(token, quad, rotate, confidence=None, source=None):
    _jpg, meta = _paths(token)
    previous = _read_meta(token) if (confidence is None or source is None) else None
    if confidence is None:
        confidence = previous["confidence"] if previous else 0.0
    if source is None:
        source = previous["source"] if previous else ""
    with open(meta, "w") as fh:
        json.dump({"quad": quad, "rotate": int(rotate) % 360,
                   "confidence": round(float(confidence), 3),
                   # Where this photo came from, when it was reopened from an
                   # already-stored original: re-cropping shouldn't re-encode
                   # and replace the master copy every time.
                   "source": source or ""}, fh)


def _read_meta(token):
    if not valid_token(token):
        return None
    _jpg, meta = _paths(token)
    if not os.path.isfile(meta):
        return None
    try:
        with open(meta) as fh:
            d = json.load(fh)
        return {"quad": d.get("quad"),
                "rotate": int(d.get("rotate") or 0) % 360,
                "confidence": float(d.get("confidence") or 0.0),
                "source": d.get("source") or ""}
    except Exception:
        return None


def get_quad(token):
    if not valid_token(token):
        return None
    meta = _read_meta(token)
    return meta["quad"] if meta else None


def set_crop(token, quad, rotate=None, confidence=None):
    """Store corners (normalized, 4 pairs) or None for 'use the whole photo'.

    confidence=1.0 marks corners a person placed themselves, which stops the
    form from going on calling them a guess.
    """
    current = _read_meta(token)
    if current is None:
        return False
    clean = None
    if quad is not None:
        try:
            pts = [[min(1.0, max(0.0, float(x))), min(1.0, max(0.0, float(y)))]
                   for x, y in quad]
        except (TypeError, ValueError):
            return False
        if len(pts) != 4:
            return False
        clean = pts
    deg = current["rotate"] if rotate is None else int(rotate) % 360
    if deg not in (0, 90, 180, 270):
        deg = 0
    _write_meta(token, clean, deg, confidence)
    return True


def render(token):
    """(PIL image, was_cropped) for the staged photo at its current corners."""
    img = load_original(token)
    if img is None:
        return None, False
    meta = _read_meta(token) or {"quad": None, "rotate": 0}
    out, cropped = img, False
    if meta["quad"]:
        pts = _denorm_quad(meta["quad"], img.width, img.height)
        try:
            warped = autocrop_mod.warp(images._pil_to_bgr(img), pts,
                                       auto_rotate=False)
            out, cropped = images._bgr_to_pil(warped), True
        except Exception:
            out, cropped = img, False
    if meta["rotate"]:
        out = out.rotate(-meta["rotate"], expand=True)
    return out, cropped


def discard(token):
    if not valid_token(token):
        return
    for path in _paths(token):
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass
