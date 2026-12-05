#!/usr/bin/env python3
"""Build localized Russian Cyrillic Battle HUD/Result BC7 textures (.dds.z),
in-place Tamsoft tmd0 vector callout meshes (.tmd.z), and updated manifest.json
for BLEACH Rebirth of Souls (00HIGH & 01MIDDLE tiers).

Strictly READ-ONLY on D:\\SteamLibrary\\steamapps\\common\\BLEACH Rebirth of Souls.
Zero external pip dependencies: uses only Python stdlib, NumPy, Pillow, and
Windows gdi32 TrueType outline APIs via ctypes.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import io
import json
import math
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

PROJECT_DIR = Path(__file__).resolve().parent.parent
GAME_DIR = Path(r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls")
SPECS_PATH = PROJECT_DIR / "audit_data" / "battle_tex_specs.json"
PHASE8_SPECS_PATH = PROJECT_DIR / "audit_data" / "tex_specs.json"
ANTON_FONT_PATH = PROJECT_DIR / "assets" / "fonts" / "Anton-Regular.ttf"
ARIBLK_FONT_PATH = Path(r"C:\Windows\Fonts\ariblk.ttf")
OUT_TEX_DIR = PROJECT_DIR / "assets" / "textures"
MANIFEST_PATH = OUT_TEX_DIR / "manifest.json"

DEFAULT_ARTIFACT_DIR = PROJECT_DIR / "test_out" / "previews"

BC7_WEIGHTS_4 = np.array(
    [0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64],
    dtype=np.int32,
)


# ===========================================================================
# Hashing & DDS Header Validation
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


def make_dx10_bc7_header(width: int, height: int) -> bytes:
    """Construct standard 148-byte DX10 BC7_UNORM (dxgi=98, mips=1) DDS header."""
    if width % 4 != 0 or height % 4 != 0:
        raise ValueError(f"BC7 dimensions must be multiples of 4: {width}x{height}")
    pitch_or_linear = (width // 4) * (height // 4) * 16
    flags = 0x000A1007  # CAPS | HEIGHT | WIDTH | PIXELFORMAT | LINEARSIZE
    hdr = bytearray(148)
    hdr[0:4] = b"DDS "
    struct.pack_into("<7I", hdr, 4, 124, flags, height, width, pitch_or_linear, 1, 1)
    struct.pack_into("<2I", hdr, 76, 32, 4)
    hdr[84:88] = b"DX10"
    struct.pack_into("<I", hdr, 108, 0x1000)
    struct.pack_into("<5I", hdr, 128, 98, 3, 0, 1, 0)
    return bytes(hdr)


def validate_dx10_bc7_header(hdr: bytes, expected_w: int, expected_h: int) -> None:
    if len(hdr) != 148 or hdr[:4] != b"DDS ":
        raise ValueError("Invalid 148-byte DDS magic/size")
    dw_size, _flags, height, width, _pitch, _depth, mips = struct.unpack_from("<7I", hdr, 4)
    if dw_size != 124 or width != expected_w or height != expected_h or mips != 1:
        raise ValueError(f"DDS header mismatch: got {width}x{height} mips={mips}, expected {expected_w}x{expected_h}")
    if hdr[84:88] != b"DX10":
        raise ValueError("Missing DX10 fourCC")
    dxgi_fmt, res_dim, _misc, array_sz, _misc2 = struct.unpack_from("<5I", hdr, 128)
    if dxgi_fmt != 98 or res_dim != 3 or array_sz != 1:
        raise ValueError(f"Unexpected DX10 fields: dxgi={dxgi_fmt} dim={res_dim} arr={array_sz}")


# ===========================================================================
# Vectorized BC7 Mode 6 Encoders (Constant-RGB & General RGBA) + Ref Decoder
# ===========================================================================

def encode_bc7_mode6_const_rgb(rgba: np.ndarray, fg_rgb: Tuple[int, int, int]) -> bytes:
    """Zero-fringe BC7 Mode 6 encoder for single-color straight-alpha textures."""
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

    b_min_all = alpha_blocks.min(axis=1)
    b_max_all = alpha_blocks.max(axis=1)
    if fg_rgb == (255, 255, 255):
        solid_mask = b_min_all == 255
        if np.any(solid_mask):
            # Exact (255,255,255,255): mode=6, all 7-bit endpoints=127, p0=1, p1=1, indices=0
            solid_lo = (
                np.uint64(0x40)
                | (np.uint64(127) << np.uint64(7)) | (np.uint64(127) << np.uint64(14))
                | (np.uint64(127) << np.uint64(21)) | (np.uint64(127) << np.uint64(28))
                | (np.uint64(127) << np.uint64(35)) | (np.uint64(127) << np.uint64(42))
                | (np.uint64(127) << np.uint64(49)) | (np.uint64(127) << np.uint64(56))
                | (np.uint64(1) << np.uint64(63))
            )
            out_lo[solid_mask] = solid_lo
            out_hi[solid_mask] = np.uint64(1)
        nz_mask = (b_max_all > 0) & (~solid_mask)
    else:
        nz_mask = b_max_all > 0

    nz_indices = np.where(nz_mask)[0]
    for ch_start in range(0, nz_indices.size, 32768):
        sl_idx = nz_indices[ch_start : ch_start + 32768]
        ab = alpha_blocks[sl_idx]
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
            rgb0_err = max(abs(((r0 << 1) | p0) - fr), abs(((g0 << 1) | p0) - fg_c), abs(((b0 << 1) | p0) - fb))
            for p1 in (0, 1):
                r1 = int(np.argmin([abs(((c << 1) | p1) - fr) for c in range(128)]))
                g1 = int(np.argmin([abs(((c << 1) | p1) - fg_c) for c in range(128)]))
                b1 = int(np.argmin([abs(((c << 1) | p1) - fb) for c in range(128)]))
                rgb_tie = rgb0_err + max(abs(((r1 << 1) | p1) - fr), abs(((g1 << 1) | p1) - fg_c), abs(((b1 << 1) | p1) - fb))

                a0_base = np.clip((amin - p0 + 1) >> 1, 0, 127)
                a1_base = np.clip((amax - p1 + 1) >> 1, 0, 127)

                for da0 in (-1, 0, 1):
                    a0_7 = np.clip(a0_base + da0, 0, 127)
                    e0_a = (a0_7 << 1) | p0
                    for da1 in (-1, 0, 1):
                        a1_7 = np.clip(a1_base + da1, 0, 127)
                        e1_a = (a1_7 << 1) | p1

                        pal = ((64 - BC7_WEIGHTS_4[None, :]) * e0_a[:, None] + BC7_WEIGHTS_4[None, :] * e1_a[:, None] + 32) >> 6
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


def _encode_bc7_mode6_chunk(blocks_u8: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Encode a chunk of non-constant (M, 16, 4) RGBA8 blocks into BC7 Mode 6."""
    m = blocks_u8.shape[0]
    xf = blocks_u8.astype(np.float32)  # (M, 16, 4)
    # Replace RGB of transparent (alpha==0) pixels with alpha-weighted block mean RGB
    # so PCA/LSQ never pulls endpoints toward (0,0,0) on colored glows (zero dark fringes!)
    af_w = xf[:, :, 3:4] / 255.0
    a_sum = af_w.sum(axis=1, keepdims=True)  # (M, 1, 1)
    mean_vis_rgb = np.where(a_sum > 1e-4, (xf[:, :, :3] * af_w).sum(axis=1, keepdims=True) / np.maximum(a_sum, 1e-4), 0.0)
    xf_fit = xf.copy()
    z_pix = blocks_u8[:, :, 3] == 0
    if np.any(z_pix):
        xf_fit[:, :, :3] = np.where(z_pix[:, :, None], mean_vis_rgb, xf[:, :, :3])

    mu = xf_fit.mean(axis=1)           # (M, 4)
    xc = xf_fit - mu[:, None, :]       # (M, 16, 4)

    # Initial principal direction via channel of largest range + 4 power iterations
    ptp = xf_fit.max(axis=1) - xf_fit.min(axis=1)
    dom_ch = np.argmax(ptp, axis=1)
    d = np.zeros((m, 4), dtype=np.float32)
    d[np.arange(m), dom_ch] = 1.0
    for _ in range(4):
        proj = (xc * d[:, None, :]).sum(axis=2)  # (M, 16)
        d_new = (xc * proj[:, :, None]).sum(axis=1)
        norm = np.sqrt((d_new * d_new).sum(axis=1, keepdims=True))
        valid = norm[:, 0] > 1e-5
        d[valid] = d_new[valid] / norm[valid]

    proj = (xc * d[:, None, :]).sum(axis=2)
    pmin = proj.min(axis=1)[:, None]
    pmax = proj.max(axis=1)[:, None]
    e0 = np.clip(mu + pmin * d, 0.0, 255.0)
    e1 = np.clip(mu + pmax * d, 0.0, 255.0)

    w_float = BC7_WEIGHTS_4.astype(np.float32) / 64.0  # (16,)
    for _ in range(2):
        pal_f = e0[:, None, :] * (1.0 - w_float[None, :, None]) + e1[:, None, :] * w_float[None, :, None]
        d2 = ((xf_fit[:, :, None, :] - pal_f[:, None, :, :]) ** 2).sum(axis=3)  # (M, 16, 16)
        idx_f = d2.argmin(axis=2)
        w = w_float[idx_f]        # (M, 16)
        omw = 1.0 - w
        s00 = (omw * omw).sum(axis=1)
        s11 = (w * w).sum(axis=1)
        s01 = (omw * w).sum(axis=1)
        det = s00 * s11 - s01 * s01
        ok = det > 1e-3
        if np.any(ok):
            rhs0 = (omw[:, :, None] * xf_fit).sum(axis=1)
            rhs1 = (w[:, :, None] * xf_fit).sum(axis=1)
            inv_det = 1.0 / np.where(ok, det, 1.0)
            ne0 = (s11[:, None] * rhs0 - s01[:, None] * rhs1) * inv_det[:, None]
            ne1 = (s00[:, None] * rhs1 - s01[:, None] * rhs0) * inv_det[:, None]
            e0[ok] = np.clip(ne0[ok], 0.0, 255.0)
            e1[ok] = np.clip(ne1[ok], 0.0, 255.0)

    # Preserve exact alpha=0 and alpha=255 where present in block
    has_a0 = (blocks_u8[:, :, 3] == 0).any(axis=1)
    has_a255 = (blocks_u8[:, :, 3] == 255).any(axis=1)
    both_ext = has_a0 & has_a255
    swap_init = both_ext & (e0[:, 3] > e1[:, 3])
    if np.any(swap_init):
        e0[swap_init], e1[swap_init] = e1[swap_init].copy(), e0[swap_init].copy()
    pin0_low = has_a0 & ((~has_a255 & (e0[:, 3] <= e1[:, 3])) | both_ext)
    pin1_low = has_a0 & (~has_a255) & (e1[:, 3] < e0[:, 3])
    e0[pin0_low, 3] = 0.0
    e1[pin1_low, 3] = 0.0
    pin1_hi = has_a255 & ((~has_a0 & (e1[:, 3] >= e0[:, 3])) | both_ext)
    pin0_hi = has_a255 & (~has_a0) & (e0[:, 3] > e1[:, 3])
    e1[pin1_hi, 3] = 255.0
    e0[pin0_hi, 3] = 255.0

    xi = blocks_u8.astype(np.int32)
    xi_fit = np.rint(xf_fit).astype(np.int32)
    # Weight RGB error by (alpha+16)/271 so transparent pixels optimize alpha first
    rgb_w2 = ((xi[:, :, 3] + 16) * (xi[:, :, 3] + 16))[:, :, None]  # (M, 16, 1)
    best_err = np.full(m, (1 << 62), dtype=np.int64)
    best_lo = np.zeros(m, dtype=np.uint64)
    best_hi = np.zeros(m, dtype=np.uint64)
    rows_idx = np.arange(m)[:, None]

    for p0 in (0, 1):
        c0_7 = np.clip(np.rint((e0 - p0) * 0.5).astype(np.int32), 0, 127)
        ep0 = (c0_7 << 1) | p0  # (M, 4)
        for p1 in (0, 1):
            c1_7 = np.clip(np.rint((e1 - p1) * 0.5).astype(np.int32), 0, 127)
            ep1 = (c1_7 << 1) | p1  # (M, 4)

            pal = (
                (64 - BC7_WEIGHTS_4[None, :, None]) * ep0[:, None, :]
                + BC7_WEIGHTS_4[None, :, None] * ep1[:, None, :]
                + 32
            ) >> 6  # (M, 16, 4)
            diff_rgb = xi_fit[:, :, None, :3] - pal[:, None, :, :3]
            diff_a = xi[:, :, None, 3] - pal[:, None, :, 3]
            sq = (((diff_rgb * diff_rgb).sum(axis=3).astype(np.int64) * rgb_w2) >> 16) + (diff_a * diff_a).astype(np.int64)
            idx = sq.argmin(axis=2)                        # (M, 16)
            chosen_sq = sq[rows_idx, np.arange(16)[None, :], idx].sum(axis=1).astype(np.int64)

            dec_a = pal[rows_idx, idx, 3]
            zero_leak = ((xi[:, :, 3] == 0) & (dec_a != 0)).any(axis=1).astype(np.int64)
            full_leak = ((xi[:, :, 3] == 255) & (dec_a != 255)).any(axis=1).astype(np.int64)
            score = chosen_sq + zero_leak * (1 << 32) + full_leak * (1 << 30)

            imp = score < best_err
            if not np.any(imp):
                continue
            best_err[imp] = score[imp]
            cnt = int(imp.sum())

            q0 = c0_7[imp].astype(np.uint64)
            q1 = c1_7[imp].astype(np.uint64)
            p0_v = np.full(cnt, p0, dtype=np.uint64)
            p1_v = np.full(cnt, p1, dtype=np.uint64)
            idx_v = idx[imp].astype(np.uint64)

            swap = idx_v[:, 0] >= 8
            if np.any(swap):
                q0[swap], q1[swap] = q1[swap].copy(), q0[swap].copy()
                p0_v[swap], p1_v[swap] = p1_v[swap].copy(), p0_v[swap].copy()
                idx_v[swap] = np.uint64(15) - idx_v[swap]

            lo = (
                np.uint64(0x40)
                | (q0[:, 0] << np.uint64(7))
                | (q1[:, 0] << np.uint64(14))
                | (q0[:, 1] << np.uint64(21))
                | (q1[:, 1] << np.uint64(28))
                | (q0[:, 2] << np.uint64(35))
                | (q1[:, 2] << np.uint64(42))
                | (q0[:, 3] << np.uint64(49))
                | (q1[:, 3] << np.uint64(56))
                | (p0_v << np.uint64(63))
            )
            hi = p1_v | ((idx_v[:, 0] & np.uint64(0x7)) << np.uint64(1))
            for k in range(1, 16):
                hi |= idx_v[:, k] << np.uint64(4 * k)

            best_lo[imp] = lo
            best_hi[imp] = hi

    return best_lo, best_hi


def encode_bc7_mode6_general(rgba: np.ndarray, chunk_size: int = 16384) -> bytes:
    """Fast vectorized general RGBA8 BC7 Mode 6 encoder."""
    h, w, ch = rgba.shape
    if ch != 4 or (w % 4) != 0 or (h % 4) != 0:
        raise ValueError(f"Invalid RGBA shape for BC7: {rgba.shape}")

    bh, bw = h // 4, w // 4
    blocks = rgba.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4).reshape(-1, 16, 4)
    n_blocks = blocks.shape[0]

    out_lo = np.full(n_blocks, np.uint64(0x40), dtype=np.uint64)
    out_hi = np.zeros(n_blocks, dtype=np.uint64)

    # Fast exact path for constant 4x4 blocks (covers ~80% of bigcounter_rgb & HUD borders!)
    b_min = blocks.min(axis=1)
    b_max = blocks.max(axis=1)
    is_const = np.all(b_min == b_max, axis=1)
    is_zero = is_const & np.all(b_min == 0, axis=1)
    const_nz = np.where(is_const & (~is_zero))[0]

    if const_nz.size > 0:
        vals = b_min[const_nz].astype(np.int32)  # (C, 4)
        best_c_err = np.full(const_nz.size, 1 << 30, dtype=np.int32)
        best_c_lo = np.zeros(const_nz.size, dtype=np.uint64)
        best_c_hi = np.zeros(const_nz.size, dtype=np.uint64)

        # BC7 Mode 5 exact path for constant (0, 0, 0, A) blocks (e.g. (0,0,0,255) -> exact 0 error on RGB & Alpha!)
        m5_black = (vals[:, 0] == 0) & (vals[:, 1] == 0) & (vals[:, 2] == 0)
        if np.any(m5_black):
            a8 = vals[m5_black, 3].astype(np.uint64)
            best_c_err[m5_black] = 0
            best_c_lo[m5_black] = np.uint64(0x20) | (a8 << np.uint64(50)) | ((a8 & np.uint64(0x3F)) << np.uint64(58))
            best_c_hi[m5_black] = a8 >> np.uint64(6)

        for p in (0, 1):
            q7 = np.clip((vals - p + 1) >> 1, 0, 127)
            rec = (q7 << 1) | p
            err = np.abs(vals - rec).sum(axis=1) + (((vals[:, 3] == 255) & (rec[:, 3] != 255)).astype(np.int32) * 1000)
            imp = err < best_c_err
            if np.any(imp):
                best_c_err[imp] = err[imp]
                q = q7[imp].astype(np.uint64)
                pv = np.uint64(p)
                lo = (
                    np.uint64(0x40)
                    | (q[:, 0] << np.uint64(7)) | (q[:, 0] << np.uint64(14))
                    | (q[:, 1] << np.uint64(21)) | (q[:, 1] << np.uint64(28))
                    | (q[:, 2] << np.uint64(35)) | (q[:, 2] << np.uint64(42))
                    | (q[:, 3] << np.uint64(49)) | (q[:, 3] << np.uint64(56))
                    | (pv << np.uint64(63))
                )
                hi = np.full(int(imp.sum()), pv, dtype=np.uint64)
                best_c_lo[imp] = lo
                best_c_hi[imp] = hi
        out_lo[const_nz] = best_c_lo
        out_hi[const_nz] = best_c_hi

    var_idx = np.where(~is_const)[0]
    for start in range(0, var_idx.size, chunk_size):
        sl = var_idx[start : start + chunk_size]
        lo_c, hi_c = _encode_bc7_mode6_chunk(blocks[sl])
        out_lo[sl] = lo_c
        out_hi[sl] = hi_c

    packed = np.empty((n_blocks, 2), dtype="<u8")
    packed[:, 0] = out_lo
    packed[:, 1] = out_hi
    return packed.tobytes()


