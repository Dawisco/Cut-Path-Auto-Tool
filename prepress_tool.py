"""
Cut Path & Rich Black Prepress Batch Engine (Stage 1)
---------------------------------------------------
Features:
  1. Multi-page scanning & clean single-page splitting (Front/Back, Separate
     Prints, Alternating Front/Back pairs) with Illustrator /PieceInfo removal
     and unreferenced XObject/resource pruning.
  2. Enhanced crop mark, stacked white knockout, and /All registration mark
     detection & removal.
  3. 3-Tier automatic trim resolution:
       Tier 1: Crop marks
       Tier 2: Valid TrimBox strictly smaller than MediaBox
       Tier 3: Artboard-only fallback (user W x H, Auto-Match Orientation,
               9-point placement anchor, smaller-artboard guardrail)
  4. Dieline safety net & spot cut-path standardization:
       - Skips & flags custom/curved/non-matching dielines to needs_review.txt
       - Standardizes matching spot-color stroked rectangles to the user's
         cut path specification and flags the output for verification.
  5. Lossless Rich Black vector/text conversion (preserving K/gray/spot tones).
  6. Top-level PDF OCG 'cut' layer + exact configured bleed boxes.
"""

import os
import re
import sys
import json
import math
import time
import datetime
from concurrent.futures import ProcessPoolExecutor, as_completed

import pikepdf

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
EXAMPLE_CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.example.json")

ANCHOR_NAMES = (
    "top_left", "top_center", "top_right",
    "middle_left", "center", "middle_right",
    "bottom_left", "bottom_center", "bottom_right",
)


def load_config(path=DEFAULT_CONFIG_PATH):
    target = path
    if not os.path.isfile(target) and os.path.isfile(EXAMPLE_CONFIG_PATH):
        target = EXAMPLE_CONFIG_PATH
    with open(target, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg, path=DEFAULT_CONFIG_PATH):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ---------------------------------------------------------------------------
# Scanning & Output Naming
# ---------------------------------------------------------------------------

def collect_input_paths(input_paths, include_subfolders=False, exclude_dir=None):
    """
    Collects .pdf files from folders or explicit file paths.
    Returns (list_of_(full_path, rel_dir), first_dir).
    When `include_subfolders` is True, walks recursively while skipping `exclude_dir`.
    """
    pdfs = []
    seen = set()
    first_dir = None
    excl_norm = os.path.normcase(os.path.abspath(exclude_dir)) if exclude_dir else None

    for raw in input_paths:
        arg = raw.strip().strip('"')
        if not arg:
            continue
        if os.path.isdir(arg):
            first_dir = first_dir or arg
            if include_subfolders:
                for dirpath, dirnames, filenames in os.walk(arg):
                    dirnames[:] = sorted(
                        d for d in dirnames
                        if not excl_norm or os.path.normcase(os.path.abspath(os.path.join(dirpath, d))) != excl_norm
                    )
                    rel = os.path.relpath(dirpath, arg)
                    rel_dir = "" if rel == "." else rel
                    for name in sorted(filenames):
                        if name.lower().endswith(".pdf"):
                            full = os.path.join(dirpath, name)
                            norm = os.path.normcase(os.path.abspath(full))
                            if norm not in seen and os.path.isfile(full):
                                seen.add(norm)
                                pdfs.append((full, rel_dir))
            else:
                for name in sorted(os.listdir(arg)):
                    if name.lower().endswith(".pdf"):
                        full = os.path.join(arg, name)
                        norm = os.path.normcase(os.path.abspath(full))
                        if norm not in seen and os.path.isfile(full):
                            seen.add(norm)
                            pdfs.append((full, ""))
        elif os.path.isfile(arg) and arg.lower().endswith(".pdf"):
            first_dir = first_dir or os.path.dirname(arg)
            norm = os.path.normcase(os.path.abspath(arg))
            if norm not in seen:
                seen.add(norm)
                pdfs.append((arg, ""))

    return pdfs, first_dir


def scan_input_pdfs(input_paths, include_subfolders=False, exclude_dir=None):
    """Returns metadata for each input PDF, including page count and relative folder."""
    pdfs, first_dir = collect_input_paths(
        input_paths, include_subfolders=include_subfolders, exclude_dir=exclude_dir
    )
    items = []
    for path, rel_dir in pdfs:
        name = os.path.basename(path)
        rel_path = os.path.join(rel_dir, name) if rel_dir else name
        info = {
            "path": path,
            "name": name,
            "rel_dir": rel_dir,
            "rel_path": rel_path,
            "pages": 1,
            "scan_error": "",
        }
        try:
            with pikepdf.open(path) as pdf:
                info["pages"] = len(pdf.pages)
        except Exception as e:
            info["scan_error"] = str(e)
        items.append(info)
    return items, first_dir


def resolve_output_dir(input_dir, explicit_output_dir, cfg):
    out = (explicit_output_dir or "").strip().strip('"')
    if out:
        return out
    sub = (cfg.get("default_output_subfolder") or "Edited").strip() or "Edited"
    return os.path.join(input_dir, sub)


def apply_text_replacements(stem, replace_rules):
    """
    Applies a list of (find_str, with_str) rules sequentially (exact case) to `stem`.
    If '*' appears in `find_str`, '*' acts as a wildcard matching any text.
    """
    if not replace_rules:
        return stem
    for rule in replace_rules:
        if isinstance(rule, dict):
            find_str = rule.get("find", "")
            with_str = rule.get("with", "")
        else:
            find_str, with_str = rule[0], rule[1]
        if not find_str:
            continue
        if "*" not in find_str:
            stem = stem.replace(find_str, with_str)
        else:
            collapsed = re.sub(r"\*+", "*", find_str)
            if collapsed == "*":
                pattern = r"^.*$"
            else:
                parts = collapsed.split("*")
                pat = ".*?".join(re.escape(p) for p in parts)
                if collapsed.startswith("*"):
                    pat = "^" + pat
                if collapsed.endswith("*"):
                    pat = (pat[:-3] + ".*$") if pat.endswith(".*?") else (pat + "$")
                pattern = pat
            stem = re.sub(pattern, lambda _m: with_str, stem)
    return stem


def build_output_filename(
    stem,
    prefix="",
    suffix="",
    fb_tag="",
    page_num=None,
    replace_rules=None,
    replace_find="",
    replace_with="",
):
    """
    Applies sequential exact-case/wildcard replacements on `stem` first, then builds:
    [Prefix][ModifiedFileName][Front/Back][Suffix][PageTag].pdf
    """
    if replace_rules:
        stem = apply_text_replacements(stem, replace_rules)
    elif replace_find:
        stem = apply_text_replacements(stem, [(replace_find, replace_with)])
    page_tag = f"_{page_num}" if page_num is not None else ""
    return f"{prefix}{stem}{fb_tag}{suffix}{page_tag}.pdf"


def expand_page_plan(num_pages, mode):
    """
    Returns list of (page_idx, fb_tag, page_num) for a PDF given multi-page mode.
    Modes: 'single', 'separate', 'front_back', 'alt_front_back', 'skip'
    """
    if num_pages <= 1:
        return [(0, "", None)]
    if mode == "skip":
        return []
    if mode == "front_back":
        if num_pages == 2:
            return [(0, "_FRONT", None), (1, "_BACK", None)]
        # Fallback if >2 pages somehow assigned front_back
        plan = []
        for i in range(num_pages):
            fb = "_FRONT" if i % 2 == 0 else "_BACK"
            pair = (i // 2) + 1
            plan.append((i, fb, pair))
        return plan
    if mode == "alt_front_back":
        plan = []
        for i in range(num_pages):
            fb = "_FRONT" if i % 2 == 0 else "_BACK"
            pair = (i // 2) + 1
            plan.append((i, fb, pair))
        return plan
    # Default: 'separate' -> _1, _2, _3 ...
    return [(i, "", i + 1) for i in range(num_pages)]


# ---------------------------------------------------------------------------
# Color Classification Helpers
# ---------------------------------------------------------------------------

def is_black_spot_name(name_str):
    clean = name_str.lstrip("/").strip().lower()
    return clean in ("black", "rich black", "richblack", "k", "process black")


def is_registration_spot_name(name_str):
    clean = name_str.lstrip("/").strip().lower()
    return clean in ("all", "registration")


def tokenize_name(text):
    """Splits identifiers on punctuation and camelCase for safe keyword matching."""
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text))
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)?", s.lower())
    return set(tokens)


def name_matches_dieline_keywords(name_str, keywords):
    clean = name_str.lstrip("/").strip().lower()
    tokens = tokenize_name(clean)
    for kw in keywords:
        kw_low = kw.strip().lower()
        if not kw_low:
            continue
        if kw_low in tokens or clean == kw_low:
            return True
    return False


def classify_cmyk(c, m, y, k, rb_cfg):
    eps = 0.002
    if c <= eps and m <= eps and y <= eps and k <= eps:
        return None  # pure white

    if c <= eps and m <= eps and y <= eps:
        if k >= 0.995:
            return 1.0
        if rb_cfg.get("convert_k_tones", True) and (k * 100.0) >= rb_cfg.get("min_tone_percent", 1.0):
            return round(k, 4)
        return None

    chroma = max(c, m, y) - min(c, m, y)
    if chroma > rb_cfg.get("near_black_cmyk_max_chroma", 0.25):
        return None

    r = (1.0 - c) * (1.0 - k)
    g = (1.0 - m) * (1.0 - k)
    b = (1.0 - y) * (1.0 - k)
    if max(r, g, b) <= rb_cfg.get("near_black_max_luminance", 0.14):
        return 1.0
    return None


def classify_gray(gray, rb_cfg):
    if gray >= 0.998:
        return None
    if gray <= 0.005:
        return 1.0
    if rb_cfg.get("convert_k_tones", True):
        pct = (1.0 - gray) * 100.0
        if pct >= rb_cfg.get("min_tone_percent", 1.0):
            return round(1.0 - gray, 4)
    return None


def classify_rgb(r, g, b, rb_cfg):
    chroma = max(r, g, b) - min(r, g, b)
    if chroma > rb_cfg.get("near_black_rgb_max_chroma", 0.08):
        return None
    if max(r, g, b) <= rb_cfg.get("near_black_rgb_max_channel", 0.15):
        return 1.0
    return None


# ---------------------------------------------------------------------------
# Geometry & Path Parsing Helpers
# ---------------------------------------------------------------------------

def mat_mul(m1, m2):
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def apply_ctm(ctm, x, y):
    a, b, c, d, e, f = ctm
    return (a * x + c * y + e, b * x + d * y + f)


def get_colorspace_info(cs_name, resources):
    if cs_name in ("/DeviceGray", "/DeviceRGB", "/DeviceCMYK"):
        return (cs_name, None)
    cs_dict = resources.get("/ColorSpace", {}) if resources else {}
    if cs_name in cs_dict:
        cs_obj = cs_dict[cs_name]
        if isinstance(cs_obj, pikepdf.Array) and len(cs_obj) >= 2:
            kind = str(cs_obj[0])
            if kind == "/Separation":
                return ("/Separation", str(cs_obj[1]))
            if kind == "/ICCBased":
                try:
                    return ("/ICCBased", int(cs_obj[1].get("/N", 0)))
                except Exception:
                    return ("/ICCBased", 0)
    return (cs_name, None)


