#!/usr/bin/env python3
"""Build localized Cyrillic DX10 BC7 textures (.dds.z) + manifest.json
for BLEACH Rebirth of Souls (ReBalance of Souls V2.0).

Generates 8 straight-alpha DXGI_FORMAT_BC7_UNORM (dxgi=98, mips=1) textures:
  Group A — pzzecat_named (ReBalanceOfSouls\\dcbossrush_mission_tex.cat):
    1. mission_menu_logo_adventure (284x1528, 434100 B) — "ПРИКЛЮЧЕНИЕ" (90° CW, Anton)
    2. title_adventure01           (172x708,  121924 B) — "ПРИКЛЮЧЕНИЕ" (90° CW, Anton)
    3. title_adventure01_mask      (172x1416, 243700 B) — top=title_adventure01, bottom=0
    4. mission_menu_logo_modes     (284x1528, 434100 B) — "РЕЖИМЫ"      (90° CW, Anton)
    5. title_modes01               (172x708,  121924 B) — "РЕЖИМЫ"      (90° CW, Anton)
    6. title_modes01_mask          (172x1416, 243700 B) — top=title_modes01, bottom=0
  Group B — raw_cat_dds_hash (00HIGH & 01MIDDLE ui\\ui_Character_Select_mdl.cat):
    7. p1_ready (2992x272, 813972 B) — "ИГРОК 1 ГОТОВ!" (left-aligned, Arial Black)
    8. p2_ready (2992x272, 813972 B) — "ИГРОК 2 ГОТОВ!" (right-aligned, Arial Black)

All textures are encoded in BC7 Mode 6 (1 subset, 7+1p RGBA endpoints, 4-bit indices)
with constant foreground RGB across both endpoints of every non-empty 4x4 block to
eliminate dark straight-alpha bilinear fringes, compressed with zlib level 9, and
verified via full round-trip decoding through Pillow's BC7 DDS decoder.
"""

from __future__ import annotations

import argparse
import io
import json
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

PROJECT_DIR = Path(__file__).resolve().parent.parent
SPECS_PATH = PROJECT_DIR / "audit_data" / "tex_specs.json"
ANTON_FONT_PATH = PROJECT_DIR / "assets" / "fonts" / "Anton-Regular.ttf"
OUT_TEX_DIR = PROJECT_DIR / "assets" / "textures"
PREVIEW_DIR = PROJECT_DIR / "audit_data" / "tex_preview_ru"

READY_FONT_CANDIDATES: Tuple[Path, ...] = (
    Path(r"C:\Windows\Fonts\ariblk.ttf"),
    Path(r"C:\Windows\Fonts\seguibl.ttf"),
    Path(r"C:\Windows\Fonts\segoeuib.ttf"),
    ANTON_FONT_PATH,
)

# Exact BC7 4-bit interpolation weights (Khronos / Direct3D 11 specification)
BC7_WEIGHTS_4 = np.array(
    [0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64],
    dtype=np.int32,
)


@dataclass(frozen=True)
class TexBuildResult:
    tex_id: str
    width: int
    height: int
    dds_bytes: int
    zlib_bytes: int
    bbox_xyxy: Tuple[int, int, int, int]
    max_rgb_err: int
    max_alpha_err: int
    mean_alpha_err: float
    zero_alpha_leak: int
    full_alpha_err: int


def select_ready_font() -> Path:
    for cand in READY_FONT_CANDIDATES:
        if cand.is_file():
            try:
                ImageFont.truetype(str(cand), 64)
                return cand
            except OSError:
                continue
    raise FileNotFoundError("No usable bold Cyrillic TTF found for p1_ready/p2_ready.")


def validate_dx10_bc7_header(hdr: bytes, expected_w: int, expected_h: int) -> None:
    if len(hdr) != 148:
        raise ValueError(f"Expected 148-byte DX10 DDS header, got {len(hdr)}")
    if hdr[:4] != b"DDS ":
        raise ValueError(f"Invalid DDS magic: {hdr[:4]!r}")
    dw_size, _flags, height, width, _pitch, _depth, mips = struct.unpack_from("<7I", hdr, 4)
    if dw_size != 124:
        raise ValueError(f"Unexpected DDS_HEADER dwSize={dw_size}")
    if width != expected_w or height != expected_h:
        raise ValueError(f"Header dims {width}x{height} != expected {expected_w}x{expected_h}")
    if mips != 1:
        raise ValueError(f"Expected mips=1, got {mips}")
    if hdr[84:88] != b"DX10":
        raise ValueError(f"Expected fourCC b'DX10', got {hdr[84:88]!r}")
    dxgi_fmt, res_dim, _misc, array_sz, _misc2 = struct.unpack_from("<5I", hdr, 128)
    if dxgi_fmt != 98:
        raise ValueError(f"Expected DXGI_FORMAT_BC7_UNORM (98), got {dxgi_fmt}")
    if res_dim != 3 or array_sz != 1:
        raise ValueError(f"Unexpected DX10 resource dim={res_dim} arraySize={array_sz}")


def compute_alpha_bbox(rgba: np.ndarray) -> Tuple[int, int, int, int]:
    ys, xs = np.where(rgba[:, :, 3] > 0)
    if ys.size == 0:
        raise ValueError("Rendered texture has zero non-transparent pixels")
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


