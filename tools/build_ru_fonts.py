#!/usr/bin/env python3
"""Build Cyrillic-enabled bitmap fonts (font_00, font_02, font_03, font_04)
and display TTF (Anton-Regular.ttf) for BLEACH Rebirth of Souls (ReBalance V2.0).

Source files in the Steam game directory are treated as strictly READ-ONLY.

Reverse-engineered native font format (Font\\ru_RU\\binary_XX.bin + fontImage_XX.lds):
  - binary_XX.bin:
      12-byte header: <6H -> (n_records, flags, font_size, cell_w, cell_h, unk2)
      n_records x 32-byte records: <I4h4fI ->
          (code_u32, h0, h1, h2, h3, u0, v0, u1, v1, page)
          * code_u32: big-endian UTF-8 bytes packed in little-endian uint32
          * (h0, h1): signed cell-to-pen offset
          * (h2, h3): glyph xadvance (always h2 == h3)
          * (u0, v0, u1, v1): normalized cell bounds over (W - 1, H - 1)
          * page: DDS page index inside fontImage_XX.lds (0 or 1)
      8-byte zero trailer.
      Note: binary_XX.bin contains duplicate codepoint records; the first
      record per codepoint is canonical.
  - fontImage_XX.lds:
      16-byte (1 texture) or 20-byte (2 textures) header followed by
      uncompressed 8-bit SDF DDS image(s) (128-byte DDS header + W*H bytes).
  - Exact SDF-to-alpha transfer curve (verified 0/837 pixel diffs against
    ReBalanceOfSouls\\dcbossrush_map\\font\\font_{00,02,03,04}.png):
      * 40px faces (font_00, font_03): alpha = max(0, 255 - 12 * (255 - sdf))
      * 80px faces (font_02, font_04): alpha = max(0, 255 - 24 * (255 - sdf))
      * RGB = (255, 255, 255) everywhere (including transparent background
        (255, 255, 255, 0) to prevent dark fringes under GPU bilinear filtering).
  - Exact metric conversion to dcbossrush_map\\font\\font_XX.txt:
      * xoff = bx0 + h0
      * yoff = by0 - baseline_y   (baseline_y auto-calibrated from flat caps
                                   'А','Е','Н','П','Т','М','К' -> 43 for 40px,
                                   85 for 80px; aligns 1:1 with existing EN baseline)
      * xadv = h2
"""

from __future__ import annotations

import argparse
import ctypes
import math
import os
import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

