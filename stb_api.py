#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
全能机顶盒备份工具（v4.3.0）—— 智能体可调用版

原工具是 Nuitka + PyQt6 打包的 Windows GUI，内部靠 adb 完成全部读写；
本文件把它的功能重做成「命令行 + JSON 输出」，任何智能体/脚本都能直接调用。

设计约束：
  * 只用标准库，不依赖 PyQt6；
  * 所有命令统一返回 JSON：{"ok": true, ...} / {"ok": false, "error": "..."}；
  * 长任务（备份）通过 stderr 吐进度，stdout 只在结束时输出一行 JSON；
  * 不做任何原工具没有的动作。

子命令与原工具功能对应关系见 README.md。
"""

import argparse
import gzip
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

try:
    from winutil import hidden_kw
except Exception:  # 非 Windows / 独立运行兜底
    def hidden_kw():
        return {}

VERSION = "1.0.0"
DEFAULT_PORT = 5555
COMMON_ROLES = [
    # 「常用」按角色匹配，不做芯片白名单：各家分区名不同，命中什么勾什么
    # 顺序＝优先级；同角色内先命中先算，避免 system 和 super 同时勾上
    ("bootloader", ("bootloader", "uboot", "u-boot", "preloader", "miniloader",
                    "sbl", "xbl", "lk", "fastboot", "fsbl")),
    ("boot", ("boot", "kernel", "bootimg")),
    ("recovery", ("recovery",)),
    ("dtbo", ("dtbo", "dtb", "odmdtbo")),
    ("env", ("env", "uboot-env", "ubootenv", "uboot_env")),
    ("vbmeta", ("vbmeta",)),
    ("misc", ("misc",)),
    ("system", ("system", "super", "system_ext")),
    ("vendor", ("vendor",)),
    ("product", ("product", "odm")),
]
# 兼容旧接口：展开后的同义词集合（判断仍走 pick_common，避免 super 被误当 system）
COMMON_PARTS = sorted({n for _, names in COMMON_ROLES for n in names})

_SLOT_SUFFIX = ("_a", "_b", "_slot0", "_slot1", "-a", "-b")

# 各通道「多久没数据就判定卡死」的秒数，集中在这里便于自测时调小
READ_STALL_SEC = 120       # 流式读取：超过这么久没有新数据就中断
PROC_WAIT_SEC = 30         # 数据读完后，adb 进程还不退出就强杀

# 备份取消信号：GUI 点「停止」时置位，备份循环在每个分区/每个传输块之间检查，
# 不再傻等全部分区跑完（旧版只在界面设标志，底层完全感知不到，「停止」形同虚设）
_CANCEL = threading.Event()


def request_cancel():
    _CANCEL.set()


def clear_cancel():
    _CANCEL.clear()


def _check_cancel():
    if _CANCEL.is_set():
        raise Cancelled("已停止")


def _base_part_name(name):
    n = (name or "").lower().strip()
    for suf in _SLOT_SUFFIX:
        if n.endswith(suf) and len(n) > len(suf):
            return n[: -len(suf)]
    return n


def pick_common(parts):
    """挑出「常用」分区：Amlogic / 瑞芯微 / 全志 / 海思 / MTK 通用。

    保证救砖必需项：引导（bootloader/uboot/preloader/lk）、内核（boot）、
    校验（vbmeta）、设备树（dtbo/dtb）、启动环境（env）、系统三件套
    （system、vendor、product）。一个角色都没命中时退化到「小分区」兜底。"""
    base = {}
    for p in parts:
        base.setdefault(_base_part_name(p["name"]), []).append(p["name"])
    picked = []
    for _role, cands in COMMON_ROLES:
        for cand in cands:
            hits = base.get(cand)
            if hits:
                # A/B 双槽：只取当前槽（优先 _a），不然整个系统要备两份
                if len(hits) > 1:
                    hits = sorted(hits, key=lambda x: (0 if x.lower().endswith(("_a", "-a")) else 1, x))
                    hits = hits[:1]
                picked.extend(hits)
                break
    if len(picked) < 3:
        # 未知芯片：名字对不上，就按「小分区、剔除用户数据」兜底
        skip = {"data", "userdata", "cache", "reserved", "metadata",
                "mmcblk0boot0", "mmcblk0boot1", "mmcblk0rpmb"}
        for p in parts:
            n = _base_part_name(p["name"])
            if n in skip or n.startswith("mmcblk0p"):
                continue
            if p.get("size") and p["size"] <= (512 << 20):
                picked.append(p["name"])
    # 兜底仍没凑够体积：补上最大的非用户数据分区，保证系统能救回来
    chosen = set(picked)
    got = sum(p.get("size") or 0 for p in parts if p["name"] in chosen)
    if got < (500 << 20):
        skip = {"data", "userdata", "cache", "reserved", "metadata",
                "mmcblk0boot0", "mmcblk0boot1", "mmcblk0rpmb"}
        rest = [p for p in parts
                if p["name"] not in chosen and _base_part_name(p["name"]) not in skip
                and not _base_part_name(p["name"]).startswith("mmcblk0p")
                and (p.get("size") or 0) > 0]
        if rest:
            picked.append(max(rest, key=lambda p: p["size"])["name"])
    return set(picked)
BY_NAME_DIRS = [
    "/dev/block/by-name",
    "/dev/block/platform/mstar_mci.0/by-name",
    "/dev/block/rknand_by-name",
]


# --------------------------------------------------------------------------
# 基础设施
# --------------------------------------------------------------------------
class ApiError(Exception):
    """可控错误，直接转成 JSON 的 error 字段"""


class Cancelled(ApiError):
    """用户主动停止，不算备份失败"""


def find_adb(explicit=None):
    """找 adb：显式传入 > 环境变量 > PATH > 常见安装位置"""
    for cand in (explicit, os.environ.get("STB_ADB"),
                 shutil.which("adb"),
                 r"C:\ProgramData\chocolatey\bin\adb.exe",
                 r"C:\Android\platform-tools\adb.exe"):
        if cand and os.path.isfile(cand):
            return cand
    raise ApiError("找不到 adb，请用 --adb 指定路径，或把 platform-tools 加入 PATH")


class Adb(object):
    def __init__(self, adb_path=None, serial=None):
        self.adb = find_adb(adb_path)
        self.serial = serial

    def base(self):
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def run(self, args, timeout=60, text=True):
        try:
            p = subprocess.run(self.base() + args, capture_output=True,
                               timeout=timeout, text=text,
                               encoding="utf-8" if text else None,
                               errors="replace" if text else None,
                               **hidden_kw())
        except subprocess.TimeoutExpired:
            raise ApiError("adb 超时：%s" % " ".join(args))
        out = p.stdout or ""
        err = p.stderr or ""
        return {"code": p.returncode, "stdout": out, "stderr": err}

    def shell(self, cmdline, timeout=60):
        return self.run(["shell", cmdline], timeout=timeout)

    def sh(self, cmdline, timeout=60):
        """执行 shell 并直接返回去空白后的 stdout，失败抛错"""
        r = self.shell(cmdline, timeout=timeout)
        if r["code"] != 0 and not r["stdout"].strip():
            raise ApiError("命令失败：%s (%s)" % (cmdline, (r["stderr"] or "").strip()))
        return r["stdout"]

    def exec_out(self, cmdline, timeout=None):
        """返回 subprocess.Popen，stdout 是二进制裸流（大文件备份用）"""
        try:
            return subprocess.Popen(self.base() + ["exec-out", cmdline],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    **hidden_kw())
        except FileNotFoundError:
            raise ApiError("adb 无法执行：%s" % self.adb)


def log_progress(msg, quiet=False):
    if not quiet:
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
        sys.stderr.flush()


# --------------------------------------------------------------------------
# 多链路：有线 / WiFi / USB 三条 ADB 通道可以同时跑，带宽叠加
# --------------------------------------------------------------------------
def adb_serials(adb_path=None):
    """adb devices 里状态为 device 的串号"""
    exe = find_adb(adb_path)
    try:
        p = subprocess.run([exe, "devices"], capture_output=True, text=True, **hidden_kw())
    except FileNotFoundError:
        return []
    out = []
    for line in (p.stdout or "").splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 2 and cols[1] == "device":
            out.append(cols[0])
    return out


def link_ready(adb_path, serial, timeout=15):
    """这条链路现在能不能用（连得上且状态是 device）"""
    exe = find_adb(adb_path)
    if ":" in serial:
        try:
            subprocess.run([exe, "connect", serial], capture_output=True,
                           text=True, timeout=timeout, **hidden_kw())
        except Exception:
            pass
    try:
        p = subprocess.run([exe, "-s", serial, "get-state"], capture_output=True,
                           text=True, timeout=timeout, **hidden_kw())
    except Exception:
        return False
    return "device" in (p.stdout or "")


def device_links(adb):
    """探测这台盒子可用的 ADB 链路：[{kind: eth/wifi/usb, ip, serial}]"""
    ips = {}
    for iface, kind in (("eth0", "eth"), ("wlan0", "wifi")):
        try:
            out = adb.sh("ip -4 addr show %s 2>/dev/null | grep inet" % iface, timeout=15)
        except ApiError:
            out = ""
        m = re.search(r"inet ([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", out or "")
        if m:
            ips[kind] = m.group(1)
    links = []
    for kind in ("eth", "wifi"):
        ip = ips.get(kind)
        if ip:
            links.append({"kind": kind, "ip": ip, "serial": "%s:5555" % ip})
    for s in adb_serials(adb.adb):
        # 其它 adb 设备（模拟器 / 电脑上插的手机）不是这台盒子的链路，不能拿来叠加
        if ":" not in s and not s.startswith("emulator-"):
            links.append({"kind": "usb", "ip": None, "serial": s})
    return links


def resolve_links(adb, link_mode="auto", explicit=None):
    """按界面选择解析出这次要用的链路：auto/dual 用全部可用，eth/wifi/usb 只用其一"""
    if explicit:
        if isinstance(explicit, str):
            explicit = [x.strip() for x in explicit.split(",") if x.strip()]
        return list(dict.fromkeys(explicit))
    mode = (link_mode or "auto").lower()
    if mode == "single":
        return [adb.serial] if adb.serial else []
    try:
        found = device_links(adb)
    except Exception:
        found = []
    if mode in ("eth", "wifi", "usb"):
        found = [l for l in found if l["kind"] == mode]
    links = []
    for l in found:
        s = l["serial"]
        if s in links:
            continue
        if link_ready(adb.adb, s):
            links.append(s)
    if mode in ("auto", "dual"):
        head = [adb.serial] if adb.serial else []
        return list(dict.fromkeys(head + links)) or ([adb.serial] if adb.serial else [])
    return links or ([adb.serial] if adb.serial else [])


# 进度回调：GUI 用它画底部进度条，命令行与 MCP 不设置就完全没影响
_BYTES_HOOK = None


def set_bytes_hook(fn):
    """fn(partition_name, done_bytes, total_bytes)，在备份线程里被调用。"""
    global _BYTES_HOOK
    _BYTES_HOOK = fn


def _emit_bytes(name, done, total):
    if _BYTES_HOOK:
        try:
            _BYTES_HOOK(name, int(done or 0), int(total or 0))
        except Exception:
            pass


def human(n):
    try:
        n = float(n)
    except Exception:
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f%s" % (n, unit)) if unit == "B" else ("%.2f%s" % (n, unit))
        n /= 1024.0


def ensure_dir(path):
    if not path:
        raise ApiError("缺少输出目录")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        raise ApiError("无法创建目录 %s：%s" % (path, e))
    return os.path.abspath(path)


# --------------------------------------------------------------------------
# 设备 & 连接
# --------------------------------------------------------------------------
def cmd_devices(adb, args):
    """检测设备（对应：检测设备 / 检测USB调试设备）"""
    r = adb.run(["devices", "-l"])
    if r["code"] != 0:
        raise ApiError((r["stderr"] or "").strip() or "adb devices 失败")
    devices = []
    for line in r["stdout"].splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        entry = {"serial": parts[0], "state": parts[1] if len(parts) > 1 else "unknown"}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                entry[k] = v
        devices.append(entry)
    return {"ok": True, "count": len(devices), "devices": devices}


def cmd_connect(adb, args):
    """网络连接（对应：网络连接 / 自动连接）"""
    ip = args.get("ip") or ""
    port = str(args.get("port") or DEFAULT_PORT)
    if not ip:
        raise ApiError("请输入IP地址")
    if ":" in ip:
        ip, port = ip.rsplit(":", 1)
    target = "%s:%s" % (ip, port)
    start = time.time()
    # 上一次留下的离线记录会让 connect 一直干等，先把这个串号清掉
    try:
        r0 = adb.run(["devices"], timeout=8)
        for line in (r0["stdout"] or "").splitlines():
            cols = line.split()
            if len(cols) >= 2 and cols[0] == target and cols[1] != "device":
                adb.run(["disconnect", target], timeout=8)
    except ApiError:
        pass
    try:
        r = adb.run(["connect", target], timeout=20)
    except ApiError:
        raise ApiError("连接 %s 超时：盒子是否开机、IP 是否还是 %s、电脑与盒子是否同一网段"
                       % (target, ip))
    text = (r["stdout"] + r["stderr"]).strip()
    ok = ("connected to" in text) or ("already connected" in text)
    if not ok:
        low = text.lower()
        if "refused" in low:
            raise ApiError("连接被拒绝：设备在线但没开 ADB 调试，或端口不是 %s" % port)
        if "timed out" in low or "unable" in low or "failed" in low:
            raise ApiError("连接不上 %s：盒子关机 / IP 变了 / 不在同一网段" % target)
        raise ApiError(text or "连接失败")
    return {"ok": True, "target": target, "message": text,
            "elapsed": round(time.time() - start, 2)}


def cmd_disconnect(adb, args):
    ip = args.get("ip")
    cmd = ["disconnect"] + ([ip] if ip else [])
    r = adb.run(cmd)
    return {"ok": r["code"] == 0, "message": (r["stdout"] + r["stderr"]).strip()}


def cmd_scan_lan(adb, args):
    """局域网扫描 5555 端口（对应：扫描局域网设备）"""
    subnet = args.get("subnet")
    port = int(args.get("port") or DEFAULT_PORT)
    timeout = float(args.get("timeout") or 0.35)
    if not subnet:
        ip = socket.gethostbyname(socket.gethostname())
        if not ip or ip.startswith("127."):
            raise ApiError("无法确定本机网段，请用 --subnet 指定，如 192.168.1.0/24")
        subnet = ip.rsplit(".", 1)[0] + ".0/24"
    prefix = subnet.split("/")[0].rsplit(".", 1)[0]
    found, lock = [], threading.Lock()

    def probe(host):
        s = socket.socket()
        s.settimeout(timeout)
        try:
            if s.connect_ex((".".join([prefix, str(host)]), port)) == 0:
                with lock:
                    found.append("%s.%d:%d" % (prefix, host, port))
        finally:
            s.close()

    threads = [threading.Thread(target=probe, args=(i,)) for i in range(1, 255)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    found.sort(key=lambda x: int(x.split(".")[-1].split(":")[0]))
    return {"ok": True, "subnet": subnet, "port": port,
            "count": len(found), "candidates": found}


CHIP_MAP = [
    (r"^(hi\d|higmac|histb|hi3)", "HiSilicon"),
    (r"^(s905|s912|s922|a311d|amlogic|gxl|g12)", "Amlogic"),
    (r"^(rk\d|rockchip|rk3)", "Rockchip"),
    (r"^(sun\d|allwinner)", "Allwinner"),
    (r"^(msm|sdm|sm\d|qcom|kona|gracelte)", "Qcom"),
    (r"^(mt\d|mediatek)", "MediaTek"),
    (r"^(mstar|msd)", "MStar"),
]

# SoC 型号：几个平台把型号直接写在属性或 /proc 里，按正则抓出来
SOC_RE = re.compile(
    r"(S905[A-Z0-9]*|S912|S922[A-Z]*|A311D"          # Amlogic
    r"|RK\d{3,4}[A-Z]*"                              # Rockchip（RK3128/RK3328/RK3566/RK3588/RK1808）
    r"|MT\d{4}[A-Z]*"                                # MediaTek（MT8695 等）
    r"|MSD\d+[A-Z]*"                                 # MStar
    r"|Hi37[0-9]{2}[A-Z0-9]*)", re.I)                # HiSilicon

# 全志只暴露平台 ID（sun50iw6），型号得靠 ID 反推；表里没有的原样显示，不猜
SUN_RE = re.compile(r"(sun\d+i?w\d+)", re.I)
SUN_MODELS = {
    "sun4i": "A10", "sun5i": "A13", "sun6i": "A31", "sun7i": "A20",
    "sun8iw5": "A33", "sun8iw6": "A83T", "sun8iw7": "H3",
    "sun50iw1": "A64", "sun50iw2": "H5", "sun50iw6": "H6",
    "sun50iw9": "H616/H618", "sun50iw10": "A100",
    "sun55iw3": "T527", "sun20iw1": "D1",
}


def _detect_soc(texts):
    """从一串候选文本里抓 SoC 型号；直接命中的优先，全志平台 ID 兜底"""
    for txt in texts:
        m = SOC_RE.search(txt or "")
        if m:
            v = m.group(1)
            # 海思型号本身大小写规范（Hi3798MV300），其余统一大写（s905l3a -> S905L3A）
            return v if v[:2].lower() == "hi" else v.upper()
    for txt in texts:
        m = SUN_RE.search(txt or "")
        if m:
            sid = m.group(1).lower()
            return SUN_MODELS.get(sid, m.group(1))
    return ""


def _chip_name(hardware, soc, brand):
    """把 ro.hardware / SoC / 品牌归一成厂商名（HiSilicon / Amlogic / ...）"""
    for src in (hardware, soc, brand):
        s = (src or "").strip().lower()
        if not s:
            continue
        for pat, name in CHIP_MAP:
            if re.match(pat, s):
                return name
    base = (hardware or soc or brand or "").strip()
    return base.title() if base else ""


def cmd_info(adb, args):
    """设备信息 + 芯片 + EMMC 容量（对应：设备信息 / 检测芯片 / 获取EMMC大小）"""
    props = ["ro.product.model", "ro.product.brand", "ro.product.manufacturer",
             "ro.product.device", "ro.build.version.release",
             "ro.build.version.sdk", "ro.board.platform", "ro.product.board", "ro.hardware"]
    # 逐项带键输出：老盒子（4.4）里有的属性为空，按行号对齐会把值串位
    cmd = "; ".join('echo "%s=$(getprop %s)"' % (p, p) for p in props)
    raw = adb.sh(cmd)
    info = dict.fromkeys(props, "")
    for line in raw.splitlines():
        line = line.strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() in info:
            info[k.strip()] = v.strip()

    out = {
        "ok": True,
        "model": info["ro.product.model"],
        "brand": info["ro.product.manufacturer"] or info["ro.product.brand"],
        "android": info["ro.build.version.release"],
        "sdk": info["ro.build.version.sdk"],
        "platform": info["ro.board.platform"] or info["ro.product.board"],
        "hardware": info["ro.hardware"],
    }

    # SoC 型号（如 S905L3A）：海思把型号放在 ro.product.device（Hi3798MV300），
    # Amlogic 常见放在 ro.board.platform（S905L3A），全志只有平台 ID（sun50iw6），
    # 所以属性优先、/proc 兜底
    texts = [info["ro.product.device"], info["ro.board.platform"],
             info["ro.product.board"], info["ro.hardware"]]
    for probe in ("cat /proc/msp/sys", "cat /proc/device-tree/compatible",
                  "cat /proc/cpuinfo"):
        try:
            texts.append(adb.sh(probe, timeout=15))
        except ApiError:
            continue
    soc = _detect_soc(texts)
    out["soc"] = soc
    # 芯片厂商（样品显示 Amlogic）：优先 ro.hardware，其次品牌
    out["chip"] = _chip_name(info["ro.hardware"], soc, info["ro.product.brand"])
    if not out["platform"]:
        out["platform"] = soc

    # EMMC 容量（对应 blockdev --getsize64 /dev/block/mmcblk0）
    emmc = None
    try:
        size = adb.sh("blockdev --getsize64 /dev/block/mmcblk0 2>/dev/null").strip()
        if size.isdigit():
            emmc = int(size)
    except ApiError:
        pass
    if not emmc:
        try:
            parts = adb.sh("cat /proc/partitions")
            for line in parts.splitlines():
                cols = line.split()
                if len(cols) == 4 and cols[3] == "mmcblk0":
                    emmc = int(cols[2]) * 1024
                    break
        except ApiError:
            pass
    out["emmc_bytes"] = emmc
    out["emmc_size"] = human(emmc) if emmc else None

    # root 权限探测（分区备份必须）
    try:
        uid = adb.sh("id").strip()
        out["shell_id"] = uid
        out["root"] = "uid=0" in uid
    except ApiError:
        out["root"] = None
    return out


# --------------------------------------------------------------------------
# 分区表
# --------------------------------------------------------------------------
def _parse_proc_partitions(text):
    """解析 /proc/partitions：name -> bytes（#blocks 单位是 1KiB）"""
    sizes = {}
    for line in text.splitlines():
        cols = line.split()
        if len(cols) == 4 and cols[3].startswith("mmcblk0"):
            try:
                sizes[cols[3]] = int(cols[2]) * 1024
            except ValueError:
                pass
    return sizes