def make_straight_rgba(alpha: np.ndarray, fg_rgb: Tuple[int, int, int]) -> np.ndarray:
    h, w = alpha.shape
    out = np.zeros((h, w, 4), dtype=np.uint8)
    mask = alpha > 0
    out[mask, 0] = fg_rgb[0]
    out[mask, 1] = fg_rgb[1]
    out[mask, 2] = fg_rgb[2]
    out[:, :, 3] = alpha
    return out


def render_supersampled_strip(
    text: str,
    font_path: Path,
    font_size_4x: int,
    ref_cap_text: str,
    target_cap_h: int,
    max_width_px: Optional[int] = None,
    condense_width_px: Optional[int] = None,
) -> Tuple[np.ndarray, int, int]:
    """Render 4x supersampled horizontal glyph mask, calibrated to flat cap height.

    Returns (mask_2d_uint8, cap_top_row_in_mask, cap_bot_row_in_mask) where flat
    caps (e.g. 'ПН') span target_cap_h pixels and round bowls ('Ю', 'О') preserve
    their natural optical overshoot above/below the flat cap rails.
    """
    ss = 4
    font = ImageFont.truetype(str(font_path), font_size_4x)

    # Measure flat reference caps ('ПН') and target text on identical baseline
    pad_x, pad_y = 256, 256
    ref_bbox = font.getbbox(ref_cap_text)
    txt_bbox = font.getbbox(text)
    canvas_w = max(txt_bbox[2], ref_bbox[2]) + pad_x * 2
    canvas_h = max(txt_bbox[3], ref_bbox[3]) + pad_y * 2

    ref_im = Image.new("L", (ref_bbox[2] + pad_x * 2, canvas_h), 0)
    ImageDraw.Draw(ref_im).text((pad_x, pad_y), ref_cap_text, fill=255, font=font)
    rys, _ = np.where(np.array(ref_im) > 0)
    ref_y0_4x, ref_y1_4x = int(rys.min()), int(rys.max())
    raw_cap_h_4x = ref_y1_4x - ref_y0_4x + 1

    txt_im = Image.new("L", (canvas_w, canvas_h), 0)
    ImageDraw.Draw(txt_im).text((pad_x, pad_y), text, fill=255, font=font)
    txt_arr = np.array(txt_im)
    tys, txs = np.where(txt_arr > 0)
    tx0_4x, tx1_4x = int(txs.min()), int(txs.max())
    ty0_4x, ty1_4x = int(tys.min()), int(tys.max())

    # Include symmetric margin around both text and reference cap rails aligned to 4x
    top_4x = min(ty0_4x, ref_y0_4x) - 16
    bot_4x = max(ty1_4x, ref_y1_4x) + 16
    crop_4x = txt_im.crop((tx0_4x, top_4x, tx1_4x + 1, bot_4x + 1))

    # Scale vertically so flat caps match target_cap_h exactly, and horizontally
    # either 1:1 with vertical scale (natural proportions) or condensed cleanly.
    v_scale = (target_cap_h * ss) / float(raw_cap_h_4x)
    out_h = max(1, int(round(crop_4x.height / float(ss) * v_scale)))
    natural_w = int(round(crop_4x.width / float(ss) * v_scale))

    if condense_width_px is not None:
        out_w = condense_width_px
    elif max_width_px is not None and natural_w > max_width_px:
        out_w = max_width_px
    else:
        out_w = natural_w

    scaled = crop_4x.resize((out_w, out_h), resample=Image.Resampling.BOX)
    mask = np.array(scaled, dtype=np.uint8)

    # Trim zero columns on left/right so horizontal placement is pixel-exact
    _, nzx = np.where(mask > 0)
    mask = mask[:, int(nzx.min()) : int(nzx.max()) + 1]

    cap_top = int(round((ref_y0_4x - top_4x) * (out_h / float(crop_4x.height))))
    cap_bot = cap_top + target_cap_h - 1
    return mask, cap_top, cap_bot


def build_vertical_mission_tex(
    canvas_w: int,
    canvas_h: int,
    text: str,
    cap_x0: int,
    cap_x1: int,
    top_y0: int,
    max_y1: int,
    condense_span_y: Optional[int],
    fg_rgb: Tuple[int, int, int],
) -> np.ndarray:
    """Render horizontal Anton text and rotate 90° clockwise into (canvas_h, canvas_w)."""
    target_cap_h = cap_x1 - cap_x0 + 1
    font_size_4x = max(256, int(round(target_cap_h * 4 * 1.235)))
    max_span = max_y1 - top_y0 + 1

    strip_h, cap_top, _cap_bot = render_supersampled_strip(
        text=text,
        font_path=ANTON_FONT_PATH,
        font_size_4x=font_size_4x,
        ref_cap_text="ПН",
        target_cap_h=target_cap_h,
        max_width_px=max_span,
        condense_width_px=condense_span_y,
    )

    # Rotate 90° clockwise: Image.rotate(-90, expand=True) == transpose(ROTATE_270)
    # In horizontal strip_h (H_s, W_s):
    #   row 0 (above cap_top) -> rightmost x in vertical canvas
    #   row cap_top           -> cap_x1
    #   row cap_bot           -> cap_x0
    #   col 0                 -> top_y0
    rot = np.array(
        Image.fromarray(strip_h, mode="L").transpose(Image.Transpose.ROTATE_270),
        dtype=np.uint8,
    )
    rh, rw = rot.shape  # rh == strip_h.shape[1], rw == strip_h.shape[0]

    # After 90° CW rotation: x_rot = (rw - 1) - row_h
    # So row_h == cap_top maps to x_rot = (rw - 1) - cap_top, which we place at cap_x1.
    paste_x0 = cap_x1 - ((rw - 1) - cap_top)
    paste_y0 = top_y0

    alpha = np.zeros((canvas_h, canvas_w), dtype=np.uint8)
    src_x0 = max(0, -paste_x0)
    src_y0 = max(0, -paste_y0)
    dst_x0 = max(0, paste_x0)
    dst_y0 = max(0, paste_y0)
    copy_w = min(rw - src_x0, canvas_w - dst_x0)
    copy_h = min(rh - src_y0, canvas_h - dst_y0)
    alpha[dst_y0 : dst_y0 + copy_h, dst_x0 : dst_x0 + copy_w] = rot[
        src_y0 : src_y0 + copy_h, src_x0 : src_x0 + copy_w
    ]

    # Trim tiny <2/255 bicubic foot if any pixel ever touches outside target rail
    ys, xs = np.where(alpha > 0)
    if ys.size == 0:
        raise RuntimeError(f"Empty vertical render for {text!r}")
    return make_straight_rgba(alpha, fg_rgb)


