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
import tempfile
import threading
import time
import zipfile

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


def _unshim(path):
    """把包管理器的 shim 换成真正的 adb.exe。

    Chocolatey 的 C:\\ProgramData\\chocolatey\\bin\\adb.exe 只是个转发壳（shim），
    在 GUI 进程里被密集调用时会开始返回「退出码 5 + 毫无输出」，
    表现成整个工具突然「设备没响应」。真身在这里，直接用它。
    """
    if not path:
        return path
    low = path.lower().replace("/", "\\")
    if low.endswith("\\chocolatey\\bin\\adb.exe"):
        real = r"C:\ProgramData\chocolatey\lib\adb\tools\platform-tools\adb.exe"
        if os.path.isfile(real):
            return real
    if low.endswith("\\scoop\\shims\\adb.exe"):
        for real in (os.path.expanduser(r"~\scoop\apps\adb\current\adb.exe"),
                     os.path.expanduser(r"~\scoop\apps\platform-tools\current\adb.exe")):
            if os.path.isfile(real):
                return real
    return path


def bundled_adb():
    """安装包里自带的 adb（bin\\adb.exe，同目录还有 AdbWinApi.dll）
    打包版在 _MEIPASS（onedir 版就是 _internal），源码运行时在脚本同目录的 bin\\。
    """
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, "bin", "adb.exe")
    return p if os.path.isfile(p) else None


def find_adb(explicit=None):
    """找 adb：显式传入 > 环境变量 > 安装包自带 > PATH > 常见安装位置（shim 一律换成真身）

    自带的那份必须排在 PATH 前面：以前的顺序等于假设用户电脑上已经装过 adb，
    干净机器（绝大多数网友）双击就弹「找不到 adb」，而包里其实一直带着。
    """
    for cand in (explicit, os.environ.get("STB_ADB"), bundled_adb(),
                 shutil.which("adb"),
                 r"C:\ProgramData\chocolatey\bin\adb.exe",
                 r"C:\Android\platform-tools\adb.exe"):
        if cand and os.path.isfile(cand):
            return _unshim(cand)
    raise ApiError("找不到 adb：安装目录里的 bin\\adb.exe 不见了。"
                   "多半是只把 exe 单独拷了出来，或被解压工具/杀毒软件截断 —— "
                   "请整个文件夹一起解压；也可用 --adb 指定路径，或把 platform-tools 加入 PATH")


class Adb(object):
    # 4.4 盒子的 adbd 一次只吃得住一个 shell 会话：GUI 里检测线程和每 8 秒的
    # 设备巡检并发下发命令时，后者会把前者的连接挤掉，两边都收到「空输出 + 退出码 5」。
    # 所有 adb 调用串行化，代价是并发探测变慢，换来命令一定有人应答。
    _LOCK = threading.Lock()

    def __init__(self, adb_path=None, serial=None):
        self.adb = find_adb(adb_path)
        self.serial = serial

    def base(self):
        if not self.adb:
            raise ApiError("没找到 adb：请安装 adb，或把 platform-tools 放进 PATH")
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def run(self, args, timeout=60, text=True):
        """串行执行；空输出＋非 0 视为连接被挤掉，等 400ms 重试一次"""
        if not Adb._LOCK.acquire(timeout=timeout + 30):
            raise ApiError("等其它 adb 命令结束超时：%s" % " ".join(args))
        try:
            r = self._run_once(args, timeout, text)
            if r["code"] != 0 and not r["stdout"] and not r["stderr"]:
                time.sleep(0.4)
                r2 = self._run_once(args, timeout, text)
                if r2["code"] == 0 or r2["stdout"] or r2["stderr"]:
                    r = r2
            return r
        finally:
            Adb._LOCK.release()

    def _run_once(self, args, timeout=60, text=True):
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
        if os.environ.get("STB_ADB_DEBUG"):
            try:
                with open(os.path.join(tempfile.gettempdir(), "stb_adb_dbg.log"),
                          "a", encoding="utf-8") as f:
                    f.write("%s pid=%s exe=%r argv=%r code=%s out=%r err=%r\n"
                            % (time.strftime("%H:%M:%S"), os.getpid(),
                               self.adb, args, p.returncode, out[:300], err[:300]))
            except Exception:
                pass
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
        """返回 subprocess.Popen，stdout 是二进制裸流（大文件备份用）

        只把「起进程」这一步纳入串行，进程起来就放锁：备份是长任务，
        不能因为锁没放而把别的 adb 命令全堵死。
        """
        Adb._LOCK.acquire(timeout=120)
        try:
            return subprocess.Popen(self.base() + ["exec-out", cmdline],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    **hidden_kw())
        except FileNotFoundError:
            raise ApiError("adb 无法执行：%s" % self.adb)
        finally:
            Adb._LOCK.release()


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


def adb_device_map(adb_path=None, timeout=15):
    """{串号: 状态} —— 直接读 adb devices。

    比 `-s X get-state` 可靠：4.4 盒子的 adbd 被其它 adb 工具抢占时，
    get-state 会回 unknown/一条错误，而 devices 里仍然是 device。

    返回 None 表示「这次没查成」（拿不到 adb、抢不到串行锁、命令超时、
    命令返回码非 0），与「查成了但一个设备都没有」（返回 {}）区分开 ——
    设备巡检拿空结果当掉线，会把在线的盒子误判成断开。必须和 Adb.run
    共用同一把锁，否则并发时 devices 会回空表。
    """
    try:
        exe = find_adb(adb_path)
    except ApiError:
        return None
    if not Adb._LOCK.acquire(timeout=10):
        return None
    try:
        p = subprocess.run([exe, "devices"], capture_output=True, text=True,
                           timeout=timeout, **hidden_kw())
    except Exception:
        return None
    finally:
        Adb._LOCK.release()
    if os.environ.get("STB_DEVDBG"):
        try:
            with open(os.path.join(tempfile.gettempdir(), "_adb_dev_dbg.log"), "a",
                      encoding="utf-8") as f:
                f.write("%s rc=%s out=%r err=%r\n"
                        % (time.strftime("%H:%M:%S"), p.returncode,
                           p.stdout, p.stderr))
        except Exception:
            pass
    txt = p.stdout or ""
    # 返回码非 0 或没有表头，说明这条命令根本没跑成（实测见过 rc=5 + 零输出）。
    # 旧逻辑会把空 stdout 解析成 {}，巡检拿它当「设备全没了」，在线的盒子被误判断开。
    if p.returncode != 0 or "List of devices attached" not in txt:
        return None
    out = {}
    for line in txt.splitlines():
        if not line.strip() or line.startswith("List of devices") or line.startswith("*"):
            continue
        cols = line.split()
        if len(cols) >= 2:
            out[cols[0]] = cols[1]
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
        # adb 有时一句都不打印（server 正被别的 adb 工具抢 / 正在重启）。
        # 不能拿「它说了什么」当结论，直接问 devices 目标现在是不是 device。
        state = (adb_device_map(adb.adb) or {}).get(target, "")
        if state == "device":
            return {"ok": True, "target": target,
                    "message": "已连接（adb connect 无输出，按 devices 状态确认）",
                    "elapsed": round(time.time() - start, 2)}
        low = text.lower()
        if "refused" in low:
            raise ApiError("连接被拒绝：设备在线但没开 ADB 调试，或端口不是 %s" % port)
        if "timed out" in low or "unable" in low or "failed" in low:
            raise ApiError("连接不上 %s：盒子关机 / IP 变了 / 不在同一网段" % target)
        if not text:
            raise ApiError(
                "连接 %s 没有任何返回（退出码 %s，devices 里状态为 %s）："
                "多半是电脑上还开着别的 adb 工具（各类电视助手）在抢同一个 adb server，"
                "先关掉它们，或执行 adb kill-server 后再点「检测设备」"
                % (target, r.get("code"), state or "没有这台"))
        raise ApiError(text)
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
        if not sizes:
            # 连 /proc/partitions 都读不出东西 → 不是「没有 by-name」，是 adb 没真正响应
            note = ("adb 命令没有任何返回：设备没真正响应（adbd 被别的 adb 工具占着，"
                    "或正在重连）。先关掉其它 adb 工具，再点「检测设备」重试")
        elif not bydir:
            rooted = False
            try:
                rooted = "uid=0" in (adb.sh("id") or "")
            except ApiError:
                pass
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


# --------------------------------------------------------------------------
# 工具箱：系统可写 / ADB 端口 / 应用管理 / 开机动画 / 清 Data / DPI / 日志 / 截屏
# --------------------------------------------------------------------------
BOOTANIM_PATHS = ("/data/local/bootanimation.zip",
                  "/system/media/bootanimation.zip",
                  "/oem/media/bootanimation.zip",
                  "/system/etc/bootanimation.zip")

LOG_ITEMS = (("logcat.txt", "logcat -d -v threadtime", 180),
             ("dmesg.txt", "dmesg", 60),
             ("getprop.txt", "getprop", 30),
             ("ps.txt", "ps", 30),
             ("df.txt", "df -h", 30),
             ("mount.txt", "cat /proc/mounts", 30),
             ("cpuinfo.txt", "cat /proc/cpuinfo", 30),
             ("meminfo.txt", "cat /proc/meminfo", 30),
             ("byname.txt", "ls -l /dev/block/by-name", 30),
             ("packages.txt", "pm list packages -f", 120))

APP_ACTIONS = ("remove", "restore", "disable", "enable")


def _sh_out(adb, cmdline, timeout=60):
    """执行 shell，stdout+stderr 合并返回（非 0 退出码不抛错）"""
    r = adb.shell(cmdline, timeout=timeout)
    return (r["stdout"] or "") + (r["stderr"] or "")


def _flag(v, default=True):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("", "0", "false", "no", "off")


def _is_root(adb):
    try:
        return "uid=0" in _sh_out(adb, "id", 20)
    except ApiError:
        return False


def _need_root(adb, what="该功能"):
    if not _is_root(adb):
        raise ApiError("%s需要 root 权限，请先点「获取 root」" % what)


def _mount_state(adb):
    """读 /proc/mounts，返回关键挂载点当前是 rw 还是 ro（同名取第一次）"""
    txt = _sh_out(adb, "cat /proc/mounts", 30)
    want = ("/", "/system", "/vendor", "/odm", "/oem", "/data", "/cache")
    got = {}
    for line in txt.splitlines():
        f = line.split()
        if len(f) < 4 or f[1] not in want or f[1] in got:
            continue
        got[f[1]] = "rw" if "rw" in f[3].split(",") else "ro"
    return got


def cmd_remount(adb, args):
    """系统可写：提权后把 / 与 /system 重新挂载为 rw"""
    steps = []
    r = adb.run(["root"], timeout=30)
    msg = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
    steps.append({"cmd": "adb root", "out": msg})
    low = msg.lower()
    if ("cannot" in low or "not allowed" in low) and "already" not in low:
        raise ApiError("adb root 失败：%s —— 部分设备要在工程模式/开发者选项里放开 root" % msg)
    try:
        adb.run(["wait-for-device"], timeout=20)
    except ApiError:
        pass

    for t in ("/", "/system", "/vendor", "/odm", "/oem"):
        out = _sh_out(adb, "mount -o rw,remount %s" % t, 30).strip()
        steps.append({"cmd": "mount -o rw,remount %s" % t, "out": out})

    state = _mount_state(adb)
    writable = [m for m, v in state.items() if v == "rw"]
    ok = any(m in writable for m in ("/", "/system"))
    note = ""
    if not ok:
        note = ("挂载点仍为只读。Android 7 以上若启用 dm-verity，"
                "需先 adb disable-verity 并重启后再试")
    return {"ok": ok, "writable": writable, "mounts": state,
            "steps": steps, "note": note}


