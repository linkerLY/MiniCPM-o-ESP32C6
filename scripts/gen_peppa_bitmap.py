"""Generate a crisp 1-bit Peppa Pig avatar header and 200x200 e-paper mockup PNG."""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT_H = ROOT / "firmware" / "c6_minicpm_voice" / "src" / "ui" / "peppa_avatar.h"
OUT_PREVIEW = ROOT / "logs" / "peppa_epaper_preview.png"

# Target bitmap placed at (OFFSET_X, OFFSET_Y) inside 200x200 display.
# Top-right battery strip is x=148..199, y=4..18 -> keep bitmap clear there.
W, H = 160, 148
OFFSET_X, OFFSET_Y = 20, 12
SCALE = 4
SW, SH = W * SCALE, H * SCALE


def draw_thick_ellipse(draw: ImageDraw.ImageDraw, bbox, fill=None, outline=0, width=14):
    draw.ellipse(bbox, fill=fill, outline=outline, width=width)


def draw_peppa_canvas() -> Image.Image:
    img = Image.new("L", (SW, SH), 255)
    d = ImageDraw.Draw(img)
    stroke = 14

    def s(x, y):
        return (x * SCALE, y * SCALE)

    def sb(x0, y0, x1, y1):
        return (x0 * SCALE, y0 * SCALE, x1 * SCALE, y1 * SCALE)

    # Cute A-line dress neckline peeking cleanly at the bottom
    d.pieslice(sb(68, 121, 134, 198), start=185, end=355, fill=255, outline=0, width=stroke)

    # Two rounded upright ears on top of Peppa's head (tilted softly right)
    def draw_ear(cx, cy, rx, ry, angle_deg):
        layer = Image.new("L", (SW, SH), 255)
        ld = ImageDraw.Draw(layer)
        box = ((cx - rx) * SCALE, (cy - ry) * SCALE, (cx + rx) * SCALE, (cy + ry) * SCALE)
        ld.ellipse(box, fill=255, outline=0, width=stroke)
        mask = Image.new("L", (SW, SH), 0)
        md = ImageDraw.Draw(mask)
        md.ellipse(box, fill=255)
        rot_l = layer.rotate(angle_deg, center=s(cx, cy), fillcolor=255, resample=Image.BICUBIC)
        rot_m = mask.rotate(angle_deg, center=s(cx, cy), fillcolor=0, resample=Image.BICUBIC)
        img.paste(rot_l, (0, 0), rot_m)

    draw_ear(91, 29, 9.5, 18.5, -10)
    draw_ear(114, 33, 9.5, 18.5, -24)

    # Smooth iconic hair-dryer head + snout union
    head_box = sb(56, 38, 146, 128)
    snout_poly = [s(22, 50), s(88, 39), s(90, 91), s(28, 82)]

    outer_mask = Image.new("L", (SW, SH), 0)
    om = ImageDraw.Draw(outer_mask)
    om.ellipse(head_box, fill=255)
    om.polygon(snout_poly, fill=255)
    om.ellipse(sb(10, 46, 42, 85), fill=255)
    # Soft bridge fillet under snout-to-cheek transition
    om.ellipse(sb(48, 70, 92, 108), fill=255)

    from PIL import ImageFilter
    # Lightly blur and re-threshold mask to round the snout-to-head junction nicely
    outer_mask = outer_mask.filter(ImageFilter.GaussianBlur(radius=9)).point(lambda p: 255 if p > 128 else 0)
    inner_mask = outer_mask.filter(ImageFilter.MinFilter(size=stroke * 2 + 1))

    d.bitmap((0, 0), outer_mask, fill=0)
    d.bitmap((0, 0), inner_mask, fill=255)

    # Iconic tilted oval snout tip + 2 cute nostril dots
    snout_tip = Image.new("L", (SW, SH), 255)
    snout_mask = Image.new("L", (SW, SH), 0)
    st_d = ImageDraw.Draw(snout_tip)
    sm_d = ImageDraw.Draw(snout_mask)
    tip_box = sb(10, 46, 40, 84)
    st_d.ellipse(tip_box, fill=255, outline=0, width=stroke)
    sm_d.ellipse(tip_box, fill=255)
    st_d.ellipse(sb(17, 59, 23, 66), fill=0)
    st_d.ellipse(sb(27, 61, 33, 68), fill=0)
    tip_rot = snout_tip.rotate(-14, center=s(25, 65), fillcolor=255, resample=Image.BICUBIC)
    mask_rot = snout_mask.rotate(-14, center=s(25, 65), fillcolor=0, resample=Image.BICUBIC)
    img.paste(tip_rot, (0, 0), mask_rot)

    # Two side-by-side round eyes (classic Peppa style)
    eye_positions = [(70, 58), (94, 54)]
    for ex, ey in eye_positions:
        d.ellipse(sb(ex - 11.5, ey - 11.5, ex + 11.5, ey + 11.5), fill=255, outline=0, width=10)
        d.ellipse(sb(ex - 7, ey - 4.5, ex + 2, ey + 4.5), fill=0)
        d.ellipse(sb(ex - 5, ey - 3, ex - 2.3, ey - 0.3), fill=255)

    # Soft airy halftone blush cheek (lighter dot spacing so it looks rosy, not dense)
    cheek_cx, cheek_cy, cheek_r = 117, 84, 15.0
    step = 5.4
    y = cheek_cy - cheek_r
    row_idx = 0
    while y <= cheek_cy + cheek_r:
        x_off = (step * 0.5) if (row_idx % 2 == 1) else 0.0
        x = cheek_cx - cheek_r + x_off
        while x <= cheek_cx + cheek_r:
            dist = math.hypot(x - cheek_cx, y - cheek_cy)
            if dist <= cheek_r - 2.2:
                dr = 1.05
                d.ellipse(sb(x - dr, y - dr, x + dr, y + dr), fill=0)
            x += step
        y += step * 0.88
        row_idx += 1
    d.ellipse(
        sb(cheek_cx - cheek_r, cheek_cy - cheek_r, cheek_cx + cheek_r, cheek_cy + cheek_r),
        outline=0,
        width=6,
    )

    # Big cheerful curved smile
    d.arc(sb(66, 76, 108, 112), start=18, end=152, fill=0, width=12)
    for ang in (18, 152):
        rad = math.radians(ang)
        px = 87 + 21 * math.cos(rad)
        py = 94 + 18 * math.sin(rad)
        d.ellipse(sb(px - 1.5, py - 1.5, px + 1.5, py + 1.5), fill=0)

    # Clear top-right battery margin in bitmap coordinates (screen x>=148, y<=18 => bx>=128, by<=6)
    d.rectangle(sb(126, 0, W, 8), fill=255)

    # Downsample to target 160x148 and threshold cleanly to 1-bit
    small = img.resize((W, H), Image.Resampling.LANCZOS)
    bw = small.point(lambda p: 0 if p < 175 else 255, mode="1")
    return bw