def build_ready_banner(
    canvas_w: int,
    canvas_h: int,
    text: str,
    font_path: Path,
    align: str,
    margin_x: int,
    target_y0: int,
    target_y1: int,
    target_width_px: int,
    fg_rgb: Tuple[int, int, int],
) -> np.ndarray:
    """Render crisp 4x-supersampled horizontal banner ('ИГРОК 1/2 ГОТОВ!')."""
    ss = 4
    font = ImageFont.truetype(str(font_path), 1080)
    pad = 256
    tb = font.getbbox(text)
    im_4x = Image.new("L", (tb[2] + pad * 2, tb[3] + pad * 2), 0)
    ImageDraw.Draw(im_4x).text((pad, pad), text, fill=255, font=font)
    arr_4x = np.array(im_4x)
    ys, xs = np.where(arr_4x > 0)
    crop_4x = im_4x.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))

    target_h = target_y1 - target_y0 + 1
    scaled = crop_4x.resize((target_width_px, target_h), resample=Image.Resampling.BOX)
    strip = np.array(scaled, dtype=np.uint8)

    # Guarantee tight non-zero horizontal span so left/right margin is exact to 1px
    ys_s, xs_s = np.where(strip > 0)
    strip = strip[int(ys_s.min()) : int(ys_s.max()) + 1, int(xs_s.min()) : int(xs_s.max()) + 1]
    sh, sw = strip.shape

    alpha = np.zeros((canvas_h, canvas_w), dtype=np.uint8)
    dst_y0 = target_y1 - sh + 1
    if align == "left":
        dst_x0 = margin_x
    elif align == "right":
        dst_x0 = margin_x - sw + 1
    else:
        raise ValueError(f"Unsupported align: {align}")

    alpha[dst_y0 : dst_y0 + sh, dst_x0 : dst_x0 + sw] = strip
    return make_straight_rgba(alpha, fg_rgb)


# ---------------------------------------------------------------------------
# Vectorized BC7 Mode 6 Encoder & Reference Decoder
# ---------------------------------------------------------------------------

