#!/usr/bin/env python3
"""MOSS 宣传片生成器：真实 CLI 实录 + 动态字卡 + 中文旁白 + 烧录字幕 + 环境垫乐。

用法：
  venv/bin/python promo/build_video.py tts      # 合成旁白（say/Tingting）
  venv/bin/python promo/build_video.py render   # 渲染全部帧 + 音频混音
  venv/bin/python promo/build_video.py assemble # ffmpeg 合成 MP4
  venv/bin/python promo/build_video.py all      # 上述全部

产物：promo/build/moss_promo.mp4（1920x1080@24fps）
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
BUILD = HERE / "build"
OUT = BUILD / "outputs"
AUDIO = BUILD / "audio"
FRAMES = BUILD / "frames"
MOVIE = BUILD / "moss_promo.mp4"

sys.path.insert(0, str(HERE))
from narration import SEGMENTS  # noqa: E402

# ── 画布与风格 ─────────────────────────────────────────────────
W, H, FPS = 1920, 1080, 24
BG_TOP, BG_BOT = (10, 14, 20), (14, 19, 28)
INK = (229, 231, 235)
DIM = (110, 122, 138)
CYAN, GREEN, RED, AMBER, PURPLE, TEAL = (56, 189, 248), (52, 199, 123), (239, 85, 85), (245, 176, 66), (150, 96, 240), (45, 212, 191)
PANEL = (16, 22, 32)

F_MENLO = "/System/Library/Fonts/Menlo.ttc"
F_HEI_M = "/System/Library/Fonts/STHeiti Medium.ttc"
F_HEI_L = "/System/Library/Fonts/STHeiti Light.ttc"

_font_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def F(path: str, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(path, size)
    return _font_cache[key]


def is_cjk(ch: str) -> bool:
    o = ord(ch)
    return ch == "\u3000" or 0x2E80 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFFEF


def text_w(s: str, size: int, hei: bool = False) -> float:
    """混排宽度：ASCII/Menlo，CJK/STHeiti（ hei=True 时整串用黑体）。"""
    fm = F(F_HEI_M if hei else F_MENLO, size)
    fh = F(F_HEI_M, size)
    return sum((fh if is_cjk(c) else fm).getlength(c) for c in s)


def draw_text(d: ImageDraw.ImageDraw, xy, s: str, size: int, fill, hei: bool = False):
    x, y = xy
    fm = F(F_HEI_M if hei else F_MENLO, size)
    fh = F(F_HEI_M, size)
    for c in s:
        f = fh if is_cjk(c) else fm
        d.text((x, y), c, font=f, fill=fill)
        x += f.getlength(c)


def wrap(s: str, size: int, max_w: float, hei: bool = False) -> list[str]:
    lines, cur, cur_w = [], "", 0.0
    for c in s:
        w = text_w(c, size, hei)
        if cur_w + w > max_w and cur:
            lines.append(cur)
            cur, cur_w = c, w
        else:
            cur += c
            cur_w += w
    if cur:
        lines.append(cur)
    return lines


# ── 背景与全局层 ───────────────────────────────────────────────

def make_bg() -> Image.Image:
    bg = Image.new("RGB", (W, H))
    px = bg.load()
    for yy in range(H):
        k = yy / H
        r = int(BG_TOP[0] + (BG_BOT[0] - BG_TOP[0]) * k)
        g = int(BG_TOP[1] + (BG_BOT[1] - BG_TOP[1]) * k)
        b = int(BG_TOP[2] + (BG_BOT[2] - BG_TOP[2]) * k)
        for_xx = (r, g, b)
        for xx in range(W):
            px[xx, yy] = for_xx
    d = ImageDraw.Draw(bg, "RGBA")
    step = 64
    for xx in range(0, W, step):
        d.line([(xx, 0), (xx, H)], fill=(255, 255, 255, 5))
    for yy in range(0, H, step):
        d.line([(0, yy), (W, yy)], fill=(255, 255, 255, 5))
    return bg


def make_vignette() -> Image.Image:
    v = Image.new("L", (W, H), 0)
    dv = ImageDraw.Draw(v)
    dv.ellipse([-W * 0.25, -H * 0.25, W * 1.25, H * 1.25], fill=255)
    v = v.filter(ImageFilter.GaussianBlur(160))
    black = Image.new("RGB", (W, H), (0, 0, 0))
    out = black.copy()
    out.paste(BG_IMG, (0, 0), v)
    return out  # 黑色 vignette 底 + 中心透出 bg


BG_IMG = make_bg()
VIGNETTE = make_vignette()


def base_frame() -> Image.Image:
    return VIGNETTE.copy()


# ── 终端窗口 ──────────────────────────────────────────────────

def line_color(line: str, is_cmd: bool) -> tuple:
    if is_cmd:
        return (15, 185, 130)
    s = line.strip()
    if s.startswith("❌") or "Errors:" == s:
        return RED
    if s.startswith("⚠") or "Warnings:" == s:
        return AMBER
    if "role_aligned" in s or "✓" in s:
        return GREEN
    if "role_misaligned" in s or "越权" in s or "改派" in s:
        return RED
    if "role_unregistered" in s or "不在组织词汇表" in s or "词汇表" in s and "请使用" in s:
        return AMBER
    if s.startswith("Summary") or s.startswith("通用岗位") or s.startswith(" Classification".strip()):
        return INK
    if set(s) <= set("┏┓┗┛┃━╋┫┣┳┴╇┡┝┆┼─│╭╮╯╰┤├┬┴"):
        return (86, 98, 114)
    if s and (s[0].isupper() or s.startswith("通用")) and len(s) < 40:
        return CYAN
    return (203, 213, 225)


def load_terminal_text(path: Path, max_lines: int = 22, drop_empty: bool = False,
                       cut_at: str | None = None) -> list[str]:
    """载入实录文本（COLUMNS=200 捕获，无折行）；hermit 过滤空键并截断 Breakdown 段。"""
    lines = [ln.replace("❌", "✗") for ln in path.read_text(encoding="utf-8").rstrip().splitlines()]
    if drop_empty:
        keep = []
        for ln in lines:
            s = ln.strip()
            if s.endswith("[]") and "role_" not in s:
                continue
            keep.append(ln)
        lines = keep
    if cut_at:
        for i, ln in enumerate(lines):
            if ln.strip().startswith(cut_at):
                lines = lines[:i]
                break
    return lines[:max_lines]


def _disp_w(s: str) -> float:
    return sum(2 if is_cjk(c) else 1 for c in s)


def draw_terminal(base: Image.Image, title: str, lines: list[str], revealed: float,
                  size: int = 26, cmd: str = "", top: int = 120) -> None:
    """画终端窗口（含流量灯），前 revealed∈[0,1] 比例的字符已打出；超高内容裁剪。"""
    lh = int(size * 1.36)
    max_body_h = H - top - 200          # 底部留给字幕区
    fit_lines = max(1, (max_body_h - 102) // lh)
    lines = lines[:fit_lines]
    body_w = min(int(text_w(max(lines, key=lambda l: _disp_w(l), default=""), size)) + 56, W - 220)
    body_w = max(body_w, 760)
    body_h = 68 + lh * len(lines) + 34
    x0 = (W - body_w) // 2
    y0 = top
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dl = ImageDraw.Draw(layer)
    dl.rounded_rectangle([x0 + 14, y0 + 18, x0 + body_w + 14, y0 + body_h + 18], 18, fill=(0, 0, 0, 130))
    dl.rounded_rectangle([x0, y0, x0 + body_w, y0 + body_h], 18, fill=(13, 17, 23, 246), outline=(48, 54, 66, 255), width=1)
    for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        dl.ellipse([x0 + 22 + i * 30, y0 + 20, x0 + 38 + i * 30, y0 + 36], fill=c + (255,))
    draw_text(dl, (x0 + body_w // 2 - text_w(title, 20, True) / 2, y0 + 16), title, 20, (140, 152, 168), hei=True)
    dl.line([(x0, y0 + 56), (x0 + body_w, y0 + 56)], fill=(34, 40, 50, 255))
    if cmd:
        draw_text(dl, (x0 + 28, y0 + 74), "$ ", 24, GREEN)
        draw_text(dl, (x0 + 28 + text_w("$ ", 24), y0 + 74), cmd, 24, (225, 232, 240))
    total = sum(len(l) for l in lines) + 1
    budget = int(total * revealed)
    y = y0 + 74 + (34 if cmd else 0)
    remaining = budget
    for ln in lines:
        if remaining <= 0:
            break
        show = ln if remaining >= len(ln) else ln[:remaining]
        remaining -= len(ln)
        col = line_color(ln, False)
        if cmd and ln is lines[0]:
            col = (225, 232, 240)
        draw_text(dl, (x0 + 28, y), show, size, col)
        y += lh
    base.paste(Image.alpha_composite(base.convert("RGBA"), layer).convert("RGB"))


# ── 通用字卡 / 排版 ────────────────────────────────────────────

def fade_alpha(t: float, dur: float, fin: float = 0.3, fout: float = 0.3) -> float:
    return min(1.0, t / fin, (dur - t) / fout)


def apply_fade(base: Image.Image, a: float) -> None:
    if a >= 0.999:
        return
    black = Image.new("RGB", base.size, (4, 6, 10))
    Image.blend(black, base, max(0.0, a))


def center_text(base: Image.Image, y: int, s: str, size: int, fill, hei: bool = True,
                tracking: float = 0.0) -> None:
    d = ImageDraw.Draw(base)
    w = text_w(s, size, hei) + tracking * max(0, len(s) - 1)
    draw_text(d, ((W - w) / 2, y), s, size, fill, hei)


def big_title(base: Image.Image, y: int, s: str, size: int, fill=INK, accent: str | None = None):
    d = ImageDraw.Draw(base)
    center_text(base, y, s, size, fill)
    if accent:
        underline_w = min(int(text_w(s, size, True) * 0.42), 520)
        d.rounded_rectangle([(W - underline_w) / 2, y + size + 26, (W + underline_w) / 2, y + size + 32], 3, fill=accent)


def draw_logo(base: Image.Image, cy: int, scale: float = 1.0, tagline: str | None = None) -> None:
    size = int(210 * scale)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dl = ImageDraw.Draw(layer)
    s = "MOSS"
    fm = F(F_HEI_M, size)
    w = fm.getlength(s)
    x0 = (W - w) / 2
    grad = Image.new("RGBA", (int(w) + 8, size + 40), 0)
    gd = ImageDraw.Draw(grad)
    for yy in range(size + 40):
        k = yy / (size + 40)
        gd.line([(0, yy), (int(w) + 8, yy)], fill=(int(45 + (229 - 45) * k), int(212 + (231 - 212) * k), int(191 + (235 - 191) * k), 255))
    mask = Image.new("L", (int(w) + 8, size + 40), 0)
    md = ImageDraw.Draw(mask)
    md.text((4, 6), s, font=fm, fill=255)
    layer.paste(grad, (int(x0), cy - size // 2), mask)
    if tagline:
        draw_text(dl, ((W - text_w(tagline, 34, True)) / 2, cy + int(size * 0.62)), tagline, 34, (150, 162, 178), hei=True)
    base.paste(Image.alpha_composite(base.convert("RGBA"), layer).convert("RGB"))


def card(base: Image.Image, rect, title: str, sub: str, accent, alpha: float, scale: float = 1.0):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dl = ImageDraw.Draw(layer)
    x0, y0, x1, y1 = [int(v) for v in rect]
    if scale != 1.0:
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        x0, x1 = int(cx - (cx - x0) * scale), int(cx + (x1 - cx) * scale)
        y0, y1 = int(cy - (cy - y0) * scale), int(cy + (y1 - cy) * scale)
    a = int(255 * alpha)
    dl.rounded_rectangle([x0, y0, x1, y1], 18, fill=(16, 22, 32, a), outline=accent + (int(a * 0.8),), width=2)
    draw_text(dl, (x0 + 34, y0 + 26), title, 40, INK + (a,), hei=True)
    draw_text(dl, (x0 + 34, y0 + 92), sub, 27, (146, 158, 174, a), hei=True)
    base.paste(Image.alpha_composite(base.convert("RGBA"), layer).convert("RGB"))


# ── 字幕 ──────────────────────────────────────────────────────

def draw_caption(base: Image.Image, text: str, alpha: float = 1.0) -> None:
    if not text:
        return
    size = 40
    lines = wrap(text, size, 1500, hei=True)
    if len(lines) > 2:
        mid = len(lines) // 2
        lines = ["".join(lines[:mid]), "".join(lines[mid:])]
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dl = ImageDraw.Draw(layer)
    lh = size + 16
    y = H - 110 - lh * (len(lines) - 1)
    a = int(255 * alpha)
    for ln in lines:
        w = text_w(ln, size, True)
        x = (W - w) / 2
        dl.rounded_rectangle([x - 22, y - 8, x + w + 22, y + size + 12], 10, fill=(6, 9, 14, int(150 * alpha)))
        draw_text(dl, (x, y), ln, size, (238, 241, 245, a), hei=True)
        y += lh
    base.paste(Image.alpha_composite(base.convert("RGBA"), layer).convert("RGB"))


def caption_plan(seg_idx: int, scene_start: float, audio_dur: float, scene_dur: float):
    """段内字幕计划：[(start, end, text)]，按句长占比分配旁白时长。"""
    _, _, caps = SEGMENTS[seg_idx]
    total = sum(len(c) for c in caps)
    t0 = scene_start + 0.45
    plan, cur = [], t0
    for i, c in enumerate(caps):
        share = len(c) / total * audio_dur
        end = cur + share if i < len(caps) - 1 else scene_start + scene_dur - 0.25
        plan.append((cur, end, c))
        cur = end
    return plan


# ── 场景视觉 ──────────────────────────────────────────────────

def ease(k: float) -> float:
    k = min(1.0, max(0.0, k))
    return 1 - (1 - k) ** 3


def v_hook(base, t, dur, rng):
    a = fade_alpha(t, dur)
    apply_fade(base, a)
    lines = ["会议结束了。", "", "然后呢？"]
    total = sum(len(l) for l in lines)
    budget = int(total * min(1.0, t / (dur * 0.4)))
    y = 380
    for ln in lines:
        if budget <= 0:
            break
        show = ln[:budget]
        budget -= len(ln)
        col = INK if ln != "然后呢？" else CYAN
        d = ImageDraw.Draw(base)
        w = text_w(show, 88, True)
        draw_text(d, ((W - text_w(ln, 88, True)) / 2, y), show, 88, col, hei=True)
        y += 150
    if t > dur * 0.5:
        k = ease((t - dur * 0.5) / (dur * 0.28))
        center_text(base, int(700 + 20 * (1 - k)), "—— 大多数决策，死在散会的那一刻", 40, (146, 158, 174))


def v_era(base, t, dur, rng):
    a = fade_alpha(t, dur)
    apply_fade(base, a)
    rows = [("1990s", "ERP · 管资源", False), ("2000s", "CRM · 管客户", False),
            ("2010s", "OA · 管流程", False), ("现在", "？ · 管决策", True)]
    y = 300
    d = ImageDraw.Draw(base)
    for era, sysname, hot in rows:
        k = ease((t - 0.25 - rows.index((era, sysname, hot)) * 0.26) / 0.42)
        if k <= 0:
            y += 120
            continue
        col = TEAL if hot else DIM
        draw_text(d, (int(430 + 40 * (1 - k)), y), era, 44, col, hei=True)
        draw_text(d, (760, y), sysname, 44, INK if not hot else TEAL, hei=True)
        if hot:
            d.rounded_rectangle([700, y - 12, 720, y + 48], 4, fill=TEAL)
        y += 120
    if t > dur * 0.55:
        qk = ease((t - dur * 0.55) / (dur * 0.3))
        for i, q in enumerate(["谁负责？", "进展如何？", "逾期了谁来催？"]):
            alpha = max(0.0, qk * 3 - i)
            if alpha <= 0:
                continue
            d = ImageDraw.Draw(base)
            draw_text(d, (1180, 320 + i * 90), q, 40, (146 + int((RED[0] - 146) * alpha), 158, 174), hei=True)


def v_logo(base, t, dur, rng):
    apply_fade(base, fade_alpha(t, dur))
    k = ease(t / (dur * 0.4))
    draw_logo(base, 380, scale=0.6 + 0.4 * k, tagline=None if k < 0.9 else "把决策，变成第一管理对象")
    if t > dur * 0.45:
        center_text(base, 700, "ERP 管资源 · CRM 管客户 · OA 管流程 · MOSS 管决策", 38, (150, 162, 178))
    if t > dur * 0.62:
        center_text(base, 780, "OWL 2 DL 本体 · HermiT 推理机 · 不是待办清单", 34, CYAN)


def v_ironlaw(base, t, dur, rng):
    apply_fade(base, fade_alpha(t, dur))
    big_title(base, 240, "一 条 铁 律", 54, INK, accent=TEAL)
    k1 = ease((t - 0.45) / 0.45)
    k2 = ease((t - 0.9) / 0.45)
    if k1 > 0:
        card(base, (330, 380, 930, 640), "LLM · 大模型", "只做提取：周报 · 纪要 · 邮件 → 结构化决策", CYAN, k1, scale=0.94 + 0.06 * k1)
    if k2 > 0:
        card(base, (990, 380, 1590, 640), "推理机 · HermiT", "只做裁判：P0–P4 · 治理完备 · 越权判定", PURPLE, k2, scale=0.94 + 0.06 * k2)
    if t > dur * 0.6:
        center_text(base, 720, "LLM 永不进入推理链", 46, RED)


def v_terminal(path: Path, cmd: str, title: str, size: int = 26, max_lines: int = 20,
               drop_empty: bool = False, cut_at: str | None = None):
    lines = ["$ " + cmd] + load_terminal_text(path, max_lines, drop_empty, cut_at)
    def fn(base, t, dur, rng):
        apply_fade(base, fade_alpha(t, dur))
        typ = min(1.0, t / (dur * 0.52))
        k = ease(min(1.0, t / 0.5))
        layer = base.copy()
        draw_terminal(layer, title, lines, typ, size=size)
        if k < 1.0:
            apply_fade(layer, 0.3 + 0.7 * k)
        base.paste(layer)
    return fn


def v_org_cards(base, t, dur, rng):
    apply_fade(base, fade_alpha(t, dur))
    big_title(base, 200, "内置 4 个典型公司原型", 50, INK, accent=TEAL)
    archs = [("化学制药企业", "医药 · 5 专业岗位", TEAL), ("三级综合医院", "医疗 · 5 专业岗位", CYAN),
             ("动力电池企业", "汽车 · 4 专业岗位", AMBER), ("互联网医疗平台", "互联网 · 4 专业岗位", PURPLE)]
    pos = [(350, 330), (1010, 330), (350, 600), (1010, 600)]
    for i, ((name, sub, col), (x, y)) in enumerate(zip(archs, pos)):
        k = ease((t - 0.3 - i * 0.3) / 0.45)
        if k > 0:
            card(base, (x, y, x + 560, y + 210), name, sub, col, k, scale=0.92 + 0.08 * k)
    if t > dur * 0.62:
        kk = ease((t - dur * 0.62) / 0.4)
        d = ImageDraw.Draw(base)
        draw_text(d, (int(560 + 30 * (1 - kk)), 860), "$ MOSS_ARCHETYPE=pharma   # 换公司 = 换一个环境变量", 36, GREEN)


def v_architecture(base, t, dur, rng):
    apply_fade(base, fade_alpha(t, dur))
    big_title(base, 170, "零侵入接入 · 双向治理", 50, INK, accent=TEAL)
    stages = [
        ("输入层", "邮件 IMAP · 文档 Docx/PDF · CLI · Web", CYAN),
        ("提取流水线", "LangGraph 并行 · 词汇表注入 · LLM 只做提取", GREEN),
        ("治理运行时", "完备性检查 · 心跳 · 逾期告警 · 自动升级", AMBER),
        ("本体推理", "OWL 2 DL · HermiT · 23 定义类 · fallback 等价", PURPLE),
    ]
    y = 300
    d = ImageDraw.Draw(base)
    for i, (title, sub, col) in enumerate(stages):
        k = ease((t - 0.28 - i * 0.42) / 0.45)
        if k <= 0:
            y += 165
            continue
        x0, x1 = int(560 + 60 * (1 - k)), 1360
        d = ImageDraw.Draw(base)
        d.rounded_rectangle([x0, y, x1, y + 120], 16, fill=PANEL, outline=col, width=2)
        draw_text(d, (x0 + 34, y + 18), title, 38, col, hei=True)
        draw_text(d, (x0 + 34, y + 72), sub, 27, (150, 162, 178))
        if i < 3 and k >= 0.9:
            kk = ease((t - 0.28 - (i + 1) * 0.42 + 0.28) / 0.25)
            if kk > 0:
                ay = y + 120
                d.line([(960, ay), (960, ay + 30)], fill=col, width=3)
                d.polygon([(948, ay + 26), (972, ay + 26), (960, ay + 42)], fill=col)
        y += 165
    if t > dur * 0.7:
        center_text(base, 970, "无 Java → 纯 Python fallback（同一份本体派生，绝不漂移）", 32, DIM)


def v_vision(base, t, dur, rng):
    apply_fade(base, fade_alpha(t, dur))
    k = ease(t / (dur * 0.5))
    lines = [("优先级不由人定，", INK), ("问责不靠嗓门。", INK), ("", INK),
             ("当决策成为被治理的对象，", TEAL), ("组织第一次拥有了自己的决策记忆。", TEAL)]
    y = 330
    for i, (ln, col) in enumerate(lines):
        a = max(0.0, ease((t - 0.25 - i * 0.32) / 0.42))
        if a <= 0:
            y += 96
            continue
        d = ImageDraw.Draw(base)
        draw_text(d, ((W - text_w(ln, 56, True)) / 2 + int(26 * (1 - a)), y), ln, 56,
                  tuple(int(c * (0.35 + 0.65 * a)) for c in col), hei=True)
        y += 96


def v_outro(base, t, dur, rng):
    apply_fade(base, fade_alpha(t, dur))
    draw_logo(base, 360, scale=0.82, tagline="把决策，变成第一管理对象")
    k = ease((t - 0.8) / 0.5)
    if k > 0:
        d = ImageDraw.Draw(base)
        d.rounded_rectangle([(W - 760) // 2, 640, (W + 760) // 2, 700], 14, fill=PANEL, outline=(48, 54, 66), width=1)
        draw_text(d, ((W - text_w("$ git clone github.com/georgewangchn/MOSS", 30)) / 2, 650),
                  "$ git clone github.com/georgewangchn/MOSS", 30, GREEN)
        center_text(base, 740, "Code: MIT · Protocol: CC BY 4.0 · 46 tests passing · CI green", 30, DIM)
    if t > dur * 0.5:
        center_text(base, 850, "OntologyOps 方法论参考实现", 28, (110, 122, 138))


# ── 音频：TTS + 垫乐 ──────────────────────────────────────────

VOICE = "zh-CN-YunxiNeural"
VOICE_RATE = "-8%"


def _tts_edge(text: str, wav: Path) -> None:
    import asyncio

    import edge_tts

    async def run():
        c = edge_tts.Communicate(text, VOICE, rate=VOICE_RATE)
        await c.save(str(wav.with_suffix(".mp3")))

    asyncio.run(run())
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav.with_suffix(".mp3")),
                    "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)], check=True)
    wav.with_suffix(".mp3").unlink()


def _tts_say(text: str, wav: Path) -> None:
    tmp = AUDIO / f"tmp_{wav.stem}.aiff"
    subprocess.run(["say", "-v", "Tingting", "-r", "165", "-o", str(tmp), text], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp),
                    "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)], check=True)
    tmp.unlink()


def synth_tts(force: bool = False) -> list[Path]:
    AUDIO.mkdir(parents=True, exist_ok=True)
    try:
        import edge_tts  # noqa: F401
        engine = "edge"
    except ImportError:
        engine = "say"
    outs = []
    for sid, text, _ in SEGMENTS:
        wav = AUDIO / f"seg_{sid}.wav"
        if wav.exists() and not force:
            outs.append(wav)
            continue
        (_tts_edge if engine == "edge" else _tts_say)(text, wav)
        outs.append(wav)
    print(f"TTS engine: {engine} ({VOICE if engine == 'edge' else 'Tingting'})")
    return outs


def wav_duration(p: Path) -> float:
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                   "-of", "csv=p=0", str(p)]).decode().strip()
    return float(out)


def read_wav(p: Path) -> np.ndarray:
    with wave.open(str(p), "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return data


def synth_bgm(total: float) -> np.ndarray:
    """温暖垫乐：Am–F–C–G 琶音 + 长音铺底，低电平。"""
    sr = 24000
    n = int(total * sr)
    t = np.arange(n) / sr
    chords = [
        [110.0, 164.81, 220.0, 261.63],   # Am
        [87.31, 174.61, 220.0, 261.63],   # F
        [65.41, 130.81, 196.0, 261.63],   # C
        [98.0, 196.0, 246.94, 293.66],    # G
    ]
    seg_len, xf = 5.5, 1.4
    out = np.zeros(n, dtype=np.float32)
    idx = 0
    start = 0.0
    while start < total:
        chord = chords[idx % len(chords)]
        s0 = int(start * sr)
        s1 = min(int((start + seg_len + xf) * sr), n)
        seg_t = t[s0:s1] - start
        env = np.clip(seg_t / xf, 0, 1) * np.clip((seg_len + xf - seg_t) / xf, 0, 1)
        piece = np.zeros_like(seg_t)
        for f0 in chord:
            piece += 0.32 * np.sin(2 * np.pi * f0 * seg_t)
            piece += 0.18 * np.sin(2 * np.pi * f0 * 1.003 * seg_t + 0.7)
        # 每 2s 一次柔和拨音（八度）
        pluck_t = seg_t % 1.15
        pluck = np.exp(-pluck_t * 3.2) * np.sin(2 * np.pi * chord[2] * 2 * seg_t) * 0.10
        out[s0:s1] += ((piece * 0.24 + pluck) * env).astype(np.float32)
        start += seg_len
        idx += 1
    fade = int(3.0 * sr)
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return out * 0.19


def build_mix(scene_starts: list[float], seg_durs: list[float]) -> Path:
    sr = 24000
    total = scene_starts[-1] + seg_durs[-1] + 1.6
    narr = np.zeros(int(total * sr) + sr, dtype=np.float32)
    mask = np.zeros_like(narr)
    for i, (sid, text, _) in enumerate(SEGMENTS):
        seg = read_wav(AUDIO / f"seg_{sid}.wav")
        at = int((scene_starts[i] + 0.45) * sr)
        narr[at:at + len(seg)] += seg
        mask[at:at + len(seg)] = 1.0
    k = int(0.35 * sr)
    kernel = np.ones(k) / k
    smooth = np.convolve(mask, kernel, mode="same")
    bgm = synth_bgm(float(narr.shape[0] / sr))
    duck = 1.0 - 0.45 * smooth
    mix = narr * 1.0 + bgm * duck
    peak = np.max(np.abs(mix)) or 1.0
    if peak > 0.92:
        mix *= 0.92 / peak
    pcm = (np.clip(mix, -1, 1) * 32767).astype(np.int16)
    out = AUDIO / "mix.wav"
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return out


# ── 时间轴与渲染 ──────────────────────────────────────────────

TERMINAL_SCENES = {
    "s5": dict(path=OUT / "compile.txt", cmd="moss compile", title="moss — compile",
               size=25, max_lines=18, drop_empty=False),
    "s6": dict(path=OUT / "hermit.txt", cmd="moss hermit", title="moss — hermit · 23 result_keys",
               size=24, max_lines=26, drop_empty=True, cut_at="Per-Decision Breakdown"),
}


def scene_table(seg_durs: list[float]):
    """每段时长 = 旁白 + 头尾呼吸；返回 (durs, starts)。"""
    pads = [2.3, 1.3, 1.5, 1.5, 1.3, 1.3, 2.4, 1.3, 1.3, 2.1, 3.0]
    durs = [d + p for d, p in zip(seg_durs, pads)]
    starts = [sum(durs[:i]) for i in range(len(durs))]
    return durs, starts


def render_frame(t: float, scene_starts: list[float], scene_durs: list[float], caps_plans) -> Image.Image:
    idx = len(scene_durs) - 1
    for i, s0 in enumerate(scene_starts):
        if s0 <= t < s0 + scene_durs[i] or i == len(scene_durs) - 1:
            idx = i
            if t < s0 + scene_durs[i]:
                break
    base = base_frame()
    lt = t - scene_starts[idx]
    dur = scene_durs[idx]

    if idx == 0:
        v_hook(base, lt, dur, None)
    elif idx == 1:
        v_era(base, lt, dur, None)
    elif idx == 2:
        v_logo(base, lt, dur, None)
    elif idx == 3:
        v_ironlaw(base, lt, dur, None)
    elif idx in (4, 5):
        v_terminal(**TERMINAL_SCENES["s5" if idx == 4 else "s6"])(base, lt, dur, None)
    elif idx == 6:
        if lt < dur * 0.52:
            v_terminal(OUT / "org_show.txt", "moss org show pharma", "moss — org show", 24, 16)(base, lt, dur * 0.52, None)
        else:
            v_org_cards(base, lt - dur * 0.52, dur * 0.48, None)
    elif idx == 7:
        v_architecture(base, lt, dur, None)
    elif idx == 8:
        apply_fade(base, fade_alpha(lt, dur))
        big_title(base, 200, "开箱降级 · 功能零损失", 50, INK, accent=TEAL)
        k = ease((lt - 0.4) / 0.6)
        if k > 0:
            card(base, (380, 360, 940, 560), "无 Java", "纯 Python fallback · 同一本体派生", GREEN, k, scale=0.94 + 0.06 * k)
        k2 = ease((lt - 1.0) / 0.6)
        if k2 > 0:
            card(base, (980, 360, 1540, 560), "无 LLM", "治理照常运转 · 仅停提取", CYAN, k2, scale=0.94 + 0.06 * k2)
        if lt > dur * 0.55:
            center_text(base, 680, "开源工具链，完整落地", 44, INK)
    elif idx == 9:
        v_vision(base, lt, dur, None)
    else:
        v_outro(base, lt, dur, None)

    # 字幕
    for cs, ce, ctext in caps_plans[idx]:
        if cs <= t < ce:
            a = min(1.0, (t - cs) / 0.22, (ce - t) / 0.22)
            draw_caption(base, ctext, max(0.0, a))
            break

    # 全片首尾黑场
    fa = fade_alpha(t, sum(scene_durs), 0.6, 1.2)
    if fa < 0.999:
        apply_fade(base, fa)
    return base


def cmd_render():
    wavs = synth_tts()
    seg_durs = [wav_duration(w) for w in wavs]
    durs, starts = scene_table(seg_durs)
    total = starts[-1] + durs[-1]
    print(f"总时长 {total:.1f}s ≈ {int(total // 60)}:{int(total % 60):02d} · 帧数 {int(total * FPS)}")

    caps = [caption_plan(i, starts[i], seg_durs[i], durs[i]) for i in range(len(durs))]

    mix = build_mix(starts, seg_durs)
    print(f"音频混合完成: {mix}")

    if FRAMES.exists():
        shutil.rmtree(FRAMES)
    FRAMES.mkdir(parents=True)
    n = int(total * FPS)
    for i in range(n):
        t = i / FPS
        frame = render_frame(t, starts, durs, caps)
        frame.save(FRAMES / f"{i:05d}.jpg", quality=95)
        if i % 240 == 0:
            print(f"  帧 {i}/{n} ({t:.0f}s)")
    print("渲染完成")


def cmd_qc(timestamps: list[float]):
    """渲染指定时间点单帧到 build/qc/ 供目检。"""
    wavs = synth_tts()
    seg_durs = [wav_duration(w) for w in wavs]
    durs, starts = scene_table(seg_durs)
    caps = [caption_plan(i, starts[i], seg_durs[i], durs[i]) for i in range(len(durs))]
    qc = BUILD / "qc"
    qc.mkdir(parents=True, exist_ok=True)
    for ts in timestamps:
        frame = render_frame(ts, starts, durs, caps)
        p = qc / f"t{int(ts):03d}.jpg"
        frame.save(p, quality=92)
        print(f"QC {ts:>6.1f}s -> {p}")


def cmd_assemble():
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS),
           "-i", str(FRAMES / "%05d.jpg"), "-i", str(AUDIO / "mix.wav"),
           "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-shortest", MOVIE]
    subprocess.run(cmd, check=True)
    dur = wav_duration(MOVIE)
    print(f"成片: {MOVIE}  {dur:.1f}s  {MOVIE.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "all"
    if action == "tts":
        synth_tts()
        print("TTS 完成")
    elif action == "qc":
        stamps = [float(x) for x in sys.argv[2:]] or [6, 20, 40, 58, 78, 100, 120, 140, 160, 180, 200]
        cmd_qc(stamps)
    elif action == "render":
        cmd_render()
    elif action == "assemble":
        cmd_assemble()
    elif action == "all":
        synth_tts()
        print("TTS 完成")
        cmd_render()
        cmd_assemble()