def emit_header(bw: Image.Image) -> None:
    stride = (W + 7) // 8
    rows = []
    px = bw.load()
    for y in range(H):
        row_bytes = []
        for bx in range(stride):
            val = 0
            for bit in range(8):
                x = bx * 8 + bit
                if x < W and px[x, y] == 0:  # black pixel = 1
                    val |= 1 << (7 - bit)
            row_bytes.append(f"0x{val:02X}")
        rows.append("    " + ", ".join(row_bytes) + ",")

    content = (
        "#pragma once\n"
        "#include <stdint.h>\n\n"
        "// Auto-generated by scripts/gen_peppa_bitmap.py (1 = black, 0 = white, MSB first)\n"
        f"constexpr int kPeppaAvatarWidth = {W};\n"
        f"constexpr int kPeppaAvatarHeight = {H};\n"
        f"constexpr int kPeppaAvatarOffsetX = {OFFSET_X};\n"
        f"constexpr int kPeppaAvatarOffsetY = {OFFSET_Y};\n"
        f"constexpr int kPeppaAvatarStride = {stride};\n\n"
        f"static const uint8_t kPeppaAvatarBits[{stride * H}] = {{\n"
        + "\n".join(rows)
        + "\n};\n"
    )
    OUT_H.parent.mkdir(parents=True, exist_ok=True)
    OUT_H.write_text(content, encoding="utf-8")


def emit_preview(bw: Image.Image) -> None:
    screen = Image.new("RGB", (200, 200), (255, 255, 255))
    screen.paste(bw.convert("RGB"), (OFFSET_X, OFFSET_Y))
    d = ImageDraw.Draw(screen)
    # Draw approximate battery & status bar to check layout spacing
    d.text((156, 8), "95%", fill=(0, 0, 0))
    d.rectangle((0, 162, 199, 194), fill=(255, 255, 255), outline=(220, 220, 220))
    d.text((70, 170), "LISTENING", fill=(0, 0, 0))
    # Upscale 2x so visual inspection is sharp
    OUT_PREVIEW.parent.mkdir(parents=True, exist_ok=True)
    screen.resize((400, 400), Image.Resampling.NEAREST).save(OUT_PREVIEW)


def main() -> int:
    bw = draw_peppa_canvas()
    emit_header(bw)
    emit_preview(bw)
    print(f"Generated {OUT_H} ({(W + 7) // 8 * H} bytes) and preview {OUT_PREVIEW}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