def decode_bc7_mode6_ref(payload: bytes, width: int, height: int) -> np.ndarray:
    """Pure-NumPy BC7 Mode 6 (+ Mode 5 constant black/alpha) reference decoder."""
    bh, bw = height // 4, width // 4
    blocks = np.frombuffer(payload, dtype="<u8").reshape(-1, 2)
    lo = blocks[:, 0]
    hi = blocks[:, 1]
    is_m6 = (lo & np.uint64(0x7F)) == np.uint64(0x40)
    is_m5 = (lo & np.uint64(0x3F)) == np.uint64(0x20)
    if not np.all(is_m6 | is_m5):
        raise ValueError("Unsupported BC7 block mode encountered")

    p0 = ((lo >> np.uint64(63)) & np.uint64(1)).astype(np.int32)
    p1 = (hi & np.uint64(1)).astype(np.int32)

    def ep(s0: int, s1: int) -> Tuple[np.ndarray, np.ndarray]:
        v0 = (((lo >> np.uint64(s0)) & np.uint64(0x7F)).astype(np.int32) << 1) | p0
        v1 = (((lo >> np.uint64(s1)) & np.uint64(0x7F)).astype(np.int32) << 1) | p1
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
        out_blocks[:, :, ch_i] = (((64 - w_pix) * c0[:, None] + w_pix * c1[:, None] + 32) >> 6).astype(np.uint8)

    if np.any(is_m5):
        m5_a0 = ((lo[is_m5] >> np.uint64(50)) & np.uint64(0xFF)).astype(np.uint8)
        out_blocks[is_m5, :, :3] = 0
        out_blocks[is_m5, :, 3] = m5_a0[:, None]

    return out_blocks.reshape(bh, bw, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(height, width, 4)


# ===========================================================================
# Supersampled Typography & Outline / Badge Rendering Helpers
# ===========================================================================

def make_straight_rgba(alpha: np.ndarray, fg_rgb: Tuple[int, int, int] = (255, 255, 255)) -> np.ndarray:
    h, w = alpha.shape
    out = np.zeros((h, w, 4), dtype=np.uint8)
    m = alpha > 0
    out[m, 0] = fg_rgb[0]
    out[m, 1] = fg_rgb[1]
    out[m, 2] = fg_rgb[2]
    out[:, :, 3] = alpha
    return out


def downsample_straight_single_color(hi_rgba: np.ndarray, mid_w: int, mid_h: int, fg_rgb: Tuple[int, int, int] = (255, 255, 255)) -> np.ndarray:
    alpha_im = Image.fromarray(hi_rgba[:, :, 3], mode="L")
    mid_a = np.array(alpha_im.resize((mid_w, mid_h), resample=Image.Resampling.LANCZOS), dtype=np.uint8)
    return make_straight_rgba(mid_a, fg_rgb)


def downsample_general_rgba(hi_rgba: np.ndarray, mid_w: int, mid_h: int) -> np.ndarray:
    """Premultiplied-alpha LANCZOS downsample to prevent dark color fringes."""
    arr = hi_rgba.astype(np.float32)
    a = arr[:, :, 3:4] / 255.0
    pre = np.concatenate([arr[:, :, :3] * a, arr[:, :, 3:4]], axis=2)
    chs = []
    for c in range(4):
        im_c = Image.fromarray(np.clip(np.rint(pre[:, :, c]), 0, 255).astype(np.uint8), mode="L")
        chs.append(np.array(im_c.resize((mid_w, mid_h), resample=Image.Resampling.LANCZOS), dtype=np.float32))
    p_mid = np.stack(chs, axis=2)
    a_mid = p_mid[:, :, 3:4]
    out_rgb = np.where(a_mid > 0.5, p_mid[:, :, :3] * (255.0 / np.maximum(a_mid, 1.0)), 0.0)
    out = np.concatenate([np.clip(np.rint(out_rgb), 0, 255), np.clip(np.rint(a_mid), 0, 255)], axis=2).astype(np.uint8)
    out[out[:, :, 3] == 0, :3] = 0
    return out


def render_4x_solid_and_outline_strip(
    text: str,
    font_path: Path,
    target_cap_h: int,
    stroke_px_1x: float = 0.0,
    max_width_px: Optional[int] = None,
    condense_width_px: Optional[int] = None,
    outline_mode: str = "ring",  # "solid", "ring" (hollow outline), or "both"
) -> Tuple[np.ndarray, Optional[np.ndarray], int, int]:
    """Render 4x supersampled solid mask and/or hollow outline ring mask calibrated to flat cap height."""
    ss = 4
    font_sz_4x = max(160, min(1800, int(round(target_cap_h * ss * 1.25))))
    font = ImageFont.truetype(str(font_path), font_sz_4x)

    pad = 256
    ref_b = font.getbbox("ПН")
    txt_b = font.getbbox(text)
    cw = max(txt_b[2], ref_b[2]) + pad * 2
    ch = max(txt_b[3], ref_b[3]) + pad * 2

    ref_im = Image.new("L", (ref_b[2] + pad * 2, ch), 0)
    ImageDraw.Draw(ref_im).text((pad, pad), "ПН", fill=255, font=font)
    rys = np.where(np.array(ref_im) > 0)[0]
    ref_y0, ref_y1 = int(rys.min()), int(rys.max())
    raw_cap_4x = ref_y1 - ref_y0 + 1

    v_scale_to_1x = float(target_cap_h) / float(raw_cap_4x)
    # Stroke width in 4x canvas coordinates so after scaling to 1x it equals stroke_px_1x
    sw_4x = max(1, int(round((stroke_px_1x * 0.5) / v_scale_to_1x))) if stroke_px_1x > 0 else 0

    solid_im = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(solid_im).text((pad, pad), text, fill=255, font=font)
    s_arr = np.array(solid_im, dtype=np.uint8)

    if stroke_px_1x > 0 and outline_mode in ("ring", "both"):
        # True hollow outline centered on glyph boundary:
        # outer = stroke_width=sw_4x, inner = eroded by sw_4x (via inverted stroke or distance/MinFilter)
        outer_im = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(outer_im).text((pad, pad), text, fill=255, font=font, stroke_width=sw_4x, stroke_fill=255)
        o_arr = np.array(outer_im, dtype=np.uint8)
        # Inner core eroded cleanly by sw_4x on 4x binary mask using circular/box erosion or EDT
        ero_size = max(3, int(sw_4x) * 2 + 1)
        inner_arr = np.array(solid_im.filter(ImageFilter.MinFilter(ero_size)), dtype=np.uint8)
        ring_4x = np.clip(o_arr.astype(np.int32) - inner_arr.astype(np.int32), 0, 255).astype(np.uint8)
        union_arr = o_arr
    else:
        ring_4x = None
        union_arr = s_arr

    ys, xs = np.where(union_arr > 0)
    x0_4x, x1_4x = int(xs.min()) - 8, int(xs.max()) + 8
    y0_4x = min(int(ys.min()), ref_y0) - 16
    y1_4x = max(int(ys.max()), ref_y1) + 16

    crop_s = Image.fromarray(s_arr[y0_4x : y1_4x + 1, x0_4x : x1_4x + 1], mode="L")
    out_h = max(1, int(round(crop_s.height * v_scale_to_1x)))
    nat_w = max(1, int(round(crop_s.width * v_scale_to_1x)))
    if condense_width_px is not None:
        out_w = condense_width_px
    elif max_width_px is not None and nat_w > max_width_px:
        out_w = max_width_px
    else:
        out_w = nat_w

    s_1x = np.array(crop_s.resize((out_w, out_h), resample=Image.Resampling.BOX), dtype=np.uint8)
    r_1x = None
    if ring_4x is not None:
        crop_r = Image.fromarray(ring_4x[y0_4x : y1_4x + 1, x0_4x : x1_4x + 1], mode="L")
        r_1x = np.array(crop_r.resize((out_w, out_h), resample=Image.Resampling.BOX), dtype=np.uint8)
        # Boost peak ring alpha so thin strokes stay crisp white after 4x box filter
        peak = int(r_1x.max())
        if 140 <= peak < 255:
            r_1x = np.clip(np.rint(r_1x.astype(np.float32) * (255.0 / peak)), 0, 255).astype(np.uint8)

    nz_union = (r_1x > 0) if r_1x is not None else (s_1x > 0)
    if r_1x is not None:
        nz_union = nz_union | (s_1x > 0)
    _, nzx = np.where(nz_union)
    cx0, cx1 = int(nzx.min()), int(nzx.max()) + 1
    s_1x = s_1x[:, cx0:cx1]
    if r_1x is not None:
        r_1x = r_1x[:, cx0:cx1]

    cap_top = int(round((ref_y0 - y0_4x) * (out_h / float(crop_s.height))))
    cap_bot = cap_top + target_cap_h - 1
    return s_1x, r_1x, cap_top, cap_bot


def place_strip_on_canvas(
    canvas_w: int,
    canvas_h: int,
    strip: np.ndarray,
    cap_top_in_strip: int,
    target_cap_y0: int,
    align: str = "center",
    anchor_x: int = 0,
    min_margin_y: int = 2,
    min_margin_x: int = 2,
) -> np.ndarray:
    sh, sw = strip.shape
    dst_y0 = target_cap_y0 - cap_top_in_strip
    if align == "center":
        dst_x0 = (canvas_w - sw) // 2 + anchor_x
    elif align == "left":
        dst_x0 = anchor_x
    elif align == "right":
        dst_x0 = anchor_x - sw + 1
    else:
        raise ValueError(f"Invalid align={align}")

    ys_nz, xs_nz = np.where(strip > 0)
    if ys_nz.size > 0:
        land_y0 = dst_y0 + int(ys_nz.min())
        land_y1 = dst_y0 + int(ys_nz.max())
        land_x0 = dst_x0 + int(xs_nz.min())
        land_x1 = dst_x0 + int(xs_nz.max())
        if (
            land_y0 < min_margin_y
            or land_y1 > canvas_h - 1 - min_margin_y
            or land_x0 < min_margin_x
            or land_x1 > canvas_w - 1 - min_margin_x
        ):
            raise AssertionError(
                f"place_strip_on_canvas ink [{land_x0}..{land_x1}, {land_y0}..{land_y1}] "
                f"violates margin ({min_margin_x},{min_margin_y}) on {canvas_w}x{canvas_h} canvas!"
            )

    alpha = np.zeros((canvas_h, canvas_w), dtype=np.uint8)
    sy0 = max(0, -dst_y0)
    sx0 = max(0, -dst_x0)
    dy0 = max(0, dst_y0)
    dx0 = max(0, dst_x0)
    ch = min(sh - sy0, canvas_h - dy0)
    cw = min(sw - sx0, canvas_w - dx0)
    if ch > 0 and cw > 0:
        alpha[dy0 : dy0 + ch, dx0 : dx0 + cw] = strip[sy0 : sy0 + ch, sx0 : sx0 + cw]
    return alpha


# ===========================================================================
# Specialized Battle HUD & Callout Renderers (00HIGH -> LANCZOS 01MIDDLE)
# ===========================================================================

def build_segmented_readygo_group(
    canvas_w: int,
    canvas_h: int,
    segments: Sequence[str],
    font_path: Path,
    target_cap_y0: int,
    target_cap_y1: int,
    stroke_px: float,
    max_total_w: int,
) -> Tuple[np.ndarray, np.ndarray, List[np.ndarray], List[np.ndarray]]:
    """Render a multi-segment word/phrase at 4x where per-segment solid/outline masks
    are sliced cleanly from the EXACT same layout with zero inter-segment overlap."""
    ss = 4
    target_cap_h = target_cap_y1 - target_cap_y0 + 1
    font_sz_4x = min(1600, int(round(target_cap_h * ss * 1.25)))
    font = ImageFont.truetype(str(font_path), font_sz_4x)

    pad = 256
    ref_im = Image.new("L", (font.getbbox("ПН")[2] + pad * 2, font_sz_4x * 2 + pad * 2), 0)
    ImageDraw.Draw(ref_im).text((pad, pad), "ПН", fill=255, font=font)
    rys = np.where(np.array(ref_im) > 0)[0]
    ref_y0, ref_y1 = int(rys.min()), int(rys.max())
    raw_cap_4x = ref_y1 - ref_y0 + 1
    v_scale = float(target_cap_h) / float(raw_cap_4x)
    sw_4x = max(1, int(round((stroke_px * 0.5) / v_scale)))
    ero_size = max(3, int(sw_4x) * 2 + 1)

    # Extra tracking gap in 4x pixels so adjacent per-letter outline masks never overlap
    gap_4x = int(round((stroke_px + 4.0) / v_scale))
    cur_x = pad
    seg_x_positions: List[int] = []
    for seg in segments:
        seg_x_positions.append(cur_x)
        adv = int(round(font.getlength(seg)))
        cur_x += adv + (0 if seg == " " else gap_4x)

    cw_4x = cur_x + pad * 2
    ch_4x = font_sz_4x * 2 + pad * 2

    seg_solids_4x: List[np.ndarray] = []
    seg_rings_4x: List[np.ndarray] = []
    full_solid_4x = np.zeros((ch_4x, cw_4x), dtype=np.uint8)
    full_ring_4x = np.zeros((ch_4x, cw_4x), dtype=np.uint8)

    for seg, sx in zip(segments, seg_x_positions):
        if not seg.strip():
            continue
        im_s = Image.new("L", (cw_4x, ch_4x), 0)
        ImageDraw.Draw(im_s).text((sx, pad), seg, fill=255, font=font)
        arr_s = np.array(im_s, dtype=np.uint8)

        im_o = Image.new("L", (cw_4x, ch_4x), 0)
        ImageDraw.Draw(im_o).text((sx, pad), seg, fill=255, font=font, stroke_width=sw_4x, stroke_fill=255)
        arr_o = np.array(im_o, dtype=np.uint8)
        arr_in = np.array(im_s.filter(ImageFilter.MinFilter(ero_size)), dtype=np.uint8)
        arr_r = np.clip(arr_o.astype(np.int32) - arr_in.astype(np.int32), 0, 255).astype(np.uint8)

        seg_solids_4x.append(arr_s)
        seg_rings_4x.append(arr_r)
        full_solid_4x = np.maximum(full_solid_4x, arr_s)
        full_ring_4x = np.maximum(full_ring_4x, arr_r)

    ys, xs = np.where((full_solid_4x > 0) | (full_ring_4x > 0))
    x0, x1 = int(xs.min()) - 12, int(xs.max()) + 12
    y0 = min(int(ys.min()), ref_y0) - 16
    y1 = max(int(ys.max()), ref_y1) + 16

    crop_h = y1 - y0 + 1
    crop_w = x1 - x0 + 1
    out_h = max(1, int(round(crop_h * v_scale)))
    out_w = min(max_total_w, max(1, int(round(crop_w * v_scale))))
    cap_top = int(round((ref_y0 - y0) * (out_h / float(crop_h))))

    def to_canvas(arr_4x: np.ndarray, boost_ring: bool = False) -> np.ndarray:
        cr = Image.fromarray(arr_4x[y0 : y1 + 1, x0 : x1 + 1], mode="L")
        sc = np.array(cr.resize((out_w, out_h), resample=Image.Resampling.BOX), dtype=np.uint8)
        if boost_ring:
            pk = int(sc.max())
            if 140 <= pk < 255:
                sc = np.clip(np.rint(sc.astype(np.float32) * (255.0 / pk)), 0, 255).astype(np.uint8)
        return place_strip_on_canvas(canvas_w, canvas_h, sc, cap_top, target_cap_y0, align="center")

    full_s = to_canvas(full_solid_4x, False)
    full_r = to_canvas(full_ring_4x, True)
    seg_s_list = [to_canvas(a, False) for a in seg_solids_4x]
    seg_r_list = [to_canvas(a, True) for a in seg_rings_4x]
    return full_s, full_r, seg_s_list, seg_r_list


def composite_alpha_over(dst_rgba: np.ndarray, src_rgba: np.ndarray) -> np.ndarray:
    """Porter-Duff straight-alpha src OVER dst."""
    sa = src_rgba[:, :, 3:4].astype(np.float32) / 255.0
    da = dst_rgba[:, :, 3:4].astype(np.float32) / 255.0
    out_a = sa + da * (1.0 - sa)
    num_rgb = src_rgba[:, :, :3].astype(np.float32) * sa + dst_rgba[:, :, :3].astype(np.float32) * da * (1.0 - sa)
    out_rgb = np.where(out_a > 1e-5, num_rgb / np.maximum(out_a, 1e-5), 0.0)
    out = np.concatenate([np.clip(np.rint(out_rgb), 0, 255), np.clip(np.rint(out_a * 255.0), 0, 255)], axis=2).astype(np.uint8)
    out[out[:, :, 3] == 0, :3] = 0
    return out


def build_evolution_badge(orig_80_rgba: np.ndarray) -> np.ndarray:
    """Preserve exact Bandai outer white frame of dds[80] (568x184) and draw crisp Anton 'ПРОБУЖДЕНИЕ'."""
    out = orig_80_rgba.copy()
    # Original white border inner edge is x=49..519, y=32..151; interior dark box is (0,0,0,185)
    out[33:151, 50:519] = np.array([0, 0, 0, 185], dtype=np.uint8)
    s_strip, _, cap_top, _ = render_4x_solid_and_outline_strip(
        "ПРОБУЖДЕНИЕ", ANTON_FONT_PATH, target_cap_h=92, max_width_px=438, condense_width_px=432
    )
    txt_a = place_strip_on_canvas(568, 184, s_strip, cap_top, target_cap_y0=46, align="center")
    return composite_alpha_over(out, make_straight_rgba(txt_a, (255, 255, 255)))


def build_reverse_full_badge(orig_rgba: np.ndarray, is_left: bool) -> np.ndarray:
    """Preserve exact beveled white grunge frame + corner glints of dds[219]/[223] (452x184)
    and paint crisp Anton 'РЕВЕРС' with authentic diagonal slash & grunge."""
    h, w, _ = orig_rgba.shape
    out = orig_rgba.copy()
    yy, xx = np.mgrid[0:h, 0:w]

    # Exact measured interior pentagon strictly inside the white beveled grunge frame:
    # [219] L: top=42, bot=131, left=85, right=363, bottom-right 45-deg bevel x+y <= 454
    # [223] R: top=42, bot=131, left=86, right=364, bottom-left  45-deg bevel y-x <= 20
    if is_left:
        interior_pent = (yy >= 42) & (yy <= 131) & (xx >= 85) & (xx <= 363) & ((xx + yy) <= 454)
    else:
        interior_pent = (yy >= 42) & (yy <= 131) & (xx >= 86) & (xx <= 364) & ((yy - xx) <= 20)

    out[interior_pent] = np.array([1, 1, 1, 185], dtype=np.uint8)

    # Render bold condensed Anton "РЕВЕРС" matching original REVERSE cap height [49..132] (84 px)
    s_strip, _, cap_top, _ = render_4x_solid_and_outline_strip(
        "РЕВЕРС", ANTON_FONT_PATH, target_cap_h=82, condense_width_px=254
    )
    anchor_shift = -4 if is_left else 4
    txt_a = place_strip_on_canvas(w, h, s_strip, cap_top, target_cap_y0=48, align="center", anchor_x=anchor_shift)

    # Cut authentic thin diagonal slash across "РЕВЕРС" matching original [219] / [223] angle!
    if is_left:
        slash_y = -0.1403 * xx + 123.5
    else:
        slash_y = 0.1403 * xx + 58.0
    dist_slash = np.abs(yy - slash_y)
    slash_keep = np.clip((dist_slash - 1.35) / 1.1, 0.0, 1.0)

    # Deterministic micro-grunge speckles matching original frame texture
    rng = np.random.default_rng(219 if is_left else 223)
    noise_small = rng.random((h // 2, w // 2), dtype=np.float32)
    noise_im = Image.fromarray((noise_small * 255).astype(np.uint8), mode="L").resize((w, h), Image.Resampling.BILINEAR)
    grunge = np.where(np.array(noise_im) > 226, 0.25, 1.0).astype(np.float32)

    final_txt_a = np.clip(np.rint(txt_a.astype(np.float32) * slash_keep * grunge), 0, 255).astype(np.uint8)
    final_txt_a[~interior_pent] = 0
    return composite_alpha_over(out, make_straight_rgba(final_txt_a, (255, 255, 255)))


def build_reverse_dim_badge(orig_rgba: np.ndarray, is_left: bool) -> np.ndarray:
    """Preserve exact dark backing plate, corner glints & 45-deg chamfer slash of dds[220]/[224] (216x104)
    and paint crisp Anton 'РЕВЕРС' clipped cleanly inside the chamfer."""
    h, w, _ = orig_rgba.shape
    out = orig_rgba.copy()
    yy, xx = np.mgrid[0:h, 0:w]

    # Exact interior region strictly inside top/bottom hairlines (y in 20..81) and chamfer slash
    if is_left:
        # [220] chamfer line is x + y = 231; keep 4px margin so glowing chamfer slash is untouched
        interior_poly = (yy >= 20) & (yy <= 78) & (xx >= 24) & (xx <= 184) & ((xx + yy) <= 225)
    else:
        # [224] chamfer line is y - x = 17; keep 4px margin so glowing chamfer slash is untouched
        interior_poly = (yy >= 20) & (yy <= 78) & (xx >= 30) & (xx <= 190) & ((yy - xx) <= 11)

    # Clear old "REVERSE" bright pixels back to opaque black backing plate
    erase_mask = interior_poly & (out[:, :, 0] > 18)
    out[erase_mask, 0] = 0
    out[erase_mask, 1] = 0
    out[erase_mask, 2] = 0
    out[erase_mask, 3] = np.maximum(out[erase_mask, 3], np.uint8(252))

    # Render crisp Anton "РЕВЕРС" matching original bbox y=[22..61] (cap_h=40)
    s_strip, _, cap_top, _ = render_4x_solid_and_outline_strip(
        "РЕВЕРС", ANTON_FONT_PATH, target_cap_h=40, condense_width_px=142
    )
    shift_x = -4 if is_left else 4
    txt_a = place_strip_on_canvas(w, h, s_strip, cap_top, target_cap_y0=22, align="center", anchor_x=shift_x)

    if is_left:
        slash_y = 0.1265 * xx + 27.93
        chamfer_clip = np.clip((225.5 - (xx + yy)) / 1.2, 0.0, 1.0)
    else:
        slash_y = -0.1246 * xx + 54.69
        chamfer_clip = np.clip((11.5 - (yy - xx)) / 1.2, 0.0, 1.0)

    slash_keep = np.clip((np.abs(yy - slash_y) - 0.85) / 0.9, 0.0, 1.0)
    final_a = np.clip(np.rint(txt_a.astype(np.float32) * slash_keep * chamfer_clip), 0, 255).astype(np.uint8)
    return composite_alpha_over(out, make_straight_rgba(final_a, (230, 230, 230)))


def build_hits_badge() -> np.ndarray:
    """Render dds[123] (232x172) 'УДАРОВ': condensed black Anton with thick white->silver
    vertical-gradient outline (~8px) + soft drop shadow matching original [123]."""
    w, h = 232, 172
    ss = 4
    w4, h4 = w * ss, h * ss
    font = ImageFont.truetype(str(ANTON_FONT_PATH), 620)
    pad = 160
    tb = font.getbbox("УДАРОВ")
    cw, ch = tb[2] + pad * 2, tb[3] + pad * 2

    im_fill = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(im_fill).text((pad, pad), "УДАРОВ", fill=255, font=font)
    arr_f = np.array(im_fill, dtype=np.uint8)
    ys, xs = np.where(arr_f > 0)
    # Fit full ink (including 'Д' descenders) to x=[26..206], y=[30..138] (so +7px outline + shadow keeps >=3px clear border)
    crop_f = im_fill.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))
    fill_w4 = (206 - 26 + 1) * ss
    fill_h4 = (138 - 30 + 1) * ss
    fill_scaled = crop_f.resize((fill_w4, fill_h4), resample=Image.Resampling.LANCZOS)

    canvas_fill_4x = Image.new("L", (w4, h4), 0)
    canvas_fill_4x.paste(fill_scaled, (26 * ss, 30 * ss))

    # Dilate by 7.2px * 4 in 4x space via exact Euclidean distance transform
    bin_f = np.array(canvas_fill_4x, dtype=np.uint8) >= 128

    def edt_sq_2d(mask_bool: np.ndarray) -> np.ndarray:
        """Exact squared Euclidean distance to True pixels in O(H*W) without scipy."""
        inf = 1e12
        f1 = np.where(mask_bool, 0.0, inf)
        d_sq = f1.copy()
        max_r = 44
        for dy in range(1, max_r + 1):
            d2 = float(dy * dy)
            d_sq[dy:, :] = np.minimum(d_sq[dy:, :], f1[:-dy, :] + d2)
            d_sq[:-dy, :] = np.minimum(d_sq[:-dy, :], f1[dy:, :] + d2)
        g = d_sq.copy()
        for dx in range(1, max_r + 1):
            d2 = float(dx * dx)
            d_sq[:, dx:] = np.minimum(d_sq[:, dx:], g[:, :-dx] + d2)
            d_sq[:, :-dx] = np.minimum(d_sq[:, :-dx], g[:, dx:] + d2)
        return np.sqrt(d_sq)

    dist_4x = edt_sq_2d(bin_f)
    rad_4x = 7.2 * ss
    outer_a_4x = np.clip((rad_4x + 1.5 - dist_4x) / 3.0, 0.0, 1.0)
    outer_a_1x = np.array(
        Image.fromarray(np.rint(outer_a_4x * 255.0).astype(np.uint8), mode="L").resize((w, h), Image.Resampling.BOX),
        dtype=np.uint8,
    )
    fill_a_1x = np.array(canvas_fill_4x.resize((w, h), Image.Resampling.BOX), dtype=np.uint8)

    # Soft outer drop shadow with guaranteed zero-alpha 3px outer border
    shad_im = Image.fromarray(outer_a_1x, mode="L").filter(ImageFilter.GaussianBlur(radius=3.2))
    shad_a = np.clip(np.array(shad_im, dtype=np.float32) * 1.30, 0, 225).astype(np.uint8)
    shad_a[:3, :] = 0
    shad_a[-3:, :] = 0
    shad_a[:, :3] = 0
    shad_a[:, -3:] = 0
    out = make_straight_rgba(shad_a, (0, 0, 0))

    # White -> silver vertical gradient outline (y=22: 248 -> y=146: 172)
    yy = np.arange(h, dtype=np.float32)[:, None]
    grad_v = np.clip(np.rint(248.0 - (yy - 22.0) * (76.0 / 124.0)), 168.0, 250.0).astype(np.uint8)
    outline_rgba = np.zeros((h, w, 4), dtype=np.uint8)
    outline_rgba[:, :, 0] = grad_v
    outline_rgba[:, :, 1] = grad_v
    outline_rgba[:, :, 2] = grad_v
    outline_rgba[:, :, 3] = outer_a_1x
    out = composite_alpha_over(out, outline_rgba)

    # Crisp black interior fill
    out = composite_alpha_over(out, make_straight_rgba(fill_a_1x, (0, 0, 0)))
    return out


def build_spirit_drive_badge() -> np.ndarray:
    """Render dds[269] (340x80) 2-line stacked 'ДУХОВНОЕ' / 'НАСТУПЛЕНИЕ' in crimson red
    (213, 53, 58) with diagonal dark crack slices + soft black outer glow (safe border margins!)."""
    w, h = 340, 80
    s_top, _, ct_top, _ = render_4x_solid_and_outline_strip(
        "ДУХОВНОЕ", ANTON_FONT_PATH, target_cap_h=23, max_width_px=282
    )
    s_bot, _, ct_bot, _ = render_4x_solid_and_outline_strip(
        "НАСТУПЛЕНИЕ", ANTON_FONT_PATH, target_cap_h=23, max_width_px=298
    )
    a_top = place_strip_on_canvas(w, h, s_top, ct_top, target_cap_y0=9, align="center", min_margin_y=8, min_margin_x=14)
    a_bot = place_strip_on_canvas(w, h, s_bot, ct_bot, target_cap_y0=43, align="center", min_margin_y=8, min_margin_x=14)
    txt_a = np.maximum(a_top, a_bot)

    # Soft black outer glow with 6px zero-alpha border so LANCZOS 01MIDDLE (172x40) also stays 0 on borders
    glow_im = Image.fromarray(txt_a, mode="L").filter(ImageFilter.GaussianBlur(radius=2.0))
    glow_f = np.clip(np.array(glow_im, dtype=np.float32) * 1.40, 0.0, 230.0)
    wy = np.ones(h, dtype=np.float32)
    wy[:6] = 0.0
    wy[-6:] = 0.0
    wy[6:9] = np.array([0.40, 0.75, 0.94], dtype=np.float32)
    wy[-9:-6] = np.array([0.94, 0.75, 0.40], dtype=np.float32)
    wx = np.ones(w, dtype=np.float32)
    wx[:6] = 0.0
    wx[-6:] = 0.0
    glow_a = np.rint(glow_f * wy[:, None] * wx[None, :]).astype(np.uint8)
    out = make_straight_rgba(glow_a, (0, 0, 0))

    # Authentic thin diagonal crack slices across the crimson letters (revealing dark backing)
    yy, xx = np.mgrid[0:h, 0:w]
    c1 = np.clip((np.abs((yy - 20.0) + 0.16 * (xx - 110.0)) - 0.55) / 0.85, 0.0, 1.0)
    c2 = np.clip((np.abs((yy - 54.0) - 0.15 * (xx - 210.0)) - 0.55) / 0.85, 0.0, 1.0)
    cracked_a = np.clip(np.rint(txt_a.astype(np.float32) * c1 * c2), 0, 255).astype(np.uint8)
    return composite_alpha_over(out, make_straight_rgba(cracked_a, (214, 53, 59)))


def build_sublimation_badge() -> np.ndarray:
    """Render dds[310] (340x80) 1-line Anton 'СУБЛИМАЦИЯ' in crisp white over crimson outer glow."""
    w, h = 340, 80
    s_strip, _, cap_top, _ = render_4x_solid_and_outline_strip(
        "СУБЛИМАЦИЯ", ANTON_FONT_PATH, target_cap_h=44, condense_width_px=292
    )
    txt_a = place_strip_on_canvas(w, h, s_strip, cap_top, target_cap_y0=14, align="center", min_margin_y=9, min_margin_x=16)

    im_a = Image.fromarray(txt_a, mode="L")
    g1 = np.array(im_a.filter(ImageFilter.GaussianBlur(radius=1.8)), dtype=np.float32)
    g2 = np.array(im_a.filter(ImageFilter.GaussianBlur(radius=3.4)), dtype=np.float32)
    glow_f = np.clip(g1 * 0.95 + g2 * 0.85, 0.0, 245.0)
    wy = np.ones(h, dtype=np.float32)
    wy[:6] = 0.0
    wy[-6:] = 0.0
    wy[6:9] = np.array([0.40, 0.75, 0.94], dtype=np.float32)
    wy[-9:-6] = np.array([0.94, 0.75, 0.40], dtype=np.float32)
    wx = np.ones(w, dtype=np.float32)
    wx[:6] = 0.0
    wx[-6:] = 0.0
    glow_a = np.rint(glow_f * wy[:, None] * wx[None, :]).astype(np.uint8)

    out = make_straight_rgba(glow_a, (229, 24, 30))
    return composite_alpha_over(out, make_straight_rgba(txt_a, (255, 255, 255)))


def build_bigcounter_quartet(bc_spec: dict) -> Dict[str, np.ndarray]:
    """Render 00HIGH (2828x4528) 20-frame flipbooks for ОТВЕТНЫЙ УДАР! ([41],[42],[45],[46])."""
    W, H = 2828, 4528
    blue_rgb = tuple(int(c) for c in bc_spec["blue_rgb"])       # (34, 0, 243)
    mag_rgb = tuple(int(c) for c in bc_spec["magenta_rgb"])     # (248, 0, 134)
    split_y = int(bc_spec["split_y_rel"])                       # 113

    # Calibrate cap_h=112 at target_cap_y0=56 inside each 226.4 px band so full ink
    # (including 'Й' breve above cap_y0 and 'Д' descender legs below baseline) stays strictly
    # inside y_rel=[28..192], preserving >=62 px empty gap between adjacent frames (zero BC7 bleed on HI & MID!).
    w1_strip, _, ct1, _ = render_4x_solid_and_outline_strip(
        "ОТВЕТНЫЙ", ARIBLK_FONT_PATH, target_cap_h=112, condense_width_px=764
    )
    w2_strip, _, ct2, _ = render_4x_solid_and_outline_strip(
        "УДАР!", ARIBLK_FONT_PATH, target_cap_h=112, condense_width_px=422
    )

    def make_master_words(x_start: int) -> Tuple[np.ndarray, np.ndarray]:
        m1 = place_strip_on_canvas(W, 226, w1_strip, ct1, target_cap_y0=56, align="left", anchor_x=x_start, min_margin_y=24, min_margin_x=20)
        m2 = place_strip_on_canvas(W, 226, w2_strip, ct2, target_cap_y0=56, align="left", anchor_x=x_start + 764 + 52, min_margin_y=24, min_margin_x=20)
        return m1, m2

    l_m1, l_m2 = make_master_words(180)
    r_m1, r_m2 = make_master_words(1404)

    def shift_x(rows_2d: np.ndarray, dx: int) -> np.ndarray:
        out = np.zeros_like(rows_2d)
        if dx >= 0:
            if dx < W:
                out[:, dx:] = rows_2d[:, : W - dx]
        else:
            if -dx < W:
                out[:, : W + dx] = rows_2d[:, -dx:]
        return out

    # Smooth monotonic bottom-half glitch shear matching original Bandai keyframe curves!
    shear_curve_l = [522, 512, 494, 467, 435, 398, 365, 336, 300, 263, 224, 185, 148, 114, 82, 55, 0, -13, -2, 0]
    shear_curve_r = [-301, -301, -301, -301, -301, -301, -301, -301, -301, -172, -145, -120, -95, -72, -51, -33, -18, -6, 1, 0]

    def render_sheet(
        m1: np.ndarray,
        m2: np.ndarray,
        frames_spec: List[dict],
        is_rgb_mode: bool,
        is_left: bool,
    ) -> np.ndarray:
        if is_rgb_mode:
            canvas = np.zeros((H, W, 4), dtype=np.uint8)
            canvas[:, :, 3] = 255  # Opaque black everywhere!
        else:
            canvas = np.zeros((H, W, 4), dtype=np.uint8)

        sh_curve = shear_curve_l if is_left else shear_curve_r
        for f_idx, fs in enumerate(frames_spec):
            y0, y1 = int(fs["y0"]), int(fs["y1"])
            bh = y1 - y0
            dy = int(fs.get("dy_off", 0))
            dx1_t = int(fs["dx_w1_top"])
            dx1_b = int(fs["dx_w1_bot"])
            if f_idx <= 9 and dx1_b == 0 and dx1_t != 0:
                dx1_b = dx1_t + sh_curve[f_idx]

            w2_act = (f_idx >= 9)
            dx2_t = int(fs["dx_w2_top"]) if w2_act else 0
            dx2_b = int(fs["dx_w2_bot"]) if w2_act else 0
            if w2_act and dx2_b == 0 and dx2_t != 0 and f_idx < 16:
                dx2_b = dx2_t + sh_curve[f_idx]

            src1 = np.zeros((bh, W), dtype=np.uint8)
            src2 = np.zeros((bh, W), dtype=np.uint8)
            copy_h = min(bh - dy, 226)
            src1[dy : dy + copy_h] = m1[:copy_h]
            src2[dy : dy + copy_h] = m2[:copy_h]

            sp = min(split_y + dy, bh - 1)
            band1 = np.zeros((bh, W), dtype=np.uint8)
            band1[:sp] = shift_x(src1[:sp], dx1_t)
            band1[sp + 1 :] = shift_x(src1[sp + 1 :], dx1_b)
            band1[sp] = ((shift_x(src1[sp : sp + 1], dx1_t).astype(np.uint16) + shift_x(src1[sp : sp + 1], dx1_b).astype(np.uint16)) >> 1).astype(np.uint8)[0]

            if w2_act:
                band2 = np.zeros((bh, W), dtype=np.uint8)
                band2[:sp] = shift_x(src2[:sp], dx2_t)
                band2[sp + 1 :] = shift_x(src2[sp + 1 :], dx2_b)
                band2[sp] = ((shift_x(src2[sp : sp + 1], dx2_t).astype(np.uint16) + shift_x(src2[sp : sp + 1], dx2_b).astype(np.uint16)) >> 1).astype(np.uint8)[0]
            else:
                band2 = np.zeros((bh, W), dtype=np.uint8)

            if is_rgb_mode:
                a1 = band1.astype(np.float32) * (1.0 / 255.0)
                a2 = band2.astype(np.float32) * (1.0 / 255.0)
                for ch_i in range(3):
                    v = np.clip(np.rint(a1 * blue_rgb[ch_i] + a2 * mag_rgb[ch_i]), 0, 255).astype(np.uint8)
                    canvas[y0:y1, :, ch_i] = v
            else:
                a_comb = np.maximum(band1, band2)
                nz = a_comb > 0
                canvas[y0:y1, :, 0] = np.where(nz, 255, 0)
                canvas[y0:y1, :, 1] = np.where(nz, 255, 0)
                canvas[y0:y1, :, 2] = np.where(nz, 255, 0)
                canvas[y0:y1, :, 3] = a_comb

        return canvas

    shifts = bc_spec["shifts"]
    return {
        "act_bigcounter_l_white_hi": render_sheet(l_m1, l_m2, shifts["41_L_white"], is_rgb_mode=False, is_left=True),
        "act_bigcounter_l_rgb_hi": render_sheet(l_m1, l_m2, shifts["42_L_rgb"], is_rgb_mode=True, is_left=True),
        "act_bigcounter_r_white_hi": render_sheet(r_m1, r_m2, shifts["45_R_white"], is_rgb_mode=False, is_left=False),
        "act_bigcounter_r_rgb_hi": render_sheet(r_m1, r_m2, shifts["46_R_rgb"], is_rgb_mode=True, is_left=False),
    }


# ===========================================================================
# Windows gdi32 TrueType Vector Outline Extractor & tmd0 Triangulator
# ===========================================================================

GGO_METRICS = 0
GGO_NATIVE = 2
TT_PRIM_LINE = 1
TT_PRIM_QSPLINE = 2
FR_PRIVATE = 0x10


class FIXED(ctypes.Structure):
    _fields_ = [("fract", wintypes.WORD), ("value", ctypes.c_short)]


class MAT2(ctypes.Structure):
    _fields_ = [("eM11", FIXED), ("eM12", FIXED), ("eM21", FIXED), ("eM22", FIXED)]


class POINTL(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class GLYPHMETRICS(ctypes.Structure):
    _fields_ = [
        ("gmBlackBoxX", wintypes.UINT),
        ("gmBlackBoxY", wintypes.UINT),
        ("gmptGlyphOrigin", POINTL),
        ("gmCellIncX", ctypes.c_short),
        ("gmCellIncY", ctypes.c_short),
    ]


def _fixed_to_float(raw_bytes: bytes, off: int) -> float:
    fract, val = struct.unpack_from("<Hh", raw_bytes, off)
    return float(val) + float(fract) / 65536.0


class GdiTrueTypeExtractor:
    """Extracts crisp TrueType quadratic Bézier glyph contours directly via gdi32.GetGlyphOutlineW."""

    def __init__(self, ttf_path: Path, face_name: str = "Arial Black", em_height: int = 2048) -> None:
        self.ttf_path = ttf_path
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.added = self.gdi32.AddFontResourceExW(wintypes.LPCWSTR(str(ttf_path)), FR_PRIVATE, None)
        self.hdc = self.gdi32.CreateCompatibleDC(None)
        if not self.hdc:
            raise RuntimeError("CreateCompatibleDC failed")
        self.hfont = self.gdi32.CreateFontW(
            -em_height, 0, 0, 0, 900, 0, 0, 0, 1, 0, 0, 0, 0, wintypes.LPCWSTR(face_name)
        )
        if not self.hfont:
            raise RuntimeError(f"CreateFontW failed for {face_name}")
        self.old_obj = self.gdi32.SelectObject(self.hdc, self.hfont)
        self.mat = MAT2(FIXED(0, 1), FIXED(0, 0), FIXED(0, 0), FIXED(0, 1))

    def close(self) -> None:
        if getattr(self, "hdc", None):
            self.gdi32.SelectObject(self.hdc, self.old_obj)
            self.gdi32.DeleteObject(self.hfont)
            self.gdi32.DeleteDC(self.hdc)
            self.hdc = None
        if getattr(self, "added", 0) > 0:
            self.gdi32.RemoveFontResourceExW(wintypes.LPCWSTR(str(self.ttf_path)), FR_PRIVATE, None)
            self.added = 0

    def get_glyph_contours(self, ch: str, bezier_steps: int = 5) -> Tuple[List[List[Tuple[float, float]]], float]:
        """Return (closed_contours_xy, advance_x) in font design coordinates (X right, Y up)."""
        gm = GLYPHMETRICS()
        code = ord(ch)
        sz = self.gdi32.GetGlyphOutlineW(
            self.hdc, code, GGO_NATIVE, ctypes.byref(gm), 0, None, ctypes.byref(self.mat)
        )
        if sz == 0xFFFFFFFF:
            raise RuntimeError(f"GetGlyphOutlineW failed for {ch!r}")
        if sz == 0:
            return [], float(gm.gmCellIncX)

        buf = ctypes.create_string_buffer(sz)
        rc = self.gdi32.GetGlyphOutlineW(
            self.hdc, code, GGO_NATIVE, ctypes.byref(gm), sz, buf, ctypes.byref(self.mat)
        )
        if rc == 0xFFFFFFFF:
            raise RuntimeError(f"GetGlyphOutlineW buffer read failed for {ch!r}")

        raw = buf.raw
        pos = 0
        contours: List[List[Tuple[float, float]]] = []
        while pos + 16 <= sz:
            cb, dw_type = struct.unpack_from("<2I", raw, pos)
            if cb < 16 or pos + cb > sz:
                break
            sx = _fixed_to_float(raw, pos + 8)
            sy = _fixed_to_float(raw, pos + 12)
            pts: List[Tuple[float, float]] = [(sx, sy)]
            cpos = pos + 16
            cend = pos + cb
            while cpos + 4 <= cend:
                w_type, cpfx = struct.unpack_from("<2H", raw, cpos)
                cpos += 4
                cpts: List[Tuple[float, float]] = []
                for _ in range(cpfx):
                    px = _fixed_to_float(raw, cpos)
                    py = _fixed_to_float(raw, cpos + 4)
                    cpts.append((px, py))
                    cpos += 8
                if w_type == TT_PRIM_LINE:
                    pts.extend(cpts)
                elif w_type == TT_PRIM_QSPLINE and cpfx >= 2:
                    p0 = pts[-1]
                    for i in range(cpfx - 1):
                        ctrl = cpts[i]
                        if i < cpfx - 2:
                            p2 = (0.5 * (cpts[i][0] + cpts[i + 1][0]), 0.5 * (cpts[i][1] + cpts[i + 1][1]))
                        else:
                            p2 = cpts[i + 1]
                        # Check chord deviation; use fewer segments on nearly straight curves
                        mx = 0.25 * p0[0] + 0.5 * ctrl[0] + 0.25 * p2[0]
                        my = 0.25 * p0[1] + 0.5 * ctrl[1] + 0.25 * p2[1]
                        lx = 0.5 * (p0[0] + p2[0])
                        ly = 0.5 * (p0[1] + p2[1])
                        dev = math.hypot(mx - lx, my - ly)
                        steps = 1 if dev < 0.35 else (3 if dev < 3.0 else bezier_steps)
                        for s_i in range(1, steps + 1):
                            t = s_i / float(steps)
                            omt = 1.0 - t
                            qx = omt * omt * p0[0] + 2.0 * omt * t * ctrl[0] + t * t * p2[0]
                            qy = omt * omt * p0[1] + 2.0 * omt * t * ctrl[1] + t * t * p2[1]
                            pts.append((qx, qy))
                        p0 = p2
            # Clean near-duplicate & strictly collinear vertices
            cleaned = _clean_contour_ring(pts)
            if len(cleaned) >= 3:
                contours.append(cleaned)
            pos += cb

        return contours, float(gm.gmCellIncX)


def _signed_area_2x(poly: Sequence[Tuple[float, float]]) -> float:
    n = len(poly)
    s = 0.0
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        s += x0 * y1 - x1 * y0
    return s


def _clean_contour_ring(pts: Sequence[Tuple[float, float]], eps_dist: float = 0.25) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for p in pts:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > eps_dist:
            out.append(p)
    while len(out) >= 2 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= eps_dist:
        out.pop()
    # Prune nearly collinear vertices so ear-clipping never sees degenerate flat angles
    if len(out) >= 4:
        pruned: List[Tuple[float, float]] = []
        n = len(out)
        for i in range(n):
            p_prev = out[(i - 1) % n]
            p_cur = out[i]
            p_next = out[(i + 1) % n]
            vx1, vy1 = p_cur[0] - p_prev[0], p_cur[1] - p_prev[1]
            vx2, vy2 = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
            l1 = math.hypot(vx1, vy1)
            l2 = math.hypot(vx2, vy2)
            if l1 > 1e-6 and l2 > 1e-6:
                sin_th = abs(vx1 * vy2 - vy1 * vx2) / (l1 * l2)
                if sin_th < 1e-4 and (vx1 * vx2 + vy1 * vy2) > 0:
                    continue
            pruned.append(p_cur)
        out = pruned
    return out


def _point_in_poly(pt: Tuple[float, float], poly: Sequence[Tuple[float, float]]) -> bool:
    px, py = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        if (y0 > py) != (y1 > py):
            x_int = x0 + (py - y0) * (x1 - x0) / (y1 - y0)
            if px < x_int:
                inside = not inside
    return inside


def _point_strictly_in_ccw_tri(
    p: Tuple[float, float],
    a: Tuple[float, float],
    b: Tuple[float, float],
    c: Tuple[float, float],
) -> bool:
    # Exclude vertices coincident with triangle corners (vital for hole-bridge duplicate vertices!)
    for q in (a, b, c):
        if abs(p[0] - q[0]) < 1e-5 and abs(p[1] - q[1]) < 1e-5:
            return False
    c1 = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    c2 = (c[0] - b[0]) * (p[1] - b[1]) - (c[1] - b[1]) * (p[0] - b[0])
    c3 = (a[0] - c[0]) * (p[1] - c[1]) - (a[1] - c[1]) * (p[0] - c[0])
    return c1 >= -1e-6 and c2 >= -1e-6 and c3 >= -1e-6


def _bridge_hole_into_outer(
    outer_ccw: List[Tuple[float, float]],
    hole_cw: List[Tuple[float, float]],
) -> List[Tuple[float, float]]:
    """Bridge a CW hole into a CCW outer polygon via Eberly rightmost-vertex visibility ray."""
    m_idx = max(range(len(hole_cw)), key=lambda i: (hole_cw[i][0], hole_cw[i][1]))
    mx, my = hole_cw[m_idx]

    n_out = len(outer_ccw)
    best_ix = float("inf")
    best_edge_v: Optional[int] = None
    exact_vertex_hit: Optional[int] = None

    for i in range(n_out):
        x0, y0 = outer_ccw[i]
        x1, y1 = outer_ccw[(i + 1) % n_out]
        if abs(y0 - my) < 1e-6 and abs(y1 - my) < 1e-6:
            continue
        if (y0 > my) != (y1 > my) or abs(y0 - my) < 1e-6 or abs(y1 - my) < 1e-6:
            ymin, ymax = min(y0, y1), max(y0, y1)
            if not (ymin - 1e-6 <= my <= ymax + 1e-6):
                continue
            # Only count upward/downward crossings where edge goes strictly above my on one side
            if max(y0, y1) <= my + 1e-6:
                continue
            t = (my - y0) / (y1 - y0)
            ix = x0 + t * (x1 - x0)
            if ix > mx + 1e-6 and ix < best_ix:
                best_ix = ix
                if abs(t) < 1e-6:
                    exact_vertex_hit = i
                    best_edge_v = i
                elif abs(t - 1.0) < 1e-6:
                    exact_vertex_hit = (i + 1) % n_out
                    best_edge_v = exact_vertex_hit
                else:
                    exact_vertex_hit = None
                    best_edge_v = i if x0 >= x1 else (i + 1) % n_out

    if best_edge_v is None:
        raise RuntimeError("Failed to find rightward ray intersection for hole bridge")

    if exact_vertex_hit is not None:
        p_idx = exact_vertex_hit
    else:
        px, py = outer_ccw[best_edge_v]
        ipt = (best_ix, my)
        mpt = (mx, my)
        # Triangle (M, I, P) ordered CCW
        tri = (mpt, ipt, (px, py)) if py >= my else (mpt, (px, py), ipt)
        best_tan = float("inf")
        best_dist = float("inf")
        p_idx = best_edge_v
        for j in range(n_out):
            vx, vy = outer_ccw[j]
            if vx < mx:
                continue
            # Check if reflex vertex of outer_ccw lies inside search triangle
            prev_p = outer_ccw[(j - 1) % n_out]
            next_p = outer_ccw[(j + 1) % n_out]
            cross = (vx - prev_p[0]) * (next_p[1] - vy) - (vy - prev_p[1]) * (next_p[0] - vx)
            if cross <= 1e-5 and _point_strictly_in_ccw_tri((vx, vy), tri[0], tri[1], tri[2]):
                dx = vx - mx
                dy = abs(vy - my)
                tan_val = dy / max(dx, 1e-7)
                dist = math.hypot(dx, dy)
                if tan_val < best_tan - 1e-7 or (abs(tan_val - best_tan) <= 1e-7 and dist < best_dist):
                    best_tan = tan_val
                    best_dist = dist
                    p_idx = j

    hole_rot = hole_cw[m_idx:] + hole_cw[:m_idx]
    merged = (
        outer_ccw[: p_idx + 1]
        + hole_rot
        + [hole_rot[0], outer_ccw[p_idx]]
        + outer_ccw[p_idx + 1 :]
    )
    return merged


def _ear_clip_ccw(poly_ccw: List[Tuple[float, float]]) -> Tuple[List[Tuple[float, float]], List[Tuple[int, int, int]]]:
    """Triangulate a simple/keyholed CCW polygon into guaranteed CCW triangles."""
    # Deduplicate identical XY into canonical vertex table while keeping distinct ring indices
    vert_map: Dict[Tuple[float, float], int] = {}
    unique_verts: List[Tuple[float, float]] = []
    ring_vids: List[int] = []
    for x, y in poly_ccw:
        key = (round(x, 4), round(y, 4))
        if key not in vert_map:
            vert_map[key] = len(unique_verts)
            unique_verts.append((x, y))
        ring_vids.append(vert_map[key])

    active = list(range(len(poly_ccw)))
    tris: List[Tuple[int, int, int]] = []
    guard = 0
    max_guard = len(active) * len(active) + 64

    while len(active) > 3 and guard < max_guard:
        guard += 1
        m = len(active)
        best_ear_pos = -1
        best_score = -1.0

        for pos_i in range(m):
            ia = active[(pos_i - 1) % m]
            ib = active[pos_i]
            ic = active[(pos_i + 1) % m]
            a, b, c = poly_ccw[ia], poly_ccw[ib], poly_ccw[ic]
            cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if cross <= 1e-5:
                continue
            # Check no other active vertex lies strictly inside (a, b, c)
            blocked = False
            for pos_j in range(m):
                if pos_j in ((pos_i - 1) % m, pos_i, (pos_i + 1) % m):
                    continue
                if _point_strictly_in_ccw_tri(poly_ccw[active[pos_j]], a, b, c):
                    blocked = True
                    break
            if blocked:
                continue
            # Prefer well-shaped ears (high area / perimeter^2)
            l_ab = math.hypot(b[0] - a[0], b[1] - a[1])
            l_bc = math.hypot(c[0] - b[0], c[1] - b[1])
            l_ca = math.hypot(a[0] - c[0], a[1] - c[1])
            perim = l_ab + l_bc + l_ca
            quality = cross / max(perim * perim, 1e-6)
            if quality > best_score:
                best_score = quality
                best_ear_pos = pos_i

        if best_ear_pos < 0:
            # Fallback relaxation: strip zero-area collinear bridge kink if present
            removed_col = False
            for pos_i in range(m):
                ia = active[(pos_i - 1) % m]
                ib = active[pos_i]
                ic = active[(pos_i + 1) % m]
                a, b, c = poly_ccw[ia], poly_ccw[ib], poly_ccw[ic]
                cross = abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]))
                if cross <= 1e-4:
                    active.pop(pos_i)
                    removed_col = True
                    break
            if not removed_col:
                raise RuntimeError(f"Ear-clipping stalled with {len(active)} vertices remaining")
            continue

        ia = active[(best_ear_pos - 1) % m]
        ib = active[best_ear_pos]
        ic = active[(best_ear_pos + 1) % m]
        va, vb, vc = ring_vids[ia], ring_vids[ib], ring_vids[ic]
        if va != vb and vb != vc and vc != va:
            pa, pb, pc = unique_verts[va], unique_verts[vb], unique_verts[vc]
            cr = (pb[0] - pa[0]) * (pc[1] - pa[1]) - (pb[1] - pa[1]) * (pc[0] - pa[0])
            if cr > 1e-5:
                tris.append((va, vb, vc))
        active.pop(best_ear_pos)

    if len(active) == 3:
        va, vb, vc = ring_vids[active[0]], ring_vids[active[1]], ring_vids[active[2]]
        if va != vb and vb != vc and vc != va:
            pa, pb, pc = unique_verts[va], unique_verts[vb], unique_verts[vc]
            cr = (pb[0] - pa[0]) * (pc[1] - pa[1]) - (pb[1] - pa[1]) * (pc[0] - pa[0])
            if cr > 1e-5:
                tris.append((va, vb, vc))

    return unique_verts, tris