def _list_by_name(adb):
    """读 by-name 目录（含 /dev/block/platform/*/by-name 通配）：name -> target"""
    dirs = list(BY_NAME_DIRS) + ["/dev/block/platform/*/by-name"]
    for d in dirs:
        r = adb.shell("ls -l %s 2>/dev/null" % d)
        if r["code"] != 0 or not r["stdout"].strip():
            continue
        items = []
        for line in r["stdout"].splitlines():
            line = line.strip()
            if not line or line.lower().startswith("total"):
                continue
            if "->" in line:
                # 各种 ls -l 格式都统一按 "->" 切开：左边最后一个词是名字
                left, right = line.split("->", 1)
                name = left.split()[-1] if left.split() else ""
                items.append((name, right.strip()))
            else:
                cols = line.split()
                if len(cols) >= 2:
                    items.append((cols[-1], ""))
        if items:
            return d, items

    # 兜底二：/dev/block 下的分区别名软链（target -> mmcblk0pN）
    r = adb.shell("ls -l /dev/block 2>/dev/null")
    if r["code"] == 0:
        items = []
        for line in r["stdout"].splitlines():
            m = re.search(r"(\S+)\s*->\s*(\S*mmcblk\d+p\d+)$", line.strip())
            if m:
                items.append((m.group(1), m.group(2)))
        if items:
            return "/dev/block", items
    return None, []