def is_white_color(op_type, cs_info, vals):
    """Returns True if the active color is pure white."""
    eps = 0.01
    kind, meta = cs_info
    if kind == "/DeviceGray" and len(vals) == 1:
        return vals[0] >= 1.0 - eps
    if kind == "/DeviceCMYK" and len(vals) == 4:
        return all(v <= eps for v in vals)
    if kind == "/DeviceRGB" and len(vals) == 3:
        return all(v >= 1.0 - eps for v in vals)
    if kind == "/ICCBased":
        if meta == 1 and len(vals) == 1:
            return vals[0] >= 1.0 - eps
        if meta == 4 and len(vals) == 4:
            return all(v <= eps for v in vals)
        if meta == 3 and len(vals) == 3:
            return all(v >= 1.0 - eps for v in vals)
    if kind == "/Separation" and meta and is_registration_spot_name(meta) and len(vals) == 1:
        try:
            return float(vals[0]) <= eps
        except Exception:
            return False
    return False


def parse_rect_from_subpaths(subpaths):
    """
    If `subpaths` represents a single axis-aligned rectangle (either via `re`
    or 4 straight H/V segments forming a closed box), returns [x0, y0, x1, y1].
    Otherwise returns None.
    """
    if len(subpaths) != 1:
        return None
    sp = subpaths[0]
    if sp["type"] == "re":
        x0, y0, x1, y1 = sp["rect"]
        if (x1 - x0) > 1.0 and (y1 - y0) > 1.0:
            return [x0, y0, x1, y1]
        return None

    segs = sp.get("segs", [])
    if sp.get("has_curves"):
        return None
    # Allow 4 segments (closed with h or explicit 4th side), or 5 if duplicate zero-len
    clean_segs = [s for s in segs if math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) > 0.05]
    if len(clean_segs) != 4:
        return None

    xs = []
    ys = []
    h_count = 0
    v_count = 0
    for (x1, y1), (x2, y2) in clean_segs:
        xs.extend([x1, x2])
        ys.extend([y1, y2])
        dx = abs(x2 - x1)
        dy = abs(y2 - y1)
        if dy <= 0.4 and dx > 1.0:
            h_count += 1
        elif dx <= 0.4 and dy > 1.0:
            v_count += 1
        else:
            return None

    if h_count != 2 or v_count != 2:
        return None

    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    # Check that all 4 corners lie on (x0/x1, y0/y1) within 0.5 pt
    for x in xs:
        if min(abs(x - x0), abs(x - x1)) > 0.5:
            return None
    for y in ys:
        if min(abs(y - y0), abs(y - y1)) > 0.5:
            return None
    return [x0, y0, x1, y1]


def extract_paths_from_stream(cmds, resources):
    """
    Walks a parsed content stream and extracts every painted path record:
      {
        start_idx, end_idx, op, bbox, rect_box (or None),
        has_curves, segs_hv, eff_width,
        stroke_cs, stroke_cs_info, stroke_vals,
        fill_cs, fill_cs_info, fill_vals,
      }
    """
    ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    line_width = 1.0
    fill_cs = "/DeviceGray"
    stroke_cs = "/DeviceGray"
    fill_vals = (0.0,)
    stroke_vals = (0.0,)
    stack = []

    paths = []
    path_start = None
    subpaths = []
    cur_sp = None
    cur_pt = None
    start_pt = None

    def flush_subpath(close=False):
        nonlocal cur_sp, cur_pt
        if cur_sp is not None:
            if close and cur_pt is not None and start_pt is not None:
                if math.hypot(cur_pt[0] - start_pt[0], cur_pt[1] - start_pt[1]) > 0.05:
                    cur_sp["segs"].append((cur_pt, start_pt))
                    cur_sp["pts"].append(start_pt)
            subpaths.append(cur_sp)
            cur_sp = None

    def reset_path():
        nonlocal path_start, subpaths, cur_sp, cur_pt, start_pt
        path_start = None
        subpaths = []
        cur_sp = None
        cur_pt = None
        start_pt = None

    for idx, (ops, op) in enumerate(cmds):
        s = str(op)
        if s == "q":
            stack.append((ctm, line_width, fill_cs, stroke_cs, fill_vals, stroke_vals))
        elif s == "Q":
            if stack:
                ctm, line_width, fill_cs, stroke_cs, fill_vals, stroke_vals = stack.pop()
        elif s == "cm" and len(ops) == 6:
            ctm = mat_mul(tuple(float(v) for v in ops), ctm)
        elif s == "w" and len(ops) == 1:
            line_width = float(ops[0])
        elif s == "cs" and len(ops) == 1:
            fill_cs = str(ops[0])
        elif s == "CS" and len(ops) == 1:
            stroke_cs = str(ops[0])
        elif s == "g" and len(ops) == 1:
            fill_cs = "/DeviceGray"
            fill_vals = (float(ops[0]),)
        elif s == "G" and len(ops) == 1:
            stroke_cs = "/DeviceGray"
            stroke_vals = (float(ops[0]),)
        elif s == "rg" and len(ops) == 3:
            fill_cs = "/DeviceRGB"
            fill_vals = tuple(float(v) for v in ops)
        elif s == "RG" and len(ops) == 3:
            stroke_cs = "/DeviceRGB"
            stroke_vals = tuple(float(v) for v in ops)
        elif s == "k" and len(ops) == 4:
            fill_cs = "/DeviceCMYK"
            fill_vals = tuple(float(v) for v in ops)
        elif s == "K" and len(ops) == 4:
            stroke_cs = "/DeviceCMYK"
            stroke_vals = tuple(float(v) for v in ops)
        elif s in ("sc", "scn"):
            fill_vals = tuple(float(v) if isinstance(v, (int, float)) or hasattr(v, "as_tuple") else str(v) for v in ops)
        elif s in ("SC", "SCN"):
            stroke_vals = tuple(float(v) if isinstance(v, (int, float)) or hasattr(v, "as_tuple") else str(v) for v in ops)
        elif s == "m" and len(ops) == 2:
            if path_start is None:
                path_start = idx
            else:
                flush_subpath(close=False)
            pt = apply_ctm(ctm, float(ops[0]), float(ops[1]))
            cur_pt = pt
            start_pt = pt
            cur_sp = {"type": "poly", "segs": [], "pts": [pt], "has_curves": False}
        elif s == "l" and len(ops) == 2 and cur_sp is not None and cur_pt is not None:
            nxt = apply_ctm(ctm, float(ops[0]), float(ops[1]))
            cur_sp["segs"].append((cur_pt, nxt))
            cur_sp["pts"].append(nxt)
            cur_pt = nxt
        elif s in ("c", "v", "y") and cur_sp is not None:
            cur_sp["has_curves"] = True
            nums = [float(v) for v in ops]
            pts_raw = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
            for px, py in pts_raw:
                tpt = apply_ctm(ctm, px, py)
                cur_sp["pts"].append(tpt)
                cur_pt = tpt
        elif s == "h":
            flush_subpath(close=True)
        elif s == "re" and len(ops) == 4:
            if path_start is None:
                path_start = idx
            else:
                flush_subpath(close=False)
            rx, ry, rw, rh = [float(v) for v in ops]
            c1 = apply_ctm(ctm, rx, ry)
            c2 = apply_ctm(ctm, rx + rw, ry)
            c3 = apply_ctm(ctm, rx + rw, ry + rh)
            c4 = apply_ctm(ctm, rx, ry + rh)
            pts = [c1, c2, c3, c4]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            # Check axis-aligned
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            subpaths.append({
                "type": "re",
                "rect": [x0, y0, x1, y1],
                "pts": pts,
                "segs": [(c1, c2), (c2, c3), (c3, c4), (c4, c1)],
                "has_curves": False,
            })
            cur_sp = None
            cur_pt = c1
            start_pt = c1
        elif s in ("S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n"):
            if s in ("s", "b", "b*"):
                flush_subpath(close=True)
            else:
                flush_subpath(close=False)

            if path_start is not None and subpaths and s != "n":
                all_pts = []
                any_curves = False
                for sp in subpaths:
                    all_pts.extend(sp["pts"])
                    if sp["has_curves"]:
                        any_curves = True
                if all_pts:
                    xs = [p[0] for p in all_pts]
                    ys = [p[1] for p in all_pts]
                    bbox = [min(xs), min(ys), max(xs), max(ys)]
                    scale = math.hypot(ctm[0], ctm[1])
                    eff_w = line_width * (scale if scale > 0 else 1.0)
                    paths.append({
                        "start_idx": path_start,
                        "end_idx": idx,
                        "op": s,
                        "is_stroke": s in ("S", "s", "B", "B*", "b", "b*"),
                        "is_fill": s in ("f", "F", "f*", "B", "B*", "b", "b*"),
                        "bbox": bbox,
                        "rect_box": parse_rect_from_subpaths(subpaths),
                        "subpaths": subpaths,
                        "has_curves": any_curves,
                        "eff_width": eff_w,
                        "stroke_cs": stroke_cs,
                        "stroke_cs_info": get_colorspace_info(stroke_cs, resources),
                        "stroke_vals": stroke_vals,
                        "fill_cs": fill_cs,
                        "fill_cs_info": get_colorspace_info(fill_cs, resources),
                        "fill_vals": fill_vals,
                    })
            reset_path()

    return paths


# ---------------------------------------------------------------------------
# Crop Marks, Knockout Strokes & Registration Marks Removal
# ---------------------------------------------------------------------------

