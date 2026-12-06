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
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
from tkinter import filedialog, messagebox, ttk

import stb_api
import usb_direct

APP_TITLE = "机顶盒备份工具"
APP_VERSION = "0.0.5"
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
            w += tkfont.Font(font=("Segoe UI Emoji", 10)).measure(icon) + 4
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
            self.create_text(14, cy, text=self._icon, anchor="w",
                             font=("Segoe UI Emoji", 10), fill=p["fg"])
            iw = tkfont.Font(font=("Segoe UI Emoji", 10)).measure(self._icon) + 4
            self.create_text(14 + iw, cy, text=self._text, anchor="w",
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
        self.last_ok_ts = 0.0     # 最近一次成功读到设备信息的时间，用来丢弃过期报错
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
                                     icon="📺", padx=16,
                                     command=lambda: self._set_mode("net"))
        self.tab_net.pack(side="left")
        self.tab_direct = RoundedButton(top, "USB 直连", kind="tab_off",
                                        height=46, radius=8, font=FONT_TAB, surface=BG,
                                        icon="🔌", padx=16,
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
                                          icon="💬", command=self.on_feedback)
        self.btn_feedback.pack(side="right")
        self.btn_agent = RoundedButton(top, "智能体接入", kind="link", height=36,
                                       surface=BG, icon="🤖", command=self.on_agent)
        self.btn_agent.pack(side="right", padx=(0, 10))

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
            # 芯片栏带上具体型号（HiSilicon Hi3798MV300），只有厂商名时保持原样
            chip_txt = " ".join(dict.fromkeys(
                x for x in (info.get("chip"), info.get("soc")) if x))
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
        """每 8 秒看一眼锁定的设备还在不在：关机/拔线就清空界面，IP 端口不动"""
        serial = self.adb_serial
        if serial and not self.busy and not self.backing_up and not self._watch_busy:
            self._watch_busy = True

            def job():
                try:
                    adb = stb_api.Adb(serial=serial)
                    r = adb.run(["get-state"], timeout=8)
                    state = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
                    if "device" not in state:
                        self.q.put(("dropped", serial))
                except Exception:
                    self.q.put(("dropped", serial))
                finally:
                    self._watch_busy = False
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
                            self.status.set("100% - 完成（%d 个失败）" % self.fail_n)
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
