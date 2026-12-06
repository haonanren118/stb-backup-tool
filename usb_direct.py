#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
usb_direct.py —— USB 直连（Amlogic Burn Mode）后端

原理：不重写晶晨私有 USB 协议，直接复用原工具自带的官方命令行工具
`bin\\update.exe`（Amlogic update USB tool 1.7.1）及其配套 DLL：

    bin/update.exe          命令行入口（scan / identify / mread / partition / bulkcmd ...）
    bin/AmlLibusb.dll       libusb 封装
    bin/AmlUsbScanX3.dll    X3 系列设备扫描
    bin/UsbRomDrv.dll       ROM 驱动（mread/mwrite/burn）
    bin/Amldbglog.dll       日志
    bin/libusb0.dll         libusb 0.1
    bin/dtc.exe             设备树编译器（用来解析 dtb 里的分区表）

用法前提：机顶盒要进「USB 烧录模式」（断电后按住复位/短接，或用 maskrom 方式），
正常开机状态下 scan 会返回 No [WorldCup Device] device after scan。

调用示例：
    from usb_direct import AmlUsb
    u = AmlUsb()
    u.scan()                       # 有没有直连设备
    u.read_dtb("D:\\\\dtb")         # 读 dtb 并解析分区表
    u.read_partition("boot", "D:\\\\bak")   # 备份分区