def collect_partitions(adb):
    """完整分区表：by-name 名字 + 链接目标 + 大小"""
    bydir, items = _list_by_name(adb)
    sizes = {}
    try:
        sizes = _parse_proc_partitions(adb.sh("cat /proc/partitions"))
    except ApiError:
        pass

    parts = []
    # 一次性批量取大小（避免每个分区一次 adb 往返）
    bulk = {}
    if items and bydir:
        try:
            r = adb.shell(
                "cd %s 2>/dev/null && for f in %s; do echo \"$f $(blockdev --getsize64 $f 2>/dev/null)\"; done"
                % (bydir, " ".join(n for n, _ in items)), timeout=60)
            for line in r["stdout"].splitlines():
                cols = line.split()
                if len(cols) == 2 and cols[1].isdigit():
                    bulk[cols[0]] = int(cols[1])
        except ApiError:
            bulk = {}

    for name, target in items:
        node = os.path.basename(target) if target else ""
        size = bulk.get(name) or sizes.get(node)
        if size is None and target:
            try:
                s = adb.sh("blockdev --getsize64 %s 2>/dev/null" % target, timeout=15).strip()
                size = int(s) if s.isdigit() else None
            except ApiError:
                size = None
            if size is None and node:
                size = sizes.get(node)
        parts.append({
            "name": name,
            "path": target or "",
            "size": size,
            "size_human": human(size) if size else None,
            "common": name in COMMON_PARTS,
        })

    # 追加 eMMC 特殊区块（boot0 / boot1 / rpmb），与原工具 25 项一致
    if parts:
        have = set(p["name"] for p in parts)
        extra = []
        for node in ("mmcblk0boot0", "mmcblk0boot1", "mmcblk0rpmb"):
            if node in have or node not in sizes:
                continue
            extra.append({"name": node, "path": "/dev/block/" + node,
                          "size": sizes.get(node),
                          "size_human": human(sizes.get(node)) if sizes.get(node) else None,
                          "common": False, "raw": True})
        parts.extend(extra)

    if not parts:
        # 兜底：没有 by-name 目录时，按 /proc/partitions 的 mmcblk0p* 列出来
        for node, size in sorted(sizes.items()):
            if node == "mmcblk0":
                continue
            parts.append({"name": node, "path": "/dev/block/" + node, "size": size,
                          "size_human": human(size), "common": False})
    _cs = pick_common(parts)
    for p in parts:
        p["common"] = p["name"] in _cs

    note = ""
    if not parts:
        rooted = False
        try:
            rooted = "uid=0" in (adb.sh("id") or "")
        except ApiError:
            pass
        if not bydir:
            note = ("这台设备上没有 /dev/block/by-name 目录（不是机顶盒的分区命名方式），"
                    "读不到分区属正常，请确认连的是机顶盒而不是手机")
        elif not rooted:
            note = "设备未 root，当前是 shell 用户，没有权限读块设备；先点「获取 root」再刷新"
        else:
            note = "有 by-name 目录但读不到分区内容，请把日志发到反馈群排查"

    bootargs = ""
    try:
        bootargs = adb.sh("cat /proc/cmdline").strip()
    except ApiError:
        pass

    return {"ok": True, "by_name_dir": bydir, "count": len(parts),
            "partitions": parts, "note": note,
            "total_size": sum(p["size"] or 0 for p in parts),
            "bootargs": bootargs}


def cmd_partitions(adb, args):
    """分区列表（对应：分区列表 / 扫描分区 / 刷新）"""
    res = collect_partitions(adb)
    if args.get("common_only"):
        res["partitions"] = [p for p in res["partitions"] if p["common"]]
        res["count"] = len(res["partitions"])
    return res


# --------------------------------------------------------------------------
# 备份
# --------------------------------------------------------------------------
def _resolve_partition(adb, name):
    """名字或路径 -> (设备路径, 大小)"""
    if name.startswith("/dev/"):
        size = None
        try:
            s = adb.sh("blockdev --getsize64 %s 2>/dev/null" % name, timeout=15).strip()
            size = int(s) if s.isdigit() else None
        except ApiError:
            size = None
        return name, size
    table = collect_partitions(adb)
    for p in table["partitions"]:
        if p["name"] == name:
            path = p["path"] or "/dev/block/by-name/" + name
            return path, p["size"]
    raise ApiError("分区不存在：%s（先跑 partitions 看列表）" % name)


def _open_sink(path, use_gzip):
    if use_gzip:
        return gzip.open(path, "wb", compresslevel=1)   # 对齐原工具的 gzip -1
    return open(path, "wb")


# exec-out 走 adb shell 的管道，单流只有 3~4MB/s；adb pull 用 SYNC 协议，同样的
# WiFi 下能到 9~10MB/s。所以优先「设备端 dd 到临时目录 + adb pull 分片拉取」，
# 分片是为了不把设备的 /data 写满（data 分区可能十几 GB）。
_PULL_SLICE = 192 << 20
_DEV_TMP = "/data/local/tmp"


def _dev_free_bytes(adb, path="/data"):
    """设备端剩余空间（字节），取不到返回 None"""
    try:
        out = adb.sh("df -k %s 2>/dev/null" % path, timeout=20)
    except ApiError:
        return None
    for line in reversed(out.splitlines()):
        cols = line.split()
        if len(cols) >= 4 and cols[3].isdigit():
            return int(cols[3]) * 1024
    return None


