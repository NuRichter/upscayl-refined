"""Editorial face masks for presentation images.

Upscayl Refined never alters the images a model sees. Faces are covered only in
*presentation derivatives* (README figures, reports, comparison sheets), and
the same mask geometry and palette are applied to every method being compared.

Design ("cinematic editorial privacy"):
  * a fully opaque matte panel with softly rounded corners, sized from a
    human-verified face box with generous padding for hair and forehead;
  * a fine 45-degree halftone pattern that is purely synthetic: it does not
    sample, blur or pixelate the pixels underneath, so nothing of the face
    can be recovered from it;
  * a hairline inset frame and, on large panels, a small catalogue label;
  * a restrained palette (warm ivory, charcoal, midnight navy, muted bronze,
    deep teal, sunset amber, neutral grey), chosen once per photograph from the
    original and then frozen so every compared output gets the same colour.

``selftest`` proves the panel interior is independent of the input: masking
an all-black and a random-noise image must give identical interior pixels.

    python qa/anonymize.py selftest
    python qa/anonymize.py freeze-palettes --geometry G.json --images DIR
    python qa/anonymize.py render --geometry G.json --images DIR --out DIR [--max-side 2048]
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFont, ImageOps

PALETTES = {
    "ivory": dict(base=(236, 230, 216), dot=(219, 211, 194), line=(128, 116, 98), text=(104, 94, 80)),
    "charcoal": dict(base=(40, 40, 43), dot=(58, 58, 62), line=(150, 146, 138), text=(196, 190, 180)),
    "navy": dict(base=(27, 36, 62), dot=(41, 53, 86), line=(164, 172, 196), text=(200, 206, 222)),
    "bronze": dict(base=(126, 96, 62), dot=(142, 111, 75), line=(232, 214, 186), text=(240, 228, 206)),
    "teal": dict(base=(30, 74, 86), dot=(42, 92, 106), line=(184, 210, 210), text=(214, 232, 230)),
    "amber": dict(base=(184, 118, 42), dot=(198, 136, 64), line=(255, 234, 200), text=(255, 242, 220)),
    "grey": dict(base=(118, 118, 118), dot=(104, 104, 104), line=(222, 222, 222), text=(236, 236, 236)),
}

# padding around a tight detector box: width x1.35, height x1.45, centre raised
# by 8 % of the box height so hairline and forehead are covered without the
# panel swallowing neck and shoulders (verified visually on the challenge set).
PAD_W, PAD_H, LIFT = 1.35, 1.45, 0.08


def _font(size: int) -> ImageFont.ImageFont:
    for name in ("bahnschrift.ttf", "segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def panel_rect(r: dict, scale: float, W: int, H: int) -> tuple[int, int, int, int]:
    """Padded panel rectangle (x0, y0, x1, y1) in the target image's pixels."""
    x, y, w, h = (r[k] * scale for k in ("x", "y", "w", "h"))
    cx, cy = x + w / 2, y + h / 2 - LIFT * h
    pw, ph = w * PAD_W, max(h * PAD_H, w * PAD_W)
    x0, y0 = max(0, math.floor(cx - pw / 2)), max(0, math.floor(cy - ph / 2))
    x1, y1 = min(W, math.ceil(cx + pw / 2)), min(H, math.ceil(cy + ph / 2))
    return x0, y0, x1, y1


def _panel(w: int, h: int, pal: dict, label: str | None) -> tuple[Image.Image, Image.Image]:
    """Return (rgb, alpha) of one panel. Content depends only on size, palette and label."""
    ss = 4
    m = min(w, h)
    radius = 0.28 * m
    a = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(a).rounded_rectangle([0, 0, w * ss - 1, h * ss - 1], radius=radius * ss, fill=255)
    alpha = a.resize((w, h), Image.Resampling.LANCZOS)

    k = 2  # draw the pattern at 2x and downsample for smooth dots
    rgb = Image.new("RGB", (w * k, h * k), pal["base"])
    d = ImageDraw.Draw(rgb)
    step = max(3.0, m / 14.0) * k
    # 45-degree lattice; dot radius follows a diagonal gradient (synthetic, image-independent)
    diag = (w + h) * k
    for i in range(-int(diag / step) - 2, int(diag / step) + 3):
        for j in range(-int(diag / step) - 2, int(diag / step) + 3):
            u, v = i * step, j * step
            px, py = (u - v) / math.sqrt(2) + w * k / 2, (u + v) / math.sqrt(2) + h * k / 2
            if -step < px < w * k + step and -step < py < h * k + step:
                t = min(1.0, max(0.0, (px / (w * k) + py / (h * k)) / 2))
                rad = step * (0.10 + 0.30 * t)
                d.ellipse([px - rad, py - rad, px + rad, py + rad], fill=pal["dot"])
    rgb = rgb.resize((w, h), Image.Resampling.LANCZOS)

    d = ImageDraw.Draw(rgb)
    inset = max(2, round(0.07 * m))
    lw = max(1, round(m / 110))
    d.rounded_rectangle([inset, inset, w - 1 - inset, h - 1 - inset], radius=max(1, radius - inset),
                        outline=pal["line"], width=lw)
    if label and m >= 90:
        f = _font(max(9, round(m / 11)))
        tw = d.textlength(label, font=f)
        if tw < w - 2 * inset - 8:
            d.text(((w - tw) / 2, h - inset - lw - f.size * 1.6), label, fill=pal["text"], font=f)
    return rgb, alpha