def encode_bc7_mode6(rgba: np.ndarray, fg_rgb: Tuple[int, int, int]) -> bytes:
    """Encode straight-alpha RGBA8 image into BC7 Mode 6 (16 bytes per 4x4 block).

    Bit layout (128-bit little-endian per 4x4 block):
      [0..6]   = 0b1000000 (mode 6)
      [7..13]  = R0, [14..20] = R1
      [21..27] = G0, [28..34] = G1
      [35..41] = B0, [42..48] = B1
      [49..55] = A0, [56..62] = A1
      [63]     = P0, [64]     = P1
      [65..67] = anchor index[0] (3 bits, MSB forced 0 via endpoint swap)
      [68..127]= indices[1..15] (4 bits each)
    """
    h, w, ch = rgba.shape
    if ch != 4 or (w % 4) != 0 or (h % 4) != 0:
        raise ValueError(f"Invalid RGBA shape for BC7: {rgba.shape}")

    bh, bw = h // 4, w // 4
    alpha_blocks = (
        rgba[:, :, 3]
        .reshape(bh, 4, bw, 4)
        .transpose(0, 2, 1, 3)
        .reshape(-1, 16)
        .astype(np.int32)
    )
    n_blocks = alpha_blocks.shape[0]

    # All-transparent blocks: mode=6 (0x40), endpoints=(0,0,0,0), indices=0
    out_lo = np.full(n_blocks, np.uint64(0x40), dtype=np.uint64)
    out_hi = np.zeros(n_blocks, dtype=np.uint64)

    nz_mask = alpha_blocks.max(axis=1) > 0
    if np.any(nz_mask):
        ab = alpha_blocks[nz_mask]
        m = ab.shape[0]
        amin = ab.min(axis=1)
        amax = ab.max(axis=1)

        best_score = np.full(m, (1 << 30), dtype=np.int64)
        best_lo = np.zeros(m, dtype=np.uint64)
        best_hi = np.zeros(m, dtype=np.uint64)

        fr, fg_c, fb = fg_rgb
        rows_idx = np.arange(m)[:, None]
        pix_idx = np.arange(16)[None, :]

        for p0 in (0, 1):
            r0 = int(np.argmin([abs(((c << 1) | p0) - fr) for c in range(128)]))
            g0 = int(np.argmin([abs(((c << 1) | p0) - fg_c) for c in range(128)]))
            b0 = int(np.argmin([abs(((c << 1) | p0) - fb) for c in range(128)]))
            rgb0_err = max(
                abs(((r0 << 1) | p0) - fr),
                abs(((g0 << 1) | p0) - fg_c),
                abs(((b0 << 1) | p0) - fb),
            )
            for p1 in (0, 1):
                r1 = int(np.argmin([abs(((c << 1) | p1) - fr) for c in range(128)]))
                g1 = int(np.argmin([abs(((c << 1) | p1) - fg_c) for c in range(128)]))
                b1 = int(np.argmin([abs(((c << 1) | p1) - fb) for c in range(128)]))
                rgb_tie = rgb0_err + max(
                    abs(((r1 << 1) | p1) - fr),
                    abs(((g1 << 1) | p1) - fg_c),
                    abs(((b1 << 1) | p1) - fb),
                )

                a0_base = np.clip((amin - p0 + 1) >> 1, 0, 127)
                a1_base = np.clip((amax - p1 + 1) >> 1, 0, 127)

                for da0 in (-1, 0, 1):
                    a0_7 = np.clip(a0_base + da0, 0, 127)
                    e0_a = (a0_7 << 1) | p0
                    for da1 in (-1, 0, 1):
                        a1_7 = np.clip(a1_base + da1, 0, 127)
                        e1_a = (a1_7 << 1) | p1

                        pal = (
                            (64 - BC7_WEIGHTS_4[None, :]) * e0_a[:, None]
                            + BC7_WEIGHTS_4[None, :] * e1_a[:, None]
                            + 32
                        ) >> 6
                        diffs = np.abs(ab[:, :, None] - pal[:, None, :])
                        idx = diffs.argmin(axis=2)
                        dec_a = pal[rows_idx, idx]
                        pix_err = diffs[rows_idx, pix_idx, idx]

                        # Enforce exact 0 on transparent pixels and exact 255 on solid pixels
                        zero_leak = ((ab == 0) & (dec_a != 0)).any(axis=1).astype(np.int64)
                        full_leak = ((ab == 255) & (dec_a != 255)).any(axis=1).astype(np.int64)
                        score = (
                            zero_leak * (1 << 26)
                            + full_leak * (1 << 24)
                            + pix_err.max(axis=1).astype(np.int64) * 16384
                            + (pix_err * pix_err).sum(axis=1).astype(np.int64) * 4
                            + rgb_tie
                        )

                        imp = score < best_score
                        if not np.any(imp):
                            continue
                        best_score[imp] = score[imp]
                        cnt = int(imp.sum())

                        r0_v = np.full(cnt, r0, dtype=np.uint64)
                        r1_v = np.full(cnt, r1, dtype=np.uint64)
                        g0_v = np.full(cnt, g0, dtype=np.uint64)
                        g1_v = np.full(cnt, g1, dtype=np.uint64)
                        b0_v = np.full(cnt, b0, dtype=np.uint64)
                        b1_v = np.full(cnt, b1, dtype=np.uint64)
                        a0_v = a0_7[imp].astype(np.uint64)
                        a1_v = a1_7[imp].astype(np.uint64)
                        p0_v = np.full(cnt, p0, dtype=np.uint64)
                        p1_v = np.full(cnt, p1, dtype=np.uint64)
                        idx_v = idx[imp].astype(np.uint64)

                        swap = idx_v[:, 0] >= 8
                        if np.any(swap):
                            r0_v[swap], r1_v[swap] = r1_v[swap].copy(), r0_v[swap].copy()
                            g0_v[swap], g1_v[swap] = g1_v[swap].copy(), g0_v[swap].copy()
                            b0_v[swap], b1_v[swap] = b1_v[swap].copy(), b0_v[swap].copy()
                            a0_v[swap], a1_v[swap] = a1_v[swap].copy(), a0_v[swap].copy()
                            p0_v[swap], p1_v[swap] = p1_v[swap].copy(), p0_v[swap].copy()
                            idx_v[swap] = np.uint64(15) - idx_v[swap]

                        lo = (
                            np.uint64(0x40)
                            | (r0_v << np.uint64(7))
                            | (r1_v << np.uint64(14))
                            | (g0_v << np.uint64(21))
                            | (g1_v << np.uint64(28))
                            | (b0_v << np.uint64(35))
                            | (b1_v << np.uint64(42))
                            | (a0_v << np.uint64(49))
                            | (a1_v << np.uint64(56))
                            | (p0_v << np.uint64(63))
                        )
                        hi = p1_v | ((idx_v[:, 0] & np.uint64(0x7)) << np.uint64(1))
                        for k in range(1, 16):
                            hi |= idx_v[:, k] << np.uint64(4 * k)

                        best_lo[imp] = lo
                        best_hi[imp] = hi

        out_lo[nz_mask] = best_lo
        out_hi[nz_mask] = best_hi

    packed = np.empty((n_blocks, 2), dtype="<u8")
    packed[:, 0] = out_lo
    packed[:, 1] = out_hi
    return packed.tobytes()