def _pull_direct(adb, dev, size, local_raw, name, quiet, base=0.0, span=0.7):
    """直接 adb pull 块设备：不写设备存储，能跑满链路（实测 100M 网口 10.3MB/s）

    进度取自 adb 自己的百分比输出：adb 会先把本地文件按全长预分配，
    看文件大小会瞬间变成 100%，进度条就再也不动了。
    """
    if not hasattr(adb, "base"):
        raise ApiError("当前通道不支持 adb pull")
    if os.path.exists(local_raw):
        try:
            os.remove(local_raw)
        except Exception:
            pass
    proc = subprocess.Popen(adb.base() + ["pull", dev, local_raw],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            **hidden_kw())
    state = {"pct": 0.0, "tail": b"", "by_size": True, "first_ts": None}

    def _watch():
        rest = b""
        try:
            while True:
                chunk = proc.stdout.read(256)
                if not chunk:
                    break
                rest += chunk
                parts = rest.replace(b"\r", b"\n").split(b"\n")
                rest = parts[-1]
                state["tail"] = rest
                for line in parts[:-1]:
                    m = (re.search(rb"\[\s*(\d+)\s*%\]", line)
                         or re.search(rb"\(\s*(\d+)\s*%\)", line))
                    if m:
                        v = float(m.group(1))
                        if v > state["pct"]:
                            state["pct"] = v
                            if size:
                                _emit_bytes(name, size * (base + span * v / 100.0), size)
        except Exception:
            pass

    th = threading.Thread(target=_watch, daemon=True)
    th.start()
    # 看门狗：老机器（如海思 4.4）上 adb pull 块设备偶尔会挂着不动，
    # 既不报错也不传数据，必须自己判定“长时间零增长”后掐掉换通道
    stall_limit = 60
    last_sig = None
    last_move = time.time()
    while proc.poll() is None:
        time.sleep(0.5)
        try:
            cur = os.path.getsize(local_raw) if os.path.exists(local_raw) else 0
        except OSError:
            cur = 0
        # 块设备的 pull 不输出百分比（实测只在结束时给一行汇总），
        # 光等 adb 的百分比会让进度条一直停在 0，这里改用已落地字节数推进。
        if size and cur and state["by_size"]:
            if state["first_ts"] is None:
                state["first_ts"] = time.time()
            elif cur >= size * 0.98 and time.time() - state["first_ts"] < 1.5:
                state["by_size"] = False   # 新 adb 会预分配到全长，文件大小不可信
            else:
                _emit_bytes(name, size * (base + span * cur / float(size)), size)
        sig = (cur, state["pct"], state["tail"][-40:])
        if sig != last_sig:
            last_sig = sig
            last_move = time.time()
        elif time.time() - last_move > stall_limit:
            try:
                proc.kill()
            except Exception:
                pass
            raise ApiError("直拉 %d 秒没有进度（%s 已读出 %s），已中断" % (
                stall_limit, name, human(cur)))
    th.join(timeout=5)
    msg = state["tail"].decode("utf-8", "replace").strip()
    got = os.path.getsize(local_raw) if os.path.exists(local_raw) else 0
    if proc.returncode != 0 or not got:
        raise ApiError(msg.splitlines()[-1] if msg else "没有取到数据")
    if size:
        _emit_bytes(name, size * (base + span), size)
    return got


def _raw_to_sink(raw, sink, hasher, head_box, size, name, quiet, base=0.0, span=1.0):
    """把 pull 下来的原始镜像读入 sink（顺便算 MD5、取前 64 字节做防呆）"""
    total = 0
    t0 = time.time()
    last = 0
    with open(raw, "rb") as f:
        while True:
            buf = f.read(4 << 20)
            if not buf:
                break
            if size and total + len(buf) > size:
                buf = buf[:size - total]
            if not buf:
                break
            sink.write(buf)
            hasher.update(buf)
            total += len(buf)
            if not head_box[0]:
                head_box[0] = buf[:64]
            now = time.time()
            if now - last > 0.3:
                last = now
                _emit_bytes(name,
                            size * (base + span * total / float(size)) if size else total,
                            size)
                log_progress("%s 写入 %s / %s  %s/s" % (
                    name, human(total), human(size), human(total / max(now - t0, 0.001)) + "B"),
                    quiet)
    _emit_bytes(name, size * (base + span) if size else total, size)
    return total