def triangulate_glyph_contours(raw_contours: List[List[Tuple[float, float]]]) -> Tuple[List[Tuple[float, float]], List[Tuple[int, int, int]]]:
    """Classify outer vs hole contours geometrically, bridge holes right-to-left, and ear-clip."""
    if not raw_contours:
        return [], []

    n = len(raw_contours)
    depths = [0] * n
    parents: List[Optional[int]] = [None] * n
    areas_abs = [abs(_signed_area_2x(c)) * 0.5 for c in raw_contours]

    for i in range(n):
        sample_pt = raw_contours[i][0]
        containing: List[int] = []
        for j in range(n):
            if i != j and areas_abs[j] > areas_abs[i] and _point_in_poly(sample_pt, raw_contours[j]):
                containing.append(j)
        depths[i] = len(containing)
        if depths[i] % 2 == 1 and containing:
            # Immediate enclosing outer contour has smallest area among containing even-depth contours
            even_cont = [j for j in containing if len([k for k in containing if k != j and areas_abs[k] > areas_abs[j]]) % 2 == 0]
            parents[i] = min(containing, key=lambda j: areas_abs[j])

    outers: Dict[int, List[Tuple[float, float]]] = {}
    holes_by_outer: Dict[int, List[List[Tuple[float, float]]]] = {}

    for i, c in enumerate(raw_contours):
        sa = _signed_area_2x(c)
        if depths[i] % 2 == 0:
            outers[i] = list(c) if sa > 0 else list(reversed(c))
            holes_by_outer[i] = []

    for i, c in enumerate(raw_contours):
        if depths[i] % 2 == 1:
            sa = _signed_area_2x(c)
            hole_cw = list(c) if sa < 0 else list(reversed(c))
            p = parents[i]
            if p is None or p not in holes_by_outer:
                raise RuntimeError("Orphan hole contour encountered")
            holes_by_outer[p].append(hole_cw)

    all_verts: List[Tuple[float, float]] = []
    all_tris: List[Tuple[int, int, int]] = []
    expected_area = 0.0

    for out_idx, outer_ccw in outers.items():
        expected_area += abs(_signed_area_2x(outer_ccw)) * 0.5
        holes = holes_by_outer[out_idx]
        for h_cw in holes:
            expected_area -= abs(_signed_area_2x(h_cw)) * 0.5
        # Sort holes by rightmost vertex X descending (mandatory for multi-hole letters like 'В'!)
        holes.sort(key=lambda h_poly: max(pt[0] for pt in h_poly), reverse=True)
        merged = outer_ccw
        for h_cw in holes:
            merged = _bridge_hole_into_outer(merged, h_cw)
        vs, ts = _ear_clip_ccw(merged)
        v_base = len(all_verts)
        all_verts.extend(vs)
        for a, b, c in ts:
            all_tris.append((v_base + a, v_base + b, v_base + c))

    # Strict area-conservation & 100% CCW verification!
    tri_area = 0.0
    for a, b, c in all_tris:
        pa, pb, pc = all_verts[a], all_verts[b], all_verts[c]
        cr = (pb[0] - pa[0]) * (pc[1] - pa[1]) - (pb[1] - pa[1]) * (pc[0] - pa[0])
        if cr <= 0.0:
            raise AssertionError(f"Non-CCW triangle generated (cross={cr})")
        tri_area += 0.5 * cr

    rel_err = abs(tri_area - expected_area) / max(expected_area, 1.0)
    if rel_err > 1.5e-3:
        raise AssertionError(
            f"Glyph triangulation area mismatch: got={tri_area:.2f} vs expected={expected_area:.2f} (rel={rel_err:.5f})"
        )
    return all_verts, all_tris