def detect_and_strip_crop_marks(cmds, resources, mediabox):
    """
    Detects corner crop marks, determines trim [tx0, ty0, tx1, ty1], and removes:
      - The corner crop mark strokes
      - Any stacked white knockout backing strokes aligned to trim outside trim interior
      - Any /Separation /All (Registration) paths lying completely outside trim interior
    """
    mb_x0, mb_y0, mb_x1, mb_y1 = mediabox
    mb_w = mb_x1 - mb_x0
    mb_h = mb_y1 - mb_y0

    paths = extract_paths_from_stream(cmds, resources)
    candidates = []

    for p_idx, p in enumerate(paths):
        if not p["is_stroke"] or p["is_fill"] or p["has_curves"]:
            continue
        if p["eff_width"] > 1.5:
            continue
        hv_segs = []
        valid = True
        for sp in p["subpaths"]:
            if sp["type"] == "re" or not sp["segs"]:
                valid = False
                break
            for (x1, y1), (x2, y2) in sp["segs"]:
                dx = abs(x2 - x1)
                dy = abs(y2 - y1)
                length = math.hypot(dx, dy)
                if not (3.5 <= length <= 54.0):
                    valid = False
                    break
                if dy <= 0.35 and dx >= 3.5:
                    hv_segs.append(("H", min(x1, x2), max(x1, x2), (y1 + y2) / 2.0))
                elif dx <= 0.35 and dy >= 3.5:
                    hv_segs.append(("V", min(y1, y2), max(y1, y2), (x1 + x2) / 2.0))
                else:
                    valid = False
                    break
            if not valid:
                break
        if valid and hv_segs:
            candidates.append((p_idx, hv_segs))

    if not candidates:
        return None, cmds, 0

    h_lines = []
    v_lines = []
    for ci, (_, segs) in enumerate(candidates):
        for kind, a, b, pos in segs:
            if kind == "H":
                h_lines.append((pos, a, b, ci))
            else:
                v_lines.append((pos, a, b, ci))

    def cluster_coords(items):
        clusters = []
        for pos, a, b, ci in sorted(items, key=lambda t: t[0]):
            placed = False
            for cl in clusters:
                if abs(cl["pos"] - pos) <= 0.6:
                    cl["items"].append((pos, a, b, ci))
                    cl["pos"] = sum(t[0] for t in cl["items"]) / len(cl["items"])
                    placed = True
                    break
            if not placed:
                clusters.append({"pos": pos, "items": [(pos, a, b, ci)]})
        return clusters

    mid_x = (mb_x0 + mb_x1) / 2.0
    mid_y = (mb_y0 + mb_y1) / 2.0

    valid_y = [
        cl for cl in cluster_coords(h_lines)
        if any(t[2] < mid_x for t in cl["items"]) and any(t[1] > mid_x for t in cl["items"])
    ]
    valid_x = [
        cl for cl in cluster_coords(v_lines)
        if any(t[2] < mid_y for t in cl["items"]) and any(t[1] > mid_y for t in cl["items"])
    ]

    if len(valid_y) < 2 or len(valid_x) < 2:
        return None, cmds, 0

    y_bot_cl = min(valid_y, key=lambda c: c["pos"])
    y_top_cl = max(valid_y, key=lambda c: c["pos"])
    x_left_cl = min(valid_x, key=lambda c: c["pos"])
    x_right_cl = max(valid_x, key=lambda c: c["pos"])

    tx0 = round(x_left_cl["pos"], 4)
    ty0 = round(y_bot_cl["pos"], 4)
    tx1 = round(x_right_cl["pos"], 4)
    ty1 = round(y_top_cl["pos"], 4)

    if (tx1 - tx0) < mb_w * 0.3 or (ty1 - ty0) < mb_h * 0.3:
        return None, cmds, 0
    if not (mb_x0 < tx0 < tx1 < mb_x1 and mb_y0 < ty0 < ty1 < mb_y1):
        return None, cmds, 0

    crop_path_indices = set()
    matched_segment_count = 0
    for cl in (y_bot_cl, y_top_cl):
        for pos, a, b, ci in cl["items"]:
            if b <= tx0 + 1.0 or a >= tx1 - 1.0:
                crop_path_indices.add(candidates[ci][0])
                matched_segment_count += 1
    for cl in (x_left_cl, x_right_cl):
        for pos, a, b, ci in cl["items"]:
            if b <= ty0 + 1.0 or a >= ty1 - 1.0:
                crop_path_indices.add(candidates[ci][0])
                matched_segment_count += 1

    if matched_segment_count < 4:
        return None, cmds, 0

    # Also remove stacked white knockout strokes and /All registration marks outside trim interior
    def outside_trim_interior(bbox):
        bx0, by0, bx1, by1 = bbox
        return bx1 <= tx0 + 0.5 or bx0 >= tx1 - 0.5 or by1 <= ty0 + 0.5 or by0 >= ty1 - 0.5

    def path_aligns_with_trim_marks(p):
        if p["has_curves"] or not p["subpaths"]:
            return False
        seg_count = 0
        for sp in p["subpaths"]:
            if sp["type"] == "re" or not sp["segs"]:
                return False
            for (x1, y1), (x2, y2) in sp["segs"]:
                seg_count += 1
                dx = abs(x2 - x1)
                dy = abs(y2 - y1)
                length = math.hypot(dx, dy)
                if not (3.5 <= length <= 60.0):
                    return False
                sb = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
                if not outside_trim_interior(sb):
                    return False
                if dy <= 0.35:
                    ymid = (y1 + y2) / 2.0
                    if not (abs(ymid - ty0) <= 1.5 or abs(ymid - ty1) <= 1.5):
                        return False
                elif dx <= 0.35:
                    xmid = (x1 + x2) / 2.0
                    if not (abs(xmid - tx0) <= 1.5 or abs(xmid - tx1) <= 1.5):
                        return False
                else:
                    return False
        return seg_count > 0

    remove_path_indices = set(crop_path_indices)
    for p_idx, p in enumerate(paths):
        if p_idx in remove_path_indices:
            continue
        # Stacked white knockout stroke (single or compound multi-subpath)
        if p["is_stroke"] and not p["is_fill"] and p["eff_width"] <= 4.5:
            if is_white_color("stroke", p["stroke_cs_info"], p["stroke_vals"]) and path_aligns_with_trim_marks(p):
                remove_path_indices.add(p_idx)
                continue
        # Registration (/All) stroke or fill completely outside trim interior
        if outside_trim_interior(p["bbox"]):
            s_kind, s_meta = p["stroke_cs_info"]
            f_kind, f_meta = p["fill_cs_info"]
            is_reg = (
                (p["is_stroke"] and s_kind == "/Separation" and s_meta and is_registration_spot_name(s_meta)) or
                (p["is_fill"] and f_kind == "/Separation" and f_meta and is_registration_spot_name(f_meta))
            )
            if is_reg:
                remove_path_indices.add(p_idx)

    skip_indices = set()
    for p_idx in remove_path_indices:
        p = paths[p_idx]
        for k in range(p["start_idx"], p["end_idx"] + 1):
            skip_indices.add(k)

    filtered_cmds = [cmd for i, cmd in enumerate(cmds) if i not in skip_indices]
    return [tx0, ty0, tx1, ty1], filtered_cmds, len(remove_path_indices)


# ---------------------------------------------------------------------------
# Dieline Safety Net & Matching Spot-Rectangle Standardization
# ---------------------------------------------------------------------------

DEFAULT_SIZE_TOLERANCE_IN = 0.03125

SCALE_HINT_RATIOS = (
    (0.5, "50% / 1:2"),
    (0.25, "25% / 1:4"),
    (0.2, "20% / 1:5"),
    (0.1, "10% / 1:10"),
    (0.125, "12.5% / 1:8"),
    (2.0, "200% / 2:1"),
)


def rect_matches(r1, r2, tol=1.5):
    return all(abs(a - b) <= tol for a, b in zip(r1, r2))


def dims_match(rect, w_pt, h_pt, auto_orient=True, tol=1.5):
    rw = rect[2] - rect[0]
    rh = rect[3] - rect[1]
    if abs(rw - w_pt) <= tol and abs(rh - h_pt) <= tol:
        return True
    if auto_orient and abs(rw - h_pt) <= tol and abs(rh - w_pt) <= tol:
        return True
    return False


def format_size_in(w_in, h_in):
    return f'{w_in:.2f}" x {h_in:.2f}"'


def check_expected_size(w_in, h_in, expected_cfg, bleed_in=0.25):
    """
    Validates resolved finished trim dimensions (w_in x h_in) against configured
    expected sizes using tolerance (default 1/32" = 0.03125").
    Returns (matched: bool, reason: str, hint: str).
    """
    sizes = (expected_cfg or {}).get("sizes") or []
    if not sizes:
        return True, "", ""

    allow_rotated = bool(expected_cfg.get("allow_rotated", True))
    tol = float(expected_cfg.get("tolerance_inches", DEFAULT_SIZE_TOLERANCE_IN))

    for ew, eh in sizes:
        if abs(w_in - ew) <= tol and abs(h_in - eh) <= tol:
            return True, "", ""
        if allow_rotated and abs(w_in - eh) <= tol and abs(h_in - ew) <= tol:
            return True, "", ""

    hint = ""
    candidates = []
    for ew, eh in sizes:
        candidates.append((ew, eh))
        if allow_rotated and abs(ew - eh) > 1e-6:
            candidates.append((eh, ew))

    # 1. Exact common scale ratio hint (e.g., 10% / 1:10, 50% / 1:2)
    for ew, eh in candidates:
        for ratio, label in SCALE_HINT_RATIOS:
            if abs(w_in - ew * ratio) <= tol and abs(h_in - eh * ratio) <= tol:
                hint = f'exact {label} scale of {ew:g}" x {eh:g}"'
                break
        if hint:
            break

    # 2. Bleed accidentally baked into trim size (+2*bleed on both W & H)
    if not hint and bleed_in > 0:
        for ew, eh in candidates:
            if abs((w_in - ew) - 2.0 * bleed_in) <= tol and abs((h_in - eh) - 2.0 * bleed_in) <= tol:
                hint = f'looks like {bleed_in:g}" bleed included in trim (+{2.0 * bleed_in:g}" W/H)'
                break

    # 3. 90-degree rotated match when Allow rotated is OFF
    if not hint and not allow_rotated:
        for ew, eh in sizes:
            if abs(w_in - eh) <= tol and abs(h_in - ew) <= tol:
                hint = f'rotated 90° relative to {ew:g}" x {eh:g}" (Allow rotated is OFF)'
                break

    exp_str = ", ".join(f'{ew:g}" x {eh:g}"' for ew, eh in sizes)
    reason = (
        f'Size mismatch: found {format_size_in(w_in, h_in)} '
        f'(expected {exp_str}' + (f' — {hint}' if hint else '') + ')'
    )
    return False, reason, hint


def scan_dieline_indicators(pdf, page, keywords, rb_spot_name):
    """
    Collects layer names and Separation spot color names matching dieline keywords
    (excluding Rich Black and /All).
    """
    matched_layers = []
    matched_spots = []
    rb_low = rb_spot_name.lstrip("/").strip().lower()

    # 1. PDF OCGs
    if "/OCProperties" in pdf.Root:
        for ocg in pdf.Root["/OCProperties"].get("/OCGs", []):
            lname = str(ocg.get("/Name", ""))
            if lname and name_matches_dieline_keywords(lname, keywords):
                matched_layers.append(lname)

    # 2. Page /Resources /Properties
    res = page.get("/Resources")
    if res and "/Properties" in res:
        for _, prop in res["/Properties"].items():
            if isinstance(prop, pikepdf.Dictionary):
                title = str(prop.get("/Title", prop.get("/Name", "")))
                if title and name_matches_dieline_keywords(title, keywords):
                    matched_layers.append(title)

    # 3. ColorSpaces (Page + Form XObjects)
    visited = set()

    def check_res_cs(r):
        if not r:
            return
        if "/ColorSpace" in r:
            for _, cs in r["/ColorSpace"].items():
                if isinstance(cs, pikepdf.Array) and len(cs) >= 2 and str(cs[0]) == "/Separation":
                    sname = str(cs[1]).lstrip("/")
                    slow = sname.lower()
                    if slow == rb_low or is_black_spot_name(sname) or is_registration_spot_name(sname):
                        continue
                    if name_matches_dieline_keywords(sname, keywords):
                        matched_spots.append(sname)
        if "/XObject" in r:
            for _, xo in r["/XObject"].items():
                if isinstance(xo, pikepdf.Stream) and str(xo.get("/Subtype", "")) == "/Form":
                    if xo.objgen not in visited:
                        visited.add(xo.objgen)
                        check_res_cs(xo.get("/Resources"))

    check_res_cs(res)
    return sorted(set(matched_layers)), sorted(set(matched_spots))