def _pull_range(adb, dev, start, length, local_path, name, quiet, state=None):
    """读设备上 [start, start+length) 这一段到本地文件（分片 dd + pull），
    供多链路分段并发：每条链路只负责一段，段内顺序拉，段间并行。"""
    if not hasattr(adb, "base"):
        raise ApiError("当前通道不支持 adb pull")
    bs = 4 << 20
    free = _dev_free_bytes(adb)
    per = max(1, _PULL_SLICE // bs)
    if free:
        per = max(1, min(per, int(free * 0.4) // bs))
    total = 0
    tmp_local = local_path + ".slice"
    dev_tmp = "%s/.stb_r_%s_%d.img" % (_DEV_TMP, name, start)
    with open(local_path, "wb") as f:
        while total < length:
            cnt = min(per, (length - total + bs - 1) // bs)
            try:
                adb.sh("dd if=%s of=%s bs=%d skip=%d count=%d 2>/dev/null"
                       % (dev, dev_tmp, bs, (start + total) // bs, cnt), timeout=3600)
                if os.path.exists(tmp_local):
                    try:
                        os.remove(tmp_local)
                    except Exception:
                        pass
                p = subprocess.run(adb.base() + ["pull", dev_tmp, tmp_local],
                                   capture_output=True, text=True, **hidden_kw())
                got = os.path.getsize(tmp_local) if os.path.exists(tmp_local) else 0
                if not got:
                    msg = (p.stderr or p.stdout or "").strip()
                    raise ApiError(msg.splitlines()[-1] if msg else "没有取到数据")
                with open(tmp_local, "rb") as src:
                    while True:
                        buf = src.read(4 << 20)
                        if not buf:
                            break
                        take = buf[:length - total]
                        if not take:
                            break
                        f.write(take)
                        total += len(take)
                        if state is not None:
                            state["total"] = state.get("total", 0) + len(take)
            finally:
                try:
                    adb.shell("rm -f %s" % dev_tmp, timeout=120)
                except Exception:
                    pass
            if os.path.exists(tmp_local):
                try:
                    os.remove(tmp_local)
                except Exception:
                    pass
    return total


def _pull_partition(adb, dev, size, sink, hasher, head_box, name, local_tmp,
                    quiet, state):
    """设备端 dd 分片到临时目录，再 adb pull 回来写进 sink。
    拉取第 N 片的同时后台 dd 第 N+1 片，把 eMMC 写入和网络传输重叠起来。
    state["total"] 记录已写入字节数，调用方据此决定失败后能否退回 exec-out。"""
    if not hasattr(adb, "base"):
        raise ApiError("当前通道不支持 adb pull")
    free = _dev_free_bytes(adb)
    if free is not None and free < (32 << 20):
        raise ApiError("设备临时空间不足（剩余 %s）" % human(free))
    slice_b = _PULL_SLICE
    if free:
        slice_b = min(slice_b, max(16 << 20, int(free * 0.4)))
    bs = 4 << 20
    per_slice = max(1, slice_b // bs)
    total = 0
    t0 = time.time()
    last = 0
    slices = []          # [(序号, 起始块, 块数)]
    if size:
        n_slices = (size + per_slice * bs - 1) // (per_slice * bs)
        for i in range(n_slices):
            skip = i * per_slice
            cnt = min(per_slice, (size - skip * bs + bs - 1) // bs)
            slices.append((i, skip, cnt))
    else:
        slices = [(0, 0, per_slice)]

    def dev_name(i):
        return "%s/.stb_%s_%d.img" % (_DEV_TMP, name, i)

    def start_dd(i, skip_blocks, cnt):
        cmd = "dd if=%s of=%s bs=%d skip=%d count=%d 2>/dev/null" % (
            dev, dev_name(i), bs, skip_blocks, cnt)
        return adb.exec_out(cmd)

    pending = {}
    try:
        if slices:
            pending[slices[0][0]] = start_dd(*slices[0])
        for pos_i, (i, skip_blocks, cnt) in enumerate(slices):
            proc = pending.pop(i, None)
            if proc is not None:
                try:
                    proc.wait(timeout=600)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise ApiError("%s 设备端 dd 超时（600 秒）" % name)
            # 提前发起下一片：网络传当前片时，设备同时在写下一片
            if pos_i + 1 < len(slices):
                nxt = slices[pos_i + 1]
                pending[nxt[0]] = start_dd(*nxt)
            if size and total >= size:
                break
            expect = cnt * bs
            if size:
                expect = min(expect, size - total)
            tmp_local = "%s.%d" % (local_tmp, i)
            if os.path.exists(tmp_local):
                try:
                    os.remove(tmp_local)
                except Exception:
                    pass
            try:
                p = subprocess.run(adb.base() + ["pull", dev_name(i), tmp_local],
                                   capture_output=True, text=True, timeout=600,
                                   **hidden_kw())
            except subprocess.TimeoutExpired:
                raise ApiError("%s 分片拉取超时（600 秒）" % name)
            got = os.path.getsize(tmp_local) if os.path.exists(tmp_local) else 0
            if not got:
                msg = (p.stderr or p.stdout or "").strip()
                raise ApiError("%s 读取失败：%s" % (
                    name, msg.splitlines()[-1] if msg else "设备端没有返回数据"))
            with open(tmp_local, "rb") as f:
                while True:
                    buf = f.read(4 << 20)
                    if not buf:
                        break
                    if size and total + len(buf) > size:
                        buf = buf[:size - total]
                    if not buf:
                        break
                    sink.write(buf)
                    hasher.update(buf)
                    total += len(buf)
                    state["total"] = total
                    if not head_box[0]:
                        head_box[0] = buf[:64]
                    now = time.time()
                    if now - last > 0.3:
                        last = now
                        _emit_bytes(name, total, size)
                        log_progress("%s %s / %s  %s/s" % (
                            name, human(total), human(size) if size else "?",
                            human(total / max(now - t0, 0.001)) + "B"), quiet)
            try:
                os.remove(tmp_local)
            except Exception:
                pass
            adb.shell("rm -f %s" % dev_name(i), timeout=120)
            _emit_bytes(name, total, size)
            if got < expect:
                break
    finally:
        for proc in pending.values():
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        try:
            adb.shell("rm -f %s/.stb_%s_*.img %s" % (_DEV_TMP, name, dev_name(0)), timeout=180)
        except Exception:
            pass
    return total


def _stream_exec_out(adb, dev, size, sink, hasher, head_box, name, bs, quiet):
    """exec-out 边收边写（兼容通道，速度受 adb 管道限制）"""
    # 2>/dev/null 必须加：toybox dd 会把 "N+0 records in/out" 统计写到 stderr，
    # 一旦被合并进 stdout 就会追加到镜像尾部，导致 MD5 对不上
    proc = adb.exec_out("dd if=%s bs=%s 2>/dev/null" % (dev, bs))
    done = 0
    last = 0
    started = time.time()
    # 读线程 + 队列：设备端卡住时 read 会一直阻塞，必须能自己超时退出
    q = queue.Queue(maxsize=64)

    def _reader():
        try:
            while True:
                b = proc.stdout.read(1 << 20)
                if not b:
                    break
                q.put(b)
        except Exception:
            pass
        finally:
            try:
                q.put(None)
            except Exception:
                pass

    threading.Thread(target=_reader, daemon=True).start()
    try:
        while True:
            if size and done >= size:
                break
            try:
                buf = q.get(timeout=READ_STALL_SEC)
            except queue.Empty:
                raise ApiError("%s 超过 %d 秒没有数据，已中断" % (name, READ_STALL_SEC))
            if buf is None:
                break
            if size and done + len(buf) > size:
                buf = buf[:size - done]
            sink.write(buf)
            done += len(buf)
            hasher.update(buf)
            if not head_box[0] and buf:
                head_box[0] = buf[:64]
            now = time.time()
            if now - last > 0.3:
                last = now
                _emit_bytes(name, done, size)
                log_progress("%s %s / %s  %s/s" % (
                    name, human(done), human(size) if size else "?",
                    human(done / max(now - started, 0.001)) + "B"), quiet)
        _emit_bytes(name, done, size)
        if size and done >= size and proc.poll() is None:
            proc.kill()          # 够了就收工，避免 dd 继续往管道里灌
        # 连接被对端关闭（error: closed）时管道会 EOF，但 adb 进程可能挂着不退出，
        # 无超时的 wait() 会让后台线程永久阻塞、界面永远停在「备份中」，必须限时
        try:
            proc.wait(timeout=PROC_WAIT_SEC)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise ApiError("%s 传输已结束但 adb 进程未退出（连接可能已断开），已强制收尾" % name)
        if proc.returncode not in (0, None):
            err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            if "Permission denied" in err:
                raise ApiError("无法读取EMMC设备，请确保已获取root权限")
            if err:
                raise ApiError("%s 备份失败：%s" % (name, err))
    finally:
        if proc.poll() is None:
            proc.kill()
    return done


def _backup_by_ranges(adb, peers, dev, size, sink, hasher, head_box, name,
                      tmp_path, quiet):
    """多条链路各拉一段，拉完按顺序合并进 sink；返回合并后的字节数"""
    adbs = [adb] + list(peers)
    n = len(adbs)
    bs = 4 << 20
    per = (size // n) // bs * bs
    if per <= 0:
        raise ApiError("分区太小不适合分段")
    ranges = []
    pos = 0
    for i in range(n):
        length = per if i < n - 1 else size - pos
        ranges.append((pos, length))
        pos += length
    locals_ = ["%s.r%d" % (tmp_path, i) for i in range(n)]
    state = {"total": 0}
    errors = []
    stop = threading.Event()

    def worker(i):
        try:
            _pull_range(adbs[i], dev, ranges[i][0], ranges[i][1], locals_[i],
                        name, quiet, state)
        except Exception as e:
            errors.append("链路%d：%s" % (i + 1, e))

    def monitor():
        while not stop.wait(0.3):
            _emit_bytes(name, min(state["total"], size), size)

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    mon = threading.Thread(target=monitor, daemon=True)
    mon.start()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    stop.set()
    if errors:
        for p in locals_:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        raise ApiError("；".join(errors))
    done = 0
    try:
        for p in locals_:
            if done >= size:
                break
            done += _raw_to_sink(p, sink, hasher, head_box, size - done, name, quiet)
    finally:
        for p in locals_:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    return done


def backup_one(adb, name, out_dir, mode="stream", use_gzip=True,
               chunk_mb=4, resume=True, quiet=False, extra_adbs=None):
    """单分区备份。mode: stream(快速流式) / stable(分块+断点续传)"""
    dev, size = _resolve_partition(adb, name)
    ext = ".img.gz" if use_gzip else ".img"
    final_path = os.path.join(out_dir, name + ext)
    tmp_path = final_path + ".part"
    prog_path = final_path + ".progress.json"

    started = time.time()
    done = 0
    if mode == "stable" and resume and os.path.exists(prog_path) and os.path.exists(tmp_path):
        try:
            with open(prog_path, "r", encoding="utf-8") as f:
                done = int(json.load(f).get("bytes", 0))
        except Exception:
            done = 0
        if size and done > size:
            done = 0
        if done:
            log_progress("%s 断点续传，从 %s 继续" % (name, human(done)), quiet)

    bs = str(int(chunk_mb) * 1024 * 1024)   # 用字节数：部分机型 toybox dd 不认 4M 这种写法
    sink = _open_sink(tmp_path, use_gzip and mode != "stable")
    hasher = hashlib.md5()          # 原始数据（解压后）的 MD5，用于和设备端比对
    head = b""                      # 前 64 字节，用来识别 dd 错误文本
    pos = done
    proc = None
    try:
        if mode == "stable":
            # 分块 dd，块与块之间落盘 + 记进度，中断可续
            while True:
                if size and pos >= size:
                    break
                args = "dd if=%s bs=%s skip=%d 2>/dev/null" % (dev, bs, pos // (chunk_mb * 1024 * 1024))
                proc = adb.exec_out(args)
                got = 0
                # 裸 read 在设备端卡住时会永久阻塞，界面永远停在「备份中」，必须带超时
                _q = queue.Queue(maxsize=64)

                def _rd(p=proc, qq=_q):
                    try:
                        while True:
                            b = p.stdout.read(1 << 20)
                            if not b:
                                break
                            qq.put(b)
                    except Exception:
                        pass
                    finally:
                        try:
                            qq.put(None)
                        except Exception:
                            pass

                threading.Thread(target=_rd, daemon=True).start()
                while True:
                    try:
                        buf = _q.get(timeout=READ_STALL_SEC)
                    except queue.Empty:
                        if proc.poll() is None:
                            proc.kill()
                        raise ApiError("%s 超过 %d 秒没有数据，已中断" % (name, READ_STALL_SEC))
                    if buf is None:
                        break
                    sink.write(buf)
                    got += len(buf)
                    hasher.update(buf)
                    if not head:
                        head = buf[:64]
                proc.wait(timeout=PROC_WAIT_SEC)
                if got == 0:
                    break
                pos += got
                _check_cancel()     # 传输块之间响应「停止」，大分区不必跑完
                with open(prog_path, "w", encoding="utf-8") as f:
                    json.dump({"bytes": pos, "total": size}, f)
                if size:
                    log_progress("%s %.1f%% (%s/%s)" % (name, pos * 100.0 / size,
                                                        human(pos), human(size)), quiet)
                _emit_bytes(name, pos, size)
                if got < chunk_mb * 1024 * 1024:
                    break
        else:
            # 快速流式，按速度从高到低依次尝试：
            # 1) 直接 adb pull 块设备（最快、不占设备空间）
            # 2) 设备端 dd 分片 + adb pull（老固件不让直拉时用，占用有上限）
            # 3) exec-out 管道（兜底，单流约 4MB/s）
            head_box = [b""]
            done = None
            raw_path = tmp_path + ".raw"

            def _reset_sink():
                nonlocal sink, hasher
                try:
                    sink.close()
                except Exception:
                    pass
                for p in (tmp_path, raw_path):
                    try:
                        if os.path.exists(p):
                            os.remove(p)
                    except Exception:
                        pass
                sink = _open_sink(tmp_path, use_gzip)
                hasher = hashlib.md5()
                head_box[0] = b""

            if size:
                try:
                    free_disk = shutil.disk_usage(out_dir).free
                except Exception:
                    free_disk = 0
                # 多链路 + 大分区：每条链路拉一段，段间并行，段内顺序
                peers = [a for a in (extra_adbs or []) if a is not adb]
                if peers and size >= (256 << 20) and free_disk > size * (2 if use_gzip else 1) + (64 << 20):
                    try:
                        done = _backup_by_ranges(adb, peers, dev, size, sink, hasher,
                                                 head_box, name, tmp_path, quiet)
                    except ApiError as e:
                        log_progress("%s 多链路分段失败（%s），改走单链路" % (name, e), quiet)
                        _reset_sink()
                        done = None
                if done is None and free_disk > size * (2 if use_gzip else 1) + (64 << 20):
                    try:
                        got = _pull_direct(adb, dev, size, raw_path, name, quiet)
                        if got + 4096 < size:
                            raise ApiError("直拉只得到 %s，应为 %s" % (human(got), human(size)))
                        done = _raw_to_sink(raw_path, sink, hasher, head_box, size, name, quiet, 0.7, 0.3)
                    except ApiError as e:
                        log_progress("%s 直拉不可用（%s），改用分片通道" % (name, e), quiet)
                        _reset_sink()
                        done = None
                    finally:
                        try:
                            if os.path.exists(raw_path):
                                os.remove(raw_path)
                        except Exception:
                            pass

            if done is None and size:
                state = {"total": 0}
                try:
                    _pull_partition(adb, dev, size, sink, hasher, head_box, name,
                                    tmp_path + ".slice", quiet, state)
                    done = state["total"]
                except ApiError as e:
                    if state["total"]:
                        raise
                    log_progress("%s 分片通道也不可用（%s），改用直连流式" % (name, e), quiet)
                    _reset_sink()
                    done = _stream_exec_out(adb, dev, size, sink, hasher, head_box,
                                            name, bs, quiet)
            elif done is None:
                # 大小未知：只能读到 EOF
                done = _stream_exec_out(adb, dev, size, sink, hasher, head_box,
                                        name, bs, quiet)
            head = head_box[0]
    finally:
        try:
            sink.close()
        except Exception:
            pass
        if proc and proc.poll() is None:
            proc.kill()

    if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
        raise ApiError("%s 备份失败：备份文件未生成" % name)

    # 防御：dd 的错误文本会被当成数据写进镜像（例如老机型不认 bs=4M），
    # 或只读到一丁点数据就结束，这时必须报错而不是当成功
    read_total = pos if mode == "stable" else done
    bad = None
    if head:
        tip = head.decode("utf-8", "replace")
        if tip.startswith("dd:") or "illegal number" in tip or "Permission denied" in tip:
            bad = "设备端 dd 执行失败：%s" % tip.strip().splitlines()[0]
    if bad is None and size and read_total + 4096 < size:
        bad = "只读到 %s，应为 %s" % (human(read_total), human(size))
    if bad:
        for p in (tmp_path, final_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        raise ApiError("%s 备份失败：%s（可尝试「稳定断点续传」模式或先获取 root）" % (name, bad))

    # stable 模式最后统一 gzip
    if mode == "stable" and use_gzip:
        log_progress("%s 压缩中..." % name, quiet)
        with open(tmp_path, "rb") as src, gzip.open(final_path, "wb", compresslevel=1) as dst:
            shutil.copyfileobj(src, dst, 4 << 20)
        os.remove(tmp_path)
    else:
        os.replace(tmp_path, final_path)

    if os.path.exists(prog_path):
        os.remove(prog_path)

    fsize = os.path.getsize(final_path)
    elapsed = time.time() - started
    md5_file = local_md5(final_path)
    return {
        "ok": True,
        "partition": name,
        "device": dev,
        "file": final_path,
        "bytes_raw": read_total,
        "bytes_file": fsize,
        "md5_raw": hasher.hexdigest(),
        "md5_file": md5_file,
        "md5": md5_file,
        "elapsed": round(elapsed, 2),
        "speed": round(read_total / elapsed / 1048576.0, 2) if elapsed > 0 else None,
        "size_human": human(read_total),
    }


def cmd_backup(adb, args):
    """备份分区（对应：开始备份 / 快速流式 / 稳定断点续传 / 并行备份）"""
    names = args.get("partitions") or []
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",") if n.strip()]
    if not names:
        raise ApiError("请选择要备份的分区")
    out_dir = ensure_dir(args.get("out") or ".")
    mode = args.get("mode") or "stream"
    if mode not in ("stream", "stable", "parallel"):
        raise ApiError("mode 只能是 stream / stable / parallel")
    use_gzip = bool(args.get("gzip", True))
    chunk_mb = int(args.get("chunk_mb") or 4)
    quiet = bool(args.get("quiet"))
    resume = bool(args.get("resume", True))

    results, failed = [], []
    cancelled = []
    t0 = time.time()
    # 每条链路默认一条流：100M 网口/单条 adb 通道本来就被单流跑满，再并发反而互相抢
    workers = int(args.get("workers") or 1)
    link_mode = args.get("link_mode") or "auto"

    adbs = []
    if mode != "stable":
        try:
            links = resolve_links(adb, link_mode, args.get("links"))
        except Exception:
            links = []
        for s in links:
            try:
                adbs.append(Adb(adb.adb, serial=s))
            except Exception:
                pass
    if not adbs:
        adbs = [adb]

    szmap = {}
    try:
        szmap = {p["name"]: (p.get("size") or 0)
                 for p in collect_partitions(adbs[0])["partitions"]}
    except Exception:
        szmap = {}

    def _do(a, n):
        try:
            _check_cancel()      # 分区之间响应「停止」：已完成的保留，后面的不再开始
            results.append(backup_one(a, n, out_dir, mode if mode != "parallel" else "stream",
                                      use_gzip, chunk_mb, resume, quiet,
                                      extra_adbs=adbs if len(adbs) > 1 else None))
        except Cancelled:
            cancelled.append(n)
        except Exception as e:
            failed.append({"partition": n, "error": str(e)})

    if mode == "stable" or len(adbs) == 1:
        # 单链路：严格按分区列表顺序走（勾选顺序即备份顺序）
        if len(names) > 1 and workers > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(workers, len(names))) as pool:
                list(pool.map(lambda n: _do(adbs[0], n), names))
        else:
            for n in names:
                _do(adbs[0], n)
    else:
        # 多链路：仍按列表顺序轮流分配到各链路，顺序不乱，链路之间并行
        buckets = [[] for _ in adbs]
        for idx, n in enumerate(names):
            buckets[idx % len(adbs)].append(n)

        def run_link(i):
            for n in buckets[i]:
                _do(adbs[i], n)

        ths = [threading.Thread(target=run_link, args=(i,))
               for i in range(len(adbs)) if buckets[i]]
        for t in ths:
            t.start()
        for t in ths:
            t.join()

    results.sort(key=lambda r: names.index(r["partition"]) if r["partition"] in names else 999)
    # 备份后回读设备端 MD5 做校验（对应原工具的「校验MD5」）
    if args.get("verify"):
        from concurrent.futures import ThreadPoolExecutor

        tool = _md5_tool(adb)      # 老盒子常见没有 md5sum，先探一下再决定怎么校验

        def _dev_md5(r):
            if not tool:
                return None
            try:
                txt = adb.sh("%s %s" % (tool, r["device"]), timeout=7200).strip()
                tok = txt.split()[0].lower() if txt else ""
                return tok if re.match(r"^[0-9a-f]{32}$", tok) else None
            except ApiError:
                return None

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(results)))) as pool:
            devs = list(pool.map(_dev_md5, results))
        for r, dev_md5 in zip(results, devs):
            r["device_md5"] = dev_md5
            if not tool:
                r["verified"] = None
                r["verify_note"] = "设备上没有 md5sum，已跳过比对"
            else:
                r["verified"] = (dev_md5 == r["md5_raw"]) if dev_md5 else None
                if not dev_md5:
                    r["verify_note"] = "设备返回的 MD5 读不出来，已跳过比对"
            if r["verified"] is False:
                failed.append({"partition": r["partition"],
                               "error": "MD5 校验不一致：%s != %s" % (r["md5_raw"], dev_md5)})

    return {
        "ok": len(failed) == 0 and not cancelled,
        "mode": mode,
        "out_dir": out_dir,
        "gzip": use_gzip,
        "total_elapsed": round(time.time() - t0, 2),
        "success": results,
        "failed": failed,
        "cancelled": cancelled,
        "message": ("已停止（完成 %d 个）" % len(results)) if cancelled else
                   ("全部完成" if not failed else ("部分失败：" + ", ".join(f["partition"] for f in failed))),
    }


def cmd_backup_emmc(adb, args):
    """整盘备份（对应：整盘备份 / 使用临时文件方式备份EMMC）"""
    out_dir = ensure_dir(args.get("out") or ".")
    use_gzip = bool(args.get("gzip", True))
    quiet = bool(args.get("quiet"))
    dev = args.get("device") or "/dev/block/mmcblk0"
    total = None
    try:
        s = adb.sh("blockdev --getsize64 %s 2>/dev/null" % dev, timeout=20).strip()
        total = int(s) if s.isdigit() else None
    except ApiError:
        pass

    ext = ".img.gz" if use_gzip else ".img"
    final_path = os.path.join(out_dir, "emmc_full" + ext)
    tmp_path = final_path + ".part"
    started = time.time()
    sink = _open_sink(tmp_path, use_gzip)
    proc = None
    done = 0
    try:
        proc = adb.exec_out("dd if=%s bs=4194304" % dev)
        last = 0
        while True:
            buf = proc.stdout.read(4 << 20)
            if not buf:
                break
            sink.write(buf)
            done += len(buf)
            now = time.time()
            if now - last > 3:
                last = now
                log_progress("整盘 %s / %s  %s/s" % (
                    human(done), human(total) if total else "?",
                    human(done / max(now - started, 0.001)) + "B"), quiet)
        proc.wait()
    finally:
        try:
            sink.close()
        except Exception:
            pass
        if proc and proc.poll() is None:
            proc.kill()

    if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
        raise ApiError("整盘备份失败：文件未生成")
    os.replace(tmp_path, final_path)
    elapsed = time.time() - started
    return {"ok": True, "file": final_path, "device": dev,
            "bytes_raw": done, "bytes_file": os.path.getsize(final_path),
            "md5": local_md5(final_path), "elapsed": round(elapsed, 2),
            "speed": round(done / elapsed / 1048576.0, 2) if elapsed else None,
            "size_human": human(done)}


# --------------------------------------------------------------------------
# 校验 & 记录
# --------------------------------------------------------------------------
def _md5_tool(adb):
    """设备上能用的 MD5 命令（md5sum / busybox md5sum / toybox md5sum），没有就返回空"""
    for cand in ("md5sum", "busybox md5sum", "toybox md5sum"):
        try:
            out = adb.sh("%s /dev/null" % cand, timeout=15).strip()
        except ApiError:
            continue
        tok = out.split()[0].lower() if out else ""
        if re.match(r"^[0-9a-f]{32}$", tok):
            return cand
    return ""


def local_md5(path, bufsize=4 << 20):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def cmd_md5(adb, args):
    """MD5 校验（对应：计算本地文件MD5 / 校验MD5 / 本地MD5）"""
    out = {"ok": True}
    if args.get("file"):
        if not os.path.isfile(args["file"]):
            raise ApiError("文件不存在：%s" % args["file"])
        out["local_md5"] = local_md5(args["file"])
    if args.get("partition"):
        dev, _ = _resolve_partition(adb, args["partition"])
        tool = _md5_tool(adb)
        out["device_path"] = dev
        if not tool:
            out["device_md5"] = None
            out["verify_note"] = "设备上没有 md5sum，无法回读校验"
        else:
            txt = adb.sh("%s %s" % (tool, dev), timeout=3600).strip()
            tok = txt.split()[0].lower() if txt else ""
            out["device_md5"] = tok if re.match(r"^[0-9a-f]{32}$", tok) else None
    if len(out) == 1:
        raise ApiError("需要 --file 或 --partition 至少一个")
    if out.get("local_md5") and out.get("device_md5"):
        out["match"] = out["local_md5"] == out["device_md5"]
    return out


def cmd_partition_xml(adb, args):
    """生成 partition.xml（对应：生成分区表 / 已生成分区表）"""
    out = args.get("out") or os.path.join(ensure_dir(args.get("dir") or "."), "partition.xml")
    table = collect_partitions(adb)
    if not table["partitions"]:
        raise ApiError("未找到分区信息，跳过生成分区表")
    backup_dir = args.get("backup_dir")
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             "<partitions>"]
    for p in table["partitions"]:
        f = ""
        if backup_dir:
            for ext in (".img.gz", ".img"):
                cand = os.path.join(backup_dir, p["name"] + ext)
                if os.path.exists(cand):
                    f = os.path.basename(cand)
                    break
        lines.append('  <partition name="%s" path="%s" size="%s"%s/>' % (
            p["name"], p["path"], p["size"] if p["size"] is not None else "",
            (' file="%s"' % f) if f else ""))
    lines.append("</partitions>")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return {"ok": True, "file": os.path.abspath(out), "partitions": len(table["partitions"]),
            "bootargs": table["bootargs"]}


def cmd_shell(adb, args):
    """执行 adb shell（对应：ADB 命令行窗口）"""
    cmdline = args.get("cmd")
    if not cmdline:
        raise ApiError("需要 --cmd，如 --cmd \"ls /dev/block/by-name\"")
    r = adb.shell(cmdline, timeout=int(args.get("timeout") or 120))
    return {"ok": r["code"] == 0, "code": r["code"],
            "stdout": r["stdout"], "stderr": r["stderr"]}


def cmd_root(adb, args):
    """提权与解锁（对应：setenforce 0 / mount -o remount,rw /）"""
    steps = []
    for cmdline in ("adb root", "id", "setenforce 0", "mount -o remount,rw /"):
        if cmdline == "adb root":
            r = adb.run(["root"], timeout=20)
            steps.append({"cmd": cmdline, "stdout": (r["stdout"] + r["stderr"]).strip()})
        else:
            r = adb.shell(cmdline, timeout=20)
            steps.append({"cmd": cmdline, "stdout": (r["stdout"] + r["stderr"]).strip()})
    uid = adb.sh("id").strip()
    return {"ok": "uid=0" in uid, "steps": steps, "shell_id": uid}


def cmd_usb_direct(adb, args):
    """Amlogic USB 直连检测（原工具用 AmlUsbScanX3.dll / libusb 实现）"""
    ps = ("Get-CimInstance Win32_PnPEntity | "
          "Where-Object { $_.DeviceID -match 'VID_1B8E|VID_0x1B8E|AMLOGIC|AML' } | "
          "Select-Object Name,DeviceID,Status | ConvertTo-Json -Compress")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=40,
                           **hidden_kw())
        raw = (p.stdout or "").strip()
    except Exception as e:
        raise ApiError("查询 USB 设备失败：%s" % e)
    devices = []
    if raw:
        try:
            data = json.loads(raw)
            devices = data if isinstance(data, list) else [data]
        except Exception:
            devices = []
    return {
        "ok": True,
        "amlogic_usb_devices": devices,
        "count": len(devices),
        "supported": False,
        "note": "只做了设备存在性检测；原工具的 USB 直连烧录/备份协议走 AmlUsbScanX3.dll（libusb），未重写。备份请走 ADB 模式。",
    }


# --------------------------------------------------------------------------
# USB 直连（Amlogic 烧录模式），后端见 usb_direct.py
# --------------------------------------------------------------------------
def _aml(args):
    import usb_direct
    return usb_direct.AmlUsb(bin_dir=args.get("bin_dir") or os.environ.get("STB_AML_BIN"))


def _usb(args):
    """按厂商分派：amlogic / rockchip / allwinner；不指定就自动识别。"""
    import usb_direct
    vendor = args.get("vendor")
    bin_dir = args.get("bin_dir") or os.environ.get("STB_AML_BIN")
    if vendor:
        return usb_direct.backend_for(vendor, bin_dir)
    return usb_direct.auto_backend(bin_dir)


FWKIT_HINTS = ("fwkit-cli.exe", "fwkit.exe")
FWKIT_DIRS = (
    r"%LOCALAPPDATA%\Programs\fwkit",
    r"%LOCALAPPDATA%\Programs\FirmwareKit",
    r"%ProgramFiles%\fwkit",
    r"%ProgramFiles%\FirmwareKit",
    r"C:\fwkit",
    r"D:\fwkit",
)
def cmd_usb_scan(adb, args):
    """USB 直连：扫描设备（自动识别芯片厂商）"""
    u = _usb(args)
    res = u.scan()
    res.setdefault("vendor", getattr(u, "vendor", ""))
    res.setdefault("vendor_name", getattr(u, "vendor_name", ""))
    return res


def cmd_usb_info(adb, args):
    """USB 直连：芯片信息（仅晶晨通道提供）"""
    u = _usb(args)
    if not hasattr(u, "info"):
        return {"ok": True, "vendor": u.vendor, "vendor_name": u.vendor_name,
                "note": "%s 通道没有芯片信息命令，可用「扫描/分区列表」查看。" % u.vendor_name}
    return u.info()


def cmd_usb_partitions(adb, args):
    """USB 直连：读分区表（晶晨读 dtb，瑞芯微读 GPT）"""
    u = _usb(args)
    res = u.partitions(args.get("dtb_dir"))
    for p in res["partitions"]:
        if p.get("size"):
            p["size_human"] = human(p["size"])
        if not p.get("path"):
            p["path"] = "—"
        p["common"] = p["name"] in COMMON_PARTS
    if args.get("common_only"):
        res["partitions"] = [p for p in res["partitions"] if p["common"]]
    res["count"] = len(res["partitions"])
    res.setdefault("vendor", getattr(u, "vendor", ""))
    res.setdefault("vendor_name", getattr(u, "vendor_name", ""))
    return res


def cmd_usb_backup(adb, args):
    """USB 直连：备份分区——晶晨的大小从 dtb 取，瑞芯微按 GPT 的 LBA 段读"""
    names = args.get("partitions") or []
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",") if n.strip()]
    if not names:
        raise ApiError("请选择要备份的分区")
    out_dir = ensure_dir(args.get("out") or ".")
    u = _usb(args)
    sizes = {}
    if getattr(u, "vendor", "") == "amlogic" and args.get("from_dtb", True):
        try:
            for p in u.partitions(args.get("dtb_dir"))["partitions"]:
                if p.get("size"):
                    sizes[p["name"]] = p["size"]
        except Exception:
            sizes = {}
    results, failed = [], []
    for n in names:
        try:
            size = sizes.get(n)
            results.append(u.read_partition(n, out_dir, size=size,
                                            size_hex=args.get("size"),
                                            timeout=int(args.get("timeout") or 3600)))
        except Exception as e:
            failed.append({"partition": n, "error": str(e)})
    return {"ok": not failed, "out_dir": out_dir, "success": results,
            "failed": failed, "vendor": getattr(u, "vendor", ""),
            "message": "全部完成" if not failed else "部分失败"}


def cmd_usb_burn(adb, args):
    """USB 直连：烧写分区（危险操作，必须显式 confirm）"""
    if not args.get("confirm"):
        raise ApiError("烧写会写设备分区，确认后加 --confirm 再执行")
    name, img = args.get("partition"), args.get("image")
    if not name or not img:
        raise ApiError("需要 partition 与 image")
    u = _aml(args)
    return u.burn_partition(name, img, args.get("format") or "normal",
                            timeout=int(args.get("timeout") or 3600))


def cmd_usb_cmd(adb, args):
    """USB 直连：执行 bootloader 命令（bulkcmd）"""
    cmdline = args.get("cmd")
    if not cmdline:
        raise ApiError("需要 cmd，如 cmd=\"printenv\"")
    u = _aml(args)
    return u.bulkcmd(cmdline, timeout=int(args.get("timeout") or 180))


def cmd_usb_reset(adb, args):
    """USB 直连：重启设备"""
    u = _aml(args)
    return u.reset()


# --------------------------------------------------------------------------
# 注册表：CLI 与 MCP 共用
# --------------------------------------------------------------------------
COMMANDS = {
    "devices": {
        "handler": cmd_devices,
        "help": "检测设备（USB调试/已连接设备）",
        "params": {},
    },
    "connect": {
        "handler": cmd_connect,
        "help": "网络连接设备（默认端口5555）",
        "params": {"ip": "设备IP", "port": "端口，默认5555"},
    },
    "disconnect": {
        "handler": cmd_disconnect,
        "help": "断开网络连接",
        "params": {"ip": "可选，指定断开哪个"},
    },
    "scan-lan": {
        "handler": cmd_scan_lan,
        "help": "扫描局域网内开放ADB端口的设备",
        "params": {"subnet": "网段，如192.168.1.0/24", "port": "端口，默认5555"},
    },
    "info": {
        "handler": cmd_info,
        "help": "设备信息/芯片/EMMC容量/root状态",
        "params": {},
    },
    "partitions": {
        "handler": cmd_partitions,
        "help": "分区列表（名字/路径/大小）",
        "params": {"common_only": "只看常用分区"},
    },
    "backup": {
        "handler": cmd_backup,
        "help": "备份指定分区（stream/stable/parallel）",
        "params": {"partitions": "分区名，逗号分隔或列表", "out": "输出目录",
                   "mode": "stream|stable|parallel", "gzip": "是否输出.img.gz，默认true",
                   "chunk_mb": "稳定模式块大小MB，默认4", "workers": "并行线程数，默认3",
                   "resume": "稳定模式断点续传，默认true", "quiet": "不打印进度",
                   "verify": "备份后回读设备MD5校验"},
    },
    "backup-emmc": {
        "handler": cmd_backup_emmc,
        "help": "整盘备份 EMMC",
        "params": {"out": "输出目录", "gzip": "是否压缩，默认true", "quiet": "不打印进度"},
    },
    "md5": {
        "handler": cmd_md5,
        "help": "本地文件/设备分区 MD5 校验",
        "params": {"file": "本地文件", "partition": "分区名或设备路径"},
    },
    "partition-xml": {
        "handler": cmd_partition_xml,
        "help": "生成 partition.xml 分区表",
        "params": {"out": "输出文件", "dir": "输出目录", "backup_dir": "关联备份文件目录"},
    },
    "shell": {
        "handler": cmd_shell,
        "help": "执行 adb shell 命令",
        "params": {"cmd": "shell 命令", "timeout": "超时秒数"},
    },
    "root": {
        "handler": cmd_root,
        "help": "adb root / setenforce 0 / remount rw",
        "params": {},
    },
    "usb-direct": {
        "handler": cmd_usb_direct,
        "help": "检测 Amlogic USB 直连设备（仅检测）",
        "params": {},
    },
    "usb-scan": {
        "handler": cmd_usb_scan,
        "help": "USB直连：扫描烧录模式设备",
        "params": {},
    },
    "usb-info": {
        "handler": cmd_usb_info,
        "help": "USB直连：芯片ID/芯片信息",
        "params": {},
    },
    "usb-partitions": {
        "handler": cmd_usb_partitions,
        "help": "USB直连：读dtb解析分区表",
        "params": {"common_only": "只看常用分区", "dtb_dir": "dtb临时目录"},
    },
    "usb-backup": {
        "handler": cmd_usb_backup,
        "help": "USB直连：备份分区（自动取dtb里的分区大小）",
        "params": {"partitions": "分区名，逗号分隔", "out": "输出目录",
                   "dtb_dir": "dtb临时目录", "size": "强制指定大小(hex)，如0x200000",
                   "from_dtb": "是否自动从dtb取大小，默认true", "timeout": "超时秒数"},
    },
    "usb-burn": {
        "handler": cmd_usb_burn,
        "help": "USB直连：烧写分区（危险，需 confirm）",
        "params": {"partition": "分区名", "image": "镜像路径", "format": "normal|sparse|ubifs",
                   "confirm": "必须为true", "timeout": "超时秒数"},
    },
    "usb-cmd": {
        "handler": cmd_usb_cmd,
        "help": "USB直连：执行bootloader命令(bulkcmd)",
        "params": {"cmd": "bootloader命令", "timeout": "超时秒数"},
    },
    "usb-reset": {
        "handler": cmd_usb_reset,
        "help": "USB直连：重启设备",
        "params": {},
    },
}


def api_call(name, params=None, adb_path=None, serial=None):
    """供 MCP / 外部程序调用的统一入口"""
    if name not in COMMANDS:
        raise ApiError("未知功能：%s（可用：%s）" % (name, ", ".join(COMMANDS)))
    adb = Adb(adb_path, serial)
    return COMMANDS[name]["handler"](adb, params or {})


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(
        prog="stb_api",
        description="全能机顶盒备份工具（智能体可调用版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  stb_api.py devices\n"
               "  stb_api.py connect --ip 192.168.1.10\n"
               "  stb_api.py partitions --common-only\n"
               "  stb_api.py backup --partitions boot,dtb --out D:\\backup --mode stream\n"
               "  stb_api.py backup --partitions system,vendor --out D:\\backup --mode parallel\n")
    p.add_argument("--adb", help="adb 路径")
    p.add_argument("--serial", help="多设备时指定序列号")
    p.add_argument("--pretty", action="store_true", help="缩进输出")
    p.add_argument("-V", "--version", action="version", version="%(prog)s " + VERSION)
    sub = p.add_subparsers(dest="command")

    sub.add_parser("devices", help=COMMANDS["devices"]["help"])

    sp = sub.add_parser("connect", help=COMMANDS["connect"]["help"])
    sp.add_argument("--ip", required=True)
    sp.add_argument("--port", default=str(DEFAULT_PORT))

    sp = sub.add_parser("disconnect", help=COMMANDS["disconnect"]["help"])
    sp.add_argument("--ip")

    sp = sub.add_parser("scan-lan", help=COMMANDS["scan-lan"]["help"])
    sp.add_argument("--subnet")
    sp.add_argument("--port", default=str(DEFAULT_PORT))
    sp.add_argument("--timeout", default="0.35")

    sub.add_parser("info", help=COMMANDS["info"]["help"])

    sp = sub.add_parser("partitions", help=COMMANDS["partitions"]["help"])
    sp.add_argument("--common-only", action="store_true")

    sp = sub.add_parser("backup", help=COMMANDS["backup"]["help"])
    sp.add_argument("--partitions", required=True, help="分区名，逗号分隔")
    sp.add_argument("--out", required=True, help="输出目录")
    sp.add_argument("--mode", default="stream", choices=["stream", "stable", "parallel"])
    sp.add_argument("--gzip", dest="gzip", action="store_true", default=True)
    sp.add_argument("--no-gzip", dest="gzip", action="store_false")
    sp.add_argument("--chunk-mb", type=int, default=4)
    sp.add_argument("--workers", type=int, default=3)
    sp.add_argument("--no-resume", dest="resume", action="store_false", default=True)
    sp.add_argument("--verify", action="store_true", help="备份后回读设备MD5校验")
    sp.add_argument("--quiet", action="store_true")

    sp = sub.add_parser("backup-emmc", help=COMMANDS["backup-emmc"]["help"])
    sp.add_argument("--out", required=True)
    sp.add_argument("--device", default="/dev/block/mmcblk0")
    sp.add_argument("--no-gzip", dest="gzip", action="store_false", default=True)
    sp.add_argument("--quiet", action="store_true")

    sp = sub.add_parser("md5", help=COMMANDS["md5"]["help"])
    sp.add_argument("--file")
    sp.add_argument("--partition")

    sp = sub.add_parser("partition-xml", help=COMMANDS["partition-xml"]["help"])
    sp.add_argument("--out")
    sp.add_argument("--dir")
    sp.add_argument("--backup-dir")

    sp = sub.add_parser("shell", help=COMMANDS["shell"]["help"])
    sp.add_argument("--cmd", required=True)
    sp.add_argument("--timeout", default="120")

    sub.add_parser("root", help=COMMANDS["root"]["help"])
    sub.add_parser("usb-direct", help=COMMANDS["usb-direct"]["help"])
    sub.add_parser("usb-scan", help=COMMANDS["usb-scan"]["help"])
    sub.add_parser("usb-info", help=COMMANDS["usb-info"]["help"])
    sub.add_parser("usb-reset", help=COMMANDS["usb-reset"]["help"])

    sp = sub.add_parser("usb-partitions", help=COMMANDS["usb-partitions"]["help"])
    sp.add_argument("--common-only", action="store_true")
    sp.add_argument("--dtb-dir")

    sp = sub.add_parser("usb-backup", help=COMMANDS["usb-backup"]["help"])
    sp.add_argument("--partitions", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--dtb-dir")
    sp.add_argument("--size")
    sp.add_argument("--no-dtb", dest="from_dtb", action="store_false", default=True)
    sp.add_argument("--timeout", default="3600")

    sp = sub.add_parser("usb-burn", help=COMMANDS["usb-burn"]["help"])
    sp.add_argument("--partition", required=True)
    sp.add_argument("--image", required=True)
    sp.add_argument("--format", default="normal")
    sp.add_argument("--timeout", default="3600")
    sp.add_argument("--confirm", action="store_true")

    sp = sub.add_parser("usb-cmd", help=COMMANDS["usb-cmd"]["help"])
    sp.add_argument("--cmd", required=True)
    sp.add_argument("--timeout", default="180")

    sp = sub.add_parser("call", help="按功能名 + JSON 参数调用（MCP 同款入口）")
    sp.add_argument("name")
    sp.add_argument("params", nargs="?", default="{}")
    sp.add_argument("--pretty", action="store_true")

    sp = sub.add_parser("list", help="列出所有可调用功能")
    sp.add_argument("--pretty", action="store_true")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2

    if args.command == "list":
        out = [{"name": k, "help": v["help"], "params": v["params"]} for k, v in COMMANDS.items()]
        print(json.dumps({"ok": True, "count": len(out), "functions": out},
                         ensure_ascii=False, indent=2 if args.pretty else None))
        return 0

    if args.command == "call":
        try:
            params = json.loads(args.params)
        except json.JSONDecodeError as e:
            print(json.dumps({"ok": False, "error": "参数不是合法 JSON：%s" % e}, ensure_ascii=False))
            return 2
        try:
            res = api_call(args.name, params, args.adb, args.serial)
        except ApiError as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2 if args.pretty else None))
        return 0 if res.get("ok") else 1

    params = {k: v for k, v in vars(args).items()
              if k not in ("adb", "serial", "pretty", "command")}
    handler = COMMANDS[args.command]["handler"]
    try:
        adb = Adb(args.adb, args.serial)
        res = handler(adb, params)
    except ApiError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False,
                         indent=2 if args.pretty else None))
        return 1
    except Exception as e:                     # 兜底：不要吐 traceback 给智能体
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False, indent=2 if args.pretty else None))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2 if args.pretty else None))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