DEFAULT_GAME_DIR = Path(r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls")
DEFAULT_PROJECT_DIR = Path(r"D:\BleachRO-RU")
FONT_IDS = ("00", "02", "03", "04")

# All 66 Russian Cyrillic letters (А–Я, а–я, Ё, ё)
CYRILLIC_CODEPOINTS: List[int] = [1025] + list(range(1040, 1104)) + [1105]
# Russian typography & punctuation (added whenever absent in existing atlas)
EXTRA_PUNCT_CHARS = "«»—–№…="
EXTRA_PUNCT_CODEPOINTS: List[int] = [ord(c) for c in EXTRA_PUNCT_CHARS]
TARGET_CODEPOINTS: List[int] = sorted(set(CYRILLIC_CODEPOINTS + EXTRA_PUNCT_CODEPOINTS))

# Flat-bottom uppercase reference letters for exact baseline calibration inside RU cells
BASELINE_REF_CHARS = ("А", "Е", "Н", "П", "Т", "М", "К")


# ---------------------------------------------------------------------------
# Native Game Font Parsers (Font\ru_RU\*.bin & *.lds)
# ---------------------------------------------------------------------------

def load_lds_pages(lds_path: Path) -> List[Image.Image]:
    """Parse uncompressed 8-bit SDF DDS page(s) from a .lds container."""
    data = lds_path.read_bytes()
    if len(data) < 16:
        raise ValueError(f"LDS file too small: {lds_path}")
    expected_pages = struct.unpack_from("<I", data, 4)[0]

    dds_offsets: List[int] = []
    pos = 0
    while True:
        idx = data.find(b"DDS ", pos)
        if idx == -1:
            break
        dds_offsets.append(idx)
        pos = idx + 4

    if len(dds_offsets) != expected_pages:
        raise ValueError(
            f"{lds_path.name}: expected {expected_pages} DDS pages, found {len(dds_offsets)}"
        )

    pages: List[Image.Image] = []
    for doff in dds_offsets:
        dh, dw, pitch, depth, mips = struct.unpack_from("<5I", data, doff + 12)
        pf_flags, pf_fourcc, pf_bits = struct.unpack_from("<3I", data, doff + 80)
        if pf_fourcc != 0 or pf_bits != 8:
            raise ValueError(
                f"{lds_path.name}@{doff}: unsupported DDS pixel format "
                f"(fourcc=0x{pf_fourcc:X}, bits={pf_bits})"
            )
        pix_off = doff + 128  # 4-byte "DDS " + 124-byte DDS_HEADER
        pix_end = pix_off + dw * dh
        if pix_end > len(data):
            raise ValueError(f"{lds_path.name}@{doff}: truncated DDS payload")
        pages.append(Image.frombytes("L", (dw, dh), data[pix_off:pix_end]))
    return pages


def load_binary_glyphs(bin_path: Path) -> Tuple[Tuple[int, int, int, int, int, int], Dict[int, dict]]:
    """Parse Font\\ru_RU\\binary_XX.bin keeping the first canonical record per codepoint."""
    data = bin_path.read_bytes()
    n_rec, flags, font_size, cell_w, cell_h, unk2 = struct.unpack_from("<6H", data, 0)
    expected_min = 12 + n_rec * 32
    if len(data) < expected_min:
        raise ValueError(f"{bin_path.name}: size {len(data)} < {expected_min}")

    records: Dict[int, dict] = {}
    for i in range(n_rec):
        off = 12 + i * 32
        code_u32, h0, h1, h2, h3, u0, v0, u1, v1, page = struct.unpack_from("<I4h4fI", data, off)
        raw_utf8 = code_u32.to_bytes(4, "big").lstrip(b"\x00")
        if not raw_utf8:
            continue
        try:
            ch = raw_utf8.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(ch) != 1:
            continue
        cp = ord(ch)
        if cp not in records:
            records[cp] = {
                "h0": h0,
                "h1": h1,
                "h2": h2,
                "h3": h3,
                "u0": u0,
                "v0": v0,
                "u1": u1,
                "v1": v1,
                "page": page,
            }
    return (n_rec, flags, font_size, cell_w, cell_h, unk2), records


def sdf_to_alpha(sdf_img: Image.Image, font_size: int) -> Image.Image:
    """Apply the exact reverse-engineered SDF-to-alpha transfer ramp."""
    if font_size == 40:
        slope = 12
    elif font_size == 80:
        slope = 24
    else:
        raise ValueError(f"Unexpected font_size={font_size} (expected 40 or 80)")
    lut = [max(0, 255 - slope * (255 - v)) for v in range(256)]
    return sdf_img.point(lut)


def extract_cell_alpha(
    alpha_pages: List[Image.Image], rec: dict, cell_w: int, cell_h: int
) -> Image.Image:
    """Crop the exact (cell_w x cell_h) alpha cell using (W - 1, H - 1) UV mapping."""
    page_img = alpha_pages[rec["page"]]
    W, H = page_img.size
    cx0 = round(rec["u0"] * (W - 1))
    cy0 = round(rec["v0"] * (H - 1))
    if cx0 % cell_w != 0 or cy0 % cell_h != 0:
        raise ValueError(
            f"Non-grid UV origin ({cx0}, {cy0}) for cell ({cell_w}x{cell_h}) "
            f"on page {rec['page']} ({W}x{H})"
        )
    return page_img.crop((cx0, cy0, cx0 + cell_w, cy0 + cell_h))


def calibrate_ru_baseline(
    alpha_pages: List[Image.Image], ru_recs: Dict[int, dict], cell_w: int, cell_h: int
) -> int:
    """Determine exact baseline Y inside RU glyph cells from solid bottom of flat caps."""
    bottoms: List[int] = []
    for ch in BASELINE_REF_CHARS:
        cp = ord(ch)
        if cp not in ru_recs:
            continue
        cell = extract_cell_alpha(alpha_pages, ru_recs[cp], cell_w, cell_h)
        solid_bb = cell.point(lambda p: 255 if p >= 128 else 0).getbbox()
        if solid_bb is not None:
            bottoms.append(solid_bb[3])
    if not bottoms:
        raise RuntimeError("Failed to calibrate RU baseline: no reference uppercase glyphs")
    # Use median (all 7 flat caps agree identically: 43 for 40px, 85 for 80px)
    bottoms.sort()
    return bottoms[len(bottoms) // 2]


# ---------------------------------------------------------------------------
# Bitmap Atlas Extension (dcbossrush_map\font\font_{00,02,03,04}.{txt,png})
# ---------------------------------------------------------------------------

def load_map_font_txt(txt_path: Path) -> Tuple[str, Dict[int, Tuple[int, int, int, int, int, int, int]]]:
    lines = txt_path.read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("lineheight "):
        raise ValueError(f"Unexpected header in {txt_path}")
    header = lines[0]
    glyphs: Dict[int, Tuple[int, int, int, int, int, int, int]] = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) == 8:
            cp = int(parts[0])
            glyphs[cp] = tuple(int(v) for v in parts[1:])  # type: ignore[assignment]
    return header, glyphs


def build_bitmap_font(font_id: str, game_dir: Path, out_dir: Path) -> dict:
    """Build unified Cyrillic-enabled font_{font_id}.png and font_{font_id}.txt.

    Uses the game's official Font\\ru_RU face for all RU-supported glyphs (all 66
    Cyrillic letters, printable ASCII 32..126, and Russian punctuation «»—–№…=) so
    mixed Russian + digits + punctuation render in one cohesive Bandai Namco typeface
    (eliminating the EN sans-serif vs RU serif clash in font_00), while preserving
    100% of extra non-RU glyphs from the original ReBalance atlas.
    """
    ru_dir = game_dir / "Font" / "ru_RU"
    map_dir = game_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font"

    src_png = map_dir / f"font_{font_id}.png"
    src_txt = map_dir / f"font_{font_id}.txt"
    ru_bin = ru_dir / f"binary_{font_id}.bin"
    ru_lds = ru_dir / f"fontImage_{font_id}.lds"

    header, orig_glyphs = load_map_font_txt(src_txt)
    orig_im = Image.open(src_png).convert("RGBA")
    atlas_w, orig_h = orig_im.size
    orig_alpha = orig_im.split()[3]

    ru_hdr, ru_recs = load_binary_glyphs(ru_bin)
    font_size, cell_w, cell_h = ru_hdr[2], ru_hdr[3], ru_hdr[4]
    ru_pages = load_lds_pages(ru_lds)
    ru_alpha_pages = [sdf_to_alpha(p, font_size) for p in ru_pages]
    baseline_y = calibrate_ru_baseline(ru_alpha_pages, ru_recs, cell_w, cell_h)

    # Collect final glyph map: cp -> (alpha_img_or_None, xoff, yoff, xadv)
    final_entries: Dict[int, Tuple[Optional[Image.Image], int, int, int]] = {}
    ru_used = 0
    orig_preserved = 0

    # 1. Start with all glyphs from original ReBalance atlas (preserves symbols/Greek/JP/etc.)
    for cp, (gx, gy, gw, gh, xoff, yoff, xadv) in orig_glyphs.items():
        if gw > 0 and gh > 0:
            g_alpha = orig_alpha.crop((gx, gy, gx + gw, gy + gh))
            final_entries[cp] = (g_alpha, xoff, yoff, xadv)
        else:
            final_entries[cp] = (None, xoff, yoff, xadv)
        orig_preserved += 1

    # 2. Overlay ALL glyphs from official Font\ru_RU (all 66 Cyrillic + ASCII + Russian punct + accents)
    #    Skip U+00AD soft hyphen if invisible; keep space (32) as zero-size with exact xadv.
    for cp in sorted(ru_recs):
        rec = ru_recs[cp]
        if cp == 32:
            if cp in orig_glyphs:
                orig_preserved -= 1
            final_entries[cp] = (None, 0, 0, rec["h2"])
            ru_used += 1
            continue
        cell = extract_cell_alpha(ru_alpha_pages, rec, cell_w, cell_h)
        bb = cell.getbbox()
        if bb is None:
            if cp in TARGET_CODEPOINTS or 33 <= cp <= 126:
                raise ValueError(f"font_{font_id}: empty alpha bbox for required cp={cp} ({chr(cp)!r})")
            continue  # e.g. U+00AD soft hyphen
        bx0, by0, bx1, by1 = bb
        glyph_alpha = cell.crop(bb)
        xoff = bx0 + rec["h0"]
        yoff = by0 - baseline_y
        xadv = rec["h2"]
        if xadv <= 0:
            raise ValueError(f"font_{font_id}: non-positive xadv={xadv} for cp={cp}")
        if cp in orig_glyphs:
            orig_preserved -= 1
        final_entries[cp] = (glyph_alpha, xoff, yoff, xadv)
        ru_used += 1

    # Ensure every target Cyrillic + Russian punctuation codepoint is present
    for cp in TARGET_CODEPOINTS:
        if cp not in final_entries or final_entries[cp][0] is None:
            raise KeyError(f"font_{font_id}: target cp={cp} ({chr(cp)!r}) missing after merge")

    # 3. Shelf-pack all non-empty glyphs cleanly (sorted by height desc for compact packing)
    pad = 2
    pack_items = [
        (cp, g_alpha, xoff, yoff, xadv)
        for cp, (g_alpha, xoff, yoff, xadv) in final_entries.items()
        if g_alpha is not None
    ]
    pack_items.sort(key=lambda item: (-item[1].size[1], -item[1].size[0], item[0]))

    cursor_x = pad
    cursor_y = pad
    row_h = 0
    placements: List[Tuple[int, Image.Image, int, int, int, int, int, int, int]] = []
    glyphs: Dict[int, Tuple[int, int, int, int, int, int, int]] = {}

    for cp, (g_alpha, xoff, yoff, xadv) in final_entries.items():
        if g_alpha is None:
            glyphs[cp] = (0, 0, 0, 0, xoff, yoff, xadv)

    for cp, g_alpha, xoff, yoff, xadv in pack_items:
        gw, gh = g_alpha.size
        if cursor_x + gw + pad > atlas_w:
            cursor_x = pad
            cursor_y += row_h + pad
            row_h = 0
        placements.append((cp, g_alpha, cursor_x, cursor_y, gw, gh, xoff, yoff, xadv))
        glyphs[cp] = (cursor_x, cursor_y, gw, gh, xoff, yoff, xadv)
        cursor_x += gw + pad
        if gh > row_h:
            row_h = gh

    new_h = cursor_y + row_h + pad if placements else orig_h
    new_h = ((new_h + 3) // 4) * 4

    # White RGB + alpha=0 background prevents dark edges under GPU bilinear filtering
    out_im = Image.new("RGBA", (atlas_w, new_h), (255, 255, 255, 0))
    all_rects: List[Tuple[int, int, int, int, int]] = []
    for cp, g_alpha, gx, gy, gw, gh, _xoff, _yoff, _xadv in placements:
        white = Image.new("L", (gw, gh), 255)
        rgba_glyph = Image.merge("RGBA", (white, white, white, g_alpha))
        out_im.paste(rgba_glyph, (gx, gy))
        all_rects.append((cp, gx, gy, gw, gh))

    out_png = out_dir / f"font_{font_id}.png"
    out_txt = out_dir / f"font_{font_id}.txt"
    out_im.save(out_png, format="PNG", optimize=True)

    txt_lines = [header]
    for cp in sorted(glyphs):
        gx, gy, gw, gh, xoff, yoff, xadv = glyphs[cp]
        txt_lines.append(f"{cp} {gx} {gy} {gw} {gh} {xoff} {yoff} {xadv}")
    out_txt.write_text("\n".join(txt_lines) + "\n", encoding="utf-8", newline="\n")

    # Independent verification on saved PNG + TXT
    verify_bitmap_font(out_png, out_txt, all_rects)

    return {
        "font_id": font_id,
        "orig_size": (atlas_w, orig_h),
        "new_size": (atlas_w, new_h),
        "baseline_y": baseline_y,
        "orig_count": len(orig_glyphs),
        "ru_count": ru_used,
        "orig_preserved": orig_preserved,
        "total_count": len(glyphs),
    }


def verify_bitmap_font(
    png_path: Path, txt_path: Path, all_rects: List[Tuple[int, int, int, int, int]]
) -> None:
    """Strictly verify output bitmap font PNG + TXT integrity and full Cyrillic + ASCII coverage."""
    im = Image.open(png_path)
    if im.mode != "RGBA":
        raise AssertionError(f"{png_path.name}: mode {im.mode} != RGBA")
    W, H = im.size
    alpha = im.split()[3]
    _, glyphs = load_map_font_txt(txt_path)

    # 1. Verify ALL 66 Cyrillic + 7 Russian punctuation + printable ASCII 33..126 exist & non-empty
    must_have = sorted(set(TARGET_CODEPOINTS + list(range(33, 127))))
    for cp in must_have:
        if cp not in glyphs:
            raise AssertionError(f"{txt_path.name}: missing required cp={cp} ({chr(cp)!r})")
        gx, gy, gw, gh, xoff, yoff, xadv = glyphs[cp]
        if gw <= 0 or gh <= 0 or xadv <= 0:
            raise AssertionError(f"{txt_path.name}: invalid size/adv for cp={cp}: {glyphs[cp]}")
        if gx < 0 or gy < 0 or gx + gw > W or gy + gh > H:
            raise AssertionError(f"{txt_path.name}: OOB rect for cp={cp}: {glyphs[cp]} vs ({W},{H})")
        crop = alpha.crop((gx, gy, gx + gw, gy + gh))
        bb = crop.getbbox()
        if bb is None:
            raise AssertionError(f"{png_path.name}: blank transparent box for cp={cp} ({chr(cp)!r})")
        if bb != (0, 0, gw, gh):
            raise AssertionError(
                f"{png_path.name}: cp={cp} ({chr(cp)!r}) bbox {bb} != tight (0, 0, {gw}, {gh})"
            )

    # 2. Verify space (32) exists with positive xadv
    if 32 not in glyphs or glyphs[32][6] <= 0:
        raise AssertionError(f"{txt_path.name}: missing or zero-advance space (32)")

    # 3. Verify zero overlaps across ALL packed glyphs in the atlas
    sorted_rects = sorted(all_rects, key=lambda r: (r[2], r[1]))
    for i in range(len(sorted_rects)):
        cp1, x1, y1, w1, h1 = sorted_rects[i]
        for j in range(i + 1, len(sorted_rects)):
            cp2, x2, y2, w2, h2 = sorted_rects[j]
            if y2 >= y1 + h1:
                break
            if x1 < x2 + w2 and x2 < x1 + w1 and y1 < y2 + h2 and y2 < y1 + h1:
                raise AssertionError(
                    f"{png_path.name}: overlapping glyphs cp={cp1} and cp={cp2}"
                )


# ---------------------------------------------------------------------------
# Pure-Python TrueType (SFNT) Re-namer & Checksum Builder (Anton-Regular.ttf)
# ---------------------------------------------------------------------------

def _sfnt_table_checksum(raw: bytes) -> int:
    pad = (-len(raw)) % 4
    padded = raw + (b"\x00" * pad)
    total = 0
    for i in range(0, len(padded), 4):
        total = (total + struct.unpack_from(">I", padded, i)[0]) & 0xFFFFFFFF
    return total


def _build_name_table(name_entries: Dict[int, str]) -> bytes:
    """Build a canonical SFNT 'name' table (Format 0) with Mac Roman + Win UTF-16BE records."""
    records: List[Tuple[int, int, int, int, bytes]] = []
    for nid, text in sorted(name_entries.items()):
        # Platform 1 (Macintosh), Encoding 0 (Roman), Language 0 (English)
        mac_bytes = text.encode("ascii", errors="replace")
        records.append((1, 0, 0, nid, mac_bytes))
        # Platform 3 (Windows), Encoding 1 (Unicode BMP), Language 0x0409 (en-US)
        win_bytes = text.encode("utf-16-be")
        records.append((3, 1, 0x0409, nid, win_bytes))

    # OpenType spec requires NameRecords sorted by (platformID, encodingID, languageID, nameID)
    records.sort(key=lambda r: (r[0], r[1], r[2], r[3]))

    string_storage = bytearray()
    record_bytes = bytearray()
    for pid, eid, lid, nid, payload in records:
        soff = len(string_storage)
        string_storage.extend(payload)
        record_bytes.extend(struct.pack(">6H", pid, eid, lid, nid, len(payload), soff))

    string_offset = 6 + len(record_bytes)
    header = struct.pack(">3H", 0, len(records), string_offset)
    return bytes(header + record_bytes + string_storage)


def patch_ttf_as_anton(src_ttf: Path, dst_ttf: Path) -> dict:
    """Rename a Cyrillic-capable TTF to Family='Anton', Subfamily='Regular', Weight=400.

    Matches dcbossrush.dll's exact GDI request: CreateFontW(..., FW_NORMAL=400, ..., L"Anton").
    Strips DSIG, updates name / OS/2 / head tables, and recomputes all SFNT checksums.
    """
    data = src_ttf.read_bytes()
    sfnt_ver, num_tables = struct.unpack_from(">IH", data, 0)
    if sfnt_ver not in (0x00010000, 0x4F54544F):  # TrueType 1.0 or CFF 'OTTO'
        raise ValueError(f"Unsupported SFNT version 0x{sfnt_ver:08X} in {src_ttf}")

    tables: Dict[bytes, bytes] = {}
    for i in range(num_tables):
        tag, _csum, off, length = struct.unpack_from(">4sIII", data, 12 + i * 16)
        tables[tag] = data[off : off + length]

    # Remove digital signature (invalid after modification)
    tables.pop(b"DSIG", None)

    # Extract original copyright/license if present
    orig_copyright = "Copyright (c) Oswald Authors (SIL Open Font License 1.1); Cyrillic Anton bridge for BleachRO-RU"
    if b"name" in tables:
        nt = tables[b"name"]
        _fmt, count, str_off = struct.unpack_from(">3H", nt, 0)
        for i in range(count):
            pid, eid, lid, nid, slen, soff = struct.unpack_from(">6H", nt, 6 + i * 12)
            if pid == 3 and eid == 1 and lid == 0x0409 and nid == 0:
                orig_copyright = nt[str_off + soff : str_off + soff + slen].decode(
                    "utf-16-be", errors="replace"
                )
                break

    # 1. Rewrite 'name' table with exact Anton identity
    tables[b"name"] = _build_name_table(
        {
            0: orig_copyright,
            1: "Anton",
            2: "Regular",
            3: "Anton-Regular-Cyrillic-BleachRO-RU",
            4: "Anton Regular",
            5: "Version 1.000; Cyrillic OFL",
            6: "Anton-Regular",
            13: "SIL Open Font License, 1.1",
        }
    )

    # 2. Patch OS/2 weight=400 (FW_NORMAL) & fsSelection REGULAR bit (matching original Anton-Regular.ttf)
    if b"OS/2" in tables:
        os2 = bytearray(tables[b"OS/2"])
        struct.pack_into(">H", os2, 4, 400)  # usWeightClass = FW_NORMAL (400)
        old_fs = struct.unpack_from(">H", os2, 62)[0]
        # Clear ITALIC (0x01) & BOLD (0x20), set REGULAR (0x40), preserve USE_TYPO_METRICS (0x80) & WWS (0x100)
        new_fs = (old_fs & ~0x0021) | 0x0040
        struct.pack_into(">H", os2, 62, new_fs)
        tables[b"OS/2"] = bytes(os2)

    # 3. Patch head: clear macStyle Bold/Italic bits & zero checkSumAdjustment prior to total sum
    head = bytearray(tables[b"head"])
    struct.pack_into(">I", head, 8, 0)  # checkSumAdjustment = 0 for checksum computation
    old_mac = struct.unpack_from(">H", head, 44)[0]
    struct.pack_into(">H", head, 44, old_mac & ~0x0003)
    tables[b"head"] = bytes(head)

    # 4. Reassemble SFNT container in sorted tag order with valid directory & checksums
    sorted_tags = sorted(tables.keys())
    n = len(sorted_tags)
    entry_selector = int(math.floor(math.log2(n)))
    search_range = (1 << entry_selector) * 16
    range_shift = n * 16 - search_range

    offset = 12 + n * 16
    dir_entries: List[bytes] = []
    body = bytearray()
    head_file_offset = -1

    for tag in sorted_tags:
        raw = tables[tag]
        csum = _sfnt_table_checksum(raw)
        if tag == b"head":
            head_file_offset = offset
        dir_entries.append(struct.pack(">4sIII", tag, csum, offset, len(raw)))
        body.extend(raw)
        pad = (-len(raw)) % 4
        if pad:
            body.extend(b"\x00" * pad)
        offset += len(raw) + pad

    if head_file_offset < 0:
        raise RuntimeError("Missing 'head' table in TTF")

    sfnt_header = struct.pack(">IHHHH", sfnt_ver, n, search_range, entry_selector, range_shift)
    out = bytearray(sfnt_header + b"".join(dir_entries) + body)

    # Compute head.checkSumAdjustment = (0xB1B0AFBA - sum(all uint32 in file)) & 0xFFFFFFFF
    total_sum = _sfnt_table_checksum(bytes(out))
    csum_adj = (0xB1B0AFBA - total_sum) & 0xFFFFFFFF
    struct.pack_into(">I", out, head_file_offset + 8, csum_adj)

    dst_ttf.write_bytes(bytes(out))
    return verify_anton_ttf(dst_ttf)


def parse_ttf_cmap_non_notdef(data: bytes, cmap_off: int) -> Dict[int, int]:
    """Parse Format 4 and Format 12 cmap subtables -> {codepoint: glyph_id} for gid != 0."""
    _ver, nsub = struct.unpack_from(">2H", data, cmap_off)
    mapping: Dict[int, int] = {}
    for i in range(nsub):
        _pid, _eid, sub_rel = struct.unpack_from(">HHI", data, cmap_off + 4 + i * 8)
        sub_off = cmap_off + sub_rel
        sub_fmt = struct.unpack_from(">H", data, sub_off)[0]
        if sub_fmt == 4:
            seg_count = struct.unpack_from(">H", data, sub_off + 6)[0] // 2
            end_base = sub_off + 14
            start_base = end_base + seg_count * 2 + 2
            delta_base = start_base + seg_count * 2
            range_base = delta_base + seg_count * 2
            for s in range(seg_count):
                ec = struct.unpack_from(">H", data, end_base + s * 2)[0]
                sc = struct.unpack_from(">H", data, start_base + s * 2)[0]
                delta = struct.unpack_from(">h", data, delta_base + s * 2)[0]
                ro_pos = range_base + s * 2
                ro = struct.unpack_from(">H", data, ro_pos)[0]
                if ec == 0xFFFF:
                    continue
                for cp in range(sc, ec + 1):
                    if ro == 0:
                        gid = (cp + delta) & 0xFFFF
                    else:
                        gid_off = ro_pos + ro + (cp - sc) * 2
                        gid = struct.unpack_from(">H", data, gid_off)[0]
                        if gid != 0:
                            gid = (gid + delta) & 0xFFFF
                    if gid != 0:
                        mapping[cp] = gid
        elif sub_fmt == 12:
            ngrp = struct.unpack_from(">I", data, sub_off + 12)[0]
            for g in range(ngrp):
                sc, ec, sg = struct.unpack_from(">3I", data, sub_off + 16 + g * 12)
                for k in range(ec - sc + 1):
                    gid = sg + k
                    if gid != 0:
                        mapping[sc + k] = gid
    return mapping


def verify_anton_ttf(ttf_path: Path) -> dict:
    """Verify SFNT checksums, name table ('Anton'), cmap coverage, Pillow rendering, and Win32 GDI."""
    data = ttf_path.read_bytes()
    _ver, num_tables = struct.unpack_from(">IH", data, 0)

    # 1. Check whole-file SFNT checksum
    if _sfnt_table_checksum(data) != 0xB1B0AFBA:
        raise AssertionError(f"{ttf_path.name}: invalid SFNT checkSumAdjustment")

    tables: Dict[bytes, Tuple[int, int, int]] = {}
    for i in range(num_tables):
        tag, csum, off, length = struct.unpack_from(">4sIII", data, 12 + i * 16)
        tables[tag] = (off, length, csum)
        if tag != b"head":
            actual = _sfnt_table_checksum(data[off : off + length])
            if actual != csum:
                raise AssertionError(f"{ttf_path.name}: bad checksum for table {tag!r}")

    # 2. Verify 'name' table
    noff, _nlen, _ = tables[b"name"]
    _fmt, count, str_off = struct.unpack_from(">3H", data, noff)
    win_names: Dict[int, str] = {}
    for i in range(count):
        pid, eid, lid, nid, slen, soff = struct.unpack_from(">6H", data, noff + 6 + i * 12)
        if pid == 3 and eid == 1 and lid == 0x0409:
            win_names[nid] = data[noff + str_off + soff : noff + str_off + soff + slen].decode(
                "utf-16-be"
            )
    if win_names.get(1) != "Anton":
        raise AssertionError(f"{ttf_path.name}: Win family name={win_names.get(1)!r} != 'Anton'")
    if win_names.get(2) != "Regular":
        raise AssertionError(f"{ttf_path.name}: Win subfamily={win_names.get(2)!r} != 'Regular'")

    # 3. Verify cmap has non-.notdef glyph IDs for all 66 Cyrillic + ASCII + Russian punct
    coff, _clen, _ = tables[b"cmap"]
    cmap = parse_ttf_cmap_non_notdef(data, coff)
    required_cps = list(range(32, 127)) + CYRILLIC_CODEPOINTS + EXTRA_PUNCT_CODEPOINTS
    missing = [cp for cp in required_cps if cp not in cmap]
    if missing:
        raise AssertionError(
            f"{ttf_path.name}: missing {len(missing)} required cmap codepoints: "
            f"{[chr(c) for c in missing[:10]]}"
        )

    # 4. Verify Pillow loads it as ('Anton', 'Regular') and renders non-empty Cyrillic
    pil_font = ImageFont.truetype(str(ttf_path), 48)
    if pil_font.getname() != ("Anton", "Regular"):
        raise AssertionError(f"{ttf_path.name}: Pillow getname()={pil_font.getname()} != ('Anton', 'Regular')")
    for cp in CYRILLIC_CODEPOINTS:
        bb = pil_font.getbbox(chr(cp))
        if bb is None or (bb[2] - bb[0]) <= 0 or (bb[3] - bb[1]) <= 0:
            raise AssertionError(f"{ttf_path.name}: Pillow empty bbox for {chr(cp)!r}")

    # 5. Verify native Windows GDI (AddFontMemResourceEx + CreateFontW(..., L"Anton") + GetGlyphIndicesW)
    gdi_verified = False
    if sys.platform == "win32":
        gdi32 = ctypes.windll.gdi32
        gdi32.AddFontMemResourceEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        gdi32.AddFontMemResourceEx.restype = ctypes.c_void_p
        gdi32.RemoveFontMemResourceEx.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.CreateFontW.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.GetTextFaceW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        gdi32.GetGlyphIndicesW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_ushort),
            ctypes.c_uint32,
        ]

        GGI_MARK_NONEXISTING_GLYPHS = 0x0001
        num_added = ctypes.c_uint32(0)
        hmem = gdi32.AddFontMemResourceEx(data, len(data), None, ctypes.byref(num_added))
        if not hmem or num_added.value < 1:
            raise AssertionError(f"{ttf_path.name}: Win32 AddFontMemResourceEx failed")
        try:
            hdc = gdi32.CreateCompatibleDC(None)
            hfont = gdi32.CreateFontW(
                -48, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 0, 0, "Anton"
            )
            if not hfont:
                raise AssertionError(f"{ttf_path.name}: Win32 CreateFontW('Anton') returned NULL")
            old = gdi32.SelectObject(hdc, hfont)
            face_buf = ctypes.create_unicode_buffer(128)
            gdi32.GetTextFaceW(hdc, 128, face_buf)
            if face_buf.value != "Anton":
                raise AssertionError(
                    f"{ttf_path.name}: Win32 GDI resolved face={face_buf.value!r} != 'Anton'"
                )
            test_str = (
                "".join(chr(c) for c in CYRILLIC_CODEPOINTS + EXTRA_PUNCT_CODEPOINTS)
                + "0123456789ABCabc"
            )
            indices = (ctypes.c_ushort * len(test_str))()
            res = gdi32.GetGlyphIndicesW(
                hdc, test_str, len(test_str), indices, GGI_MARK_NONEXISTING_GLYPHS
            )
            if res == 0xFFFFFFFF:
                raise AssertionError(f"{ttf_path.name}: Win32 GetGlyphIndicesW failed")
            bad = [test_str[i] for i in range(len(test_str)) if indices[i] == 0xFFFF]
            gdi32.SelectObject(hdc, old)
            gdi32.DeleteObject(hfont)
            gdi32.DeleteDC(hdc)
            if bad:
                raise AssertionError(f"{ttf_path.name}: Win32 GDI missing glyphs: {bad}")
            gdi_verified = True
        finally:
            gdi32.RemoveFontMemResourceEx(hmem)

    return {
        "file": str(ttf_path),
        "bytes": len(data),
        "family": win_names[1],
        "subfamily": win_names[2],
        "total_mapped_glyphs": len(cmap),
        "cyrillic_ok": len(CYRILLIC_CODEPOINTS),
        "gdi_verified": gdi_verified,
    }