def inspect_spot_paths_in_page(cmds, resources, rb_spot_name, keywords):
    """
    Inspects paths in the top-level page stream that use a non-black, non-/All
    /Separation spot color (ignoring Rich Black).
    """
    rb_low = rb_spot_name.lstrip("/").strip().lower()
    paths = extract_paths_from_stream(cmds, resources)
    spot_paths = []

    for p_idx, p in enumerate(paths):
        s_kind, s_meta = p["stroke_cs_info"]
        f_kind, f_meta = p["fill_cs_info"]

        stroke_spot = None
        if p["is_stroke"] and s_kind == "/Separation" and s_meta:
            sn = s_meta.lstrip("/")
            if sn.lower() != rb_low and not is_black_spot_name(sn) and not is_registration_spot_name(sn):
                stroke_spot = sn

        fill_spot = None
        if p["is_fill"] and f_kind == "/Separation" and f_meta:
            fn = f_meta.lstrip("/")
            if fn.lower() != rb_low and not is_black_spot_name(fn) and not is_registration_spot_name(fn):
                fill_spot = fn

        if stroke_spot or fill_spot:
            spot_name = stroke_spot or fill_spot
            is_kw = name_matches_dieline_keywords(spot_name, keywords)
            spot_paths.append({
                "path_idx": p_idx,
                "start_idx": p["start_idx"],
                "end_idx": p["end_idx"],
                "spot_name": spot_name,
                "stroke_cs": p["stroke_cs"],
                "is_keyword": is_kw,
                "unfilled_stroke": p["is_stroke"] and not p["is_fill"],
                "rect_box": p["rect_box"],
                "bbox": p["bbox"],
            })

    return spot_paths


def collect_text_colorspaces(cmds):
    """Returns the set of ColorSpace keys active during any text-painting operator."""
    fill_cs = "/DeviceGray"
    stroke_cs = "/DeviceGray"
    stack = []
    text_cs = set()
    text_ops = {"Tj", "TJ", "'", '"'}

    for ops, op in cmds:
        s = str(op)
        if s == "q":
            stack.append((fill_cs, stroke_cs))
        elif s == "Q":
            if stack:
                fill_cs, stroke_cs = stack.pop()
        elif s == "cs" and len(ops) == 1:
            fill_cs = str(ops[0])
        elif s == "CS" and len(ops) == 1:
            stroke_cs = str(ops[0])
        elif s in ("g", "rg", "k"):
            fill_cs = {"g": "/DeviceGray", "rg": "/DeviceRGB", "k": "/DeviceCMYK"}[s]
        elif s in ("G", "RG", "K"):
            stroke_cs = {"G": "/DeviceGray", "RG": "/DeviceRGB", "K": "/DeviceCMYK"}[s]
        elif s in text_ops:
            text_cs.add(fill_cs)
            text_cs.add(stroke_cs)

    return text_cs


def strip_unused_colorspace_ops(cmds, res, candidate_keys):
    """
    Checks whether any ColorSpace key in `candidate_keys` is still active during
    any paint/text operator in `cmds`. For keys that have zero remaining painted
    uses, deletes them from `res['/ColorSpace']` and strips their orphaned
    `cs`/`CS`/`sc`/`SC`/`scn`/`SCN` operators from `cmds`.
    """
    if not candidate_keys or not res or "/ColorSpace" not in res:
        return cmds

    cand = set(candidate_keys)
    used = set()
    fill_cs = "/DeviceGray"
    stroke_cs = "/DeviceGray"
    stack = []

    paint_fill_ops = {"f", "F", "f*", "Tj", "TJ", "'", '"'}
    paint_stroke_ops = {"S", "s"}
    paint_both_ops = {"B", "B*", "b", "b*"}

    for ops, op in cmds:
        s = str(op)
        if s == "q":
            stack.append((fill_cs, stroke_cs))
        elif s == "Q":
            if stack:
                fill_cs, stroke_cs = stack.pop()
        elif s == "cs" and len(ops) == 1:
            fill_cs = str(ops[0])
        elif s == "CS" and len(ops) == 1:
            stroke_cs = str(ops[0])
        elif s in ("g", "rg", "k"):
            fill_cs = {"g": "/DeviceGray", "rg": "/DeviceRGB", "k": "/DeviceCMYK"}[s]
        elif s in ("G", "RG", "K"):
            stroke_cs = {"G": "/DeviceGray", "RG": "/DeviceRGB", "K": "/DeviceCMYK"}[s]
        elif s in paint_fill_ops:
            used.add(fill_cs)
        elif s in paint_stroke_ops:
            used.add(stroke_cs)
        elif s in paint_both_ops:
            used.add(fill_cs)
            used.add(stroke_cs)

    dead = cand - used
    if not dead:
        return cmds

    cs_dict = res["/ColorSpace"]
    for k in dead:
        if k in cs_dict:
            del cs_dict[k]

    out_cmds = []
    skip_fill_scn = False
    skip_stroke_scn = False
    flag_stack = []

    for ops, op in cmds:
        s = str(op)
        if s == "q":
            flag_stack.append((skip_fill_scn, skip_stroke_scn))
            out_cmds.append((ops, op))
        elif s == "Q":
            if flag_stack:
                skip_fill_scn, skip_stroke_scn = flag_stack.pop()
            out_cmds.append((ops, op))
        elif s == "cs" and len(ops) == 1:
            if str(ops[0]) in dead:
                skip_fill_scn = True
            else:
                skip_fill_scn = False
                out_cmds.append((ops, op))
        elif s == "CS" and len(ops) == 1:
            if str(ops[0]) in dead:
                skip_stroke_scn = True
            else:
                skip_stroke_scn = False
                out_cmds.append((ops, op))
        elif s in ("g", "rg", "k"):
            skip_fill_scn = False
            out_cmds.append((ops, op))
        elif s in ("G", "RG", "K"):
            skip_stroke_scn = False
            out_cmds.append((ops, op))
        elif s in ("sc", "scn"):
            if not skip_fill_scn:
                out_cmds.append((ops, op))
        elif s in ("SC", "SCN"):
            if not skip_stroke_scn:
                out_cmds.append((ops, op))
        else:
            out_cmds.append((ops, op))

    return out_cmds


def compute_anchor_rect(mb, tw, th, anchor):
    mx0, my0, mx1, my1 = mb
    mw = mx1 - mx0
    mh = my1 - my0

    if anchor.endswith("left"):
        tx0 = mx0
    elif anchor.endswith("right"):
        tx0 = mx1 - tw
    else:
        tx0 = mx0 + (mw - tw) / 2.0
    tx1 = tx0 + tw

    if anchor.startswith("top"):
        ty1 = my1
        ty0 = ty1 - th
    elif anchor.startswith("bottom"):
        ty0 = my0
        ty1 = ty0 + th
    else:
        ty0 = my0 + (mh - th) / 2.0
        ty1 = ty0 + th

    return [round(tx0, 4), round(ty0, 4), round(tx1, 4), round(ty1, 4)]


# ---------------------------------------------------------------------------
# Rich Black Vector Color Conversion & Spot Swatch Helpers
# ---------------------------------------------------------------------------

def make_spot_colorspace(pdf, spot_name, cmyk_pct):
    c, m, y, k = [v / 100.0 for v in cmyk_pct]
    tint_func = pikepdf.Dictionary({
        "/FunctionType": 2,
        "/Domain": pikepdf.Array([0.0, 1.0]),
        "/Range": pikepdf.Array([0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0]),
        "/C0": pikepdf.Array([0.0, 0.0, 0.0, 0.0]),
        "/C1": pikepdf.Array([c, m, y, k]),
        "/N": 1,
    })
    return pdf.make_indirect(pikepdf.Array([
        pikepdf.Name("/Separation"),
        pikepdf.Name("/" + spot_name.lstrip("/")),
        pikepdf.Name("/DeviceCMYK"),
        pdf.make_indirect(tint_func),
    ]))


def update_existing_rich_black_cs(resources, rb_cfg):
    if not resources or "/ColorSpace" not in resources:
        return
    target_name = "/" + rb_cfg["spot_name"].lstrip("/")
    c, m, y, k = [v / 100.0 for v in rb_cfg["cmyk"]]
    for _, cs in resources["/ColorSpace"].items():
        if isinstance(cs, pikepdf.Array) and len(cs) >= 4 and str(cs[0]) == "/Separation":
            if str(cs[1]) == target_name:
                fn = cs[3]
                if isinstance(fn, pikepdf.Dictionary) and int(fn.get("/FunctionType", 0)) == 2:
                    fn["/C1"] = pikepdf.Array([c, m, y, k])