def build_stroke_ribbon_mesh(
    raw_contours: List[List[Tuple[float, float]]],
    outset_w: float,
    inset_w: float,
) -> Tuple[List[Tuple[float, float]], List[Tuple[int, int, int]]]:
    """Generate clean 100% CCW outline ribbon mesh around every contour loop (for beat_up00 m[1])."""
    verts: List[Tuple[float, float]] = []
    tris: List[Tuple[int, int, int]] = []

    for c in raw_contours:
        sa = _signed_area_2x(c)
        # Orient loop CCW so right-hand normal (+dy, -dx) points to the EXTERIOR of a solid loop
        # and for a CW hole loop, orient CW so (+dy, -dx) points INTO the hole (exterior of glyph)!
        n_pts = len(c)
        if n_pts < 3:
            continue
        # Classify whether this contour is outer or hole by checking parity inside raw_contours
        depth = sum(1 for other in raw_contours if other is not c and abs(_signed_area_2x(other)) > abs(sa) and _point_in_poly(c[0], other))
        loop = (list(c) if sa > 0 else list(reversed(c))) if (depth % 2 == 0) else (list(c) if sa < 0 else list(reversed(c)))

        # Compute edge normals pointing toward glyph exterior (outset side)
        # For CCW outer loop: edge e = P_{i+1} - P_i -> exterior normal is (+ey, -ex) / |e|
        # For CW hole loop: edge e = P_{i+1} - P_i -> exterior (into hole center) is (+ey, -ex) / |e|!
        edge_norms: List[Tuple[float, float]] = []
        for i in range(n_pts):
            x0, y0 = loop[i]
            x1, y1 = loop[(i + 1) % n_pts]
            ex, ey = x1 - x0, y1 - y0
            ln = max(math.hypot(ex, ey), 1e-6)
            edge_norms.append((ey / ln, -ex / ln))

        v_base = len(verts)
        is_ccw_loop = (depth % 2 == 0)
        for i in range(n_pts):
            n_prev = edge_norms[(i - 1) % n_pts]
            n_cur = edge_norms[i]
            bx = n_prev[0] + n_cur[0]
            by = n_prev[1] + n_cur[1]
            bl = math.hypot(bx, by)
            if bl < 1e-5:
                mx, my = n_cur[0], n_cur[1]
            else:
                bx /= bl
                by /= bl
                dot = max(0.42, bx * n_cur[0] + by * n_cur[1])  # Miter limit <= ~2.38x
                scale = 1.0 / dot
                mx, my = bx * scale, by * scale

            px, py = loop[i]
            p_out = (px + outset_w * mx, py + outset_w * my)
            p_in = (px - inset_w * mx, py - inset_w * my)
            verts.append(p_out)
            verts.append(p_in)

        for i in range(n_pts):
            j = (i + 1) % n_pts
            o0, i0 = v_base + 2 * i, v_base + 2 * i + 1
            o1, i1 = v_base + 2 * j, v_base + 2 * j + 1
            for tri in ((o0, o1, i1), (o0, i1, i0)) if is_ccw_loop else ((o0, i1, o1), (o0, i0, i1)):
                pa, pb, pc = verts[tri[0]], verts[tri[1]], verts[tri[2]]
                cr = (pb[0] - pa[0]) * (pc[1] - pa[1]) - (pb[1] - pa[1]) * (pc[0] - pa[0])
                if cr > 1e-5:
                    tris.append(tri)
                elif cr < -1e-5:
                    tris.append((tri[0], tri[2], tri[1]))

    return verts, tris