# ---------------------------------------------------------------------------
# Visual Preview Renderer (Bitmap fonts 00..04 + Anton-Regular.ttf)
# ---------------------------------------------------------------------------

def render_bitmap_line(
    canvas: Image.Image,
    x: int,
    baseline_y: int,
    text: str,
    atlas_im: Image.Image,
    glyphs: Dict[int, Tuple[int, int, int, int, int, int, int]],
    scale: float = 1.0,
    color: Tuple[int, int, int] = (245, 245, 250),
) -> int:
    """Render a UTF-8 string using dcbossrush.dll's exact bitmap font metric formula."""
    pen_x = float(x)
    for ch in text:
        cp = ord(ch)
        if cp not in glyphs:
            continue
        gx, gy, gw, gh, xoff, yoff, xadv = glyphs[cp]
        if gw > 0 and gh > 0:
            crop = atlas_im.crop((gx, gy, gx + gw, gy + gh))
            if scale != 1.0:
                sw = max(1, round(gw * scale))
                sh = max(1, round(gh * scale))
                crop = crop.resize((sw, sh), Image.Resampling.LANCZOS)
            # Tint RGB with desired color while preserving exact alpha
            a = crop.split()[3]
            tinted = Image.new("RGBA", crop.size, (*color, 255))
            tinted.putalpha(a)
            dx = round(pen_x + xoff * scale)
            dy = round(baseline_y + yoff * scale)
            canvas.alpha_composite(tinted, (dx, dy))
        pen_x += xadv * scale
    return round(pen_x)