def cmd_adb_port(adb, args):
    """固化 ADB 网络端口：写 persist 属性并重启 adbd，重启后依然生效"""
    port = str(args.get("port") or 5555).strip()
    if not port.isdigit() or not (1 <= int(port) <= 65535):
        raise ApiError("端口不合法：%s" % port)
    _need_root(adb)
    steps = []
    for prop in ("persist.adb.tcp.port", "service.adb.tcp.port"):
        line = "setprop %s %s" % (prop, port)
        steps.append({"cmd": line, "out": _sh_out(adb, line, 20).strip()})
    for line in ("stop adbd", "start adbd"):
        steps.append({"cmd": line, "out": _sh_out(adb, line, 20).strip()})
    cur = _sh_out(adb, "getprop persist.adb.tcp.port", 20).strip()
    return {"ok": cur == port, "port": port, "current": cur, "steps": steps,
            "note": "若当前是网络 adb 连接，此刻已断开，请用 IP:%s 重新连接"
                    "（USB 连接不受影响）" % port}


def cmd_apps(adb, args):
    """列出应用：system=预装 / third=第三方 / all=全部"""
    kind = str(args.get("kind") or "system").lower()
    flags = {"system": "-s", "third": "-3", "all": ""}.get(kind)
    if flags is None:
        raise ApiError("kind 只能是 system / third / all")
    txt = _sh_out(adb, "pm list packages -f %s" % flags, 120)
    apps = []
    for line in txt.splitlines():
        line = line.strip()
        if not line.startswith("package:"):
            continue
        apk, _, pkg = line[8:].rpartition("=")
        if pkg:
            apps.append({"pkg": pkg, "apk": apk})
    apps.sort(key=lambda a: a["pkg"])
    return {"ok": True, "kind": kind, "count": len(apps), "apps": apps}


def _parse_ps(txt):
    """解析 ps 输出：按表头定位 PID/RSS/NAME 列，兼容 4.4 到 14 的差异"""
    lines = [l for l in txt.splitlines() if l.strip()]
    if not lines:
        return []
    head = lines[0].split()
    try:
        i_pid = head.index("PID")
        i_name = head.index("NAME") if "NAME" in head else len(head) - 1
        i_rss = head.index("RSS") if "RSS" in head else None
        i_user = head.index("USER") if "USER" in head else 0
    except ValueError:
        i_pid, i_name, i_rss, i_user = 1, len(head) - 1, 4, 0
    rows = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) <= i_name:
            continue
        try:
            pid = int(parts[i_pid])
        except (ValueError, IndexError):
            continue
        rss = 0
        if i_rss is not None and i_rss < len(parts):
            try:
                rss = int(parts[i_rss])
            except ValueError:
                rss = 0
        name = parts[i_name]
        # 4.4 的 ps 在名字前多一列状态字母（S/R/D…），跳过它
        if len(name) == 1 and name in "SRDZTXI" and i_name + 1 < len(parts):
            name = parts[i_name + 1]
        user = parts[i_user] if i_user < len(parts) else ""
        rows.append({"pid": pid, "name": name, "user": user, "mem_kb": rss})
    return rows


def _meminfo(adb):
    txt = _sh_out(adb, "grep -E 'MemTotal|MemFree|Buffers|Cached' /proc/meminfo", 30)
    info = {}
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            info[parts[0].rstrip(":")] = int(parts[1])
    total = info.get("MemTotal") or 0
    free = info.get("MemFree") or 0
    buffers = info.get("Buffers") or 0
    cached = info.get("Cached") or 0
    used = max(0, total - free - buffers - cached)
    return {"total_kb": total, "used_kb": used,
            "percent": round(used * 100.0 / total, 1) if total else 0.0}


def _cpu_usage(adb, gap=1):
    """两次读 /proc/stat 求整机 CPU 占用率（%）"""
    txt = _sh_out(adb, "cat /proc/stat | grep '^cpu '; sleep %d; "
                       "cat /proc/stat | grep '^cpu '" % gap, 30 + gap)
    snaps = []
    for line in txt.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            try:
                snaps.append([int(x) for x in parts[1:8]])
            except ValueError:
                snaps.append(None)
    snaps = [s for s in snaps if s]
    if len(snaps) < 2:
        return None
    a, b = snaps[0], snaps[-1]
    idle_a, idle_b = a[3] + a[4], b[3] + b[4]
    total_a, total_b = sum(a), sum(b)
    dt = total_b - total_a
    if dt <= 0:
        return None
    busy = 1.0 - float(idle_b - idle_a) / dt
    return round(max(0.0, min(1.0, busy)) * 100, 1)


def _cpu_temp(adb):
    """读 CPU 温度，返回 (摄氏度, 来源)；都读不到时返回 (None, "")

    三路来源一次 shell 拿完：
    1) 标准 thermal 框架 /sys/class/thermal/thermal_zone*/temp
    2) hwmon /sys/class/hwmon/hwmon*/temp*_input
    3) 海思私有 /proc/hisi/msp/pm_cpu 里的 "Tsensor: temperature = 86 degree"

    为什么要第 3 路：真机 EC6108V9（Hi3798MV100 / Android 4.4.2）内核没编
    thermal 框架，/sys/class/thermal 和 /sys/class/hwmon 整个不存在，
    只有 pm_cpu 这一个节点能拿到芯片内部温度传感器的读数。
    """
    txt = _sh_out(adb, (
        "echo @tz; for z in /sys/class/thermal/thermal_zone*; do "
        "[ -f \"$z/temp\" ] && echo \"$z|$(cat $z/type 2>/dev/null)|$(cat $z/temp 2>/dev/null)\"; "
        "done; "
        "echo @hw; for z in /sys/class/hwmon/hwmon*/temp*_input; do "
        "[ -f \"$z\" ] && echo \"${z##*/}|$(cat $z 2>/dev/null)\"; done; "
        "echo @hisi; cat /proc/hisi/msp/pm_cpu 2>/dev/null; echo @end"), 30)
    zones, hw, hisi, sec = [], [], [], ""
    for line in txt.splitlines():
        s = line.strip()
        if s in ("@tz", "@hw", "@hisi", "@end"):
            sec = s
            continue
        if not s:
            continue
        if sec == "@hisi":
            hisi.append(s)
            continue
        # @tz 是 "zone路径|type|temp"，@hw 是 "文件名|temp"
        parts = s.rsplit("|", 2) if sec == "@tz" else s.rsplit("|", 1)
        if len(parts) < 2:
            continue
        if sec == "@tz":
            name, raw = (parts[1].strip() or parts[0].rsplit("/", 1)[-1]), parts[2]
        else:
            name, raw = parts[0].strip().rsplit("/", 1)[-1], parts[1]
        try:
            raw = float(raw)
        except ValueError:
            continue
        val = raw / 1000.0 if raw > 1000 else raw   # 3.10+ 内核是毫度
        if 5 <= val <= 150:
            (zones if sec == "@tz" else hw).append((name, round(val, 1)))

    m = re.search(r"Tsensor:\s*temperature\s*=\s*(-?\d+)", "\n".join(hisi))
    if m:
        v = float(m.group(1))
        if 5 <= v <= 150:          # 传感器未使能时会读回 0，直接丢弃
            return round(v, 1), "hisi-tsensor"
    for name, val in zones:        # 优先取名字明确指向 CPU/SoC 的 zone
        if re.search(r"cpu|soc|tsens|ap[-_]|big|little", name, re.I):
            return val, "thermal:" + name
    for pool, tag in ((zones, "thermal:"), (hw, "hwmon:")):
        if pool:
            name, val = max(pool, key=lambda x: x[1])
            return val, tag + name
    return None, ""


def cmd_proc_list(adb, args):
    """进程管理：进程表 + 整机 CPU/内存/温度"""
    ps_out = _sh_out(adb, "ps", 60)
    rows = _parse_ps(ps_out)
    if not rows:
        raise ApiError("读不到进程列表：设备可能未连接")
    mem = _meminfo(adb)
    cpu = _cpu_usage(adb)
    temp, temp_src = _cpu_temp(adb)
    q = str(args.get("query") or "").strip().lower()
    if q:
        rows = [r for r in rows if q in r["name"].lower()]
    if args.get("apps_only"):
        rows = [r for r in rows if r["user"] not in ("root", "system")]
    rows.sort(key=lambda r: -(r["mem_kb"] or 0))
    return {"ok": True, "count": len(rows), "procs": rows,
            "cpu": cpu, "mem": mem, "temp": temp, "temp_src": temp_src}


def cmd_proc_kill(adb, args):
    """结束进程：按包名（am force-stop）或按 PID（kill -9）"""
    pkg = (args.get("pkg") or "").strip()
    pids = args.get("pids") or args.get("pid") or []
    if isinstance(pids, (str, int)):
        pids = [pids]
    results = []
    if pkg:
        out = _sh_out(adb, "am force-stop %s" % _q(pkg), 60)
        results.append({"target": pkg, "ok": "Error" not in out,
                        "msg": (out.strip()[:120] or "已停止")})
    for pid in pids:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid <= 1:
            results.append({"target": str(pid), "ok": False, "msg": "拒绝结束该 PID"})
            continue
        out = _sh_out(adb, "kill -9 %d 2>&1; echo RC=$?" % pid, 30)
        results.append({"target": str(pid), "ok": "RC=0" in out,
                        "msg": (out.replace("RC=0", "").strip()[:120] or "已结束")})
    if not results:
        raise ApiError("请指定 pkg 或 pids")
    done = [r for r in results if r["ok"]]
    return {"ok": len(done) == len(results), "count": len(results),
            "done": len(done), "results": results}


def _adb_raw(exe, args, timeout=30):
    """直接跑 adb 全局命令（不带 -s），返回合并输出"""
    try:
        p = subprocess.run([exe] + args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           **hidden_kw())
    except subprocess.TimeoutExpired:
        raise ApiError("adb %s 超时" % " ".join(args))
    except OSError as e:
        raise ApiError("执行 adb 失败：%s" % e)
    return ((p.stdout or "") + (p.stderr or "")).strip(), p.returncode


