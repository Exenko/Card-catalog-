"""Find the business card in a photo, straighten it, and cut the rest away.

A phone photo of a card on a table is mostly table, usually at an angle. This
locates the card's four corners, corrects the perspective, and returns just the
card -- which makes the library grid look like a shelf of cards rather than a
shelf of tabletops, and measurably helps OCR.

Two rules shape everything here:

1. A wrong crop is worse than no crop. A photo kept whole is obviously
   untouched; a confident crop of the notebook under the card has to be
   spotted before it can be fixed. So a candidate has to earn its way past a
   score threshold, and anything short of that returns the original.
2. The biggest rectangle in the frame is usually not the card. Tables,
   notebooks, mats, posters and the frame itself are all bigger. Candidates
   are scored on evidence -- are all four edges really there, does the card
   stand out from what surrounds it, are the corners square, did more than one
   detector agree -- and size is only a mild tiebreak.
"""
import cv2
import numpy as np

# A detection has to look like a card to be considered at all.
MIN_AREA_FRAC = 0.028  # a card held well back from the lens is still small
MAX_AREA_FRAC = 0.92   # larger and the card already fills the frame; leave it
MIN_RATIO = 1.02       # long/short edge. ISO 7810 cards are 1.586, US 1.75,
MAX_RATIO = 2.70       # but artists use square-ish and tall cards too.
WORK_EDGE = 1000       # detect on a downscaled copy, crop the full-size one

# How much evidence is enough. Tuned on tools/bench_autocrop.py; raising it
# trades crops for safety, lowering it trades safety for crops.
ACCEPT_SCORE = 0.52
MIN_EDGE_SUPPORT = 0.25   # the weakest of the four edges must still be real


def _order_corners(pts):
    """Return the four points as top-left, top-right, bottom-right, bottom-left."""
    pts = np.array(pts, dtype="float32").reshape(4, 2)
    out = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    out[0] = pts[np.argmin(s)]        # tl has the smallest x+y
    out[2] = pts[np.argmax(s)]        # br the largest
    d = np.diff(pts, axis=1)
    out[1] = pts[np.argmin(d)]        # tr has the smallest y-x
    out[3] = pts[np.argmax(d)]
    return out


def _quad_is_plausible(quad, frame_area):
    area = cv2.contourArea(quad.astype("float32"))
    if not (MIN_AREA_FRAC * frame_area <= area <= MAX_AREA_FRAC * frame_area):
        return False
    tl, tr, br, bl = quad
    widths = [np.linalg.norm(tr - tl), np.linalg.norm(br - bl)]
    heights = [np.linalg.norm(bl - tl), np.linalg.norm(br - tr)]
    w, h = max(widths), max(heights)
    if min(w, h) < 36:
        return False
    # Opposite edges should be roughly equal -- guards against grabbing a
    # shadow or a table edge that merely happens to be large.
    if min(widths) / max(widths) < 0.55 or min(heights) / max(heights) < 0.55:
        return False
    ratio = max(w, h) / min(w, h)
    return MIN_RATIO <= ratio <= MAX_RATIO


# ---------------------------------------------------------------- edge maps