def layout_and_triangulate_text_line(
    extractor: GdiTrueTypeExtractor,
    text: str,
    target_cap_y0: float,
    target_cap_y1: float,
    align: str,
    anchor_x: float,
    max_span_x: Optional[float] = None,
    build_stroke: bool = False,
    stroke_outset_world: float = 5.0,
    stroke_inset_world: float = 2.0,
) -> Tuple[
    List[Tuple[float, float]],
    List[Tuple[int, int, int]],
    Optional[List[Tuple[float, float]]],
    Optional[List[Tuple[int, int, int]]],
]:
    """Layout Russian text in world XY coordinates calibrated to flat cap rails ('П')."""
    ref_contours, _ = extractor.get_glyph_contours("П", bezier_steps=2)
    ref_ys = [pt[1] for c in ref_contours for pt in c]
    raw_cap_y0, raw_cap_y1 = min(ref_ys), max(ref_ys)
    raw_cap_h = raw_cap_y1 - raw_cap_y0
    v_scale = (target_cap_y1 - target_cap_y0) / raw_cap_h

    cur_x = 0.0
    placed_contours: List[List[Tuple[float, float]]] = []
    glyph_tri_chunks: List[Tuple[List[Tuple[float, float]], List[Tuple[int, int, int]]]] = []

    for ch in text:
        c_list, adv_x = extractor.get_glyph_contours(ch, bezier_steps=5)
        if c_list:
            shifted = [[(px + cur_x, py) for (px, py) in ring] for ring in c_list]
            vs, ts = triangulate_glyph_contours(shifted)
            glyph_tri_chunks.append((vs, ts))
            placed_contours.extend(shifted)
        cur_x += adv_x

    all_xs = [pt[0] for vs, _ in glyph_tri_chunks for pt in vs]
    raw_xmin, raw_xmax = min(all_xs), max(all_xs)
    raw_w = raw_xmax - raw_xmin
    nat_world_w = raw_w * v_scale
    h_scale = v_scale
    if max_span_x is not None and nat_world_w > max_span_x:
        h_scale = max_span_x / raw_w

    final_w = raw_w * h_scale
    if align == "center":
        world_x0 = anchor_x - 0.5 * final_w
    elif align == "left":
        world_x0 = anchor_x
    else:
        raise ValueError(f"Unsupported align={align}")

    def tx_pt(px: float, py: float) -> Tuple[float, float]:
        wx = world_x0 + (px - raw_xmin) * h_scale
        wy = target_cap_y0 + (py - raw_cap_y0) * v_scale
        return (wx, wy)

    fill_verts: List[Tuple[float, float]] = []
    fill_tris: List[Tuple[int, int, int]] = []
    for vs, ts in glyph_tri_chunks:
        vb = len(fill_verts)
        fill_verts.extend(tx_pt(px, py) for (px, py) in vs)
        for a, b, c in ts:
            fill_tris.append((vb + a, vb + b, vb + c))

    stroke_verts, stroke_tris = None, None
    if build_stroke:
        world_contours = [[tx_pt(px, py) for (px, py) in ring] for ring in placed_contours]
        stroke_verts, stroke_tris = build_stroke_ribbon_mesh(
            world_contours, outset_w=stroke_outset_world, inset_w=stroke_inset_world
        )

    return fill_verts, fill_tris, stroke_verts, stroke_tris


@dataclass
class TmdPatchStats:
    sub_name: str
    out_file: str
    raw_bytes: int
    zlib_bytes: int
    src_fnv1a64: str
    src_crc32: str
    mesh_stats: List[dict]