def _adb_server_alive():
    """探测本机 5037 端口，判断 adb server 是否在跑"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", 5037))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def cmd_adb_server(adb, args):
    """ADB 服务管理：start / stop / restart / status（影响本机所有设备）"""
    action = str(args.get("action") or "status").lower()
    if action not in ("start", "stop", "restart", "status"):
        raise ApiError("action 只能是 start / stop / restart / status")
    exe = adb.adb
    if not exe:
        raise ApiError("没找到 adb 可执行文件")

    if action == "start":
        out, code = _adb_raw(exe, ["start-server"])
        return {"ok": code == 0, "action": "start",
                "alive": _adb_server_alive(),
                "msg": out or "已启动"}
    if action == "stop":
        out, code = _adb_raw(exe, ["kill-server"])
        return {"ok": code == 0, "action": "stop",
                "alive": _adb_server_alive(),
                "msg": (out or "已停止") + "｜所有设备的连接会断开，需重新连接"}
    if action == "restart":
        _adb_raw(exe, ["kill-server"])
        time.sleep(0.5)
        out, code = _adb_raw(exe, ["start-server"])
        return {"ok": code == 0, "action": "restart",
                "alive": _adb_server_alive(),
                "msg": "已重启（设备会短暂掉线，几秒后恢复）"}
    ver, _ = _adb_raw(exe, ["version"])
    dev, _ = _adb_raw(exe, ["devices"])
    online = [l.split("\t")[0] for l in dev.splitlines()[1:]
              if "\tdevice" in l]
    return {"ok": True, "action": "status", "alive": _adb_server_alive(),
            "version": ver.splitlines()[0] if ver else "",
            "devices": online, "msg": dev}


KEY_CODES = {
    "up": 19, "down": 20, "left": 21, "right": 22, "ok": 23, "center": 23,
    "back": 4, "home": 3, "menu": 82, "power": 26, "mute": 164,
    "vol_up": 24, "vol_down": 25, "camera": 27, "play_pause": 85,
    "enter": 66, "del": 67, "tab": 61, "info": 165, "settings": 176,
    "search": 84, "page_up": 92, "page_down": 93,
}


def cmd_key(adb, args):
    """虚拟遥控：发送按键（方向/OK/返回/主页/菜单/音量/电源…）"""
    name = str(args.get("name") or args.get("key") or "").strip().lower()
    code = args.get("code")
    if name in KEY_CODES:
        code = KEY_CODES[name]
    elif name.isdigit():
        code = int(name)
    if not code:
        raise ApiError("无法识别的按键：%s（可用 %s）"
                       % (name or "（空）", " / ".join(sorted(KEY_CODES))))
    reps = max(1, min(int(args.get("repeat") or 1), 20))
    cmd = "; ".join("input keyevent %d" % int(code) for _ in range(reps))
    out = _sh_out(adb, cmd + "; echo OK", 60)
    if "OK" not in out:
        raise ApiError("发送按键失败：%s" % (out.strip()[:160] or "输入法不可用"))
    return {"ok": True, "name": name, "code": int(code), "repeat": reps}


def cmd_text(adb, args):
    """虚拟遥控：把文字直接输入到盒子当前焦点"""
    content = args.get("content")
    if content is None:
        content = args.get("text")
    content = str(content or "")
    if not content:
        raise ApiError("要发送的文字为空")
    # 老版本 input text 用 %s 代表空格
    esc = content.replace(" ", "%s")
    out = _sh_out(adb, "input text %s; echo OK" % _q(esc), 60)
    if "OK" in out and "Error" not in out:
        return {"ok": True, "text": content, "via": "percent-s"}
    out2 = _sh_out(adb, "input text %s; echo OK" % _q(content), 60)
    if "OK" in out2 and "Error" not in out2:
        return {"ok": True, "text": content, "via": "plain"}
    raise ApiError("输入失败：%s" % ((out2 or out).strip()[:160] or "未知原因"))


def _pm_set(adb, flag):
    """pm list packages 某个开关下的包名集合"""
    txt = _sh_out(adb, "pm list packages %s" % flag, 120)
    out = []
    for line in txt.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            out.append(line[8:].strip())
    return out


def _app_versions(adb):
    """一次 dumpsys 拿所有包的 versionName（比逐包查快几十倍）"""
    txt = _sh_out(adb, "dumpsys package | grep -E 'Package \\[|versionName='", 180)
    cur, out = None, {}
    for line in txt.splitlines():
        m = re.search(r"Package \[([^\]]+)\]", line)
        if m:
            cur = m.group(1)
            continue
        m2 = re.search(r"versionName=(\S+)", line)
        if m2 and cur and cur not in out:
            out[cur] = m2.group(1)
    return out


def _apk_sizes(adb, paths):
    """按目录批量 ls -l 取 APK 字节数

    注意：Android 的 ls 对绝对路径只输出基名，所以必须按目录查再拼回全路径。
    """
    by_dir = {}
    for p in paths:
        if p:
            by_dir.setdefault(os.path.dirname(p) or "/", []).append(p)
    sizes = {}
    for d, items in by_dir.items():
        out = _sh_out(adb, "ls -l %s" % _q(d.rstrip("/") + "/"), 60)
        for line in out.splitlines():
            m = _LS_RE.match(line.rstrip())
            if not m:
                continue
            full = d.rstrip("/") + "/" + m.group("name")
            if full in items:
                sizes[full] = int(m.group("size") or 0)
    return sizes


def cmd_app_list(adb, args):
    """应用管理：包名 / APK / 大小 / 版本 / 系统或用户 / 启用状态，一次拿齐"""
    txt = _sh_out(adb, "pm list packages -f", 180)
    pkgs = {}
    for line in txt.splitlines():
        line = line.strip()
        if not line.startswith("package:"):
            continue
        apk, _, pkg = line[8:].rpartition("=")
        if pkg:
            pkgs[pkg] = apk
    if not pkgs:
        raise ApiError("读不到应用列表：设备未连接，或 pm 命令不可用")

    system_set = set(_pm_set(adb, "-s"))
    disabled = set(_pm_set(adb, "-d"))
    versions = _app_versions(adb)
    sizes = _apk_sizes(adb, list(pkgs.values()))

    entries = []
    for pkg, apk in pkgs.items():
        entries.append({
            "pkg": pkg,
            "apk": apk,
            "size": sizes.get(apk),
            "version": versions.get(pkg, ""),
            "system": pkg in system_set,
            "enabled": pkg not in disabled,
        })

    q = str(args.get("query") or "").strip().lower()
    kind = str(args.get("kind") or "all").lower()
    state = str(args.get("state") or "all").lower()
    out = []
    for e in entries:
        if q and q not in e["pkg"].lower():
            continue
        if kind == "system" and not e["system"]:
            continue
        if kind in ("third", "user") and e["system"]:
            continue
        if state in ("enabled", "disabled"):
            if (state == "enabled") != e["enabled"]:
                continue
        out.append(e)
    out.sort(key=lambda x: x["pkg"])
    return {"ok": True, "count": len(out), "total": len(entries), "apps": out}


def cmd_app_action(adb, args):
    """卸载 / 恢复 / 禁用 / 启用预装应用

    remove 走 pm uninstall --user 0：只对本用户卸载，随时可 restore 还原，
    不动机型系统分区，OTA 后不会留下坏件——这是「卸载运营商预装」的稳妥做法。
    """
    action = str(args.get("action") or "remove").lower()
    if action not in APP_ACTIONS:
        raise ApiError("action 只能是 %s" % " / ".join(APP_ACTIONS))
    pkgs = args.get("pkgs") or args.get("pkg") or ""
    if isinstance(pkgs, str):
        pkgs = [s for s in re.split(r"[,\s;]+", pkgs) if s]
    if not pkgs:
        raise ApiError("需要 pkgs（包名，逗号分隔）")

    cmds = {"remove": "pm uninstall --user 0 %s",
            "restore": "pm install-existing --user 0 %s",
            "disable": "pm disable-user --user 0 %s",
            "enable": "pm enable %s"}
    results = []
    for pkg in pkgs:
        pkg = str(pkg).strip()
        if not pkg:
            continue
        line = cmds[action] % pkg
        out = _sh_out(adb, line, 60).strip()
        low = out.lower()
        ok = ("success" in low or "installed for user" in low
              or "new state: disabled" in low or "new state: enabled" in low)
        results.append({"pkg": pkg, "cmd": line, "ok": ok, "out": out})
    done = sum(1 for r in results if r["ok"])
    return {"ok": done == len(results), "action": action, "done": done,
            "total": len(results), "results": results}


def cmd_bootanim(adb, args):
    """开机动画：info 查看 / backup 备份到本地 / install 替换"""
    action = str(args.get("action") or "info").lower()
    found = []
    for p in BOOTANIM_PATHS:
        out = _sh_out(adb, "ls -l %s 2>/dev/null" % p, 20).strip()
        if out and "No such" not in out and "not found" not in out:
            found.append({"path": p, "ls": out})

    if action == "info":
        return {"ok": True, "found": found,
                "note": "优先替换 /data/local/bootanimation.zip：不动系统分区，删掉即还原"}

    if action == "backup":
        out_dir = ensure_dir(args.get("out") or args.get("dir") or ".")
        saved = []
        for it in found:
            tag = os.path.dirname(it["path"]).strip("/").replace("/", "_")
            local = os.path.join(out_dir, "bootanim_%s.zip" % tag)
            r = adb.run(["pull", it["path"], local], timeout=180)
            if r["code"] == 0 and os.path.exists(local):
                saved.append({"from": it["path"], "to": os.path.abspath(local),
                              "bytes": os.path.getsize(local)})
        return {"ok": bool(saved), "saved": saved,
                "note": "" if saved else "没找到开机动画文件，或当前用户无读取权限"}

    if action == "install":
        src = args.get("image")
        if not src or not os.path.exists(src):
            raise ApiError("需要 image=本地 bootanimation.zip 路径")
        target = args.get("target") or "/data/local/bootanimation.zip"
        _need_root(adb, "写入开机动画")
        if target.startswith(("/system", "/oem")):
            _sh_out(adb, "mount -o rw,remount %s" % os.path.dirname(target), 30)
        r = adb.run(["push", src, target], timeout=180)
        if r["code"] != 0:
            raise ApiError("推送失败：%s" % ((r["stderr"] or "").strip() or r["code"]))
        chmod = _sh_out(adb, "chmod 644 %s" % target, 20).strip()
        return {"ok": True, "target": target, "bytes": os.path.getsize(src),
                "chmod": chmod, "note": "重启后生效"}

    raise ApiError("action 只能是 info / backup / install")


def cmd_wipe_data(adb, args):
    """清 Data 分区（等于恢复出厂）：需 confirm=WIPE，不可恢复"""
    if str(args.get("confirm") or "") != "WIPE":
        raise ApiError("清 Data 会删除全部应用与用户数据且不可恢复，"
                       "确认后请传 confirm=WIPE")
    _need_root(adb, "清 Data 分区")
    steps = []
    for line in ("sync", "stop", "rm -rf /data/*",
                 "rm -rf /data/.[!.]*", "rm -rf /cache/*"):
        steps.append({"cmd": line, "out": _sh_out(adb, line, 180).strip()})
    reboot = _flag(args.get("reboot"), True)
    if reboot:
        steps.append({"cmd": "reboot", "out": _sh_out(adb, "reboot", 20).strip()})
    return {"ok": True, "steps": steps,
            "note": "已清空 /data 与 /cache" + ("，设备正在重启" if reboot else "")}


def cmd_wm(adb, args):
    """改分辨率 / DPI（wm 命令），action=get/size/density/reset"""
    action = str(args.get("action") or "get").lower()
    if action == "get":
        return {"ok": True, "size": _sh_out(adb, "wm size", 30).strip(),
                "density": _sh_out(adb, "wm density", 30).strip()}

    val = str(args.get("value") or "").strip()
    if action == "size":
        if not re.fullmatch(r"\d{3,5}x\d{3,5}", val):
            raise ApiError("分辨率格式应为 宽x高，如 1920x1080")
        line = "wm size %s" % val
    elif action == "density":
        if not val.isdigit() or not (72 <= int(val) <= 960):
            raise ApiError("DPI 应为 72–960 的整数，如 240")
        line = "wm density %s" % val
    elif action == "reset":
        line = "wm size reset; wm density reset"
    else:
        raise ApiError("action 只能是 get / size / density / reset")

    out = _sh_out(adb, line, 30).strip()
    return {"ok": True, "cmd": line, "out": out,
            "size": _sh_out(adb, "wm size", 30).strip(),
            "density": _sh_out(adb, "wm density", 30).strip(),
            "note": "重启后仍然生效；要还原请执行 action=reset"}


def cmd_logs(adb, args):
    """抓全量日志：logcat / dmesg / 属性 / 分区 / 应用清单，落目录并可打包"""
    base = args.get("out") or args.get("dir") or "."
    folder = os.path.join(ensure_dir(base), "logs_" + time.strftime("%Y%m%d_%H%M%S"))
    ensure_dir(folder)
    saved = []
    for name, cmdline, tmo in LOG_ITEMS:
        try:
            txt = _sh_out(adb, cmdline, tmo)
        except ApiError as e:
            txt = "采集失败：%s" % e
        with open(os.path.join(folder, name), "w", encoding="utf-8",
                  errors="replace") as f:
            f.write(txt)
        saved.append({"file": name, "bytes": len(txt.encode("utf-8", "replace"))})

    zip_path = ""
    if _flag(args.get("zip"), True):
        zip_path = folder + ".zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for it in saved:
                z.write(os.path.join(folder, it["file"]), it["file"])
    return {"ok": True, "dir": os.path.abspath(folder),
            "zip": os.path.abspath(zip_path) if zip_path else "",
            "files": saved}


def cmd_screencap(adb, args):
    """截屏保存到本地

    Android 4.4 及更早的 adbd 没有 exec-out（返回 error: closed），
    所以先试 exec-out 取二进制，不行就退回「设备端落盘 + adb pull」。
    """
    out_dir = ensure_dir(args.get("out") or args.get("dir") or ".")
    name = "screenshot_%s.png" % time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, name)

    data = b""
    try:
        p = adb.exec_out("screencap -p")
        try:
            data, _err = p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            data = b""
    except (ApiError, OSError):
        data = b""

    if data.startswith(b"\x89PNG"):
        with open(path, "wb") as f:
            f.write(data)
        return {"ok": True, "file": os.path.abspath(path), "bytes": len(data),
                "via": "exec-out"}

    remote = "/data/local/tmp/_stb_shot_%d.png" % int(time.time())
    r = adb.shell("screencap -p %s" % remote, timeout=60)
    if r["code"] != 0:
        raise ApiError("截屏失败：%s"
                       % ((r["stderr"] or r["stdout"] or "").strip()[:200] or r["code"]))
    try:
        pr = adb.run(["pull", remote, path], timeout=120)
        if pr["code"] != 0 or not os.path.exists(path):
            raise ApiError("截屏文件拉取失败：%s"
                           % ((pr["stderr"] or "").strip()[:200] or pr["code"]))
    finally:
        _sh_out(adb, "rm -f %s" % remote, 20)

    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if f.read(8) != b"\x89PNG\r\n\x1a\n":
            raise ApiError("截屏文件不是有效 PNG（%d 字节）" % size)
    return {"ok": True, "file": os.path.abspath(path), "bytes": size, "via": "pull"}


def _q(s):
    """POSIX shell 单引号转义（路径里带空格/中文都要安全）"""
    return "'" + str(s).replace("'", "'\\''") + "'"


# toybox / toolbox 的 ls -l 输出：权限 [链接数] 属主 属组 大小 时间 名字
# Android 的 toolbox 不输出链接数那一列，所以它是可选的；
# 时间有两种写法：2014-06-12 10:00 或 2014-06-12（同年省略时分）
_LS_RE = re.compile(
    r"^(?P<kind>[\-dlbcps])(?P<perm>[rwxsStT\-]{9})\s+(?:(?P<nlink>\d+)\s+)?"
    r"(?P<owner>\S+)\s+(?P<group>\S+)\s+(?:(?P<size>\d+)\s+)?"
    r"(?P<when>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}|\d{4}-\d{2}-\d{2})\s+"
    r"(?P<name>.+)$")


def _ls_entries(adb, path):
    """列目录：解析 ls -la，返回条目列表（跳过 . 与 ..）"""
    # 末尾补斜杠：Android 的 ls 不跟符号链接，/sdcard 本身是软链
    q = path if path.endswith("/") else path + "/"
    out = _sh_out(adb, "ls -la %s" % _q(q), 60)
    if "No such file" in out or "Not a directory" in out:
        raise ApiError("路径不存在或不是目录：%s" % path)
    if "Permission denied" in out:
        raise ApiError("没有权限读取：%s（可先试「系统可写」提权）" % path)
    entries = []
    for line in out.splitlines():
        line = line.rstrip()
        if not line or line.startswith("total "):
            continue
        m = _LS_RE.match(line)
        if not m:
            continue
        g = m.groupdict()
        kind = g["kind"]
        name = g["name"]
        is_link = kind == "l"
        target = ""
        if is_link and " -> " in name:
            name, target = name.split(" -> ", 1)
        if name in (".", ".."):
            continue
        if kind == "d":
            is_dir = True
        elif is_link:
            is_dir = _is_remote_dir(adb, path, name)   # 软链指向目录时也能进
        else:
            is_dir = False
        entries.append({
            "name": name,
            "type": "dir" if kind == "d" else ("link" if is_link else "file"),
            "is_dir": is_dir,
            "size": int(g["size"] or 0),
            "perm": g["perm"],
            "owner": g["owner"],
            "group": g["group"],
            "time": g["when"],
            "target": target,
        })
    entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return entries


def _is_remote_dir(adb, path, name):
    full = path.rstrip("/") + "/" + name
    out = _sh_out(adb, "ls -ld %s" % _q(full), 20).strip()
    if out.startswith("d"):
        return True
    if out.startswith("l"):
        # 软链：带斜杠再问一次，能列出来就是指向目录
        return _sh_out(adb, "ls -ld %s" % _q(full + "/"), 20).strip().startswith("d")
    return False


def cmd_ls(adb, args):
    """文件管理：列目录"""
    path = (args.get("path") or args.get("dir") or "/sdcard").strip() or "/sdcard"
    entries = _ls_entries(adb, path)
    return {"ok": True, "path": path, "count": len(entries), "entries": entries}


def cmd_fread(adb, args):
    """文件管理：读文本文件内容（超限或二进制则拒绝/截断）"""
    path = (args.get("path") or "").strip()
    if not path:
        raise ApiError("请指定要读取的文件路径")
    limit = int(args.get("max_bytes") or 262144)
    size = _remote_size(adb, path)
    if size is not None and size > limit:
        raise ApiError("文件太大（%s），超过 %s，请用「文件传送」下载"
                       % (human(size), human(limit)))
    r = adb.run(["shell", "cat %s" % _q(path)], timeout=120, text=False)
    data = r["stdout"] or b""
    if r["code"] != 0 and not data:
        err = (r["stderr"] or b"").decode("utf-8", "replace").strip()
        raise ApiError("读取失败：%s" % (err[:200] or "权限不足"))
    if b"\x00" in data[:4096]:
        raise ApiError("这是二进制文件，不能用文本方式编辑")
    text = data.decode("utf-8", "replace")
    return {"ok": True, "path": path, "bytes": len(data), "size": size,
            "lines": text.count("\n") + (0 if text.endswith("\n") else 1) if text else 0,
            "content": text}


def _remote_size(adb, path):
    r = adb.shell("stat -c %%s %s 2>/dev/null" % _q(path), timeout=20)
    raw = (r["stdout"] or "").strip()
    if raw.isdigit():
        return int(raw)
    q = path          # 这里查的是文件本身，不能补斜杠
    out = _sh_out(adb, "ls -l %s" % _q(q), 20)
    line = out.strip().splitlines()[0] if out.strip() else ""
    m = _LS_RE.match(line)
    return int(m.group("size")) if m else None


def cmd_fwrite(adb, args):
    """文件管理：写入/新建文件（内容以 UTF-8 落盘后 push）"""
    path = (args.get("path") or "").strip()
    if not path:
        raise ApiError("请指定要写入的文件路径")
    content = args.get("content")
    if content is None:
        content = ""
    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    parent = os.path.dirname(path) or "/"
    _sh_out(adb, "mkdir -p %s" % _q(parent), 20)
    tmp = os.path.join(tempfile.gettempdir(), "_stb_write_%d.tmp" % int(time.time() * 1000))
    with open(tmp, "wb") as f:
        f.write(data)
    try:
        r = adb.run(["push", tmp, path], timeout=max(60, int(len(data) / 200000) + 60))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if r["code"] != 0:
        err = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
        raise ApiError("写入失败：%s" % (err.splitlines()[-1] if err else r["code"]))
    return {"ok": True, "path": path, "bytes": len(data)}


def cmd_mkdir(adb, args):
    """文件管理：新建目录"""
    path = (args.get("path") or "").strip()
    if not path:
        raise ApiError("请指定要新建的目录")
    out = _sh_out(adb, "mkdir -p %s && echo OK" % _q(path), 30)
    if "OK" not in out:
        raise ApiError("新建失败：%s" % out.strip()[:200])
    return {"ok": True, "path": path}


def cmd_fdel(adb, args):
    """文件管理：删除文件或目录（目录需 recursive=true）"""
    path = (args.get("path") or "").strip()
    if not path or path in ("/", "/sdcard", "/system", "/data"):
        raise ApiError("拒绝删除该路径：%s" % (path or "（空）"))
    is_dir = _is_remote_dir(adb, os.path.dirname(path) or "/", os.path.basename(path))
    if is_dir and not args.get("recursive"):
        raise ApiError("这是目录，删除需要 recursive=true（会连同里面所有文件）")
    out = _sh_out(adb, "rm -rf %s && echo OK" % _q(path), 60)
    if "OK" not in out:
        raise ApiError("删除失败：%s" % (out.strip()[:200] or "权限不足"))
    return {"ok": True, "path": path, "is_dir": is_dir}


def cmd_install(adb, args):
    """安装 APK（单个或批量）

    选项直接映射 adb install：replace→-r  downgrade→-d  test→-t
    grant→-g（需 Android 6.0+）  sdcard→-s（Android 8.0 起已废弃）

    老系统不认 -g、新系统不认 -s 时，adb 会直接报 "Unknown option" 并退出，
    所以这里按设备 SDK 先过滤一次，再按实际报错兜底重试。
    """
    files = args.get("files") or args.get("path") or args.get("apk") or []
    if isinstance(files, str):
        files = [files]
    files = [os.path.abspath(os.path.expanduser(f)) for f in files if f]
    if not files:
        raise ApiError("请选择要安装的 APK 文件")

    sdk = 0
    try:
        r = adb.shell("getprop ro.build.version.sdk", timeout=20)
        sdk = int((r["stdout"] or "").strip() or 0)
    except (ApiError, ValueError):
        sdk = 0

    flags = []
    if args.get("replace"):
        flags.append("-r")
    if args.get("downgrade"):
        flags.append("-d")
    if args.get("test"):
        flags.append("-t")

    notes = []
    grant = bool(args.get("grant"))
    if grant and sdk and sdk < 23:
        grant = False
        notes.append("该机 SDK %d 不支持 -g 自动授权，已跳过" % sdk)
    sdcard = bool(args.get("sdcard"))
    if sdcard and sdk >= 26:
        sdcard = False
        notes.append("该机 SDK %d 已不支持装到 SD 卡，已跳过" % sdk)
    if grant:
        flags.append("-g")
    if sdcard:
        flags.append("-s")

    results = []
    for path in files:
        _check_cancel()
        name = os.path.basename(path)
        if not os.path.isfile(path):
            results.append({"file": name, "path": path, "ok": False, "msg": "文件不存在"})
            continue
        if not path.lower().endswith(".apk"):
            results.append({"file": name, "path": path, "ok": False,
                            "msg": "不是 .apk 文件"})
            continue
        size = os.path.getsize(path)
        # 大包按 300KB/s 估，再加 120 秒余量，避免慢机器上误判超时
        timeout = max(120, int(size / 300000) + 120)
        t0 = time.time()
        try:
            r = adb.run(["install"] + flags + [path], timeout=timeout)
            out = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
            if "Success" not in out and "unknown option" in out.lower():
                # 选项不被识别：去掉 -g / -s 重试一次
                retry = [f for f in flags if f not in ("-g", "-s")]
                r = adb.run(["install"] + retry + [path], timeout=timeout)
                out = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
                notes.append("%s：设备不认部分选项，已重试" % name)
        except ApiError as e:
            results.append({"file": name, "path": path, "ok": False,
                            "msg": str(e), "bytes": size})
            continue
        ok = "Success" in out and "Failure" not in out
        msg = "安装成功" if ok else _install_reason(out)
        results.append({"file": name, "path": path, "ok": ok, "msg": msg,
                        "bytes": size, "sec": round(time.time() - t0, 1)})

    done = [x for x in results if x["ok"]]
    return {"ok": len(done) == len(results), "count": len(results),
            "done": len(done), "failed": len(results) - len(done),
            "results": results, "note": "；".join(notes)}


def cmd_push(adb, args):
    """上传：把本地文件推到设备目录（保留原文件名）"""
    dest = (args.get("dest") or args.get("to") or "/sdcard/").strip() or "/sdcard/"
    files = args.get("files") or args.get("file") or args.get("path") or []
    if isinstance(files, str):
        files = [files]
    files = [os.path.abspath(os.path.expanduser(f)) for f in files if f]
    if not files:
        raise ApiError("请选择要上传的文件")
    if not dest.endswith("/"):
        dest += "/"
    _sh_out(adb, "mkdir -p %s" % dest, 20)

    results = []
    for path in files:
        _check_cancel()
        name = os.path.basename(path)
        if not os.path.isfile(path):
            results.append({"file": name, "ok": False, "msg": "文件不存在"})
            continue
        size = os.path.getsize(path)
        timeout = max(120, int(size / 250000) + 120)
        t0 = time.time()
        try:
            r = adb.run(["push", path, dest + name], timeout=timeout)
        except ApiError as e:
            results.append({"file": name, "ok": False, "msg": str(e)})
            continue
        out = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
        ok = r["code"] == 0
        sec = max(0.1, time.time() - t0)
        results.append({
            "file": name, "ok": ok, "bytes": size,
            "remote": dest + name, "sec": round(sec, 1),
            "speed": int(size / sec),
            "msg": "上传成功" if ok else (out.splitlines()[-1] if out else "上传失败")[:160],
        })
    done = [x for x in results if x["ok"]]
    return {"ok": len(done) == len(results), "dest": dest,
            "count": len(results), "done": len(done),
            "failed": len(results) - len(done), "results": results}


def cmd_pull(adb, args):
    """下载：把设备上的文件/目录取回本地目录"""
    path = (args.get("path") or args.get("remote") or "").strip()
    if not path:
        raise ApiError("请填写设备上的文件完整路径")
    out_dir = ensure_dir(args.get("out") or args.get("dir") or ".")
    timeout = max(120, int(args.get("timeout") or 0) or 600)
    t0 = time.time()
    try:
        r = adb.run(["pull", path, out_dir], timeout=timeout)
    except ApiError as e:
        raise ApiError(str(e))
    out = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
    if r["code"] != 0:
        raise ApiError("下载失败：%s"
                       % ((out.splitlines()[-1] if out else "") or r["code"])[:200])
    sec = max(0.1, time.time() - t0)
    local = os.path.join(out_dir, os.path.basename(path.rstrip("/")))
    size = None
    if os.path.isfile(local):
        size = os.path.getsize(local)
    elif os.path.isdir(local):
        total = 0
        for root, _dirs, fs in os.walk(local):
            for f in fs:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        size = total
    return {"ok": True, "remote": path, "local": os.path.abspath(local),
            "bytes": size, "sec": round(sec, 1),
            "speed": int((size or 0) / sec), "raw": out[-200:]}


def _install_reason(out):
    """把 adb install 的 Failure [...] 翻成人话"""
    txt = out or ""
    if "Failure [INSTALL_FAILED_ALREADY_EXISTS" in txt:
        return "已存在同包名应用（勾选「替换已安装」可覆盖）"
    if "INSTALL_FAILED_VERSION_DOWNGRADE" in txt:
        return "版本低于已装版本（勾选「允许降级」可继续）"
    if "INSTALL_FAILED_OLDER_SDK" in txt:
        return "APK 要求的最低系统版本高于本机"
    if "INSTALL_FAILED_NO_MATCHING_ABIS" in txt:
        return "CPU 架构不匹配（如 arm64 包装在 32 位盒子上）"
    if "INSTALL_FAILED_INSUFFICIENT_STORAGE" in txt:
        return "设备存储空间不足"
    if "INSTALL_PARSE_FAILED" in txt:
        return "APK 解析失败（文件损坏或不是有效安装包）"
    if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in txt:
        return "与应用签名冲突，需先卸载原应用"
    if "INSTALL_FAILED_TEST_ONLY" in txt:
        return "测试包被拒绝（勾选「允许测试应用」可继续）"
    if "INSTALL_FAILED_USER_RESTRICTED" in txt:
        return "系统限制安装（需在盒子上关闭「安装未知来源」限制）"
    if "device offline" in txt or "not found" in txt:
        return "设备未连接或已离线"
    return (txt.splitlines()[-1] if txt.strip() else "安装失败")[:160]


def _gz_size(path):
    """gzip 尾部 ISIZE：解压后大小（>4 GiB 会回绕成 32 位）"""
    try:
        if os.path.getsize(path) < 18:
            return None
        with open(path, "rb") as f:
            f.seek(-4, os.SEEK_END)
            return int.from_bytes(f.read(4), "little")
    except OSError:
        return None


def cmd_size_check(adb, args):
    """分区大小核对：块设备实际大小 vs 已有备份文件"""
    out_dir = args.get("out") or args.get("dir")
    table = collect_partitions(adb)
    rows, mism, done = [], 0, 0
    for p in table["partitions"]:
        dev = p.get("size")
        row = {"name": p["name"], "dev_size": dev, "dev_human": p.get("size_human"),
               "backup": "", "backup_size": None, "ok": None}
        if out_dir:
            for ext in (".img", ".img.gz"):
                fp = os.path.join(out_dir, p["name"] + ext)
                if not os.path.exists(fp):
                    continue
                row["backup"] = os.path.basename(fp)
                if ext.endswith(".gz"):
                    row["backup_size"] = _gz_size(fp)
                    row["packed"] = os.path.getsize(fp)
                else:
                    row["backup_size"] = os.path.getsize(fp)
                break
        if row["backup"]:
            done += 1
            if dev and row["backup_size"] is not None:
                same = row["backup_size"] == dev
                if not same and dev > 0xFFFFFFFF:
                    same = row["backup_size"] == dev % (1 << 32)
                row["ok"] = same
                if not same:
                    mism += 1
        rows.append(row)
    return {"ok": mism == 0, "count": len(rows), "backup_count": done,
            "mismatch": mism, "rows": rows,
            "note": "" if out_dir else "未指定 out，只列出设备端分区大小"}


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
# 遥控器键值：采集（getevent）与替换（改 .kl 键布局）
#
# 两个概念必须分清，界面上也都分开显示：
#   * 扫描码（scan code / Linux event code）—— 内核上报的原始码，.kl 文件左侧那个数字
#   * Android 键名（如 HOME / BACK）—— .kl 文件右侧那个名字，系统最终派发的键
# 采集给你的是扫描码，替换就是把「扫描码 → Android 键名」这一行改掉。
# --------------------------------------------------------------------------

KL_DIR = "/system/usr/keylayout"
KL_BAK_DIR = "/sdcard/.stb_keylayout"

# Linux input 扫描码名（取自 input-event-codes.h），分成三段：0-127 / 128-191 / 352-419。
# 只收机顶盒遥控会用到的区间，未收录的码在界面上回落成 0xNN。
_LINUX_KEYS_LOW = (
    "RESERVED ESC 1 2 3 4 5 6 7 8 9 0 MINUS EQUAL BACKSPACE TAB "
    "Q W E R T Y U I O P LEFTBRACE RIGHTBRACE ENTER LEFTCTRL "
    "A S D F G H J K L SEMICOLON APOSTROPHE GRAVE LEFTSHIFT BACKSLASH "
    "Z X C V B N M COMMA DOT SLASH RIGHTSHIFT KPASTERISK LEFTALT SPACE "
    "CAPSLOCK F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 NUMLOCK SCROLLLOCK "
    "KP7 KP8 KP9 KPMINUS KP4 KP5 KP6 KPPLUS KP1 KP2 KP3 KP0 KPDOT "
    "- ZENKAKUHANKAKU 102ND F11 F12 RO KATAKANA HIRAGANA HENKAN "
    "KATAKANAHIRAGANA MUHENKAN KPJPCOMMA KPENTER RIGHTCTRL KPSLASH SYSRQ "
    "RIGHTALT LINEFEED HOME UP PAGEUP LEFT RIGHT END DOWN PAGEDOWN "
    "INSERT DELETE MACRO MUTE VOLUMEDOWN VOLUMEUP POWER KPEQUAL "
    "KPPLUSMINUS PAUSE SCALE KPCOMMA HANGEUL HANJA YEN LEFTMETA RIGHTMETA "
    "COMPOSE"
).split()

_LINUX_KEYS_MID = (
    "STOP AGAIN PROPS UNDO FRONT COPY OPEN PASTE FIND CUT HELP MENU CALC SETUP "
    "SLEEP WAKEUP FILE SENDFILE DELETEFILE XFER PROG1 PROG2 WWW MSDOS COFFEE "
    "DIRECTION CYCLEWINDOWS MAIL BOOKMARKS COMPUTER BACK FORWARD CLOSECD "
    "EJECTCD EJECTCLOSECD NEXTSONG PLAYPAUSE PREVIOUSSONG STOPCD RECORD REWIND "
    "PHONE ISO CONFIG HOMEPAGE REFRESH EXIT MOVE EDIT SCROLLUP SCROLLDOWN "
    "KPLEFTPAREN KPRIGHTPAREN NEW REDO F13 F14 F15 F16 F17 F18 F19 F20 F21"
).split()

# 352 (0x160) 起：遥控器/电视专用键，机顶盒遥控的 OK、退出、信息、红绿黄蓝都在这里
_LINUX_KEYS_REMOTE = (
    "OK SELECT GOTO CLEAR POWER2 OPTION INFO TIME VENDOR ARCHIVE PROGRAM "
    "CHANNEL FAVORITES EPG PVR MHP LANGUAGE TITLE SUBTITLE ANGLE ZOOM MODE "
    "KEYBOARD SCREEN PC TV TV2 VCR VCR2 SAT SAT2 CD TAPE RADIO TUNER PLAYER "
    "TEXT DVD AUX MP3 AUDIO VIDEO DIRECTORY LIST MEMO CALENDAR RED GREEN "
    "YELLOW BLUE CHANNELUP CHANNELDOWN FIRST LAST AB NEXT RESTART SLOW "
    "SHUFFLE BREAK PREVIOUS DIGITS TEEN TWEN VIDEOPHONE GAMES ZOOMIN ZOOMOUT"
).split()

# Android KeyEvent 键名（.kl 右侧可写的名字），索引即键值 0-255
_ANDROID_KEYS = (
    "UNKNOWN SOFT_LEFT SOFT_RIGHT HOME BACK CALL ENDCALL 0 1 2 3 4 5 6 7 8 9 "
    "STAR POUND DPAD_UP DPAD_DOWN DPAD_LEFT DPAD_RIGHT DPAD_CENTER "
    "VOLUME_UP VOLUME_DOWN POWER CAMERA CLEAR "
    "A B C D E F G H I J K L M N O P Q R S T U V W X Y Z "
    "COMMA PERIOD ALT_LEFT ALT_RIGHT SHIFT_LEFT SHIFT_RIGHT TAB SPACE SYM "
    "EXPLORER ENVELOPE ENTER DEL GRAVE MINUS EQUALS LEFT_BRACKET RIGHT_BRACKET "
    "BACKSLASH SEMICOLON APOSTROPHE SLASH AT NUM HEADSETHOOK FOCUS PLUS MENU "
    "NOTIFICATION SEARCH MEDIA_PLAY_PAUSE MEDIA_STOP MEDIA_NEXT MEDIA_PREVIOUS "
    "MEDIA_REWIND MEDIA_FAST_FORWARD MUTE PAGE_UP PAGE_DOWN PICTSYMBOLS "
    "SWITCH_CHARSET BUTTON_A BUTTON_B BUTTON_C BUTTON_X BUTTON_Y BUTTON_Z "
    "BUTTON_L1 BUTTON_R1 BUTTON_L2 BUTTON_R2 BUTTON_THUMBL BUTTON_THUMBR "
    "BUTTON_START BUTTON_SELECT BUTTON_MODE ESCAPE FORWARD_DEL CTRL_LEFT "
    "CTRL_RIGHT CAPS_LOCK SCROLL_LOCK META_LEFT META_RIGHT FUNCTION SYSRQ "
    "BREAK MOVE_HOME MOVE_END INSERT FORWARD MEDIA_PLAY MEDIA_PAUSE "
    "MEDIA_CLOSE MEDIA_EJECT MEDIA_RECORD "
    "F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 F11 F12 NUM_LOCK "
    "NUMPAD_0 NUMPAD_1 NUMPAD_2 NUMPAD_3 NUMPAD_4 NUMPAD_5 NUMPAD_6 NUMPAD_7 "
    "NUMPAD_8 NUMPAD_9 NUMPAD_DIVIDE NUMPAD_MULTIPLY NUMPAD_SUBTRACT "
    "NUMPAD_ADD NUMPAD_DOT NUMPAD_COMMA NUMPAD_ENTER NUMPAD_EQUALS "
    "NUMPAD_LEFT_PAREN NUMPAD_RIGHT_PAREN VOLUME_MUTE INFO CHANNEL_UP "
    "CHANNEL_DOWN ZOOM_IN ZOOM_OUT TV WINDOW GUIDE DVR BOOKMARK CAPTIONS "
    "SETTINGS TV_POWER TV_INPUT STB_POWER STB_INPUT AVR_POWER AVR_INPUT "
    "PROG_RED PROG_GREEN PROG_YELLOW PROG_BLUE APP_SWITCH "
    "BUTTON_1 BUTTON_2 BUTTON_3 BUTTON_4 BUTTON_5 BUTTON_6 BUTTON_7 BUTTON_8 "
    "BUTTON_9 BUTTON_10 BUTTON_11 BUTTON_12 BUTTON_13 BUTTON_14 BUTTON_15 "
    "BUTTON_16 LANGUAGE_SWITCH MANNER_MODE 3D_MODE CONTACTS CALENDAR MUSIC "
    "CALCULATOR ZENKAKU_HANKAKU EISU MUHENKAN HENKAN KATAKANA_HIRAGANA YEN RO "
    "KANA ASSIST BRIGHTNESS_DOWN BRIGHTNESS_UP MEDIA_AUDIO_TRACK SLEEP WAKEUP "
    "PAIRING MEDIA_TOP_MENU 11 12 LAST_CHANNEL TV_DATA_SERVICE VOICE_ASSIST "
    "TV_RADIO_SERVICE TV_TELETEXT TV_NUMBER_ENTRY TV_TERRESTRIAL_ANALOG "
    "TV_TERRESTRIAL_DIGITAL TV_SATELLITE TV_SATELLITE_BS TV_SATELLITE_CS "
    "TV_SATELLITE_SERVICE TV_NETWORK TV_ANTENNA_CABLE TV_INPUT_HDMI_1 "
    "TV_INPUT_HDMI_2 TV_INPUT_HDMI_3 TV_INPUT_HDMI_4 TV_INPUT_COMPOSITE_1 "
    "TV_INPUT_COMPOSITE_2 TV_INPUT_COMPONENT_1 TV_INPUT_COMPONENT_2 "
    "TV_INPUT_VGA_1 TV_AUDIO_DESCRIPTION TV_AUDIO_DESCRIPTION_MIX_UP "
    "TV_AUDIO_DESCRIPTION_MIX_DOWN TV_ZOOM_MODE"
).split()

# .kl 里可以写在键名后面的标志位
KL_FLAGS = ("WAKE", "WAKE_DROPPED", "VIRTUAL", "FUNCTION")

_KEY_LINE_RE = re.compile(r"^\s*key\s+(\d+)\s+([A-Za-z0-9_]+)(?:\s+([A-Z_ ]+))?\s*$")
# getevent 一行：[<device>: ]TTTT CCCC VVVVVVVV（十六进制）
_GETEVENT_RE = re.compile(
    r"^(?:(\S+):\s+)?([0-9a-fA-F]{4})\s+([0-9a-fA-F]{4})\s+([0-9a-fA-F]{8})\s*$")


def linux_key_name(code):
    """扫描码 → 内核里的名字（查不到就回落成 0xNN）"""
    if 0 <= code < len(_LINUX_KEYS_LOW):
        return "KEY_" + _LINUX_KEYS_LOW[code]
    if 128 <= code < 128 + len(_LINUX_KEYS_MID):
        return "KEY_" + _LINUX_KEYS_MID[code - 128]
    base = 352
    if base <= code < base + len(_LINUX_KEYS_REMOTE):
        return "KEY_" + _LINUX_KEYS_REMOTE[code - base]
    return "0x%02x" % code


def android_key_name(code):
    if 0 <= code < len(_ANDROID_KEYS):
        return _ANDROID_KEYS[code]
    return ""


def android_key_code(name):
    """Android 键名 → 键值，找不到返回 None"""
    name = (name or "").strip().upper()
    try:
        return _ANDROID_KEYS.index(name)
    except ValueError:
        return None


def _norm_android_key(name):
    """校验并规范化用户填的目标键名：允许 HOME / keycode_home / 3"""
    raw = (name or "").strip()
    if not raw:
        raise ApiError("目标键名不能为空")
    if raw.upper().startswith("KEYCODE_"):
        raw = raw[8:]
    if raw.isdigit():
        code = int(raw)
        got = android_key_name(code)
        if not got:
            raise ApiError("键值 %d 不在 Android 键表内" % code)
        return got
    up = raw.upper()
    if android_key_code(up) is None:
        # 给出最接近的几个建议，避免用户一头雾水
        near = [n for n in _ANDROID_KEYS if up[:3] and up[:3] in n][:6]
        raise ApiError("不认识的 Android 键名：%s%s"
                       % (name, ("（相近的有 %s）" % " / ".join(near)) if near else ""))
    return up


# ---- 输入设备与键布局文件 -------------------------------------------------

def _input_devices(adb):
    """解析 /proc/bus/input/devices，返回 [{path,name,vendor,product}]

    注意：这个文件的字段行之间有空行（I: / 空 / N: / 空 / H: ...），
    所以不能拿空行当记录分隔，必须以 I: 行开新记录，否则 vendor/product 会被清掉。
    """
    txt = _sh_out(adb, "cat /proc/bus/input/devices", 30)
    out, cur = [], None
    for line in txt.splitlines():
        line = line.rstrip()
        if not line:
            continue
        if line.startswith("I:"):
            if cur:
                out.append(cur)
            cur = {}
            for kv in line[2:].split():
                k, _, v = kv.partition("=")
                cur[k.lower()] = v
        elif cur is None:
            continue
        elif line.startswith("N:"):
            m = re.search(r'Name="(.*)"', line)
            cur["name"] = m.group(1) if m else line[2:].strip()
        elif line.startswith("H:"):
            for h in line[2:].split():
                if h.startswith("event"):
                    cur["event"] = h
                    cur["path"] = "/dev/input/" + h
    if cur:
        out.append(cur)
    return out


def _pick_remote(devices):
    """挑最像遥控器的那个输入设备：名字含 keyboard/remote/ir 优先"""
    keys = ("keyboard", "remote", "ir", "rc", "cec", "tv")
    for d in devices:
        name = (d.get("name") or "").lower()
        if any(k in name for k in keys):
            return d
    return devices[0] if devices else None


def _current_kl(adb, devices, dev_path):
    """按输入设备的 vendor/product 推出它用的 .kl 名字，如 Vendor_0001_Product_0001.kl"""
    d = next((x for x in devices if x.get("path") == dev_path), None)
    if not d:
        return ""
    try:
        vid = int(d.get("vendor") or "0", 16)
        pid = int(d.get("product") or "0", 16)
    except ValueError:
        return ""
    name = "Vendor_%04x_Product_%04x.kl" % (vid, pid)
    got = _sh_out(adb, "ls %s" % _q(KL_DIR + "/" + name), 15).strip()
    return name if got.endswith(name) else ""


def _kl_path(name):
    """把用户给的文件名收敛成 /system/usr/keylayout 下的安全路径"""
    name = (name or "").strip().replace("\\", "/").split("/")[-1]
    if not name:
        raise ApiError("请指定键布局文件名，如 Vendor_0001_Product_0001.kl")
    if not name.endswith(".kl"):
        name += ".kl"
    if not re.match(r"^[A-Za-z0-9_.\-]+\.kl$", name):
        raise ApiError("文件名不合法：%s" % name)
    return KL_DIR + "/" + name


def _kl_bytes(adb, path):
    """读取键布局文件的原始字节，返回 (字节, 行尾)

    走 adb pull 而不是 `adb shell cat`：adb shell 在 Windows 上会分配 pty，
    把每个 \\n 翻成 \\r\\r\\n，文本模式读回来会被拆成两个换行 —— 行数直接翻倍，
    写回去每行还多一个空行（踩过：9241 字节被写成 9674）。pull 是纯字节传输，不受影响。
    """
    tmp = os.path.join(tempfile.gettempdir(),
                       "_stb_kl_read_%d.kl" % int(time.time() * 1000))
    try:
        r = adb.run(["pull", path, tmp], timeout=60)
        msg = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
        if r["code"] != 0 or not os.path.isfile(tmp):
            if "No such" in msg:
                raise ApiError("设备上没有这个键布局文件：%s" % path)
            if "Permission" in msg:
                raise ApiError("没有权限读取 %s，请先点「系统可写」并获取 root" % path)
            raise ApiError("读取 %s 失败：%s" % (path, msg[-160:] or "未知原因"))
        with open(tmp, "rb") as f:
            data = f.read()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return data, ("\r\n" if b"\r\n" in data else "\n")


def _kl_text(adb, path):
    """读成文本（行尾统一成 \\n，便于解析与显示）"""
    data, _ = _kl_bytes(adb, path)
    return data.decode("utf-8", "replace").replace("\r\n", "\n")


def _kl_map(text):
    """把 .kl 解析成 {扫描码: {name, flag, line}}"""
    out = {}
    for i, line in enumerate(text.splitlines(), 1):
        m = _KEY_LINE_RE.match(line)
        if m:
            out[int(m.group(1))] = {"name": m.group(2),
                                    "flag": (m.group(3) or "").strip(),
                                    "line": i}
    return out


def cmd_keycap(adb, args):
    """遥控器键值：采集 N 秒内按下的按键扫描码，并对照当前 .kl 映射"""
    seconds = int(args.get("seconds") or 20)
    seconds = max(3, min(seconds, 120))
    limit = max(20, min(int(args.get("max_events") or 400), 2000))

    devices = _input_devices(adb)
    if not devices:
        raise ApiError("读不到输入设备列表（/proc/bus/input/devices）")

    dev_path = (args.get("device") or "").strip()
    if not dev_path:
        d = _pick_remote(devices)
        dev_path = d["path"] if d else ""
    if not re.match(r"^/dev/input/event\d+$", dev_path or ""):
        raise ApiError("device 必须是 /dev/input/eventN 形式，当前为：%s" % (dev_path or "空"))

    # 采集必须让 getevent 直接输出到管道，由本进程实时收。
    # 不能 `> 文件` 再 kill：getevent 的 stdout 重定向到文件时是全缓冲（4KB），
    # 被 kill 掉不会 flush，文件是空的 —— 这是本功能踩过的坑。
    #
    # 整段采集期间独占 adb 串行锁：4.4 盒子同时只伺候一个 shell，界面上每 8 秒
    # 一次的设备巡检也走这把锁，拿不到锁它会返回「没查成」而不是「设备没了」。
    if not Adb._LOCK.acquire(timeout=30):
        raise ApiError("adb 正被其它任务占用，等它结束后再采集")
    try:
        proc = subprocess.Popen(
            adb.base() + ["shell", "getevent -c %d %s" % (limit, dev_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            **hidden_kw())
        chunks = []

        def reader():
            while True:
                try:
                    part = proc.stdout.read(512)
                except Exception:
                    break
                if not part:
                    break
                chunks.append(part)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        try:
            proc.wait(timeout=seconds)      # 收够 max_events 会自己退，否则到点杀掉
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=8)
            except Exception:
                pass
            th.join(timeout=3)
        raw = b"".join(chunks).decode("utf-8", "replace")
    finally:
        Adb._LOCK.release()

    keys, order = {}, []
    for line in raw.splitlines():
        m = _GETEVENT_RE.match(line.strip())
        if not m:
            continue
        etype = int(m.group(2), 16)
        code = int(m.group(3), 16)
        value = int(m.group(4), 16)
        if etype != 1 or value == 0:      # 只要 EV_KEY 的按下(1)与重复(2)
            continue
        if code not in keys:
            keys[code] = {"count": 0, "repeats": 0}
            order.append(code)
        if value == 1:
            keys[code]["count"] += 1
        else:
            keys[code]["repeats"] += 1

    kl = _current_kl(adb, devices, dev_path)
    mapping = {}
    if kl:
        try:
            mapping = _kl_map(_kl_text(adb, KL_DIR + "/" + kl))
        except ApiError:
            mapping = {}

    rows = []
    for code in order:
        e = keys[code]
        cur = mapping.get(code)
        rows.append({
            "code": code,
            "hex": "0x%02x" % code,
            "linux": linux_key_name(code),
            "count": e["count"],
            "repeats": e["repeats"],
            "android": cur["name"] if cur else "",
            "flag": cur["flag"] if cur else "",
            "mapped": bool(cur),
        })
    rows.sort(key=lambda r: r["code"])
    return {"ok": True, "device": dev_path,
            "device_name": next((x.get("name") for x in devices
                                 if x.get("path") == dev_path), ""),
            "duration": seconds, "kl": kl, "count": len(rows), "keys": rows,
            "devices": [{"path": x.get("path"), "name": x.get("name")} for x in devices]}


def cmd_keymap_list(adb, args):
    """遥控器键值：列出 .kl 文件 / 读某个文件的全部键映射 / 指出当前生效的是哪份"""
    name = (args.get("file") or "").strip()
    if name:
        path = _kl_path(name)
        text = _kl_text(adb, path)
        rows = [{"code": c, "android": v["name"], "flag": v["flag"], "line": v["line"]}
                for c, v in sorted(_kl_map(text).items())]
        return {"ok": True, "file": path.rsplit("/", 1)[-1], "path": path,
                "bytes": len(text.encode("utf-8")), "count": len(rows),
                "keys": rows, "content": text}

    ls = _sh_out(adb, "ls -l %s" % _q(KL_DIR), 30)
    files = []
    for line in ls.splitlines():
        m = _LS_RE.match(line.rstrip())
        if not m or not m.group("name").endswith(".kl"):
            continue
        files.append({"name": m.group("name"),
                      "size": int(m.group("size") or 0)})
    files.sort(key=lambda x: x["name"])

    devices = _input_devices(adb)
    active = {}
    for d in devices:
        k = _current_kl(adb, devices, d.get("path"))
        if k:
            active[d.get("path")] = k
    return {"ok": True, "dir": KL_DIR, "count": len(files), "files": files,
            "active": active,
            "devices": [{"path": x.get("path"), "name": x.get("name")} for x in devices]}


def cmd_keymap_set(adb, args):
    """遥控器键值：把某个扫描码改成别的 Android 键（也可新增或删除）"""
    dry = _flag(args.get("dry_run"), False)
    remove = _flag(args.get("remove"), False)

    name = (args.get("file") or "").strip()
    if not name:
        devices = _input_devices(adb)
        d = _pick_remote(devices)
        if not d:
            raise ApiError("找不到输入设备，请手动指定 file")
        name = _current_kl(adb, devices, d.get("path"))
        if not name:
            raise ApiError("这个输入设备没有对应的 .kl 文件，请手动指定 file")
    path = _kl_path(name)

    raw_code = str(args.get("code") or "").strip()
    if not raw_code:
        raise ApiError("请指定扫描码 code（采集结果里的 code，也可写 0x66）")
    try:
        code = int(raw_code, 16) if raw_code.lower().startswith("0x") else int(raw_code)
    except ValueError:
        raise ApiError("扫描码不是数字：%s" % raw_code)
    if not (0 <= code <= 767):
        raise ApiError("扫描码超出范围（0-767）：%d" % code)

    target = ""
    if not remove:
        target = _norm_android_key(args.get("key"))

    # 保留原文件的行尾风格，别顺手把 CRLF 改成 LF（会让整份文件字节数变化）
    data, eol = _kl_bytes(adb, path)
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    lines = text.splitlines()
    pat = re.compile(r"^\s*key\s+%d\s+" % code)
    old_line, idx = None, -1
    for i, line in enumerate(lines):
        if pat.match(line):
            old_line, idx = line, i
            break

    old_flag = ""
    if old_line is not None:
        m = _KEY_LINE_RE.match(old_line)
        old_flag = (m.group(3) or "").strip() if m else ""

    flag = (args.get("flag") or "").strip().upper()
    if not flag:
        flag = old_flag                      # 默认沿用原来的唤醒标志
    if flag and flag not in KL_FLAGS:
        raise ApiError("flag 只能是 %s" % " / ".join(KL_FLAGS))

    def make_line():
        s = "key %d   %s" % (code, target)
        if flag:
            s += " " * max(2, 16 - len(target)) + flag
        return s

    if remove:
        if old_line is None:
            raise ApiError("这份文件里没有扫描码 %d 的映射，无需删除" % code)
        new_lines = lines[:idx] + lines[idx + 1:]
        action = "remove"
    elif old_line is not None:
        new_lines = lines[:idx] + [make_line()] + lines[idx + 1:]
        action = "replace"
    else:
        new_lines = lines + [make_line()]
        action = "append"

    result = {
        "ok": True, "file": path.rsplit("/", 1)[-1], "path": path,
        "code": code, "hex": "0x%02x" % code, "linux": linux_key_name(code),
        "android": target or None, "flag": flag, "action": action,
        "before": old_line, "after": None if remove else make_line(),
        "dry_run": dry, "backup": None, "need_reboot": True,
    }
    if dry:
        result["note"] = "预览模式，文件未改动"
        return result

    # 1) 先备份原文件到 /sdcard，改坏了可以一键还原
    if not _is_root(adb):
        raise ApiError("改键布局需要 root，请先点「获取 root」")
    bak = "%s/%s.%s.bak" % (KL_BAK_DIR, path.rsplit("/", 1)[-1],
                            time.strftime("%Y%m%d-%H%M%S"))
    out = _sh_out(adb, "mkdir -p %s && cp -f %s %s && echo OK"
                  % (_q(KL_BAK_DIR), _q(path), _q(bak)), 30)
    if "OK" not in out:
        raise ApiError("备份原文件失败：%s" % (out.strip()[:200] or "权限不足"))
    result["backup"] = bak

    # 2) /system 必须是可写
    if _mount_state(adb).get("/system") != "rw":
        _sh_out(adb, "mount -o rw,remount /system", 30)
        if _mount_state(adb).get("/system") != "rw":
            raise ApiError("无法把 /system 挂成可写，请先在工具箱点「系统可写」")

    # 3) 推回设备并修好权限
    tmp = os.path.join(tempfile.gettempdir(),
                       "_stb_kl_%d.kl" % int(time.time() * 1000))
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(eol.join(new_lines) + eol)
    try:
        r = adb.run(["push", tmp, path], timeout=90)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if r["code"] != 0:
        err = ((r["stdout"] or "") + (r["stderr"] or "")).strip()
        raise ApiError("写入失败：%s" % (err.splitlines()[-1] if err else r["code"]))
    _sh_out(adb, "chmod 644 %s; chown 0:0 %s" % (_q(path), _q(path)), 20)

    # 4) 重新读回来核对，不能只信 push 的返回值
    verify = _kl_map(_kl_text(adb, path))
    got = verify.get(code)
    if remove:
        result["verified"] = got is None
    else:
        result["verified"] = bool(got) and got["name"] == target
    if not result["verified"]:
        raise ApiError("写进去了但核对不上，已中止。备份在 %s" % bak)
    return result


def cmd_keymap_restore(adb, args):
    """遥控器键值：从备份还原整份 .kl（默认取最新那份）"""
    name = (args.get("file") or "").strip()
    if not name:
        raise ApiError("请指定要还原的键布局文件，如 Vendor_0001_Product_0001.kl")
    fname = _kl_path(name).rsplit("/", 1)[-1]
    path = KL_DIR + "/" + fname

    want = (args.get("backup") or "").strip()
    if want:
        bak = KL_BAK_DIR + "/" + want.replace("\\", "/").split("/")[-1]
    else:
        out = _sh_out(adb, "ls %s" % _q(KL_BAK_DIR + "/"), 30)
        cand = [x.strip() for x in out.splitlines()
                if x.strip().startswith(fname + ".") and x.strip().endswith(".bak")]
        if not cand:
            raise ApiError("没有找到 %s 的备份（备份目录 %s）" % (fname, KL_BAK_DIR))
        bak = KL_BAK_DIR + "/" + sorted(cand)[-1]      # 时间戳命名，字典序即时间序

    if not _sh_out(adb, "ls %s" % _q(bak), 15).strip().endswith(bak.rsplit("/", 1)[-1]):
        raise ApiError("备份文件不存在：%s" % bak)
    if _mount_state(adb).get("/system") != "rw":
        _sh_out(adb, "mount -o rw,remount /system", 30)
        if _mount_state(adb).get("/system") != "rw":
            raise ApiError("无法把 /system 挂成可写，请先点「系统可写」")

    out = _sh_out(adb, "cp -f %s %s && chmod 644 %s && chown 0:0 %s && echo OK"
                  % (_q(bak), _q(path), _q(path), _q(path)), 30)
    if "OK" not in out:
        raise ApiError("还原失败：%s" % out.strip()[:200])
    return {"ok": True, "file": fname, "path": path, "from": bak,
            "keys": len(_kl_map(_kl_text(adb, path))), "need_reboot": True}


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
    "keycap": {
        "handler": cmd_keycap,
        "help": "遥控键值：采集 N 秒内按下的遥控器按键扫描码",
        "params": {"seconds": "采集多少秒，默认 20（3-120）",
                   "device": "输入设备，如 /dev/input/event0；不给则自动挑遥控器",
                   "max_events": "最多收多少个事件，默认 400"},
    },
    "keymap-list": {
        "handler": cmd_keymap_list,
        "help": "遥控键值：列出键布局文件 / 读某份文件的全部映射",
        "params": {"file": "文件名，如 Vendor_0001_Product_0001.kl；不给则只列文件"},
    },
    "keymap-set": {
        "handler": cmd_keymap_set,
        "help": "遥控键值：把某个扫描码改成别的 Android 键（可新增/删除）",
        "params": {"file": "键布局文件名，默认取当前遥控器那份",
                   "code": "扫描码（采集结果里的 code），可写 0x66",
                   "key": "目标 Android 键名，如 BACK / MEDIA_PLAY_PAUSE / 4",
                   "flag": "可选标志位 WAKE / WAKE_DROPPED / VIRTUAL / FUNCTION",
                   "remove": "true 表示删除这条映射",
                   "dry_run": "true 只预览不写盘"},
    },
    "keymap-restore": {
        "handler": cmd_keymap_restore,
        "help": "遥控键值：从备份还原整份键布局文件",
        "params": {"file": "要还原的键布局文件名",
                   "backup": "指定备份文件名，不给则取最新一份"},
    },
    "remount": {
        "handler": cmd_remount,
        "help": "系统可写：提权并把 / 与 /system 重挂为 rw",
        "params": {},
    },
    "adb-port": {
        "handler": cmd_adb_port,
        "help": "固化 ADB 网络端口（重启后仍生效）",
        "params": {"port": "端口，默认 5555"},
    },
    "apps": {
        "handler": cmd_apps,
        "help": "列出应用（system 预装 / third 第三方 / all 全部）",
        "params": {"kind": "system|third|all，默认 system"},
    },
    "install": {
        "handler": cmd_install,
        "help": "安装 APK：单个或批量，支持替换/降级/测试包/自动授权/装 SD 卡",
        "params": {"path": "单个 APK 路径",
                   "files": "多个 APK 路径（列表，批量时用）",
                   "replace": "替换已安装的旧版本（-r）",
                   "grant": "自动授予运行时权限（-g，需 Android 6.0+）",
                   "sdcard": "装到 SD 卡（-s，Android 8.0 起已废弃）",
                   "downgrade": "允许安装更低版本（-d）",
                   "test": "允许安装测试包（-t）"},
    },
    "ls": {
        "handler": cmd_ls,
        "help": "文件管理：列目录（名称/类型/大小/权限/时间）",
        "params": {"path": "目录路径，默认 /sdcard"},
    },
    "fread": {
        "handler": cmd_fread,
        "help": "文件管理：读文本文件内容",
        "params": {"path": "文件路径", "max_bytes": "最大字节数，默认 262144"},
    },
    "fwrite": {
        "handler": cmd_fwrite,
        "help": "文件管理：写入或新建文件（覆盖原内容）",
        "params": {"path": "文件路径", "content": "文本内容（UTF-8）"},
    },
    "mkdir": {
        "handler": cmd_mkdir,
        "help": "文件管理：新建目录",
        "params": {"path": "目录路径"},
    },
    "fdel": {
        "handler": cmd_fdel,
        "help": "文件管理：删除文件或目录（目录需 recursive=true）",
        "params": {"path": "文件/目录路径", "recursive": "目录递归删除"},
    },
    "push": {
        "handler": cmd_push,
        "help": "上传文件到设备（可批量）",
        "params": {"file": "本地文件路径",
                   "files": "多个本地文件（列表）",
                   "dest": "设备保存目录，默认 /sdcard/"},
    },
    "pull": {
        "handler": cmd_pull,
        "help": "从设备下载文件或目录到本地",
        "params": {"path": "设备上的完整路径",
                   "out": "本地保存目录",
                   "timeout": "超时秒数，默认 600"},
    },
    "app-list": {
        "handler": cmd_app_list,
        "help": "应用管理：包名/大小/版本/系统或用户/启用状态",
        "params": {"query": "按包名过滤",
                   "kind": "all|system|third",
                   "state": "all|enabled|disabled"},
    },
    "app-action": {
        "handler": cmd_app_action,
        "help": "卸载/恢复/禁用/启用预装应用",
        "params": {"pkgs": "包名，逗号分隔",
                   "action": "remove|restore|disable|enable"},
    },
    "proc-list": {
        "handler": cmd_proc_list,
        "help": "进程管理：进程表 + CPU/内存/温度",
        "params": {"query": "按进程名过滤", "apps_only": "只看应用进程"},
    },
    "proc-kill": {
        "handler": cmd_proc_kill,
        "help": "结束进程：按包名（force-stop）或 PID（kill -9）",
        "params": {"pkg": "包名", "pid": "单个 PID", "pids": "多个 PID（列表）"},
    },
    "adb-server": {
        "handler": cmd_adb_server,
        "help": "ADB 服务管理：start/stop/restart/status（影响本机所有设备）",
        "params": {"action": "start|stop|restart|status，默认 status"},
    },
    "key": {
        "handler": cmd_key,
        "help": "虚拟遥控：发送按键（up/down/left/right/ok/back/home/menu/power…）",
        "params": {"name": "按键名，见 KEY_CODES", "code": "直接指定 keycode",
                   "repeat": "连按次数"},
    },
    "text": {
        "handler": cmd_text,
        "help": "虚拟遥控：把文字输入到盒子当前焦点",
        "params": {"content": "要输入的文字"},
    },
    "bootanim": {
        "handler": cmd_bootanim,
        "help": "开机动画：info 查看 / backup 备份 / install 替换",
        "params": {"action": "info|backup|install", "image": "本地 zip（install）",
                   "target": "目标路径，默认 /data/local/bootanimation.zip",
                   "out": "输出目录（backup）"},
    },
    "wipe-data": {
        "handler": cmd_wipe_data,
        "help": "清 Data 分区（不可恢复，需 confirm=WIPE）",
        "params": {"confirm": "必须为 WIPE", "reboot": "清理后是否重启，默认 true"},
    },
    "wm": {
        "handler": cmd_wm,
        "help": "分辨率 / DPI：get / size / density / reset",
        "params": {"action": "get|size|density|reset", "value": "1920x1080 或 240"},
    },
    "logs": {
        "handler": cmd_logs,
        "help": "抓全量日志（logcat/dmesg/属性/分区/应用清单）",
        "params": {"out": "输出目录", "zip": "是否打包 zip，默认 true"},
    },
    "screencap": {
        "handler": cmd_screencap,
        "help": "截屏并保存到本地",
        "params": {"out": "输出目录"},
    },
    "size-check": {
        "handler": cmd_size_check,
        "help": "分区大小核对：块设备实际大小 vs 已有备份",
        "params": {"out": "备份目录，用于比对"},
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

    sp = sub.add_parser("keycap", help=COMMANDS["keycap"]["help"])
    sp.add_argument("--seconds", type=int, default=20)
    sp.add_argument("--device", help="输入设备，默认自动挑遥控器")
    sp.add_argument("--max-events", type=int, default=400)

    sp = sub.add_parser("keymap-list", help=COMMANDS["keymap-list"]["help"])
    sp.add_argument("--file")

    sp = sub.add_parser("keymap-set", help=COMMANDS["keymap-set"]["help"])
    sp.add_argument("--file")
    sp.add_argument("--code", required=True)
    sp.add_argument("--key")
    sp.add_argument("--flag")
    sp.add_argument("--remove", action="store_true")
    sp.add_argument("--dry-run", dest="dry_run", action="store_true")

    sp = sub.add_parser("keymap-restore", help=COMMANDS["keymap-restore"]["help"])
    sp.add_argument("--file", required=True)
    sp.add_argument("--backup")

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