def convert_stream_blacks(cmds, resources, rb_cs_key, rb_cfg, stats, reg_tracker=None):
    cs_dict = resources.get("/ColorSpace", {}) if resources else {}

    def get_cs_info_local(cs_name):
        if cs_name in ("/DeviceGray", "/DeviceRGB", "/DeviceCMYK"):
            return (cs_name, None)
        if cs_name in cs_dict:
            cs_obj = cs_dict[cs_name]
            if isinstance(cs_obj, pikepdf.Array) and len(cs_obj) >= 2:
                kind = str(cs_obj[0])
                if kind == "/Separation":
                    return ("/Separation", str(cs_obj[1]))
                if kind == "/ICCBased":
                    try:
                        return ("/ICCBased", int(cs_obj[1].get("/N", 0)))
                    except Exception:
                        return ("/ICCBased", 0)
        return (cs_name, None)

    fill_cs = "/DeviceGray"
    stroke_cs = "/DeviceGray"
    stack = []
    out_cmds = []
    modified = False

    rb_name_pdf = pikepdf.Name(rb_cs_key)
    op_cs_fill = pikepdf.Operator("cs")
    op_cs_stroke = pikepdf.Operator("CS")
    op_scn_fill = pikepdf.Operator("scn")
    op_scn_stroke = pikepdf.Operator("SCN")
    op_k_fill = pikepdf.Operator("k")
    op_k_stroke = pikepdf.Operator("K")

    for ops, op in cmds:
        s = str(op)
        if s == "q":
            stack.append((fill_cs, stroke_cs))
            out_cmds.append((ops, op))
            continue
        if s == "Q":
            if stack:
                fill_cs, stroke_cs = stack.pop()
            out_cmds.append((ops, op))
            continue
        if s == "cs" and len(ops) == 1:
            fill_cs = str(ops[0])
            out_cmds.append((ops, op))
            continue
        if s == "CS" and len(ops) == 1:
            stroke_cs = str(ops[0])
            out_cmds.append((ops, op))
            continue

        if s in ("k", "K") and len(ops) == 4:
            is_fill = (s == "k")
            c, m, y, k = [float(v) for v in ops]
            tint = classify_cmyk(c, m, y, k, rb_cfg)
            if tint is not None:
                if is_fill:
                    fill_cs = rb_cs_key
                    out_cmds.append(([rb_name_pdf], op_cs_fill))
                    out_cmds.append(([tint], op_scn_fill))
                else:
                    stroke_cs = rb_cs_key
                    out_cmds.append(([rb_name_pdf], op_cs_stroke))
                    out_cmds.append(([tint], op_scn_stroke))
                key = f"CMYK({c*100:.0f}/{m*100:.0f}/{y*100:.0f}/{k*100:.0f}) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                stats[key] = stats.get(key, 0) + 1
                modified = True
            else:
                if is_fill:
                    fill_cs = "/DeviceCMYK"
                else:
                    stroke_cs = "/DeviceCMYK"
                out_cmds.append((ops, op))
            continue

        if s in ("g", "G") and len(ops) == 1:
            is_fill = (s == "g")
            gray = float(ops[0])
            tint = classify_gray(gray, rb_cfg)
            if tint is not None:
                if is_fill:
                    fill_cs = rb_cs_key
                    out_cmds.append(([rb_name_pdf], op_cs_fill))
                    out_cmds.append(([tint], op_scn_fill))
                else:
                    stroke_cs = rb_cs_key
                    out_cmds.append(([rb_name_pdf], op_cs_stroke))
                    out_cmds.append(([tint], op_scn_stroke))
                key = f"Gray({(1-gray)*100:.0f}%K) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                stats[key] = stats.get(key, 0) + 1
                modified = True
            else:
                if is_fill:
                    fill_cs = "/DeviceGray"
                else:
                    stroke_cs = "/DeviceGray"
                out_cmds.append((ops, op))
            continue

        if s in ("rg", "RG") and len(ops) == 3:
            is_fill = (s == "rg")
            r, g, b = [float(v) for v in ops]
            tint = classify_rgb(r, g, b, rb_cfg)
            if tint is not None:
                if is_fill:
                    fill_cs = rb_cs_key
                    out_cmds.append(([rb_name_pdf], op_cs_fill))
                    out_cmds.append(([tint], op_scn_fill))
                else:
                    stroke_cs = rb_cs_key
                    out_cmds.append(([rb_name_pdf], op_cs_stroke))
                    out_cmds.append(([tint], op_scn_stroke))
                key = f"RGB({r*255:.0f},{g*255:.0f},{b*255:.0f}) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                stats[key] = stats.get(key, 0) + 1
                modified = True
            else:
                if is_fill:
                    fill_cs = "/DeviceRGB"
                else:
                    stroke_cs = "/DeviceRGB"
                out_cmds.append((ops, op))
            continue

        if s in ("sc", "SC", "scn", "SCN"):
            is_fill = s.islower()
            cur_cs = fill_cs if is_fill else stroke_cs
            kind, meta = get_cs_info_local(cur_cs)
            tint = None
            label = None

            if kind == "/Separation" and meta and is_registration_spot_name(meta) and len(ops) == 1:
                try:
                    t = float(ops[0])
                    if reg_tracker is not None:
                        reg_tracker["count"] += 1
                    if t <= 0.002:
                        if is_fill:
                            fill_cs = "/DeviceCMYK"
                            out_cmds.append(([0, 0, 0, 0], op_k_fill))
                        else:
                            stroke_cs = "/DeviceCMYK"
                            out_cmds.append(([0, 0, 0, 0], op_k_stroke))
                        stats["Registration(0%) -> White"] = stats.get("Registration(0%) -> White", 0) + 1
                        modified = True
                        continue
                    tint = 1.0 if t >= 0.995 else round(t, 4)
                    label = f"Registration({t*100:.0f}%) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                except Exception:
                    pass
            elif kind == "/Separation" and meta and is_black_spot_name(meta) and len(ops) == 1:
                try:
                    t = float(ops[0])
                    if t >= 0.995:
                        tint = 1.0
                    elif rb_cfg.get("convert_k_tones", True) and (t * 100.0) >= rb_cfg.get("min_tone_percent", 1.0):
                        tint = round(t, 4)
                    if tint is not None:
                        label = f"Spot({meta.lstrip('/')} {t*100:.0f}%) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                except Exception:
                    pass
            elif kind == "/ICCBased":
                if meta == 4 and len(ops) == 4:
                    c, m, y, k = [float(v) for v in ops]
                    tint = classify_cmyk(c, m, y, k, rb_cfg)
                    if tint is not None:
                        label = f"ICC-CMYK({c*100:.0f}/{m*100:.0f}/{y*100:.0f}/{k*100:.0f}) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                elif meta == 3 and len(ops) == 3:
                    r, g, b = [float(v) for v in ops]
                    tint = classify_rgb(r, g, b, rb_cfg)
                    if tint is not None:
                        label = f"ICC-RGB({r*255:.0f},{g*255:.0f},{b*255:.0f}) -> {rb_cfg['spot_name']} {tint*100:.0f}%"
                elif meta == 1 and len(ops) == 1:
                    gray = float(ops[0])
                    tint = classify_gray(gray, rb_cfg)
                    if tint is not None:
                        label = f"ICC-Gray({(1-gray)*100:.0f}%K) -> {rb_cfg['spot_name']} {tint*100:.0f}%"

            if tint is not None:
                if is_fill:
                    if fill_cs != rb_cs_key:
                        fill_cs = rb_cs_key
                        out_cmds.append(([rb_name_pdf], op_cs_fill))
                    out_cmds.append(([tint], op_scn_fill))
                else:
                    if stroke_cs != rb_cs_key:
                        stroke_cs = rb_cs_key
                        out_cmds.append(([rb_name_pdf], op_cs_stroke))
                    out_cmds.append(([tint], op_scn_stroke))
                stats[label] = stats.get(label, 0) + 1
                modified = True
            else:
                out_cmds.append((ops, op))
            continue

        out_cmds.append((ops, op))

    return out_cmds, modified


def process_form_xobjects(pdf, resources, rb_cs_obj, rb_cfg, stats, visited, reg_tracker=None):
    if not resources or "/XObject" not in resources:
        return
    for _, xobj in resources["/XObject"].items():
        if not isinstance(xobj, pikepdf.Stream):
            continue
        if str(xobj.get("/Subtype", "")) != "/Form":
            continue
        if xobj.objgen in visited:
            continue
        visited.add(xobj.objgen)

        xres = xobj.get("/Resources")
        if xres is None:
            xres = pikepdf.Dictionary()
            xobj["/Resources"] = xres
        update_existing_rich_black_cs(xres, rb_cfg)
        if "/ColorSpace" not in xres:
            xres["/ColorSpace"] = pikepdf.Dictionary()
        xres["/ColorSpace"]["/CS_RichBlack"] = rb_cs_obj

        x_reg_keys = [
            str(k) for k, v in xres["/ColorSpace"].items()
            if isinstance(v, pikepdf.Array) and len(v) >= 2 and str(v[0]) == "/Separation"
            and is_registration_spot_name(str(v[1]))
        ]

        cmds = pikepdf.parse_content_stream(xobj)
        new_cmds, modified = convert_stream_blacks(
            cmds, xres, "/CS_RichBlack", rb_cfg, stats, reg_tracker=reg_tracker
        )
        if x_reg_keys:
            new_cmds = strip_unused_colorspace_ops(new_cmds, xres, x_reg_keys)
        if modified or x_reg_keys:
            xobj.write(pikepdf.unparse_content_stream(new_cmds))

        process_form_xobjects(pdf, xres, rb_cs_obj, rb_cfg, stats, visited, reg_tracker=reg_tracker)


def count_painted_registration(cmds, resources, visited=None):
    """Counts painted paths/text using /Separation /All in `cmds` and Form XObjects."""
    if visited is None:
        visited = set()

    reg_keys = set()
    if resources and "/ColorSpace" in resources:
        for k, v in resources["/ColorSpace"].items():
            if isinstance(v, pikepdf.Array) and len(v) >= 2 and str(v[0]) == "/Separation":
                if is_registration_spot_name(str(v[1])):
                    reg_keys.add(str(k))

    count = 0
    if reg_keys:
        fill_cs = "/DeviceGray"
        stroke_cs = "/DeviceGray"
        stack = []
        paint_fill_ops = {"f", "F", "f*", "Tj", "TJ", "'", '"'}
        paint_stroke_ops = {"S", "s"}
        paint_both_ops = {"B", "B*", "b", "b*"}

        for ops, op in cmds:
            s = str(op)
            if s == "q":
                stack.append((fill_cs, stroke_cs))
            elif s == "Q":
                if stack:
                    fill_cs, stroke_cs = stack.pop()
            elif s == "cs" and len(ops) == 1:
                fill_cs = str(ops[0])
            elif s == "CS" and len(ops) == 1:
                stroke_cs = str(ops[0])
            elif s in ("g", "rg", "k"):
                fill_cs = {"g": "/DeviceGray", "rg": "/DeviceRGB", "k": "/DeviceCMYK"}[s]
            elif s in ("G", "RG", "K"):
                stroke_cs = {"G": "/DeviceGray", "RG": "/DeviceRGB", "K": "/DeviceCMYK"}[s]
            elif s in paint_fill_ops and fill_cs in reg_keys:
                count += 1
            elif s in paint_stroke_ops and stroke_cs in reg_keys:
                count += 1
            elif s in paint_both_ops and (fill_cs in reg_keys or stroke_cs in reg_keys):
                count += 1

    if resources and "/XObject" in resources:
        for _, xobj in resources["/XObject"].items():
            if isinstance(xobj, pikepdf.Stream) and str(xobj.get("/Subtype", "")) == "/Form":
                if xobj.objgen not in visited:
                    visited.add(xobj.objgen)
                    xres = xobj.get("/Resources")
                    xcmds = pikepdf.parse_content_stream(xobj)
                    count += count_painted_registration(xcmds, xres, visited=visited)

    return count


# ---------------------------------------------------------------------------
# Ghost Artboard & Unreferenced XObject Pruning
# ---------------------------------------------------------------------------

def prune_page_xobjects(page, cmds):
    """
    Removes any /XObject entries in page /Resources not actually invoked via `Do`
    in `cmds` (or nested Form XObjects) so split multi-page PDFs drop other
    pages' images completely.
    """
    res = page.get("/Resources")
    if not res or "/XObject" not in res:
        return

    used_top = set()
    for ops, op in cmds:
        if str(op) == "Do" and len(ops) == 1:
            used_top.add(str(ops[0]))

    xobj_dict = res["/XObject"]
    for key in list(xobj_dict.keys()):
        if str(key) not in used_top:
            del xobj_dict[key]


# ---------------------------------------------------------------------------
# Single-Page Execution (Inside Isolated Single-Page PDF)
# ---------------------------------------------------------------------------