def decode_bc7_mode6_ref(payload: bytes, width: int, height: int) -> np.ndarray:
    """Pure-NumPy BC7 Mode 6 reference decoder to cross-check bit layout & PIL."""
    bh, bw = height // 4, width // 4
    blocks = np.frombuffer(payload, dtype="<u8").reshape(-1, 2)
    lo = blocks[:, 0]
    hi = blocks[:, 1]

    mode_bits = lo & np.uint64(0x7F)
    if not np.all(mode_bits == np.uint64(0x40)):
        raise ValueError("Non-Mode-6 block encountered in BC7 payload")

    p0 = ((lo >> np.uint64(63)) & np.uint64(1)).astype(np.int32)
    p1 = (hi & np.uint64(1)).astype(np.int32)

    def ep(shift0: int, shift1: int) -> Tuple[np.ndarray, np.ndarray]:
        v0 = (((lo >> np.uint64(shift0)) & np.uint64(0x7F)).astype(np.int32) << 1) | p0
        v1 = (((lo >> np.uint64(shift1)) & np.uint64(0x7F)).astype(np.int32) << 1) | p1
        return v0, v1

    r0, r1 = ep(7, 14)
    g0, g1 = ep(21, 28)
    b0, b1 = ep(35, 42)
    a0, a1 = ep(49, 56)

    idx = np.empty((blocks.shape[0], 16), dtype=np.int32)
    idx[:, 0] = ((hi >> np.uint64(1)) & np.uint64(0x7)).astype(np.int32)
    for k in range(1, 16):
        idx[:, k] = ((hi >> np.uint64(4 * k)) & np.uint64(0xF)).astype(np.int32)

    w_pix = BC7_WEIGHTS_4[idx]  # (N, 16)
    out_blocks = np.empty((blocks.shape[0], 16, 4), dtype=np.uint8)
    for ch_i, (c0, c1) in enumerate(((r0, r1), (g0, g1), (b0, b1), (a0, a1))):
        out_blocks[:, :, ch_i] = (
            ((64 - w_pix) * c0[:, None] + w_pix * c1[:, None] + 32) >> 6
        ).astype(np.uint8)

    return (
        out_blocks.reshape(bh, bw, 4, 4, 4)
        .transpose(0, 2, 1, 3, 4)
        .reshape(height, width, 4)
    )


# ---------------------------------------------------------------------------
# Preview & Contact Sheet Rendering
# ---------------------------------------------------------------------------

def composite_on_checkerboard(
    rgba: np.ndarray,
    bbox_guide: Optional[Tuple[int, int, int, int]] = None,
    tile: int = 16,
) -> Image.Image:
    h, w, _ = rgba.shape
    yy = (np.arange(h)[:, None] // tile) & 1
    xx = (np.arange(w)[None, :] // tile) & 1
    chk = np.where((yy ^ xx) == 0, 26, 38).astype(np.float32)
    bg = np.stack([chk, chk, chk + 4.0], axis=-1)

    fg = rgba[:, :, :3].astype(np.float32)
    a = rgba[:, :, 3:4].astype(np.float32) / 255.0
    comp = np.clip(fg * a + bg * (1.0 - a), 0, 255).astype(np.uint8)
    im = Image.fromarray(comp, mode="RGB")
    if bbox_guide is not None:
        x0, y0, x1, y1 = bbox_guide
        draw = ImageDraw.Draw(im)
        draw.rectangle([x0, y0, x1, y1], outline=(0, 210, 120), width=2)
    return im


def build_contact_sheet(
    decoded_map: Dict[str, np.ndarray],
    results: List[TexBuildResult],
    out_path: Path,
) -> None:
    """Render a clear horizontal visual QA sheet of all 8 decoded BC7 textures."""
    sheet_w, sheet_h = 2200, 1580
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 20, 24))
    draw = ImageDraw.Draw(sheet)
    try:
        title_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 24)
        label_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 17)
    except OSError:
        title_font = ImageFont.load_default()
        label_font = ImageFont.load_default()

    res_by_id = {r.tex_id: r for r in results}
    draw.text(
        (28, 18),
        "BLEACH Rebirth of Souls — Russian BC7 Texture Localization QA Sheet (Decoded from .dds.z)",
        fill=(240, 244, 255),
        font=title_font,
    )

    # Top section: 6 vertical mission textures side-by-side + horizontal upright strips
    v_ids = [
        "mission_menu_logo_adventure",
        "mission_menu_logo_modes",
        "title_adventure01",
        "title_modes01",
        "title_adventure01_mask",
        "title_modes01_mask",
    ]
    x_cursor = 28
    for tid in v_ids:
        arr = decoded_map[tid]
        r = res_by_id[tid]
        comp = composite_on_checkerboard(arr, bbox_guide=r.bbox_xyxy, tile=16)
        max_h = 760
        scale = min(1.0, max_h / float(comp.height))
        disp_w = max(1, int(round(comp.width * scale)))
        disp_h = max(1, int(round(comp.height * scale)))
        thumb = comp.resize((disp_w, disp_h), resample=Image.Resampling.LANCZOS)

        draw.text((x_cursor, 62), tid, fill=(130, 210, 255), font=label_font)
        draw.text(
            (x_cursor, 84),
            f"{r.width}x{r.height} | bbox={list(r.bbox_xyxy)}",
            fill=(185, 192, 205),
            font=label_font,
        )
        draw.text(
            (x_cursor, 104),
            f"dds={r.dds_bytes}B z={r.zlib_bytes}B err(rgb={r.max_rgb_err},a={r.max_alpha_err})",
            fill=(160, 225, 175),
            font=label_font,
        )
        sheet.paste(thumb, (x_cursor, 132))
        draw.rectangle(
            [x_cursor - 1, 131, x_cursor + disp_w, 132 + disp_h],
            outline=(70, 80, 96),
            width=1,
        )
        x_cursor += max(disp_w + 36, 355)

    # Middle section: upright (rotated 90° CCW back to horizontal) reading check for Group A
    draw.text(
        (28, 916),
        "Group A Upright Reading Check (rotated 90° CCW for quick Cyrillic typography inspection):",
        fill=(240, 244, 255),
        font=label_font,
    )
    ux = 28
    for tid in ("mission_menu_logo_adventure", "mission_menu_logo_modes", "title_adventure01", "title_modes01"):
        arr = decoded_map[tid]
        r = res_by_id[tid]
        x0, y0, x1, y1 = r.bbox_xyxy
        crop = arr[max(0, y0 - 12) : min(r.height, y1 + 13), max(0, x0 - 12) : min(r.width, x1 + 13)]
        upright = np.array(
            Image.fromarray(crop, mode="RGBA").transpose(Image.Transpose.ROTATE_90)
        )
        u_comp = composite_on_checkerboard(upright, tile=12)
        u_scale = 88.0 / float(u_comp.height)
        uw = max(1, int(round(u_comp.width * u_scale)))
        u_thumb = u_comp.resize((uw, 88), resample=Image.Resampling.LANCZOS)
        draw.text((ux, 944), tid, fill=(185, 192, 205), font=label_font)
        sheet.paste(u_thumb, (ux, 968))
        ux += uw + 36

    # Bottom section: Group B wide horizontal Character Select READY banners (2992x272)
    by = 1085
    for tid in ("p1_ready", "p2_ready"):
        arr = decoded_map[tid]
        r = res_by_id[tid]
        comp = composite_on_checkerboard(arr, bbox_guide=r.bbox_xyxy, tile=16)
        disp_w = sheet_w - 56
        disp_h = int(round(comp.height * (disp_w / float(comp.width))))
        thumb = comp.resize((disp_w, disp_h), resample=Image.Resampling.LANCZOS)
        draw.text(
            (28, by),
            f"{tid} ({r.width}x{r.height}) | bbox={list(r.bbox_xyxy)} | dds={r.dds_bytes}B | z={r.zlib_bytes}B | max_err(rgb={r.max_rgb_err}, alpha={r.max_alpha_err}, mean_a={r.mean_alpha_err:.3f})",
            fill=(130, 210, 255),
            font=label_font,
        )
        sheet.paste(thumb, (28, by + 26))
        draw.rectangle(
            [27, by + 25, 28 + disp_w, by + 26 + disp_h],
            outline=(70, 80, 96),
            width=1,
        )
        by += disp_h + 44

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")