def apply_masks(im: Image.Image, regions: list[dict], palette: str, scale: float = 1.0,
                tag: str | None = None, mask_silhouettes: bool = False) -> Image.Image:
    """Return a copy of ``im`` (RGB) with an opaque editorial panel over every region.

    ``regions`` are in the coordinates of the original photo; ``scale`` maps them
    to ``im`` (e.g. 4.0 for a x4 output, 0.25 for a thumbnail).
    """
    out = im.convert("RGB").copy()
    pal = PALETTES[palette]
    n = 0
    for r in regions:
        if r.get("kind") == "silhouette" and not mask_silhouettes:
            continue
        n += 1
        x0, y0, x1, y1 = panel_rect(r, scale, out.width, out.height)
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        label = f"{tag} · {n:02d}" if tag else None
        rgb, alpha = _panel(x1 - x0, y1 - y0, pal, label)
        out.paste(rgb, (x0, y0), alpha)
    return out


def choose_palette(im: Image.Image, regions: list[dict]) -> str:
    """Pick a palette from the scene around the faces (not from the faces)."""
    a = np.asarray(im.convert("RGB").resize((256, max(1, round(256 * im.height / im.width)))), dtype=np.float32)
    sx = 256 / im.width
    ring = np.zeros(a.shape[:2], bool)
    for r in regions:
        x0, y0, x1, y1 = panel_rect(r, sx, a.shape[1], a.shape[0])
        g = max(4, (x1 - x0) // 2)
        ring[max(0, y0 - g):y1 + g, max(0, x0 - g):x1 + g] = True
        ring[y0:y1, x0:x1] = False
    px = a[ring] if ring.any() else a.reshape(-1, 3)
    rr, gg, bb = px.mean(0)
    lum = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
    warm = rr - bb > 18
    if lum >= 150:
        return "charcoal" if warm else "navy"
    if lum >= 85:
        return "ivory" if warm else "teal"
    return "ivory"


def to_presentation(im: Image.Image, max_side: int | None) -> Image.Image:
    """sRGB, no metadata, optionally downscaled."""
    icc = im.info.get("icc_profile")
    im = ImageOps.exif_transpose(im)
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            im = ImageCms.profileToProfile(im.convert("RGB"), src, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception:
            im = im.convert("RGB")
    im = im.convert("RGB")
    if max_side and max(im.size) > max_side:
        k = max_side / max(im.size)
        im = im.resize((round(im.width * k), round(im.height * k)), Image.Resampling.LANCZOS)
    return im


def selftest() -> None:
    rng = np.random.default_rng(0)
    regions = [dict(x=40, y=50, w=80, h=100, kind="face"), dict(x=200, y=30, w=30, h=36, kind="face")]
    black = Image.new("RGB", (320, 240))
    noise = Image.fromarray(rng.integers(0, 256, (240, 320, 3), dtype=np.uint8))
    for pal in PALETTES:
        A = np.asarray(apply_masks(black, regions, pal, tag="T00"))
        B = np.asarray(apply_masks(noise, regions, pal, tag="T00"))
        for r in regions:
            x0, y0, x1, y1 = panel_rect(r, 1.0, 320, 240)
            rad = math.ceil(0.28 * min(x1 - x0, y1 - y0))
            # interior: the panel minus its rounded corners and a 2 px antialiased rim
            ia, ib = A[y0 + rad:y1 - rad, x0 + 2:x1 - 2], B[y0 + rad:y1 - rad, x0 + 2:x1 - 2]
            ja, jb = A[y0 + 2:y1 - 2, x0 + rad:x1 - rad], B[y0 + 2:y1 - 2, x0 + rad:x1 - rad]
            assert np.array_equal(ia, ib) and np.array_equal(ja, jb), f"panel depends on input ({pal})"
    print(f"selftest PASS: {len(PALETTES)} palettes x {len(regions)} panels, interior independent of input")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["selftest", "freeze-palettes", "render"])
    ap.add_argument("--geometry")
    ap.add_argument("--images")
    ap.add_argument("--out")
    ap.add_argument("--max-side", type=int, default=2048)
    ap.add_argument("--labels", action="store_true")
    ap.add_argument("--mask-silhouettes", action="store_true")
    a = ap.parse_args()
    if a.cmd == "selftest":
        selftest()
        return
    g = json.load(open(a.geometry, encoding="utf-8"))
    if a.cmd == "freeze-palettes":
        for tid, e in g["images"].items():
            if e.get("palette") in (None, "auto"):
                with Image.open(os.path.join(a.images, e["filename"])) as im:
                    e["palette"] = choose_palette(to_presentation(im, None), e["regions"])
            print(tid, e["palette"])
        json.dump(g, open(a.geometry, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        return
    os.makedirs(a.out, exist_ok=True)
    for tid, e in g["images"].items():
        with Image.open(os.path.join(a.images, e["filename"])) as im:
            pres = to_presentation(im, a.max_side)
        k = pres.width / e["width"]
        masked = apply_masks(pres, e["regions"], e.get("palette") or "ivory", scale=k,
                             tag=tid if a.labels else None, mask_silhouettes=a.mask_silhouettes)
        dst = os.path.join(a.out, f"{tid}_anonymized.jpg")
        masked.save(dst, quality=92, optimize=True)  # no exif/icc passed -> stripped
        print(dst, masked.size, sum(1 for r in e["regions"] if r.get("kind") != "silhouette" or a.mask_silhouettes), "panels")


if __name__ == "__main__":
    main()
