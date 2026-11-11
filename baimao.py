#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""白膜（位置约定图）—— 从归档的 cover2_lib.py 提取出来的最小可运行子集。

用途：给生图当**参考图**，锁住构图（左上标题留白 / 下 1/3 静物带 / 右侧酒瓶）。
提取是 AST 级的（直接取原文件源码段），所以渲染结果与归档版逐字节一致。
"""
import math
import os

from PIL import Image, ImageDraw

CANVAS_W, CANVAS_H = 1024, 1355

SHAPE = (0, 0, 0)      # _draw_prop 的默认线色占位（实际总会被调用方传入）

BG = (242, 238, 230)

BOTTLE_BOX = (0.56, 0.14, 0.86, 0.90)

TIER_SIZE = {"large": (0.180, 0.125), "mid": (0.115, 0.085),
             "small": (0.058, 0.052), "long": (0.155, 0.028)}

NEUTRAL_SIZE = (0.058, 0.052)

BG_TONES = {
    "light": (242, 238, 230),   # 浅大理石 / 明亮窗光 / 亚麻
    "mid":   (150, 143, 135),   # 暖木 / 赤陶 / 铜盘
    "dark":  (38, 32, 28),      # 深砖墙 / 烛火 / 暗调
}

_K_SHAPE, _K_BDROP, _K_HZ = 0.60, 0.47, 0.42

BACKDROP_SHAPES = {
    "slab": [("rrect", (0.46, 0.18, 0.80, 0.72), 0.030)],
    "wall": [("rrect", (0.40, 0.09, 0.98, 0.64), 0.050)],
    "rock": [("poly", [(0.44, 0.78), (0.46, 0.58), (0.52, 0.44), (0.62, 0.36),
                       (0.76, 0.33), (0.88, 0.38), (0.94, 0.50), (0.93, 0.66), (0.86, 0.78)]),
             ("poly", [(0.78, 0.72), (0.84, 0.54), (0.94, 0.50), (0.96, 0.64), (0.90, 0.74)])],
}

ZINE_PROPS = [
    # ── 左半：顶排小件 → 中排中件 → 底排大件（大件故意放低，避免把整条带顶高）──
    (0.09, 0.712, "behind", "small", 0),
    (0.22, 0.700, "behind", "mid", 0),
    (0.36, 0.716, "behind", "small", 0),
    (0.14, 0.775, "behind", "mid", 0),
    (0.30, 0.762, "behind", "small", 0),
    (0.45, 0.782, "behind", "mid", 0),
    (0.08, 0.843, "behind", "large", 0),
    (0.27, 0.835, "behind", "small", 0),
    (0.41, 0.855, "behind", "large", 0),
    (0.06, 0.900, "behind", "long", -11),
    (0.16, 0.928, "behind", "long", -13),
    (0.34, 0.945, "front", "small", 0),
    (0.48, 0.912, "front", "small", 0),
    # ── 瓶两侧（越瓶身 → 被瓶遮，读作「在瓶后」）──
    (0.60, 0.715, "behind", "small", 0),
    (0.63, 0.805, "behind", "small", 0),
    (0.81, 0.706, "behind", "small", 0),
    (0.84, 0.800, "behind", "small", 0),
    # ── 右侧 ──
    (0.92, 0.755, "behind", "small", 0),
    (0.94, 0.870, "behind", "large", 0),
    # ── 瓶底前面（前景层）──
    (0.57, 0.902, "front", "mid", 0),
    (0.68, 0.930, "front", "small", 0),
    (0.77, 0.900, "front", "small", 0),
    (0.46, 0.958, "front", "small", 0),
]

def _lum(c):
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]

def resolve_bg(tone="light", lum=None):
    """把档位/自定义亮度解析成实际底色（中性灰阶）。"""
    if tone == "custom":
        v = 255 if lum is None else max(0, min(255, int(lum)))
        return (v, v, v)
    return BG_TONES.get(tone, BG_TONES["light"])

def line_colors(bg):
    """线色按对比度自动反推：浅底往黑走、深底往白走，免得白膜自己在底色上看不见。"""
    toward_black = _lum(bg) > 128
    out = []
    for k in (_K_SHAPE, _K_BDROP, _K_HZ):
        if toward_black:
            out.append(tuple(int(round(c * (1 - k))) for c in bg))
        else:
            out.append(tuple(int(round(c + (255 - c) * k)) for c in bg))
    return out[0], out[1], out[2]

def _px(box, W, H):
    x0, y0, x1, y1 = box
    return int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)

def _bottle_pts(W, H, box=None):
    x0, y0, x1, y1 = _px(box or BOTTLE_BOX, W, H)
    cx, w, h = (x0 + x1) / 2, x1 - x0, y1 - y0
    bw, nw = w * 0.60, w * 0.22
    bx0, bx1, nx0, nx1 = cx - bw / 2, cx + bw / 2, cx - nw / 2, cx + nw / 2
    base_y, sy, nt = y1 - h * 0.02, y0 + h * 0.26, y0 + h * 0.04
    return [(nx0, nt), (nx1, nt), (nx1, sy), (bx1, sy + h * 0.03), (bx1, base_y),
            (bx0, base_y), (bx0, sy + h * 0.03), (nx0, sy)]

def _rot_ellipse(cx, cy, a, b, rot, n=56):
    th = math.radians(rot)
    pts = []
    for i in range(n):
        t = 2 * math.pi * i / n
        x, y = a * math.cos(t), b * math.sin(t)
        pts.append((cx + x * math.cos(th) - y * math.sin(th),
                    cy + x * math.sin(th) + y * math.cos(th)))
    return pts

def _draw_prop(d, prop, mode, W, H, color=None, width=3):
    cx_f, cy_f, _g, tier, rot = prop
    w_f, h_f = NEUTRAL_SIZE if mode == "neutral" else TIER_SIZE[tier]
    d.polygon(_rot_ellipse(cx_f * W, cy_f * H, w_f * W / 2, h_f * H / 2, rot),
              outline=color or SHAPE, width=width)

def render_baimao(out_path, props_mode="tier", horizon=None, backdrop="slab",
                  canvas=(CANVAS_W, CANVAS_H), bg_tone="light", bg_lum=None, props=None,
                  bottle_box=None, bottle_clear=False):
    """三层遮挡白膜：背景层 → 后半组道具 → 酒瓶(底色遮罩) → 前半组道具。

    bg_tone: light / mid / dark / custom（配 bg_lum 0~255），**必须与提示词的场景明暗一致**。
    否则（米白底 + "深色酒窖"提示词）模型会把背景左右分裂 —— 实测左 235 / 右 42，
    文字连带看不见。底色定了之后，线色按对比度自动反推（浅底往黑走、深底往白走）。
    """
    W, H = canvas
    bg = resolve_bg(bg_tone, bg_lum)
    c_shape, c_bdrop, c_hz = line_colors(bg)
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)
    if horizon is not None:
        y = int(horizon * H)
        d.line([(0, y), (W, y)], fill=c_hz, width=2)
    if backdrop and backdrop != "none":
        for sh in BACKDROP_SHAPES.get(backdrop, []):
            if sh[0] == "rrect":
                d.rounded_rectangle(list(_px(sh[1], W, H)), radius=int(sh[2] * W),
                                    outline=c_bdrop, width=3)
            else:
                d.polygon([(x * W, y * H) for x, y in sh[1]], outline=c_bdrop, width=3)
    for p in (props or PROPS):
        if p[2] == "behind":
            _draw_prop(d, p, props_mode, W, H, color=c_shape)
    if bottle_clear:
        # 酒瓶保真模式：**什么都不画**。
        # 试过画虚线标位 —— 模型会把那个虚线框当成「浅色矩形面板」照着画出来，
        # 结果合成后酒瓶外面多一圈可见的矩形。留白靠提示词，不靠标记。
        pass
    else:
        d.polygon(_bottle_pts(W, H, bottle_box), fill=bg, outline=c_shape, width=4)
    for p in (props or PROPS):
        if p[2] == "front":
            _draw_prop(d, p, props_mode, W, H, color=c_shape)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    img.save(out_path)
    return out_path

def render_baimao_zine(out_path, canvas=(CANVAS_W, CANVAS_H), bg_tone="light",
                       props_mode="tier", bottle_box=None, bottle_clear=False):
    """Zine 版式白膜 —— **直接照搬「封面创作-2」的构图骨架**：

      - 道具铺满整个下半部分（横跨全宽），绕在酒瓶周围、有前有后、部分被瓶遮
      - 三层遮挡：后半组道具 → 酒瓶（底色遮罩）→ 前半组道具
      - 底色用 zine 的纸面浅调

    只画前景元素位置（不画文字框 —— 底图必须无字，文字由脚本叠）。
    zine 的「背景抽象面板」由提示词负责，所以白膜不画 backdrop。
    """
    return render_baimao(out_path, props_mode=props_mode, horizon=None,
                         backdrop="none", canvas=canvas, bg_tone=bg_tone, props=ZINE_PROPS,
                         bottle_box=bottle_box, bottle_clear=bottle_clear)

def _dashed_rect(d, box, color, dash=14, gap=10, width=2):
    """虚线矩形：白膜里标出「这块保持干净」的瓶位。"""
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    for x in range(x0, x1, dash + gap):
        d.line([(x, y0), (min(x + dash, x1), y0)], fill=color, width=width)
        d.line([(x, y1), (min(x + dash, x1), y1)], fill=color, width=width)
    for y in range(y0, y1, dash + gap):
        d.line([(x0, y), (x0, min(y + dash, y1))], fill=color, width=width)
        d.line([(x1, y), (x1, min(y + dash, y1))], fill=color, width=width)