def render_preview(out_dir: Path, preview_path: Path) -> None:
    """Render a comprehensive visual verification sheet of all 5 Cyrillic fonts."""
    W, H = 1600, 1480
    canvas = Image.new("RGBA", (W, H), (16, 18, 26, 255))
    draw = ImageDraw.Draw(canvas)

    # Load all 4 bitmap fonts + Anton TTF
    bfonts = {}
    for fid in FONT_IDS:
        hdr, glyphs = load_map_font_txt(out_dir / f"font_{fid}.txt")
        atlas = Image.open(out_dir / f"font_{fid}.png").convert("RGBA")
        bfonts[fid] = (hdr, glyphs, atlas)

    anton_path = out_dir / "Anton-Regular.ttf"
    anton_lg = ImageFont.truetype(str(anton_path), 54)
    anton_md = ImageFont.truetype(str(anton_path), 27)
    label_font = ImageFont.truetype(str(anton_path), 20)

    # Title banner (Anton-Regular.ttf)
    draw.rectangle((0, 0, W, 195), fill=(28, 22, 38, 255))
    draw.line((0, 195, W, 195), fill=(255, 140, 40, 255), width=3)
    draw.text(
        (28, 12),
        "Anton-Regular.ttf (SIL OFL Oswald-Bold -> GDI Family 'Anton', Weight 400)",
        fill=(255, 180, 90, 255),
        font=label_font,
    )
    draw.text(
        (28, 42),
        "ПРИКЛЮЧЕНИЕ — РЕЖИМЫ БОЯ / НОВЫЙ РЕКОРД №1 «БАНКАЙ»!",
        fill=(255, 255, 255, 255),
        font=anton_lg,
    )
    draw.text(
        (28, 126),
        "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ   абвгдеёжзийклмнопрстуфхцчшщъыьэюя   «»—–№…= 0123456789 ABCabc",
        fill=(220, 232, 255, 255),
        font=anton_md,
    )

    # Sections for each bitmap font (00, 02, 03, 04)
    samples = [
        (
            "00",
            1.0,
            "font_00 (40px Body UI)",
            [
                ("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ  «»—–№…=", (255, 240, 190)),
                ("абвгдеёжзийклмнопрстуфхцчшщъыьэюя  0123456789 ABCabc", (240, 245, 255)),
                ("Съешь же ещё этих мягких французских булок, да выпей чаю! Ёж = 100%", (170, 240, 200)),
                ("Ичиго Куросаки (Синигами): Приём кикон — «Гецугатэнсё» | ОЗ: 1250/1500", (255, 255, 255)),
            ],
        ),
        (
            "02",
            0.55,
            "font_02 (80px Heading, rendered @ 0.55x)",
            [
                ("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ  «»—–№…=", (255, 240, 190)),
                ("абвгдеёжзийклмнопрстуфхцчшщъыьэюя  0123456789 ABCabc", (240, 245, 255)),
                ("Съешь же ещё этих мягких французских булок, да выпей чаю!", (170, 240, 200)),
                ("Второе пробуждение: Тэнса Дзангэцу — Сэйрэйтэй №4 (Ур. 10)", (255, 255, 255)),
            ],
        ),
        (
            "03",
            1.0,
            "font_03 (40px Condensed UI)",
            [
                ("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ  «»—–№…=", (255, 240, 190)),
                ("абвгдеёжзийклмнопрстуфхцчшщъыьэюя  0123456789 ABCabc", (240, 245, 255)),
                ("Съешь же ещё этих мягких французских булок, да выпей чаю! Ёж = 100%", (170, 240, 200)),
                ("Духовная энергия +50% | Мгновенный шаг | Талисман союзника: Урахара", (255, 255, 255)),
            ],
        ),
        (
            "04",
            0.55,
            "font_04 (80px Bold Display, rendered @ 0.55x)",
            [
                ("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ  «»—–№…=", (255, 240, 190)),
                ("абвгдеёжзийклмнопрстуфхцчшщъыьэюя  0123456789 ABCabc", (240, 245, 255)),
                ("Съешь же ещё этих мягких французских булок, да выпей чаю!", (170, 240, 200)),
                ("СВОБОДНЫЙ МАТЧ / ВЫЖИВАНИЕ — КОМПЬЮТЕР УР. X (ЯХВЕ)", (255, 255, 255)),
            ],
        ),
    ]

    y = 215
    for fid, scale, title, lines in samples:
        hdr, glyphs, atlas = bfonts[fid]
        draw.rectangle((16, y, W - 16, y + 298), fill=(24, 28, 40, 255), outline=(65, 75, 105, 255))
        draw.text(
            (32, y + 8),
            f"{title}  [{hdr} | atlas {atlas.size[0]}x{atlas.size[1]} | {len(glyphs)} glyphs]",
            fill=(140, 200, 255, 255),
            font=label_font,
        )
        line_y = y + 82
        for text, col in lines:
            # Draw subtle baseline guide so any vertical misalignment is immediately visible!
            draw.line((32, line_y, W - 32, line_y), fill=(55, 62, 85, 255), width=1)
            render_bitmap_line(canvas, 34, line_y, text, atlas, glyphs, scale=scale, color=col)
            line_y += 58
        y += 314

    preview_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(preview_path, format="PNG")


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------

