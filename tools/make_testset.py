"""Render a hard, labelled set of card photos for measuring auto-crop.

Synthetic, but deliberately adversarial: the cases below are the ones that
actually break edge-based card detection -- a card the same tone as the desk,
a full-bleed dark illustration, a second card in frame, a table edge or a
notebook that is itself a big clean rectangle, glare, soft shadows, and a card
held in a hand. Each photo is saved with the true corners next to it, so a
crop can be scored instead of eyeballed.
"""
import json
import math
import os
import random
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1600, 1200


def _font(size):
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def noise(img, amount=6):
    a = np.asarray(img).astype(np.int16)
    a += np.random.normal(0, amount, a.shape).astype(np.int16)
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


# ---------- backgrounds ----------
def bg_wood(rng):
    img = Image.new("RGB", (W, H), (104, 72, 46))
    d = ImageDraw.Draw(img)
    for y in range(0, H, 9):
        t = rng.randint(-12, 12)
        d.line([(0, y), (W, y)], fill=(104 + t, 72 + t // 2, 46 + t // 3), width=4)
    return img


def bg_white_cloth(rng):
    img = Image.new("RGB", (W, H), (236, 233, 228))
    d = ImageDraw.Draw(img)
    for _ in range(400):
        x, y = rng.randrange(W), rng.randrange(H)
        d.ellipse([x, y, x + rng.randint(4, 14), y + rng.randint(4, 14)],
                  fill=(228 + rng.randint(-6, 6),) * 3)
    return img.filter(ImageFilter.GaussianBlur(1.2))


def bg_black_cloth(rng):
    img = Image.new("RGB", (W, H), (26, 25, 28))
    d = ImageDraw.Draw(img)
    for _ in range(500):
        x, y = rng.randrange(W), rng.randrange(H)
        d.point((x, y), fill=(44 + rng.randint(0, 20),) * 3)
    return img.filter(ImageFilter.GaussianBlur(1.0))


def bg_carpet(rng):
    a = np.random.normal(118, 16, (H, W, 3)).clip(0, 255).astype(np.uint8)
    a[:, :, 0] = (a[:, :, 0] * 0.8).astype(np.uint8)
    return Image.fromarray(a).filter(ImageFilter.GaussianBlur(1.6))


BACKGROUNDS = {"wood": bg_wood, "white cloth": bg_white_cloth,
               "black cloth": bg_black_cloth, "carpet": bg_carpet}


# ---------- card faces ----------
def face_plain(rng, w, h, paper=(250, 247, 240), ink=(28, 28, 36)):
    c = Image.new("RGB", (w, h), paper)
    d = ImageDraw.Draw(c)
    d.text((w // 12, h // 5), "MARISOL VEGA", font=_font(h // 9), fill=ink)
    d.text((w // 12, h // 5 + h // 6), "Moonlit Press", font=_font(h // 14),
           fill=(80, 80, 100))
    d.text((w // 12, int(h * 0.62)), "instagram.com/marisolmakes",
           font=_font(h // 16), fill=(40, 60, 130))
    d.text((w // 12, int(h * 0.75)), "hello@marisolmakes.com",
           font=_font(h // 16), fill=(70, 70, 70))
    return c


def face_full_bleed_dark(rng, w, h):
    """An illustration printed edge to edge -- no white border to find."""
    a = np.zeros((h, w, 3), np.uint8)
    for y in range(h):
        a[y, :] = (18 + y * 20 // h, 14 + y * 26 // h, 34 + y * 40 // h)
    c = Image.fromarray(a)
    d = ImageDraw.Draw(c)
    for _ in range(60):
        x, y = rng.randrange(w), rng.randrange(h // 2)
        d.point((x, y), fill=(230, 230, 250))
    d.ellipse([w * 0.6, h * 0.1, w * 0.6 + h * 0.3, h * 0.1 + h * 0.3],
              fill=(240, 236, 220))
    d.text((w // 14, int(h * 0.68)), "KITSUNE STUDIO", font=_font(h // 10),
           fill=(245, 242, 235))
    d.text((w // 14, int(h * 0.84)), "ko-fi.com/kitsune", font=_font(h // 18),
           fill=(200, 200, 230))
    return c


def face_cream(rng, w, h):
    return face_plain(rng, w, h, paper=(232, 228, 219), ink=(60, 55, 50))


def face_near_black(rng, w, h):
    return face_plain(rng, w, h, paper=(34, 32, 38), ink=(226, 222, 232))


FACES = {"plain": face_plain, "full bleed": face_full_bleed_dark,
         "cream": face_cream, "dark card": face_near_black}


# ---------- placement ----------
def place(base, card, cx, cy, scale, rot_deg, tilt, rng, shadow=True):
    """Paste the card with a perspective tilt; return its true corners."""
    # Jitter everything a little, so a different seed is a different photo
    # rather than the same photo with different noise.
    cx += rng.randint(-70, 70)
    cy += rng.randint(-55, 55)
    scale *= 1.0 + rng.uniform(-0.10, 0.10)
    rot_deg += rng.uniform(-6, 6)
    tilt *= 1.0 + rng.uniform(-0.3, 0.3)
    w, h = card.size
    tw, th = int(w * scale), int(h * scale)
    card = card.resize((tw, th), Image.LANCZOS)

    # Perspective: squeeze one edge to fake a camera looking down at an angle.
    src = [(0, 0), (tw, 0), (tw, th), (0, th)]
    k = tilt * tw
    dst = [(k, 0), (tw - k * 0.3, 0), (tw, th), (0, th)]
    coeffs = _perspective_coeffs(dst, src)
    card = card.transform((tw, th), Image.PERSPECTIVE, coeffs,
                          Image.BICUBIC, fillcolor=None)
    corners = dst

    layer = Image.new("RGBA", (tw, th))
    layer.paste(card, (0, 0))
    mask = Image.new("L", (tw, th), 0)
    ImageDraw.Draw(mask).polygon(corners, fill=255)
    layer.putalpha(mask)

    layer = layer.rotate(rot_deg, expand=True, resample=Image.BICUBIC)
    ox, oy = cx - layer.width // 2, cy - layer.height // 2

    if shadow:
        sh = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        sh.paste((0, 0, 0, 120), (0, 0), layer.split()[3])
        sh = sh.filter(ImageFilter.GaussianBlur(11))
        base.alpha_composite(sh, (ox + 9, oy + 11))
    base.alpha_composite(layer, (ox, oy))

    # Track the corners through rotate(expand) the same way Pillow does.
    th_rad = math.radians(rot_deg)
    ccx, ccy = tw / 2, th / 2
    ncx, ncy = layer.width / 2, layer.height / 2
    out = []
    for x, y in corners:
        dx, dy = x - ccx, y - ccy
        rx = dx * math.cos(th_rad) + dy * math.sin(th_rad)
        ry = -dx * math.sin(th_rad) + dy * math.cos(th_rad)
        out.append([ox + ncx + rx, oy + ncy + ry])
    return out


def _perspective_coeffs(src, dst):
    m = []
    for (sx, sy), (dx, dy) in zip(src, dst):
        m.append([sx, sy, 1, 0, 0, 0, -dx * sx, -dx * sy])
        m.append([0, 0, 0, sx, sy, 1, -dy * sx, -dy * sy])
    A = np.array(m, float)
    B = np.array(dst, float).reshape(8)
    return np.linalg.solve(A, B).tolist()


def glare(base, rng):
    g = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(g)
    x, y = rng.randrange(W // 3, W * 2 // 3), rng.randrange(H // 4, H // 2)
    d.ellipse([x, y, x + 420, y + 260], fill=(255, 255, 255, 110))
    base.alpha_composite(g.filter(ImageFilter.GaussianBlur(45)))


def clutter_rect(base, rng, fill, box):
    d = ImageDraw.Draw(base)
    d.rectangle(box, fill=fill + (255,))


CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


@case("plain card on wood")
def c1(rng, base):
    return place(base, face_plain(rng, 900, 520), 800, 600, 1.0, -7, 0.05, rng)


@case("pale card on white cloth")
def c2(rng, base):
    return place(base, face_cream(rng, 900, 520), 790, 610, 0.95, 5, 0.06, rng)


@case("dark card on black cloth")
def c3(rng, base):
    return place(base, face_near_black(rng, 900, 520), 800, 600, 0.95, -4, 0.04, rng)


@case("full-bleed art on wood")
def c4(rng, base):
    return place(base, face_full_bleed_dark(rng, 900, 520), 800, 600, 1.0, 9, 0.07, rng)


@case("steep angle")
def c5(rng, base):
    return place(base, face_plain(rng, 900, 520), 800, 620, 1.05, -13, 0.22, rng)


@case("small, shot from back")
def c6(rng, base):
    return place(base, face_plain(rng, 900, 520), 820, 600, 0.42, 11, 0.05, rng)


@case("fills the frame")
def c7(rng, base):
    return place(base, face_plain(rng, 900, 520), 800, 600, 1.68, 2, 0.03, rng)


@case("second card in frame")
def c8(rng, base):
    place(base, face_cream(rng, 900, 520), 1240, 980, 0.8, 16, 0.05, rng)
    return place(base, face_plain(rng, 900, 520), 680, 500, 1.0, -6, 0.06, rng)


@case("notebook behind it")
def c9(rng, base):
    clutter_rect(base, rng, (40, 44, 58), (120, 150, 1450, 1080))
    return place(base, face_plain(rng, 900, 520), 800, 600, 0.9, -5, 0.05, rng)


@case("table edge across frame")
def c10(rng, base):
    clutter_rect(base, rng, (176, 172, 164), (0, 0, W, 300))
    return place(base, face_plain(rng, 900, 520), 800, 720, 0.95, 6, 0.05, rng)


@case("hard glare")
def c11(rng, base):
    q = place(base, face_plain(rng, 900, 520), 800, 600, 1.0, -8, 0.06, rng)
    glare(base, rng)
    return q


@case("deep shadow, low light")
def c12(rng, base):
    q = place(base, face_plain(rng, 900, 520), 800, 600, 1.0, 7, 0.05, rng)
    dark = Image.new("RGBA", base.size, (0, 0, 20, 110))
    base.alpha_composite(dark)
    return q


@case("card in a hand")
def c13(rng, base):
    q = place(base, face_plain(rng, 900, 520), 800, 560, 0.95, -5, 0.05, rng)
    d = ImageDraw.Draw(base)
    for i in range(4):
        x = 560 + i * 150
        d.rounded_rectangle([x, 760, x + 110, 1180], 50, fill=(196, 152, 122, 255))
    return q


@case("cream card on carpet")
def c14(rng, base):
    return place(base, face_cream(rng, 900, 520), 800, 600, 0.95, -9, 0.06, rng)


@case("tall card")
def c15(rng, base):
    return place(base, face_plain(rng, 560, 900), 800, 600, 0.9, 4, 0.05, rng)


@case("square-ish card")
def c16(rng, base):
    return place(base, face_plain(rng, 760, 620), 800, 600, 0.95, -6, 0.05, rng)


@case("off-centre, near the edge")
def c17(rng, base):
    return place(base, face_plain(rng, 900, 520), 420, 340, 0.9, 12, 0.06, rng)


@case("busy table, three objects")
def c18(rng, base):
    clutter_rect(base, rng, (210, 70, 70), (60, 60, 420, 300))
    clutter_rect(base, rng, (60, 90, 170), (1180, 820, 1560, 1150))
    place(base, face_near_black(rng, 900, 520), 1280, 300, 0.6, 22, 0.05, rng)
    return place(base, face_plain(rng, 900, 520), 740, 680, 0.95, -4, 0.05, rng)


@case("blurry phone grab")
def c19(rng, base):
    q = place(base, face_plain(rng, 900, 520), 800, 600, 1.0, -6, 0.06, rng)
    return q, 3.0        # blur applied by the caller


@case("white card on white, no shadow")
def c20(rng, base):
    return place(base, face_plain(rng, 900, 520), 800, 600, 0.95, 3, 0.04, rng,
                 shadow=False)


BG_FOR = {
    "plain card on wood": "wood", "pale card on white cloth": "white cloth",
    "dark card on black cloth": "black cloth", "full-bleed art on wood": "wood",
    "steep angle": "wood", "small, shot from back": "wood",
    "fills the frame": "wood", "second card in frame": "wood",
    "notebook behind it": "wood", "table edge across frame": "wood",
    "hard glare": "wood", "deep shadow, low light": "wood",
    "card in a hand": "carpet", "cream card on carpet": "carpet",
    "tall card": "wood", "square-ish card": "wood",
    "off-centre, near the edge": "wood", "busy table, three objects": "wood",
    "blurry phone grab": "wood", "white card on white, no shadow": "white cloth",
}


def main(out_dir, seed_base=1000):
    """seed_base changes the grain, lighting and jitter of every photo, so a
    second set can be generated as a holdout and the detector checked against
    photos it was not tuned on."""
    os.makedirs(out_dir, exist_ok=True)
    index = []
    for i, (name, fn) in enumerate(CASES):
        rng = random.Random(seed_base + i)
        np.random.seed(seed_base + i)
        base = BACKGROUNDS[BG_FOR[name]](rng).convert("RGBA")
        res = fn(rng, base)
        blur = 0.0
        if isinstance(res, tuple):
            quad, blur = res
        else:
            quad = res
        img = base.convert("RGB")
        if blur:
            img = img.filter(ImageFilter.GaussianBlur(blur))
        img = noise(img, 5)
        slug = "%02d-%s.jpg" % (i + 1, name.replace(" ", "-").replace(",", ""))
        img.save(os.path.join(out_dir, slug), quality=88)
        index.append({"file": slug, "case": name,
                      "background": BG_FOR[name],
                      "quad": [[round(x, 1), round(y, 1)] for x, y in quad]})
    with open(os.path.join(out_dir, "index.json"), "w") as f:
        json.dump(index, f, indent=1)
    print("wrote %d photos to %s" % (len(index), out_dir))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "testset",
         int(sys.argv[2]) if len(sys.argv) > 2 else 1000)
