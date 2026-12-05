#!/usr/bin/env python3
"""Build localized Russian Character Select / Stage Select background BC7 textures
(.dds.z) and idempotently update assets/textures/manifest.json for BLEACH Rebirth of Souls.

Strictly READ-ONLY on D:\\SteamLibrary\\steamapps\\common\\BLEACH Rebirth of Souls.
Generates 5 straight-alpha DXGI_FORMAT_BC7_UNORM (dxgi=98, mips=1) textures for
00HIGH\\ui\\ui_Character_Select_mdl.cat and 01MIDDLE\\ui\\ui_Character_Select_mdl.cat:
  1. cs_bg_char_vert          (708x1344, 951700 B) — "ПЕРСОНАЖА" (90° CW hollow outline)
  2. cs_bg_select_vert        (708x848,  600532 B) — "ВЫБОР"     (90° CW hollow outline)
  3. cs_bg_stage_vert         (708x848,  600532 B) — "АРЕНЫ"     (90° CW hollow outline)
  4. cs_bg_char_select_horiz  (2992x272, 813972 B) — "ВЫБОР ПЕРСОНАЖА" (horizontal solid)
  5. cs_bg_stage_select_horiz (2100x272, 571348 B) — "ВЫБОР АРЕНЫ"     (horizontal solid)
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import io
import json
import struct
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import zlib

import numpy as np
from PIL import Image, ImageDraw, ImageFont

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_GAME_DIR = Path(r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls")
ANTON_FONT_PATH = PROJECT_DIR / "assets" / "fonts" / "Anton-Regular.ttf"
OUT_TEX_DIR = PROJECT_DIR / "assets" / "textures"
MANIFEST_PATH = OUT_TEX_DIR / "manifest.json"
DEFAULT_ARTIFACT_DIR = PROJECT_DIR / "test_out" / "previews"

BOLD_FONT_CANDIDATES: Tuple[Path, ...] = (
    Path(r"C:\Windows\Fonts\ariblk.ttf"),
    Path(r"C:\Windows\Fonts\seguibl.ttf"),
    Path(r"C:\Windows\Fonts\segoeuib.ttf"),
    ANTON_FONT_PATH,
)

FG_RGB: Tuple[int, int, int] = (242, 242, 242)

# Exact BC7 4-bit interpolation weights (Khronos / Direct3D 11 specification)
BC7_WEIGHTS_4 = np.array(
    [0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64],
    dtype=np.int32,
)


@dataclass(frozen=True)
class SourceTexSpec:
    tex_id: str
    cat_offset: int
    width: int
    height: int
    dds_bytes: int
    expected_crc32: str
    ru_text: str
    is_vertical_outline: bool
    cap_h_1x: int
    target_span_px: int
    top_y0: int
    allowed_bbox: Tuple[int, int, int, int]
    expected_enclosed_regions: int


CS_SPECS: Tuple[SourceTexSpec, ...] = (
    SourceTexSpec(
        tex_id="cs_bg_char_vert",
        cat_offset=0x2BFAD18,
        width=708,
        height=1344,
        dds_bytes=951700,
        expected_crc32="a579c95a",
        ru_text="ПЕРСОНАЖА",
        is_vertical_outline=True,
        cap_h_1x=178,
        target_span_px=1264,
        top_y0=10,
        allowed_bbox=(260, 8, 448, 1280),
        # 9 hollow glyph stems (П,Е,Р,С,О,Н,А,Ж,А) + 4 counter holes (Р,О,А,А) = 13
        expected_enclosed_regions=13,
    ),
    SourceTexSpec(
        tex_id="cs_bg_select_vert",
        cat_offset=0x2CE32AC,
        width=708,
        height=848,
        dds_bytes=600532,
        expected_crc32="f0e1d2fa",
        ru_text="ВЫБОР",
        is_vertical_outline=True,
        cap_h_1x=178,
        target_span_px=676,
        top_y0=10,
        allowed_bbox=(260, 8, 448, 690),
        # 6 hollow glyph stems (В,Ь,І,Б,О,Р) + 6 counter holes (Вx2,Ы,Б,О,Р) = 12
        expected_enclosed_regions=12,
    ),
    SourceTexSpec(
        tex_id="cs_bg_stage_vert",
        cat_offset=0x2D75C80,
        width=708,
        height=848,
        dds_bytes=600532,
        expected_crc32="8d68bb4a",
        ru_text="АРЕНЫ",
        is_vertical_outline=True,
        cap_h_1x=180,
        target_span_px=606,
        top_y0=10,
        allowed_bbox=(260, 8, 448, 620),
        # 6 hollow glyph stems (А,Р,Е,Н,Ь,І) + 3 counter holes (А,Р,Ы) = 9
        expected_enclosed_regions=9,
    ),
    SourceTexSpec(
        tex_id="cs_bg_char_select_horiz",
        cat_offset=0x2E08720,
        width=2992,
        height=272,
        dds_bytes=813972,
        expected_crc32="08369309",
        ru_text="ВЫБОР ПЕРСОНАЖА",
        is_vertical_outline=False,
        cap_h_1x=246,
        target_span_px=2888,
        top_y0=13,
        allowed_bbox=(36, 8, 2956, 263),
        expected_enclosed_regions=0,
    ),
    SourceTexSpec(
        tex_id="cs_bg_stage_select_horiz",
        cat_offset=0x2ED0CC0,
        width=2100,
        height=272,
        dds_bytes=571348,
        expected_crc32="2615409c",
        ru_text="ВЫБОР АРЕНЫ",
        is_vertical_outline=False,
        cap_h_1x=246,
        target_span_px=1990,
        top_y0=13,
        allowed_bbox=(45, 8, 2055, 263),
        expected_enclosed_regions=0,
    ),
)


@dataclass(frozen=True)
class BuildRecord:
    tex_id: str
    width: int
    height: int
    dds_bytes: int
    zlib_bytes: int
    src_fnv1a64: str
    src_crc32: str
    bbox_xyxy: Tuple[int, int, int, int]
    max_rgb_err: int
    max_alpha_err: int
    mean_alpha_err: float
    zero_alpha_leak: int
    peak_alpha: int
    enclosed_regions: int


# ===========================================================================
# Hashing, Header Validation & BC7 Mode 6 Constant-RGB Codec
# ===========================================================================

def fnv1a64(data: bytes) -> int:
    """Exact 64-bit FNV-1a matching C++ bleach_ru::Fnv1a64."""
    h = 0xCBF29CE484222325
    prime = 0x100000001B3
    mask = 0xFFFFFFFFFFFFFFFF
    for b in data:
        h = ((h ^ b) * prime) & mask
    return h


def fnv1a64_hex(data: bytes) -> str:
    return f"{fnv1a64(data):016x}"


def crc32_hex(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def select_bold_font() -> Path:
    for cand in BOLD_FONT_CANDIDATES:
        if cand.is_file():
            try:
                ImageFont.truetype(str(cand), 64)
                return cand
            except OSError:
                continue
    raise FileNotFoundError("No usable bold Cyrillic TTF found (expected ariblk.ttf).")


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


def encode_bc7_mode6_const_rgb(rgba: np.ndarray, fg_rgb: Tuple[int, int, int]) -> bytes:
    """Encode straight-alpha single-RGB RGBA8 image into BC7 Mode 6 (16 B / 4x4 block)."""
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
    out_lo = np.full(n_blocks, np.uint64(0x40), dtype=np.uint64)
    out_hi = np.zeros(n_blocks, dtype=np.uint64)

    nz_indices = np.where(alpha_blocks.max(axis=1) > 0)[0]
    fr, fg_c, fb = fg_rgb

    for ch_start in range(0, nz_indices.size, 32768):
        sl_idx = nz_indices[ch_start : ch_start + 32768]
        ab = alpha_blocks[sl_idx]
        m = ab.shape[0]
        amin = ab.min(axis=1)
        amax = ab.max(axis=1)

        best_score = np.full(m, (1 << 30), dtype=np.int64)
        best_lo = np.zeros(m, dtype=np.uint64)
        best_hi = np.zeros(m, dtype=np.uint64)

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

        out_lo[sl_idx] = best_lo
        out_hi[sl_idx] = best_hi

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

    w_pix = BC7_WEIGHTS_4[idx]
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


# ===========================================================================
# 4x Supersampled Kerning, Bounded 2D Euclidean SDF & Typography Builders
# ===========================================================================

def bounded_edt_2d(mask_bool: np.ndarray, max_r: int = 16) -> np.ndarray:
    """Exact 2D Euclidean distance to nearest False pixel within max_r (pure NumPy).

    Pads out-of-bounds borders with +inf (never 0) so canvas boundaries never create
    spurious false contours.
    """
    h, w = mask_bool.shape
    inf = (max_r + 4) ** 2
    g2 = np.where(mask_bool, inf, 0).astype(np.int32)

    pad_x = np.pad(g2, ((0, 0), (max_r, max_r)), mode="constant", constant_values=inf)
    d_x2 = g2.copy()
    for dx in range(1, max_r + 1):
        dx2 = dx * dx
        left = pad_x[:, max_r - dx : max_r - dx + w] + dx2
        right = pad_x[:, max_r + dx : max_r + dx + w] + dx2
        d_x2 = np.minimum(d_x2, np.minimum(left, right))

    pad_y = np.pad(d_x2, ((max_r, max_r), (0, 0)), mode="constant", constant_values=inf)
    d2 = d_x2.copy()
    for dy in range(1, max_r + 1):
        dy2 = dy * dy
        up = pad_y[max_r - dy : max_r - dy + h, :] + dy2
        dn = pad_y[max_r + dy : max_r + dy + h, :] + dy2
        d2 = np.minimum(d2, np.minimum(up, dn))

    return np.sqrt(d2.astype(np.float32))


def render_tight_kerned_4x(
    text: str,
    font: ImageFont.FreeTypeFont,
    track_4x: float,
    min_gap_4x: int,
) -> Tuple[np.ndarray, int, int]:
    """Render horizontal 4x glyph strip with TrueType pair kerning + non-merging clearance.

    Returns (canvas_4x_uint8, ref_cap_y0_4x, ref_cap_y1_4x).
    """
    pad = 80
    ref_b = font.getbbox("ЙЩДЦПН")
    ch_h = (ref_b[3] - min(0, ref_b[1])) + pad * 2 + 128
    base_y = pad - min(0, ref_b[1])

    # Measure flat cap reference ("ПН") on the exact same baseline
    ref_im = Image.new("L", (font.getbbox("ПН")[2] + pad * 2, ch_h), 0)
    ImageDraw.Draw(ref_im).text((pad, base_y), "ПН", fill=255, font=font)
    rys = np.where(np.array(ref_im) >= 128)[0]
    ref_y0_4x, ref_y1_4x = int(rys.min()), int(rys.max())

    glyph_masks: List[Optional[Tuple[np.ndarray, int]]] = []
    advances: List[float] = []

    for i, ch in enumerate(text):
        if ch == " ":
            glyph_masks.append(None)
            advances.append(font.getlength(" ") + track_4x * 0.5)
            continue
        b = font.getbbox(ch)
        gw = max(64, b[2] - min(0, b[0]) + pad * 2)
        gim = Image.new("L", (gw, ch_h), 0)
        ox = pad - min(0, b[0])
        ImageDraw.Draw(gim).text((ox, base_y), ch, fill=255, font=font)
        glyph_masks.append((np.array(gim, dtype=np.uint8), ox))
        if i + 1 < len(text) and text[i + 1] != " ":
            pair_adv = font.getlength(ch + text[i + 1]) - font.getlength(text[i + 1])
            advances.append(pair_adv + track_4x)
        else:
            advances.append(font.getlength(ch))

    total_w = int(sum(max(a, 16.0) for a in advances)) + 1024
    canvas = np.zeros((ch_h, total_w), dtype=np.uint8)
    pen_x = 160.0
    has_prev_ink = False

    for i, item in enumerate(glyph_masks):
        if item is None:
            pen_x += advances[i]
            has_prev_ink = False
            continue
        g_arr, ox = item
        _, g_xs = np.where(g_arr >= 128)
        gx0, gx1 = int(g_xs.min()), int(g_xs.max())
        # Keep 4px anti-aliased fringe around glyph ink
        cx0 = max(0, gx0 - 4)
        cx1 = min(g_arr.shape[1] - 1, gx1 + 4)
        g_crop = g_arr[:, cx0 : cx1 + 1]
        gw_crop = cx1 - cx0 + 1

        dst_x = int(round(pen_x + (cx0 - ox)))
        if has_prev_ink and min_gap_4x > 0:
            while True:
                win_x0 = max(0, dst_x - min_gap_4x - 4)
                win_x1 = min(total_w, dst_x + gw_crop + min_gap_4x + 4)
                exist_win = canvas[:, win_x0:win_x1] >= 128
                if not exist_win.any():
                    break
                dist_to_exist = bounded_edt_2d(~exist_win, max_r=min_gap_4x + 2)
                g_sub = dist_to_exist[:, dst_x - win_x0 : dst_x - win_x0 + gw_crop]
                min_d = float(g_sub[g_crop >= 128].min())
                if min_d >= float(min_gap_4x):
                    break
                shift = max(1, int(np.ceil(float(min_gap_4x) - min_d)))
                dst_x += shift
                pen_x += shift

        canvas[:, dst_x : dst_x + gw_crop] = np.maximum(
            canvas[:, dst_x : dst_x + gw_crop], g_crop
        )
        pen_x += advances[i]
        has_prev_ink = True

    return canvas, ref_y0_4x, ref_y1_4x


def build_vertical_outline_tex(
    spec: SourceTexSpec,
    font_path: Path,
    stroke_px_1x: float = 2.30,
    peak_alpha: int = 232,
) -> Tuple[np.ndarray, np.ndarray]:
    """Render 4x supersampled hollow outline and rotate 90° CW into vertical canvas.

    Returns (rgba_1x, deep_interior_mask_1x) where deep_interior_mask_1x marks pixels
    well inside the thick glyph stems that MUST remain 100% transparent (alpha == 0).
    """
    font_4x = ImageFont.truetype(str(font_path), 720)
    raw_4x, ref_y0_4x, ref_y1_4x = render_tight_kerned_4x(
        text=spec.ru_text,
        font=font_4x,
        track_4x=-28.0,
        min_gap_4x=28,
    )
    raw_cap_4x = ref_y1_4x - ref_y0_4x + 1
    v_scale = (spec.cap_h_1x * 4.0) / float(raw_cap_4x)

    ys, xs = np.where(raw_4x > 0)
    x0_ink, x1_ink = int(xs.min()), int(xs.max())
    y0_ink = min(int(ys.min()), ref_y0_4x) - 24
    y1_ink = max(int(ys.max()), ref_y1_4x) + 24

    crop_ink = Image.fromarray(raw_4x[y0_ink : y1_ink + 1, x0_ink : x1_ink + 1], mode="L")
    core_w_4x = spec.target_span_px * 4
    core_h_4x = ((max(4, int(round(crop_ink.height * v_scale))) + 3) // 4) * 4

    scaled_core = np.array(
        crop_ink.resize((core_w_4x, core_h_4x), resample=Image.Resampling.LANCZOS),
        dtype=np.float32,
    ) / 255.0

    # Generous 4x transparent border (40 subpixels = 10 px at 1x) on all 4 sides
    pad_4x = 40
    padded_4x = np.pad(scaled_core, ((pad_4x, pad_4x), (pad_4x, pad_4x)), mode="constant", constant_values=0.0)
    out_h_4x, out_w_4x = padded_4x.shape

    inside = padded_4x >= 0.5
    d_out = bounded_edt_2d(~inside, max_r=18)
    d_in = bounded_edt_2d(inside, max_r=18)
    sdf_4x = (d_out - 0.5) - (d_in - 0.5)

    half_w_4x = stroke_px_1x * 2.0  # stroke_px_1x * 4 / 2
    ring_4x = np.clip(half_w_4x + 0.5 - np.abs(sdf_4x), 0.0, 1.0)
    ring_1x_f = ring_4x.reshape(out_h_4x // 4, 4, out_w_4x // 4, 4).mean(axis=(1, 3))
    ring_max = max(float(ring_1x_f.max()), 1e-5)
    ring_1x = np.clip(np.rint(ring_1x_f * (float(peak_alpha) / ring_max)), 0, 255).astype(np.uint8)
    ring_1x[ring_1x < 3] = 0

    # Deep stem interior mask (distance inside stem >= 13 subpixels at 4x -> strictly hollow!)
    deep_4x = (d_in >= 13.0).reshape(out_h_4x // 4, 4, out_w_4x // 4, 4).all(axis=(1, 3))

    # Trim horizontal (advance) axis tightly to non-zero outline ink
    _, rxs = np.where(ring_1x > 0)
    tx0, tx1 = int(rxs.min()), int(rxs.max()) + 1
    ring_1x = ring_1x[:, tx0:tx1]
    deep_1x = deep_4x[:, tx0:tx1]

    # Rotate 90° CW: Image.Transpose.ROTATE_270
    # Horizontal top row -> rightmost X (~445), horizontal bottom row -> leftmost X (~262)
    rot_ring = np.array(
        Image.fromarray(ring_1x, mode="L").transpose(Image.Transpose.ROTATE_270),
        dtype=np.uint8,
    )
    rot_deep = np.array(
        Image.fromarray((deep_1x.astype(np.uint8) * 255), mode="L").transpose(Image.Transpose.ROTATE_270),
        dtype=np.uint8,
    ) > 0

    # Center horizontally around x = 354 on vertical canvas (708 wide), place top at spec.top_y0
    _, nz_rx = np.where(rot_ring > 0)
    ink_x0, ink_x1 = int(nz_rx.min()), int(nz_rx.max())
    ink_w = ink_x1 - ink_x0 + 1
    target_left_x = 354 - (ink_w // 2)
    paste_x0 = target_left_x - ink_x0
    paste_y0 = spec.top_y0

    alpha = np.zeros((spec.height, spec.width), dtype=np.uint8)
    deep_canvas = np.zeros((spec.height, spec.width), dtype=bool)

    rh, rw = rot_ring.shape
    if paste_x0 < 0 or paste_y0 < 0 or paste_x0 + rw > spec.width or paste_y0 + rh > spec.height:
        raise AssertionError(
            f"{spec.tex_id}: vertical placement out of canvas ({paste_x0}, {paste_y0}, {rw}x{rh})"
        )

    alpha[paste_y0 : paste_y0 + rh, paste_x0 : paste_x0 + rw] = rot_ring
    deep_canvas[paste_y0 : paste_y0 + rh, paste_x0 : paste_x0 + rw] = rot_deep
    return make_straight_rgba(alpha, FG_RGB), deep_canvas


def build_horizontal_solid_tex(
    spec: SourceTexSpec,
    font_path: Path,
) -> np.ndarray:
    """Render crisp 4x supersampled horizontal solid banner (RGB 242,242,242)."""
    font_4x = ImageFont.truetype(str(font_path), 960)
    raw_4x, ref_y0_4x, ref_y1_4x = render_tight_kerned_4x(
        text=spec.ru_text,
        font=font_4x,
        track_4x=-24.0,
        min_gap_4x=22,
    )
    raw_cap_4x = ref_y1_4x - ref_y0_4x + 1
    v_scale = (spec.cap_h_1x * 4.0) / float(raw_cap_4x)

    ys, xs = np.where(raw_4x > 0)
    x0_ink, x1_ink = int(xs.min()), int(xs.max())
    y0_ink = min(int(ys.min()), ref_y0_4x) - 24
    y1_ink = max(int(ys.max()), ref_y1_4x) + 24

    crop_ink = Image.fromarray(raw_4x[y0_ink : y1_ink + 1, x0_ink : x1_ink + 1], mode="L")
    out_w_1x = spec.target_span_px
    out_h_1x = max(1, int(round((crop_ink.height * v_scale) / 4.0)))

    strip = np.array(
        crop_ink.resize((out_w_1x, out_h_1x), resample=Image.Resampling.BOX),
        dtype=np.uint8,
    )
    cap_top_raw = int(round((ref_y0_4x - y0_ink) * (out_h_1x / float(crop_ink.height))))
    nzy, nzx = np.where(strip > 0)
    ty0, ty1 = int(nzy.min()), int(nzy.max()) + 1
    tx0, tx1 = int(nzx.min()), int(nzx.max()) + 1
    strip = strip[ty0:ty1, tx0:tx1]
    sh, sw = strip.shape

    cap_top_in_strip = cap_top_raw - ty0
    dst_y0 = spec.top_y0 - cap_top_in_strip
    dst_x0 = (spec.width - sw) // 2

    if dst_x0 < 6 or dst_y0 < 6 or dst_x0 + sw > spec.width - 6 or dst_y0 + sh > spec.height - 6:
        raise AssertionError(
            f"{spec.tex_id}: horizontal placement ({dst_x0}, {dst_y0}, {sw}x{sh}) violates edge margins"
        )

    alpha = np.zeros((spec.height, spec.width), dtype=np.uint8)
    alpha[dst_y0 : dst_y0 + sh, dst_x0 : dst_x0 + sw] = strip
    return make_straight_rgba(alpha, FG_RGB)


# ===========================================================================
# Topological & Orientation Verification Helpers
# ===========================================================================

def count_enclosed_transparent_regions(alpha: np.ndarray, wall_threshold: int = 32) -> Tuple[int, int]:
    """Count 4-connected regions of (alpha < wall_threshold) NOT connected to canvas border,
    and verify every enclosed region contains true transparent interior pixels (alpha == 0).

    Returns (enclosed_count, min_zero_pixels_in_any_enclosed_region).
    """
    h, w = alpha.shape
    open_mask = alpha < wall_threshold
    visited = np.zeros((h, w), dtype=bool)
    dirs = ((-1, 0), (1, 0), (0, -1), (0, 1))

    def flood(sy: int, sx: int) -> Tuple[int, int]:
        q: deque[Tuple[int, int]] = deque([(sy, sx)])
        visited[sy, sx] = True
        area = 0
        zero_px = 0
        while q:
            cy, cx = q.popleft()
            area += 1
            if alpha[cy, cx] == 0:
                zero_px += 1
            for dy, dx in dirs:
                ny, nx = cy + dy, cx + dx
                if 0 <= ny < h and 0 <= nx < w and open_mask[ny, nx] and not visited[ny, nx]:
                    visited[ny, nx] = True
                    q.append((ny, nx))
        return area, zero_px

    # 1. Flood exterior background from border (0, 0)
    if not open_mask[0, 0]:
        raise AssertionError("Top-left border pixel (0,0) is not transparent!")
    flood(0, 0)

    # 2. Enumerate all interior enclosed regions (hollow stems + letter counter holes)
    enclosed_zeros: List[int] = []
    ys, xs = np.where(open_mask & (~visited))
    for y, x in zip(ys.tolist(), xs.tolist()):
        if visited[y, x]:
            continue
        area, z_cnt = flood(y, x)
        if area >= 12:  # real stem interior or counter hole
            enclosed_zeros.append(z_cnt)

    min_z = min(enclosed_zeros) if enclosed_zeros else 0
    return len(enclosed_zeros), min_z


def verify_vertical_90cw_orientation(tex_id: str, alpha: np.ndarray, bbox: Tuple[int, int, int, int]) -> None:
    """Verify 90° CW orientation: letter tops on RIGHT (x ~ 444), bottoms on LEFT (x ~ 263)."""
    x0, y0, x1, y1 = bbox
    if tex_id == "cs_bg_char_vert":
        # Top glyph is 'П': continuous solid top bar on RIGHT (x near x1), open bay between legs on LEFT (x near x0)
        p_bay = alpha[y0 + 48 : y0 + 82, :]
        right_bar_cov = float((p_bay[:, x1 - 6 : x1 + 1].max(axis=1) >= 120).mean())
        left_open_cov = float((p_bay[:, x0 : x0 + 6].max(axis=1) >= 120).mean())
        if not (right_bar_cov > 0.90 and left_open_cov < 0.15):
            raise AssertionError(
                f"{tex_id}: 90° CW orientation check failed on 'П' "
                f"(right_bar={right_bar_cov:.2f}, left_bay={left_open_cov:.2f})"
            )
    elif tex_id == "cs_bg_select_vert":
        # Bottom glyph is 'Р': top of 'Р' (RIGHT x near x1) has bowl/bar across its width,
        # while bottom of 'Р' (LEFT x near x0) is open underneath the bowl (near y1)!
        r_under_bowl = alpha[y1 - 45 : y1 - 8, :]
        right_top_bowl = float((r_under_bowl[:, x1 - 18 : x1 + 1].max(axis=1) >= 100).mean())
        left_under_open = float((r_under_bowl[:, x0 : x0 + 12].max(axis=1) >= 100).mean())
        if not (right_top_bowl > 0.70 and left_under_open < 0.15):
            raise AssertionError(
                f"{tex_id}: 90° CW orientation check failed on 'Р' "
                f"(right_top_bowl={right_top_bowl:.2f}, left_under_open={left_under_open:.2f})"
            )
    elif tex_id == "cs_bg_stage_vert":
        # Top glyph is 'А' (~115 px span): narrow apex on RIGHT (x near x1), wide two-leg base on LEFT (x near x0)
        a_band = alpha[y0 : y0 + 112, :]
        rys_r = np.where(a_band[:, x1 - 6 : x1 + 1].max(axis=1) >= 100)[0]
        rys_l = np.where(a_band[:, x0 : x0 + 6].max(axis=1) >= 100)[0]
        span_r = int(rys_r.max() - rys_r.min() + 1) if rys_r.size else 0
        span_l = int(rys_l.max() - rys_l.min() + 1) if rys_l.size else 0
        if not (span_l > span_r * 1.8 and span_r >= 15):
            raise AssertionError(
                f"{tex_id}: 90° CW orientation check failed on 'А' "
                f"(left_base_span={span_l}, right_apex_span={span_r})"
            )


# ===========================================================================
# Side-by-Side EN vs RU Preview + Simulated R/G/B Chromatic Offset Inset
# ===========================================================================

def composite_dark_panel(
    rgba: np.ndarray,
    bbox_guide: Optional[Tuple[int, int, int, int]] = None,
    bg_rgb: Tuple[int, int, int] = (18, 20, 26),
) -> Image.Image:
    h, w, _ = rgba.shape
    yy = (np.arange(h)[:, None] // 16) & 1
    xx = (np.arange(w)[None, :] // 16) & 1
    chk = np.where((yy ^ xx) == 0, bg_rgb[0], bg_rgb[0] + 9).astype(np.float32)
    bg = np.stack([chk, chk + 2.0, chk + 7.0], axis=-1)

    fg = rgba[:, :, :3].astype(np.float32)
    a = rgba[:, :, 3:4].astype(np.float32) / 255.0
    comp = np.clip(fg * a + bg * (1.0 - a), 0, 255).astype(np.uint8)
    im = Image.fromarray(comp, mode="RGB")
    if bbox_guide is not None:
        x0, y0, x1, y1 = bbox_guide
        ImageDraw.Draw(im).rectangle([x0, y0, x1, y1], outline=(0, 215, 130), width=2)
    return im


def render_chromatic_inset(
    select_rgba: np.ndarray,
    char_rgba: np.ndarray,
    width: int,
    height: int,
) -> Image.Image:
    """Simulate the in-game Character Select 3-plane R/G/B chromatic offset outline."""
    # Compose vertical stack / side-by-side preview of ВЫБОР + ПЕРСОНАЖА in upright & vertical style
    sel_u = np.array(Image.fromarray(select_rgba, mode="RGBA").transpose(Image.Transpose.ROTATE_90))
    chr_u = np.array(Image.fromarray(char_rgba, mode="RGBA").transpose(Image.Transpose.ROTATE_90))

    def crop_nz(arr: np.ndarray, pad: int = 18) -> np.ndarray:
        ys, xs = np.where(arr[:, :, 3] > 0)
        return arr[
            max(0, int(ys.min()) - pad) : min(arr.shape[0], int(ys.max()) + pad + 1),
            max(0, int(xs.min()) - pad) : min(arr.shape[1], int(xs.max()) + pad + 1),
        ]

    sel_c = crop_nz(sel_u, 16)
    chr_c = crop_nz(chr_u, 16)

    canvas = np.zeros((height, width, 3), dtype=np.float32)
    # Subtle dark stage vignette matching Character Select backdrop
    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    canvas[:, :, 0] = 16.0 + 10.0 * (1.0 - yy)
    canvas[:, :, 1] = 18.0 + 12.0 * (1.0 - yy)
    canvas[:, :, 2] = 26.0 + 18.0 * (1.0 - xx * 0.5)

    def splat_chromatic(strip_rgba: np.ndarray, dst_x: int, dst_y: int, scale: float) -> None:
        sw = max(1, int(round(strip_rgba.shape[1] * scale)))
        sh = max(1, int(round(strip_rgba.shape[0] * scale)))
        a_im = Image.fromarray(strip_rgba[:, :, 3], mode="L").resize((sw, sh), resample=Image.Resampling.LANCZOS)
        a = np.array(a_im, dtype=np.float32) / 255.0

        # 3 tinted offset planes (Cyan/Blue, Red/Magenta, White core) matching Tamsoft UI shader
        planes = (
            (-5, -3, (255.0, 55.0, 95.0), 0.78),
            (5, 3, (45.0, 215.0, 255.0), 0.78),
            (0, 0, (245.0, 245.0, 250.0), 0.92),
        )
        for ox, oy, tint, gain in planes:
            px0 = dst_x + ox
            py0 = dst_y + oy
            sx0 = max(0, -px0)
            sy0 = max(0, -py0)
            dx0 = max(0, px0)
            dy0 = max(0, py0)
            cw = min(sw - sx0, width - dx0)
            ch = min(sh - sy0, height - dy0)
            if cw <= 0 or ch <= 0:
                continue
            pa = np.clip(a[sy0 : sy0 + ch, sx0 : sx0 + cw, None] * gain, 0.0, 1.0)
            sub = canvas[dy0 : dy0 + ch, dx0 : dx0 + cw, :]
            tint_arr = np.array(tint, dtype=np.float32)[None, None, :]
            canvas[dy0 : dy0 + ch, dx0 : dx0 + cw, :] = sub * (1.0 - pa * 0.65) + tint_arr * pa

    scale_sel = min((width - 60) / float(sel_c.shape[1]), (height * 0.40) / float(sel_c.shape[0]))
    splat_chromatic(sel_c, 28, 22, scale_sel)

    scale_chr = min((width - 56) / float(chr_c.shape[1]), (height * 0.42) / float(chr_c.shape[0]))
    splat_chromatic(chr_c, 28, int(height * 0.52), scale_chr)

    return Image.fromarray(np.clip(canvas, 0, 255).astype(np.uint8), mode="RGB")


def build_comparison_preview(
    orig_rgba_map: Dict[str, np.ndarray],
    ru_rgba_map: Dict[str, np.ndarray],
    records: List[BuildRecord],
    out_path: Path,
) -> None:
    """Generate comprehensive EN vs decoded BC7 RU visual QA sheet + R/G/B chromatic inset."""
    sheet_w, sheet_h = 2960, 2140
    sheet = Image.new("RGB", (sheet_w, sheet_h), (13, 15, 20))
    draw = ImageDraw.Draw(sheet)

    try:
        h1_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 26)
        h2_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 19)
        lbl_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 16)
    except OSError:
        h1_font = h2_font = lbl_font = ImageFont.load_default()

    rec_by_id = {r.tex_id: r for r in records}
    draw.text(
        (28, 18),
        "BLEACH Rebirth of Souls — Character / Stage Select Background BC7 Localization QA (Original EN vs Decoded .dds.z RU)",
        fill=(240, 245, 255),
        font=h1_font,
    )

    # Top Left: 3 Vertical 90° CW pairs (EN | RU) side by side
    vx = 28
    for tid in ("cs_bg_char_vert", "cs_bg_select_vert", "cs_bg_stage_vert"):
        r = rec_by_id[tid]
        en_arr = orig_rgba_map[tid]
        ru_arr = ru_rgba_map[tid]
        en_bbox = compute_alpha_bbox(en_arr)

        en_im = composite_dark_panel(en_arr, bbox_guide=en_bbox)
        ru_im = composite_dark_panel(ru_arr, bbox_guide=r.bbox_xyxy)

        sc = min(620.0 / float(en_im.height), 328.0 / float(en_im.width))
        tw = max(1, int(round(en_im.width * sc)))
        th = max(1, int(round(en_im.height * sc)))
        en_th = en_im.resize((tw, th), resample=Image.Resampling.LANCZOS)
        ru_th = ru_im.resize((tw, th), resample=Image.Resampling.LANCZOS)

        draw.text((vx, 62), f"{tid} ({r.width}x{r.height})", fill=(125, 210, 255), font=h2_font)
        draw.text(
            (vx, 86),
            f"EN {list(en_bbox)} -> RU {list(r.bbox_xyxy)} | z={r.zlib_bytes:,}B",
            fill=(180, 190, 208),
            font=lbl_font,
        )
        draw.text((vx, 110), "Original EN (90° CW)", fill=(160, 168, 184), font=lbl_font)
        draw.text((vx + tw + 12, 110), "Decoded BC7 RU (90° CW)", fill=(140, 235, 175), font=lbl_font)

        sheet.paste(en_th, (vx, 134))
        draw.rectangle([vx - 1, 133, vx + tw, 134 + th], outline=(68, 76, 92), width=1)
        sheet.paste(ru_th, (vx + tw + 12, 134))
        draw.rectangle([vx + tw + 11, 133, vx + tw * 2 + 12, 134 + th], outline=(70, 130, 100), width=1)

        vx += tw * 2 + 40

    # Top Right: Simulated In-Game R/G/B Chromatic Offset Inset + Upright 1:1 Stroke Zoom
    inset_x = vx + 8
    inset_w = sheet_w - inset_x - 28
    draw.text(
        (inset_x, 62),
        "Simulated In-Game R/G/B Chromatic Offset Planes (ВЫБОР + ПЕРСОНАЖА)",
        fill=(255, 195, 130),
        font=h2_font,
    )
    inset_im = render_chromatic_inset(
        ru_rgba_map["cs_bg_select_vert"],
        ru_rgba_map["cs_bg_char_vert"],
        width=inset_w,
        height=390,
    )
    sheet.paste(inset_im, (inset_x, 94))
    draw.rectangle([inset_x - 1, 93, inset_x + inset_w, 94 + 390], outline=(110, 95, 140), width=2)

    # 1:1 Pixel-Exact Unscaled Crop of Counter Holes & Thin Outlines (BC7 decoded)
    draw.text(
        (inset_x, 502),
        "1:1 Unscaled BC7 Decoded Outline & Counter-Hole Inspection (Upright):",
        fill=(140, 235, 175),
        font=h2_font,
    )
    zy = 532
    for tid_z, lbl_z in (("cs_bg_select_vert", "ВЫБОР (1:1)"), ("cs_bg_stage_vert", "АРЕНЫ (1:1)")):
        u_arr = np.array(Image.fromarray(ru_rgba_map[tid_z], mode="RGBA").transpose(Image.Transpose.ROTATE_90))
        uys, uxs = np.where(u_arr[:, :, 3] > 0)
        crop_u = u_arr[
            max(0, int(uys.min()) - 6) : min(u_arr.shape[0], int(uys.max()) + 7),
            max(0, int(uxs.min()) - 6) : min(u_arr.shape[1], int(uxs.max()) + 7),
        ]
        c_im = composite_dark_panel(crop_u)
        if c_im.width > inset_w - 110:
            sc_z = (inset_w - 110) / float(c_im.width)
            c_im = c_im.resize((int(c_im.width * sc_z), int(c_im.height * sc_z)), resample=Image.Resampling.LANCZOS)
        if zy + c_im.height < 825:
            draw.text((inset_x, zy + 4), lbl_z, fill=(185, 195, 215), font=lbl_font)
            sheet.paste(c_im, (inset_x + 115, zy))
            draw.rectangle(
                [inset_x + 114, zy - 1, inset_x + 115 + c_im.width, zy + c_im.height],
                outline=(70, 82, 100),
                width=1,
            )
            zy += c_im.height + 12

    # Middle Band: Upright Rotated (90° CCW) Full Comparison of All 3 Vertical Outlines (EN vs RU)
    draw.text(
        (28, 842),
        "Upright 90° CCW Readability & Proportions Check — Vertical Hollow Outlines (Original EN above, Decoded BC7 RU below):",
        fill=(240, 245, 255),
        font=h2_font,
    )
    uy_base = 874
    ux = 28
    for tid in ("cs_bg_char_vert", "cs_bg_select_vert", "cs_bg_stage_vert"):
        en_u = np.array(Image.fromarray(orig_rgba_map[tid], mode="RGBA").transpose(Image.Transpose.ROTATE_90))
        ru_u = np.array(Image.fromarray(ru_rgba_map[tid], mode="RGBA").transpose(Image.Transpose.ROTATE_90))

        def tight_comp(a: np.ndarray) -> Image.Image:
            ys, xs = np.where(a[:, :, 3] > 0)
            sub = a[max(0, int(ys.min()) - 8) : min(a.shape[0], int(ys.max()) + 9), max(0, int(xs.min()) - 8) : min(a.shape[1], int(xs.max()) + 9)]
            im = composite_dark_panel(sub)
            sc_u = 104.0 / float(im.height)
            return im.resize((max(1, int(round(im.width * sc_u))), 104), resample=Image.Resampling.LANCZOS)

        en_strip = tight_comp(en_u)
        ru_strip = tight_comp(ru_u)
        col_w = max(en_strip.width, ru_strip.width)

        draw.text((ux, uy_base), f"{tid} — EN vs RU", fill=(125, 210, 255), font=lbl_font)
        sheet.paste(en_strip, (ux, uy_base + 24))
        sheet.paste(ru_strip, (ux, uy_base + 136))
        ux += col_w + 48

    # Bottom Section: Horizontal Solid Banners (2992x272 and 2100x272) — Original EN vs Decoded BC7 RU
    hy = 1146
    for tid in ("cs_bg_char_select_horiz", "cs_bg_stage_select_horiz"):
        r = rec_by_id[tid]
        en_arr = orig_rgba_map[tid]
        ru_arr = ru_rgba_map[tid]
        en_bbox = compute_alpha_bbox(en_arr)

        en_im = composite_dark_panel(en_arr, bbox_guide=en_bbox)
        ru_im = composite_dark_panel(ru_arr, bbox_guide=r.bbox_xyxy)

        max_banner_w = sheet_w - 56
        sc_b = min(0.82, max_banner_w / float(r.width))
        bw = max(1, int(round(r.width * sc_b)))
        bh = max(1, int(round(r.height * sc_b)))

        en_b = en_im.resize((bw, bh), resample=Image.Resampling.LANCZOS)
        ru_b = ru_im.resize((bw, bh), resample=Image.Resampling.LANCZOS)

        draw.text(
            (28, hy),
            f"{tid} ({r.width}x{r.height}) | EN bbox={list(en_bbox)} -> RU bbox={list(r.bbox_xyxy)} | dds={r.dds_bytes:,} B | .dds.z={r.zlib_bytes:,} B | err(rgb={r.max_rgb_err}, a={r.max_alpha_err}, mean_a={r.mean_alpha_err:.4f})",
            fill=(125, 210, 255),
            font=h2_font,
        )
        sheet.paste(en_b, (28, hy + 28))
        draw.rectangle([27, hy + 27, 28 + bw, hy + 28 + bh], outline=(68, 76, 92), width=1)
        sheet.paste(ru_b, (28, hy + 28 + bh + 8))
        draw.rectangle([27, hy + 27 + bh + 8, 28 + bw, hy + 28 + bh * 2 + 8], outline=(70, 130, 100), width=1)

        hy += bh * 2 + 64

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")


# ===========================================================================
# Idempotent Manifest Update & Full Build Pipeline
# ===========================================================================

def update_manifest_idempotent(manifest_path: Path, records: List[BuildRecord]) -> Tuple[int, int, int]:
    """Idempotently add/update ONLY the 5 cs_bg_* entries in ui_Character_Select_mdl.cat."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw_groups = manifest.get("raw_cat_dds_hash", [])
    cs_group = None
    for grp in raw_groups:
        rels = grp.get("target_rels", [])
        if any("ui_Character_Select_mdl.cat" in r for r in rels):
            cs_group = grp
            break
    if cs_group is None:
        raise RuntimeError("ui_Character_Select_mdl.cat group not found in manifest.json")

    new_entries_by_id = {
        r.tex_id: {
            "id": r.tex_id,
            "file": f"{r.tex_id}.dds.z",
            "width": r.width,
            "height": r.height,
            "dxgi": 98,
            "dds_bytes": r.dds_bytes,
            "src_fnv1a64": r.src_fnv1a64,
            "src_crc32": r.src_crc32,
        }
        for r in records
    }
    ordered_cs_ids = [s.tex_id for s in CS_SPECS]
    cs_id_set = set(ordered_cs_ids)

    # Preserve p1_ready, p2_ready, and any non-cs_bg_* entries in their exact order,
    # then place the 5 cs_bg_* entries in deterministic canonical order.
    preserved = [e for e in cs_group.get("entries", []) if e.get("id") not in cs_id_set]
    preserved_ids = [e.get("id") for e in preserved]
    if preserved_ids != ["p1_ready", "p2_ready"]:
        raise AssertionError(f"Expected preserved CS entries ['p1_ready', 'p2_ready'], got {preserved_ids}")

    cs_group["entries"] = preserved + [new_entries_by_id[tid] for tid in ordered_cs_ids]

    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # Reload & verify counts and disk existence across the entire manifest
    reloaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    all_dds_entries = (
        [e for g in reloaded.get("pzzecat_named", []) for e in g.get("entries", [])]
        + [e for g in reloaded.get("pzzecat_dds_hash", []) for e in g.get("entries", [])]
        + [e for g in reloaded.get("raw_cat_dds_hash", []) for e in g.get("entries", [])]
    )
    all_tmd_entries = (
        [t for g in reloaded.get("pzzecat_named", []) for t in g.get("tmd_patches", [])]
        + [t for g in reloaded.get("pzzecat_dds_hash", []) for t in g.get("tmd_patches", [])]
        + [t for g in reloaded.get("raw_cat_dds_hash", []) for t in g.get("tmd_patches", [])]
    )
    unique_tmd_files = sorted({t["file"] for t in all_tmd_entries})

    for e in all_dds_entries:
        p = OUT_TEX_DIR / e["file"]
        if not p.is_file():
            raise AssertionError(f"Manifest references missing .dds.z file: {p}")
    for tf in unique_tmd_files:
        p = OUT_TEX_DIR / tf
        if not p.is_file():
            raise AssertionError(f"Manifest references missing .tmd.z file: {p}")

    cs_count = len(reloaded["raw_cat_dds_hash"][0]["entries"])
    if len(all_dds_entries) != 93:
        raise AssertionError(f"Expected 93 total .dds.z manifest entries, got {len(all_dds_entries)}")
    if len(unique_tmd_files) != 5:
        raise AssertionError(f"Expected 5 unique .tmd.z files in manifest, got {len(unique_tmd_files)}")
    if cs_count != 7:
        raise AssertionError(f"Expected 7 entries in ui_Character_Select_mdl.cat, got {cs_count}")

    return len(all_dds_entries), len(unique_tmd_files), cs_count