def process_single_page_job(job):
    """
    Processes one output page from a source PDF into one clean single-page PDF.
    `job` dict keys:
      in_path, page_idx, out_path, out_name, cfg, dry_run
    """
    in_path = job["in_path"]
    page_idx = job["page_idx"]
    out_path = job["out_path"]
    out_name = job["out_name"]
    cfg = job["cfg"]
    dry_run = job["dry_run"]

    bleed_pt = float(cfg.get("bleed_inches", 0.25)) * 72.0
    cut_cfg = cfg.get("cut_path", {})
    rb_cfg = cfg.get("rich_black", {})
    fb_cfg = cfg.get("fallback_cut", {})
    remove_crops = cfg.get("remove_crop_marks", True)
    strip_ai = cfg.get("strip_illustrator_pieceinfo", True)
    dieline_guardrail = cfg.get("dieline_guardrail", True)
    dieline_keywords = cfg.get("dieline_keywords", [])

    result = {
        "file": out_name,
        "source_file": job.get("source_rel") or os.path.basename(in_path),
        "page": page_idx + 1,
        "status": "OK",
        "reason": "",
        "trim_source": "",
        "trim_size_in": None,
        "size_mismatch": False,
        "size_hint": "",
        "crop_marks_removed": 0,
        "color_stats": {},
        "out_path": out_path,
    }

    try:
        with pikepdf.open(in_path) as src_pdf:
            if page_idx >= len(src_pdf.pages):
                result["status"] = "ERROR"
                result["reason"] = f"Page {page_idx + 1} out of range"
                return result

            # Copy only the target page into a clean new single-page PDF
            pdf = pikepdf.Pdf.new()
            pdf.pages.append(src_pdf.pages[page_idx])
            page = pdf.pages[0]

            mb = [float(x) for x in page["/MediaBox"]]
            mb_w = mb[2] - mb[0]
            mb_h = mb[3] - mb[1]
            res = page.get("/Resources")
            if res is None:
                res = pikepdf.Dictionary()
                page["/Resources"] = res

            cmds = pikepdf.parse_content_stream(page)

            # Prune unreferenced XObjects from other pages before checking/saving
            prune_page_xobjects(page, cmds)

            # Tier 1: Crop Marks
            crop_trim = None
            removed = 0
            if remove_crops:
                crop_trim, filtered_cmds, removed = detect_and_strip_crop_marks(cmds, res, mb)
            else:
                filtered_cmds = cmds

            candidate_trim = None
            trim_source = ""
            if crop_trim is not None:
                candidate_trim = crop_trim
                trim_source = "Crop marks"
                cmds = filtered_cmds
                result["crop_marks_removed"] = removed
            else:
                # Tier 2: TrimBox strictly smaller than MediaBox
                tb_raw = page.get("/TrimBox")
                if tb_raw is not None:
                    tb = [float(x) for x in tb_raw]
                    inset_ok = (
                        tb[0] >= mb[0] + 0.5 and
                        tb[1] >= mb[1] + 0.5 and
                        tb[2] <= mb[2] - 0.5 and
                        tb[3] <= mb[3] - 0.5 and
                        (tb[2] - tb[0]) > 10.0 and
                        (tb[3] - tb[1]) > 10.0
                    )
                    if inset_ok:
                        candidate_trim = tb
                        trim_source = "TrimBox (no crop marks)"

            # Dieline Safety Net & Matching Spot-Rectangle Standardization
            standardized_note = ""
            dead_cs_candidates = set()
            if "/ColorSpace" in res:
                for k, v in res["/ColorSpace"].items():
                    if isinstance(v, pikepdf.Array) and len(v) >= 2 and str(v[0]) == "/Separation":
                        if is_registration_spot_name(str(v[1])):
                            dead_cs_candidates.add(str(k))

            if dieline_guardrail:
                matched_layers, matched_spots = scan_dieline_indicators(
                    src_pdf, page, dieline_keywords, rb_cfg.get("spot_name", "Rich Black")
                )
                spot_paths = inspect_spot_paths_in_page(
                    cmds, res, rb_cfg.get("spot_name", "Rich Black"), dieline_keywords
                )

                fb_enabled = bool(fb_cfg.get("enabled", False))
                fb_mode = fb_cfg.get("mode", "fixed_size")
                fb_w_pt = float(fb_cfg.get("width_inches", 0.0)) * 72.0
                fb_h_pt = float(fb_cfg.get("height_inches", 0.0)) * 72.0
                fb_orient = bool(fb_cfg.get("auto_match_orientation", True))

                # Look for a single unfilled spot-color stroked rectangle matching trim or W x H
                matching_paths = []
                non_matching_kw_paths = []
                for sp in spot_paths:
                    rb = sp["rect_box"]
                    matches_trim = (
                        sp["unfilled_stroke"] and rb is not None and
                        candidate_trim is not None and rect_matches(rb, candidate_trim, tol=1.5)
                    )
                    matches_fb = (
                        sp["unfilled_stroke"] and rb is not None and
                        candidate_trim is None and fb_enabled and fb_mode == "fixed_size" and
                        fb_w_pt > 0 and fb_h_pt > 0 and
                        dims_match(rb, fb_w_pt, fb_h_pt, auto_orient=fb_orient, tol=1.5)
                    )
                    if matches_trim or matches_fb:
                        matching_paths.append(sp)
                    elif sp["is_keyword"]:
                        non_matching_kw_paths.append(sp)

                if non_matching_kw_paths:
                    names = sorted(set(p["spot_name"] for p in non_matching_kw_paths))
                    result["status"] = "SKIPPED"
                    result["reason"] = f"Custom/non-matching dieline detected ({', '.join(names)}) — handle manually"
                    return result

                # Tier 2.5: No crop marks, no TrimBox, Fixed Size WxH off -> check for
                # a sole-use, outer-perimeter (>=60% W & H) unfilled spot-color rectangle
                used_tier25 = False
                if (
                    not matching_paths
                    and candidate_trim is None
                    and not (fb_enabled and fb_mode == "fixed_size" and fb_w_pt > 0 and fb_h_pt > 0)
                    and spot_paths
                ):
                    text_cs_keys = collect_text_colorspaces(cmds)
                    spot_counts = {}
                    for sp in spot_paths:
                        k = sp["spot_name"].lower()
                        spot_counts[k] = spot_counts.get(k, 0) + 1

                    tier25_candidates = []
                    for sp in spot_paths:
                        rb = sp["rect_box"]
                        if not sp["unfilled_stroke"] or rb is None:
                            continue
                        if spot_counts.get(sp["spot_name"].lower(), 0) != 1:
                            continue
                        if sp.get("stroke_cs") in text_cs_keys:
                            continue
                        rw = rb[2] - rb[0]
                        rh = rb[3] - rb[1]
                        if rw >= mb_w * 0.60 and rh >= mb_h * 0.60:
                            tier25_candidates.append(sp)

                    if len(tier25_candidates) == 1:
                        matching_paths = tier25_candidates
                        used_tier25 = True
                    elif len(tier25_candidates) > 1:
                        result["status"] = "SKIPPED"
                        result["reason"] = "Multiple candidate spot cut rectangles detected — handle manually"
                        return result

                if matching_paths:
                    if len(matching_paths) == 1:
                        mp = matching_paths[0]
                        old_spot = mp["spot_name"]
                        if candidate_trim is None:
                            candidate_trim = [round(v, 4) for v in mp["rect_box"]]
                            trim_source = f"Spot rect ('{old_spot}')" if used_tier25 else f"Standardized spot rect ('{old_spot}')"
                        else:
                            trim_source = f"{trim_source} + standardized spot ('{old_spot}')"

                        # Remove old spot rectangle commands from artwork stream
                        skip_idx = set(range(mp["start_idx"], mp["end_idx"] + 1))
                        cmds = [c for idx, c in enumerate(cmds) if idx not in skip_idx]
                        if mp.get("stroke_cs"):
                            dead_cs_candidates.add(mp["stroke_cs"])

                        target_spot = cut_cfg.get("spot_name", "cut")
                        if used_tier25:
                            standardized_note = (
                                f"Used existing spot rectangle ('{old_spot}') as trim/cut path -> "
                                f"'{target_spot}' — please verify"
                            )
                        else:
                            standardized_note = (
                                f"Standardized existing spot cut path ('{old_spot}' -> "
                                f"'{target_spot}' {cut_cfg.get('cmyk', [100,0,0,0])}, "
                                f"{cut_cfg.get('stroke_pt', 2.0)}pt) — please verify"
                            )
                    else:
                        result["status"] = "SKIPPED"
                        result["reason"] = "Multiple spot cut rectangles detected — handle manually"
                        return result
                else:
                    # No matching path found: if dieline layers/swatches exist, skip safely
                    if matched_layers or matched_spots:
                        items = matched_spots + matched_layers
                        result["status"] = "SKIPPED"
                        result["reason"] = f"Dieline layer/swatch detected ({', '.join(items)}) — handle manually"
                        return result

            cmds = strip_unused_colorspace_ops(cmds, res, dead_cs_candidates)

            # Tier 3: Artboard-Only Fallback (Inset by Bleed or Fixed Size W x H)
            if candidate_trim is None:
                if fb_cfg.get("enabled", False):
                    fb_mode = fb_cfg.get("mode", "fixed_size")
                    if fb_mode == "inset_bleed":
                        if bleed_pt <= 0 or (mb_w - 2.0 * bleed_pt) <= 10.0 or (mb_h - 2.0 * bleed_pt) <= 10.0:
                            result["status"] = "SKIPPED"
                            result["reason"] = "Artboard is too small to inset by configured bleed"
                            return result
                        candidate_trim = [
                            round(mb[0] + bleed_pt, 4),
                            round(mb[1] + bleed_pt, 4),
                            round(mb[2] - bleed_pt, 4),
                            round(mb[3] - bleed_pt, 4),
                        ]
                        trim_source = (
                            f"Artboard inset by {cfg.get('bleed_inches', 0.25):g}\" bleed "
                            f"({(mb_w - 2.0 * bleed_pt)/72:.2f}\"x{(mb_h - 2.0 * bleed_pt)/72:.2f}\")"
                        )
                    else:
                        w_in = float(fb_cfg.get("width_inches", 0.0))
                        h_in = float(fb_cfg.get("height_inches", 0.0))
                        if w_in <= 0 or h_in <= 0:
                            result["status"] = "SKIPPED"
                            result["reason"] = "No crop marks/TrimBox and Fallback Cut Path size is 0"
                            return result

                        tw = w_in * 72.0
                        th = h_in * 72.0
                        if fb_cfg.get("auto_match_orientation", True):
                            if (mb_w > mb_h and th > tw) or (mb_h > mb_w and tw > th):
                                tw, th = th, tw

                        if mb_w + 0.75 < tw or mb_h + 0.75 < th:
                            result["status"] = "SKIPPED"
                            result["reason"] = (
                                f"Artboard ({mb_w/72:.2f}\" x {mb_h/72:.2f}\") is smaller than "
                                f"expected Cut Path ({tw/72:.2f}\" x {th/72:.2f}\")"
                            )
                            return result

                        max_w = tw + 2.0 * bleed_pt + 18.0
                        max_h = th + 2.0 * bleed_pt + 18.0
                        if mb_w > max_w or mb_h > max_h:
                            result["status"] = "SKIPPED"
                            result["reason"] = (
                                f"Artboard ({mb_w/72:.2f}\" x {mb_h/72:.2f}\") exceeds expected "
                                f"Cut Path + Bleed ({(tw + 2.0 * bleed_pt)/72:.2f}\" x {(th + 2.0 * bleed_pt)/72:.2f}\") "
                                f"— skipped to prevent cropping"
                            )
                            return result

                        anchor = fb_cfg.get("anchor", "center")
                        candidate_trim = compute_anchor_rect(mb, tw, th, anchor)
                        trim_source = f"Artboard fallback ({tw/72:g}\"x{th/72:g}\" @ {anchor})"
                else:
                    result["status"] = "SKIPPED"
                    result["reason"] = "No crop marks or usable TrimBox found (Fallback Cut Path disabled)"
                    return result

            result["trim_source"] = trim_source
            flag_notes = []
            if standardized_note:
                flag_notes.append(standardized_note)

            tx0, ty0, tx1, ty1 = candidate_trim
            tw = tx1 - tx0
            th = ty1 - ty0
            w_in = tw / 72.0
            h_in = th / 72.0
            result["trim_size_in"] = (round(w_in, 4), round(h_in, 4))

            exp_cfg = cfg.get("expected_sizes") or {}
            matched, mismatch_reason, mismatch_hint = check_expected_size(
                w_in, h_in, exp_cfg, bleed_in=float(cfg.get("bleed_inches", 0.25))
            )
            if not matched:
                result["status"] = "SKIPPED"
                result["size_mismatch"] = True
                result["size_hint"] = mismatch_hint
                result["reason"] = mismatch_reason
                return result
            if job.get("size_check_only"):
                return result

            marks_cfg = cfg.get("trim_marks", {})
            marks_enabled = bool(marks_cfg.get("enabled", False))
            cut_enabled = bool(cut_cfg.get("enabled", True))

            # Set exact TrimBox / ArtBox, BleedBox, and MediaBox / CropBox
            trim_box = pikepdf.Array([round(tx0, 4), round(ty0, 4), round(tx1, 4), round(ty1, 4)])
            bleed_box = pikepdf.Array([
                round(tx0 - bleed_pt, 4),
                round(ty0 - bleed_pt, 4),
                round(tx1 + bleed_pt, 4),
                round(ty1 + bleed_pt, 4),
            ])

            if marks_enabled:
                offset_pt = float(marks_cfg.get("offset_inches", 0.25)) * 72.0
                length_pt = float(marks_cfg.get("length_inches", 0.25)) * 72.0
                weight_pt = float(marks_cfg.get("weight_pt", 0.25))
                outer_margin = max(bleed_pt, offset_pt + length_pt + 4.5)
                media_box = pikepdf.Array([
                    round(tx0 - outer_margin, 4),
                    round(ty0 - outer_margin, 4),
                    round(tx1 + outer_margin, 4),
                    round(ty1 + outer_margin, 4),
                ])
            else:
                media_box = bleed_box

            page["/TrimBox"] = trim_box
            page["/ArtBox"] = trim_box
            page["/BleedBox"] = bleed_box
            page["/MediaBox"] = media_box
            page["/CropBox"] = media_box

            # Rich Black vector/text conversion (also converts accidental Registration /All in art)
            reg_tracker = {"count": 0}
            if rb_cfg.get("enabled", True):
                rb_cs_obj = make_spot_colorspace(pdf, rb_cfg["spot_name"], rb_cfg["cmyk"])
                update_existing_rich_black_cs(res, rb_cfg)
                if "/ColorSpace" not in res:
                    res["/ColorSpace"] = pikepdf.Dictionary()
                res["/ColorSpace"]["/CS_RichBlack"] = rb_cs_obj

                cmds, _ = convert_stream_blacks(
                    cmds, res, "/CS_RichBlack", rb_cfg, result["color_stats"], reg_tracker=reg_tracker
                )
                visited_xobjs = set()
                process_form_xobjects(
                    pdf, res, rb_cs_obj, rb_cfg, result["color_stats"], visited_xobjs, reg_tracker=reg_tracker
                )

                # Strip now-unused /Separation /All keys from artwork before adding Marks layer
                art_reg_keys = [
                    str(k) for k, v in res["/ColorSpace"].items()
                    if isinstance(v, pikepdf.Array) and len(v) >= 2 and str(v[0]) == "/Separation"
                    and is_registration_spot_name(str(v[1]))
                ]
                if art_reg_keys:
                    cmds = strip_unused_colorspace_ops(cmds, res, art_reg_keys)

                if reg_tracker["count"] > 0:
                    flag_notes.append(
                        f"Accidental Registration (/All) found in artwork ({reg_tracker['count']}x) — "
                        f"converted to {rb_cfg['spot_name']}, please verify"
                    )
            else:
                reg_cnt = count_painted_registration(cmds, res)
                if reg_cnt > 0:
                    flag_notes.append(
                        f"Accidental Registration (/All) detected in artwork ({reg_cnt}x; "
                        f"Rich Black conversion OFF) — please inspect"
                    )

            if flag_notes:
                result["status"] = "FLAGGED"
                result["reason"] = "; ".join(flag_notes)

            art_bytes = pikepdf.unparse_content_stream(cmds)

            # Build OCG layers & append Trim Marks and/or Cut Path
            if cut_enabled or marks_enabled:
                ocg_artwork = pdf.make_indirect(pikepdf.Dictionary({
                    "/Type": pikepdf.Name("/OCG"),
                    "/Name": pikepdf.String(cut_cfg.get("artwork_layer_name", "Artwork")),
                    "/Usage": pikepdf.Dictionary({
                        "/Print": pikepdf.Dictionary({"/PrintState": pikepdf.Name("/ON")}),
                        "/View": pikepdf.Dictionary({"/ViewState": pikepdf.Name("/ON")}),
                    }),
                }))
                ocg_order = []

                if "/Properties" not in res:
                    res["/Properties"] = pikepdf.Dictionary()
                res["/Properties"]["/OC_Artwork"] = ocg_artwork

                streams = [
                    pdf.make_stream(b"/OC /OC_Artwork BDC\nq\n"),
                    pdf.make_stream(art_bytes),
                    pdf.make_stream(b"\nQ\nEMC\n"),
                ]

                if marks_enabled:
                    ocg_marks = pdf.make_indirect(pikepdf.Dictionary({
                        "/Type": pikepdf.Name("/OCG"),
                        "/Name": pikepdf.String(marks_cfg.get("layer_name", "Marks")),
                        "/Usage": pikepdf.Dictionary({
                            "/Print": pikepdf.Dictionary({"/PrintState": pikepdf.Name("/ON")}),
                            "/View": pikepdf.Dictionary({"/ViewState": pikepdf.Name("/ON")}),
                        }),
                    }))
                    ocg_order.append(ocg_marks)
                    res["/Properties"]["/OC_Marks"] = ocg_marks

                    if "/ColorSpace" not in res:
                        res["/ColorSpace"] = pikepdf.Dictionary()
                    res["/ColorSpace"]["/CS_Marks"] = make_spot_colorspace(
                        pdf, "All", [100.0, 100.0, 100.0, 100.0]
                    )

                    marks_cmd = (
                        f"/OC /OC_Marks BDC\n"
                        f"q\n"
                        f"/CS_Marks CS\n"
                        f"1 SCN\n"
                        f"{weight_pt:g} w\n"
                        f"0 J\n"
                        f"{tx0 - offset_pt - length_pt:.4f} {ty0:.4f} m {tx0 - offset_pt:.4f} {ty0:.4f} l S\n"
                        f"{tx1 + offset_pt:.4f} {ty0:.4f} m {tx1 + offset_pt + length_pt:.4f} {ty0:.4f} l S\n"
                        f"{tx0 - offset_pt - length_pt:.4f} {ty1:.4f} m {tx0 - offset_pt:.4f} {ty1:.4f} l S\n"
                        f"{tx1 + offset_pt:.4f} {ty1:.4f} m {tx1 + offset_pt + length_pt:.4f} {ty1:.4f} l S\n"
                        f"{tx0:.4f} {ty0 - offset_pt - length_pt:.4f} m {tx0:.4f} {ty0 - offset_pt:.4f} l S\n"
                        f"{tx0:.4f} {ty1 + offset_pt:.4f} m {tx0:.4f} {ty1 + offset_pt + length_pt:.4f} l S\n"
                        f"{tx1:.4f} {ty0 - offset_pt - length_pt:.4f} m {tx1:.4f} {ty0 - offset_pt:.4f} l S\n"
                        f"{tx1:.4f} {ty1 + offset_pt:.4f} m {tx1:.4f} {ty1 + offset_pt + length_pt:.4f} l S\n"
                        f"Q\n"
                        f"EMC\n"
                    ).encode("ascii")
                    streams.append(pdf.make_stream(marks_cmd))

                if cut_enabled:
                    ocg_cut = pdf.make_indirect(pikepdf.Dictionary({
                        "/Type": pikepdf.Name("/OCG"),
                        "/Name": pikepdf.String(cut_cfg.get("layer_name", "cut")),
                        "/Usage": pikepdf.Dictionary({
                            "/Print": pikepdf.Dictionary({"/PrintState": pikepdf.Name("/ON")}),
                            "/View": pikepdf.Dictionary({"/ViewState": pikepdf.Name("/ON")}),
                        }),
                    }))
                    ocg_order.insert(0, ocg_cut)
                    res["/Properties"]["/OC_Cut"] = ocg_cut

                    cut_cs_obj = make_spot_colorspace(pdf, cut_cfg["spot_name"], cut_cfg["cmyk"])
                    op_flag = bool(cut_cfg.get("overprint", True))
                    gs_cut_obj = pdf.make_indirect(pikepdf.Dictionary({
                        "/Type": pikepdf.Name("/ExtGState"),
                        "/OP": op_flag,
                        "/op": op_flag,
                        "/OPM": 1,
                    }))

                    if "/ColorSpace" not in res:
                        res["/ColorSpace"] = pikepdf.Dictionary()
                    res["/ColorSpace"]["/CS_Cut"] = cut_cs_obj

                    if "/ExtGState" not in res:
                        res["/ExtGState"] = pikepdf.Dictionary()
                    res["/ExtGState"]["/GS_Cut"] = gs_cut_obj

                    stroke_w = float(cut_cfg.get("stroke_pt", 2.0))
                    cut_cmd = (
                        f"/OC /OC_Cut BDC\n"
                        f"q\n"
                        f"/GS_Cut gs\n"
                        f"/CS_Cut CS\n"
                        f"1 SCN\n"
                        f"{stroke_w:g} w\n"
                        f"{tx0:.4f} {ty0:.4f} {tw:.4f} {th:.4f} re\n"
                        f"S\n"
                        f"Q\n"
                        f"EMC\n"
                    ).encode("ascii")
                    streams.append(pdf.make_stream(cut_cmd))

                ocg_order.append(ocg_artwork)
                pdf.Root["/OCProperties"] = pikepdf.Dictionary({
                    "/OCGs": pikepdf.Array(ocg_order),
                    "/D": pikepdf.Dictionary({
                        "/Name": pikepdf.String("Default"),
                        "/BaseState": pikepdf.Name("/ON"),
                        "/ON": pikepdf.Array(ocg_order),
                        "/Order": pikepdf.Array(ocg_order),
                        "/RBGroups": pikepdf.Array([]),
                    }),
                })
                page["/Contents"] = pikepdf.Array(streams)
            else:
                page["/Contents"] = pdf.make_stream(art_bytes)

            if strip_ai:
                if "/PieceInfo" in page:
                    del page["/PieceInfo"]
                if "/PieceInfo" in pdf.Root:
                    del pdf.Root["/PieceInfo"]

            pdf.remove_unreferenced_resources()

            if not dry_run:
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                pdf.save(out_path, min_version="1.5")

    except Exception as e:
        result["status"] = "ERROR"
        result["reason"] = str(e)

    return result


