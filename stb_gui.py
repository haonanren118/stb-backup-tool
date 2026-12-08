#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
stb_gui.py —— 机顶盒备份工具 图形界面

视觉对齐原「全能机顶盒备份工具 v4.3.0」：
  字体统一微软雅黑、11pt 正文与数值、组框标题压在边框线上、
  圆角实心/描边按钮（蓝=连接、绿=备份、粉=停止、浅蓝=刷新）、
  底部状态条居中“就绪”。

三种连接方式：
  1. 网络 ADB      —— 盒子开着 ADB over WiFi
  2. USB 调试      —— 数据线连盒子，adb 能认到
  3. USB 直连      —— 盒子进 USB 烧录模式（晶晨 WorldCup 设备），走官方 update.exe

启动后自动连接上次的设备（同原工具行为）。
所有功能同时保留给智能体调用（stb_api.py / stb_mcp.py），界面只是外壳。
"""

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
from tkinter import filedialog, messagebox, simpledialog, ttk

import stb_api
import usb_direct

APP_TITLE = "机顶盒备份工具"
APP_VERSION = "0.1.1"
FEEDBACK_QQ = "708144970"

# ---------------------------------------------------------------- 配色
BG = "#F5F6F7"            # 窗口底色
WHITE = "#FFFFFF"
GRP = "#E2E3E6"           # 组框描边
TEXT = "#2B2B2B"
SUB = "#5F6368"           # 次级文字
MUTED = "#9AA0A6"
BLUE = "#2F7BF3"          # 主蓝（模式选中、检测设备）
LINK_BLUE = "#3B7DD8"     # 数值蓝
GREEN = "#17B978"         # 常用
START_GREEN = "#2FA84F"   # 开始备份
PINK = "#F2A6AD"          # 停止
REFRESH_BLUE = "#3D8BFD"  # 刷新
ORANGE = "#F08C00"        # 计时
RED = "#E0483C"           # 失败

# 链路选择：界面显示中文，传给 stb_api 的是右边的值
LINK_MODES = ["自动（推荐）", "仅有线", "仅 WiFi", "仅 USB 调试", "叠加全部"]
LINK_MODE_MAP = {
    "自动（推荐）": "auto",
    "仅有线": "eth",
    "仅 WiFi": "wifi",
    "仅 USB 调试": "usb",
    "叠加全部": "dual",
}
# 配置里存的是界面文案，兼容早期存成代号的情况
LINK_MODE_TEXT = {v: k for k, v in LINK_MODE_MAP.items()}

# ---------------------------------------------------------------- 字体
UI = "Microsoft YaHei UI"
FONT_S = (UI, 9)
FONT = (UI, 10)
FONT_B = (UI, 10, "bold")
FONT_L = (UI, 11)
FONT_LB = (UI, 11, "bold")
FONT_TAB = (UI, 11, "bold")
MONO = ("Consolas", 9)

PALETTE = {
    "primary": dict(bg=BLUE, fg=WHITE, bd=BLUE, hover="#2069CC", dis_bg="#BFD3EF"),
    "green": dict(bg=GREEN, fg=WHITE, bd=GREEN, hover="#10A469", dis_bg="#BFE3D5"),
    "start": dict(bg=START_GREEN, fg=WHITE, bd=START_GREEN, hover="#279444", dis_bg="#C3DCC9"),
    "pink": dict(bg=PINK, fg=WHITE, bd=PINK, hover="#EC939C", dis_bg="#F6D3D6"),
    "refresh": dict(bg=REFRESH_BLUE, fg=WHITE, bd=REFRESH_BLUE, hover="#2C79E8", dis_bg="#C6D9F8"),
    "outline": dict(bg=WHITE, fg="#33363B", bd="#D8DADE", hover="#F3F4F6",
                    dis_bg="#FBFBFC", dis_fg="#BBBDC4", dis_bd="#EDEFF2"),
    "link": dict(bg=WHITE, fg="#7A7F87", bd="#D8DADE", hover="#F3F4F6",
                 dis_bg="#FBFBFC", dis_fg="#C4C7CD", dis_bd="#EDEFF2"),
    "tab_on": dict(bg=BLUE, fg=WHITE, bd=BLUE, hover=BLUE),
    "tab_off": dict(bg=WHITE, fg="#33363B", bd="#D5D7DC", hover="#F7F8FA"),
    "orange": dict(bg=ORANGE, fg=WHITE, bd=ORANGE, hover="#D97D00", dis_bg="#F7DDB4"),
}

_RR_CACHE = {}


def _rr_photo(w, h, r, fill, border):
    """圆角矩形底图（PIL 4 倍超采样抗锯齿），带缓存。"""
    key = (w, h, r, fill, border)
    if key in _RR_CACHE:
        return _RR_CACHE[key]
    photo = None
    try:
        from PIL import Image, ImageDraw, ImageTk
        s = 4
        img = Image.new("RGBA", (w * s, h * s), (255, 255, 255, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, w * s - 1, h * s - 1], radius=r * s,
                            fill=fill, outline=border, width=s)
        photo = ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))
    except Exception:
        photo = None
    _RR_CACHE[key] = photo
    return photo


class CheckBox(tk.Canvas):
    """自绘勾选框：选中画蓝色方框 + 白色对勾（不用 clam 的叉号）。"""

    def __init__(self, master, text, variable, command=None, surface=WHITE,
                 font=None, height=24):
        self.var = variable
        self._text = text
        self._cmd = command
        self._font = font or FONT
        self._surface = surface
        self._h = height
        w = 16 + 8 + tkfont.Font(font=self._font).measure(text) + 6
        super().__init__(master, width=w, height=height, bg=surface,
                         highlightthickness=0, bd=0, takefocus=0)
        self.bind("<Button-1>", self._toggle)
        self._draw()

    def _draw(self):
        self.delete("all")
        on = bool(self.var.get())
        s = 15
        x, y = 1, (self._h - s) / 2.0
        if on:
            self.create_rectangle(x, y, x + s, y + s, fill=BLUE, outline=BLUE)
            self.create_line(x + 3.5, y + 7.5, x + 6.2, y + 10.6, x + 11.6, y + 4.2,
                             fill=WHITE, width=2, capstyle="round",
                             joinstyle="round")
        else:
            self.create_rectangle(x, y, x + s, y + s, fill=WHITE, outline="#C9CCD2")
        self.create_text(x + s + 7, self._h / 2.0, text=self._text, anchor="w",
                         font=self._font, fill=TEXT)
        self.configure(cursor="hand2")

    def _toggle(self, _=None):
        self.var.set(not bool(self.var.get()))
        self._draw()
        if callable(self._cmd):
            self._cmd()

    def refresh(self):
        self._draw()


# ---------------------------------------------------------------- 表格配色
HEAD_BG = "#F2F3F5"       # 表头底色
HEAD_FG = "#33363B"
GRID_LINE = "#ECEDF0"     # 行分隔线（很浅，仅做分行提示）
GRID_VLINE = "#F1F2F4"    # 列分隔线（更浅）
GRID_EDGE = "#DADDE1"     # 表格外框
GRID_BAND = "#F6F7F9"     # 隔行底色
CHECK_BORDER = "#AEB2B9"

TABLE_COLUMNS = [
    dict(key="sel", title="选择", width=88, anchor="center", kind="check"),
    dict(key="name", title="分区名", width=190, anchor="w"),
    dict(key="path", title="分区路径", width=320, anchor="w", stretch=True),
    dict(key="size", title="大小", width=110, anchor="e"),
    dict(key="tag", title="类型", width=100, anchor="w"),
]


class GridTable(tk.Frame):
    """行列表格：固定表头 + 隔行底色 + 单元格网格线（对齐原工具的分行分列观感）。

    纯 Canvas 自绘，因此可以有真正的单元格边框；行数不多（几十行），
    一次性画完靠 scrollregion 滚动即可。
    """

    def __init__(self, master, columns, rowheight=32, headheight=36,
                 surface=WHITE, on_toggle=None):
        super().__init__(master, bg=surface, highlightthickness=1,
                         highlightbackground=GRID_EDGE, bd=0)
        self.columns = [dict(c) for c in columns]
        self.rowheight = rowheight
        self.headheight = headheight
        self.surface = surface
        self.selectable = True
        self._on_toggle = on_toggle
        self._rows = []
        self._checked = []
        self._widths = [c.get("width", 100) for c in self.columns]
        self._fonts = {}

        self.head = tk.Canvas(self, height=headheight, bg=HEAD_BG, bd=0,
                             highlightthickness=0, takefocus=0)
        self.head.pack(side="top", fill="x")
        self.area = tk.Frame(self, bg=surface)
        self.area.pack(side="top", fill="both", expand=True)
        self.body = tk.Canvas(self.area, bg=surface, bd=0, highlightthickness=0,
                              takefocus=0, yscrollincrement=rowheight)
        self.sb = ttk.Scrollbar(self.area, orient="vertical", command=self.body.yview)
        self.body.configure(yscrollcommand=self.sb.set)
        self.body.pack(side="left", fill="both", expand=True)
        self.sb.pack(side="right", fill="y")

        self.body.bind("<Button-1>", self._on_click)
        for w in (self.body, self.head):
            w.bind("<MouseWheel>", self._on_wheel)
        self.body.bind("<Configure>", lambda e: self.redraw())

    # ---------------------------------------------------------------- 数据
    def set_rows(self, rows):
        """rows: [{列key: 值, "checked": bool}, ...]"""
        self._rows = [dict(r) for r in rows]
        self._checked = [bool(r.get("checked")) for r in self._rows]
        self.body.yview_moveto(0)
        self.redraw()

    def rows(self):
        return self._rows

    def count(self):
        return len(self._rows)

    def value(self, i, key):
        return self._rows[i].get(key, "")

    def is_checked(self, i):
        return bool(self._checked[i])

    def set_check(self, i, val):
        self._checked[i] = bool(val)
        self._rows[i]["checked"] = bool(val)
        self.redraw()

    def set_all(self, val):
        for i in range(len(self._checked)):
            self._checked[i] = bool(val)
            self._rows[i]["checked"] = bool(val)
        self.redraw()

    def checked_count(self):
        return sum(1 for v in self._checked if v)

    # ---------------------------------------------------------------- 绘制
    def redraw(self):
        W = max(self.body.winfo_width(), 200)
        self._widths = self._calc_widths(W)
        self._draw_head()
        self._draw_body()

    def _calc_widths(self, W):
        widths = [c.get("width", 100) for c in self.columns]
        idx = [i for i, c in enumerate(self.columns) if c.get("stretch")]
        if idx:
            extra = W - sum(widths)
            if extra > 0:
                base = extra // len(idx)
                for i in idx:
                    widths[i] += base
                widths[idx[-1]] += extra - base * len(idx)
            elif extra < 0:
                total = float(sum(widths[i] for i in idx)) or 1.0
                for i in idx:
                    widths[i] = max(80, widths[i] + int(extra * widths[i] / total))
        return widths

    @staticmethod
    def _cell_pos(x0, w, anchor):
        if anchor == "e":
            return "e", x0 + w - 12
        if anchor == "center":
            return "center", x0 + w / 2.0
        return "w", x0 + 12

    def _font(self, font):
        f = self._fonts.get(font)
        if f is None:
            f = tkfont.Font(font=font)
            self._fonts[font] = f
        return f

    def _fit(self, text, w, font):
        text = "" if text is None else str(text)
        f = self._font(font)
        if f.measure(text) + 20 <= w:
            return text
        while text and f.measure(text + "…") + 20 > w:
            text = text[:-1]
        return text + "…"

    def _draw_head(self):
        c = self.head
        c.delete("all")
        h = self.headheight
        x = 0
        for col, w in zip(self.columns, self._widths):
            a, tx = self._cell_pos(x, w, col.get("anchor", "w"))
            c.create_text(tx, h / 2.0, text=col.get("title", ""), anchor=a,
                          font=FONT_B, fill=HEAD_FG)
            x += w
        c.create_line(0, h - 1, max(x, c.winfo_width()), h - 1, fill="#DCDEE3")

    def _draw_body(self):
        c = self.body
        c.delete("all")
        rh = self.rowheight
        W = sum(self._widths)
        n = len(self._rows)
        bottom = max(n * rh, c.winfo_height() - 1)

        for i in range(n):
            if i % 2:
                c.create_rectangle(1, i * rh, W, (i + 1) * rh,
                                   fill=GRID_BAND, outline="")
        for i in range(n + 1):
            y = i * rh
            c.create_line(0, y, W, y, fill=GRID_LINE)
        x = 0
        for w in self._widths:
            c.create_line(x, 0, x, n * rh, fill=GRID_VLINE)
            x += w

        for i, row in enumerate(self._rows):
            y0 = i * rh
            x = 0
            for col, w in zip(self.columns, self._widths):
                if col.get("kind") == "check":
                    self._draw_check(c, x, w, y0, self._checked[i])
                else:
                    a, tx = self._cell_pos(x, w, col.get("anchor", "w"))
                    text = self._fit(row.get(col["key"], ""), w, FONT)
                    c.create_text(tx, y0 + rh / 2.0, text=text, anchor=a,
                                  font=FONT, fill=TEXT)
                x += w
        c.configure(scrollregion=(0, 0, max(W, c.winfo_width()), bottom))

    def _draw_check(self, c, x0, w, y0, on):
        s = 15
        x = x0 + (w - s) / 2.0
        y = y0 + (self.rowheight - s) / 2.0
        if on:
            c.create_rectangle(x, y, x + s, y + s, fill=BLUE, outline=BLUE)
            c.create_line(x + 3.5, y + 7.6, x + 6.2, y + 10.6, x + 11.6, y + 4.4,
                          fill=WHITE, width=2, capstyle="round", joinstyle="round")
        else:
            c.create_rectangle(x, y, x + s, y + s, fill=WHITE, outline=CHECK_BORDER)

    # ---------------------------------------------------------------- 交互
    def _on_click(self, event):
        if not self._rows:
            return
        i = int(self.body.canvasy(event.y) // self.rowheight)
        if 0 <= i < len(self._rows) and self.selectable:
            self._checked[i] = not self._checked[i]
            self._rows[i]["checked"] = self._checked[i]
            self.redraw()
            if callable(self._on_toggle):
                self._on_toggle(i)

    def _on_wheel(self, event):
        if self.body.yview() == (0.0, 1.0):
            return
        self.body.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"


# ---------------------------------------------------------------- 线性图标
# 纪律十二（2026-12-08）：除桌面应用图标外，界面图标一律扁平单色线性，禁 emoji/
# 渐变/拟物。这里全部用 canvas 原语手绘，粗细统一、颜色跟随按钮前景色。
LINE_ICONS = ("tv", "keyboard", "plug", "link", "chat", "robot", "toolbox",
              "mute", "vol0", "vol2", "search", "camera")


def draw_line_icon(cv, name, cx, cy, size=16, color=TEXT, width=2):
    """以 (cx, cy) 为中心画一个线性图标。图标定义在 16 单位坐标系里，
    等比缩放到 size；width 为基准线宽，随 size 等比缩放。"""
    s = float(size)
    h = s / 2.0
    w = max(1, int(round(width * size / 16.0)))
    ox, oy = cx - h, cy - h

    def L(x1, y1, x2, y2):
        cv.create_line(ox + x1 * s / 16, oy + y1 * s / 16,
                       ox + x2 * s / 16, oy + y2 * s / 16,
                       fill=color, width=w, capstyle="round", joinstyle="round")

    def R(x1, y1, x2, y2):
        cv.create_rectangle(ox + x1 * s / 16, oy + y1 * s / 16,
                            ox + x2 * s / 16, oy + y2 * s / 16,
                            outline=color, width=w)

    def O(x1, y1, x2, y2):
        cv.create_oval(ox + x1 * s / 16, oy + y1 * s / 16,
                       ox + x2 * s / 16, oy + y2 * s / 16,
                       outline=color, width=w)

    def A(x1, y1, x2, y2, start, extent):
        cv.create_arc(ox + x1 * s / 16, oy + y1 * s / 16,
                      ox + x2 * s / 16, oy + y2 * s / 16,
                      start=start, extent=extent, style="arc",
                      outline=color, width=w)

    def DOT(x, y, r=1.0):
        cv.create_oval(ox + (x - r) * s / 16, oy + (y - r) * s / 16,
                       ox + (x + r) * s / 16, oy + (y + r) * s / 16,
                       fill=color, outline="")

    def P(*pts):
        flat = []
        for px, py in pts:
            flat += [ox + px * s / 16, oy + py * s / 16]
        cv.create_polygon(flat, fill="", outline=color, width=w,
                          joinstyle="round")

    def SPK():                       # 喇叭本体（静音/音量共用）
        P((1, 6), (4, 6), (7.5, 2.5), (7.5, 13.5), (4, 10), (1, 10))

    if name == "tv":
        R(1, 3.5, 15, 12.5)
        L(5, 0.5, 8, 3.5); L(11, 0.5, 8, 3.5)      # 天线
        L(8, 12.5, 8, 15); L(5, 15, 11, 15)        # 底座
    elif name == "keyboard":
        R(1, 4, 15, 12.5)
        for x in (3, 6, 9, 12):
            L(x, 6.5, x + 1, 6.5); L(x, 9, x + 1, 9)
        L(5, 11, 11, 11)                            # 空格键
    elif name == "plug":
        L(6, 0.5, 6, 4); L(10, 0.5, 10, 4)         # 插脚
        R(4, 4, 12, 10.5)
        L(8, 10.5, 8, 15.5)                         # 线
    elif name == "link":
        O(1, 5, 9.5, 11.5); O(6.5, 5, 15, 11.5)    # 两节链环
    elif name == "chat":
        R(1.5, 2.5, 14.5, 11)
        L(5, 11, 4, 15); L(4, 15, 8.5, 11)         # 气泡尾巴
    elif name == "robot":
        L(8, 0.5, 8, 3); DOT(8, 1, 0.8)            # 天线
        R(3, 3, 13, 13)
        DOT(6.2, 8, 1.1); DOT(9.8, 8, 1.1)         # 眼
        L(6, 10.8, 10, 10.8)                        # 嘴
    elif name == "toolbox":
        A(5.5, 1.5, 10.5, 6.5, 180, 180)           # 提手
        R(1, 5, 15, 14.5)
        L(1, 9.5, 15, 9.5)                          # 分层线
    elif name == "mute":
        SPK(); L(10, 6, 14, 10); L(14, 6, 10, 10)
    elif name == "vol0":
        SPK(); A(9.5, 5, 13, 11, -60, 120)
    elif name == "vol2":
        SPK(); A(9.5, 5, 13, 11, -60, 120)
        A(11, 2.5, 15.5, 13.5, -60, 120)
    elif name == "search":
        O(2, 2, 11, 11); L(11, 11, 15, 15)
    elif name == "camera":
        R(4.5, 2, 11.5, 4.5); R(1, 4.5, 15, 13.5)
        O(5.5, 6.5, 10.5, 11.5)


class RoundedButton(tk.Canvas):
    """圆角按钮：实心/描边、hover、禁用态，样式对齐原工具。"""

    def __init__(self, master, text="", command=None, kind="outline", width=None,
                 height=36, radius=6, font=None, icon="", surface=WHITE, padx=16):
        self._text = text
        self._icon = icon
        self._cmd = command
        self._kind = kind
        self._surface = surface
        self._height = height
        self._radius = radius
        self._padx = padx
        self._font = font or FONT
        self._state = "normal"
        self._hover = False

        w = tkfont.Font(font=self._font).measure(text) + padx * 2
        if icon:
            w += (14 if height <= 36 else 16) + 9   # 线性图标固定盒宽
        self._width = width or w

        super().__init__(master, width=self._width, height=height, bg=surface,
                         highlightthickness=0, bd=0, takefocus=0)
        self._draw()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)

    def _colors(self):
        p = dict(PALETTE[self._kind])
        if self._state == "disabled":
            return dict(bg=p.get("dis_bg", p["bg"]), fg=p.get("dis_fg", WHITE),
                        bd=p.get("dis_bd", p["bd"]))
        if self._hover:
            p["bg"] = p.get("hover", p["bg"])
            if self._kind in ("outline", "link"):
                p["bd"] = "#C6C9D0"
        return p

    def _draw(self):
        p = self._colors()
        self.delete("all")
        photo = _rr_photo(self._width, self._height, self._radius, p["bg"], p["bd"])
        if photo is not None:
            self.create_image(0, 0, anchor="nw", image=photo)
            self._photo = photo
        else:
            self.configure(bg=p["bg"], highlightthickness=1,
                           highlightbackground=p["bd"])
        cy = self._height / 2.0
        if self._icon:
            s = 14 if self._height <= 36 else 16
            draw_line_icon(self, self._icon, 14 + s / 2.0 + 1, cy,
                           size=s, color=p["fg"])
            self.create_text(14 + s + 9, cy, text=self._text, anchor="w",
                             font=self._font, fill=p["fg"])
        else:
            self.create_text(self._width / 2.0, cy, text=self._text,
                             anchor="center", font=self._font, fill=p["fg"])
        self.configure(cursor="hand2" if self._state == "normal" else "arrow")

    def _on_enter(self, _=None):
        if self._state == "normal":
            self._hover = True
            self._draw()

    def _on_leave(self, _=None):
        self._hover = False
        self._draw()

    def _on_press(self, _=None):
        if self._state == "normal":
            self.move("all", 0, 1)

    def _on_release(self, _=None):
        if self._state != "normal":
            return
        self.move("all", 0, -1)
        if callable(self._cmd):
            self._cmd()

    def set_state(self, state):
        self._state = "disabled" if str(state) == "disabled" else "normal"
        self._draw()

    def set_kind(self, kind):
        self._kind = kind
        self._draw()

    def set_text(self, text):
        self._text = text
        self._draw()

    def config(self, **kw):
        if "state" in kw:
            self.set_state(kw.pop("state"))
        if "kind" in kw:
            self.set_kind(kw.pop("kind"))
        if "text" in kw:
            self.set_text(kw.pop("text"))
        if kw:
            super().config(**kw)

    configure = config


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def default_out():
    """默认保存到「下载\backup」；不可用时退回程序目录。"""
    cand = os.path.join(os.path.expanduser("~"), "Downloads", "backup")
    for p in (cand, os.path.join(app_dir(), "backup")):
        try:
            os.makedirs(p, exist_ok=True)
            return p
        except Exception:
            continue
    return cand


def _legacy_outs():
    return {
        os.path.abspath(os.path.join(app_dir(), "backup")).lower(),
        os.path.abspath(os.path.join(os.path.expanduser("~"), "Desktop",
                                     "backup")).lower(),
    }


def resolve_out(saved):
    """沿用用户自己选过的目录；旧版默认目录自动迁移到新默认。"""
    if saved:
        sd = os.path.abspath(saved)
        if os.path.isdir(sd) and sd.lower() not in _legacy_outs():
            return saved
    return default_out()


def cfg_path():
    base = os.environ.get("APPDATA") or app_dir()
    d = os.path.join(base, "STBBackupTool")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "config.json")


def log_path():
    base = os.environ.get("APPDATA") or app_dir()
    d = os.path.join(base, "STBBackupTool")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "app.log")


def append_log(line):
    """日志同时落盘，超 2MB 轮转一份 app.log.1，方便远程排查。"""
    try:
        p = log_path()
        if os.path.exists(p) and os.path.getsize(p) > 2 * 1024 * 1024:
            try:
                os.replace(p, p + ".1")
            except Exception:
                pass
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_cfg():
    try:
        with open(cfg_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(data):
    try:
        merged = load_cfg()
        merged.update(data)
        with open(cfg_path(), "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False)
    except Exception:
        pass


# ============================================================ 工具箱窗口
def _place_center(win, parent, w, h):
    """子窗口居中对齐主窗口（避免 Toplevel 默认落在屏幕左上角）

    先 withdraw、设好位置再 deiconify：否则 Tk 会先把窗口映射到默认位置，
    用户能看到左上角闪一下再跳过来。
    """
    try:
        win.withdraw()
    except tk.TclError:
        pass
    try:
        parent.update_idletasks()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        if pw <= 1 or ph <= 1:
            px, py, pw, ph = 0, 0, win.winfo_screenwidth(), win.winfo_screenheight()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        x = max(12, min(px + (pw - w) // 2, sw - w - 12))
        y = max(12, min(py + (ph - h) // 2, sh - h - 48))
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
    except tk.TclError:
        win.geometry("%dx%d" % (w, h))
    try:
        win.after_idle(win.deiconify)
    except tk.TclError:
        pass


TOOL_ITEMS = (("size-check", "分区大小核对"),
              ("remount", "系统可写"),
              ("adb-port", "固化 ADB 端口"),
              ("apps", "应用管理"),
              ("procs", "进程管理"),
              ("install", "应用安装"),
              ("transfer", "文件传送"),
              ("files", "文件管理"),
              ("bootanim", "换开机动画"),
              ("wm", "改分辨率 / DPI"),
              ("logs", "抓全量日志"),
              ("screencap", "截屏"),
              ("wipe-data", "清 Data 分区"),
              ("remote", "虚拟遥控"),
              ("keymap", "遥控键值"),
              ("adb-server", "ADB 服务"))


# 遥控键值页「改成」下拉里的常用目标键，顺序按使用频率
KM_KEYS = ("HOME", "BACK", "MENU", "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT",
           "DPAD_RIGHT", "DPAD_CENTER", "ENTER", "VOLUME_UP", "VOLUME_DOWN",
           "MUTE", "POWER", "MEDIA_PLAY_PAUSE", "MEDIA_NEXT", "MEDIA_PREVIOUS",
           "MEDIA_STOP", "CHANNEL_UP", "CHANNEL_DOWN", "INFO", "SETTINGS",
           "SEARCH", "APP_SWITCH", "MOVE_HOME", "TV", "GUIDE", "BOOKMARK",
           "PROG_RED", "PROG_GREEN", "PROG_YELLOW", "PROG_BLUE")


class ToolWindow(object):
    """工具箱：16 项维护功能，独立窗口，复用主界面的连接与存档路径"""

    def __init__(self, app):
        self.app = app
        self.pages = {}
        self.outs = {}
        self.app_items = []
        self._q = queue.Queue()

        win = tk.Toplevel(app.root)
        self.win = win
        win.title("工具箱 - %s v%s" % (APP_TITLE, APP_VERSION))
        win.minsize(860, 640)
        _place_center(win, app.root, 940, 680)
        win.configure(bg=BG)
        win.transient(app.root)
        try:
            win.iconbitmap(_icon_path())
        except Exception:
            pass

        leftbox = tk.Frame(win, bg=WHITE, width=196,
                           highlightthickness=1, highlightbackground=GRP)
        leftbox.pack(side="left", fill="y", padx=(12, 0), pady=12)
        leftbox.pack_propagate(False)
        tk.Label(leftbox, text="工具箱", bg=WHITE, fg=TEXT,
                 font=(UI, 12, "bold")).pack(anchor="w", padx=16, pady=(14, 10))

        # 导航项已经超过一屏（16 项），放不下时才挂滚动条，免得小屏上最后几项被裁掉
        lcv = tk.Canvas(leftbox, bg=WHITE, highlightthickness=0, bd=0)
        lbar = ttk.Scrollbar(leftbox, orient="vertical", command=lcv.yview)
        lcv.configure(yscrollcommand=lbar.set)
        lcv.pack(side="left", fill="both", expand=True)
        left = tk.Frame(lcv, bg=WHITE)
        lwid = lcv.create_window((0, 0), window=left, anchor="nw", width=178)
        self._lbar_on = [False]

        def on_wheel(e):
            if self._lbar_on[0]:
                lcv.yview_scroll(-1 if e.delta > 0 else 1, "units")

        def sync_scroll(_=None):
            lcv.configure(scrollregion=lcv.bbox("all"))
            need = left.winfo_reqheight() > lcv.winfo_height() + 1
            if need and not self._lbar_on[0]:
                lbar.pack(side="right", fill="y")
                self._lbar_on[0] = True
            elif not need and self._lbar_on[0]:
                lbar.pack_forget()
                self._lbar_on[0] = False
            lcv.itemconfigure(lwid, width=lcv.winfo_width())

        left.bind("<Configure>", sync_scroll)
        lcv.bind("<Configure>", sync_scroll)
        lcv.bind("<MouseWheel>", on_wheel)
        left.bind("<MouseWheel>", on_wheel)

        self.nav = {}
        for key, title in TOOL_ITEMS:
            btn = RoundedButton(left, title, kind="tab_off", height=32, radius=6,
                                width=162, font=FONT, surface=WHITE,
                                command=lambda k=key: self.show(k))
            btn.pack(padx=12, pady=1)
            btn.bind("<MouseWheel>", on_wheel)
            self.nav[key] = btn
        win.after(60, sync_scroll)

        right = tk.Frame(win, bg=WHITE, highlightthickness=1,
                         highlightbackground=GRP)
        right.pack(side="left", fill="both", expand=True, padx=12, pady=12)
        self.body = right

        win.bind("<Escape>", lambda e: win.destroy())
        self.show(TOOL_ITEMS[0][0])
        win.after(80, self._pump)

    # ---------------------------------------------------------- 页面调度
    def show(self, key):
        page = self.pages.get(key)
        if page is None:
            page = getattr(self, "_page_" + key.replace("-", "_"))()
            self.pages[key] = page
        for k, p in self.pages.items():
            if k != key:
                p.pack_forget()
        page.pack(fill="both", expand=True)
        for k, b in self.nav.items():
            b.set_kind("tab_on" if k == key else "tab_off")
        if key == "remote":
            # 页面第一次建好后设备可能才连上，每次切回来都重读一次型号/在线状态
            try:
                self._rv_sync()
            except Exception:
                pass
        elif key == "keymap":
            # 同理：设备可能是打开工具箱之后才连上的，切回来重读一次
            try:
                self._km_refresh()
            except Exception:
                pass

    # ---------------------------------------------------------- 通用构件
    @staticmethod
    def _head(p, title, desc):
        tk.Label(p, text=title, bg=WHITE, fg=TEXT,
                 font=(UI, 14, "bold")).pack(anchor="w", padx=22, pady=(20, 4))
        tk.Label(p, text=desc, bg=WHITE, fg=SUB, font=FONT, justify="left",
                 wraplength=640).pack(anchor="w", padx=22, pady=(0, 14))

    @staticmethod
    def _row(p):
        f = tk.Frame(p, bg=WHITE)
        f.pack(fill="x", padx=22, pady=(0, 10))
        return f

    def _out(self, p, key, height=12):
        box = tk.Frame(p, bg=WHITE)
        box.pack(fill="both", expand=True, padx=22, pady=(8, 18))
        t = tk.Text(box, height=height, wrap="none", font=MONO, bg="#1E1F22",
                    fg="#D6D9DE", insertbackground="#D6D9DE", bd=0,
                    padx=10, pady=8, highlightthickness=0, state="disabled")
        sb = ttk.Scrollbar(box, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.outs[key] = t
        return t

    @staticmethod
    def _set_text(w, text):
        if w is None:
            return
        try:
            w.configure(state="normal")
            w.delete("1.0", "end")
            w.insert("end", text)
            w.configure(state="disabled")
            w.see("1.0")
        except tk.TclError:
            pass

    def _safe_call(self, fn):
        """后台线程不能直接碰 Tk，统一投递到队列由主线程执行"""
        try:
            self._q.put(("call", fn))
        except Exception:
            pass

    def _pump(self):
        try:
            while True:
                _kind, payload = self._q.get_nowait()
                payload()
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.win.after(80, self._pump)
        except tk.TclError:
            pass

    def exec_api(self, key, name, params, fmt, busy="执行中…"):
        """后台跑一条 API，结果格式化后写进该页输出区"""
        self._set_text(self.outs.get(key), busy)

        def job():
            try:
                r = self.app._api(name, params)
                text = fmt(r) if callable(fmt) else str(r)
            except Exception as e:
                text = "失败：%s" % e
            self._safe_call(lambda: self._set_text(self.outs.get(key), text))
        threading.Thread(target=job, daemon=True).start()

    def _pick_dir(self, var):
        d = filedialog.askdirectory(parent=self.win, initialdir=var.get() or ".")
        if d:
            var.set(d)

    # ---------------------------------------------------------- 1 大小核对
    def _page_size_check(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "分区大小核对",
                   "把设备上每个分区的实际字节数与本地备份逐项比对。压缩包读的是 gzip "
                   "里记录的解压后大小，能把「备份被截断」直接抓出来。")
        r = self._row(p)
        tk.Label(r, text="备份目录", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        v = tk.StringVar(value=self.app.out_dir.get())
        ttk.Entry(r, textvariable=v, width=50).pack(side="left", padx=8, ipady=1)
        RoundedButton(r, "浏览", kind="outline", height=34, width=76, surface=WHITE,
                      command=lambda: self._pick_dir(v)).pack(side="left")
        RoundedButton(r, "开始核对", kind="primary", height=34, width=104,
                      surface=WHITE,
                      command=lambda: self.exec_api("size-check", "size-check",
                                                    {"out": v.get()},
                                                    self._fmt_size_check)).pack(
            side="left", padx=(10, 0))
        self._out(p, "size-check")
        return p

    @staticmethod
    def _fmt_size_check(r):
        head = "%-18s %12s %12s  %s" % ("分区", "设备", "备份", "结论")
        lines = [head, "-" * 64]
        for row in r.get("rows", []):
            dev, bak = row.get("dev_size"), row.get("backup_size")
            if not row.get("backup"):
                tail = "未备份"
            elif row.get("ok") is True:
                tail = "一致"
            elif row.get("ok") is False:
                tail = "不一致！"
            else:
                tail = "无法比对"
            lines.append("%-18s %12s %12s  %s" % (
                row["name"],
                stb_api.human(dev) if dev else "-",
                stb_api.human(bak) if bak else "-",
                tail))
        lines.append("-" * 64)
        lines.append("分区 %d 个，已备份 %d 个，大小不符 %d 个"
                     % (r.get("count", 0), r.get("backup_count", 0),
                        r.get("mismatch", 0)))
        if r.get("note"):
            lines.append(r["note"])
        return "\n".join(lines)

    # ---------------------------------------------------------- 2 系统可写
    def _page_remount(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "系统可写",
                   "先提权再重新挂载，让 / 与 /system 变成可写——替换开机动画、"
                   "删预装 apk、改 build.prop 都要先过这一关。"
                   "Android 7 以上若启用 dm-verity，需另行 disable-verity 后重启。")
        r = self._row(p)
        RoundedButton(r, "设为可写", kind="primary", height=34, width=112,
                      surface=WHITE,
                      command=lambda: self.exec_api("remount", "remount", {},
                                                    self._fmt_remount)).pack(side="left")
        self._out(p, "remount", height=10)
        return p

    @staticmethod
    def _fmt_remount(r):
        names = {"/": "根", "/system": "系统", "/vendor": "厂商",
                 "/odm": "ODM", "/oem": "OEM", "/data": "数据", "/cache": "缓存"}
        lines = ["挂载点状态："]
        for mnt, state in sorted((r.get("mounts") or {}).items()):
            lines.append("  %-9s %-6s %s" % (mnt, state,
                                             "可写" if state == "rw" else "只读"))
        lines.append("")
        lines.append("结果：%s" % ("已可写" if r.get("ok") else "仍为只读"))
        if r.get("note"):
            lines.append(r["note"])
        lines.append("")
        for st in r.get("steps", []):
            if st.get("out"):
                lines.append("$ %s\n  %s" % (st["cmd"], st["out"]))
        return "\n".join(lines)

    # ---------------------------------------------------------- 3 ADB 端口
    def _page_adb_port(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "固化 ADB 端口",
                   "把端口写进 persist 属性并重启 adbd，盒子重启后依然能直接连上，"
                   "不用再开机重新开调试。注意：如果当前走的是网络 ADB，执行后连接会立刻断开。")
        r = self._row(p)
        tk.Label(r, text="端口", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        v = tk.StringVar(value="5555")
        ttk.Entry(r, textvariable=v, width=10).pack(side="left", padx=8, ipady=1)
        RoundedButton(r, "写入并重启 adbd", kind="primary", height=34, width=150,
                      surface=WHITE,
                      command=lambda: self.exec_api(
                          "adb-port", "adb-port", {"port": v.get().strip()},
                          self._fmt_adb_port)).pack(side="left")
        self._out(p, "adb-port", height=9)
        return p

    @staticmethod
    def _fmt_adb_port(r):
        lines = ["目标端口：%s" % r.get("port"),
                 "当前生效：%s" % (r.get("current") or "（空）"),
                 "结果：%s" % ("已固化" if r.get("ok") else "未生效")]
        if r.get("note"):
            lines += ["", r["note"]]
        lines.append("")
        for st in r.get("steps", []):
            lines.append("$ %s%s" % (st["cmd"], ("  → " + st["out"]) if st.get("out") else ""))
        return "\n".join(lines)

    # ---------------------------------------------------------- 4 应用管理
    def _page_apps(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "应用管理",
                   "全部应用一览（版本、大小、启用状态）。卸载走 pm uninstall --user 0，"
                   "随时能恢复，不动机型系统分区。")
        r0 = self._row(p)
        tk.Label(r0, text="搜索", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.app_query = tk.StringVar()
        e = ttk.Entry(r0, textvariable=self.app_query, width=24, font=FONT)
        e.pack(side="left", padx=8, ipady=1)
        e.bind("<KeyRelease>", lambda ev: self._render_apps())
        RoundedButton(r0, "刷新列表", kind="primary", height=32, width=96,
                      surface=WHITE,
                      command=self._load_apps).pack(side="left", padx=(10, 0))
        self.app_count = tk.Label(r0, text="", bg=WHITE, fg=MUTED, font=FONT_S)
        self.app_count.pack(side="left", padx=12)

        r1 = self._row(p)
        self.app_filter = tk.StringVar(value="all")
        self.app_fbtns = {}
        for label, val in (("全部", "all"), ("系统", "system"), ("用户", "third"),
                           ("已启用", "enabled"), ("已禁用", "disabled")):
            b = RoundedButton(r1, label, kind="tab_on" if val == "all" else "tab_off",
                              height=30, width=72, surface=WHITE,
                              command=lambda v=val: self._app_filter_set(v))
            b.pack(side="left", padx=(0, 6))
            self.app_fbtns[val] = b

        box = tk.Frame(p, bg=WHITE)
        box.pack(fill="both", expand=True, padx=22, pady=(0, 6))
        tv = ttk.Treeview(box, columns=("pkg", "ver", "size", "type", "state"),
                          show="headings", selectmode="extended", height=9)
        for key, title, width, anchor, stretch in (
                ("pkg", "应用包名", 250, "w", True),
                ("ver", "版本", 150, "w", False),
                ("size", "大小", 80, "e", False),
                ("type", "类型", 56, "center", False),
                ("state", "状态", 60, "center", False)):
            tv.heading(key, text=title)
            tv.column(key, width=width, anchor=anchor, stretch=stretch)
        sb = ttk.Scrollbar(box, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tv.bind("<Delete>", lambda ev: self._app_act("remove"))
        self.tv_apps = tv
        self.app_all = []

        r2 = self._row(p)
        RoundedButton(r2, "卸载", kind="pink", height=32, width=76, surface=WHITE,
                      command=lambda: self._app_act("remove")).pack(side="left")
        RoundedButton(r2, "恢复", kind="outline", height=32, width=72, surface=WHITE,
                      command=lambda: self._app_act("restore")).pack(side="left", padx=6)
        RoundedButton(r2, "禁用", kind="outline", height=32, width=72, surface=WHITE,
                      command=lambda: self._app_act("disable")).pack(side="left")
        RoundedButton(r2, "启用", kind="outline", height=32, width=72, surface=WHITE,
                      command=lambda: self._app_act("enable")).pack(side="left", padx=6)
        self.app_status = tk.Label(r2, text="", bg=WHITE, fg=MUTED, font=FONT_S)
        self.app_status.pack(side="left", padx=10)
        self._load_apps()
        return p

    def _load_apps(self):
        try:
            self.app_status.configure(text="读取中…（约需几秒）")
        except tk.TclError:
            return

        def done(r, err):
            if err:
                self.app_status.configure(text="读取失败：" + err)
                return
            self.app_all = r.get("apps", [])
            self._render_apps()
        self._bg("app-list", {}, done)

    def _app_filter_set(self, val):
        self.app_filter.set(val)
        for k, b in self.app_fbtns.items():
            b.set_kind("tab_on" if k == val else "tab_off")
        self._render_apps()

    def _render_apps(self):
        q = self.app_query.get().strip().lower()
        f = self.app_filter.get()
        tv = self.tv_apps
        tv.delete(*tv.get_children())
        shown = 0
        for a in self.app_all:
            if q and q not in a["pkg"].lower():
                continue
            if f == "system" and not a["system"]:
                continue
            if f == "third" and a["system"]:
                continue
            if f == "enabled" and not a["enabled"]:
                continue
            if f == "disabled" and a["enabled"]:
                continue
            tv.insert("", "end", iid=a["pkg"], values=(
                a["pkg"], a["version"] or "?",
                stb_api.human(a["size"] or 0),
                "系统" if a["system"] else "用户",
                "启用" if a["enabled"] else "已禁用"))
            shown += 1
        try:
            self.app_count.configure(text="显示 %d / %d" % (shown, len(self.app_all)))
        except tk.TclError:
            pass

    def _app_act(self, action):
        pkgs = list(self.tv_apps.selection())
        if not pkgs:
            messagebox.showinfo("提示", "先在列表里选中要操作的应用", parent=self.win)
            return
        names = {"remove": "卸载", "restore": "恢复",
                 "disable": "禁用", "enable": "启用"}
        if action in ("remove", "disable"):
            preview = "\n".join(pkgs[:12]) + ("\n…" if len(pkgs) > 12 else "")
            if not messagebox.askyesno(
                    "确认%s" % names[action],
                    "要%s这 %d 个应用吗？\n\n%s" % (names[action], len(pkgs), preview),
                    parent=self.win):
                return
        self.app_status.configure(text="%s中…" % names[action])

        def done(r, err):
            if err:
                self.app_status.configure(text="%s失败：%s" % (names[action], err))
                return
            self.app_status.configure(text="%s：成功 %d / 共 %d"
                                      % (names[action], r.get("done", 0),
                                         r.get("total", 0)))
            self._load_apps()
        self._bg("app-action", {"pkgs": pkgs, "action": action}, done)

    # ---------------------------------------------------------- 5 进程管理
    def _page_procs(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "进程管理",
                   "看进程占用（来源 ps 与 /proc），结束卡死的进程；结束系统进程可能让盒子重启。")
        rs = self._row(p)
        self.proc_stats = {}
        cells = {}
        for key, title in (("cpu", "CPU 使用率"), ("mem", "内存使用率"),
                           ("total", "总内存"), ("temp", "CPU 温度")):
            cell = tk.Frame(rs, bg=WHITE)
            cell.pack(side="left", padx=(0, 30))
            cells[key] = cell
            tk.Label(cell, text=title, bg=WHITE, fg=MUTED,
                     font=FONT_S).pack(anchor="w")
            v = tk.Label(cell, text="—", bg=WHITE, fg=TEXT, font=(UI, 13, "bold"))
            v.pack(anchor="w")
            self.proc_stats[key] = v
        # 温度标出来源：机顶盒上常只有一个温度节点，标了才不会跟别的工具对不上时被当成读错
        self.proc_temp_src = tk.Label(cells["temp"], text="", bg=WHITE, fg=MUTED,
                                      font=(UI, 8))
        self.proc_temp_src.pack(anchor="w")

        r0 = self._row(p)
        tk.Label(r0, text="搜索", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.proc_query = tk.StringVar()
        e = ttk.Entry(r0, textvariable=self.proc_query, width=24, font=FONT)
        e.pack(side="left", padx=8, ipady=1)
        e.bind("<KeyRelease>", lambda ev: self._render_procs())
        RoundedButton(r0, "刷新", kind="primary", height=32, width=80, surface=WHITE,
                      command=self._load_procs).pack(side="left", padx=(10, 0))
        self.proc_count = tk.Label(r0, text="", bg=WHITE, fg=MUTED, font=FONT_S)
        self.proc_count.pack(side="left", padx=12)

        box = tk.Frame(p, bg=WHITE)
        box.pack(fill="both", expand=True, padx=22, pady=(0, 6))
        tv = ttk.Treeview(box, columns=("name", "pid", "user", "mem"),
                          show="headings", selectmode="extended", height=9)
        for key, title, width, anchor, stretch in (
                ("name", "进程", 330, "w", True),
                ("pid", "PID", 80, "e", False),
                ("user", "用户", 100, "w", False),
                ("mem", "内存", 100, "e", False)):
            tv.heading(key, text=title)
            tv.column(key, width=width, anchor=anchor, stretch=stretch)
        sb = ttk.Scrollbar(box, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv_procs = tv
        self.proc_all = []

        r2 = self._row(p)
        RoundedButton(r2, "结束进程", kind="pink", height=32, width=96,
                      surface=WHITE, command=self._proc_kill).pack(side="left")
        self.proc_status = tk.Label(r2, text="", bg=WHITE, fg=MUTED, font=FONT_S)
        self.proc_status.pack(side="left", padx=10)
        self._load_procs()
        return p

    def _load_procs(self):
        try:
            self.proc_status.configure(text="读取中…")
        except tk.TclError:
            return

        def done(r, err):
            if err:
                self.proc_status.configure(text="读取失败：" + err)
                return
            self.proc_all = r.get("procs", [])
            cpu = r.get("cpu")
            mem = r.get("mem") or {}
            temp = r.get("temp")
            self.proc_stats["cpu"].configure(
                text="—" if cpu is None else "%.1f%%" % cpu)
            self.proc_stats["mem"].configure(
                text="%.1f%%" % (mem.get("percent") or 0))
            self.proc_stats["total"].configure(
                text=stb_api.human(mem.get("total_kb", 0) * 1024))
            self.proc_stats["temp"].configure(
                text="不可读" if temp is None else "%.1f°C" % temp)
            src = (r.get("temp_src") or "")
            if not src:
                note = "没找到温度节点"
            elif src.startswith("hisi"):
                note = "来源：海思 Tsensor"
            elif src.startswith("thermal:"):
                note = "来源：" + src.split(":", 1)[1]
            elif src.startswith("hwmon:"):
                note = "来源：hwmon/" + src.split(":", 1)[1]
            else:
                note = "来源：" + src
            self.proc_temp_src.configure(text=note)
            self._render_procs()
        self._bg("proc-list", {}, done)

    def _render_procs(self):
        q = self.proc_query.get().strip().lower()
        tv = self.tv_procs
        tv.delete(*tv.get_children())
        shown = 0
        for x in self.proc_all:
            if q and q not in x["name"].lower():
                continue
            tv.insert("", "end", iid=str(x["pid"]), values=(
                x["name"], x["pid"], x["user"],
                stb_api.human((x["mem_kb"] or 0) * 1024)))
            shown += 1
        try:
            self.proc_count.configure(text="显示 %d / %d" % (shown, len(self.proc_all)))
        except tk.TclError:
            pass

    def _proc_kill(self):
        pids = list(self.tv_procs.selection())
        if not pids:
            messagebox.showinfo("提示", "先在列表里选中要结束的进程", parent=self.win)
            return
        if not messagebox.askyesno(
                "确认结束",
                "要结束这 %d 个进程吗？\n\n%s\n\n"
                "结束系统关键进程可能导致盒子重启或黑屏。" %
                (len(pids), "、".join(pids[:10]) + ("…" if len(pids) > 10 else "")),
                parent=self.win):
            return
        self.proc_status.configure(text="结束中…")

        def done(r, err):
            if err:
                self.proc_status.configure(text="失败：" + err)
                return
            self.proc_status.configure(text="已结束 %d / 共 %d"
                                       % (r.get("done", 0), r.get("count", 0)))
            self._load_procs()
        self._bg("proc-kill", {"pids": [int(x) for x in pids]}, done)

    # ------------------------------------------------------- 16 遥控键值
    def _page_keymap(self):
        p = tk.Frame(self.body, bg=WHITE)
        # 标题行右侧放状态文字：那一片本来空着，比挤在按钮后面宽松
        hr = tk.Frame(p, bg=WHITE)
        hr.pack(fill="x", padx=22, pady=(20, 4))
        tk.Label(hr, text="遥控键值", bg=WHITE, fg=TEXT,
                 font=(UI, 14, "bold")).pack(side="left")
        self.km_status = tk.Label(hr, text="", bg=WHITE, fg=MUTED, font=FONT_S,
                                  anchor="e", justify="right")
        self.km_status.pack(side="right")
        tk.Label(p, text="按盒子遥控器上的键，抓出它上报的扫描码；再把某个扫描码改绑成别的功能键。"
                         "改完要重启盒子才会生效。",
                 bg=WHITE, fg=SUB, font=FONT, justify="left",
                 wraplength=640).pack(anchor="w", padx=22, pady=(0, 14))

        self._km_devs = {}
        self._km_files = []
        self._km_current = ""
        self._km_busy = False

        # ---- 采集
        r0 = self._row(p)
        tk.Label(r0, text="采集设备", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.km_device = tk.StringVar()
        self.km_dev_box = ttk.Combobox(r0, textvariable=self.km_device, width=24,
                                       font=FONT, state="readonly")
        self.km_dev_box.pack(side="left", padx=8)
        tk.Label(r0, text="时长", bg=WHITE, fg=TEXT, font=FONT).pack(side="left",
                                                                 padx=(10, 0))
        self.km_secs = tk.StringVar(value="20")
        ttk.Spinbox(r0, from_=5, to=120, textvariable=self.km_secs, width=5,
                    font=FONT).pack(side="left", padx=6)
        tk.Label(r0, text="秒", bg=WHITE, fg=MUTED, font=FONT_S).pack(side="left")
        self.km_cap_btn = RoundedButton(r0, "开始采集", kind="primary", height=32,
                                        width=96, surface=WHITE,
                                        command=self._km_capture)
        self.km_cap_btn.pack(side="left", padx=(12, 0))

        # ---- 采集结果
        box = tk.Frame(p, bg=WHITE)
        box.pack(fill="both", expand=True, padx=22, pady=(6, 6))
        tv = ttk.Treeview(box, columns=("code", "hex", "linux", "android", "times"),
                          show="headings", height=7, selectmode="browse")
        for key, title, width, anchor, stretch in (
                ("code", "扫描码", 76, "e", False),
                ("hex", "十六进制", 84, "e", False),
                ("linux", "内核键名", 186, "w", True),
                ("android", "当前映射为", 168, "w", True),
                ("times", "按键次数", 80, "e", False)):
            tv.heading(key, text=title)
            tv.column(key, width=width, minwidth=width, anchor=anchor, stretch=stretch)
        sb = ttk.Scrollbar(box, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tv.bind("<<TreeviewSelect>>", lambda e: self._km_pick())
        self.tv_keys = tv

        # ---- 改键
        r1 = self._row(p)
        tk.Label(r1, text="改键", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        tk.Label(r1, text="扫描码", bg=WHITE, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 4))
        self.km_code = tk.StringVar()
        ttk.Entry(r1, textvariable=self.km_code, width=8,
                  font=FONT).pack(side="left", ipady=1)
        tk.Label(r1, text="改成", bg=WHITE, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 4))
        self.km_target = tk.StringVar()
        ttk.Combobox(r1, textvariable=self.km_target, width=15, font=FONT,
                     values=KM_KEYS).pack(side="left")
        RoundedButton(r1, "预览", kind="outline", height=30, width=58, surface=WHITE,
                      command=lambda: self._km_do("preview")).pack(side="left",
                                                                  padx=(12, 0))
        RoundedButton(r1, "写入并备份", kind="primary", height=30, width=100,
                      surface=WHITE,
                      command=lambda: self._km_do("write")).pack(side="left", padx=(8, 0))

        r2 = self._row(p)
        tk.Label(r2, text="当前文件", bg=WHITE, fg=MUTED,
                 font=FONT_S).pack(side="left")
        self.km_file = tk.Label(r2, text="—", bg=WHITE, fg=LINK_BLUE, font=FONT_S)
        self.km_file.pack(side="left", padx=(6, 0))
        RoundedButton(r2, "删除映射", kind="pink", height=26, width=82, surface=WHITE,
                      command=lambda: self._km_do("remove")).pack(side="left",
                                                                  padx=(12, 0))
        RoundedButton(r2, "还原备份", kind="link", height=26, width=82, surface=WHITE,
                      command=self._km_restore).pack(side="left", padx=(6, 0))

        # ---- 使用说明（页面内只放要点，完整版走弹窗，免得挤掉表格）
        r3 = self._row(p)
        tk.Label(r3, text="使用说明", bg=WHITE, fg=TEXT,
                 font=(UI, 10, "bold")).pack(side="left")
        RoundedButton(r3, "完整说明", kind="link", height=26, width=82, surface=WHITE,
                      command=self._km_help).pack(side="left", padx=(12, 0))

        wrap = tk.Frame(p, bg="#FBFBFC", highlightthickness=1,
                        highlightbackground="#ECEDF0")
        wrap.pack(fill="x", padx=22, pady=(0, 16))
        tip = tk.Text(wrap, height=6, wrap="char", font=FONT_S, bg="#FBFBFC",
                      fg="#4B4F55", bd=0, padx=12, pady=10, relief="flat",
                      highlightthickness=0)
        tip.tag_configure("h", foreground=TEXT, font=(UI, 9, "bold"))
        for chunk, tag in (
                ("一、采集  ", "h"),
                ("点「开始采集」，在倒计时内把遥控器上想查的键都按一遍。表格最左「扫描码」是这颗键的"
                 "真正身份，右边「当前映射为」是系统现在把它当成什么键。\n", None),
                ("二、改键  ", "h"),
                ("点表格里的一行 → 扫描码自动填好 →「改成」挑目标功能 → 先「预览」→ 再「写入并备份」。"
                 "原文件会自动备份，改错了点「还原备份」。\n", None),
                ("三、生效  ", "h"),
                ("改完必须重启盒子，键位表才会重新加载。\n", None),
                ("更详细的做法与常见问题见右上「完整说明」。", "h"),
        ):
            tip.insert("end", chunk, tag)
        tip.configure(state="disabled")
        tip.pack(side="left", fill="both", expand=True)

        return p

    def _km_help(self):
        """完整使用说明：独立窗口，内容比页面内的摘要详细"""
        w = tk.Toplevel(self.win)
        w.title("遥控键值 · 使用说明")
        w.minsize(560, 460)
        _place_center(w, self.win, 620, 560)
        w.configure(bg=WHITE)
        w.transient(self.win)

        tk.Label(w, text="遥控键值：采集与替换", bg=WHITE, fg=TEXT,
                 font=(UI, 14, "bold")).pack(anchor="w", padx=22, pady=(18, 2))
        tk.Label(w, text="遥控器上的每一颗键，在系统里都有一个「扫描码」；"
                         "系统再按 .kl 键布局文件把它翻译成具体功能。",
                 bg=WHITE, fg=SUB, font=FONT, justify="left",
                 wraplength=560).pack(anchor="w", padx=22, pady=(0, 12))

        # 按钮先占住底部，否则文本框按请求高度把按钮顶出窗口
        RoundedButton(w, "知道了", kind="primary", height=34, width=96, surface=WHITE,
                      command=w.destroy).pack(side="bottom", pady=(10, 18))

        body = tk.Frame(w, bg=WHITE)
        body.pack(fill="both", expand=True, padx=22)
        t = tk.Text(body, wrap="char", font=FONT, bg=WHITE, fg="#3C4046", bd=0,
                    padx=0, pady=0, relief="flat", highlightthickness=0, height=9)
        sb = ttk.Scrollbar(body, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        t.tag_configure("h", foreground=TEXT, font=(UI, 11, "bold"), spacing1=10,
                        spacing3=4)
        t.tag_configure("warn", foreground="#C0392B")

        for chunk, tag in (
                ("一、先采集：看看每颗键到底是什么\n", "h"),
                ("1. 「采集设备」选遥控器那台（名字一般带 keyboard，机顶盒上通常是 event0）。\n"
                 "2. 「时长」默认 20 秒，点「开始采集」，然后在这段时间内把想查的键依次按一遍。\n"
                 "3. 按完等倒计时结束，表格里会出现你按过的每一颗键：\n"
                 "   · 扫描码：这颗键上报的原始编号，也是改键时要填的数字；\n"
                 "   · 内核键名：扫描码在系统内核里的名字，例如 KEY_HOMEPAGE；\n"
                 "   · 当前映射为：系统目前把它当作哪个功能键，显示「（未映射）」表示这颗键还没人管；\n"
                 "   · 按键次数：同一次采集里按了几下。\n"
                 "4. 同一个扫描码按多次只会占一行，次数累加 —— 方便确认自己按的是不是同一颗键。\n", None),

                ("二、再改键：把某个扫描码换个功能\n", "h"),
                ("1. 在表格里点中那一行，扫描码会自动填到「改键 → 扫描码」。也可以手动输入，"
                 "支持十进制（172）或十六进制（0xac）。\n"
                 "2. 「改成」里挑一个目标功能键。列表里没有的也能直接手输，例如 "
                 "MEDIA_PLAY_PAUSE、CHANNEL_UP、PROG_RED。\n"
                 "3. 先点「预览」：会弹窗显示「改前这一行」和「改后这一行」，此时文件一个字都没动。\n"
                 "4. 确认无误再点「写入并备份」。写入前会先把原文件备份到盒子的 "
                 "/sdcard/.stb_keylayout/，文件名带时间戳。\n"
                 "5. 想彻底去掉某颗键的映射，就用「删除映射」，它会删掉对应那一整行。\n", None),

                ("三、改完要重启\n", "h"),
                ("键布局表只在系统启动时（以及输入设备热插拔时）加载。改完必须重启盒子，"
                 "新的键位才会生效。重启前界面上的映射显示已经变了，但按键行为还是旧的，这是正常的。\n", None),

                ("四、改错了怎么退回去\n", "h"),
                ("点「还原备份」，会用这个文件最近一次的备份覆盖回去。备份按时间戳排列，"
                 "默认取最新那份 —— 也就是撤销你最近一次改动。还原之后同样要重启才生效。\n", None),

                ("五、几种常见用法\n", "h"),
                ("· 遥控器某颗键按了没反应：采集它。如果「当前映射为」是「（未映射）」，"
                 "说明系统不认识这颗键，给它绑一个功能即可（例如 DPAD_CENTER 或 BACK）。\n"
                 "· 两颗键位置不顺手：采集两颗键分别记下扫描码，然后把 A 的扫描码改成 B 的键名、"
                 "B 的扫描码改成 A 的键名，等于对调。\n"
                 "· 想把某颗键变成「返回」：扫描码不用动，把目标改成 BACK 即可。\n"
                 "· 原厂把某个键绑成了用不上的功能（比如购物、游戏大厅）：直接改绑成 HOME 或 MENU。\n", None),

                ("六、写不进去怎么办\n", "h"),
                ("· 需要 root，并且 /system 要挂成可写。先到「工具箱 → 系统可写」执行一次，再回来重试。\n"
                 "· Android 7 以上如果启用了 dm-verity，光改文件不够，还要先关闭校验（本工具不做这步，"
                 "需要你自己处理），否则重启会被还原或起不来。\n"
                 "· 写入成功后，工具会重新读一遍文件核对，核对不上会直接报错并指出备份位置，"
                 "不会出现「显示成功其实没写进去」。\n", "warn"),

                ("七、采集不到按键时\n", "h"),
                ("· 先确认下拉里选的是遥控器对应的设备，别选成鼠标（Hi mouse / Optical Mouse）。\n"
                 "· 按键时盒子屏幕上要有反应（能选中、能跳转），否则说明这颗键根本没被 Android 收到，"
                 "不是本工具的问题。\n"
                 "· 部分老盒子的遥控走红外直连、由厂商私有服务处理，不经过 Android 输入子系统，"
                 "这种情况 getevent 抓不到，也就无法用本功能改键。\n", "warn"),
        ):
            t.insert("end", chunk, tag)
        t.configure(state="disabled")

    def _km_refresh(self):
        """读输入设备清单与当前键布局文件"""
        try:
            self.km_status.configure(text="读取设备…")
        except tk.TclError:
            return

        def done(r, err):
            if err:
                self.km_status.configure(text="读取失败：" + err)
                return
            devs, labels = {}, []
            for d in (r.get("devices") or []):
                path = d.get("path") or ""
                if not path:
                    continue
                lbl = "%s  %s" % (path.rsplit("/", 1)[-1], d.get("name") or "")
                lbl = lbl.strip()
                labels.append(lbl)
                devs[lbl] = path
            self._km_devs = devs
            self.km_dev_box.configure(values=labels)

            active = r.get("active") or {}
            pick = ""
            for lbl, path in devs.items():       # 优先选当前生效遥控器那份
                if path in active:
                    pick = lbl
                    break
            if not pick and labels:
                pick = labels[0]
            if pick:
                self.km_device.set(pick)

            self._km_files = [f["name"] for f in (r.get("files") or [])]
            cur = ""
            chosen = devs.get(self.km_device.get())
            if chosen and chosen in active:
                cur = active[chosen]
            if not cur and active:
                cur = list(active.values())[0]
            self._km_current = cur
            self.km_file.configure(text=cur or "没识别到当前键布局文件")
            self.km_status.configure(
                text="就绪 · %d 个键布局文件" % len(self._km_files))
        self._bg("keymap-list", {}, done)

    def _km_capture(self):
        if self._km_busy:
            messagebox.showinfo("提示", "正在采集，等这一轮结束再点", parent=self.win)
            return
        try:
            secs = max(5, min(int(self.km_secs.get() or 20), 120))
        except ValueError:
            secs = 20
        self.km_secs.set(str(secs))
        self._km_busy = True
        try:
            self.km_cap_btn.set_state("disabled")
            self.km_cap_btn.set_text("采集中…")
        except Exception:
            pass
        self.km_status.configure(text="采集中…请在 %d 秒内按遥控器" % secs)

        params = {"seconds": secs}
        dev = getattr(self, "_km_devs", {}).get(self.km_device.get())
        if dev:
            params["device"] = dev

        def done(r, err):
            self._km_busy = False
            try:
                self.km_cap_btn.set_state("normal")
                self.km_cap_btn.set_text("开始采集")
            except Exception:
                pass
            if err:
                self.km_status.configure(text="采集失败：" + err)
                return
            keys = r.get("keys") or []
            tv = self.tv_keys
            tv.delete(*tv.get_children())
            for k in keys:
                tv.insert("", "end", iid=str(k["code"]), values=(
                    k["code"], k["hex"], k["linux"],
                    k["android"] or "（未映射）", k["count"]))
            if keys:
                self.km_status.configure(
                    text="采到 %d 个键 · %s" % (len(keys), r.get("device_name")
                                              or r.get("device") or ""))
            else:
                self.km_status.configure(
                    text="一个键都没收到：确认选的是遥控器那台设备，且按键时盒子有反应")
        self._bg("keycap", params, done)

    def _km_pick(self):
        sel = self.tv_keys.selection()
        if not sel:
            return
        code = sel[0]
        self.km_code.set(code)
        vals = self.tv_keys.item(code, "values")
        if len(vals) > 3 and vals[3] and not str(vals[3]).startswith("（"):
            self.km_target.set(str(vals[3]))

    def _km_do(self, mode):
        code = self.km_code.get().strip()
        if not code:
            messagebox.showinfo("提示", "先在上面的表格里选一个键，或手动填扫描码",
                                parent=self.win)
            return
        params = {"code": code}
        if self._km_current:
            params["file"] = self._km_current

        if mode == "preview":
            params["dry_run"] = True
        elif mode == "remove":
            params["remove"] = True
            if not messagebox.askyesno(
                    "确认删除",
                    "把扫描码 %s 的映射整行删掉？\n\n删掉后这颗键不再响应任何功能，"
                    "原文件仍会备份。" % code, parent=self.win):
                return
        else:
            target = self.km_target.get().strip()
            if not target:
                messagebox.showinfo("提示", "先在「改成」里选一个目标功能键",
                                    parent=self.win)
                return
            params["key"] = target
            if not messagebox.askyesno(
                    "确认改键",
                    "把扫描码 %s 改成 %s？\n\n原文件会先备份到盒子的 "
                    "/sdcard/.stb_keylayout/。\n改完要重启盒子才生效。"
                    % (code, target), parent=self.win):
                return
        self.km_status.configure(text="处理中…")

        def done(r, err):
            if err:
                self.km_status.configure(text="失败：" + err)
                return
            if r.get("dry_run"):
                messagebox.showinfo(
                    "预览（未写入）",
                    "文件：%s\n扫描码：%s（%s）\n\n改前：%s\n改后：%s\n\n"
                    "确认无误再点「写入并备份」。"
                    % (r.get("file"), r.get("code"), r.get("linux"),
                       r.get("before") or "（原本没有这一行）",
                       r.get("after") or "（整行删除）"),
                    parent=self.win)
                self.km_status.configure(text="预览完成，文件未改动")
                return

            new_val = r.get("android") or "（未映射）"
            tv = self.tv_keys
            if code in tv.get_children():
                vals = list(tv.item(code, "values"))
                vals[3] = new_val
                tv.item(code, values=vals)
            act = {"replace": "已改", "append": "已新增", "remove": "已删除"}.get(
                r.get("action"), "已完成")
            self.km_status.configure(
                text="%s · 重启盒子后生效 · 备份 %s"
                     % (act, (r.get("backup") or "").rsplit("/", 1)[-1] or "无"))
        self._bg("keymap-set", params, done)

    def _km_restore(self):
        if not self._km_current:
            messagebox.showinfo("提示", "还没识别到当前键布局文件，先点「开始采集」"
                                        "或确认设备已连接", parent=self.win)
            return
        if not messagebox.askyesno(
                "确认还原",
                "用最近一次备份覆盖 %s？\n\n这会撤销这个文件上最近一次改动，"
                "还原同样要重启才生效。" % self._km_current, parent=self.win):
            return
        self.km_status.configure(text="还原中…")

        def done(r, err):
            if err:
                self.km_status.configure(text="还原失败：" + err)
                return
            self.km_status.configure(
                text="已从 %s 还原（%d 个键）· 重启后生效"
                     % ((r.get("from") or "").rsplit("/", 1)[-1], r.get("keys") or 0))
        self._bg("keymap-restore", {"file": self._km_current}, done)

    # ---------------------------------------------------------- 6 ADB 服务
    def _page_adb_server(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "ADB 服务管理",
                   "管理本机 adb server。停止或重启会让所有设备掉线，需要重新检测设备。")
        warn = tk.Label(
            p, bg="#FFF6E5", fg="#B7791F", font=FONT_B, justify="left",
            wraplength=620, padx=14, pady=10,
            text="⚠  这里的操作影响本机所有 adb 设备（不止这台盒子），请谨慎操作。")
        warn.pack(fill="x", padx=22, pady=(0, 10))

        specs = (("start", "启动服务", "start-server", "primary"),
                 ("stop", "停止服务", "kill-server", "pink"),
                 ("restart", "重启服务", "restart-server", "outline"),
                 ("status", "服务状态", "check-server", "outline"))
        for i in range(0, 4, 2):
            row = self._row(p)
            for act, title, sub, kind in specs[i:i + 2]:
                cell = tk.Frame(row, bg=WHITE)
                cell.pack(side="left", padx=(0, 14))
                RoundedButton(cell, title, kind=kind, height=34, width=124,
                              surface=WHITE,
                              command=lambda a=act: self.exec_api(
                                  "adbserver", "adb-server", {"action": a},
                                  self._fmt_adb_server,
                                  busy="执行中…")).pack(side="left")
                tk.Label(cell, text=sub, bg=WHITE, fg=MUTED,
                         font=FONT_S).pack(side="left", padx=(8, 0))
        self._out(p, "adbserver", height=6)
        self.exec_api("adbserver", "adb-server", {"action": "status"},
                      self._fmt_adb_server, busy="查询中…")
        return p

    @staticmethod
    def _fmt_adb_server(r):
        names = {"start": "启动", "stop": "停止", "restart": "重启", "status": "状态"}
        act = r.get("action")
        lines = ["%s：%s" % (names.get(act, act), "成功" if r.get("ok") else "失败"),
                 "服务状态：%s" % ("运行中" if r.get("alive") else "未运行")]
        if act == "status":
            if r.get("version"):
                lines.append(r["version"])
            dev = r.get("devices") or []
            lines.append("在线设备 %d 台：" % len(dev))
            for d in dev:
                lines.append("  " + d)
        else:
            msg = (r.get("msg") or "").strip()
            if msg:
                lines.append(msg)
            lines.append("")
            lines.append("若设备掉了：回主界面点「检测设备」重连即可。")
        return "\n".join(lines)

    # ---------------------------------------------------------- 7 虚拟遥控
    def _page_remote(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "虚拟遥控",
                   "点按钮等于按盒子遥控器；文字会直接输入到当前焦点框（搜片名、填地址用得上）。")

        wrap = tk.Frame(p, bg=WHITE)
        wrap.pack(fill="both", expand=True, padx=22, pady=(2, 16))

        cv, box = self._rv_card(wrap, 300, 500)
        cv.pack(side="left", anchor="n")
        self._rv_pad(box)

        side = tk.Frame(wrap, bg=WHITE)
        side.pack(side="left", anchor="n", padx=(16, 0), fill="both", expand=True)
        self._rv_device(side)
        self._rv_text(side)
        self._rv_log(side)
        self._rv_sync()
        return p

    # ---------------- 遥控页构件
    RV_CARD = "#F7F8FA"
    # 右侧三张卡片宽度。原来 300，页面在 940 宽窗口下尚余 46px 没用上，
    # 型号名长一点（X96Max_Plus2_AI）就会顶到卡片右缘、把「● 在线」裁成半个字
    RV_W = 340

    def _rv_card(self, parent, w, h, radius=16, fill=None):
        """圆角卡片：返回 (画布, 内容框)，内容框已铺满整张卡片"""
        fill = fill or self.RV_CARD
        cv = tk.Canvas(parent, width=w, height=h, bg=WHITE,
                       highlightthickness=0, bd=0)
        ph = _rr_photo(w, h, radius, fill, "#E9EAEE")
        if ph is not None:
            cv.create_image(0, 0, anchor="nw", image=ph)
            cv.keep = ph
        inner = tk.Frame(cv, bg=fill)
        cv.create_window(0, 0, window=inner, anchor="nw", width=w, height=h)
        return cv, inner

    @staticmethod
    def _rv_key(cv, cx, cy, w, h, cmd, glyph="", font=None, fill="#FFFFFF",
                border="#E6E7EB", fg="#33363B", radius=None, icon=""):
        """在画布上画一个圆角（或圆形）按键，带 hover 手型与点击。

        icon：LINE_ICONS 里的线性图标名（纪律十二，取代 emoji glyph）；
        glyph 保留给 ← / ⌂ / ≡ 这类单色文本符号。
        """
        tag = "rv%d" % (getattr(cv, "_rvn", 0) + 1)
        cv._rvn = getattr(cv, "_rvn", 0) + 1
        ph = _rr_photo(w, h, h // 2 if radius is None else radius, fill, border)
        if ph is not None:
            cv.create_image(cx, cy, anchor="center", image=ph, tags=(tag,))
        if icon:
            draw_line_icon(cv, icon, cx, cy, size=16, color=fg, width=2)
        elif glyph:
            cv.create_text(cx, cy, text=glyph, font=font or FONT_L, fill=fg,
                           tags=(tag,))
        cv.tag_bind(tag, "<Button-1>", lambda e: cmd())
        cv.tag_bind(tag, "<Enter>", lambda e: cv.configure(cursor="hand2"))
        cv.tag_bind(tag, "<Leave>", lambda e: cv.configure(cursor=""))
        return tag

    def _rv_pad(self, box):
        """遥控器本体：电源 / 静音 / 圆形方向盘 / 返回主页菜单 / 音量 / 两个小圆

        尺寸按 300x500 画：工具箱窗口只有 940x640，右侧交互区实际可用约 620 宽，
        卡片再大就会被窗口右缘和下缘切掉（之前 556 高时音量键整个看不见）。
        """
        W, H = 300, 500
        cv = tk.Canvas(box, width=W, height=H, bg=self.RV_CARD,
                       highlightthickness=0, bd=0)
        cv.pack()
        CX, CY, R = W // 2, 190, 96
        dark = "#565C6B"

        # 圆形方向盘底盘
        cv.create_oval(CX - R, CY - R, CX + R, CY + R, fill="#FFFFFF",
                       outline="#E9EAEE")
        cv.create_oval(CX - R + 3, CY - R + 3, CX + R - 3, CY + R - 3,
                       fill="", outline="#F4F5F7")
        # 四个方向三角
        tris = {
            "up": cv.create_polygon(CX, CY - 80, CX - 12, CY - 60, CX + 12, CY - 60,
                                    fill=dark, outline=""),
            "down": cv.create_polygon(CX, CY + 80, CX - 12, CY + 60, CX + 12, CY + 60,
                                      fill=dark, outline=""),
            "left": cv.create_polygon(CX - 80, CY, CX - 60, CY - 12, CX - 60, CY + 12,
                                      fill=dark, outline=""),
            "right": cv.create_polygon(CX + 80, CY, CX + 60, CY - 12, CX + 60, CY + 12,
                                       fill=dark, outline=""),
        }
        # 中央 OK
        cv.create_oval(CX - 38, CY - 38, CX + 38, CY + 38, fill="#D8E5FB",
                       outline="#C6D8F6")
        cv.create_text(CX, CY, text="OK", font=(UI, 14, "bold"), fill="#2C5A9E")

        def region(e):
            dx, dy = e.x - CX, e.y - CY
            d = (dx * dx + dy * dy) ** 0.5
            if d <= 38:
                return "ok"
            if d <= R:
                if abs(dx) >= abs(dy):
                    return "right" if dx > 0 else "left"
                return "down" if dy > 0 else "up"
            return ""

        def on_move(e):
            hit = region(e)
            cv.configure(cursor="hand2" if hit else "")
            for name, item in tris.items():
                cv.itemconfigure(item, fill=BLUE if name == hit else dark)

        cv.bind("<Motion>", on_move)
        cv.bind("<Leave>", lambda e: on_move(type("E", (), {"x": 0, "y": 0})()))
        cv.bind("<Button-1>", lambda e: self._send_key(region(e)) if region(e) else None)

        # 顶部：电源（红圈 + 手绘电源符号）/ 静音
        self._rv_key(cv, 68, 48, 42, 42, lambda: self._send_key("power"),
                     fill="#FFFFFF", border="#F3D6D4")
        cv.create_arc(57, 37, 79, 59, start=115, extent=310, style="arc",
                      outline=RED, width=2)
        cv.create_line(68, 35, 68, 48, fill=RED, width=2)
        self._rv_key(cv, 232, 48, 42, 42, lambda: self._send_key("mute"),
                     icon="mute")

        # 返回 / 主页 / 菜单
        for cx, glyph, name in ((68, "←", "back"), (150, "⌂", "home"),
                                (232, "≡", "menu")):
            self._rv_key(cv, cx, 336, 58, 46, lambda n=name: self._send_key(n),
                         glyph=glyph, font=(UI, 15), radius=13)

        # 音量：左右两半，中间一条细缝（对齐参考图的摇摆键）
        self._rv_key(cv, 114, 402, 84, 42, lambda: self._send_key("vol_down"),
                     icon="vol0", radius=13)
        self._rv_key(cv, 186, 402, 84, 42, lambda: self._send_key("vol_up"),
                     icon="vol2", radius=13)
        cv.create_line(150, 391, 150, 413, fill="#E6E7EB")

        # 底部两个小圆：搜索 / 相机
        self._rv_key(cv, 116, 456, 34, 34, lambda: self._send_key("search"),
                     icon="search")
        self._rv_key(cv, 184, 456, 34, 34, lambda: self._send_key("camera"),
                     icon="camera")

    def _rv_device(self, parent):
        W = self.RV_W
        cv, box = self._rv_card(parent, W, 106)
        cv.pack(anchor="w")

        ic = tk.Canvas(box, width=48, height=48, bg=self.RV_CARD,
                       highlightthickness=0, bd=0)
        ic.place(x=18, y=28)
        ph = _rr_photo(48, 48, 15, "#E8F0FE", "#E8F0FE")
        if ph is not None:
            ic.create_image(0, 0, anchor="nw", image=ph)
            ic.keep = ph
        draw_line_icon(ic, "tv", 24, 24, size=26, color=BLUE)

        hdr = tk.Frame(box, bg=self.RV_CARD)
        hdr.place(x=78, y=16)
        tk.Label(hdr, text="当前控制设备", bg=self.RV_CARD, fg=MUTED,
                 font=FONT_S).pack(side="left")
        # 徽标跟在灰色小标题后面：标题行右侧空间足够，绝不会像原先那样
        # 被长型号名（X96Max_Plus2_AI）挤到卡片右缘、裁成「● 在」半个字
        self.rv_badge = tk.Label(hdr, text="● 离线", bg=self.RV_CARD, fg=MUTED,
                                 font=FONT_S)
        self.rv_badge.pack(side="left", padx=(8, 0))
        # 型号独占一行，超长时按真实字宽截断补省略号（兜底）
        self.rv_model = tk.Label(box, text="—", bg=self.RV_CARD, fg=TEXT,
                                 font=(UI, 15, "bold"), anchor="w")
        self.rv_model.place(x=78, y=38)
        self.rv_serial = tk.Label(box, text="Serial: —", bg=self.RV_CARD, fg=MUTED,
                                  font=FONT_S, anchor="w")
        self.rv_serial.place(x=78, y=76)

        RoundedButton(box, "刷新", kind="link", height=26, width=54,
                      surface=self.RV_CARD, command=self._rv_sync).place(
            x=W - 54 - 14, y=18)

    def _rv_text(self, parent):
        W = self.RV_W
        cv, box = self._rv_card(parent, W, 124)
        cv.pack(anchor="w", pady=(12, 0))

        ic = tk.Canvas(box, width=34, height=34, bg=self.RV_CARD,
                       highlightthickness=0, bd=0)
        ic.place(x=18, y=18)
        ph = _rr_photo(34, 34, 10, "#FFF0DC", "#FFF0DC")
        if ph is not None:
            ic.create_image(0, 0, anchor="nw", image=ph)
            ic.keep = ph
        draw_line_icon(ic, "keyboard", 17, 17, size=18, color=ORANGE)

        tk.Label(box, text="快捷文本输入", bg=self.RV_CARD, fg=TEXT,
                 font=FONT_LB).place(x=62, y=24)

        self.remote_text = tk.StringVar()
        ent = ttk.Entry(box, textvariable=self.remote_text, font=FONT)
        ent.place(x=18, y=68, width=W - 36 - 76, height=32)
        ent.bind("<Return>", lambda e: self._send_text())
        RoundedButton(box, "发送", kind="orange", height=32, width=68,
                      surface=self.RV_CARD,
                      command=self._send_text).place(x=W - 18 - 68, y=68)

    def _rv_log(self, parent):
        W = self.RV_W
        cv, box = self._rv_card(parent, W, 236)
        cv.pack(anchor="w", pady=(12, 0))
        tk.Label(box, text="操作记录", bg=self.RV_CARD, fg=MUTED,
                 font=FONT_S).place(x=18, y=12)
        t = tk.Text(box, height=6, wrap="word", font=MONO, bg=WHITE, fg="#5F6368",
                    bd=0, padx=10, pady=8, highlightthickness=1,
                    highlightbackground="#ECEDF0", state="disabled")
        t.place(x=18, y=36, width=W - 36, height=236 - 36 - 14)
        self.outs["remote"] = t
        self.rv_tip = t

    @staticmethod
    def _rv_fit(text, font, maxw):
        """按真实字宽截断并补省略号：宁可少显示几个字，也不让文字压出卡片外。
        留 4px 余量，因为 measure 与 place 的实际宽度有零点几像素的出入"""
        f = tkfont.Font(font=font)
        if f.measure(text) + 4 <= maxw:
            return text
        while text and f.measure(text + "…") + 4 > maxw:
            text = text[:-1]
        return text + "…"

    def _rv_sync(self):
        """刷新「当前控制设备」卡片上的型号 / 在线状态 / 串号"""
        try:
            serial = self.app.adb_serial or ""
            info = getattr(self.app, "dev_info", None) or {}
            online = bool(serial) and (stb_api.adb_device_map() or {}).get(serial, "") == "device"
            self.rv_badge.configure(text="● 在线" if online else "● 离线",
                                    fg=GREEN if online else MUTED)
            # 型号 / 串号按真实字宽截断，量出来再放，别赌字体度量
            self.rv_model.configure(text=self._rv_fit(
                info.get("model") or "未连接盒子", (UI, 15, "bold"),
                self.RV_W - 78 - 16))
            self.rv_serial.configure(text=self._rv_fit(
                "Serial: %s" % (serial or "—"), FONT_S, self.RV_W - 78 - 16))
        except tk.TclError:
            pass

    def _send_key(self, name):
        self._append_remote("→ 发送按键 %s" % name)

        def done(r, err):
            if err:
                self._append_remote("✗ %s 失败：%s" % (name, err))
                return
            self._append_remote("✓ %s（keycode %s）" % (name, r.get("code")))
        self._bg("key", {"name": name}, done)

    def _send_text(self):
        text = self.remote_text.get()
        if not text.strip():
            return

        def done(r, err):
            if err:
                self._append_remote("✗ 输入失败：" + err)
                return
            self._append_remote("✓ 已输入：%s" % text)
            self.remote_text.set("")
        self._bg("text", {"content": text}, done)

    def _append_remote(self, msg):
        w = self.outs.get("remote")
        if w is None:
            return
        try:
            w.configure(state="normal")
            w.insert("end", msg + "\n")
            w.see("end")
            w.configure(state="disabled")
        except tk.TclError:
            pass

    # ---------------------------------------------------------- 5 应用安装
    def _page_install(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "应用安装",
                   "把本地 APK 装到盒子上；批量模式一次选多个，装完逐个给结果。")

        r0 = self._row(p)
        self.install_mode = tk.StringVar(value="single")
        self.apk_files = []
        self.btn_i_single = RoundedButton(r0, "单个安装", kind="tab_on", height=34,
                                          width=104, surface=WHITE,
                                          command=lambda: self._imode("single"))
        self.btn_i_single.pack(side="left")
        self.btn_i_batch = RoundedButton(r0, "批量安装", kind="tab_off", height=34,
                                         width=104, surface=WHITE,
                                         command=lambda: self._imode("batch"))
        self.btn_i_batch.pack(side="left", padx=8)

        box = tk.Frame(p, bg="#F7F8FA", highlightthickness=1,
                       highlightbackground=GRP, cursor="hand2")
        box.pack(fill="x", padx=22, pady=(0, 8))
        self.lbl_apk = tk.Label(box, text="点击选择 APK 文件\n支持 .apk 格式",
                                bg="#F7F8FA", fg=TEXT, font=FONT, justify="center",
                                cursor="hand2")
        self.lbl_apk.pack(pady=14)
        for w in (box, self.lbl_apk):
            w.bind("<Button-1>", lambda e: self._pick_apks())

        self.opt_replace = self._opt(p, "替换已存在的应用", "装了同包名则覆盖为新版本", True)
        self.opt_grant = self._opt(p, "自动授予权限", "装完直接给运行时权限（Android 6+）")
        self.opt_sdcard = self._opt(p, "安装到 SD 卡", "装到外部存储（新系统已废弃）")
        self.opt_downgrade = self._opt(p, "允许降级安装", "允许装版本号更低的包")
        self.opt_test = self._opt(p, "允许测试应用", "允许装 debug/test 标记的包")

        ra = self._row(p)
        RoundedButton(ra, "安装应用", kind="primary", height=34, width=112,
                      surface=WHITE, command=self._do_install).pack(side="left")
        RoundedButton(ra, "清空选择", kind="outline", height=34, width=88,
                      surface=WHITE, command=self._clear_apks).pack(side="left", padx=8)
        self._out(p, "install", height=5)
        return p

    def _opt(self, p, title, hint, default=False):
        """一行安装选项：勾选框 + 灰色说明"""
        row = tk.Frame(p, bg=WHITE)
        row.pack(fill="x", padx=22, pady=1)
        var = tk.BooleanVar(value=default)
        CheckBox(row, title, var, surface=WHITE).pack(side="left")
        tk.Label(row, text=hint, bg=WHITE, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))
        return var

    def _imode(self, mode):
        self.install_mode.set(mode)
        single = mode == "single"
        self.btn_i_single.set_kind("tab_on" if single else "tab_off")
        self.btn_i_batch.set_kind("tab_off" if single else "tab_on")
        if self.apk_files and len(self.apk_files) > 1 and single:
            self.apk_files = self.apk_files[:1]
            self._render_apks()

    def _pick_apks(self):
        types = [("Android 安装包", "*.apk"), ("所有文件", "*.*")]
        if self.install_mode.get() == "single":
            f = filedialog.askopenfilename(parent=self.win, title="选择 APK",
                                           filetypes=types)
            self.apk_files = [f] if f else []
        else:
            fs = filedialog.askopenfilenames(parent=self.win, title="选择 APK（可多选）",
                                             filetypes=types)
            self.apk_files = list(fs)
        self._render_apks()

    def _render_apks(self):
        files = self.apk_files
        if not files:
            text = "点击选择 APK 文件\n支持 .apk 格式"
        else:
            total = 0
            for f in files:
                try:
                    total += os.path.getsize(f)
                except OSError:
                    pass
            head = "%d 个文件，共 %s\n%s" % (len(files), stb_api.human(total),
                                             os.path.basename(files[0]))
            if len(files) > 1:
                head += " 等"
            text = head
        try:
            self.lbl_apk.configure(text=text)
        except tk.TclError:
            pass

    def _clear_apks(self):
        self.apk_files = []
        self._render_apks()
        self._set_text(self.outs.get("install"), "")

    def _do_install(self):
        if not self.apk_files:
            self._set_text(self.outs.get("install"), "请先点击上方区域选择 APK 文件")
            return
        params = {"files": list(self.apk_files),
                  "replace": self.opt_replace.get(),
                  "grant": self.opt_grant.get(),
                  "sdcard": self.opt_sdcard.get(),
                  "downgrade": self.opt_downgrade.get(),
                  "test": self.opt_test.get()}
        self.exec_api("install", "install", params, self._fmt_install,
                      busy="正在安装…（大包需要一点时间）")

    @staticmethod
    def _fmt_install(r):
        lines = ["共 %d 个：成功 %d，失败 %d"
                 % (r.get("count", 0), r.get("done", 0), r.get("failed", 0)), ""]
        for it in r.get("results", []):
            lines.append("%s %s" % ("✓" if it["ok"] else "✗", it["file"]))
            detail = "    %s" % it["msg"]
            if it.get("sec"):
                detail += " ｜ %s ｜ %ss" % (stb_api.human(it.get("bytes") or 0),
                                             it["sec"])
            lines.append(detail)
        if r.get("note"):
            lines += ["", r["note"]]
        return "\n".join(lines)

    # ---------------------------------------------------------- 6 文件传送
    def _page_transfer(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "文件传送",
                   "上传：本地文件推到盒子；下载：把盒子里的文件取回本地目录。")

        tk.Label(p, text="上传（Push）", bg=WHITE, fg=TEXT,
                 font=FONT_B).pack(anchor="w", padx=22, pady=(2, 2))
        r1 = self._row(p)
        tk.Label(r1, text="设备保存路径", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.push_dest = tk.StringVar(value="/sdcard/")
        ttk.Entry(r1, textvariable=self.push_dest, width=24).pack(side="left", padx=8,
                                                                  ipady=1)
        RoundedButton(r1, "选择文件", kind="outline", height=34, width=88,
                      surface=WHITE, command=self._pick_upload).pack(side="left")
        self.push_files = []

        r2 = self._row(p)
        self.lbl_push = tk.Label(r2, text="未选择文件", bg=WHITE, fg=MUTED, font=FONT,
                                 anchor="w", width=52)
        self.lbl_push.pack(side="left")
        RoundedButton(r2, "开始上传", kind="primary", height=34, width=104,
                      surface=WHITE, command=self._do_push).pack(side="left", padx=(8, 0))

        tk.Frame(p, bg=GRID_LINE, height=1).pack(fill="x", padx=22, pady=6)
        tk.Label(p, text="下载（Pull）", bg=WHITE, fg=TEXT,
                 font=FONT_B).pack(anchor="w", padx=22, pady=(0, 2))
        r3 = self._row(p)
        tk.Label(r3, text="设备文件路径", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.pull_path = tk.StringVar(value="/sdcard/")
        ttk.Entry(r3, textvariable=self.pull_path, width=40).pack(side="left", padx=8,
                                                                  ipady=1)

        r4 = self._row(p)
        tk.Label(r4, text="本地保存到　", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.pull_dir = tk.StringVar(value=self.app.out_dir.get())
        ttk.Entry(r4, textvariable=self.pull_dir, width=40).pack(side="left", padx=8,
                                                                 ipady=1)
        RoundedButton(r4, "浏览", kind="outline", height=34, width=72, surface=WHITE,
                      command=lambda: self._pick_dir(self.pull_dir)).pack(side="left")
        RoundedButton(r4, "开始下载", kind="primary", height=34, width=104,
                      surface=WHITE, command=self._do_pull).pack(side="left", padx=(10, 0))

        self._out(p, "transfer", height=5)
        return p

    def _pick_upload(self):
        fs = filedialog.askopenfilenames(parent=self.win, title="选择要上传的文件")
        self.push_files = list(fs)
        if not fs:
            self.lbl_push.configure(text="未选择文件")
            return
        total = 0
        for f in fs:
            try:
                total += os.path.getsize(f)
            except OSError:
                pass
        if len(fs) == 1:
            self.lbl_push.configure(text="%s（%s）"
                                    % (os.path.basename(fs[0]), stb_api.human(total)))
        else:
            self.lbl_push.configure(text="%d 个文件，共 %s" % (len(fs),
                                                              stb_api.human(total)))

    def _do_push(self):
        if not self.push_files:
            self._set_text(self.outs.get("transfer"), "请先点「选择文件」")
            return
        self.exec_api("transfer", "push",
                      {"files": list(self.push_files), "dest": self.push_dest.get()},
                      self._fmt_push, busy="正在上传…")

    def _do_pull(self):
        path = self.pull_path.get().strip()
        if not path or path == "/sdcard/":
            self._set_text(self.outs.get("transfer"),
                           "请填写设备上的文件完整路径，例如 /sdcard/movie.mp4")
            return
        self.exec_api("transfer", "pull",
                      {"path": path, "out": self.pull_dir.get()},
                      self._fmt_pull, busy="正在下载…（大文件需要一点时间）")

    @staticmethod
    def _fmt_push(r):
        lines = ["保存到 %s：成功 %d / 共 %d"
                 % (r.get("dest"), r.get("done", 0), r.get("count", 0)), ""]
        for it in r.get("results", []):
            lines.append("%s %s → %s" % ("✓" if it["ok"] else "✗",
                                         it["file"], it.get("remote") or ""))
            detail = "    %s" % it.get("msg", "")
            if it.get("speed"):
                detail += " ｜ %s/s ｜ %ss" % (stb_api.human(it["speed"]), it.get("sec"))
            lines.append(detail)
        return "\n".join(lines)

    @staticmethod
    def _fmt_pull(r):
        return "已下载到：%s\n大小：%s ｜ 耗时 %ss ｜ %s/s" % (
            r.get("local"), stb_api.human(r.get("bytes") or 0), r.get("sec"),
            stb_api.human(r.get("speed") or 0))

    # ---------------------------------------------------------- 7 文件管理
    def _page_files(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "文件管理",
                   "浏览盒子里的文件：改内容、新建、删除。改系统目录要先点「系统可写」。")

        r = self._row(p)
        tk.Label(r, text="路径", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.fm_path = tk.StringVar(value="/sdcard")
        ent = ttk.Entry(r, textvariable=self.fm_path, width=34, font=FONT)
        ent.pack(side="left", padx=8, ipady=1)
        ent.bind("<Return>", lambda e: self._fm_list())
        RoundedButton(r, "上级", kind="outline", height=32, width=64, surface=WHITE,
                      command=self._fm_up).pack(side="left")
        RoundedButton(r, "刷新", kind="outline", height=32, width=64, surface=WHITE,
                      command=lambda: self._fm_list()).pack(side="left", padx=6)

        r2 = self._row(p)
        RoundedButton(r2, "新建文件夹", kind="outline", height=32, width=100,
                      surface=WHITE,
                      command=lambda: self._fm_new("dir")).pack(side="left")
        RoundedButton(r2, "新建文件", kind="outline", height=32, width=88,
                      surface=WHITE,
                      command=lambda: self._fm_new("file")).pack(side="left", padx=6)
        RoundedButton(r2, "编辑内容", kind="primary", height=32, width=88,
                      surface=WHITE,
                      command=self._fm_edit).pack(side="left")
        RoundedButton(r2, "删除", kind="pink", height=32, width=72, surface=WHITE,
                      command=self._fm_delete).pack(side="left", padx=6)
        tk.Label(r2, text="双击目录进入，双击文件编辑", bg=WHITE, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))

        box = tk.Frame(p, bg=WHITE)
        box.pack(fill="both", expand=True, padx=22, pady=(0, 4))
        tv = ttk.Treeview(box, columns=("name", "size", "perm", "owner", "time"),
                          show="headings", height=10, selectmode="browse")
        for key, title, width, anchor in (("name", "名称", 200, "w"),
                                          ("size", "大小", 72, "e"),
                                          ("perm", "权限", 96, "w"),
                                          ("owner", "属主", 100, "w"),
                                          ("time", "修改时间", 136, "w")):
            # 表头对齐方式跟数据一致，且只让名称列吃剩余宽度，其余列固定，
            # 否则窗口一变宽，时间列就被挤出可视区（之前只显示到「2026-04-05 1」）
            tv.heading(key, text=title, anchor=anchor)
            tv.column(key, width=width, minwidth=width, anchor=anchor,
                      stretch=(key == "name"))
        sb = ttk.Scrollbar(box, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tv.bind("<Double-1>", self._fm_open)
        tv.bind("<Return>", lambda e: self._fm_open(None))
        tv.bind("<Delete>", lambda e: self._fm_delete())
        self.fm_tree = tv
        self.fm_entries = {}

        legend = tk.Label(
            p, text="权限/属主/时间都取自设备端 ls 原始输出；目录没有大小（Android 的 ls 不给），"
                    "FAT 存储卷（/sdcard）权限与时间统一由挂载决定，整列相同属正常",
            bg=WHITE, fg=MUTED, font=FONT_S, anchor="w", justify="left",
            wraplength=640)
        legend.pack(fill="x", padx=24, pady=(2, 0))

        self.fm_status = tk.Label(p, text="", bg=WHITE, fg=MUTED, font=FONT_S,
                                  anchor="w")
        self.fm_status.pack(fill="x", padx=24, pady=(0, 8))
        self._fm_list()
        return p

    def _bg(self, name, params, done):
        """工具箱里跑一条 API，回调在主线程执行：done(结果, 错误文本)"""
        def job():
            try:
                r = self.app._api(name, params)
            except Exception as e:
                self._safe_call(lambda msg=str(e): done(None, msg))
                return
            self._safe_call(lambda: done(r, None))
        threading.Thread(target=job, daemon=True).start()

    def _fm_list(self, path=None):
        path = (path if path is not None else self.fm_path.get()).strip() or "/sdcard"
        self.fm_path.set(path)
        try:
            self.fm_status.configure(text="读取中…")
        except tk.TclError:
            return

        def done(r, err):
            if err:
                self.fm_status.configure(text="读取失败：" + err)
                return
            self.fm_entries = {x["name"]: x for x in r["entries"]}
            tv = self.fm_tree
            tv.delete(*tv.get_children())
            for x in r["entries"]:
                # 目录与软链没有字节数（Android 的 ls 不打印），显示 — 而不是 0
                size = stb_api.human(x["size"]) if x["size"] else "—"
                if x["type"] == "link":
                    name = "%s → %s" % (x["name"], x["target"] or "?")
                elif x["is_dir"]:
                    name = x["name"] + "/"
                else:
                    name = x["name"]
                # 补上类型首字符（d/l/-），和 ls -l 一致，一眼能看出是解析出来的真权限
                head = {"dir": "d", "link": "l"}.get(x["type"], "-")
                owner = x["owner"] or ""
                if x["group"]:
                    owner = "%s:%s" % (owner, x["group"])
                tv.insert("", "end", iid=x["name"],
                          values=(name, size, head + x["perm"], owner, x["time"]))
            self.fm_status.configure(text="共 %d 项 ｜ %s" % (r["count"], r["path"]))
        self._bg("ls", {"path": path}, done)

    def _fm_selected(self):
        sel = self.fm_tree.selection()
        if not sel:
            self.fm_status.configure(text="先在列表里选一项")
            return None
        return self.fm_entries.get(sel[0])

    def _fm_up(self):
        cur = self.fm_path.get().strip().rstrip("/")
        if not cur or cur == "":
            return
        parent = os.path.dirname(cur) or "/"
        self._fm_list(parent)

    def _fm_open(self, _event):
        item = self._fm_selected()
        if not item:
            return
        cur = self.fm_path.get().strip().rstrip("/")
        full = cur + "/" + item["name"]
        if item["is_dir"]:
            self._fm_list(full)
        else:
            self._fm_edit()

    def _fm_new(self, kind):
        title = "新建文件夹" if kind == "dir" else "新建文件名"
        name = simpledialog.askstring(title, "名称：", parent=self.win)
        if not name:
            return
        name = name.strip()
        if not name:
            return
        cur = self.fm_path.get().strip().rstrip("/")
        full = cur + "/" + name

        def done(r, err):
            if err:
                self.fm_status.configure(text="失败：" + err)
                return
            self._fm_list()
            if kind == "file":
                self._fm_editor(full, "", is_new=True)
        if kind == "dir":
            self._bg("mkdir", {"path": full}, done)
        else:
            self._bg("fwrite", {"path": full, "content": ""}, done)

    def _fm_edit(self):
        item = self._fm_selected()
        if not item:
            return
        if item["is_dir"]:
            self.fm_status.configure(text="目录不能编辑，双击可进入")
            return
        cur = self.fm_path.get().strip().rstrip("/")
        full = cur + "/" + item["name"]
        self.fm_status.configure(text="读取 %s …" % item["name"])

        def done(r, err):
            if err:
                self.fm_status.configure(text="打开失败：" + err)
                return
            self.fm_status.configure(text="已打开 %s（%s）"
                                     % (item["name"], stb_api.human(r["bytes"])))
            self._fm_editor(full, r["content"])
        self._bg("fread", {"path": full}, done)

    def _fm_editor(self, path, content, is_new=False):
        win = tk.Toplevel(self.win)
        win.title("编辑 - %s" % os.path.basename(path))
        win.configure(bg=BG)
        _place_center(win, self.win, 760, 560)
        win.transient(self.win)

        tk.Label(win, text=path, bg=BG, fg=SUB, font=FONT_S,
                 anchor="w").pack(fill="x", padx=14, pady=(10, 4))
        box = tk.Frame(win, bg=WHITE, highlightthickness=1, highlightbackground=GRP)
        box.pack(fill="both", expand=True, padx=12)
        txt = tk.Text(box, wrap="none", font=MONO, bg="#1E1F22", fg="#D6D9DE",
                      insertbackground="#D6D9DE", bd=0, padx=10, pady=8,
                      highlightthickness=0, undo=True)
        tsb = ttk.Scrollbar(box, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=tsb.set)
        txt.pack(side="left", fill="both", expand=True)
        tsb.pack(side="right", fill="y")
        txt.insert("1.0", content)
        txt.focus_set()

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=12, pady=10)
        hint = tk.Label(bar, text="UTF-8 文本；系统目录需先点「系统可写」",
                        bg=BG, fg=MUTED, font=FONT_S)
        hint.pack(side="left")

        def do_save():
            data = txt.get("1.0", "end-1c")
            hint.configure(text="保存中…")

            def done(r, err):
                if err:
                    hint.configure(text="保存失败：" + err)
                    return
                win.destroy()
                self._fm_list()
                self.fm_status.configure(text="已保存 %s（%s）"
                                         % (os.path.basename(path),
                                            stb_api.human(r["bytes"])))
            self._bg("fwrite", {"path": path, "content": data}, done)

        RoundedButton(bar, "取消", kind="outline", height=34, width=80,
                      surface=BG, command=win.destroy).pack(side="right")
        RoundedButton(bar, "保存", kind="primary", height=34, width=96,
                      surface=BG, command=do_save).pack(side="right", padx=8)
        if is_new:
            hint.configure(text="新文件，写完点保存")

    def _fm_delete(self):
        item = self._fm_selected()
        if not item:
            return
        cur = self.fm_path.get().strip().rstrip("/")
        full = cur + "/" + item["name"]
        what = "目录（连同里面所有文件）" if item["is_dir"] else "文件"
        if not messagebox.askyesno("确认删除",
                                   "要删除这个%s吗？\n\n%s\n\n删除后无法恢复。"
                                   % (what, full), parent=self.win):
            return

        def done(r, err):
            if err:
                self.fm_status.configure(text="删除失败：" + err)
                return
            self._fm_list()
            self.fm_status.configure(text="已删除 %s" % full)
        self._bg("fdel", {"path": full, "recursive": True}, done)

    # ---------------------------------------------------------- 8 开机动画
    def _page_bootanim(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "换开机动画",
                   "开机动画在 /system/media/bootanimation.zip（部分机型在 /oem/media）。"
                   "替换到 /data/local/bootanimation.zip 更稳：不动系统分区，删掉即可恢复原动画。")
        r = self._row(p)
        RoundedButton(r, "查看现有", kind="outline", height=34, width=100,
                      surface=WHITE,
                      command=lambda: self.exec_api("bootanim", "bootanim",
                                                    {"action": "info"},
                                                    self._fmt_anim_info)).pack(side="left")
        RoundedButton(r, "备份到本地", kind="outline", height=34, width=112,
                      surface=WHITE,
                      command=lambda: self.exec_api(
                          "bootanim", "bootanim",
                          {"action": "backup", "out": self.app.out_dir.get()},
                          self._fmt_anim_backup)).pack(side="left", padx=8)
        RoundedButton(r, "选择 zip 替换", kind="primary", height=34, width=120,
                      surface=WHITE, command=self._install_anim).pack(side="left")
        self._out(p, "bootanim", height=10)
        return p

    @staticmethod
    def _fmt_anim_info(r):
        found = r.get("found") or []
        lines = ["找到 %d 处开机动画：" % len(found)]
        for it in found:
            line = it["ls"].strip()
            lines.append("  " + line)
            if "->" in line:
                lines.append("     └ 是软链，实际文件在 %s"
                             % line.split("->")[-1].strip())
        if not found:
            lines.append("  （没找到，可能固件用了别的路径或自定义动画）")
        lines += ["", r.get("note", "")]
        return "\n".join(lines)

    @staticmethod
    def _fmt_anim_backup(r):
        saved = r.get("saved") or []
        if not saved:
            return "没有备份到任何文件。\n" + (r.get("note") or "")
        lines = ["已备份 %d 个：" % len(saved)]
        for it in saved:
            lines.append("  %s\n    → %s（%s）" % (
                it["from"], it["to"], stb_api.human(it["bytes"])))
        return "\n".join(lines)

    def _install_anim(self):
        src = filedialog.askopenfilename(
            parent=self.win, title="选择 bootanimation.zip",
            filetypes=[("开机动画", "*.zip"), ("所有文件", "*.*")])
        if not src:
            return
        target = "/data/local/bootanimation.zip"
        if not messagebox.askyesno(
                "替换开机动画",
                "将把\n%s\n推送到\n%s\n\n推送后重启才生效，继续吗？" % (src, target),
                parent=self.win):
            return
        self.exec_api("bootanim", "bootanim",
                      {"action": "install", "image": src, "target": target},
                      lambda r: "已替换：%s（%s）\n%s"
                      % (r.get("target"), stb_api.human(r.get("bytes")),
                         r.get("note", "")))

    # ---------------------------------------------------------- 6 分辨率
    def _page_wm(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "改分辨率 / DPI",
                   "用系统自带的 wm 命令改显示尺寸与密度，立即生效且重启后仍在；"
                   "改错了点「还原」即可回到出厂值。")
        r = self._row(p)
        RoundedButton(r, "读取当前", kind="outline", height=34, width=100,
                      surface=WHITE,
                      command=lambda: self.exec_api("wm", "wm", {"action": "get"},
                                                    self._fmt_wm)).pack(side="left")
        RoundedButton(r, "还原出厂", kind="refresh", height=34, width=100,
                      surface=WHITE,
                      command=lambda: self.exec_api("wm", "wm", {"action": "reset"},
                                                    self._fmt_wm)).pack(side="left", padx=8)

        r2 = self._row(p)
        tk.Label(r2, text="分辨率", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.wm_size = ttk.Combobox(
            r2, width=13, values=("1280x720", "1920x1080", "2560x1440", "3840x2160"))
        self.wm_size.set("1920x1080")
        self.wm_size.pack(side="left", padx=8, ipady=1)
        RoundedButton(r2, "应用分辨率", kind="primary", height=34, width=112,
                      surface=WHITE,
                      command=lambda: self.exec_api(
                          "wm", "wm", {"action": "size", "value": self.wm_size.get()},
                          self._fmt_wm)).pack(side="left")

        r3 = self._row(p)
        tk.Label(r3, text="DPI", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.wm_dpi = ttk.Combobox(
            r3, width=8, values=("120", "160", "213", "240", "320", "480"))
        self.wm_dpi.set("240")
        self.wm_dpi.pack(side="left", padx=8, ipady=1)
        RoundedButton(r3, "应用 DPI", kind="primary", height=34, width=112,
                      surface=WHITE,
                      command=lambda: self.exec_api(
                          "wm", "wm", {"action": "density", "value": self.wm_dpi.get()},
                          self._fmt_wm)).pack(side="left")
        self._out(p, "wm", height=8)
        return p

    @staticmethod
    def _fmt_wm(r):
        lines = []
        if r.get("cmd"):
            lines += ["$ " + r["cmd"], (r.get("out") or "").strip(), ""]
        lines += ["当前尺寸：%s" % (r.get("size") or "-"),
                  "当前密度：%s" % (r.get("density") or "-")]
        if r.get("note"):
            lines += ["", r["note"]]
        return "\n".join(lines)

    # ---------------------------------------------------------- 7 日志
    def _page_logs(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "抓全量日志",
                   "一次收齐 logcat、dmesg、系统属性、分区表、挂载表、应用清单，"
                   "打成 zip 方便发群排查。")
        r = self._row(p)
        tk.Label(r, text="保存到", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        v = tk.StringVar(value=self.app.out_dir.get())
        ttk.Entry(r, textvariable=v, width=46).pack(side="left", padx=8, ipady=1)
        RoundedButton(r, "浏览", kind="outline", height=34, width=76, surface=WHITE,
                      command=lambda: self._pick_dir(v)).pack(side="left")
        self.zip_var = tk.BooleanVar(value=True)
        CheckBox(r, "打包 zip", self.zip_var).pack(side="left", padx=(12, 0))
        RoundedButton(r, "开始采集", kind="primary", height=34, width=104,
                      surface=WHITE,
                      command=lambda: self.exec_api(
                          "logs", "logs", {"out": v.get(), "zip": self.zip_var.get()},
                          self._fmt_logs)).pack(side="left", padx=(10, 0))
        self._out(p, "logs", height=10)
        return p

    @staticmethod
    def _fmt_logs(r):
        lines = ["已保存到：%s" % r.get("dir"), ""]
        for it in r.get("files", []):
            lines.append("  %-14s %s" % (it["file"], stb_api.human(it["bytes"])))
        if r.get("zip"):
            lines += ["", "压缩包：%s" % r["zip"]]
        return "\n".join(lines)

    # ---------------------------------------------------------- 8 截屏
    def _page_screencap(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "截屏",
                   "把盒子当前画面存成本地 PNG，保存目录跟备份目录一致。")
        r = self._row(p)
        RoundedButton(r, "立即截屏", kind="primary", height=34, width=110,
                      surface=WHITE,
                      command=lambda: self.exec_api(
                          "screencap", "screencap",
                          {"out": self.app.out_dir.get()},
                          self._fmt_shot)).pack(side="left")
        self._out(p, "screencap", height=8)
        return p

    @staticmethod
    def _fmt_shot(r):
        return "已保存：%s\n大小：%s" % (r.get("file"), stb_api.human(r.get("bytes")))

    # ---------------------------------------------------------- 9 清 Data
    def _page_wipe_data(self):
        p = tk.Frame(self.body, bg=WHITE)
        self._head(p, "清 Data 分区",
                   "等于恢复出厂设置：删除 /data 与 /cache 下的全部应用数据与设置，"
                   "盒子回到刚刷完机的状态。此操作不可恢复。")
        warn = tk.Label(
            p, bg="#FDF0EF", fg=RED, font=FONT_B, justify="left", wraplength=620,
            padx=14, pady=10,
            text="⚠  清空后盒子里的应用数据、登录状态与个人设置会全部丢失，"
                 "且无法找回；运营商 IPTV 账号可能需要重新登录。"
                 "请先确认重要分区已经备份完成。")
        warn.pack(fill="x", padx=22, pady=(0, 14))

        r = self._row(p)
        tk.Label(r, text="输入 WIPE 确认", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        v = tk.StringVar()
        ttk.Entry(r, textvariable=v, width=12).pack(side="left", padx=8, ipady=1)
        self.wipe_reboot = tk.BooleanVar(value=True)
        CheckBox(r, "清理后重启", self.wipe_reboot).pack(side="left", padx=(10, 0))
        RoundedButton(r, "清空 Data", kind="pink", height=34, width=112,
                      surface=WHITE,
                      command=lambda: self._do_wipe(v.get())).pack(side="left", padx=(14, 0))
        self._out(p, "wipe-data", height=8)
        return p

    def _do_wipe(self, token):
        if token.strip() != "WIPE":
            messagebox.showwarning("未确认", "请在输入框里输入 WIPE（大写）再执行",
                                   parent=self.win)
            return
        if not messagebox.askyesno(
                "最后确认",
                "即将清空设备 /data 与 /cache，全部应用数据将被删除且不可恢复。\n\n"
                "确定继续吗？", parent=self.win):
            return
        self.exec_api("wipe-data", "wipe-data",
                      {"confirm": "WIPE", "reboot": self.wipe_reboot.get()},
                      self._fmt_wipe)

    @staticmethod
    def _fmt_wipe(r):
        lines = ["已执行："]
        for st in r.get("steps", []):
            lines.append("$ %s%s" % (st["cmd"], ("  → " + st["out"]) if st.get("out") else ""))
        if r.get("note"):
            lines += ["", r["note"]]
        return "\n".join(lines)


# ============================================================ 终端窗口
class _PtyText(object):
    """把 `adb shell -t -t` 的字节流整理成能塞进 Text 的文本

    真终端是有 pty 的：设备端会打提示符、自己回显命令、ls 按列排版。
    但 pty 吐出来的东西不能直接进 Text：

    - 行尾是 `\\r\\r\\r\\n`（ECHO 与 ONLCR 叠了两层），直接塞会多出空行；
    - 裸 `\\r` 可能被拆到下一个数据块里，折换行时会折成两个；
    - ANSI 转义（颜色、光标移动）Text 认不了，留着就是一串乱码方块。
    """

    # CSI（颜色/光标）、OSC（改标题）、以及两字节的 ESC x
    _ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]"
                       r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"
                       r"|[@-Z\\-_])")

    def __init__(self):
        self.pend_cr = 0         # 块尾挂起的 \r 个数：不知道后面跟不跟 \n，先不能下结论
        self.carry = ""          # 上一块末尾没结束的转义序列

    def reset(self):
        self.pend_cr = 0
        self.carry = ""

    def feed(self, s):
        if self.carry:
            s = self.carry + s
            self.carry = ""
        if not s:
            return ""
        if self.pend_cr:
            # 挂着的 \r 要先看这一块开头还有没有连着 —— 按字节到达时
            # \r\r\r\n 会被拆成四次，只有等非 \r 的字符出现才能定它是几个换行
            lead = 0
            while lead < len(s) and s[lead] == "\r":
                lead += 1
            if lead:
                self.pend_cr += lead
                s = s[lead:]
                if not s:
                    return ""
            self.pend_cr = 0
            if s.startswith("\n"):
                s = s[1:]                        # \r…\n 是同一个换行，别出两个
            s = "\n" + s                         # 孤立的 \r 也当换行
        s = re.sub(r"\r+\n", "\n", s)            # 这一块里完整的 \r\r\r\n / \r\n
        cut = s.rstrip("\r")                     # 块尾的 \r 挂起来，等下一块
        if cut != s:
            self.pend_cr += len(s) - len(cut)
            s = cut
        s = s.replace("\r", "\n")                # 块中间的孤立 \r（进度条之类）
        s = self._ANSI.sub("", s)
        i = s.rfind("\x1b")                      # 转义被拆成两块：留着下次再拼
        if 0 <= i and len(s) - i <= 64:
            self.carry = s[i:]
            s = s[:i]
        return s


class TermWindow(object):
    """终端：ADB Shell（真 pty）+ 串口（字符模式，可按键打断 U-Boot）"""

    BAUD = ("9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600")

    def __init__(self, app):
        self.app = app
        self.mode = "adb"
        self.proc = None
        self.ser = None
        self.alive = False
        # 读线程不能直接碰 Tk（跨线程调 after 会被 Tcl 拒绝且异常被吞掉），
        # 统一投递到队列，由主线程的 _pump 取出来显示。
        self._q = queue.Queue()

        win = tk.Toplevel(app.root)
        self.win = win
        win.title("终端 - %s v%s" % (APP_TITLE, APP_VERSION))
        win.minsize(720, 480)
        _place_center(win, app.root, 880, 600)
        win.configure(bg=BG)
        win.transient(app.root)
        try:
            win.iconbitmap(_icon_path())
        except Exception:
            pass
        win.protocol("WM_DELETE_WINDOW", self.on_close)

        # ---------------- 顶栏：模式 + 连接状态 + 动作
        top = tk.Frame(win, bg=BG)
        top.pack(fill="x", padx=14, pady=(14, 8))
        self.tab_adb = RoundedButton(top, "ADB Shell", kind="tab_on", height=40,
                                     radius=8, font=FONT_TAB, surface=BG,
                                     icon="link", command=lambda: self.set_mode("adb"))
        self.tab_adb.pack(side="left")
        self.tab_ser = RoundedButton(top, "串口 TTL", kind="tab_off", height=40,
                                     radius=8, font=FONT_TAB, surface=BG,
                                     icon="plug", command=lambda: self.set_mode("serial"))
        self.tab_ser.pack(side="left", padx=(8, 0))
        self.lbl_state = tk.Label(top, text="● 未连接", bg=BG, fg=RED, font=FONT_L)
        self.lbl_state.pack(side="left", padx=(16, 0))

        RoundedButton(top, "保存日志", kind="outline", height=36, surface=BG,
                      command=self.save_log).pack(side="right")
        RoundedButton(top, "清屏", kind="outline", height=36, surface=BG,
                      command=self.clear).pack(side="right", padx=8)

        # ---------------- 参数区（两种模式各一套）
        self.par_adb = tk.Frame(win, bg=WHITE, highlightthickness=1,
                                highlightbackground=GRP)
        self.par_ser = tk.Frame(win, bg=WHITE, highlightthickness=1,
                                highlightbackground=GRP)

        a = tk.Frame(self.par_adb, bg=WHITE)
        a.pack(fill="x", padx=12, pady=10)
        tk.Label(a, text="目标", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.lbl_target = tk.Label(a, text=app.adb_serial or "（未连接设备）",
                                   bg=WHITE, fg=LINK_BLUE, font=FONT)
        self.lbl_target.pack(side="left", padx=(8, 16))
        self.btn_adb_open = RoundedButton(a, "连接", kind="primary", height=34,
                                          width=88, surface=WHITE,
                                          command=self.connect)
        self.btn_adb_open.pack(side="left")
        self.btn_adb_close = RoundedButton(a, "断开", kind="outline", height=34,
                                          width=88, surface=WHITE,
                                          command=self.disconnect)
        self.btn_adb_close.pack(side="left", padx=8)

        s = tk.Frame(self.par_ser, bg=WHITE)
        s.pack(fill="x", padx=12, pady=10)
        tk.Label(s, text="串口", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.cb_port = ttk.Combobox(s, width=30, state="readonly", font=FONT_S)
        self.cb_port.pack(side="left", padx=8, ipady=1)
        RoundedButton(s, "刷新", kind="outline", height=34, width=72, surface=WHITE,
                      command=self.refresh_ports).pack(side="left")
        tk.Label(s, text="波特率", bg=WHITE, fg=TEXT, font=FONT).pack(side="left",
                                                                     padx=(14, 0))
        self.cb_baud = ttk.Combobox(s, width=8, state="readonly", font=FONT_S,
                                    values=self.BAUD)
        self.cb_baud.set("115200")
        self.cb_baud.pack(side="left", padx=8, ipady=1)
        self.btn_ser_open = RoundedButton(s, "打开", kind="primary", height=34,
                                          width=88, surface=WHITE,
                                          command=self.connect)
        self.btn_ser_open.pack(side="left", padx=(8, 0))
        self.btn_ser_close = RoundedButton(s, "关闭", kind="outline", height=34,
                                           width=88, surface=WHITE,
                                           command=self.disconnect)
        self.btn_ser_close.pack(side="left", padx=8)

        # ---------------- 输出区（同时就是输入区：像真终端一样在末尾直接打字）
        box = tk.Frame(win, bg="#1E1F22")
        box.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.out = tk.Text(box, wrap="char", font=("Consolas", 10), bg="#1E1F22",
                           fg="#D6D9DE", insertbackground="#D6D9DE", bd=0,
                           padx=10, pady=8, highlightthickness=0, takefocus=1)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.out.yview)
        self.out.configure(yscrollcommand=sb.set)
        self.out.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        # input_start 之后才是可编辑的输入区：回显和提示符一律插在它前面，
        # 所以上面已经刷出来的输出改不动，光标也进不去。
        self.out.mark_set("input_start", "end-1c")
        self.out.mark_gravity("input_start", "left")
        self._pty = False         # 这条 adb shell 是否拿到 pty（真终端）——设备自己回显
        self._ptyf = _PtyText()   # pty 字节流的整理器（\r\r\n 与 ANSI）
        self._pend = None         # 刚发出去、还没等到回显的那一行（只用于兜底提示）
        self._pend_n = 0
        self._pend_warned = False
        self._hist = []           # 命令历史（只在本次窗口内，上行/下行翻）
        self._hist_idx = None     # None = 正在编辑新行
        self._hist_draft = ""     # 翻历史前没发出去的那半行，翻回来要还原
        self._tab_seq = 0         # Tab 补全的异步往返序号，用来丢弃过期结果
        self._ls_cache = {}       # 目录名 -> 条目（带 / 的是目录），Tab 不重复问设备
        # 串口侧计数：发出多少按键、设备回过没有。用来判断「打不进去」到底卡在哪一头
        self._ser_sent = 0
        self._ser_got = False
        self._ser_warned = False
        self.out.bind("<KeyPress>", self.on_key)
        # 焦点不在输出区时也要能打字：点过「打开 / 刷新 / 清屏」后焦点在按钮上，
        # 原来的绑定只挂在 Text 上，按键就全丢了，用户看到的就是「无法输入」。
        win.bind("<KeyPress>", self.on_win_key)
        self.out.bind("<<Paste>>", self.on_paste)
        self.out.bind("<<Cut>>", lambda e: "break")
        self.out.bind("<Button-3>", self._popup_menu)     # 右键：复制/粘贴/全选/清屏

        win.bind("<Escape>", lambda e: self.on_close())
        self.refresh_ports()
        self.set_mode("adb")
        self.connect()
        self.win.after(80, self._pump)

    # ---------------------------------------------------------- 生命周期
    def on_close(self):
        self.disconnect()
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def _safe_call(self, fn):
        """后台线程调用：塞进队列，交给主线程执行"""
        try:
            self._q.put(("call", fn))
        except Exception:
            pass

    def _pump(self):
        """主线程定时取队列：字节进输出区，函数直接执行"""
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "data":
                    text = payload.decode("utf-8", "replace")
                    if self._pty and self.mode == "adb":
                        text = self._ptyf.feed(text)      # pty 的 \r\r\n 与 ANSI 在这层清掉
                    else:
                        text = text.replace("\r\n", "\n")
                    if text:
                        self._feed(text)
                else:
                    payload()
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.win.after(80, self._pump)
        except tk.TclError:
            pass

    def _state(self, text, color):
        try:
            self.lbl_state.configure(text="● " + text, fg=color)
        except tk.TclError:
            pass

    # ---------------------------------------------------------- 模式切换
    def set_mode(self, mode):
        if mode == self.mode and (self.proc or self.ser):
            return
        if mode != self.mode:
            self.disconnect()
        self.mode = mode
        self.par_adb.pack_forget()
        self.par_ser.pack_forget()
        if mode == "adb":
            self.tab_adb.set_kind("tab_on")
            self.tab_ser.set_kind("tab_off")
            self.par_adb.pack(fill="x", padx=14, pady=(0, 8),
                              before=self.out.master)
        else:
            self.tab_adb.set_kind("tab_off")
            self.tab_ser.set_kind("tab_on")
            self.par_ser.pack(fill="x", padx=14, pady=(0, 8),
                              before=self.out.master)
            self.refresh_ports()
        self._state("未连接", RED)

    # ---------------------------------------------------------- 串口枚举
    def refresh_ports(self):
        items = []
        try:
            from serial.tools import list_ports
            for p in list_ports.comports():
                desc = (p.description or "").strip()
                items.append("%s  %s" % (p.device, desc) if desc else p.device)
        except Exception:
            items = []
        try:
            self.cb_port["values"] = items
            if items and not self.cb_port.get():
                self.cb_port.current(0)
            if not items:
                self.cb_port.set("")
        except tk.TclError:
            pass

    # ---------------------------------------------------------- 连接 / 断开
    def connect(self):
        self.disconnect()
        if self.mode == "adb":
            self._open_adb()
        else:
            self._open_serial()

    def disconnect(self):
        self.alive = False
        self._pty = False
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None

    def _open_adb(self):
        adb = stb_api.find_adb()
        if not adb:
            self._append("[没找到 adb，无法开终端]\n")
            self._state("未连接", RED)
            return
        cmd = [adb]
        if self.app.adb_serial:
            cmd += ["-s", self.app.adb_serial]
        cmd += ["shell", "-t", "-t"]      # 两个 -t 才强制分配 pty：单写一个，adb 说 stdin 不是终端就不给
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, bufsize=0, **stb_api.hidden_kw())
        except Exception as e:
            self._append("[启动 adb shell 失败：%s]\n" % e)
            self._state("连接失败", RED)
            return
        self.alive = True
        self._pty = True
        self._ptyf.reset()
        self._pend = None
        self._pend_n = 0
        self._pend_warned = False
        self._state("已连接（ADB）", GREEN)
        self._append("[adb shell 已连接：%s]\n"
                     "提示符和设备回显都由设备给，直接在黑底里打字、回车执行；"
                     "↑↓ 历史、Tab 补全路径、Ctrl+C 中断、Ctrl+L 清屏。\n"
                     % (self.app.adb_serial or "默认设备"))
        threading.Thread(target=self._read_adb, daemon=True).start()
        try:
            self.out.focus_set()
            self.out.mark_set("insert", "end-1c")
        except tk.TclError:
            pass

    def _open_serial(self):
        spec = self.cb_port.get().strip()
        port = spec.split("  ")[0].strip()
        if not port:
            self._append("[没有可用串口，请插上 USB-TTL 后点「刷新」]\n")
            self._state("未连接", RED)
            return
        try:
            import serial
        except ImportError:
            self._append("[缺少 pyserial，无法打开串口]\n")
            self._state("连接失败", RED)
            return
        try:
            self.ser = serial.Serial(port, int(self.cb_baud.get() or 115200),
                                     timeout=0.05)
        except Exception as e:
            self._append("[打开 %s 失败：%s]\n" % (port, e))
            self._state("连接失败", RED)
            return
        self.alive = True
        self._ser_sent = 0
        self._ser_got = False
        self._ser_warned = False
        self._state("已连接（%s）" % port, GREEN)
        self._append("[串口 %s @ %s 已打开]\n"
                     "直接在这个窗口里按键即可（不用先点输出区）；Ctrl+C 发中断。\n"
                     "串口是裸通道，本机不回显——你看到的字是盒子回显的。\n"
                     % (port, self.cb_baud.get()))
        threading.Thread(target=self._read_serial, daemon=True).start()
        self.win.after(2000, self._ser_check_echo)
        try:
            self.out.focus_set()
        except tk.TclError:
            pass

    def _ser_check_echo(self):
        """发出去了却一直没回显 —— 早点说清是哪一头的问题，别让人对着黑屏猜"""
        if self.mode != "serial" or self.ser is None or not self.alive:
            return
        if self._ser_got or self._ser_warned:
            return
        if self._ser_sent:
            self._ser_warned = True
            self._append("[已发出 %d 个按键，这个串口一直没有任何回显：\n"
                         " 串口是裸通道，本机不回显，正常时该看到盒子自己回显的字。\n"
                         " 检查三处：①线是否接到盒子调试口 TX/RX/GND ②波特率（海思常见 115200）\n"
                         " ③盒子控制台是否被固件关掉 —— 可以先按一下回车，看盒子有没有换行]\n"
                         % self._ser_sent)
            return
        try:
            self.win.after(2000, self._ser_check_echo)
        except tk.TclError:
            pass

    # ---------------------------------------------------------- 读线程
    def _read_adb(self):
        p = self.proc
        if p is None or p.stdout is None:
            return
        fd = p.stdout.fileno()
        while self.alive:
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            self._push(data)
        if self.app.adb_serial:
            self._push("\n[会话已结束]\n".encode("utf-8"))
        else:
            self._push(("\n[adb shell 已退出：本机若连着多台设备，未选定串号时会因歧义"
                        "直接退出。请先在主界面点「检测设备」选定一台。]\n").encode("utf-8"))
        if self.proc is p:
            self._safe_call(lambda: self._state("已断开", RED))

    def _read_serial(self):
        s = self.ser
        while self.alive and s is not None:
            try:
                data = s.read(4096)
            except Exception:
                break
            if data:
                self._ser_got = True
                self._push(data)

    def _push(self, data):
        try:
            self._q.put(("data", data))
        except Exception:
            pass

    # ---------------------------------------------------------- 输出
    def _append(self, text):
        """输出插在 input_start 之前：它前面是历史，后面是用户正在敲的字

        标记重力是 left，所以插完要自己把标记推到新插入内容的末尾，
        否则它会一直贴在原处，越插越靠前。
        """
        try:
            at_bottom = self.out.yview()[1] > 0.999
            pos = self.out.index("input_start")
            self.out.insert("input_start", text)
            self.out.mark_set("input_start", "%s + %d chars" % (pos, len(text)))
            if at_bottom:
                self.out.see("end")
        except tk.TclError:
            pass

    def _feed(self, text):
        """设备数据进输出区

        pty 模式下命令回显由设备自己给（连提示符一起），本地已经把那行清掉了，
        所以这里不再需要「识别并吞掉回显」——直接落字就是真终端的样子。
        设备一说话就说明回显是通的，把等回显的兜底计时器撤掉。
        """
        self._pend = None
        self._append(text)

    def clear(self):
        try:
            self.out.delete("1.0", "end")
            self.out.mark_set("input_start", "end-1c")
            self.out.mark_set("insert", "end-1c")
            self._pending_reset()
            self._ptyf.reset()
        except tk.TclError:
            pass

    def _pending_reset(self):
        self._pend = None
        self._pend_n += 1

    # ---------------------------------------------------------- ADB 发送
    def send(self, _event=None):
        if self.mode != "adb":
            return "break"
        try:
            line = self.out.get("input_start", "end-1c")
        except tk.TclError:
            return "break"
        if line.strip() and (not self._hist or self._hist[-1] != line):
            self._hist.append(line)
            del self._hist[:-200]            # 只留最近 200 条，免得越跑越吃内存
        self._hist_idx = None
        self._hist_draft = ""
        try:
            if self.proc is None or self.proc.poll() is not None:
                self._append("[会话不在了，自动重连]\n")
                self._open_adb()
                return "break"
            if self._pty:
                # pty 会自己把这一行回显出来（接在当前提示符后面），
                # 所以本地先清空输入区——不清的话同一行会显示两遍。
                self._set_input("")
            else:
                self.out.insert("end-1c", "\n")
                self.out.mark_set("input_start", "end-1c")
                self.out.mark_set("insert", "end-1c")
                self.out.see("end")
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            if self._pty:
                self._pend = line
                self._pend_n += 1
                n = self._pend_n           # 固定序号：之后再发命令时这次兜底就作废
                try:
                    self.win.after(1800, lambda: self._pend_late(n, line))
                except tk.TclError:
                    pass
        except Exception as e:
            self._append("[发送失败：%s]\n" % e)
        return "break"

    def _pend_late(self, n, line):
        """发出去了却一直没等到回显：这台设备的 shell 大概没给 pty。

        不能让那一行凭空消失（用户会以为没发出去），补一行本地显示并说明一次。
        """
        if n != self._pend_n or self._pend != line:
            return
        self._pending_reset()
        self._append(line + "\n")
        if not self._pend_warned:
            self._pend_warned = True
            self._append("[没等到设备回显：这台设备的 shell 可能不支持 pty，"
                         "命令已按本地显示。]\n")

    # ---------------------------------------------------------- 串口按键
    @staticmethod
    def _key_bytes(e):
        ks = e.keysym
        if ks == "Return":
            return b"\r"
        if ks == "BackSpace":
            return b"\x7f"
        if ks == "Tab":
            return b"\t"
        if ks == "Escape":
            return b"\x1b"
        if ks in ("Up", "Down", "Left", "Right", "Home", "End", "Prior", "Next",
                  "Insert", "Delete", "Shift_L", "Shift_R", "Control_L", "Control_R",
                  "Alt_L", "Alt_R", "Caps_Lock", "Num_Lock", "Win_L", "Win_R"):
            return b""
        ch = e.char
        if not ch:
            return b""
        if (e.state & 0x0004) and len(ch) == 1:      # Ctrl + 字母 → 控制字符
            code = ord(ch.upper())
            if 64 <= code <= 95:
                return bytes([code - 64])
        return ch.encode("utf-8", "replace")

    def on_paste(self, _event=None):
        """粘贴只落在输入区（光标处）；光标在历史区就贴到行尾"""
        if self.mode != "adb":
            return "break"
        try:
            text = self.win.clipboard_get()
        except tk.TclError:
            return "break"
        try:
            if self.out.compare("insert", "<", "input_start"):
                self.out.mark_set("insert", "end-1c")
            self.out.insert("insert", text.replace("\r\n", "\n"))
            self.out.see("end")
        except tk.TclError:
            pass
        return "break"

    def _popup_menu(self, e):
        """右键菜单：不想记快捷键的人也能复制粘贴"""
        try:
            m = tk.Menu(self.out, tearoff=0)
            m.add_command(label="复制", command=self.copy_sel)
            m.add_command(label="粘贴", command=self.on_paste)
            m.add_separator()
            m.add_command(label="全选", command=lambda: self.out.tag_add(
                "sel", "1.0", "end-1c"))
            m.add_command(label="清屏", command=self.clear)
            try:
                m.tk_popup(e.x_root, e.y_root)
            finally:
                m.grab_release()
        except tk.TclError:
            pass
        return "break"

    def copy_sel(self):
        """复制选中内容（Ctrl+C 有选中时走 Text 自己的实现，这里给菜单用）"""
        try:
            txt = self.out.get("sel.first", "sel.last")
        except tk.TclError:
            return
        try:
            self.out.clipboard_clear()
            self.out.clipboard_append(txt)
        except tk.TclError:
            pass

    @staticmethod
    def _is_input_widget(w):
        """是输入控件吗（串口下拉框、波特率、文本框）—— 这类控件里的按键不能抢"""
        if w is None:
            return False
        try:
            if isinstance(w, (tk.Entry, tk.Spinbox, ttk.Combobox, ttk.Entry)):
                return True
            return w.winfo_class() in ("Entry", "TEntry", "TCombobox", "Spinbox")
        except tk.TclError:
            return False

    def on_win_key(self, e):
        """窗口级兜底：焦点落在按钮 / 滚动条 / 画布上时，按键照样进终端

        只处理「本来就不归 Text 管」的事件：事件来自 self.out 时直接放行，
        否则同一个字符会被插两遍。焦点在串口下拉框 / 波特率框里时不抢，
        那是用户在选串口或改波特率。
        """
        if e.widget is self.out:
            return ""
        try:
            f = self.win.focus_get()
        except (KeyError, tk.TclError):
            f = None
        if self._is_input_widget(f):
            return ""
        try:
            self.out.focus_set()
        except tk.TclError:
            pass
        return self.on_key(e)

    def on_key(self, e):
        """终端按键

        串口模式：按键即时下发，等同真终端（回显由设备端给）。
        ADB 模式：在末尾直接编辑——只能改 input_start 之后的输入，前面的输出动不得；
                 回车发送、↑↓ 翻历史、Tab 补全路径、Ctrl+C 中断、Ctrl+L 清屏。
        """
        if self.mode == "serial" and self.ser is not None and self.alive:
            data = self._key_bytes(e)
            if data:
                try:
                    self.ser.write(data)
                    self._ser_sent += len(data)
                except Exception as ex:
                    # 以前这里被 pass 吞掉，用户只看到「打了没反应」
                    self._append("[串口写入失败：%s]\n" % ex)
            return "break"
        if self.mode != "adb":
            return "break"
        if e.state & 0x0004:                     # Ctrl 组合
            return self._on_ctrl(e)
        ks = e.keysym
        try:
            if ks == "Return":
                self.send()
                return "break"
            if ks == "Tab":
                return self.tab_complete()
            if ks == "Up":
                self._hist_move(-1)
                return "break"
            if ks == "Down":
                self._hist_move(1)
                return "break"
            if ks == "Home":
                self.out.mark_set("insert", "input_start")
                return "break"
            if ks == "End":
                self.out.mark_set("insert", "end-1c")
                return "break"
            if ks in ("Prior", "Next"):          # 翻页只滚视图，不动输入
                self.out.yview_scroll(-1 if ks == "Prior" else 1, "pages")
                return "break"
            # 光标不许落进历史区
            if self.out.compare("insert", "<", "input_start"):
                if ks in ("BackSpace", "Delete", "Left"):
                    return "break"
                self.out.mark_set("insert", "end-1c")
            if ks in ("BackSpace", "Delete"):
                if ks == "BackSpace" and self.out.compare("insert", "<=",
                                                         "input_start"):
                    return "break"
                return None                      # 交给 Text 删字符
            if ks == "Left":
                if self.out.compare("insert", "<=", "input_start"):
                    return "break"
                return None
            if ks == "Right":
                if self.out.compare("insert", "<", "end-1c"):
                    return None
                return "break"
            if e.char and e.char >= " ":
                self.out.insert("insert", e.char)
                self.out.see("end")
            return "break"
        except tk.TclError:
            return "break"

    def _on_ctrl(self, e):
        """Ctrl 组合：先处理终端语义，剩下的（Ctrl+V 粘贴等）交回 Text"""
        ks = (e.keysym or "").lower()
        try:
            if ks == "c":
                # 有选中文字按「复制」理解，没有就当终端中断——
                # ping / logcat 这类只能靠 ^C 停，否则只能关窗口
                if self.out.tag_ranges("sel"):
                    return ""
                return self._interrupt()
            if ks == "l":
                line = self.out.get("input_start", "end-1c")
                self.clear()
                self._set_input(line)            # bash 的 ^L 也保留当前输入
                return "break"
            if ks == "a":
                self.out.mark_set("insert", "input_start")
                return "break"
            if ks == "e":
                self.out.mark_set("insert", "end-1c")
                return "break"
            if ks == "u":
                self._set_input("")
                return "break"
            if ks == "w":
                return self._kill_word()
            if ks == "k":
                if self.out.compare("insert", ">=", "input_start"):
                    self.out.delete("insert", "end-1c")
                return "break"
        except tk.TclError:
            return "break"
        return ""

    def _interrupt(self):
        """把 ^C 送进设备端中断正在跑的命令（真终端就是这个行为）"""
        self._pending_reset()
        try:
            if self.proc is not None and self.proc.poll() is None:
                if self._pty:
                    # 真终端里已经敲的字会留在行上，^C 接在后面；
                    # pty 只回显 ^C 和新提示符，不会再把那半行吐回来
                    self._flush_input()
                else:
                    self._set_input("")
                self.proc.stdin.write(b"\x03")
                self.proc.stdin.flush()
            elif self.ser is not None and self.alive:
                self._set_input("")
                self.ser.write(b"\x03")
        except Exception:
            pass
        return "break"

    def _flush_input(self):
        """把输入区那半行落到输出区（不清就等于没敲过）"""
        try:
            txt = self.out.get("input_start", "end-1c")
        except tk.TclError:
            return
        if not txt:
            return
        self._set_input("")
        self._append(txt)

    def _set_input(self, text):
        """整行替换输入区（历史翻页、清行都走这里）"""
        try:
            self.out.delete("input_start", "end-1c")
            if text:
                self.out.insert("input_start", text)
            self.out.mark_set("insert", "end-1c")
            self.out.see("end")
        except tk.TclError:
            pass

    def _hist_move(self, step):
        """↑ / ↓ 翻历史；翻回最新处还原没发出去的那半行"""
        if not self._hist:
            return
        try:
            if self._hist_idx is None:
                if step > 0:
                    return
                self._hist_draft = self.out.get("input_start", "end-1c")
                self._hist_idx = len(self._hist) - 1
            else:
                n = self._hist_idx + step
                if n < 0:
                    self._hist_idx = 0
                elif n >= len(self._hist):
                    self._hist_idx = None
                    self._set_input(self._hist_draft)
                    return
                else:
                    self._hist_idx = n
            self._set_input(self._hist[self._hist_idx])
        except tk.TclError:
            pass

    def _kill_word(self):
        """Ctrl+W：删光标前一个词"""
        try:
            if self.out.compare("insert", "<=", "input_start"):
                return "break"
            pos = self.out.index("insert")
            head = self.out.get("input_start", pos)
            cut = len(head.rstrip())
            if cut == 0:                          # 光标前全是空格，就退到行首
                self.out.delete("input_start", pos)
                return "break"
            i = cut
            while i > 0 and not head[i - 1].isspace():
                i -= 1
            start = "%s + %dc" % (self.out.index("input_start"), i)
            self.out.delete(start, pos)
            self.out.mark_set("insert", start)
        except tk.TclError:
            pass
        return "break"

    # ---------------------------------------------------------- Tab 补全
    def tab_complete(self):
        """补全光标前那个词：有 / 就按路径补，没有就在当前目录里补。

        设备端 4.4 的 ls 不认 -1 / -p（实测 `ls: Unknown option '-1'`），
        目录标记只能靠 glob 循环；一次往返约 200ms，所以放后台线程 + 缓存，
        否则每按一次 Tab 界面就卡一下。
        """
        try:
            pos = self.out.index("insert")
            if self.out.compare(pos, "<=", "input_start"):
                return "break"
            head = self.out.get("input_start", pos)
        except tk.TclError:
            return "break"
        i = len(head)
        while i > 0 and not head[i - 1].isspace():
            i -= 1
        token = head[i:]
        if "/" in token:
            d, frag = token.rsplit("/", 1)
            base = d + "/"
            lsdir = d or "/"
        else:
            frag, base, lsdir = token, "", "."
        if not base and token.startswith("~"):
            return "break"                        # 不做 ~ 展开，避免补出意外结果
        word_start = "%s + %dc" % (self.out.index("input_start"), i)
        self._tab_seq += 1
        seq = self._tab_seq
        cached = self._ls_cache.get(lsdir)
        if cached is not None:
            self._apply_complete(word_start, base, token, frag, cached)
            return "break"

        def work():
            names = self._ls_names(lsdir, frag)
            if names is None:
                return
            self._safe_call(lambda: self._tab_apply(seq, head, word_start,
                                                    base, token, frag, names))

        threading.Thread(target=work, daemon=True).start()
        return "break"

    def _ls_names(self, lsdir, frag=""):
        """列目录，目录名带尾部 /。返回 None 表示查询失败（不缓存失败结果）"""
        q = "'" + lsdir.replace("'", "'\\''") + "'"
        pats = "%s/*" % q
        if frag.startswith("."):                 # 和 bash 一样，敲 . 才补隐藏文件
            pats += " %s/.[!.]*" % q
        script = ('for f in %s; do if [ -d "$f" ]; then echo "$f/"; '
                  'else echo "$f"; fi; done 2>/dev/null' % pats)
        try:
            r = stb_api.Adb(serial=self.app.adb_serial).run(["shell", script],
                                                           timeout=15)
        except Exception:
            return None
        names = []
        prefix = lsdir.rstrip("/") + "/"
        for ln in (r.get("stdout") or "").splitlines():
            ln = ln.strip()
            if not ln.startswith(prefix):
                continue
            name = ln[len(prefix):]
            if any(c in name for c in "*?["):
                continue                          # 没匹配上时 shell 会原样吐回 glob
            names.append(name)
        names = sorted(set(names))
        try:
            self._ls_cache[lsdir] = names
        except Exception:
            pass
        return names

    def _tab_apply(self, seq, head, word_start, base, token, frag, names):
        """异步取回结果：期间用户改过这一行就丢弃，免得把字打乱"""
        if seq != self._tab_seq:
            return
        try:
            if self.out.get("input_start", "end-1c") != head:
                return
        except tk.TclError:
            return
        self._apply_complete(word_start, base, token, frag, names)

    def _apply_complete(self, word_start, base, token, frag, names):
        try:
            cands = sorted(n for n in names if n.startswith(frag))
            if not cands:
                return
            if len(cands) == 1:
                fill = base + cands[0]
            else:
                common = os.path.commonprefix(cands)
                if len(common) <= len(frag):
                    self._append("  ".join(cands) + "\n")   # 补不动了，列出来让用户选
                    return
                fill = base + common
            self.out.delete(word_start, "%s + %dc" % (word_start, len(token)))
            self.out.insert(word_start, fill)
            self.out.mark_set("insert", "%s + %dc" % (word_start, len(fill)))
            self.out.see("end")
        except tk.TclError:
            pass

    # ---------------------------------------------------------- 日志
    def save_log(self):
        text = ""
        try:
            text = self.out.get("1.0", "end-1c")
        except tk.TclError:
            return
        path = filedialog.asksaveasfilename(
            parent=self.win, title="保存终端日志", defaultextension=".txt",
            initialfile="terminal_%s.txt" % time.strftime("%Y%m%d_%H%M%S"),
            filetypes=[("文本", "*.txt"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            self._append("\n[日志已保存：%s]\n" % path)
        except Exception as e:
            self._append("\n[保存失败：%s]\n" % e)


class App(object):
    def __init__(self, root):
        self.root = root
        self.root.title("%s v%s" % (APP_TITLE, APP_VERSION))
        self.root.geometry("1040x1000")
        self.root.minsize(1000, 700)
        self.root.configure(bg=BG)

        self.q = queue.Queue()
        self.busy = False
        self.t0 = 0.0
        self.stop_flag = threading.Event()
        self.partitions = []
        self.dev_info = {}
        self.common_names = set()
        self.mode = tk.StringVar(value="net")
        self.usb_vendor = "amlogic"
        self.adb_serial = ""      # 当前锁定的 adb 串号（网络模式下就是 ip:port）
        self._watch_busy = False  # 后台查设备是否还在，避免叠加探测
        self._watch_miss = 0      # 连续判定掉线的次数（两次才真清串号）
        self.last_ok_ts = 0.0     # 最近一次成功读到设备信息的时间，用来丢弃过期报错
        # 启动就把用的是哪个 adb 记一行：网友报「找不到 adb」时不用猜
        try:
            append_log("%s 启动 · adb=%s" % (time.strftime("%Y-%m-%d"),
                                             stb_api.find_adb()))
        except Exception as e:
            append_log("%s 启动 · adb 未找到：%s" % (time.strftime("%Y-%m-%d"), e))
        cfg = load_cfg()
        self.ip = tk.StringVar(value=cfg.get("ip") or "192.168.1.10")
        self.port = tk.StringVar(value=str(cfg.get("port") or "5555"))
        self.out_dir = tk.StringVar(value=resolve_out(cfg.get("out")))
        self.backup_mode = tk.StringVar(value=cfg.get("mode") or "stream")
        self.use_gzip = tk.BooleanVar(value=bool(cfg.get("gzip", True)))
        self.verify = tk.BooleanVar(value=bool(cfg.get("verify", True)))
        self.link_mode = tk.StringVar(value=LINK_MODE_TEXT.get(cfg.get("link_mode"),
                                                              cfg.get("link_mode") or "自动（推荐）"))
        self.status = tk.StringVar(value="就绪")
        self.part_title = tk.StringVar(value="分区列表")
        # 底部进度条状态
        self.prog = 0.0
        self.backing_up = False
        self.fail_n = 0
        self.sel_names = []
        self.sz = {}
        self.part_done = {}
        self.total_bytes = 0

        self._build()
        # 高度按内容需求，且不超过桌面可用高度；分区列表自动吃掉差额
        self.root.update_idletasks()
        need_h = max(self.root.winfo_reqheight() + 6, 1040)
        need_w = max(self.root.winfo_reqwidth() + 8, 1180)
        max_h = self._max_height()
        max_w = self.root.winfo_screenwidth() - 40
        w = int(min(need_w, max_w))
        h = int(min(need_h, max_h))
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, 24))
        self.root.minsize(min(1080, w), min(760, h))
        self._pump()
        self.root.after(400, self.autoconnect)
        self.root.after(9000, self._watch_device)

    # ------------------------------------------------------------------ 样式
    def _work_height(self):
        """桌面可用高度（扣掉任务栏），拿不到就用屏幕高度。"""
        try:
            import ctypes
            from ctypes import wintypes
            r = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0,
                                                          ctypes.byref(r), 0):
                h = r.bottom - r.top
                if h > 480:
                    return h
        except Exception:
            pass
        return self.root.winfo_screenheight()

    def _max_height(self):
        return max(620, self._work_height() - 80)

    def _style(self):
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure("TEntry", fieldbackground=WHITE, bordercolor="#D8DADE",
                     lightcolor="#D8DADE", darkcolor="#D8DADE", insertcolor=TEXT,
                     foreground=TEXT, padding=6, relief="flat")
        st.map("TEntry", bordercolor=[("focus", BLUE)],
               lightcolor=[("focus", BLUE)], darkcolor=[("focus", BLUE)])
        st.configure("Treeview", background=WHITE, fieldbackground=WHITE,
                     foreground=TEXT, rowheight=34, borderwidth=0, font=FONT_L)
        st.configure("Treeview.Heading", background="#F2F3F5", foreground="#3C3F44",
                     font=FONT_B, relief="flat", padding=8)
        st.map("Treeview.Heading", background=[("active", "#E9EBEE")])
        st.map("Treeview", background=[("selected", "#E6F0FD")],
               foreground=[("selected", TEXT)])
        st.configure("TCheckbutton", background=WHITE, font=FONT, foreground=TEXT)
        st.configure("TRadiobutton", background=WHITE, font=FONT, foreground=TEXT)
        st.configure("Vertical.TScrollbar", background="#D8DBE0", troughcolor=WHITE,
                     arrowcolor="#8A9099", borderwidth=0, relief="flat")
        st.configure("Horizontal.TProgressbar", background=BLUE, troughcolor="#E7E9ED",
                     borderwidth=0, thickness=5)

    def _group(self, title=None, title_var=None, pack_kw=None):
        """组框：标题压在 1px 边框线上（同原工具）。返回内容容器。"""
        holder = tk.Frame(self.root, bg=BG)
        kw = {"fill": "x", "padx": 18, "pady": (0, 12)}
        kw.update(pack_kw or {})
        holder.pack(**kw)
        body = tk.Frame(holder, bg=WHITE, highlightthickness=1,
                        highlightbackground=GRP, highlightcolor=GRP)
        body.pack(fill="both", expand=True, pady=(8, 0))
        if title_var is not None:
            lbl = tk.Label(holder, textvariable=title_var)
        elif title:
            lbl = tk.Label(holder, text=title)
        else:
            lbl = None
        if lbl is not None:
            lbl.configure(bg=BG, fg="#33363B", font=FONT_B, padx=4)
            lbl.place(x=10, y=0)
        return body

    def _build(self):
        self._style()

        # ---------------- 底部状态条（先占位，保证不被挤出窗口）
        st = tk.Frame(self.root, bg="#F0F1F3", height=36,
                      highlightthickness=1, highlightbackground="#E2E3E6")
        st.pack(side="bottom", fill="x")
        st.pack_propagate(False)
        self.status_cv = tk.Canvas(st, bg="#F0F1F3", highlightthickness=0, bd=0)
        self.status_cv.pack(fill="both", expand=True)
        self.status_cv.bind("<Configure>", lambda e: self._draw_status())
        self.status.trace_add("write", lambda *_: self._draw_status())

        # ---------------- 顶部：模式切换 + 连接状态
        top = tk.Frame(self.root, bg=BG)
        top.pack(fill="x", padx=18, pady=(16, 10))
        self.tab_net = RoundedButton(top, "ADB 模式（网络 / USB 调试）", kind="tab_on",
                                     height=46, radius=8, font=FONT_TAB, surface=BG,
                                     icon="tv", padx=16,
                                     command=lambda: self._set_mode("net"))
        self.tab_net.pack(side="left")
        self.tab_direct = RoundedButton(top, "USB 直连", kind="tab_off",
                                        height=46, radius=8, font=FONT_TAB, surface=BG,
                                        icon="plug", padx=16,
                                        command=lambda: self._set_mode("direct"))
        self.tab_direct.pack(side="left", padx=(8, 0))
        self.lbl_conn = tk.Label(top, text="● 未连接", bg=BG, fg=RED, font=FONT_L)
        self.lbl_conn.pack(side="left", padx=(18, 0))

        # ---------------- 连接
        conn = self._group("连接")
        r1 = tk.Frame(conn, bg=WHITE)
        r1.pack(fill="x", padx=14, pady=(12, 8))
        tk.Label(r1, text="IP", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.e_ip = ttk.Entry(r1, textvariable=self.ip, width=14)
        self.e_ip.pack(side="left", padx=(8, 18), ipady=1)
        tk.Label(r1, text="端口", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        self.e_port = ttk.Entry(r1, textvariable=self.port, width=6)
        self.e_port.pack(side="left", padx=(8, 18), ipady=1)
        self.btn_scan_lan = RoundedButton(r1, "扫描局域网", kind="outline", height=36,
                                          surface=WHITE, command=self.on_scan_lan)
        self.btn_scan_lan.pack(side="left")
        self.btn_feedback = RoundedButton(r1, "反馈群 %s" % FEEDBACK_QQ,
                                          kind="link", height=36, surface=WHITE,
                                          icon="chat", command=self.on_feedback)
        self.btn_feedback.pack(side="right")
        self.btn_agent = RoundedButton(top, "智能体接入", kind="link", height=36,
                                       surface=BG, icon="robot", command=self.on_agent)
        self.btn_agent.pack(side="right", padx=(0, 10))
        self.btn_tools = RoundedButton(top, "工具箱", kind="link", height=36,
                                       surface=BG, icon="toolbox", command=self.on_tools)
        self.btn_tools.pack(side="right", padx=(0, 10))
        self.btn_term = RoundedButton(top, "终端", kind="link", height=36,
                                      surface=BG, icon="keyboard", command=self.on_terminal)
        self.btn_term.pack(side="right", padx=(0, 10))

        r2 = tk.Frame(conn, bg=WHITE)
        r2.pack(fill="x", padx=14, pady=(0, 14))
        self.btn_detect = RoundedButton(r2, "检测设备", kind="primary", height=36,
                                        width=112, surface=WHITE, command=self.on_detect)
        self.btn_detect.pack(side="left")
        self.btn_root = RoundedButton(r2, "获取 root", kind="outline", height=36,
                                      width=112, surface=WHITE, command=self.on_root)
        self.btn_root.pack(side="left", padx=8)
        tk.Label(r2, text="链路", bg=WHITE, fg=TEXT, font=FONT).pack(side="left", padx=(10, 0))
        self.cb_link = ttk.Combobox(r2, textvariable=self.link_mode, state="readonly",
                                    width=12, font=FONT_S,
                                    values=LINK_MODES)
        self.cb_link.pack(side="left", padx=(8, 0), ipady=1)
        self.cb_link.bind("<<ComboboxSelected>>", lambda e: self._log_links())
        self.lbl_links = tk.Label(r2, text="", bg=WHITE, fg="#9AA0A6", font=FONT_S)
        self.lbl_links.pack(side="left", padx=(10, 0))

        # ---------------- 设备信息（标签灰 + 数值蓝）
        info = self._group("设备信息")
        self.info_row = tk.Frame(info, bg=WHITE)
        self.info_row.pack(fill="x", padx=14, pady=12)
        self._render_info(None)

        # ---------------- 保存路径（紧跟设备信息）
        sv = self._group("保存路径")
        s1 = tk.Frame(sv, bg=WHITE)
        s1.pack(fill="x", padx=14, pady=(12, 8))
        ttk.Entry(s1, textvariable=self.out_dir).pack(side="left", fill="x",
                                                     expand=True, ipady=1)
        self.btn_browse = RoundedButton(s1, "浏览", kind="outline", height=36, width=88,
                                        surface=WHITE, command=self.on_browse)
        self.btn_browse.pack(side="left", padx=(10, 0))

        s2 = tk.Frame(sv, bg=WHITE)
        s2.pack(fill="x", padx=14, pady=(0, 14))
        tk.Label(s2, text="模式", bg=WHITE, fg=TEXT, font=FONT).pack(side="left")
        for t, v in (("快速流式", "stream"), ("稳定断点续传", "stable"),
                     ("多分区并行", "parallel")):
            ttk.Radiobutton(s2, text=t, value=v, variable=self.backup_mode).pack(
                side="left", padx=(10, 2))
        self.chk_verify = CheckBox(s2, "备份后校验 MD5", self.verify)
        self.chk_verify.pack(side="left", padx=(12, 0))
        self.btn_xml = RoundedButton(s2, "生成 partition.xml", kind="outline", height=36,
                                     surface=WHITE, command=self.on_partition_xml)
        self.btn_xml.pack(side="right")
        self.btn_opendir = RoundedButton(s2, "打开输出目录", kind="outline", height=36,
                                         surface=WHITE, command=self.on_open_dir)
        self.btn_opendir.pack(side="right", padx=8)

        # ---------------- 日志（自底部占位）
        logf = self._group("日志", pack_kw={"side": "bottom"})
        self.log = tk.Text(logf, height=3, wrap="word", font=MONO, bg="#1E1F22",
                           fg="#D6D9DE", insertbackground="#D6D9DE", bd=0,
                           padx=10, pady=8, highlightthickness=0)
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=lsb.set)
        self.log.pack(side="left", fill="both", expand=True, padx=1, pady=(12, 2))
        lsb.pack(side="right", fill="y", pady=(12, 2))

        # ---------------- 分区列表（吃掉剩余空间）
        part = self._group(title_var=self.part_title,
                           pack_kw={"expand": True, "fill": "both"})
        bar = tk.Frame(part, bg=WHITE)
        bar.pack(fill="x", padx=14, pady=(12, 8))
        self.btn_common = RoundedButton(bar, "常用", kind="green", height=36, width=74,
                                        surface=WHITE, command=self._check_common)
        self.btn_common.pack(side="left")
        self.btn_all = RoundedButton(bar, "全选", kind="outline", height=36, width=74,
                                     surface=WHITE, command=lambda: self._check_all(True))
        self.btn_all.pack(side="left", padx=8)
        self.btn_none = RoundedButton(bar, "全不选", kind="outline", height=36, width=80,
                                      surface=WHITE, command=lambda: self._check_all(False))
        self.btn_none.pack(side="left")
        self.chk_zip = CheckBox(bar, "压缩", self.use_gzip)
        self.chk_zip.pack(side="left", padx=(12, 0))
        self.btn_start = RoundedButton(bar, "开始备份", kind="start", height=36, width=112,
                                       surface=WHITE, command=self.on_start)
        self.btn_start.pack(side="left", padx=(14, 8))
        self.btn_stop = RoundedButton(bar, "停止", kind="pink", height=36, width=100,
                                      surface=WHITE, command=self.on_stop)
        self.btn_stop.pack(side="left")
        self.btn_reset = RoundedButton(bar, "刷新", kind="refresh", height=36, width=92,
                                       surface=WHITE, command=self.on_refresh)
        self.btn_reset.pack(side="left", padx=8)
        self.lbl_ready = tk.Label(bar, text="就绪", bg=WHITE, fg=BLUE, font=FONT_L)
        self.lbl_ready.pack(side="right")
        self.lbl_timer = tk.Label(bar, text="00:00", bg=WHITE, fg=ORANGE, font=FONT_LB)
        self.lbl_timer.pack(side="right", padx=(0, 16))

        wrap = tk.Frame(part, bg=WHITE)
        wrap.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.table = GridTable(wrap, TABLE_COLUMNS, on_toggle=self._on_row_toggle)
        self.table.pack(fill="both", expand=True)

        # ---------------- 状态：就绪
        self._on_mode()

    # ------------------------------------------------------------- helpers
    def _render_info(self, info):
        for w in self.info_row.winfo_children():
            w.destroy()
        items = [("型号", None), ("品牌", None), ("芯片", None),
                 ("Android", None), ("SDK", None), ("平台", None)]
        if info:
            # 有具体型号就只显示型号（Hi3798MV300），没有才退回厂商名
            chip_txt = info.get("soc") or info.get("chip")
            items = [("型号", info.get("model")), ("品牌", info.get("brand")),
                     ("芯片", chip_txt), ("Android", info.get("android")),
                     ("SDK", info.get("sdk")), ("平台", info.get("platform"))]
        for label, val in items:
            tk.Label(self.info_row, text="%s：" % label, bg=WHITE, fg=SUB,
                     font=FONT).pack(side="left")
            tk.Label(self.info_row, text=val or "", bg=WHITE,
                     fg=LINK_BLUE if val else MUTED, font=FONT_B).pack(
                side="left", padx=(0, 26))

    def write_log(self, text):
        line = "%s %s" % (time.strftime("%H:%M:%S"), text)
        self.log.insert("end", line + "\n")
        self.log.see("end")
        append_log("%s %s" % (time.strftime("%Y-%m-%d"), line))

    def _set_conn(self, text, color):
        self.lbl_conn.configure(text="● " + text, fg=color)

    def _watch_device(self):
        """每 8 秒看一眼锁定的设备还在不在：关机/拔线就清空界面，IP 端口不动

        判活用 adb devices 而不是 get-state：4.4 盒子的 adbd 被别的 adb 工具
        （各类电视助手）抢占时 get-state 会回 unknown，devices 仍写着 device，
        照 get-state 判会误判掉线、把串号清掉，后面所有页面都报「设备未连接」。
        另外要连续三轮看不到才算掉线，单次抖动不动作。
        """
        serial = self.adb_serial
        if serial and not self.busy and not self.backing_up and not self._watch_busy:
            self._watch_busy = True

            def job():
                alive = True
                m = None                          # 查询没做成时保持 None，日志里好辨认
                try:
                    # adb_device_map 返回 None 表示这次没查成（抢不到锁/命令失败/
                    # 返回码非 0），不能当成「设备不见了」，否则会把自己误判掉线
                    m = stb_api.adb_device_map()
                    if m is not None and m.get(serial, "") != "device":
                        time.sleep(1.5)           # 抖一下不算，隔 1.5s 再看一次
                        m = stb_api.adb_device_map()
                    alive = m.get(serial, "") == "device"   # m 为 None 时下面提前返回
                except Exception:
                    alive = True                  # 查询本身失败不算掉线
                finally:
                    self._watch_busy = False
                if m is None:
                    # 连查都查不成（adbd 被别的工具占着、adb 服务异常）：状态未知，
                    # 既不清串号也不判掉线，但要留痕，否则用户只看到「一切正常」。
                    # 实测这条路径的来源多为「别的电视助手抢了同一个 adb server」，
                    # 那时 adb devices 会以退出码 5 空手而归，绝不能被当成设备没了。
                    self._watch_unk = getattr(self, "_watch_unk", 0) + 1
                    if self._watch_unk in (3, 10, 30):
                        append_log("[巡检] adb devices 连续 %d 次没执行成功，"
                                   "设备状态未知（串号保留，未判掉线）。"
                                   "多半是别的 adb 工具抢了同一个 adb server，"
                                   "可到「ADB 服务」页点重启服务" % self._watch_unk)
                    return
                self._watch_unk = 0
                if alive:
                    self._watch_miss = 0
                else:
                    self._watch_miss = getattr(self, "_watch_miss", 0) + 1
                    append_log("[巡检] 第 %d 次没看到 %s，当轮 devices=%s"
                               % (self._watch_miss, serial, m))
                    # 连续 3 轮（约 24 秒）都看不到才判掉线：实测这台 4.4 盒子
                    # 偶尔会短暂从 devices 里消失一下又回来，两轮就清串号太激进
                    if self._watch_miss >= 3:
                        self._watch_miss = 0
                        self.q.put(("dropped", serial))
            threading.Thread(target=job, daemon=True).start()
        self.root.after(8000, self._watch_device)

    def _reset_device_ui(self, status="未连接"):
        """设备失联时整体复位：清设备信息、清分区表、连接标签转灰（和样品一致）"""
        self.dev_info = {}
        self.adb_serial = ""
        self._render_info(None)
        self.partitions = []
        self.common_names = set()
        try:
            self.table.set_rows([])
            self._update_count()
        except Exception:
            pass
        self._set_conn("未连接", RED)
        self.lbl_ready.configure(text="未连接", fg=MUTED)
        self.status.set(status)

    def _api(self, name, params=None):
        """带串号调用：有目标设备就只对它下手，避免串到电脑上别的 adb 设备"""
        return stb_api.api_call(name, params or {}, serial=self.adb_serial or None)

    @staticmethod
    def _pick_lan_device(devices):
        """从 adb devices 里挑一台已连上的网络设备（串号形如 192.168.1.10:5555）"""
        for dev in devices:
            if dev.get("state") != "device":
                continue
            m = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3}):(\d+)$", dev.get("serial") or "")
            if m:
                return dev
        return None

    def _log_links(self):
        """探测这台盒子现在能用哪几条链路（有线 / WiFi / USB），供叠加选择参考"""
        ip = self.ip.get().strip()
        port = self.port.get() or "5555"
        self.lbl_links.configure(text="正在探测链路")

        def job():
            try:
                adb = stb_api.Adb(serial="%s:%s" % (ip, port))
                names = {"eth": "有线", "wifi": "WiFi", "usb": "USB"}
                ok = []
                for l in stb_api.device_links(adb):
                    if stb_api.link_ready(adb.adb, l["serial"]):
                        ok.append("%s %s" % (names.get(l["kind"], l["kind"]),
                                             l["ip"] or l["serial"]))
                self.q.put(("links", "、".join(ok) if ok else "只有当前连接"))
            except Exception as e:
                self.q.put(("links", "探测失败：%s" % e))
        self.run_bg(job)

    def _pump(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.write_log(payload)
                elif kind == "status":
                    self.status.set(payload)
                elif kind == "info":
                    self.info_row.master.configure(bg=WHITE)
                    self.dev_info = payload if isinstance(payload, dict) else {}
                    self._render_info(self.dev_info)
                    if self.dev_info:
                        self.last_ok_ts = time.time()
                        self.lbl_ready.configure(text="就绪", fg=LINK_BLUE)
                elif kind == "conn":
                    self._set_conn(payload[0], payload[1])
                elif kind == "partitions":
                    self._fill_partitions(payload)
                elif kind == "prog":
                    self._on_prog(payload)
                elif kind == "links":
                    self.lbl_links.configure(text=payload or "")
                elif kind == "failn":
                    self.fail_n = int(payload or 0)
                elif kind == "warn":
                    messagebox.showwarning("提示", payload)
                elif kind == "done":
                    if self.busy:
                        self._set_busy(False)
                    was_backup = self.backing_up
                    if was_backup:
                        self.backing_up = False
                        if self.stop_flag.is_set():
                            self.status.set("已停止 - %d%%" % int(self.prog * 100))
                        elif self.fail_n:
                            self.prog = 1.0
                            self.status.set("100%% - 完成（%d 个失败）" % self.fail_n)
                        else:
                            self.prog = 1.0
                            self.status.set("100% - 全部完成")
                        self._draw_status()
                        self.lbl_ready.configure(
                            text="已完成" if not self.fail_n else "有失败",
                            fg=GREEN if not self.fail_n else RED)
                        if not self.stop_flag.is_set():
                            self._done_dialog(len(self.sel_names) - self.fail_n,
                                              self.fail_n,
                                              time.time() - self.t0,
                                              self.out_dir.get())
                    elif payload:
                        messagebox.showinfo("完成", payload)
                elif kind == "error":
                    if self.busy:
                        self._set_busy(False)
                    was_backup = self.backing_up
                    if was_backup:
                        self.backing_up = False
                        self.status.set("%d%% - 已中断" % int(self.prog * 100))
                        self._draw_status()
                        self.lbl_ready.configure(text="已中断", fg=RED)
                    else:
                        # 连接/读分区失败：不能留着上次的绿点和设备信息糊弄人
                        self._reset_device_ui("连接失败")
                        self._draw_status()
                    self.write_log(("备份中断：" if was_backup else "连接失败：") + payload)
                    messagebox.showerror("出错了", payload)
                elif kind == "dropped":
                    if payload and payload == self.adb_serial and not self.backing_up:
                        self.write_log("设备 %s 已断开" % payload)
                        self._reset_device_ui("设备已断开，IP 保留")
                        self._draw_status()
        except queue.Empty:
            pass
        except Exception:
            # 单条事件处理失败不能拖垮整个事件泵：否则 after 链断开，界面永久冻结
            pass
        finally:
            self.root.after(120, self._pump)

    def _draw_status(self):
        cv = getattr(self, "status_cv", None)
        if cv is None:
            return
        try:
            cv.delete("all")
            w = max(cv.winfo_width(), 1)
            h = max(cv.winfo_height(), 1)
            if self.prog > 0:
                cv.create_rectangle(0, 0, int(w * min(self.prog, 1.0)), h,
                                    fill="#90CAF9", outline="")
            cv.create_text(w // 2, h // 2, text=self.status.get(),
                           font=FONT, fill="#243042")
            if self.prog <= 0:
                cv.create_text(w - 14, h // 2,
                               text="v%s ｜ 问题反馈 Q 群：%s" % (APP_VERSION, FEEDBACK_QQ),
                               font=FONT_S, fill="#9AA0A6", anchor="e")
        except Exception:
            pass

    def _begin_progress(self, names, with_bytes=True):
        """按选中分区总字节数初始化进度，并挂上字节回调。"""
        self.sel_names = list(names)
        self.sz = {p.get("name"): int(p.get("size") or 0) for p in self.partitions}
        self.total_bytes = sum(self.sz.get(n, 0) for n in self.sel_names)
        self.part_done = {}
        self.prog = 0.0
        self.fail_n = 0
        self.backing_up = True
        if with_bytes:
            stb_api.set_bytes_hook(lambda n, d, t: self.q.put(("prog", (n, d, t))))
            self.status.set("0% - 准备备份")
        else:
            stb_api.set_bytes_hook(None)
            self.total_bytes = 0
            self.status.set("备份中")
        self.lbl_ready.configure(text="备份中", fg=ORANGE)
        self._draw_status()
        self.t0 = time.time()
        self.lbl_timer.configure(text="00:00")
        self._tick()

    def _reset_progress(self):
        stb_api.set_bytes_hook(None)
        self.backing_up = False
        self.prog = 0.0
        self.fail_n = 0
        self.part_done = {}
        self.total_bytes = 0

    def _end_progress(self):
        stb_api.set_bytes_hook(None)
        self.backing_up = False

    def _on_prog(self, payload):
        try:
            name, pos, size = payload
            self.part_done[name] = max(self.part_done.get(name, 0), pos)
            if self.total_bytes <= 0:
                self.status.set("备份中")
                return
            done = 0
            finished = 0
            for n in self.sel_names:
                total = self.sz.get(n, 0)
                got = self.part_done.get(n, 0)
                if total and got >= total:
                    done += total
                    finished += 1
                else:
                    done += got
            pct = min(99, int(done * 100 / self.total_bytes))
            self.prog = pct / 100.0
            self.status.set("%d%% - 正在备份 %s（%d/%d）"
                            % (pct, name, finished, len(self.sel_names)))
            self._draw_status()
        except Exception:
            pass

    def _dur_text(self, sec):
        sec = int(max(sec, 0))
        if sec < 60:
            return "%d秒" % sec
        m, s = divmod(sec, 60)
        if m < 60:
            return "%d分%d秒" % (m, s)
        h, m = divmod(m, 60)
        return "%d时%d分" % (h, m)

    def _done_dialog(self, ok_n, fail_n, secs, folder):
        """备份完成提示，样式对齐原工具：蓝圆图标 + 成功/用时 + 保存位置。"""
        dlg = tk.Toplevel(self.root)
        dlg.title("完成")
        dlg.configure(bg=WHITE)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        try:
            dlg.iconbitmap(_icon_path())
        except Exception:
            pass
        w, h = 620, 268
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 3
        dlg.geometry("%dx%d" % (w, h))
        # 位置等窗口映射后再落一次，避免被 WM 重置到左上角
        dlg.after(80, lambda: dlg.geometry("+%d+%d" % (max(x, 0), max(y, 0))))

        ic = tk.Canvas(dlg, width=48, height=48, bg=WHITE, highlightthickness=0)
        ic.place(x=26, y=26)
        ic.create_oval(2, 2, 46, 46, fill="#1E88E5", outline="")
        ic.create_text(24, 25, text="i", fill=WHITE, font=(UI, 19, "bold"))

        box = tk.Frame(dlg, bg=WHITE)
        box.place(x=92, y=22, width=w - 116, height=h - 96)
        tk.Label(box, text="备份完成！", bg=WHITE, fg="#1B1D21",
                 font=(UI, 12, "bold"), anchor="w").pack(fill="x")
        tk.Label(box, text="成功：%d 个分区" % ok_n, bg=WHITE, fg="#33363B",
                 font=FONT, anchor="w").pack(fill="x", pady=(8, 2))
        if fail_n:
            tk.Label(box, text="失败：%d 个分区" % fail_n, bg=WHITE, fg=RED,
                     font=FONT, anchor="w").pack(fill="x", pady=(0, 2))
        tk.Label(box, text="用时：%s" % self._dur_text(secs), bg=WHITE, fg="#33363B",
                 font=FONT, anchor="w").pack(fill="x", pady=(0, 2))
        tk.Label(box, text="保存位置：", bg=WHITE, fg="#33363B",
                 font=FONT, anchor="w").pack(fill="x", pady=(10, 2))
        path = tk.Label(box, text=os.path.normpath(folder or ""), bg=WHITE, fg="#5B5F66",
                        font=FONT_S, anchor="w", justify="left", wraplength=w - 130)
        path.pack(fill="x")

        btn = RoundedButton(dlg, "OK", kind="outline", width=104, height=36,
                            radius=6, surface=WHITE, command=dlg.destroy)
        btn.place(relx=1.0, rely=1.0, x=-18, y=-18, anchor="se")
        dlg.bind("<Return>", lambda e: dlg.destroy())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        btn.focus_set()
        dlg.lift()
        try:
            dlg.attributes("-topmost", True)
            dlg.after(300, lambda: dlg.attributes("-topmost", False))
        except Exception:
            pass
        dlg.focus_force()
        try:
            dlg.grab_set()
        except Exception:
            pass

    def _set_busy(self, busy):
        self.busy = busy
        if busy and not self.backing_up:
            self._reset_progress()
            self.lbl_timer.configure(text="00:00")   # 计时只在备份时走
        state = "disabled" if busy else "normal"
        for b in (self.btn_detect, self.btn_reset, self.btn_start, self.btn_root,
                  self.btn_common, self.btn_all, self.btn_none, self.btn_browse):
            b.configure(state=state)
        self.table.selectable = not busy
        self.btn_stop.configure(state="normal" if busy else "disabled")
        if busy and self.backing_up:
            self.t0 = time.time()
            self._tick()

    def _tick(self):
        if not self.busy or not self.backing_up:
            return
        dt = int(time.time() - self.t0)
        self.lbl_timer.configure(text="%02d:%02d" % (dt // 60, dt % 60))
        self.root.after(500, self._tick)

    def run_bg(self, fn, *a, **kw):
        t_start = time.time()

        def wrapper():
            try:
                fn(*a, **kw)
            except stb_api.Cancelled:
                self.q.put(("done", "已停止"))
            except stb_api.ApiError as e:
                if self.last_ok_ts > t_start:
                    return          # 期间已经有新的成功结果，这条过期报错直接丢掉
                self.q.put(("error", self._friendly_error(str(e))))
            except Exception as e:
                if self.last_ok_ts > t_start:
                    return
                self.q.put(("error", "%s: %s" % (type(e).__name__, e)))
                self.q.put(("log", traceback.format_exc()))
        threading.Thread(target=wrapper, daemon=True).start()

    @staticmethod
    def _friendly_error(msg):
        """把 adb 的原始报错翻成人话，日志里不糊一大段命令"""
        low = msg.lower()
        if "device offline" in low or "offline" in low:
            return "设备掉线了（ADB 显示 offline）：确认盒子已开机、IP 没变，再点「检测设备」"
        if "not found" in low or "no devices" in low or "device '" in low:
            return "找不到这台设备（ADB 里已没有它）：确认盒子已开机，再点「检测设备」"
        if "unauthorized" in low:
            return "盒子还没授权这台电脑调试：在盒子上点「允许 USB 调试」后重试"
        if "more than one" in low:
            return "电脑上连着多个 adb 设备：已按 IP 锁定目标，请确认盒子地址填写正确"
        return msg

    @staticmethod
    def _serial_alive(serial):
        """这台设备现在是否真的在线（adb devices 会留着 offline 残影）"""
        try:
            if (stb_api.adb_device_map() or {}).get(serial, "") == "device":
                return True
            r = stb_api.Adb(serial=serial).run(["get-state"], timeout=8)
            state = ((r["stdout"] or "") + (r["stderr"] or "")).strip().lower()
        except Exception:
            return False
        return state == "device"

    def _set_mode(self, val):
        self.mode.set(val)
        self._on_mode()

    def _on_mode(self):
        direct = self.mode.get() == "direct"
        st = "disabled" if direct else "normal"
        self.e_ip.configure(state=st)
        self.e_port.configure(state=st)
        self.btn_scan_lan.configure(state=st)
        self.tab_net.set_kind("tab_off" if direct else "tab_on")
        self.tab_direct.set_kind("tab_on" if direct else "tab_off")
        if direct:
            self._set_conn("USB 直连模式", "#AEB3BA")

    # --------------------------------------------------------- 自动连接
    def autoconnect(self):
        """启动即尝试连上上次的设备（同原工具行为）。"""
        if self.mode.get() == "direct":
            return
        self.status.set("正在自动连接")
        ip, port = self.ip.get(), self.port.get() or "5555"

        def job():
            online = ""
            try:
                try:
                    d = stb_api.api_call("devices", {})
                    pick = self._pick_lan_device(d.get("devices") or [])
                    if pick and not self._serial_alive(pick["serial"]):
                        pick = None
                    if pick:
                        online = pick["serial"]
                        nip, nport = online.rsplit(":", 1)
                        if nip != ip or nport != port:
                            self.ip.set(nip)
                            self.port.set(nport)
                            save_cfg({"ip": nip, "port": nport})
                            self.q.put(("log", "检测到在线设备 %s，IP 已更新" % online))
                        else:
                            self.q.put(("log", "发现已连接设备：%s" % online))
                except Exception:
                    pass

                if not online:
                    target = "%s:%s" % (ip, port)
                    t_try = time.time()
                    try:
                        stb_api.api_call("connect", {"ip": ip, "port": port})
                        if not self._serial_alive(target):
                            raise stb_api.ApiError(
                                "连接后设备仍离线（offline）：盒子可能正在关机，或网络不稳")
                        online = target
                        self.q.put(("log", "已自动连接 %s" % online))
                    except Exception as e:
                        if self.last_ok_ts > t_try:
                            return   # 这期间已经手动连上别的设备，别再复位界面
                        self.q.put(("log", "自动连接失败：%s" % e))
                        self.q.put(("info", {}))
                        self.q.put(("partitions", []))
                        self.q.put(("conn", ("未连接", RED)))
                        self.q.put(("status", "未连接（开机后点检测设备）"))
                        self.q.put(("done", None))
                        return
                self.adb_serial = online

                info = self._api("info")
                self.q.put(("info", info))
                self.q.put(("log", "设备：%s %s ｜ 芯片 %s ｜ Android %s" % (
                    info.get("brand") or "?", info.get("model") or "?",
                    info.get("chip") or "?", info.get("android") or "?")))
                self.q.put(("conn", ("ADB 已连接", GREEN)))

                res = self._api("partitions")
                self.q.put(("partitions", res["partitions"]))
                self.q.put(("log", "已读取 %d 个分区" % len(res["partitions"])))
                if res.get("note"):
                    self.q.put(("log", "提示：%s" % res["note"]))
                self.q.put(("status", "就绪"))
                self.q.put(("done", None))
            except Exception as e:
                self.q.put(("log", "自动连接异常：%s" % e))
                self.q.put(("conn", ("未连接", RED)))
                self.q.put(("done", None))
        self.run_bg(job)

    # --------------------------------------------------------- 分区表
    def _on_row_toggle(self, _i=None):
        self._update_count()

    def _check_all(self, val):
        self.table.set_all(val)
        self._update_count()

    def _check_common(self):
        for i in range(self.table.count()):
            self.table.set_check(i, self.table.value(i, "name") in self.common_names)
        self._update_count()

    def _part_tag(self, p):
        """类型列：dtb/dtbo 记 DTB，其余按芯片厂商（Amlogic / Rockchip / Allwinner / HiSilicon）。"""
        name = (p.get("name") or "").lower()
        if name.startswith("dtb") or name in ("dtbo", "meson1_dtb"):
            return "DTB"
        src = " ".join(str(self.dev_info.get(k) or "") for k in
                       ("chip", "brand", "platform", "model")).lower()
        if "rockchip" in src or "rk3" in src or "rk35" in src:
            return "Rockchip"
        if "allwinner" in src or "全志" in src:
            return "Allwinner"
        if "hisi" in src or "海思" in src or "hi3798" in src:
            return "HiSilicon"
        if "amlogic" in src or "s905" in src or "s912" in src or "s922" in src:
            return "Amlogic"
        if p.get("vendor"):
            return str(p.get("vendor"))
        return "—"

    def _update_count(self):
        n = self.table.checked_count() if hasattr(self, "table") else 0
        total = len(self.partitions)
        self.part_title.set("分区列表（%d/%d）" % (n, total) if total
                            else "分区列表")

    def _size_text(self, s):
        """大小列按样品写法：MB 保留 1 位小数（16.0MB），GB 保持两位（12.65GB）。"""
        if not s:
            return "未知"
        if s.endswith("MB"):
            try:
                return "%.1fMB" % float(s[:-2])
            except ValueError:
                return s
        return s

    def _fill_partitions(self, parts):
        self.partitions = parts
        self.common_names = {p.get("name") for p in parts if p.get("common")}
        rows = []
        for p in parts:
            common = bool(p.get("common"))
            rows.append({
                "name": p.get("name") or "",
                "path": p.get("path") or "—",
                "size": self._size_text(p.get("size_human")),
                "tag": self._part_tag(p),
                "checked": common,
            })
        self.table.set_rows(rows)
        self._update_count()

    def selected(self):
        return [self.table.value(i, "name")
                for i in range(self.table.count()) if self.table.is_checked(i)]

    # -------------------------------------------------------------- actions
    def on_scan_lan(self):
        self._set_busy(True)
        self.status.set("正在扫描局域网")

        def job():
            res = stb_api.api_call("scan-lan", {"port": self.port.get() or "5555"})
            self.q.put(("log", "局域网候选：" + (", ".join(res["candidates"]) or "无")))
            if res["candidates"]:
                self.ip.set(res["candidates"][0].split(":")[0])
                self.q.put(("status", "扫描完成，已填入 %s" % res["candidates"][0].split(":")[0]))
            else:
                self.q.put(("status", "扫描完成：没有发现开放 5555 的设备"))
            self.q.put(("done", None))
        self.run_bg(job)

    def on_detect(self):
        self._set_busy(True)
        self.status.set("正在检测设备")
        mode = self.mode.get()

        def job():
            if mode == "direct":
                be = usb_direct.auto_backend()
                vendor = getattr(be, "vendor", "")
                vname = getattr(be, "vendor_name", "USB")
                try:
                    scan = be.scan()
                except Exception as e:
                    scan = {"connected": False, "hint": str(e), "raw": ""}
                if not scan.get("connected"):
                    # 认一下插上来的到底是谁：给厂商专属提示（找不到设备属于正常情况，不当报错）
                    try:
                        det = usb_direct.detect()
                    except Exception:
                        det = {"devices": []}
                    others = [d for d in det.get("devices", []) if d.get("vendor")]
                    msg = [scan.get("hint") or "没有检测到直连设备"]
                    if others:
                        d0 = others[0]
                        self.q.put(("log", "识别到 %s（VID %s PID %s，状态 %s）" % (
                            d0["vendor_name"], d0["vid"] or "?", d0["pid"] or "?",
                            d0.get("status") or "?")))
                        msg.append(usb_direct.channel_hint(d0["vendor"]))
                    else:
                        msg.append("系统里没有任何晶晨 / 瑞芯微 / 全志 USB 设备："
                                   "先换一根数据线，插主机后置 USB2.0 口，再让盒子进烧录模式。")
                    self.q.put(("log", (scan.get("raw") or "").strip()))
                    self.q.put(("conn", ("USB 未连接", "#AEB3BA")))
                    self.q.put(("status", "未检测到设备"))
                    self.q.put(("warn", "\n".join(msg)))
                    self.q.put(("done", None))
                    return
                self.usb_vendor = vendor
                self.q.put(("log", "检测到 %s 设备：%s" % (vname, scan.get("devices"))))
                self.q.put(("conn", ("USB 已连接（%s）" % vname, GREEN)))
                self.q.put(("status", "正在读取分区表"))
                res = stb_api.api_call("usb-partitions", {"vendor": vendor})
                self.q.put(("partitions", res["partitions"]))
                if res.get("note"):
                    self.q.put(("log", res["note"]))
                self.q.put(("log", "%s 读到 %d 个分区" % (vname, res["count"])))
                self.q.put(("status", "就绪"))
                self.q.put(("done", None))
                return

            if mode == "net":
                # 先看 adb 里有没有已经连上的网络设备，有就用它（新 IP 自动填入）
                pick = None
                try:
                    pick = self._pick_lan_device(
                        stb_api.api_call("devices", {}).get("devices") or [])
                    if pick and not self._serial_alive(pick["serial"]):
                        self.q.put(("log", "adb 里的 %s 已离线，先清掉再重连" % pick["serial"]))
                        try:
                            stb_api.api_call("disconnect", {"ip": pick["serial"]})
                        except Exception:
                            pass
                        pick = None
                except Exception:
                    pick = None
                if pick:
                    nip, nport = pick["serial"].rsplit(":", 1)
                    if nip != self.ip.get().strip() or nport != (self.port.get() or "5555"):
                        self.ip.set(nip)
                        self.port.set(nport)
                        self.q.put(("log", "检测到在线设备 %s，IP 已更新" % pick["serial"]))
                    self.adb_serial = pick["serial"]
                    save_cfg({"ip": self.ip.get(), "port": self.port.get()})
                    self.q.put(("log", "使用已连接设备：%s" % self.adb_serial))
                else:
                    self.q.put(("status", "正在连接 %s:%s" % (self.ip.get(), self.port.get())))
                    c = stb_api.api_call("connect", {"ip": self.ip.get(),
                                                     "port": self.port.get()})
                    self.adb_serial = "%s:%s" % (self.ip.get().strip(),
                                                 self.port.get() or "5555")
                    if not self._serial_alive(self.adb_serial):
                        raise stb_api.ApiError(
                            "连接后设备仍离线（offline）：盒子可能正在关机，或网络不稳")
                    self.q.put(("log", "连接成功：%s" % c["message"]))
                    save_cfg({"ip": self.ip.get(), "port": self.port.get()})
                try:
                    self.q.put(("links", ""))
                    adb0 = stb_api.Adb(serial=self.adb_serial)
                    names_k = {"eth": "有线", "wifi": "WiFi", "usb": "USB"}
                    ok = []
                    for l in stb_api.device_links(adb0):
                        if stb_api.link_ready(adb0.adb, l["serial"]):
                            ok.append("%s %s" % (names_k.get(l["kind"], l["kind"]),
                                                 l["ip"] or l["serial"]))
                    self.q.put(("links", "、".join(ok) if ok else "只有当前连接"))
                    if len(ok) > 1:
                        self.q.put(("log", "可用链路 %d 条：%s（选「叠加全部」可同时用）"
                                    % (len(ok), "、".join(ok))))
                except Exception as e:
                    self.q.put(("links", "链路探测失败：%s" % e))

            info = self._api("info")
            self.q.put(("info", info))
            self.q.put(("log", "设备：%s %s ｜ 芯片 %s ｜ Android %s" % (
                info.get("brand") or "?", info.get("model") or "?",
                info.get("chip") or "?", info.get("android") or "?")))
            self.q.put(("conn", ("ADB 已连接", GREEN)))
            res = self._api("partitions")
            self.q.put(("partitions", res["partitions"]))
            self.q.put(("log", "扫描到 %d 个分区" % len(res["partitions"])))
            if res.get("note"):
                self.q.put(("log", "提示：%s" % res["note"]))
            self.q.put(("status", "就绪"))
            self.q.put(("done", None))
        self.run_bg(job)

    def on_refresh(self):
        if self.mode.get() == "direct":
            self.on_detect()
            return
        self._set_busy(True)

        def job():
            res = self._api("partitions")
            self.q.put(("partitions", res["partitions"]))
            self.q.put(("log", "刷新完成：%d 个分区" % len(res["partitions"])))
            if res.get("note"):
                self.q.put(("log", "提示：%s" % res["note"]))
            self.q.put(("done", None))
        self.run_bg(job)

    def on_root(self):
        self._set_busy(True)

        def job():
            res = self._api("root")
            self.q.put(("log", "root：%s" % res.get("shell_id")))
            self.q.put(("done", None))
        self.run_bg(job)

    def on_feedback(self):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(FEEDBACK_QQ)
        except Exception:
            pass
        messagebox.showinfo(
            "问题反馈",
            "问题反馈 Q 群：%s\n\n群号已复制到剪贴板，打开 QQ 粘贴搜索即可加入。" % FEEDBACK_QQ)

    def _mcp_config(self):
        """生成 MCP 客户端配置（stdio）：打包版走 exe mcp，源码版走 stb_mcp.py。"""
        if getattr(sys, "frozen", False):
            cmd = sys.executable
            args = ["mcp"]
        else:
            cmd = sys.executable
            args = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "stb_mcp.py")]
        cfg = {"mcpServers": {"stb-backup": {"command": cmd, "args": args}}}
        return json.dumps(cfg, ensure_ascii=False, indent=2)

    def on_agent(self):
        tools = sorted(stb_api.COMMANDS.keys())
        win = tk.Toplevel(self.root)
        win.title("智能体接入（MCP）")
        win.configure(bg=BG)
        win.transient(self.root)
        win.resizable(False, False)
        win.geometry("760x520")
        win.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - 760) // 2
        y = self.root.winfo_rooty() + 60
        win.geometry("+%d+%d" % (max(0, x), max(0, y)))

        tk.Label(win, text="把本工具接给智能体（MCP）", bg=BG, fg=TEXT,
                 font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w", padx=18, pady=(16, 6))
        tk.Label(win, bg=BG, fg="#5A5F66", font=FONT, justify="left", wraplength=710,
                 text="工具内置 MCP 服务（stdio，JSON-RPC 2.0）。把下面的配置粘进支持 MCP 的客户端"
                      "（Claude Code / Cursor / Cline / Cherry Studio / 自研 Agent），"
                      "智能体就能直接调用检测设备、读分区、备份、校验等全部能力，不需要点界面。").pack(
            anchor="w", padx=18)

        box = tk.Frame(win, bg=WHITE, highlightthickness=1, highlightbackground="#E2E3E6")
        box.pack(fill="both", expand=True, padx=18, pady=(12, 8))
        txt = tk.Text(box, bg=WHITE, fg=TEXT, font=("Consolas", 10), relief="flat",
                      wrap="char", height=11, padx=10, pady=8)
        txt.pack(fill="both", expand=True, side="left")
        sb = ttk.Scrollbar(box, orient="vertical", command=txt.yview)
        sb.pack(side="right", fill="y")
        txt.configure(yscrollcommand=sb.set)
        cfg = self._mcp_config()
        txt.insert("1.0", cfg)
        txt.configure(state="disabled")

        tk.Label(win, bg=BG, fg=MUTED, font=FONT_S, anchor="w",
                 text="已注册 %d 个工具，智能体可直接调用：" % len(tools)).pack(
            anchor="w", padx=18)
        tk.Label(win, bg=BG, fg=MUTED, font=FONT_S, anchor="w", justify="left",
                 wraplength=720, text="、".join(tools)).pack(anchor="w", padx=18)
        hint = tk.Label(win, bg=BG, fg=MUTED, font=FONT_S, anchor="w")
        hint.pack(anchor="w", padx=18, pady=(2, 0))

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=18, pady=(8, 16))

        def do_copy():
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(cfg)
                hint.configure(text="配置已复制到剪贴板，粘到客户端的 mcpServers 里保存即可。")
            except Exception as e:
                hint.configure(text="复制失败：%s" % e)

        RoundedButton(bar, "复制配置", kind="primary", height=38, width=110,
                      surface=BG, command=do_copy).pack(side="left")
        RoundedButton(bar, "关闭", kind="outline", height=38, width=92,
                      surface=BG, command=win.destroy).pack(side="left", padx=8)
        tk.Label(bar, bg=BG, fg=MUTED, font=FONT_S,
                 text="命令行也可直接用：机顶盒备份工具.exe mcp").pack(side="right")

    def on_tools(self):
        """工具箱：单实例，已开着就置顶"""
        win = getattr(self, "tool_win", None)
        try:
            if win is not None and win.win.winfo_exists():
                win.win.deiconify()
                win.win.lift()
                win.win.focus_force()
                return
        except Exception:
            pass
        self.tool_win = ToolWindow(self)

    def on_terminal(self):
        """终端：单实例，已开着就置顶"""
        win = getattr(self, "term_win", None)
        try:
            if win is not None and win.win.winfo_exists():
                win.win.deiconify()
                win.win.lift()
                win.win.focus_force()
                return
        except Exception:
            pass
        self.term_win = TermWindow(self)

    def on_browse(self):
        p = filedialog.askdirectory(initialdir=self.out_dir.get() or os.getcwd())
        if p:
            self.out_dir.set(p)

    def on_open_dir(self):
        d = self.out_dir.get()
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    def on_start(self):
        names = self.selected()
        if not names:
            messagebox.showwarning("提示", "请先勾选要备份的分区")
            return
        out = self.out_dir.get()
        os.makedirs(out, exist_ok=True)
        self._set_busy(True)
        self.stop_flag.clear()
        stb_api.clear_cancel()        # 新一轮开始，清掉上一轮的停止信号
        self._begin_progress(names, with_bytes=(self.mode.get() != "direct"))
        mode = self.mode.get()
        save_cfg({"ip": self.ip.get(), "port": self.port.get(), "out": out,
                  "mode": self.backup_mode.get(), "gzip": bool(self.use_gzip.get()),
                  "verify": bool(self.verify.get()), "link_mode": self.link_mode.get()})

        def job():
            if mode == "direct":
                self.q.put(("log", "USB 直连备份 %d 个分区（%s）" % (
                    len(names), self.usb_vendor)))
                res = stb_api.api_call("usb-backup", {"partitions": names, "out": out,
                                                      "vendor": self.usb_vendor})
            else:
                self.q.put(("log", "ADB 备份 %d 个分区，模式 %s" % (
                    len(names), self.backup_mode.get())))
                res = stb_api.api_call("backup", {
                    "partitions": names, "out": out, "mode": self.backup_mode.get(),
                    "gzip": bool(self.use_gzip.get()), "verify": bool(self.verify.get()),
                    "link_mode": LINK_MODE_MAP.get(self.link_mode.get(), "auto"),
                    "quiet": True},
                    serial=self.adb_serial or None)
            for item in res.get("success", []):
                note = item.get("verify_note")
                self.q.put(("log", "✔ %s → %s (%s, md5 %s)%s" % (
                    item["partition"], item["file"],
                    item.get("size_human") or item.get("bytes_raw"),
                    (item.get("md5_raw") or item.get("md5_file") or "")[:12],
                    "" if not note else "｜" + note)))
            for item in res.get("failed", []):
                self.q.put(("log", "✘ %s：%s" % (item["partition"], item["error"])))
            self.q.put(("failn", len(res.get("failed", []))))
            self.q.put(("done", res.get("message") or "完成"))
        self.run_bg(job)

    def on_stop(self):
        self.stop_flag.set()
        stb_api.request_cancel()      # 真正通知底层：分区/传输块之间会立刻停
        self.q.put(("log", "已请求停止（当前传输块写完后生效）"))
        self.status.set("正在停止")
        self.lbl_ready.configure(text="停止中", fg=ORANGE)

    def on_partition_xml(self):
        self._set_busy(True)

        def job():
            res = self._api("partition-xml", {
                "dir": self.out_dir.get(), "backup_dir": self.out_dir.get()})
            self.q.put(("log", "已生成：%s（%d 个分区）" % (res["file"], res["partitions"])))
            self.q.put(("done", None))
        self.run_bg(job)


def _icon_path():
    """打包后 ico 在 _MEIPASS 里，源码运行时在脚本同目录。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, "app.ico")
    return p if os.path.exists(p) else None