# ---------------------------------------------------------------------------
# Main Build + Round-Trip Verification Pipeline
# ---------------------------------------------------------------------------

def build_and_verify(verify_enabled: bool = True) -> Tuple[List[TexBuildResult], Path]:
    t0 = time.perf_counter()
    if not SPECS_PATH.is_file():
        raise FileNotFoundError(f"Missing texture specs: {SPECS_PATH}")
    if not ANTON_FONT_PATH.is_file():
        raise FileNotFoundError(f"Missing Anton font: {ANTON_FONT_PATH}")

    specs = json.loads(SPECS_PATH.read_text(encoding="utf-8"))
    ready_font_path = select_ready_font()

    m_specs = specs["mission_tex"]
    c_specs = specs["char_select"]

    # 1. Render Group A (Anton-Regular.ttf, vertical 90° CW, pure white straight alpha)
    # Flat cap rails match mission_menu_logo_ru_RU [24..257] & title_mission01_ru_RU [28..139]
    # while 'Ю' optical bowl reaches [22..257] / [27..140] identically to original EN logos.
    adv_logo = build_vertical_mission_tex(
        canvas_w=284,
        canvas_h=1528,
        text="ПРИКЛЮЧЕНИЕ",
        cap_x0=26,
        cap_x1=253,
        top_y0=40,
        max_y1=1150,
        condense_span_y=1109,  # y=[40..1148], bold & unclipped on 1080p
        fg_rgb=(255, 255, 255),
    )
    adv_title = build_vertical_mission_tex(
        canvas_w=172,
        canvas_h=708,
        text="ПРИКЛЮЧЕНИЕ",
        cap_x0=29,
        cap_x1=138,
        top_y0=64,
        max_y1=610,
        condense_span_y=545,  # y=[64..608], matching adv_logo condense ratio
        fg_rgb=(255, 255, 255),
    )
    adv_title_mask = np.zeros((1416, 172, 4), dtype=np.uint8)
    adv_title_mask[:708, :, :] = adv_title

    modes_logo = build_vertical_mission_tex(
        canvas_w=284,
        canvas_h=1528,
        text="РЕЖИМЫ",
        cap_x0=26,
        cap_x1=253,
        top_y0=40,
        max_y1=1126,
        condense_span_y=None,  # natural unstretched bold Anton proportions!
        fg_rgb=(255, 255, 255),
    )
    modes_title = build_vertical_mission_tex(
        canvas_w=172,
        canvas_h=708,
        text="РЕЖИМЫ",
        cap_x0=29,
        cap_x1=138,
        top_y0=64,
        max_y1=586,
        condense_span_y=None,  # natural unstretched bold Anton proportions!
        fg_rgb=(255, 255, 255),
    )
    modes_title_mask = np.zeros((1416, 172, 4), dtype=np.uint8)
    modes_title_mask[:708, :, :] = modes_title

    # 2. Render Group B (ariblk.ttf, horizontal, fg=[242,242,242])
    p1_rgba = build_ready_banner(
        canvas_w=2992,
        canvas_h=272,
        text="ИГРОК 1 ГОТОВ!",
        font_path=ready_font_path,
        align="left",
        margin_x=22,
        target_y0=12,
        target_y1=259,
        target_width_px=2428,
        fg_rgb=(242, 242, 242),
    )
    p2_rgba = build_ready_banner(
        canvas_w=2992,
        canvas_h=272,
        text="ИГРОК 2 ГОТОВ!",
        font_path=ready_font_path,
        align="right",
        margin_x=2969,
        target_y0=12,
        target_y1=259,
        target_width_px=2428,
        fg_rgb=(242, 242, 242),
    )

    jobs = [
        ("mission_menu_logo_adventure", m_specs["mission_menu_logo_adventure"], adv_logo, (22, 40, 257, 1150)),
        ("title_adventure01", m_specs["title_adventure01"], adv_title, (27, 64, 140, 610)),
        ("title_adventure01_mask", m_specs["title_adventure01_mask"], adv_title_mask, (27, 64, 140, 610)),
        ("mission_menu_logo_modes", m_specs["mission_menu_logo_modes"], modes_logo, (22, 40, 257, 1126)),
        ("title_modes01", m_specs["title_modes01"], modes_title, (27, 64, 140, 586)),
        ("title_modes01_mask", m_specs["title_modes01_mask"], modes_title_mask, (27, 64, 140, 586)),
        ("p1_ready", c_specs["p1_ready"], p1_rgba, (22, 12, 2451, 259)),
        ("p2_ready", c_specs["p2_ready"], p2_rgba, (540, 7, 2969, 259)),
    ]

    OUT_TEX_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    results: List[TexBuildResult] = []
    decoded_for_sheet: Dict[str, np.ndarray] = {}

    for tex_id, spec, target_rgba, allowed_bbox in jobs:
        w, h = int(spec["w"]), int(spec["h"])
        fg_rgb = tuple(int(c) for c in spec["fg_rgb"])
        hdr = bytes.fromhex(spec["dds_hdr_hex"])
        validate_dx10_bc7_header(hdr, w, h)

        expected_dds_bytes = 148 + (w // 4) * (h // 4) * 16
        bbox = compute_alpha_bbox(target_rgba)
        bx0, by0, bx1, by1 = bbox
        ax0, ay0, ax1, ay1 = allowed_bbox
        if bx0 < ax0 or by0 < ay0 or bx1 > ax1 or by1 > ay1:
            raise AssertionError(
                f"{tex_id}: rendered bbox {bbox} exceeds allowed bounds {allowed_bbox}"
            )
        if tex_id == "p1_ready" and bx0 != 22:
            raise AssertionError(f"p1_ready left margin {bx0} != 22")
        if tex_id == "p2_ready" and bx1 != 2969:
            raise AssertionError(f"p2_ready right margin {bx1} != 2969")
        if tex_id.endswith("_mask") and np.any(target_rgba[708:, :, :] != 0):
            raise AssertionError(f"{tex_id}: bottom half is not completely transparent")

        bc7_payload = encode_bc7_mode6(target_rgba, fg_rgb)
        raw_dds = hdr + bc7_payload
        if len(raw_dds) != expected_dds_bytes:
            raise AssertionError(
                f"{tex_id}: DDS byte size {len(raw_dds)} != expected {expected_dds_bytes}"
            )

        compressed = zlib.compress(raw_dds, level=9)
        out_z_path = OUT_TEX_DIR / f"{tex_id}.dds.z"
        out_z_path.write_bytes(compressed)

        # Round-trip verification from written .dds.z on disk
        inflated = zlib.decompress(out_z_path.read_bytes())
        if len(inflated) != expected_dds_bytes or inflated != raw_dds:
            raise AssertionError(f"{tex_id}: zlib round-trip mismatch")

        pil_dec = np.array(Image.open(io.BytesIO(inflated)).convert("RGBA"), dtype=np.uint8)
        ref_dec = decode_bc7_mode6_ref(inflated[148:], w, h)
        if not np.array_equal(pil_dec, ref_dec):
            max_pil_vs_ref = int(np.abs(pil_dec.astype(int) - ref_dec.astype(int)).max())
            raise AssertionError(
                f"{tex_id}: PIL vs BC7 Mode 6 reference mismatch (max diff={max_pil_vs_ref})"
            )

        nz = target_rgba[:, :, 3] > 0
        rgb_diff = np.abs(pil_dec[nz, :3].astype(np.int32) - target_rgba[nz, :3].astype(np.int32))
        alpha_diff = np.abs(pil_dec[:, :, 3].astype(np.int32) - target_rgba[:, :, 3].astype(np.int32))

        max_rgb_err = int(rgb_diff.max())
        max_alpha_err = int(alpha_diff.max())
        mean_alpha_err = float(alpha_diff.mean())
        zero_alpha_leak = int(pil_dec[target_rgba[:, :, 3] == 0, 3].max())
        full_mask = target_rgba[:, :, 3] == 255
        full_alpha_err = int(np.abs(255 - pil_dec[full_mask, 3].astype(np.int32)).max()) if np.any(full_mask) else 0

        if verify_enabled:
            if max_rgb_err > 4:
                raise AssertionError(f"{tex_id}: max RGB err {max_rgb_err} > 4")
            if zero_alpha_leak != 0:
                raise AssertionError(f"{tex_id}: transparent alpha leak {zero_alpha_leak} != 0")
            if full_alpha_err != 0:
                raise AssertionError(f"{tex_id}: solid alpha=255 err {full_alpha_err} != 0")
            # BC7 Mode 6 4-bit weight step w[2]-w[1] = 9-4 = 5 -> max gap 20 on [0..255] -> 10 LSB
            if max_alpha_err > 10 or mean_alpha_err > 0.5:
                raise AssertionError(
                    f"{tex_id}: alpha err out of BC7 Mode 6 bounds "
                    f"(max={max_alpha_err}, mean={mean_alpha_err:.4f})"
                )

        # Save dark-checkerboard preview + raw decoded RGBA preview
        comp_preview = composite_on_checkerboard(pil_dec, bbox_guide=bbox, tile=16)
        comp_preview.save(PREVIEW_DIR / f"{tex_id}.png", format="PNG")
        Image.fromarray(pil_dec, mode="RGBA").save(PREVIEW_DIR / f"{tex_id}_rgba.png", format="PNG")

        decoded_for_sheet[tex_id] = pil_dec
        results.append(
            TexBuildResult(
                tex_id=tex_id,
                width=w,
                height=h,
                dds_bytes=expected_dds_bytes,
                zlib_bytes=len(compressed),
                bbox_xyxy=bbox,
                max_rgb_err=max_rgb_err,
                max_alpha_err=max_alpha_err,
                mean_alpha_err=mean_alpha_err,
                zero_alpha_leak=zero_alpha_leak,
                full_alpha_err=full_alpha_err,
            )
        )

    # Write shared manifest.json matching runtime/cat_tex_patcher contract
    manifest = {
        "version": 1,
        "pzzecat_named": [
            {
                "target_rel": "ReBalanceOfSouls\\dcbossrush_mission_tex.cat",
                "cache_rel": "ReBalanceOfSouls\\dcbossrush_mission_tex.cat",
                "entries": [
                    {
                        "name": r.tex_id,
                        "file": f"{r.tex_id}.dds.z",
                        "width": r.width,
                        "height": r.height,
                        "dxgi": 98,
                        "dds_bytes": r.dds_bytes,
                    }
                    for r in results[:6]
                ],
            }
        ],
        "raw_cat_dds_hash": [
            {
                "target_rels": [
                    "00HIGH\\ui\\ui_Character_Select_mdl.cat",
                    "01MIDDLE\\ui\\ui_Character_Select_mdl.cat",
                ],
                "cache_rel_shared": "ui\\ui_Character_Select_mdl.cat",
                "entries": [
                    {
                        "id": "p1_ready",
                        "file": "p1_ready.dds.z",
                        "width": 2992,
                        "height": 272,
                        "dxgi": 98,
                        "dds_bytes": 813972,
                        "src_fnv1a64": str(c_specs["p1_ready"]["fnv1a64"]),
                        "src_crc32": str(c_specs["p1_ready"]["crc32"]),
                    },
                    {
                        "id": "p2_ready",
                        "file": "p2_ready.dds.z",
                        "width": 2992,
                        "height": 272,
                        "dxgi": 98,
                        "dds_bytes": 813972,
                        "src_fnv1a64": str(c_specs["p2_ready"]["fnv1a64"]),
                        "src_crc32": str(c_specs["p2_ready"]["crc32"]),
                    },
                ],
            }
        ],
    }
    manifest_path = OUT_TEX_DIR / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Verify manifest schema & cross-check all 8 referenced .dds.z files on disk
    if verify_enabled:
        loaded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert loaded_manifest["version"] == 1
        assert len(loaded_manifest["pzzecat_named"][0]["entries"]) == 6
        assert len(loaded_manifest["raw_cat_dds_hash"][0]["entries"]) == 2
        for entry in (
            loaded_manifest["pzzecat_named"][0]["entries"]
            + loaded_manifest["raw_cat_dds_hash"][0]["entries"]
        ):
            zf = OUT_TEX_DIR / entry["file"]
            assert zf.is_file(), f"Missing {zf}"
            raw = zlib.decompress(zf.read_bytes())
            assert len(raw) == entry["dds_bytes"]

    build_contact_sheet(decoded_for_sheet, results, PREVIEW_DIR / "contact_sheet.png")
    elapsed = time.perf_counter() - t0

    total_dds = sum(r.dds_bytes for r in results)
    total_z = sum(r.zlib_bytes for r in results)
    print(f"Group A font : {ANTON_FONT_PATH}")
    print(f"Group B font : {ready_font_path}")
    print("-" * 96)
    for r in results:
        print(
            f"  {r.tex_id:28s} | {r.width:4d}x{r.height:<4d} | "
            f"dds={r.dds_bytes:7d} B | .dds.z={r.zlib_bytes:6d} B | "
            f"bbox={str(list(r.bbox_xyxy)):22s} | "
            f"rgb_err={r.max_rgb_err} a_err={r.max_alpha_err} (mean={r.mean_alpha_err:.3f})"
        )
    print("-" * 96)
    print(
        f"Built & verified 8 BC7 Mode 6 textures in {elapsed:.2f}s | "
        f"raw DDS total: {total_dds:,} B | .dds.z total: {total_z:,} B "
        f"({100.0 * total_z / total_dds:.2f}%)"
    )
    print(f"Manifest     : {manifest_path}")
    print(f"Contact sheet: {PREVIEW_DIR / 'contact_sheet.png'}")
    return results, ready_font_path


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build Russian BC7 UI/Mission textures (.dds.z)")
    parser.add_argument(
        "--verify",
        action="store_true",
        default=True,
        help="Run full zlib + PIL BC7 + reference decoder round-trip verification (enabled by default)",
    )
    args = parser.parse_args(argv)
    build_and_verify(verify_enabled=bool(args.verify))
    return 0


if __name__ == "__main__":
    sys.exit(main())