"""

import json
import os
import re
import subprocess
import sys
import time

try:
    from winutil import hidden_kw
except Exception:
    def hidden_kw():
        return {}

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BIN = os.path.join(HERE, "bin")
NOT_FOUND_MSG = "未找到 update.exe，请把原工具 bin 目录（update.exe 及配套 DLL）放到 %s" % DEFAULT_BIN


class UsbError(Exception):
    pass


def find_bin(explicit=None):
    for cand in (explicit, os.environ.get("STB_AML_BIN"), DEFAULT_BIN,
                 os.path.join(HERE, "usbwork", "bin")):
        if cand and os.path.isfile(os.path.join(cand, "update.exe")):
            return os.path.abspath(cand)
    raise UsbError(NOT_FOUND_MSG)


class AmlUsb(object):
    def __init__(self, bin_dir=None, timeout=1800):
        self.bin = find_bin(bin_dir)
        self.update = os.path.join(self.bin, "update.exe")
        self.dtc = os.path.join(self.bin, "dtc.exe")
        self.timeout = timeout

    # ---------------- 底层 ----------------
    def run(self, args, timeout=None, cwd=None):
        cmd = [self.update] + [str(a) for a in args]
        try:
            p = subprocess.run(cmd, cwd=cwd or self.bin, capture_output=True,
                               timeout=timeout or self.timeout,
                               encoding="utf-8", errors="replace",
                               **hidden_kw())
        except subprocess.TimeoutExpired:
            raise UsbError("update.exe 超时：%s" % " ".join(str(a) for a in args))
        except FileNotFoundError:
            raise UsbError(NOT_FOUND_MSG)
        return {"code": p.returncode,
                "stdout": p.stdout or "", "stderr": p.stderr or "",
                "text": ((p.stdout or "") + (p.stderr or "")).strip()}

    # ---------------- 检测 ----------------
    def scan(self):
        r = self.run(["scan"], timeout=60)
        text = r["text"]
        devs = []
        for m in re.finditer(r"WorldCup\[(\d+)\]\.?(\S*)", text):
            devs.append({"index": int(m.group(1)), "name": m.group(2) or "WorldCup"})
        if not devs and "WorldCup" in text and "No [" not in text:
            devs.append({"index": 0, "name": "WorldCup"})
        connected = bool(devs)
        return {
            "ok": True,
            "connected": connected,
            "count": len(devs),
            "devices": devs,
            "raw": text,
            "hint": None if connected else
                    "没有检测到直连设备：确认盒子已进 USB 烧录模式（断电后按住复位键/USB 升级模式），"
                    "且已安装晶晨 USB 驱动；正常开机状态下只能用 ADB 模式。",
        }

    def _require_device(self):
        s = self.scan()
        if not s["connected"]:
            raise UsbError(s["hint"])
        return s

    def info(self):
        self._require_device()
        out = {"ok": True}
        r = self.run(["chipid"], timeout=60)
        m = re.search(r"0x([0-9a-fA-F]+)", r["text"])
        out["chip_id"] = ("0x" + m.group(1)) if m else None
        r2 = self.run(["chipinfo", "0", os.path.join(self.bin, "_chipinfo.tmp"), "0x100", "0"],
                      timeout=60)
        out["chipinfo_raw"] = r2["text"]
        try:
            os.remove(os.path.join(self.bin, "_chipinfo.tmp"))
        except OSError:
            pass
        out["identify"] = self.run(["identify"], timeout=60)["text"]
        return out

    # ---------------- DTB / 分区表 ----------------
    def read_dtb(self, out_dir, timeout=120):
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(os.path.abspath(out_dir), "dtb.img")
        r = self.run(["mread", "store", "dtb", "normal", "0x100000", path], timeout=timeout)
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            raise UsbError("读取 DTB 失败：%s" % (r["text"] or "设备无响应"))
        return path

    def dtb_to_dts(self, dtb_path):
        if not os.path.isfile(self.dtc):
            raise UsbError("未找到 dtc.exe，无法解析 DTB")
        out = dtb_path + ".dts"
        p = subprocess.run([self.dtc, "-I", "dtb", "-O", "dts", "-o", out, dtb_path],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, **hidden_kw())
        if not os.path.exists(out):
            raise UsbError("dtc 解析失败：%s" % ((p.stderr or p.stdout or "").strip()[:300]))
        with open(out, encoding="utf-8", errors="replace") as f:
            return f.read()

    @staticmethod
    def parse_partitions_from_dts(dts):
        """从 dts 文本里抠分区：兼容 partition@N{label/reg} 与 partition="xxx" 两种写法"""
        parts = []
        # 写法一：partition@0 { label = "boot"; reg = <0x0 0x2000000>; }
        for m in re.finditer(
                r'partition@[0-9a-fA-F]+\s*\{(.*?)\n\s*\}', dts, re.S):
            body = m.group(1)
            label = re.search(r'label\s*=\s*"([^"]+)"', body)
            reg = re.search(r'reg\s*=\s*<\s*(?:0x[0-9a-fA-F]+\s+)?0x([0-9a-fA-F]+)\s+0x([0-9a-fA-F]+)\s*>',
                            body)
            if label:
                size = int(reg.group(2), 16) if reg else None
                off = int(reg.group(1), 16) if reg else None
                parts.append({"name": label.group(1), "offset": off, "size": size})
        if parts:
            return parts
        # 写法二：老式 dtb 里成对的 partition/size 字符串
        for m in re.finditer(r'partition\s*=\s*"([^"]+)"', dts):
            parts.append({"name": m.group(1), "offset": None, "size": None})
        return parts

    def partitions(self, out_dir=None):
        self._require_device()
        out_dir = out_dir or os.path.join(os.getcwd(), "_dtb_tmp")
        dtb = self.read_dtb(out_dir)
        dts = self.dtb_to_dts(dtb)
        parts = self.parse_partitions_from_dts(dts)
        # 兜底：从 u-boot 环境变量拿 partition= 列表
        if not parts:
            env = self.run(["bulkcmd", "printenv"], timeout=120)["text"]
            for m in re.finditer(r"^partition=(\S+)", env, re.M):
                parts = [{"name": n, "offset": None, "size": None}
                         for n in m.group(1).split(",")]
                break
        return {"ok": True, "count": len(parts), "partitions": parts,
                "dtb_file": dtb, "source": "dtb" if parts else "none"}

    # ---------------- 读 / 写 ----------------
    def read_partition(self, name, out_dir, size=None, size_hex=None, timeout=None):
        self._require_device()
        os.makedirs(out_dir, exist_ok=True)
        if not size_hex:
            if not size:
                raise UsbError("直连模式读分区必须给出大小（可用 usb-partitions 从 dtb 取）")
            size_hex = "0x%X" % int(size)
        path = os.path.join(os.path.abspath(out_dir), "%s.img" % name)
        t0 = time.time()
        r = self.run(["mread", "store", name, "normal", size_hex, path],
                     timeout=timeout or self.timeout)
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            raise UsbError("读取分区 %s 失败：%s" % (name, r["text"][:400] or "无响应"))
        actual = os.path.getsize(path)
        return {"ok": True, "partition": name, "file": path, "bytes": actual,
                "requested": int(size_hex, 16), "elapsed": round(time.time() - t0, 2),
                "raw": r["text"][:800]}

    def burn_partition(self, name, img_path, fmt="normal", timeout=None):
        self._require_device()
        if not os.path.isfile(img_path):
            raise UsbError("镜像不存在：%s" % img_path)
        r = self.run(["partition", name, os.path.abspath(img_path), fmt],
                     timeout=timeout or self.timeout)
        ok = ("success" in r["text"].lower()) or r["code"] == 0
        return {"ok": ok, "partition": name, "image": img_path, "raw": r["text"][:800]}

    def bulkcmd(self, cmd, timeout=180):
        self._require_device()
        r = self.run(["bulkcmd", cmd], timeout=timeout)
        return {"ok": r["code"] == 0, "cmd": cmd, "raw": r["text"][:2000]}

    def reset(self):
        r = self.run(["reset"], timeout=60)
        return {"ok": r["code"] == 0, "raw": r["text"][:500]}


if __name__ == "__main__":
    # 手测入口
    u = AmlUsb()
    print(json.dumps(u.scan(), ensure_ascii=False, indent=2))


# ======================================================================
# 多厂商识别（晶晨 / 瑞芯微 / 全志 / 海思）
#
# 说明：各家的 USB 直连协议互不兼容，读取分区必须借各自的命令行工具：
#   晶晨 → update.exe（已内置 bin）
#   瑞芯微 → rkdeveloptool.exe（Maskrom/Loader，放在 bin 目录即可）
#   全志 → xfel.exe（FEL 模式，放在 bin 目录即可）
#   海思 → 只有 HiTool 图形界面，没有命令行，无法在后台直读
# 本模块负责把插上来的盒子认出来，并告诉上层该用哪条通道。
# ======================================================================
VENDOR_VID = {
    "1b8e": ("amlogic", "晶晨 Amlogic", "update.exe"),
    "2207": ("rockchip", "瑞芯微 Rockchip", "rkdeveloptool.exe"),
    "1f3a": ("allwinner", "全志 Allwinner", "xfel.exe"),
}

VENDOR_NAME_HINTS = (
    ("hisilicon", "海思 HiSilicon", "HiTool.exe", ("hisilicon", "hiburn")),
    ("amlogic", "晶晨 Amlogic", "update.exe", ("worldcup", "amlogic")),
    ("rockchip", "瑞芯微 Rockchip", "rkdeveloptool.exe", ("rockusb", "rockchip", "maskrom")),
    ("allwinner", "全志 Allwinner", "xfel.exe", ("allwinner", "sunxi")),
)

PS_ENUM = (
    "Get-CimInstance Win32_PnPEntity | Where-Object { "
    "$_.DeviceID -match 'VID_1B8E|VID_2207|VID_1F3A' -or "
    "$_.Name -match 'Hisilicon|WorldCup|Rockusb|Maskrom|Allwinner|Sunxi' } | "
    "Select-Object Name,DeviceID,Status | ConvertTo-Json -Compress"
)


def tool_path(name):
    """在 bin 目录和 PATH 里找厂商命令行工具。"""
    for base in (DEFAULT_BIN, HERE):
        p = os.path.join(base, name)
        if os.path.isfile(p):
            return p
    try:
        import shutil
        return shutil.which(name)
    except Exception:
        return None


def list_usb_devices(timeout=40):
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-Command", PS_ENUM],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, **hidden_kw())
    except Exception as e:
        raise UsbError("枚举 USB 设备失败：%s" % e)
    raw = (p.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    return data if isinstance(data, list) else [data]


def detect(timeout=40):
    """识别当前插着的直连设备属于哪家芯片。"""
    out = []
    for d in list_usb_devices(timeout):
        devid = (d.get("DeviceID") or "").upper()
        name = d.get("Name") or ""
        m = re.search(r"VID_([0-9A-F]{4})", devid)
        vid = m.group(1).lower() if m else ""
        m = re.search(r"PID_([0-9A-F]{4})", devid)
        pid = m.group(1).lower() if m else ""
        vendor, vname, tool = VENDOR_VID.get(vid, ("", "", ""))
        if not vendor:
            low = name.lower()
            for key, vn, tl, hints in VENDOR_NAME_HINTS:
                if any(h in low for h in hints):
                    vendor, vname, tool = key, vn, tl
                    break
        if not vendor:
            continue
        tp = tool_path(tool) if tool.lower().endswith(".exe") else None
        out.append({"vendor": vendor, "vendor_name": vname, "tool": tool,
                    "tool_path": tp, "tool_ready": bool(tp),
                    "name": name, "vid": vid, "pid": pid,
                    "status": d.get("Status")})
    return {"ok": True, "count": len(out), "devices": out}


def channel_hint(vendor):
    """给界面的说明：这一家在 USB 直连下能做什么。"""
    return {
        "amlogic": "晶晨走 update.exe，可直接读分区表并备份。",
        "rockchip": "瑞芯微（Maskrom/Loader）需要 rkdeveloptool.exe 放进 bin 目录后才能读分区。",
        "allwinner": "全志（FEL）需要 xfel.exe 放进 bin 目录；FEL 只能读内存/SPI，读 eMMC 分区建议进系统用 ADB。",
        "hisilicon": "海思只有 HiTool 图形界面，没有命令行接口，无法后台直读；请进系统后用 ADB 方式备份。",
    }.get(vendor, "未知厂商。")


# ======================================================================
# 瑞芯微（rkdeveloptool）：Maskrom / Loader 模式下读 GPT 并整段读分区
# ======================================================================
class RkUsb(object):
    vendor = "rockchip"
    vendor_name = "瑞芯微 Rockchip"

    def __init__(self, bin_dir=None, timeout=3600):
        self.bin = bin_dir or DEFAULT_BIN
        self.tool = None
        for n in ("rkdeveloptool.exe", "rkdeveloptool"):
            p = tool_path(n)
            if p:
                self.tool = p
                break
        self.timeout = timeout
        self._table = []

    # ---------------- 底层 ----------------
    def run(self, args, timeout=120):
        if not self.tool:
            raise UsbError("未找到 rkdeveloptool：把 rkdeveloptool.exe 放进 %s"
                           "（或加到 PATH）后重试" % DEFAULT_BIN)
        cmd = [self.tool] + [str(a) for a in args]
        try:
            p = subprocess.run(cmd, cwd=os.path.dirname(self.tool) or None,
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, **hidden_kw())
        except subprocess.TimeoutExpired:
            raise UsbError("rkdeveloptool 超时：%s" % " ".join(str(a) for a in args))
        except FileNotFoundError:
            raise UsbError("rkdeveloptool 无法执行：%s" % self.tool)
        return {"code": p.returncode,
                "text": ((p.stdout or "") + (p.stderr or "")).strip()}

    # ---------------- 解析 ----------------
    @staticmethod
    def parse_ld(text):
        """rkdeveloptool ld → [{index, vid, pid, location, mode}]"""
        devs = []
        for m in re.finditer(
                r"DevNo=(\d+)\s+Vid=0x([0-9a-fA-F]+)\s*,\s*Pid=0x([0-9a-fA-F]+)"
                r"(?:\s*,\s*LocationID=(\d+))?\s*(\w+)?", text):
            devs.append({"index": int(m.group(1)), "vid": m.group(2),
                         "pid": m.group(3), "location": m.group(4),
                         "mode": m.group(5) or ""})
        return devs

    @staticmethod
    def parse_ppt(text):
        """rkdeveloptool ppt → [{name, lba, sectors, size}]（大小按后一个分区的 LBA 推算）"""
        rows = []
        for line in text.splitlines():
            m = re.match(r"\s*(\d{1,3})\s+([0-9A-Fa-f]{6,10})\s+(\S+)\s*$", line)
            if m:
                rows.append({"lba": int(m.group(2), 16), "name": m.group(3)})
        rows.sort(key=lambda r: r["lba"])
        parts = []
        for i, row in enumerate(rows):
            nxt = rows[i + 1]["lba"] if i + 1 < len(rows) else None
            sectors = (nxt - row["lba"]) if nxt else None
            parts.append({"name": row["name"],
                          "path": "0x%08X" % (row["lba"] * 512),
                          "lba": row["lba"], "sectors": sectors,
                          "size": sectors * 512 if sectors else None})
        return parts

    # ---------------- 接口 ----------------
    def scan(self):
        r = self.run(["ld"], timeout=40)
        text = r["text"]
        devs = self.parse_ld(text)
        connected = bool(devs) or ("Maskrom" in text) or ("Loader" in text)
        if not connected and "DevNo" in text:
            connected = True
        return {"ok": True, "connected": connected, "count": len(devs),
                "devices": devs or ([{"index": 0, "mode": ""}] if connected else []),
                "raw": text, "vendor": self.vendor, "vendor_name": self.vendor_name,
                "hint": None if connected else
                        "没有检测到瑞芯微设备：盒子要进 Maskrom 或 Loader 模式"
                        "（断电后按住恢复键/USB 升级键上电），并装好 Rockusb 驱动。"}

    def partitions(self, out_dir=None):
        s = self.scan()
        if not s["connected"]:
            raise UsbError(s["hint"])
        text = self.run(["ppt"], timeout=90)["text"]
        parts = self.parse_ppt(text)
        if not parts:
            raise UsbError("读不到 GPT 分区表：Maskrom 模式需要先下载 loader，"
                           "或改用 ADB 模式。原始输出：%s" % text[:200])
        # 兜底：用闪存总容量补齐最后一个分区的大小
        last = parts[-1]
        if not last.get("sectors"):
            total = self._flash_sectors()
            if total and total > last["lba"]:
                last["sectors"] = total - last["lba"]
                last["size"] = last["sectors"] * 512
        self._table = parts
        return {"ok": True, "count": len(parts), "partitions": parts,
                "source": "gpt", "vendor": self.vendor,
                "vendor_name": self.vendor_name, "raw": text[:400]}

    def _flash_sectors(self):
        """尝试用 rfi 拿闪存总容量（部分版本没有这个命令，失败就当没有）。"""
        try:
            text = self.run(["rfi"], timeout=40)["text"]
        except Exception:
            return None
        m = re.search(r"Total\s*Sector[s]?\s*[:=]?\s*(\d+)", text, re.I)
        if m:
            return int(m.group(1))
        m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB)", text, re.I)
        if m:
            val = float(m.group(1))
            unit = m.group(2).upper()
            bytes_total = val * (1024 ** 3 if unit == "GB" else 1024 ** 2)
            return int(bytes_total // 512)
        return None

    def read_partition(self, name, out_dir, size=None, size_hex=None, timeout=None):
        if not self._table:
            self.partitions()
        row = next((p for p in self._table if p["name"] == name), None)
        if not row:
            raise UsbError("分区 %s 不在 GPT 表里" % name)
        sectors = row.get("sectors")
        if not sectors:
            if size:
                sectors = int(size) // 512
            elif size_hex:
                sectors = int(size_hex, 16) // 512
            else:
                raise UsbError("分区 %s 是最后一个，GPT 里推不出大小，请手动给 size" % name)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(os.path.abspath(out_dir), "%s.img" % name)
        t0 = time.time()
        r = self.run(["rl", row["lba"], sectors, path],
                     timeout=timeout or self.timeout)
        if not os.path.exists(path):
            raise UsbError("读取分区 %s 失败：%s" % (name, r["text"][:300] or "无响应"))
        return {"ok": True, "partition": name, "file": path,
                "bytes": os.path.getsize(path),
                "elapsed": round(time.time() - t0, 2), "raw": r["text"][:300]}


# ======================================================================
# 全志（xfel）：FEL 模式只能读内存 / SPI，没有 eMMC 分区表读取
# ======================================================================
class AwUsb(object):
    vendor = "allwinner"
    vendor_name = "全志 Allwinner"

    def __init__(self, bin_dir=None, timeout=1800):
        self.bin = bin_dir or DEFAULT_BIN
        self.tool = None
        for n in ("xfel.exe", "xfel"):
            p = tool_path(n)
            if p:
                self.tool = p
                break
        self.timeout = timeout

    def run(self, args, timeout=60):
        if not self.tool:
            raise UsbError("未找到 xfel：把 xfel.exe 放进 %s（或加到 PATH）后重试"
                           % DEFAULT_BIN)
        try:
            p = subprocess.run([self.tool] + [str(a) for a in args],
                               cwd=os.path.dirname(self.tool) or None,
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, **hidden_kw())
        except subprocess.TimeoutExpired:
            raise UsbError("xfel 超时：%s" % " ".join(str(a) for a in args))
        return {"code": p.returncode,
                "text": ((p.stdout or "") + (p.stderr or "")).strip()}

    def scan(self):
        if not self.tool:
            return {"ok": False, "connected": False, "count": 0, "devices": [],
                    "raw": "", "vendor": self.vendor, "vendor_name": self.vendor_name,
                    "hint": "未找到 xfel.exe：把 xfel 放进 %s 后重试" % DEFAULT_BIN}
        r = self.run(["version"], timeout=25)
        text = r["text"]
        low = text.lower()
        connected = bool(text) and not any(k in low for k in
                                          ("cannot find", "no fel", "error"))
        devs = [{"index": 0, "mode": "FEL"}] if connected else []
        return {"ok": True, "connected": connected, "count": len(devs),
                "devices": devs, "raw": text, "vendor": self.vendor,
                "vendor_name": self.vendor_name,
                "hint": None if connected else
                        "没有检测到全志 FEL 设备：盒子需进 FEL 模式（短接/按住键上电），"
                        "并装好 USB 驱动。"}

    def partitions(self, out_dir=None):
        s = self.scan()
        if not s["connected"]:
            raise UsbError(s["hint"])
        return {"ok": True, "count": 0, "partitions": [], "source": "none",
                "vendor": self.vendor, "vendor_name": self.vendor_name,
                "note": "全志 FEL 没有读 eMMC 分区表的命令（xfel 只提供内存 / SPI 操作），"
                        "分区备份请在盒子里开 ADB 后用 ADB 模式。"}

    def read_partition(self, name, out_dir, size=None, size_hex=None, timeout=None):
        raise UsbError("全志 FEL 无法按分区读 eMMC：请用 ADB 模式备份。")


def backend_for(vendor, bin_dir=None):
    if vendor == "rockchip":
        return RkUsb(bin_dir)
    if vendor == "allwinner":
        return AwUsb(bin_dir)
    if vendor == "amlogic":
        return AmlUsb(bin_dir)
    raise UsbError("不支持的芯片厂商：%s" % vendor)


def auto_backend(bin_dir=None):
    """先试晶晨（update.exe），再按 VID 认瑞芯微 / 全志。"""
    try:
        a = AmlUsb(bin_dir)
        if a.scan()["connected"]:
            return a
    except Exception:
        pass
    det = detect()
    for d in det.get("devices", []):
        v = d.get("vendor")
        if v in ("rockchip", "allwinner"):
            try:
                b = backend_for(v, bin_dir)
                if b.scan()["connected"]:
                    return b
            except Exception:
                continue
    try:
        return AmlUsb(bin_dir)
    except Exception:
        return RkUsb(bin_dir)