# ---------------------------------------------------------------------------
# Batch Job Builder & Report Writer
# ---------------------------------------------------------------------------

def build_batch_jobs(scanned_items, out_dir, cfg, multipage_modes, dry_run=False):
    """
    Expands scanned PDFs into per-page processing jobs plus pre-skipped items.
    Mirrors `rel_dir` into `out_dir`, applies Text Replace on stem, and guards
    against filename collisions. Returns (jobs, pre_skipped_results).
    """
    prefix = cfg.get("output_prefix", "")
    suffix = cfg.get("output_suffix", "")
    replace_rules = cfg.get("replace_rules")
    if replace_rules is None:
        rf = cfg.get("replace_find", "")
        rw = cfg.get("replace_with", "")
        replace_rules = [(rf, rw)] if rf else []
    jobs = []
    pre_skipped = []
    seen_out_paths = {}

    for item in scanned_items:
        in_path = item["path"]
        fname = item["name"]
        rel_dir = item.get("rel_dir", "")
        source_rel = item.get("rel_path", fname)
        stem, _ = os.path.splitext(fname)
        item_out_dir = os.path.join(out_dir, rel_dir) if rel_dir else out_dir

        if item.get("scan_error"):
            pre_skipped.append({
                "file": source_rel,
                "source_file": source_rel,
                "page": 0,
                "status": "ERROR",
                "reason": f"Could not open PDF: {item['scan_error']}",
                "trim_source": "",
                "trim_size_in": None,
                "size_mismatch": False,
                "size_hint": "",
                "crop_marks_removed": 0,
                "color_stats": {},
                "out_path": "",
            })
            continue

        mod_stem = apply_text_replacements(stem, replace_rules)
        if not mod_stem.strip():
            pre_skipped.append({
                "file": source_rel,
                "source_file": source_rel,
                "page": 0,
                "status": "SKIPPED",
                "reason": "Text Replace rules emptied the filename — skipped",
                "trim_source": "",
                "trim_size_in": None,
                "size_mismatch": False,
                "size_hint": "",
                "crop_marks_removed": 0,
                "color_stats": {},
                "out_path": "",
            })
            continue

        num_pages = item["pages"]
        if num_pages > 1:
            mode = multipage_modes.get(in_path, "separate")
            plan = expand_page_plan(num_pages, mode)
            if not plan:
                pre_skipped.append({
                    "file": source_rel,
                    "source_file": source_rel,
                    "page": 0,
                    "status": "SKIPPED",
                    "reason": f"Multi-page PDF ({num_pages} pages) set to Skip",
                    "trim_source": "",
                    "trim_size_in": None,
                    "size_mismatch": False,
                    "size_hint": "",
                    "crop_marks_removed": 0,
                    "color_stats": {},
                    "out_path": "",
                })
                continue
        else:
            plan = [(0, "", None)]

        for page_idx, fb_tag, page_num in plan:
            out_name = build_output_filename(
                mod_stem,
                prefix=prefix,
                suffix=suffix,
                fb_tag=fb_tag,
                page_num=page_num,
            )
            out_path = os.path.join(item_out_dir, out_name)
            display_name = os.path.join(rel_dir, out_name) if rel_dir else out_name
            norm_out = os.path.normcase(os.path.abspath(out_path))

            # Safety guard: never overwrite the original input file
            if norm_out == os.path.normcase(os.path.abspath(in_path)):
                pre_skipped.append({
                    "file": display_name,
                    "source_file": source_rel,
                    "page": page_idx + 1,
                    "status": "SKIPPED",
                    "reason": "Output path matches input file; add Prefix/Suffix or choose a different Output Folder",
                    "trim_source": "",
                    "trim_size_in": None,
                    "size_mismatch": False,
                    "size_hint": "",
                    "crop_marks_removed": 0,
                    "color_stats": {},
                    "out_path": out_path,
                })
                continue

            # Collision guard: prevent two inputs from collapsing to the same output path
            if norm_out in seen_out_paths:
                pre_skipped.append({
                    "file": display_name,
                    "source_file": source_rel,
                    "page": page_idx + 1,
                    "status": "SKIPPED",
                    "reason": f"Output filename collision with '{seen_out_paths[norm_out]}' — adjust Replace/Prefix/Suffix",
                    "trim_source": "",
                    "trim_size_in": None,
                    "size_mismatch": False,
                    "size_hint": "",
                    "crop_marks_removed": 0,
                    "color_stats": {},
                    "out_path": out_path,
                })
                continue

            seen_out_paths[norm_out] = source_rel
            jobs.append({
                "in_path": in_path,
                "page_idx": page_idx,
                "out_path": out_path,
                "out_name": display_name,
                "source_rel": source_rel,
                "cfg": cfg,
                "dry_run": dry_run,
            })

    return jobs, pre_skipped