def _edge_maps(bgr, gray):
    """Several ways of seeing the card's outline.

    Luminance edges disappear when a pale card sits on a pale desk (or a dark
    one on a dark desk), so colour, local-contrast and shadow channels are
    tried too. Each map is cheap; scoring decides which one was right.
    """
    maps = []
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)

    # 1/2. Canny with image-derived thresholds, then a permissive pass.
    med = float(np.median(blurred))
    maps.append(cv2.Canny(blurred, int(max(0, 0.66 * med)),
                          int(min(255, 1.33 * med))))
    maps.append(cv2.Canny(blurred, 30, 90))

    # 3. A very low threshold, for the faint seam of a pale card on a pale
    #    cloth where the only cue is a soft shadow.
    maps.append(cv2.Canny(cv2.bilateralFilter(gray, 9, 60, 60), 10, 40))

    # 4. Otsu: a card much lighter or darker than the desk.
    _t, otsu = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    maps.append(cv2.Canny(otsu, 50, 150))

    # 5. CLAHE lifts local contrast, which is what a same-tone desk destroys.
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)
    maps.append(cv2.Canny(cv2.GaussianBlur(clahe, (5, 5), 0), 30, 90))

    # 6. Adaptive threshold: survives a light gradient across the table.
    adapt = cv2.adaptiveThreshold(blurred, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                  cv2.THRESH_BINARY, 51, 6)
    maps.append(cv2.Canny(adapt, 50, 150))

    # 7. Scharr gradient magnitude: finds soft edges Canny's thresholds miss.
    _t, grad = cv2.threshold(_grad_mag(blurred), 0, 255,
                             cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    maps.append(grad)

    # 8/9. Colour channels: a warm card on a cool desk differs in a/b even
    #      when it matches in brightness.
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    for ch in (1, 2):
        c = cv2.GaussianBlur(lab[:, :, ch], (5, 5), 0)
        if float(c.std()) < 1.2:
            continue          # flat channel, nothing to find
        _t, binc = cv2.threshold(c, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        maps.append(cv2.Canny(binc, 50, 150))

    # 10. Saturation, for a colourful card on a neutral desk.
    sat = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)[:, :, 1]
    if float(sat.std()) >= 1.2:
        _t, bins = cv2.threshold(cv2.GaussianBlur(sat, (5, 5), 0), 0, 255,
                                 cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        maps.append(cv2.Canny(bins, 50, 150))
    return maps


def _grad_mag(gray8):
    gx = cv2.Scharr(gray8, cv2.CV_32F, 1, 0)
    gy = cv2.Scharr(gray8, cv2.CV_32F, 0, 1)
    mag = cv2.magnitude(gx, gy)
    return cv2.normalize(mag, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)


def _candidates(bgr, gray):
    """Yield (quad, strategy_index) from every edge strategy."""
    kernel = np.ones((5, 5), np.uint8)
    for idx, edges in enumerate(_edge_maps(bgr, gray)):
        closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel, iterations=2)
        contours, _ = cv2.findContours(closed, cv2.RETR_LIST,
                                       cv2.CHAIN_APPROX_SIMPLE)
        for c in sorted(contours, key=cv2.contourArea, reverse=True)[:10]:
            peri = cv2.arcLength(c, True)
            if peri < 80:
                continue
            hull = cv2.convexHull(c)
            for shape in (c, hull):
                got = False
                for eps in (0.02, 0.03, 0.045, 0.06):
                    approx = cv2.approxPolyDP(shape, eps * peri, True)
                    if len(approx) == 4 and cv2.isContourConvex(approx):
                        yield approx.reshape(4, 2).astype("float32"), idx
                        got = True
                        break
                if not got:
                    rect = cv2.minAreaRect(shape)
                    box = cv2.boxPoints(rect).astype("float32")
                    boxa = cv2.contourArea(box)
                    if boxa > 0 and cv2.contourArea(shape) > 0.80 * boxa:
                        yield box, idx


# ----------------------------------------------------------------- scoring

def _shrunk(quad, k):
    """The quad scaled about its own centre."""
    c = quad.mean(axis=0)
    return (quad - c) * k + c


def _edge_threshold(grad):
    """What counts as a real edge *in this photo*.

    An absolute cutoff is useless here. A dark card on black cloth has a true
    outline barely above the sensor noise, while a white card on wood has one
    twenty times stronger; worse, the gradient map is min-max normalised, so a
    single blown-out highlight anywhere in the frame flattens everything else.
    Judging each edge against the photo's own strongest edges fixes both.
    """
    return max(6.0, 0.40 * float(np.percentile(grad, 97)))


def _edge_support(quad, grad, thr):
    """How much of each edge actually sits on a brightness discontinuity.

    Returns (weakest edge, mean edge). A real card has all four; a table edge
    or a shadow boundary typically has one or two and the rest are invention.
    """
    h, w = grad.shape[:2]
    per_edge = []
    for i in range(4):
        p, q = quad[i], quad[(i + 1) % 4]
        d = q - p
        length = float(np.linalg.norm(d))
        if length < 8:
            return 0.0, 0.0
        n = max(14, int(length / 4))
        ts = np.linspace(0.06, 0.94, n)[:, None]      # skip the corners
        pts = p + d * ts
        normal = np.array([-d[1], d[0]]) / length
        best = np.zeros(n, np.float32)
        for off in (-3.0, -1.5, 0.0, 1.5, 3.0):
            sp = pts + normal * off
            xs = np.clip(sp[:, 0].astype(np.int32), 0, w - 1)
            ys = np.clip(sp[:, 1].astype(np.int32), 0, h - 1)
            best = np.maximum(best, grad[ys, xs])
        per_edge.append(float((best > thr).mean()))
    return min(per_edge), float(np.mean(per_edge))


def _refine(quad, grad, thr, max_shift=22.0):
    """Slide each of the four edges onto the brightness ridge beside it.

    approxPolyDP rounds corners off by a few pixels, which is invisible in the
    result but not in the measurement: an edge two pixels inside the card has
    no gradient under it, so a correct detection can look like a guess. Each
    edge is swept across its own normal, parked where the gradient is
    strongest, and the corners are re-derived as the intersections of the four
    settled lines. If that makes the quad worse, the original is kept.
    """
    h, w = grad.shape[:2]
    lines = []
    for i in range(4):
        p, q = quad[i], quad[(i + 1) % 4]
        d = q - p
        length = float(np.linalg.norm(d))
        if length < 10:
            return quad
        n = max(14, int(length / 5))
        ts = np.linspace(0.12, 0.88, n)[:, None]
        pts = p + d * ts
        normal = np.array([-d[1], d[0]]) / length
        best_off, best_val = 0.0, -1.0
        for off in np.arange(-6.0, 6.5, 0.5):
            sp = pts + normal * off
            xs = np.clip(sp[:, 0].astype(np.int32), 0, w - 1)
            ys = np.clip(sp[:, 1].astype(np.int32), 0, h - 1)
            val = float(grad[ys, xs].mean())
            if val > best_val:
                best_off, best_val = float(off), val
        if best_val < thr * 0.5:
            best_off = 0.0           # nothing to snap to; leave this edge be
        lines.append((p + normal * best_off, d))

    out = []
    for i in range(4):
        pt = _intersect(lines[(i - 1) % 4], lines[i])
        if pt is None:
            return quad
        out.append(pt)
    refined = np.array(out, dtype="float32")
    if float(np.abs(refined - quad).max()) > max_shift:
        return quad                  # that is a different rectangle, not a nudge
    if not cv2.isContourConvex(refined.astype(np.int32)):
        return quad
    # Only keep the nudge if the edges really did land on more evidence.
    if _edge_support(refined, grad, thr)[1] < _edge_support(quad, grad, thr)[1]:
        return quad
    return refined


def _intersect(a, b):
    """Where two lines, each given as (point, direction), cross."""
    (p1, d1), (p2, d2) = a, b
    denom = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(denom) < 1e-6:
        return None
    t = ((p2[0] - p1[0]) * d2[1] - (p2[1] - p1[1]) * d2[0]) / denom
    return p1 + d1 * t


def _ring_colours(quad, lab):
    """Mean Lab just inside the quad and just outside it."""
    h, w = lab.shape[:2]

    def band(k_outer, k_inner):
        m = np.zeros((h, w), np.uint8)
        cv2.fillPoly(m, [_shrunk(quad, k_outer).astype(np.int32)], 1)
        cv2.fillPoly(m, [_shrunk(quad, k_inner).astype(np.int32)], 0)
        return m

    inner = band(0.97, 0.82)
    outer = band(1.20, 1.04)
    if np.count_nonzero(inner) < 40 or np.count_nonzero(outer) < 40:
        return None, None
    return (cv2.mean(lab, inner)[:3], cv2.mean(lab, outer)[:3])


def _border_contrast(quad, lab):
    """0..1: how different the card's edge is from what surrounds it.

    This is what separates the card from a block of text printed on it -- the
    text block's surroundings are the same paper it sits on.
    """
    a, b = _ring_colours(quad, lab)
    if a is None:
        return 0.0
    dist = float(np.linalg.norm(np.array(a) - np.array(b)))
    return min(1.0, dist / 40.0)


def _squareness(quad):
    """0..1: how close the four corners are to right angles.

    Perspective makes a real card's corners drift from 90 degrees, so this is
    generous -- it exists to throw out rhombuses and slivers, not to insist on
    a head-on shot.
    """
    worst = 0.0
    for i in range(4):
        a = quad[(i - 1) % 4] - quad[i]
        b = quad[(i + 1) % 4] - quad[i]
        na, nb = np.linalg.norm(a), np.linalg.norm(b)
        if na < 1e-6 or nb < 1e-6:
            return 0.0
        cos = float(np.clip(np.dot(a, b) / (na * nb), -1.0, 1.0))
        worst = max(worst, abs(np.degrees(np.arccos(cos)) - 90.0))
    return max(0.0, 1.0 - worst / 45.0)


def _fill_ratio(quad, frame_area):
    """Mild preference for a card that takes up a reasonable part of the frame."""
    frac = cv2.contourArea(quad.astype("float32")) / frame_area
    if frac <= 0:
        return 0.0
    # Peaks around a third of the frame and falls away gently either side.
    return float(np.exp(-((np.log(frac / 0.33)) ** 2) / 2.2))


def _iou(a, b, shape):
    ma = np.zeros(shape, np.uint8)
    mb = np.zeros(shape, np.uint8)
    cv2.fillPoly(ma, [a.astype(np.int32)], 1)
    cv2.fillPoly(mb, [b.astype(np.int32)], 1)
    union = int(np.count_nonzero(ma | mb))
    return int(np.count_nonzero(ma & mb)) / union if union else 0.0


def _contains(outer, inner, shape):
    """True if `inner` sits almost entirely inside `outer`, and is smaller."""
    mo = np.zeros(shape, np.uint8)
    mi = np.zeros(shape, np.uint8)
    cv2.fillPoly(mo, [outer.astype(np.int32)], 1)
    cv2.fillPoly(mi, [inner.astype(np.int32)], 1)
    ai = int(np.count_nonzero(mi))
    if ai == 0 or ai > 0.80 * int(np.count_nonzero(mo)):
        return False
    return int(np.count_nonzero(mi & mo)) > 0.93 * ai


def _score_parts(quad, grad, lab, frame_area, thr):
    weakest, mean_support = _edge_support(quad, grad, thr)
    return {
        "weakest": weakest,
        "support": mean_support,
        "contrast": _border_contrast(quad, lab),
        "square": _squareness(quad),
        "fill": _fill_ratio(quad, frame_area),
    }


def _combine(parts, votes):
    """Weighted evidence, 0..1. Size is deliberately the smallest term."""
    agreement = min(1.0, (votes - 1) / 3.0)
    return (0.34 * parts["support"]
            + 0.16 * parts["weakest"]
            + 0.22 * parts["contrast"]
            + 0.12 * parts["square"]
            + 0.08 * parts["fill"]
            + 0.08 * agreement)


# -------------------------------------------------------------- the search

def find_card_scored(bgr):
    """Return (corners in full-resolution coords, confidence 0..1) or (None, 0)."""
    h, w = bgr.shape[:2]
    scale = WORK_EDGE / max(h, w) if max(h, w) > WORK_EDGE else 1.0
    small = cv2.resize(bgr, None, fx=scale, fy=scale,
                       interpolation=cv2.INTER_AREA) if scale != 1.0 else bgr
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    shape = small.shape[:2]
    frame_area = shape[0] * shape[1]
    grad = _grad_mag(cv2.GaussianBlur(gray, (3, 3), 0))
    thr = _edge_threshold(grad)
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)

    # Collect plausible quads, merging ones that are really the same rectangle
    # seen by different strategies -- agreement is itself evidence.
    merged = []          # [quad, {strategies}]
    for quad, strategy in _candidates(small, gray):
        ordered = _order_corners(quad)
        if not _quad_is_plausible(ordered, frame_area):
            continue
        for entry in merged:
            if _iou(entry[0], ordered, shape) > 0.90:
                entry[1].add(strategy)
                break
        else:
            merged.append([ordered, {strategy}])
    if not merged:
        return None, 0.0

    scored = []
    for quad, strategies in merged:
        quad = _refine(_refine(quad, grad, thr), grad, thr)
        parts = _score_parts(quad, grad, lab, frame_area, thr)
        if parts["weakest"] < MIN_EDGE_SUPPORT:
            continue      # one of its four sides isn't actually in the photo
        scored.append((_combine(parts, len(strategies)), quad, parts))
    if not scored:
        return None, 0.0
    scored.sort(key=lambda s: -s[0])

    # A card is normally resting *on* whatever else is in frame, so when a
    # strong candidate sits inside a larger one, the inner is the card and the
    # outer is the notebook, mat or table it was photographed on.
    best_score, best_quad, _parts = scored[0]
    for score, quad, _p in scored[1:]:
        if score >= 0.82 * best_score and _contains(best_quad, quad, shape):
            best_score, best_quad = score, quad
            break

    if best_score < ACCEPT_SCORE:
        return None, best_score
    return best_quad / scale, best_score