def resolve_anton_source(cli_src: Optional[Path], project_dir: Path, out_dir: Path) -> Path:
    candidates = []
    if cli_src:
        candidates.append(cli_src)
    candidates.append(project_dir / "assets" / "sources" / "Oswald-Bold.ttf")
    # If already built with Cyrillic, allow idempotent re-verification/re-patch
    existing_out = out_dir / "Anton-Regular.ttf"
    if existing_out.exists():
        candidates.append(existing_out)
    candidates.append(Path(r"C:\Windows\Fonts\impact.ttf"))
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError("No Cyrillic TTF source found for Anton-Regular.ttf")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Cyrillic fonts for BLEACH Rebirth of Souls RU")
    parser.add_argument("--game-dir", type=Path, default=DEFAULT_GAME_DIR, help="Read-only game root")
    parser.add_argument("--project-dir", type=Path, default=DEFAULT_PROJECT_DIR, help="BleachRO-RU root")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output dir (default: <project>/assets/fonts)")
    parser.add_argument("--anton-src", type=Path, default=None, help="Source Cyrillic TTF for Anton-Regular.ttf")
    parser.add_argument("--preview", type=Path, default=None, help="Optional PNG preview output path")
    args = parser.parse_args()

    out_dir = args.out_dir or (args.project_dir / "assets" / "fonts")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Safety assertion: NEVER write into the game directory
    if str(out_dir.resolve()).lower().startswith(str(args.game_dir.resolve()).lower()):
        raise RuntimeError(f"Refusing to write inside game directory: {out_dir}")

    print("=== Building Cyrillic Bitmap Fonts (font_00, font_02, font_03, font_04) ===")
    for fid in FONT_IDS:
        info = build_bitmap_font(fid, args.game_dir, out_dir)
        print(
            f"  font_{fid}: {info['orig_size'][0]}x{info['orig_size'][1]} -> "
            f"{info['new_size'][0]}x{info['new_size'][1]} | "
            f"ru_baseline={info['baseline_y']} | "
            f"glyphs={info['total_count']} (ru_RU={info['ru_count']}, preserved_orig={info['orig_preserved']}) [OK]"
        )

    print("=== Building Cyrillic Anton-Regular.ttf ===")
    anton_src = resolve_anton_source(args.anton_src, args.project_dir, out_dir)
    anton_dst = out_dir / "Anton-Regular.ttf"
    ttf_info = patch_ttf_as_anton(anton_src, anton_dst)
    print(
        f"  Anton-Regular.ttf <- {anton_src.name}: {ttf_info['bytes']} B | "
        f"family={ttf_info['family']!r} ({ttf_info['subfamily']!r}) | "
        f"cmap={ttf_info['total_mapped_glyphs']} glyphs (cyr={ttf_info['cyrillic_ok']}/66) | "
        f"Win32 GDI verified={ttf_info['gdi_verified']} [OK]"
    )

    if args.preview:
        render_preview(out_dir, args.preview)
        print(f"=== Preview rendered -> {args.preview} ===")

    print("ALL FONTS BUILT AND VERIFIED SUCCESSFULLY.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