def group_jobs_by_source(jobs):
    """Groups page jobs by source input PDF while preserving original batch order."""
    grouped = {}
    for job in jobs:
        key = os.path.normcase(os.path.abspath(job["in_path"]))
        grouped.setdefault(key, []).append(job)
    return list(grouped.values())


def process_source_file_jobs(page_jobs):
    """
    Processes all planned pages from one source PDF.
    When Expected Size verification is active on a multi-page PDF, verifies every
    page's finished size first; if any page mismatches, drops the entire file (no
    output files written) and returns one file-level SKIPPED mismatch result.
    """
    if not page_jobs:
        return []
    if len(page_jobs) == 1:
        return [process_single_page_job(page_jobs[0])]

    cfg = page_jobs[0]["cfg"]
    exp_cfg = cfg.get("expected_sizes") or {}
    exp_sizes = exp_cfg.get("sizes") or []

    if exp_sizes:
        pre_results = []
        for j in page_jobs:
            check_job = dict(j, size_check_only=True, dry_run=True)
            pre_results.append(process_single_page_job(check_job))

        mismatches = [r for r in pre_results if r.get("size_mismatch")]
        if mismatches:
            source_rel = page_jobs[0].get("source_rel") or os.path.basename(page_jobs[0]["in_path"])
            exp_str = ", ".join(f'{ew:g}" x {eh:g}"' for ew, eh in exp_sizes)
            page_parts = []
            for m in mismatches:
                ts = m.get("trim_size_in")
                sz_str = format_size_in(ts[0], ts[1]) if ts else "unknown"
                hint_s = f" — {m['size_hint']}" if m.get("size_hint") else ""
                page_parts.append(f"p.{m['page']} found {sz_str}{hint_s}")

            hints_unique = []
            for m in mismatches:
                h = m.get("size_hint", "")
                if h and h not in hints_unique:
                    hints_unique.append(h)

            return [{
                "file": source_rel,
                "source_file": source_rel,
                "page": 0,
                "status": "SKIPPED",
                "reason": (
                    f"Size mismatch in multi-page PDF ({len(page_jobs)} pages — entire file skipped): "
                    + "; ".join(page_parts)
                    + f" (expected {exp_str})"
                ),
                "trim_source": "",
                "trim_size_in": mismatches[0].get("trim_size_in"),
                "detected_sizes_in": [r["trim_size_in"] for r in pre_results if r.get("trim_size_in")],
                "mismatched_pages": [
                    (m["page"], m.get("trim_size_in"), m.get("size_hint", ""))
                    for m in mismatches
                ],
                "size_mismatch": True,
                "size_hint": "; ".join(hints_unique),
                "crop_marks_removed": 0,
                "color_stats": {},
                "out_path": "",
            }]

    return [process_single_page_job(j) for j in page_jobs]


def summarize_detected_sizes(results):
    """Returns sorted list of (count, w_2dp, h_2dp) across all resolved finished sizes."""
    counts = {}
    for r in results:
        sizes = r.get("detected_sizes_in")
        if sizes is None:
            ts = r.get("trim_size_in")
            sizes = [ts] if ts is not None else []
        for ts in sizes:
            if ts is None:
                continue
            key = (round(ts[0], 2), round(ts[1], 2))
            counts[key] = counts.get(key, 0) + 1
    return sorted(((cnt, w, h) for (w, h), cnt in counts.items()), key=lambda x: (-x[0], x[1], x[2]))


def write_batch_reports(results, out_dir, cfg, elapsed, dry_run=False):
    os.makedirs(out_dir, exist_ok=True)
    report_path = os.path.join(out_dir, "batch_report.txt")
    review_path = os.path.join(out_dir, "needs_review.txt")

    ok_count = sum(1 for r in results if r["status"] in ("OK", "FLAGGED"))
    flagged_output_count = sum(1 for r in results if r["status"] == "FLAGGED")
    skipped_count = sum(1 for r in results if r["status"] in ("SKIPPED", "ERROR"))
    review_items = [r for r in results if r["status"] in ("FLAGGED", "SKIPPED", "ERROR")]

    marks_cfg = cfg.get("trim_marks", {})
    marks_line = (
        f"Trim Marks:      ON (Offset {marks_cfg.get('offset_inches', 0.25)}\", "
        f"Length {marks_cfg.get('length_inches', 0.25)}\", "
        f"Weight {marks_cfg.get('weight_pt', 0.25)}pt, Layer '{marks_cfg.get('layer_name', 'Marks')}')"
        if marks_cfg.get("enabled", False)
        else "Trim Marks:      OFF"
    )

    exp_cfg = cfg.get("expected_sizes") or {}
    exp_sizes = exp_cfg.get("sizes") or []
    if exp_sizes:
        exp_str = ", ".join(f'{ew:g}" x {eh:g}"' for ew, eh in exp_sizes)
        rot_str = "ON" if exp_cfg.get("allow_rotated", True) else "OFF"
        tol_val = float(exp_cfg.get("tolerance_inches", DEFAULT_SIZE_TOLERANCE_IN))
        exp_line = f'Expected Size:   {exp_str} (Allow rotated: {rot_str}, Tol: +/-{tol_val:g}")'
    else:
        exp_line = "Expected Size:   OFF (not checked)"

    size_summary = summarize_detected_sizes(results)

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"Cut Path & Rich Black Batch Report - {now_str}",
        f"Mode: {'DRY RUN (no files written)' if dry_run else 'LIVE'}",
        f"Rich Black Spot: {cfg['rich_black']['spot_name']} CMYK {cfg['rich_black']['cmyk']}",
        f"Cut Path Spot:   {cfg['cut_path']['spot_name']} CMYK {cfg['cut_path']['cmyk']} ({cfg['cut_path']['stroke_pt']}pt, Layer '{cfg['cut_path']['layer_name']}')",
        marks_line,
        f"Bleed:           {cfg['bleed_inches']}\" all sides",
        exp_line,
        f"Total Outputs/Pages: {len(results)} | Created: {ok_count} (Flagged: {flagged_output_count}) | Skipped/Error: {skipped_count} | Time: {elapsed:.1f}s",
    ]
    if size_summary:
        lines.append("Sizes Found:")
        for cnt, w_2dp, h_2dp in size_summary:
            lines.append(f'  - {cnt} @ {w_2dp:.2f}" x {h_2dp:.2f}"')
    lines.append("=" * 76)

    for r in results:
        lines.append(f"\n[{r['status']}] {r['file']}  (source: {r['source_file']}, p.{r['page']})")
        sz = r.get("trim_size_in")
        sz_txt = format_size_in(sz[0], sz[1]) if sz else ""
        if r["status"] in ("OK", "FLAGGED"):
            sz_part = f"  |  Detected Size: {sz_txt}" if sz_txt else ""
            lines.append(f"  Trim Source: {r['trim_source']}{sz_part}  |  Marks removed: {r['crop_marks_removed']}")
            if r["reason"]:
                lines.append(f"  Flag Note: {r['reason']}")
            if r["color_stats"]:
                lines.append("  Color conversions:")
                for k, cnt in sorted(r["color_stats"].items()):
                    lines.append(f"    - {k}  ({cnt}x)")
            else:
                lines.append("  Color conversions: none needed")
        else:
            if sz_txt:
                lines.append(f"  Detected Size: {sz_txt}")
            lines.append(f"  Reason: {r['reason']}")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    if review_items:
        rev_lines = [f"Files Requiring Review - {now_str}", "=" * 70]
        for r in review_items:
            if r.get("size_mismatch"):
                tag = "SIZE MISMATCH - SKIPPED"
            elif r["status"] == "FLAGGED":
                tag = "FLAGGED - OUTPUT CREATED"
            else:
                tag = r["status"]
            rev_lines.append(f"{r['file']}  --  [{tag}] {r['reason']}")
        with open(review_path, "w", encoding="utf-8") as f:
            f.write("\n".join(rev_lines) + "\n")
    elif os.path.exists(review_path):
        try:
            os.remove(review_path)
        except OSError:
            pass

    return report_path, review_path if review_items else None