def build_charselect_bg(game_dir: Path, preview_out: Path) -> List[BuildRecord]:
    t0 = time.perf_counter()
    font_path = select_bold_font()

    cat_hi_path = game_dir / "00HIGH" / "ui" / "ui_Character_Select_mdl.cat"
    cat_mid_path = game_dir / "01MIDDLE" / "ui" / "ui_Character_Select_mdl.cat"
    if not cat_hi_path.is_file() or not cat_mid_path.is_file():
        raise FileNotFoundError(f"Missing game .cat files under {game_dir} (read-only check)")

    cat_hi = cat_hi_path.read_bytes()
    cat_mid = cat_mid_path.read_bytes()
    if cat_hi != cat_mid:
        raise AssertionError(
            f"00HIGH ({len(cat_hi)} B) and 01MIDDLE ({len(cat_mid)} B) ui_Character_Select_mdl.cat differ!"
        )

    OUT_TEX_DIR.mkdir(parents=True, exist_ok=True)

    orig_rgba_map: Dict[str, np.ndarray] = {}
    ru_rgba_map: Dict[str, np.ndarray] = {}
    records: List[BuildRecord] = []

    for spec in CS_SPECS:
        src_blob = cat_hi[spec.cat_offset : spec.cat_offset + spec.dds_bytes]
        if len(src_blob) != spec.dds_bytes:
            raise AssertionError(f"{spec.tex_id}: truncated slice in ui_Character_Select_mdl.cat")

        hdr = src_blob[:148]
        validate_dx10_bc7_header(hdr, spec.width, spec.height)
        expected_dds_bytes = 148 + (spec.width // 4) * (spec.height // 4) * 16
        if expected_dds_bytes != spec.dds_bytes:
            raise AssertionError(f"{spec.tex_id}: dds_bytes {spec.dds_bytes} != {expected_dds_bytes}")

        src_crc = crc32_hex(src_blob)
        if src_crc != spec.expected_crc32:
            raise AssertionError(
                f"{spec.tex_id}: src_crc32 mismatch: got {src_crc}, expected {spec.expected_crc32}"
            )
        src_fnv = fnv1a64_hex(src_blob)

        # Verify exact 1 occurrence in BOTH 00HIGH and 01MIDDLE
        occ_hi = cat_hi.count(src_blob)
        occ_mid = cat_mid.count(src_blob)
        if occ_hi != 1 or occ_mid != 1:
            raise AssertionError(
                f"{spec.tex_id}: expected 1 occurrence in 00HIGH & 01MIDDLE, got ({occ_hi}, {occ_mid})"
            )

        orig_rgba = np.array(Image.open(io.BytesIO(src_blob)).convert("RGBA"), dtype=np.uint8)
        orig_rgba_map[spec.tex_id] = orig_rgba

        deep_interior_mask: Optional[np.ndarray] = None
        if spec.is_vertical_outline:
            target_rgba, deep_interior_mask = build_vertical_outline_tex(spec, font_path)
        else:
            target_rgba = build_horizontal_solid_tex(spec, font_path)

        bc7_payload = encode_bc7_mode6_const_rgb(target_rgba, FG_RGB)
        raw_dds = hdr + bc7_payload
        if len(raw_dds) != spec.dds_bytes:
            raise AssertionError(f"{spec.tex_id}: encoded DDS len {len(raw_dds)} != {spec.dds_bytes}")

        compressed = zlib.compress(raw_dds, level=9)
        out_z_path = OUT_TEX_DIR / f"{spec.tex_id}.dds.z"
        out_z_path.write_bytes(compressed)

        # Full round-trip verification from disk .dds.z via Pillow BC7 + pure-NumPy ref decoder
        inflated = zlib.decompress(out_z_path.read_bytes())
        if len(inflated) != spec.dds_bytes or inflated != raw_dds:
            raise AssertionError(f"{spec.tex_id}: zlib round-trip mismatch")
        validate_dx10_bc7_header(inflated[:148], spec.width, spec.height)

        pil_dec = np.array(Image.open(io.BytesIO(inflated)).convert("RGBA"), dtype=np.uint8)
        ref_dec = decode_bc7_mode6_ref(inflated[148:], spec.width, spec.height)
        if pil_dec.shape != (spec.height, spec.width, 4):
            raise AssertionError(f"{spec.tex_id}: decoded shape {pil_dec.shape} mismatch")
        if not np.array_equal(pil_dec, ref_dec):
            raise AssertionError(f"{spec.tex_id}: Pillow BC7 vs reference decoder mismatch")

        # Full-ink bbox (alpha > 0) and strict >=6 px outer border leak assertions
        bbox = compute_alpha_bbox(pil_dec)
        bx0, by0, bx1, by1 = bbox
        ax0, ay0, ax1, ay1 = spec.allowed_bbox
        if bx0 < 6 or by0 < 6 or bx1 > spec.width - 7 or by1 > spec.height - 7:
            raise AssertionError(f"{spec.tex_id}: edge margin < 6 px! bbox={bbox}")
        if bx0 < ax0 or by0 < ay0 or bx1 > ax1 or by1 > ay1:
            raise AssertionError(
                f"{spec.tex_id}: decoded bbox {bbox} outside target bounds {spec.allowed_bbox}"
            )

        # Exterior border alpha==0 check + global transparent pixel zero-leak check
        if (
            np.any(pil_dec[:6, :, 3] != 0)
            or np.any(pil_dec[-6:, :, 3] != 0)
            or np.any(pil_dec[:, :6, 3] != 0)
            or np.any(pil_dec[:, -6:, 3] != 0)
        ):
            raise AssertionError(f"{spec.tex_id}: non-zero alpha leaked into 6px exterior border")

        zero_alpha_leak = int(pil_dec[target_rgba[:, :, 3] == 0, 3].max())
        if zero_alpha_leak != 0:
            raise AssertionError(f"{spec.tex_id}: transparent alpha leak {zero_alpha_leak} != 0")

        nz = target_rgba[:, :, 3] > 0
        rgb_diff = np.abs(pil_dec[nz, :3].astype(np.int32) - target_rgba[nz, :3].astype(np.int32))
        alpha_diff = np.abs(pil_dec[:, :, 3].astype(np.int32) - target_rgba[:, :, 3].astype(np.int32))
        max_rgb_err = int(rgb_diff.max())
        max_alpha_err = int(alpha_diff.max())
        mean_alpha_err = float(alpha_diff.mean())
        peak_a = int(pil_dec[:, :, 3].max())

        if max_rgb_err > 2:
            raise AssertionError(f"{spec.tex_id}: max RGB error {max_rgb_err} > 2")
        if max_alpha_err > 10 or mean_alpha_err > 0.5:
            raise AssertionError(
                f"{spec.tex_id}: BC7 alpha error out of bounds (max={max_alpha_err}, mean={mean_alpha_err:.4f})"
            )

        enclosed_cnt = 0
        if spec.is_vertical_outline:
            assert deep_interior_mask is not None
            if not np.any(deep_interior_mask):
                raise AssertionError(f"{spec.tex_id}: empty deep stem interior mask")
            stem_interior_leak = int(pil_dec[deep_interior_mask, 3].max())
            if stem_interior_leak != 0:
                raise AssertionError(
                    f"{spec.tex_id}: hollow stem interior is not transparent (max alpha={stem_interior_leak})"
                )
            enclosed_cnt, min_enclosed_zeros = count_enclosed_transparent_regions(
                pil_dec[:, :, 3], wall_threshold=32
            )
            if enclosed_cnt != spec.expected_enclosed_regions or min_enclosed_zeros < 6:
                raise AssertionError(
                    f"{spec.tex_id}: topological stroke/counter-hole check failed: "
                    f"enclosed={enclosed_cnt} (expected {spec.expected_enclosed_regions}), "
                    f"min_zero_px={min_enclosed_zeros}"
                )
            verify_vertical_90cw_orientation(spec.tex_id, pil_dec[:, :, 3], bbox)
            if not (228 <= peak_a <= 240):
                raise AssertionError(f"{spec.tex_id}: peak alpha {peak_a} outside [228..240]")
        else:
            full_mask = target_rgba[:, :, 3] == 255
            if np.any(full_mask) and int(pil_dec[full_mask, 3].min()) != 255:
                raise AssertionError(f"{spec.tex_id}: solid alpha=255 degraded in BC7")

        ru_rgba_map[spec.tex_id] = pil_dec
        records.append(
            BuildRecord(
                tex_id=spec.tex_id,
                width=spec.width,
                height=spec.height,
                dds_bytes=spec.dds_bytes,
                zlib_bytes=len(compressed),
                src_fnv1a64=src_fnv,
                src_crc32=src_crc,
                bbox_xyxy=bbox,
                max_rgb_err=max_rgb_err,
                max_alpha_err=max_alpha_err,
                mean_alpha_err=mean_alpha_err,
                zero_alpha_leak=zero_alpha_leak,
                peak_alpha=peak_a,
                enclosed_regions=enclosed_cnt,
            )
        )

    total_dds_entries, total_tmd_files, cs_entries = update_manifest_idempotent(MANIFEST_PATH, records)
    build_comparison_preview(orig_rgba_map, ru_rgba_map, records, preview_out)
    elapsed = time.perf_counter() - t0

    print(f"Font         : {font_path}")
    print(f"Source .cat  : 00HIGH == 01MIDDLE ({len(cat_hi):,} B byte-identical, READ-ONLY)")
    print("-" * 114)
    for r in records:
        enc_str = f" | loops={r.enclosed_regions:2d}" if r.enclosed_regions else " | solid   "
        print(
            f"  {r.tex_id:24s} | {r.width:4d}x{r.height:<4d} | dds={r.dds_bytes:7d} B | "
            f".dds.z={r.zlib_bytes:5d} B | bbox={str(list(r.bbox_xyxy)):22s} | "
            f"fnv1a64={r.src_fnv1a64} crc32={r.src_crc32} | "
            f"a_max={r.peak_alpha:3d} err(rgb={r.max_rgb_err},a={r.max_alpha_err},mean={r.mean_alpha_err:.4f}){enc_str}"
        )
    print("-" * 114)
    print(
        f"Manifest     : {MANIFEST_PATH} (total .dds.z={total_dds_entries}, "
        f"unique .tmd.z={total_tmd_files}, ui_Character_Select_mdl.cat={cs_entries})"
    )
    print(f"Preview PNG  : {preview_out} (elapsed {elapsed:.2f}s)")
    return records


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build Russian Character/Stage Select background BC7 textures (.dds.z)"
    )
    parser.add_argument(
        "--game-dir",
        type=Path,
        default=DEFAULT_GAME_DIR,
        help="Read-only path to BLEACH Rebirth of Souls game root",
    )
    parser.add_argument(
        "--preview-out",
        type=Path,
        default=DEFAULT_ARTIFACT_DIR / "charselect_bg_preview_ru.png",
        help="Output path for side-by-side EN vs RU comparison preview PNG",
    )
    args = parser.parse_args(argv)
    build_charselect_bg(game_dir=args.game_dir, preview_out=args.preview_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