def _install_crash_log():
    """GUI 版没有控制台，启动期异常写文件，别再出现「双击没反应」。"""
    def hook(exc_type, exc, tb):
        try:
            d = os.path.dirname(cfg_path())
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "error.log"), "a", encoding="utf-8") as f:
                f.write("==== %s ====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
                traceback.print_exception(exc_type, exc, tb, file=f)
        except Exception:
            pass
        try:
            messagebox.showerror("出错了", "%s: %s\n\n详细堆栈已写入：%s"
                                 % (exc_type.__name__, exc,
                                    os.path.join(os.path.dirname(cfg_path()),
                                                 "error.log")))
        except Exception:
            pass
    sys.excepthook = hook


_MUTEX = None
WINDOW_TITLE = "%s v%s" % (APP_TITLE, APP_VERSION)


def _single_instance():
    """只允许开一个，重复双击就把已有窗口拉到前面，不再弹第二个。"""
    global _MUTEX
    try:
        u = ctypes.windll.user32
        hwnd = u.FindWindowW(None, WINDOW_TITLE)
        if hwnd:
            u.ShowWindow(hwnd, 9)          # SW_RESTORE
            u.SetForegroundWindow(hwnd)
            return False
    except Exception:
        pass
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _MUTEX = k32.CreateMutexW(None, False, "Local\\STBBackupTool_0_0_1")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
    except Exception:
        pass
    return True


def main():
    argv = sys.argv[1:]
    if argv and argv[0].lower() in ("mcp", "--mcp", "serve"):
        # 给智能体用的 MCP 服务（stdio）。窗口版 exe 默认没有标准流，这里补回来。
        if sys.stdout is None:
            try:
                sys.stdout = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
            except OSError:
                pass
        if sys.stdin is None:
            try:
                sys.stdin = os.fdopen(os.dup(0), "r", encoding="utf-8")
            except OSError:
                pass
        import stb_mcp
        stb_mcp.main()
        return
    _install_crash_log()
    if not _single_instance():
        return
    root = tk.Tk()
    # 先藏起来把界面和尺寸都算好，再一次性显示，避免先闪一个小窗口
    root.withdraw()
    icon = _icon_path()
    if icon:
        try:
            root.iconbitmap(default=icon)
            root.iconbitmap(icon)
        except Exception:
            pass
    App(root)
    root.update_idletasks()

    def _front():
        try:
            root.deiconify()
            root.lift()
            root.attributes("-topmost", True)
            root.after(600, lambda: root.attributes("-topmost", False))
            root.focus_force()
        except Exception:
            pass
    root.after(60, _front)
    root.mainloop()


if __name__ == "__main__":
    main()