def patch_tmd0_in_place(
    orig_tmd: bytes,
    sub_name: str,
    submesh_new_geom: Dict[int, Tuple[List[Tuple[float, float]], List[Tuple[int, int, int]]]],
) -> Tuple[bytes, List[dict]]:
    """Patch specified submeshes in a Tamsoft tmd0 buffer with zero byte-size change."""
    if orig_tmd[:4] != b"tmd0":
        raise ValueError(f"{sub_name}: invalid tmd0 magic")

    buf = bytearray(orig_tmd)
    p_off, ib_off = struct.unpack_from("<2I", buf, 0x48)
    vb_off, vb_end = struct.unpack_from("<2I", buf, 0x5C)
    n_mesh = struct.unpack_from("<I", buf, 0x68)[0]
    total_verts = (vb_end - vb_off) // 32

    vdtype = np.dtype([
        ("pos", "<f4", (3,)),
        ("bone", "u1", (8,)),
        ("norm", "u1", (4,)),
        ("rgba", "u1", (4,)),
        ("uv", "<u2", (2,)),
    ])
    v_orig = np.frombuffer(orig_tmd, dtype=vdtype, count=total_verts, offset=vb_off)

    # Snapshot untouched submeshes (e.g. m[2], m[3] glitch quads) to prove byte-identity afterwards
    untouched_snapshots: Dict[int, Tuple[bytes, bytes, bytes]] = {}
    for mi in range(n_mesh):
        if mi not in submesh_new_geom:
            tc, ts = struct.unpack_from("<2I", orig_tmd, p_off + mi * 8)
            ib_slice = orig_tmd[ib_off + ts * 6 : ib_off + (ts + tc) * 6]
            tris = np.frombuffer(ib_slice, dtype="<u2").reshape(tc, 3)
            vmin, vmax = int(tris.min()), int(tris.max())
            vb_slice = orig_tmd[vb_off + vmin * 32 : vb_off + (vmax + 1) * 32]
            mb_slice = orig_tmd[0xD0 + mi * 0x2C : 0xD0 + (mi + 1) * 0x2C]
            untouched_snapshots[mi] = (ib_slice, vb_slice, mb_slice)

    mesh_stats: List[dict] = []
    all_bboxes: List[Tuple[float, float, float, float, float, float]] = []

    for mi in range(n_mesh):
        tc, ts = struct.unpack_from("<2I", buf, p_off + mi * 8)
        orig_mbbox = struct.unpack_from("<6f", buf, 0xD0 + mi * 0x2C)
        if mi not in submesh_new_geom:
            all_bboxes.append(orig_mbbox)
            continue

        orig_tris = np.frombuffer(orig_tmd, dtype="<u2", count=tc * 3, offset=ib_off + ts * 6).reshape(tc, 3)
        v_min, v_max = int(orig_tris.min()), int(orig_tris.max())
        v_cap = v_max - v_min + 1

        new_verts_xy, new_tris_local = submesh_new_geom[mi]
        nv = len(new_verts_xy)
        nt = len(new_tris_local)
        if nv == 0 or nt == 0:
            raise ValueError(f"{sub_name} m[{mi}]: empty geometry")
        if nv > v_cap:
            raise ValueError(f"{sub_name} m[{mi}]: vertex count {nv} exceeds cap {v_cap}")
        if nt > tc:
            raise ValueError(f"{sub_name} m[{mi}]: triangle count {nt} exceeds cap {tc}")

        # Pick template opaque interior vertex from original submesh
        v_sub = v_orig[v_min : v_max + 1]
        opaque_idx = np.where(v_sub["rgba"][:, 3] == 255)[0]
        tmpl = v_sub[int(opaque_idx[len(opaque_idx) // 2])]
        z_val = float(v_sub["pos"][opaque_idx, 2].max())
        bone_bytes = bytes(tmpl["bone"])
        norm_bytes = b"\x7f\x7f\xff\xff"
        rgba_bytes = b"\xff\xff\xff\xff"
        uv_u, uv_v = int(tmpl["uv"][0]), int(tmpl["uv"][1])

        # Pack vertices [v_min .. v_max] (unused tail duplicated at new_verts_xy[0] inside bbox)
        xs = [p[0] for p in new_verts_xy]
        ys = [p[1] for p in new_verts_xy]
        pad_xy = new_verts_xy[0]
        for local_i in range(v_cap):
            vx, vy = new_verts_xy[local_i] if local_i < nv else pad_xy
            v_ptr = vb_off + (v_min + local_i) * 32
            struct.pack_into("<3f", buf, v_ptr, float(vx), float(vy), z_val)
            buf[v_ptr + 12 : v_ptr + 20] = bone_bytes
            buf[v_ptr + 20 : v_ptr + 24] = norm_bytes
            buf[v_ptr + 24 : v_ptr + 28] = rgba_bytes
            struct.pack_into("<2H", buf, v_ptr + 28, uv_u, uv_v)

        # Pack CCW triangles [0 .. nt) and degenerate (v_min, v_min, v_min) in [nt .. tc)
        for ti in range(tc):
            t_ptr = ib_off + (ts + ti) * 6
            if ti < nt:
                la, lb, lc = new_tris_local[ti]
                ga, gb, gc = v_min + la, v_min + lb, v_min + lc
                if not (v_min <= ga <= v_max and v_min <= gb <= v_max and v_min <= gc <= v_max):
                    raise AssertionError(f"{sub_name} m[{mi}]: out-of-range vertex index")
                pa, pb, pc = new_verts_xy[la], new_verts_xy[lb], new_verts_xy[lc]
                cr = (pb[0] - pa[0]) * (pc[1] - pa[1]) - (pb[1] - pa[1]) * (pc[0] - pa[0])
                if cr <= 0.0:
                    raise AssertionError(f"{sub_name} m[{mi}]: non-CCW triangle at {ti}")
                struct.pack_into("<3H", buf, t_ptr, ga, gb, gc)
            else:
                struct.pack_into("<3H", buf, t_ptr, v_min, v_min, v_min)

        new_mbbox = (
            float(min(xs)),
            float(min(ys)),
            float(orig_mbbox[2]),
            float(max(xs)),
            float(max(ys)),
            float(orig_mbbox[5]),
        )
        struct.pack_into("<6f", buf, 0xD0 + mi * 0x2C, *new_mbbox)
        all_bboxes.append(new_mbbox)
        mesh_stats.append({
            "mi": mi,
            "verts_used": nv,
            "verts_cap": v_cap,
            "tris_used": nt,
            "tris_cap": tc,
            "z": z_val,
            "bbox_xy": [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)],
        })

    # Update overall model bbox at 0x10..0x28 preserving original Z bounds
    orig_overall = struct.unpack_from("<6f", orig_tmd, 0x10)
    new_overall = (
        min(b[0] for b in all_bboxes),
        min(b[1] for b in all_bboxes),
        orig_overall[2],
        max(b[3] for b in all_bboxes),
        max(b[4] for b in all_bboxes),
        orig_overall[5],
    )
    struct.pack_into("<6f", buf, 0x10, *new_overall)

    out_bytes = bytes(buf)
    if len(out_bytes) != len(orig_tmd):
        raise AssertionError(f"{sub_name}: patched size {len(out_bytes)} != {len(orig_tmd)}")

    # Verify untouched glitch quads (m[2], m[3]) are 100% byte-identical
    for mi, (exp_ib, exp_vb, exp_mb) in untouched_snapshots.items():
        tc, ts = struct.unpack_from("<2I", out_bytes, p_off + mi * 8)
        got_ib = out_bytes[ib_off + ts * 6 : ib_off + (ts + tc) * 6]
        tris = np.frombuffer(got_ib, dtype="<u2").reshape(tc, 3)
        vmin, vmax = int(tris.min()), int(tris.max())
        got_vb = out_bytes[vb_off + vmin * 32 : vb_off + (vmax + 1) * 32]
        got_mb = out_bytes[0xD0 + mi * 0x2C : 0xD0 + (mi + 1) * 0x2C]
        if got_ib != exp_ib or got_vb != exp_vb or got_mb != exp_mb:
            raise AssertionError(f"{sub_name}: untouched submesh m[{mi}] was modified!")

    return out_bytes, mesh_stats


# ===========================================================================
# QA Preview Sheets (Textures + TMD0 Meshes)
# ===========================================================================

def composite_on_checkerboard(rgba: np.ndarray, tile: int = 12) -> Image.Image:
    h, w, _ = rgba.shape
    yy = (np.arange(h)[:, None] // tile) & 1
    xx = (np.arange(w)[None, :] // tile) & 1
    chk = np.where((yy ^ xx) == 0, 26, 42).astype(np.float32)
    bg = np.stack([chk, chk, chk + 4.0], axis=-1)
    fg = rgba[:, :, :3].astype(np.float32)
    a = rgba[:, :, 3:4].astype(np.float32) / 255.0
    comp = np.clip(fg * a + bg * (1.0 - a), 0, 255).astype(np.uint8)
    return Image.fromarray(comp, mode="RGB")


def render_textures_preview_sheet(decoded_hi: Dict[str, np.ndarray], decoded_mid: Dict[str, np.ndarray], out_path: Path) -> None:
    sheet_w, sheet_h = 2400, 2680
    sheet = Image.new("RGB", (sheet_w, sheet_h), (16, 18, 24))
    draw = ImageDraw.Draw(sheet)
    try:
        title_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 24)
        sub_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 17)
        lbl_font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 14)
    except OSError:
        title_font = sub_font = lbl_font = ImageFont.load_default()

    draw.text(
        (24, 16),
        "BLEACH Rebirth of Souls — Localized Battle HUD & Results BC7 Textures (Decoded Round-Trip from .dds.z)",
        fill=(242, 246, 255),
        font=title_font,
    )

    def paste_card(im_rgba: np.ndarray, x: int, y: int, max_w: int, max_h: int, label: str, opaque_bg: bool = False) -> int:
        comp = Image.fromarray(im_rgba[:, :, :3], mode="RGB") if opaque_bg else composite_on_checkerboard(im_rgba, tile=max(6, im_rgba.shape[0] // 14))
        sc = min(max_w / float(comp.width), max_h / float(comp.height))
        if comp.width <= max_w and comp.height <= max_h and comp.width < 600:
            sc = min(1.5, max_w / float(comp.width), max_h / float(comp.height))
        tw = max(1, int(round(comp.width * sc)))
        th = max(1, int(round(comp.height * sc)))
        thumb = comp.resize((tw, th), Image.Resampling.LANCZOS)
        draw.text((x, y), f"{label} ({im_rgba.shape[1]}x{im_rgba.shape[0]})", fill=(145, 215, 255), font=lbl_font)
        sheet.paste(thumb, (x, y + 18))
        draw.rectangle([x - 1, y + 17, x + tw, y + 18 + th], outline=(68, 78, 96), width=1)
        return y + 26 + th

    # Section 1: Results + Large Callouts
    y_cur = 58
    draw.text((24, y_cur), "1. Results & Large Battle Callouts (00HIGH):", fill=(255, 225, 130), font=sub_font)
    y_cur += 26
    row1 = [
        ("res_victor_hi", "VICTOR -> ПОБЕДИТЕЛЬ"),
        ("res_vanquished_hi", "VANQUISHED -> ПОВЕРЖЕН"),
    ]
    x_c = 24
    y_next = y_cur
    for tid, lbl in row1:
        y_next = max(y_next, paste_card(decoded_hi[tid], x_c, y_cur, 1140, 140, lbl))
        x_c += 1175
    y_cur = y_next + 12

    row2 = [
        ("act_now_or_hi", "dds[5] СЕЙЧАС ИЛИ"),
        ("act_never_hi", "dds[4] НИКОГДА"),
        ("act_time_up_solid_hi", "dds[24] ВРЕМЯ ВЫШЛО (solid)"),
        ("act_time_up_outline_hi", "dds[25] ВРЕМЯ ВЫШЛО (outline)"),
    ]
    x_c = 24
    y_next = y_cur
    for tid, lbl in row2:
        y_next = max(y_next, paste_card(decoded_hi[tid], x_c, y_cur, 565, 115, lbl))
        x_c += 590
    y_cur = y_next + 12

    row3 = [
        ("act_soul_dest_top_hi", "dds[14] РАЗРУШЕНИЕ (outline)"),
        ("act_soul_dest_bot_hi", "dds[13] ДУШИ! (outline)"),
        ("act_soul_dest_small_hi", "dds[17] РАЗРУШЕНИЕ ДУШИ"),
    ]
    x_c = 24
    y_next = y_cur
    for tid, lbl in row3:
        y_next = max(y_next, paste_card(decoded_hi[tid], x_c, y_cur, 760, 105, lbl))
        x_c += 785
    y_cur = y_next + 18

    # Section 2: HUD Badges (00HIGH at native/1.3x + 01MIDDLE at 2x to prove 172x40 readability!)
    draw.text((24, y_cur), "2. Battle HUD Badges — 00HIGH & 01MIDDLE Readability Check:", fill=(255, 225, 130), font=sub_font)
    y_cur += 26
    badges_hi = [
        ("act_rev_l_full_hi", "rev_L_full [219]"),
        ("act_rev_r_full_hi", "rev_R_full [223]"),
        ("act_rev_l_dim_hi", "rev_L_dim [220]"),
        ("act_rev_r_dim_hi", "rev_R_dim [224]"),
        ("act_hits_hi", "hits [123]"),
        ("act_evolution_hi", "evolution [80]"),
    ]
    x_c = 24
    y_next = y_cur
    for tid, lbl in badges_hi:
        y_next = max(y_next, paste_card(decoded_hi[tid], x_c, y_cur, 375, 150, lbl))
        x_c += 392
    y_cur = y_next + 12

    badges_row2 = [
        ("act_spirit_drive_hi", decoded_hi["act_spirit_drive_hi"], "spirit_drive HI [269/281]"),
        ("act_spirit_drive_mid", decoded_mid["act_spirit_drive_mid"], "spirit_drive MID (172x40)"),
        ("act_sublimation_hi", decoded_hi["act_sublimation_hi"], "sublimation HI [310/322]"),
        ("act_sublimation_mid", decoded_mid["act_sublimation_mid"], "sublimation MID (172x40)"),
        ("act_hits_mid", decoded_mid["act_hits_mid"], "hits MID (116x84)"),
        ("act_evolution_mid", decoded_mid["act_evolution_mid"], "evolution MID (284x92)"),
    ]
    x_c = 24
    y_next = y_cur
    for _tid, arr_b, lbl in badges_row2:
        comp = composite_on_checkerboard(arr_b, tile=8)
        sc = 2.0 if arr_b.shape[1] <= 200 else 1.1
        tw, th = int(round(comp.width * sc)), int(round(comp.height * sc))
        thumb = comp.resize((tw, th), Image.Resampling.NEAREST if arr_b.shape[1] <= 200 else Image.Resampling.LANCZOS)
        draw.text((x_c, y_cur), f"{lbl}", fill=(160, 235, 185), font=lbl_font)
        sheet.paste(thumb, (x_c, y_cur + 18))
        draw.rectangle([x_c - 1, y_cur + 17, x_c + tw, y_cur + 18 + th], outline=(68, 78, 96), width=1)
        y_next = max(y_next, y_cur + 26 + th)
        x_c += max(tw + 26, 385)
    y_cur = y_next + 18

    # Section 3: All 19 Ready/Go Textures (188..206)
    draw.text((24, y_cur), "3. Round Start Callouts & Per-Letter Flash Masks — dds[188..206] (19 textures):", fill=(255, 225, 130), font=sub_font)
    y_cur += 26
    rg_items = [
        (188, "188 К БОЮ solid"), (189, "189 К БОЮ outl"), (191, "191 mask 'К'"), (190, "190 mask 'БО'"), (192, "192 mask 'Ю'"),
        (205, "205 ГОТОВЫ? solid"), (206, "206 ГОТОВЫ? outl"), (203, "203 В БОЙ! solid"), (204, "204 В БОЙ! outl"), (199, "199 ПОРА В БОЙ! outl"),
        (193, "193 ПОРА solid"), (194, "194 ПОРА outl"), (197, "197 'П' solid"), (198, "198 'П' outl"), (202, "202 'О' solid"),
        (195, "195 'Р' solid"), (196, "196 'Р' outl"), (200, "200 'А' solid"), (201, "201 'А' outl"),
    ]
    for idx_i, (d_idx, lbl) in enumerate(rg_items):
        col = idx_i % 5
        if col == 0 and idx_i > 0:
            y_cur += 126
        x_c = 24 + col * 472
        paste_card(decoded_hi[f"act_readygo_{d_idx}_hi"], x_c, y_cur, 452, 92, lbl)
    y_cur += 136

    # Section 4: BigCounter 20-frame samples (F01, F05, F09, F12, F15, F19) across [41, 42, 45, 46]
    draw.text((24, y_cur), "4. BigCounter 20-Frame Flipbooks (ОТВЕТНЫЙ УДАР!) — Sample Frames F01, F05, F09, F12, F15, F19:", fill=(255, 225, 130), font=sub_font)
    y_cur += 26
    bc_keys = [
        ("act_bigcounter_l_white_hi", "[41] L_white", False),
        ("act_bigcounter_l_rgb_hi", "[42] L_rgb (alpha=255)", True),
        ("act_bigcounter_r_white_hi", "[45] R_white", False),
        ("act_bigcounter_r_rgb_hi", "[46] R_rgb (alpha=255)", True),
    ]
    sample_frames = [1, 5, 9, 12, 15, 19]
    for col_i, (tk, col_lbl, is_op) in enumerate(bc_keys):
        x_c = 24 + col_i * 590
        draw.text((x_c, y_cur), col_lbl, fill=(200, 230, 255), font=sub_font)
        arr_full = decoded_hi[tk]
        fy = y_cur + 24
        for f_no in sample_frames:
            y0 = int(round(f_no * 4528 / 20.0))
            y1 = int(round((f_no + 1) * 4528 / 20.0))
            band = arr_full[y0:y1]
            comp = Image.fromarray(band[:, :, :3], mode="RGB") if is_op else composite_on_checkerboard(band, tile=16)
            thumb = comp.resize((568, 46), Image.Resampling.LANCZOS)
            draw.text((x_c, fy), f"F{f_no:02d} [{y0}..{y1}]", fill=(160, 185, 210), font=lbl_font)
            sheet.paste(thumb, (x_c, fy + 15))
            draw.rectangle([x_c - 1, fy + 14, x_c + 568, fy + 61], outline=(55, 65, 82), width=1)
            fy += 68

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")


def render_tmd_preview_sheet(patched_tmds: Dict[str, bytes], stats_list: List[TmdPatchStats], out_path: Path) -> None:
    """Render high-res filled + wireframe diagnostic sheet for all 5 patched tmd0 meshes."""
    sheet_w, sheet_h = 2400, 1960
    sheet = Image.new("RGB", (sheet_w, sheet_h), (15, 17, 22))
    draw = ImageDraw.Draw(sheet)
    try:
        title_font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 24)
        lbl_font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 15)
    except OSError:
        title_font = lbl_font = ImageFont.load_default()

    draw.text(
        (24, 16),
        "BLEACH Rebirth of Souls — Localized In-Place Tamsoft tmd0 Vector Callout Meshes (Decoded from .tmd.z)",
        fill=(242, 246, 255),
        font=title_font,
    )

    vdtype = np.dtype([
        ("pos", "<f4", (3,)),
        ("bone", "u1", (8,)),
        ("norm", "u1", (4,)),
        ("rgba", "u1", (4,)),
        ("uv", "<u2", (2,)),
    ])
    stats_map = {s.sub_name: s for s in stats_list}
    order = ["beat_up00", "soul_crazy00", "soul_reverse00", "soul_breaking00", "soul_destruction00"]

    for row_i, nm in enumerate(order):
        buf = patched_tmds[nm]
        st = stats_map[nm]
        p_off, ib_off = struct.unpack_from("<2I", buf, 0x48)
        vb_off, vb_end = struct.unpack_from("<2I", buf, 0x5C)
        v_arr = np.frombuffer(buf, dtype=vdtype, count=(vb_end - vb_off) // 32, offset=vb_off)

        y_top = 62 + row_i * 374
        ms_txt = " | ".join(
            f"m[{m['mi']}]: {m['verts_used']}/{m['verts_cap']}v, {m['tris_used']}/{m['tris_cap']}t, bbox={m['bbox_xy']}"
            for m in st.mesh_stats
        )
        draw.text(
            (24, y_top),
            f"{nm} ({st.raw_bytes:,} B -> {st.zlib_bytes:,} B .tmd.z) | {ms_txt}",
            fill=(255, 228, 135),
            font=lbl_font,
        )

        # Render 3 panels per row (760x326 each, 2x supersampled for razor-sharp visual inspection!):
        # Panel 1: Combined m[0] + m[1] solid in-game view (16:9 [-1280..1280] x [-720..720])
        # Panel 2: m[0] filled + faint triangle wireframe
        # Panel 3: m[1] filled + faint triangle wireframe (shows hollow stroke on beat_up00!)
        panels_cfg = [
            ("Combined In-Game 16:9 View (m[0] + m[1])", [1, 0], False),
            ("m[0] Geometry + Triangle Wireframe", [0], True),
            ("m[1] Geometry + Triangle Wireframe", [1], True),
        ]
        for pi, (ptitle, m_list, show_wire) in enumerate(panels_cfg):
            pw, ph = 760, 320
            ss = 2
            im_p = Image.new("RGB", (pw * ss, ph * ss), (26, 30, 40))
            dp = ImageDraw.Draw(im_p)

            def to_px(x: float, y: float) -> Tuple[float, float]:
                return ((x + 1360.0) / 2720.0 * (pw * ss), (765.0 - y) / 1530.0 * (ph * ss))

            sx0, sy0 = to_px(-1280.0, 720.0)
            sx1, sy1 = to_px(1280.0, -720.0)
            dp.rectangle([sx0, sy0, sx1, sy1], outline=(62, 74, 96), width=2)

            for mi in m_list:
                tc, ts = struct.unpack_from("<2I", buf, p_off + mi * 8)
                tris = np.frombuffer(buf, dtype="<u2", count=tc * 3, offset=ib_off + ts * 6).reshape(tc, 3)
                fill_col = (248, 250, 255) if (nm != "beat_up00" or mi == 0 or show_wire) else (95, 195, 255)
                for a, b, c in tris:
                    if a == b or b == c or c == a:
                        continue
                    p0, p1, p2 = v_arr["pos"][a], v_arr["pos"][b], v_arr["pos"][c]
                    pts = [to_px(float(p0[0]), float(p0[1])), to_px(float(p1[0]), float(p1[1])), to_px(float(p2[0]), float(p2[1]))]
                    dp.polygon(pts, fill=fill_col)
                if show_wire:
                    for a, b, c in tris:
                        if a == b or b == c or c == a:
                            continue
                        p0, p1, p2 = v_arr["pos"][a], v_arr["pos"][b], v_arr["pos"][c]
                        pts = [to_px(float(p0[0]), float(p0[1])), to_px(float(p1[0]), float(p1[1])), to_px(float(p2[0]), float(p2[1])), to_px(float(p0[0]), float(p0[1]))]
                        dp.line(pts, fill=(35, 130, 210), width=1)

            thumb = im_p.resize((pw, ph), Image.Resampling.LANCZOS)
            px = 24 + pi * 784
            draw.text((px, y_top + 20), ptitle, fill=(155, 215, 255), font=lbl_font)
            sheet.paste(thumb, (px, y_top + 38))
            draw.rectangle([px - 1, y_top + 37, px + pw, y_top + 38 + ph], outline=(68, 78, 96), width=1)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")


# ===========================================================================
# Main Pipeline
# ===========================================================================

@dataclass
class DdsBuildStat:
    tex_id: str
    tier: str
    dds_idx: int
    width: int
    height: int
    dds_bytes: int
    zlib_bytes: int
    src_fnv1a64: str
    src_crc32: str
    rmse_rgba: float
    max_err_rgba: int


def load_original_action_assets(specs: dict) -> Tuple[Dict[int, np.ndarray], Dict[str, bytes]]:
    """Read-only extraction of the 5 badge frames and 5 tmd0 subfiles from Steam 00HIGH & 01MIDDLE."""
    hi_cat = GAME_DIR / "00HIGH" / "ui" / "ui_Action_mdl.cat"
    mid_cat = GAME_DIR / "01MIDDLE" / "ui" / "ui_Action_mdl.cat"
    if not hi_cat.is_file() or not mid_cat.is_file():
        raise FileNotFoundError(f"Missing read-only Steam archives: {hi_cat} / {mid_cat}")

    badge_frames: Dict[int, np.ndarray] = {}
    hi_targets = specs["action"]["00HIGH"]["targets"]
    with hi_cat.open("rb") as f:
        for idx in (80, 219, 220, 223, 224):
            t_spec = hi_targets[str(idx)]
            f.seek(int(t_spec["offset"]))
            dds_b = f.read(int(t_spec["dds_bytes"]))
            if crc32_hex(dds_b) != t_spec["crc32"]:
                raise AssertionError(f"Source CRC32 mismatch on dds[{idx}]")
            badge_frames[idx] = np.array(Image.open(io.BytesIO(dds_b)).convert("RGBA"), dtype=np.uint8)

    tmd_hi: Dict[str, bytes] = {}
    tmd_spec_hi = specs["action"]["00HIGH"]["tmd"]
    tmd_spec_mid = specs["action"]["01MIDDLE"]["tmd"]
    with hi_cat.open("rb") as fh, mid_cat.open("rb") as fm:
        for nm, ts_hi in tmd_spec_hi.items():
            ts_mid = tmd_spec_mid[nm]
            fh.seek(int(ts_hi["abs_off"]))
            b_hi = fh.read(int(ts_hi["bytes"]))
            fm.seek(int(ts_mid["abs_off"]))
            b_mid = fm.read(int(ts_mid["bytes"]))
            if b_hi != b_mid:
                raise AssertionError(f"tmd0 '{nm}' differs between 00HIGH and 01MIDDLE!")
            if fnv1a64_hex(b_hi) != ts_hi["fnv1a64"] or crc32_hex(b_hi) != ts_hi["crc32"]:
                raise AssertionError(f"tmd0 '{nm}' hash mismatch vs specs")
            tmd_hi[nm] = b_hi

    return badge_frames, tmd_hi


def run_p1_ready_hash_selftest() -> None:
    """Verify fnv1a64 & crc32 implementation against Phase 8 p1_ready contract."""
    cs_cat = GAME_DIR / "00HIGH" / "ui" / "ui_Character_Select_mdl.cat"
    p8 = json.loads(PHASE8_SPECS_PATH.read_text(encoding="utf-8"))["char_select"]["p1_ready"]
    with cs_cat.open("rb") as f:
        f.seek(int(p8["orig_offset"]))
        raw = f.read(int(p8["dds_len"]))
    got_fnv = fnv1a64_hex(raw)
    got_crc = crc32_hex(raw)
    if got_fnv != "28c96f65d7bcaefb" or got_crc != "8eb94894":
        raise AssertionError(f"p1_ready hash self-test failed: fnv={got_fnv} crc={got_crc}")


def build_all_battle_assets(artifact_dir: Path) -> int:
    t_start = time.perf_counter()
    if not SPECS_PATH.is_file():
        raise FileNotFoundError(f"Missing specs: {SPECS_PATH}")
    if not ANTON_FONT_PATH.is_file():
        raise FileNotFoundError(f"Missing Anton font: {ANTON_FONT_PATH}")
    if not ARIBLK_FONT_PATH.is_file():
        raise FileNotFoundError(f"Missing Arial Black font: {ARIBLK_FONT_PATH}")

    run_p1_ready_hash_selftest()
    print("[Self-Test] FNV-1a64 + CRC32 == p1_ready (28c96f65d7bcaefb / 8eb94894) OK")

    specs = json.loads(SPECS_PATH.read_text(encoding="utf-8"))
    badge_frames, orig_tmds = load_original_action_assets(specs)
    OUT_TEX_DIR.mkdir(parents=True, exist_ok=True)

    # -----------------------------------------------------------------------
    # 1. Render all 00HIGH RGBA images (2 Results + 37 unique Action = 39 HI)
    # -----------------------------------------------------------------------
    hi_images: Dict[str, Tuple[str, int, np.ndarray, bool]] = {}
    # tuple = (group, dds_idx, rgba_hi, is_single_white)

    # Group C: ui_Results_mdl.cat (23 = VANQUISHED -> ПОВЕРЖЕН, 24 = VICTOR -> ПОБЕДИТЕЛЬ)
    s_vanq, _, ct_vanq, _ = render_4x_solid_and_outline_strip(
        "ПОВЕРЖЕН", ARIBLK_FONT_PATH, target_cap_h=396, max_width_px=3600
    )
    hi_images["res_vanquished"] = (
        "results", 23,
        make_straight_rgba(place_strip_on_canvas(4528, 452, s_vanq, ct_vanq, 28, align="center", min_margin_y=14, min_margin_x=64)),
        True,
    )
    # ПОБЕДИТЕЛЬ has 'Д' descender legs (+21.6% below baseline): cap_h=548 at y=56 -> legs end ~y=722 (<780)
    s_vic, _, ct_vic, _ = render_4x_solid_and_outline_strip(
        "ПОБЕДИТЕЛЬ", ARIBLK_FONT_PATH, target_cap_h=548, condense_width_px=3880
    )
    hi_images["res_victor"] = (
        "results", 24,
        make_straight_rgba(place_strip_on_canvas(4528, 780, s_vic, ct_vic, 56, align="center", min_margin_y=24, min_margin_x=64)),
        True,
    )

    # Group D: ui_Action_mdl.cat — Large Callouts
    # Paired СЕЙЧАС ИЛИ (has 'Й' breve +27.4% above cap) & НИКОГДА (has 'Д' legs +19.8% below baseline):
    # Share identical cap_h=400 & target_cap_y0=132 so flat caps & baselines match 1:1 while both
    # 'Й' breve (y~22) and 'Д' legs (y~610) stay comfortably inside 640 px!
    s_never, _, ct_never, _ = render_4x_solid_and_outline_strip(
        "НИКОГДА", ANTON_FONT_PATH, target_cap_h=400, max_width_px=2180
    )
    hi_images["act_never"] = (
        "action", 4,
        make_straight_rgba(place_strip_on_canvas(2604, 640, s_never, ct_never, 132, align="left", anchor_x=212, min_margin_y=16, min_margin_x=32)),
        True,
    )
    s_now, _, ct_now, _ = render_4x_solid_and_outline_strip(
        "СЕЙЧАС ИЛИ", ANTON_FONT_PATH, target_cap_h=400, max_width_px=2180
    )
    hi_images["act_now_or"] = (
        "action", 5,
        make_straight_rgba(place_strip_on_canvas(2604, 640, s_now, ct_now, 132, align="right", anchor_x=2402, min_margin_y=16, min_margin_x=32)),
        True,
    )

    # Paired РАЗРУШЕНИЕ (dds[14]) & ДУШИ! (dds[13], has 'Д' legs + 7px outline): share cap_h=436 at y=42!
    _, r_sdest_top, ct_sdt, _ = render_4x_solid_and_outline_strip(
        "РАЗРУШЕНИЕ", ARIBLK_FONT_PATH, target_cap_h=436, stroke_px_1x=7.0, max_width_px=3400, outline_mode="ring"
    )
    hi_images["act_soul_dest_top"] = (
        "action", 14,
        make_straight_rgba(place_strip_on_canvas(3520, 624, r_sdest_top, ct_sdt, 42, align="left", anchor_x=39, min_margin_y=20, min_margin_x=24)),
        True,
    )
    _, r_sdest_bot, ct_sdb, _ = render_4x_solid_and_outline_strip(
        "ДУШИ!", ARIBLK_FONT_PATH, target_cap_h=436, stroke_px_1x=7.0, max_width_px=4400, outline_mode="ring"
    )
    hi_images["act_soul_dest_bot"] = (
        "action", 13,
        make_straight_rgba(place_strip_on_canvas(4536, 624, r_sdest_bot, ct_sdb, 42, align="left", anchor_x=38, min_margin_y=20, min_margin_x=24)),
        True,
    )
    # РАЗРУШЕНИЕ ДУШИ small (2828x136, has 'Д' legs): cap_h=88 at y=14 -> legs end ~y=120 (<136)
    s_sdest_sm, _, ct_sds, _ = render_4x_solid_and_outline_strip(
        "РАЗРУШЕНИЕ ДУШИ", ARIBLK_FONT_PATH, target_cap_h=88, max_width_px=2400
    )
    hi_images["act_soul_dest_small"] = (
        "action", 17,
        make_straight_rgba(place_strip_on_canvas(2828, 136, s_sdest_sm, ct_sds, 14, align="left", anchor_x=37, min_margin_y=10, min_margin_x=24)),
        True,
    )

    s_tu, r_tu, ct_tu, _ = render_4x_solid_and_outline_strip(
        "ВРЕМЯ ВЫШЛО", ARIBLK_FONT_PATH, target_cap_h=236, stroke_px_1x=3.5, max_width_px=2040, outline_mode="both"
    )
    hi_images["act_time_up_solid"] = (
        "action", 24,
        make_straight_rgba(place_strip_on_canvas(2264, 316, s_tu, ct_tu, 40, align="center", min_margin_y=20, min_margin_x=32)),
        True,
    )
    hi_images["act_time_up_outline"] = (
        "action", 25,
        make_straight_rgba(place_strip_on_canvas(2264, 316, r_tu, ct_tu, 40, align="center", min_margin_y=20, min_margin_x=32)),
        True,
    )

    # Group D: HUD Badges (multi-color / framed!)
    hi_images["act_evolution"] = ("action", 80, build_evolution_badge(badge_frames[80]), False)
    hi_images["act_hits"] = ("action", 123, build_hits_badge(), False)
    hi_images["act_rev_l_full"] = ("action", 219, build_reverse_full_badge(badge_frames[219], is_left=True), False)
    hi_images["act_rev_r_full"] = ("action", 223, build_reverse_full_badge(badge_frames[223], is_left=False), False)
    hi_images["act_rev_l_dim"] = ("action", 220, build_reverse_dim_badge(badge_frames[220], is_left=True), False)
    hi_images["act_rev_r_dim"] = ("action", 224, build_reverse_dim_badge(badge_frames[224], is_left=False), False)
    hi_images["act_spirit_drive"] = ("action", 269, build_spirit_drive_badge(), False)
    hi_images["act_sublimation"] = ("action", 310, build_sublimation_badge(), False)

    # Group D: ReadyGo [188..206] (19 textures, DO NOT TOUCH EX [242]/[251]!)
    kboyu_s, kboyu_r, kb_segs_s, _ = build_segmented_readygo_group(
        2716, 624, ["К", " ", "БО", "Ю"], ARIBLK_FONT_PATH, 56, 567, stroke_px=7.0, max_total_w=2360
    )
    hi_images["act_readygo_188"] = ("action", 188, make_straight_rgba(kboyu_s), True)
    hi_images["act_readygo_189"] = ("action", 189, make_straight_rgba(kboyu_r), True)
    hi_images["act_readygo_191"] = ("action", 191, make_straight_rgba(kb_segs_s[0]), True)  # К
    hi_images["act_readygo_190"] = ("action", 190, make_straight_rgba(kb_segs_s[1]), True)  # БО
    hi_images["act_readygo_192"] = ("action", 192, make_straight_rgba(kb_segs_s[2]), True)  # Ю

    pora_s, pora_r, pora_segs_s, pora_segs_r = build_segmented_readygo_group(
        2716, 624, ["П", "О", "Р", "А"], ARIBLK_FONT_PATH, 84, 539, stroke_px=7.0, max_total_w=2100
    )
    hi_images["act_readygo_193"] = ("action", 193, make_straight_rgba(pora_s), True)
    hi_images["act_readygo_194"] = ("action", 194, make_straight_rgba(pora_r), True)
    hi_images["act_readygo_197"] = ("action", 197, make_straight_rgba(pora_segs_s[0]), True)  # П solid
    hi_images["act_readygo_198"] = ("action", 198, make_straight_rgba(pora_segs_r[0]), True)  # П outl
    hi_images["act_readygo_202"] = ("action", 202, make_straight_rgba(pora_segs_s[1]), True)  # О solid
    hi_images["act_readygo_195"] = ("action", 195, make_straight_rgba(pora_segs_s[2]), True)  # Р solid
    hi_images["act_readygo_196"] = ("action", 196, make_straight_rgba(pora_segs_r[2]), True)  # Р outl
    hi_images["act_readygo_200"] = ("action", 200, make_straight_rgba(pora_segs_s[3]), True)  # А solid
    hi_images["act_readygo_201"] = ("action", 201, make_straight_rgba(pora_segs_r[3]), True)  # А outl

    # ПОРА В БОЙ! (dds[199]) & В БОЙ! (dds[203,204]) both have 'Й' breve (+24.4% above cap + 7px stroke):
    # Share cap_h=384 at y=156 so 'Й' breve top lands ~y=57 (>=50px top margin!) and bottom ~y=545!
    _, r_pvb, ct_pvb, _ = render_4x_solid_and_outline_strip(
        "ПОРА В БОЙ!", ARIBLK_FONT_PATH, target_cap_h=384, stroke_px_1x=7.0, max_width_px=2384, outline_mode="ring"
    )
    hi_images["act_readygo_199"] = (
        "action", 199,
        make_straight_rgba(place_strip_on_canvas(2716, 624, r_pvb, ct_pvb, 156, align="center", min_margin_y=24, min_margin_x=32)),
        True,
    )

    s_vb, r_vb, ct_vb, _ = render_4x_solid_and_outline_strip(
        "В БОЙ!", ARIBLK_FONT_PATH, target_cap_h=384, stroke_px_1x=7.0, max_width_px=2200, outline_mode="both"
    )
    hi_images["act_readygo_203"] = (
        "action", 203,
        make_straight_rgba(place_strip_on_canvas(2716, 624, s_vb, ct_vb, 156, align="center", min_margin_y=24, min_margin_x=32)),
        True,
    )
    hi_images["act_readygo_204"] = (
        "action", 204,
        make_straight_rgba(place_strip_on_canvas(2716, 624, r_vb, ct_vb, 156, align="center", min_margin_y=24, min_margin_x=32)),
        True,
    )

    # ГОТОВЫ? inside exact original READY horizontal span (189..1281) with clean vertical margins
    s_rdy, r_rdy, ct_rdy, _ = render_4x_solid_and_outline_strip(
        "ГОТОВЫ?", ARIBLK_FONT_PATH, target_cap_h=216, stroke_px_1x=5.5, condense_width_px=1092, outline_mode="both"
    )
    hi_images["act_readygo_205"] = (
        "action", 205,
        make_straight_rgba(place_strip_on_canvas(2716, 284, s_rdy, ct_rdy, 34, align="left", anchor_x=189, min_margin_y=16, min_margin_x=24)),
        True,
    )
    hi_images["act_readygo_206"] = (
        "action", 206,
        make_straight_rgba(place_strip_on_canvas(2716, 284, r_rdy, ct_rdy, 34, align="left", anchor_x=189, min_margin_y=16, min_margin_x=24)),
        True,
    )

    # Group D: BigCounter [41, 42, 45, 46]
    bc_map = build_bigcounter_quartet(specs["bigcounter"])
    hi_images["act_bigcounter_l_white"] = ("action", 41, bc_map["act_bigcounter_l_white_hi"], True)
    hi_images["act_bigcounter_l_rgb"] = ("action", 42, bc_map["act_bigcounter_l_rgb_hi"], False)
    hi_images["act_bigcounter_r_white"] = ("action", 45, bc_map["act_bigcounter_r_white_hi"], True)
    hi_images["act_bigcounter_r_rgb"] = ("action", 46, bc_map["act_bigcounter_r_rgb_hi"], False)

    # Verify non-overlapping union of flash masks on К БОЮ and ПОРА!
    assert int(np.minimum(kb_segs_s[0], kb_segs_s[1]).max()) == 0, "К and БО flash masks overlap!"
    assert int(np.minimum(kb_segs_s[1], kb_segs_s[2]).max()) == 0, "БО and Ю flash masks overlap!"
    for i in range(4):
        for j in range(i + 1, 4):
            assert int(np.minimum(pora_segs_s[i], pora_segs_s[j]).max()) == 0, f"ПОРА solid masks {i},{j} overlap!"
            assert int(np.minimum(pora_segs_r[i], pora_segs_r[j]).max()) == 0, f"ПОРА outline masks {i},{j} overlap!"

    # -----------------------------------------------------------------------
    # 2. Encode 00HIGH & LANCZOS-downsampled 01MIDDLE into BC7 Mode 6 .dds.z
    # -----------------------------------------------------------------------
    dds_stats: List[DdsBuildStat] = []
    decoded_hi_map: Dict[str, np.ndarray] = {}
    decoded_mid_map: Dict[str, np.ndarray] = {}

    for base_id, (grp, dds_idx, rgba_hi, is_single_white) in hi_images.items():
        for tier, suffix in (("00HIGH", "hi"), ("01MIDDLE", "mid")):
            t_spec = specs[grp][tier]["targets"][str(dds_idx)]
            exp_w, exp_h = int(t_spec["w"]), int(t_spec["h"])
            exp_bytes = int(t_spec["dds_bytes"])
            hdr = bytes.fromhex(t_spec["hdr_hex"])
            validate_dx10_bc7_header(hdr, exp_w, exp_h)

            if tier == "00HIGH":
                target_rgba = rgba_hi
            else:
                if is_single_white:
                    target_rgba = downsample_straight_single_color(rgba_hi, exp_w, exp_h, (255, 255, 255))
                elif dds_idx in (42, 46):
                    # Opaque black RGB sheet: LANCZOS RGB channels, keep alpha=255 everywhere!
                    rgb_im = Image.fromarray(rgba_hi[:, :, :3], mode="RGB").resize((exp_w, exp_h), Image.Resampling.LANCZOS)
                    target_rgba = np.zeros((exp_h, exp_w, 4), dtype=np.uint8)
                    target_rgba[:, :, :3] = np.array(rgb_im, dtype=np.uint8)
                    target_rgba[:, :, 3] = 255
                else:
                    target_rgba = downsample_general_rgba(rgba_hi, exp_w, exp_h)

            if target_rgba.shape != (exp_h, exp_w, 4):
                raise AssertionError(f"{base_id}_{suffix}: shape {target_rgba.shape} != {(exp_h, exp_w, 4)}")

            payload = (
                encode_bc7_mode6_const_rgb(target_rgba, (255, 255, 255))
                if is_single_white
                else encode_bc7_mode6_general(target_rgba)
            )
            raw_dds = hdr + payload
            if len(raw_dds) != exp_bytes:
                raise AssertionError(f"{base_id}_{suffix}: DDS size {len(raw_dds)} != {exp_bytes}")

            comp = zlib.compress(raw_dds, level=9)
            tex_id = f"{base_id}_{suffix}"
            z_path = OUT_TEX_DIR / f"{tex_id}.dds.z"
            z_path.write_bytes(comp)

            # Full round-trip decode via Pillow + pure-NumPy BC7 reference decoder!
            inf_dds = zlib.decompress(z_path.read_bytes())
            if inf_dds != raw_dds:
                raise AssertionError(f"{tex_id}: zlib round-trip mismatch")
            pil_dec = np.array(Image.open(io.BytesIO(inf_dds)).convert("RGBA"), dtype=np.uint8)
            ref_dec = decode_bc7_mode6_ref(inf_dds[148:], exp_w, exp_h)
            if not np.array_equal(pil_dec, ref_dec):
                raise AssertionError(f"{tex_id}: PIL vs BC7 Mode 6 reference mismatch")
            if dds_idx in (42, 46) and not np.all(pil_dec[:, :, 3] == 255):
                raise AssertionError(f"{tex_id}: bigcounter_rgb alpha is not 255 everywhere!")

            # Strict decoded round-trip edge-margin & band-boundary assertions!
            if dds_idx in (41, 42, 45, 46):
                guard_rows = 16 if tier == "00HIGH" else 8
                for f_no in range(20):
                    by0 = int(round(f_no * exp_h / 20.0))
                    by1 = int(round((f_no + 1) * exp_h / 20.0))
                    if dds_idx in (41, 45):
                        top_max = int(pil_dec[by0 : by0 + guard_rows, :, 3].max())
                        bot_max = int(pil_dec[by1 - guard_rows : by1, :, 3].max())
                    else:
                        top_max = int(pil_dec[by0 : by0 + guard_rows, :, :3].max())
                        bot_max = int(pil_dec[by1 - guard_rows : by1, :, :3].max())
                    if top_max != 0 or bot_max != 0:
                        raise AssertionError(
                            f"{tex_id} F{f_no:02d} band boundary bleed: top_max={top_max}, bot_max={bot_max}"
                        )
            else:
                # Top & bottom rows (0 and H-1) must have exact 0 alpha on ALL non-bigcounter textures
                if int(pil_dec[0, :, 3].max()) != 0 or int(pil_dec[-1, :, 3].max()) != 0:
                    raise AssertionError(
                        f"{tex_id}: vertical border leak (row0={int(pil_dec[0,:,3].max())}, rowH={int(pil_dec[-1,:,3].max())})"
                    )
                # Left & right cols (0 and W-1) must have exact 0 alpha (except original rev_dim plate which touches x=0 on HI)
                if dds_idx not in (220, 224):
                    if int(pil_dec[:, 0, 3].max()) != 0 or int(pil_dec[:, -1, 3].max()) != 0:
                        raise AssertionError(
                            f"{tex_id}: horizontal border leak (col0={int(pil_dec[:,0,3].max())}, colW={int(pil_dec[:,-1,3].max())})"
                        )

            # Evaluate perceptual premultiplied RGBA error on visible pixels (true rendered accuracy)
            vis = (target_rgba[:, :, 3] > 0) | (pil_dec[:, :, 3] > 0)
            if np.any(vis):
                t_v = target_rgba[vis].astype(np.float32)
                p_v = pil_dec[vis].astype(np.float32)
                t_pre = np.column_stack([t_v[:, :3] * (t_v[:, 3:4] / 255.0), t_v[:, 3:4]])
                p_pre = np.column_stack([p_v[:, :3] * (p_v[:, 3:4] / 255.0), p_v[:, 3:4]])
                d_pre = p_pre - t_pre
                rmse = float(np.sqrt((d_pre ** 2).mean()))
                max_err = int(np.rint(np.abs(d_pre).max()))
            else:
                rmse = 0.0
                max_err = 0

            if tier == "00HIGH":
                decoded_hi_map[tex_id] = pil_dec
            else:
                decoded_mid_map[tex_id] = pil_dec

            dds_stats.append(
                DdsBuildStat(
                    tex_id=tex_id,
                    tier=tier,
                    dds_idx=dds_idx,
                    width=exp_w,
                    height=exp_h,
                    dds_bytes=exp_bytes,
                    zlib_bytes=len(comp),
                    src_fnv1a64=str(t_spec["fnv1a64"]),
                    src_crc32=str(t_spec["crc32"]),
                    rmse_rgba=rmse,
                    max_err_rgba=max_err,
                )
            )

    # -----------------------------------------------------------------------
    # 3. Build & Verify 5 In-Place tmd0 Vector Callout Meshes (.tmd.z)
    # -----------------------------------------------------------------------
    extractor = GdiTrueTypeExtractor(ARIBLK_FONT_PATH, face_name="Arial Black", em_height=2048)
    patched_tmds: Dict[str, bytes] = {}
    tmd_stats_list: List[TmdPatchStats] = []
    try:
        # 1. beat_up00: РАЗГРОМ! (m[0] solid z=101, m[1] stroke z=100, m[2..3] untouched)
        bu_fv, bu_ft, bu_sv, bu_st = layout_and_triangulate_text_line(
            extractor, "РАЗГРОМ!", target_cap_y0=-182.5, target_cap_y1=183.6,
            align="center", anchor_x=0.0, max_span_x=2020.0,
            build_stroke=True, stroke_outset_world=5.0, stroke_inset_world=2.0,
        )
        # 2. soul_crazy00: m[0]=БЕЗУМИЕ, m[1]=ДУШИ!!! (m[2..3] untouched; keep 'Д' y_min >= -600 inside +-621 quad)
        sc0_v, sc0_t, _, _ = layout_and_triangulate_text_line(
            extractor, "БЕЗУМИЕ", target_cap_y0=122.7, target_cap_y1=557.3,
            align="left", anchor_x=-976.6, max_span_x=2120.0,
        )
        sc1_v, sc1_t, _, _ = layout_and_triangulate_text_line(
            extractor, "ДУШИ!!!", target_cap_y0=-496.0, target_cap_y1=-125.4,
            align="left", anchor_x=-977.3, max_span_x=2120.0,
        )
        # 3. soul_reverse00: m[0]=ПЕРЕВОРОТ, m[1]=ДУШИ! (m[2..3] untouched)
        sr0_v, sr0_t, _, _ = layout_and_triangulate_text_line(
            extractor, "ПЕРЕВОРОТ", target_cap_y0=122.7, target_cap_y1=557.3,
            align="left", anchor_x=-976.4, max_span_x=2120.0,
        )
        sr1_v, sr1_t, _, _ = layout_and_triangulate_text_line(
            extractor, "ДУШИ!", target_cap_y0=-496.0, target_cap_y1=-124.6,
            align="left", anchor_x=-976.4, max_span_x=2120.0,
        )
        # 4. soul_breaking00: m[0]=ПРОБИТИЕ, m[1]=ДУШИ!
        sb0_v, sb0_t, _, _ = layout_and_triangulate_text_line(
            extractor, "ПРОБИТИЕ", target_cap_y0=161.3, target_cap_y1=568.8,
            align="left", anchor_x=-1048.3, max_span_x=2160.0,
        )
        sb1_v, sb1_t, _, _ = layout_and_triangulate_text_line(
            extractor, "ДУШИ!", target_cap_y0=-506.0, target_cap_y1=-177.9,
            align="left", anchor_x=-967.6, max_span_x=2000.0,
        )
        # 5. soul_destruction00: m[0]=РАЗРУШЕНИЕ, m[1]=ДУШИ!
        sd0_v, sd0_t, _, _ = layout_and_triangulate_text_line(
            extractor, "РАЗРУШЕНИЕ", target_cap_y0=161.3, target_cap_y1=568.8,
            align="left", anchor_x=-1028.3, max_span_x=2160.0,
        )
        sd1_v, sd1_t, _, _ = layout_and_triangulate_text_line(
            extractor, "ДУШИ!", target_cap_y0=-512.0, target_cap_y1=-175.2,
            align="left", anchor_x=-920.8, max_span_x=2000.0,
        )
    finally:
        extractor.close()

    tmd_jobs = [
        ("beat_up00", {0: (bu_fv, bu_ft), 1: (bu_sv, bu_st)}),
        ("soul_crazy00", {0: (sc0_v, sc0_t), 1: (sc1_v, sc1_t)}),
        ("soul_reverse00", {0: (sr0_v, sr0_t), 1: (sr1_v, sr1_t)}),
        ("soul_breaking00", {0: (sb0_v, sb0_t), 1: (sb1_v, sb1_t)}),
        ("soul_destruction00", {0: (sd0_v, sd0_t), 1: (sd1_v, sd1_t)}),
    ]

    for sub_nm, geom_dict in tmd_jobs:
        t_info = specs["action"]["00HIGH"]["tmd"][sub_nm]
        patched_raw, m_stats = patch_tmd0_in_place(orig_tmds[sub_nm], sub_nm, geom_dict)
        comp_tmd = zlib.compress(patched_raw, level=9)
        out_fn = f"tmd_{sub_nm}.tmd.z"
        z_tmd_path = OUT_TEX_DIR / out_fn
        z_tmd_path.write_bytes(comp_tmd)

        # Round-trip inflate check
        inf_tmd = zlib.decompress(z_tmd_path.read_bytes())
        if inf_tmd != patched_raw or len(inf_tmd) != int(t_info["bytes"]) or inf_tmd[:4] != b"tmd0":
            raise AssertionError(f"{out_fn}: round-trip inflate mismatch")

        patched_tmds[sub_nm] = inf_tmd
        tmd_stats_list.append(
            TmdPatchStats(
                sub_name=sub_nm,
                out_file=out_fn,
                raw_bytes=len(inf_tmd),
                zlib_bytes=len(comp_tmd),
                src_fnv1a64=str(t_info["fnv1a64"]),
                src_crc32=str(t_info["crc32"]),
                mesh_stats=m_stats,
            )
        )

    # -----------------------------------------------------------------------
    # 4. Update assets/textures/manifest.json (preserving all 8 Phase 8 entries!)
    # -----------------------------------------------------------------------
    existing_manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    pzzecat_named_orig = existing_manifest["pzzecat_named"]
    char_select_group_orig = existing_manifest["raw_cat_dds_hash"][0]
    assert len(pzzecat_named_orig[0]["entries"]) == 6
    assert len(char_select_group_orig["entries"]) == 2

    stat_by_id = {s.tex_id: s for s in dds_stats}

    def dds_entry_json(tid: str) -> dict:
        s = stat_by_id[tid]
        return {
            "id": s.tex_id,
            "file": f"{s.tex_id}.dds.z",
            "width": s.width,
            "height": s.height,
            "dxgi": 98,
            "dds_bytes": s.dds_bytes,
            "src_fnv1a64": s.src_fnv1a64,
            "src_crc32": s.src_crc32,
        }

    tmd_patches_json = [
        {
            "id": f"tmd_{ts.sub_name}",
            "sub_name": ts.sub_name,
            "file": ts.out_file,
            "bytes": ts.raw_bytes,
            "src_fnv1a64": ts.src_fnv1a64,
            "src_crc32": ts.src_crc32,
        }
        for ts in tmd_stats_list
    ]

    act_base_ids = [bid for bid, (grp, _, _, _) in hi_images.items() if grp == "action"]
    assert len(act_base_ids) == 38

    new_manifest = {
        "version": 1,
        "pzzecat_named": pzzecat_named_orig,
        "pzzecat_dds_hash": [
            {
                "target_rel": "00HIGH\\ui\\ui_Results_mdl.cat",
                "cache_rel": "00HIGH\\ui\\ui_Results_mdl.cat",
                "lazy": False,
                "entries": [dds_entry_json("res_vanquished_hi"), dds_entry_json("res_victor_hi")],
            },
            {
                "target_rel": "01MIDDLE\\ui\\ui_Results_mdl.cat",
                "cache_rel": "01MIDDLE\\ui\\ui_Results_mdl.cat",
                "lazy": False,
                "entries": [dds_entry_json("res_vanquished_mid"), dds_entry_json("res_victor_mid")],
            },
        ],
        "raw_cat_dds_hash": [
            char_select_group_orig,
            {
                "target_rels": ["00HIGH\\ui\\ui_Action_mdl.cat"],
                "cache_rel_shared": "00HIGH\\ui\\ui_Action_mdl.cat",
                "lazy": True,
                "entries": [dds_entry_json(f"{bid}_hi") for bid in act_base_ids],
                "tmd_patches": tmd_patches_json,
            },
            {
                "target_rels": ["01MIDDLE\\ui\\ui_Action_mdl.cat"],
                "cache_rel_shared": "01MIDDLE\\ui\\ui_Action_mdl.cat",
                "lazy": True,
                "entries": [dds_entry_json(f"{bid}_mid") for bid in act_base_ids],
                "tmd_patches": tmd_patches_json,
            },
        ],
    }
    MANIFEST_PATH.write_text(json.dumps(new_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Strict manifest & payload validation (zero duplicate keys, all files exist & inflate to exact bytes)
    def _no_dup_pairs(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise AssertionError(f"Duplicate JSON key: {k}")
            d[k] = v
        return d

    validated_manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"), object_pairs_hook=_no_dup_pairs)
    for sec in ("pzzecat_named", "pzzecat_dds_hash", "raw_cat_dds_hash"):
        for grp_obj in validated_manifest[sec]:
            seen_hashes = set()
            for ent in grp_obj.get("entries", []):
                zp = OUT_TEX_DIR / ent["file"]
                assert zp.is_file(), f"Missing {zp}"
                raw_p = zlib.decompress(zp.read_bytes())
                assert len(raw_p) == ent["dds_bytes"], f"Size mismatch for {ent['file']}"
                if "src_fnv1a64" in ent:
                    hk = (ent["dds_bytes"], ent["src_fnv1a64"], ent["src_crc32"])
                    assert hk not in seen_hashes, f"Duplicate DDS hash inside group: {hk}"
                    seen_hashes.add(hk)
            for tent in grp_obj.get("tmd_patches", []):
                zp = OUT_TEX_DIR / tent["file"]
                assert zp.is_file(), f"Missing {zp}"
                raw_t = zlib.decompress(zp.read_bytes())
                assert len(raw_t) == tent["bytes"] and raw_t[:4] == b"tmd0"

    # -----------------------------------------------------------------------
    # 5. Render QA Preview Sheets
    # -----------------------------------------------------------------------
    tex_preview_path = artifact_dir / "battle_textures_preview_ru.png"
    tmd_preview_path = artifact_dir / "battle_tmd_preview_ru.png"
    render_textures_preview_sheet(decoded_hi_map, decoded_mid_map, tex_preview_path)
    render_tmd_preview_sheet(patched_tmds, tmd_stats_list, tmd_preview_path)

    # -----------------------------------------------------------------------
    # 6. Summary Report
    # -----------------------------------------------------------------------
    elapsed = time.perf_counter() - t_start
    total_dds_raw = sum(s.dds_bytes for s in dds_stats)
    total_dds_z = sum(s.zlib_bytes for s in dds_stats)
    total_tmd_raw = sum(s.raw_bytes for s in tmd_stats_list)
    total_tmd_z = sum(s.zlib_bytes for s in tmd_stats_list)
    mean_rmse = float(np.mean([s.rmse_rgba for s in dds_stats]))
    max_rmse = float(np.max([s.rmse_rgba for s in dds_stats]))

    print("-" * 100)
    print("TMD0 Vector Meshes (00HIGH == 01MIDDLE verified byte-for-byte, 100% CCW, untouched glitch quads):")
    for ts in tmd_stats_list:
        ms_str = ", ".join(f"m[{m['mi']}]={m['verts_used']}/{m['verts_cap']}v {m['tris_used']}/{m['tris_cap']}t" for m in ts.mesh_stats)
        print(f"  {ts.out_file:28s} | raw={ts.raw_bytes:7d} B | .tmd.z={ts.zlib_bytes:6d} B | {ms_str}")
    print("-" * 100)
    print(f"BC7 DDS Textures : {len(dds_stats)} built & round-trip PIL+Ref verified (mean RMSE={mean_rmse:.3f}, max RMSE={max_rmse:.3f})")
    print(f"DDS Totals       : raw={total_dds_raw:,} B -> .dds.z={total_dds_z:,} B ({100.0 * total_dds_z / total_dds_raw:.2f}%)")
    print(f"TMD0 Totals      : raw={total_tmd_raw:,} B -> .tmd.z={total_tmd_z:,} B ({100.0 * total_tmd_z / total_tmd_raw:.2f}%)")
    print(f"Combined Payload : {total_dds_z + total_tmd_z:,} B ({(total_dds_z + total_tmd_z) / (1024 * 1024):.2f} MiB)")
    print(f"Manifest Updated : {MANIFEST_PATH} (8 Phase 8 + 80 new .dds.z + 5 .tmd.z validated, 0 errors)")
    print(f"Previews         : {tex_preview_path} | {tmd_preview_path}")
    print(f"Completed in {elapsed:.2f}s — 0 errors!")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build localized Russian Battle BC7 DDS & tmd0 assets.")
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=DEFAULT_ARTIFACT_DIR,
        help="Output directory for visual QA preview PNGs.",
    )
    args = parser.parse_args(argv)
    return build_all_battle_assets(args.artifact_dir)


if __name__ == "__main__":
    raise SystemExit(main())