def find_card(bgr):
    """Return the card's 4 corners in full-resolution coords, or None."""
    quad, _score = find_card_scored(bgr)
    return quad


def warp(bgr, quad, auto_rotate=True):
    """Flatten the quadrilateral into an upright rectangle.

    auto_rotate turns a portrait result landscape, which is right when we
    detected the card ourselves but wrong when a person chose the corners --
    they may well have meant a portrait card. The staging path passes False
    and tracks rotation as its own user-controllable value.
    """
    tl, tr, br, bl = quad
    width = int(round(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))))
    height = int(round(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))))
    width, height = max(width, 1), max(height, 1)
    dst = np.array([[0, 0], [width - 1, 0],
                    [width - 1, height - 1], [0, height - 1]], dtype="float32")
    m = cv2.getPerspectiveTransform(quad.astype("float32"), dst)
    out = cv2.warpPerspective(bgr, m, (width, height), flags=cv2.INTER_CUBIC)
    # A card photographed in portrait is usually a landscape card turned.
    if auto_rotate and height > width and height / max(width, 1) > 1.15:
        out = cv2.rotate(out, cv2.ROTATE_90_CLOCKWISE)
    return out


def quad_is_portrait(quad):
    """True if these corners enclose a taller-than-wide rectangle."""
    tl, tr, br, bl = quad
    width = max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))
    height = max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))
    return height > width * 1.15


def autocrop(bgr):
    """(image, cropped?) -- the straightened card, or the original untouched."""
    try:
        quad = find_card(bgr)
    except cv2.error:
        return bgr, False
    if quad is None:
        return bgr, False
    try:
        return warp(bgr, quad), True
    except cv2.error:
        return bgr, False
