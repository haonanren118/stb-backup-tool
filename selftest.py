#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selftest.py —— 没有真机时验证 stb_api 的逻辑（假 adb 返回真实格式的文本）

跑法： python selftest.py
验证点：
  1. by-name + /proc/partitions 解析
  2. getprop / 芯片 / EMMC 容量
  3. stream / stable / parallel 三种备份模式产出的内容与 MD5 是否与"设备端"一致
  4. partition.xml 生成
"""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile

import stb_api

FAKE_BY_NAME = """total 0
lrwxrwxrwx 1 root root 21 2024-01-01 12:00 boot -> /dev/block/mmcblk0p13
lrwxrwxrwx 1 root root 21 2024-01-01 12:00 dtb -> /dev/block/mmcblk0p1
lrwxrwxrwx 1 root root 21 2024-01-01 12:00 logo -> /dev/block/mmcblk0p9
lrwxrwxrwx 1 root root 21 2024-01-01 12:00 system -> /dev/block/mmcblk0p17
lrwxrwxrwx 1 root root 21 2024-01-01 12:00 userdata -> /dev/block/mmcblk0p23
"""

FAKE_PROC_PARTS = """major minor  #blocks  name

 179        0    7634944 mmcblk0
 179        1       8192 mmcblk0p1
 179        9      16384 mmcblk0p9
 179       13      32768 mmcblk0p13
 179       17    2097152 mmcblk0p17
 179       23    3145728 mmcblk0p23
"""

FAKE_CMDLINE = "androidboot.hardware=amlogic partition=dtb normal misc=normal boot=normal logo=normal recovery=normal"

# 假设备数据：每个分区一块可复现的字节流（按 1MB 步进，够快）
def fake_blob(size, seed):
    out = bytearray()
    block = hashlib.sha256(seed.encode()).digest()
    chunk = bytearray()
    while len(chunk) < (1 << 20):
        block = hashlib.sha256(block).digest()
        chunk.extend(block)
    step = bytes(chunk)
    while len(out) < size:
        out.extend(step)
    return bytes(out[:size])


class FakePopen(object):
    def __init__(self, data):
        self.stdout = io.BytesIO(data)
        self.stderr = io.BytesIO(b"")
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass


class FakeAdb(object):
    """只回答 stb_api 会问到的那几条命令"""

    def __init__(self):
        self.size_map = {}
        for line in FAKE_PROC_PARTS.splitlines():
            cols = line.split()
            if len(cols) == 4 and cols[3] != "mmcblk0" and cols[2].isdigit():
                self.size_map["/dev/block/" + cols[3]] = int(cols[2]) * 1024

    def _data_for(self, path):
        if not hasattr(self, "_cache"):
            self._cache = {}
        if path not in self._cache:
            size = self.size_map.get(path, 65536)
            self._cache[path] = fake_blob(size, path)
        return self._cache[path]

    def shell(self, cmdline, timeout=60):
        text = cmdline.strip()
        if text.startswith("ls -l /dev/block/by-name"):
            return {"code": 0, "stdout": FAKE_BY_NAME, "stderr": ""}
        if text.startswith("ls -l /dev/block/platform"):
            return {"code": 0, "stdout": "", "stderr": ""}
        if text == "cat /proc/partitions":
            return {"code": 0, "stdout": FAKE_PROC_PARTS, "stderr": ""}
        if text == "cat /proc/cmdline":
            return {"code": 0, "stdout": FAKE_CMDLINE, "stderr": ""}
        if text.startswith("echo"):
            pairs = {"ro.product.model": "X96Max_Plus2_AI", "ro.product.brand": "X96",
                     "ro.build.version.release": "11", "ro.build.version.sdk": "30",
                     "ro.board.platform": "amlogic", "ro.product.board": "franklin",
                     "ro.hardware": "amlogic"}
            out = "".join('%s=%s\n' % (k, pairs[k]) for k in pairs)
            return {"code": 0, "stdout": out, "stderr": ""}
        if text.startswith("cat /proc/msp/sys"):
            return {"code": 0, "stdout": "chip: S905X3\n", "stderr": ""}
        if text.startswith("cat /proc/device-tree"):
            return {"code": 1, "stdout": "", "stderr": "No such file"}
        if text.startswith("cat /proc/cpuinfo"):
            return {"code": 0, "stdout": "Hardware : Amlogic\n", "stderr": ""}
        if text.startswith("blockdev --getsize64 /dev/block/mmcblk0"):
            return {"code": 0, "stdout": "7818182656\n", "stderr": ""}
        if text.startswith("blockdev --getsize64"):
            dev = text.split()[-1]
            return {"code": 0, "stdout": "%d\n" % self.size_map.get(dev, 0), "stderr": ""}
        if text == "id":
            return {"code": 0, "stdout": "uid=0(root) gid=0(root)\n", "stderr": ""}
        if text.startswith("md5sum"):
            dev = text.split()[-1]
            return {"code": 0, "stdout": hashlib.md5(self._data_for(dev)).hexdigest() + "  " + dev + "\n",
                    "stderr": ""}
        if text.startswith("setenforce") or text.startswith("mount"):
            return {"code": 0, "stdout": "", "stderr": ""}
        return {"code": 0, "stdout": "", "stderr": ""}

    def sh(self, cmdline, timeout=60):
        r = self.shell(cmdline, timeout)
        return r["stdout"]

    def run(self, args, timeout=60, text=True):
        if args[:1] == ["devices"]:
            return {"code": 0, "stdout": "List of devices attached\n192.168.1.10:5555\tdevice\n\n", "stderr": ""}
        return {"code": 0, "stdout": "", "stderr": ""}

    def exec_out(self, cmdline, timeout=None):
        # 支持：dd if=<dev> bs=4M[ skip=N]
        toks = cmdline.split()
        dev = [t.split("=", 1)[1] for t in toks if t.startswith("if=")][0]
        skip = 0
        bs = 4 * 1024 * 1024
        for t in toks:
            if t.startswith("skip="):
                skip = int(t.split("=", 1)[1])
            if t.startswith("bs="):
                v = t.split("=", 1)[1]
                bs = int(v[:-1]) * 1024 * 1024 if v.upper().endswith("M") else int(v)
        data = self._data_for(dev)
        start = skip * bs
        return FakePopen(data[start:])


def check(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" -> " + str(extra)) if extra else ""))
    return cond


def main():
    fake = FakeAdb()
    out_dir = tempfile.mkdtemp(prefix="stb_selftest_")
    ok = True
    try:
        print("[1] 分区表解析")
        table = stb_api.collect_partitions(fake)
        ok &= check("识别到 5 个分区", table["count"] == 5, table["count"])
        names = {p["name"]: p for p in table["partitions"]}
        ok &= check("boot 大小 = 32768*1024", names["boot"]["size"] == 32768 * 1024,
                    names["boot"]["size"])
        ok &= check("boot 路径正确", names["boot"]["path"] == "/dev/block/mmcblk0p13",
                    names["boot"]["path"])
        ok &= check("bootargs 已解析", "partition=dtb" in table["bootargs"])

        print("[2] 设备信息")
        info = stb_api.cmd_info(fake, {})
        ok &= check("型号", bool(info["model"]), info["model"])
        ok &= check("芯片", info["chip"] == "Amlogic", info["chip"])
        ok &= check("EMMC 容量", info["emmc_bytes"] == 7818182656, info["emmc_bytes"])
        ok &= check("root 判定", info["root"] is True, info["shell_id"])

        print("[3] 三种备份模式（内容 + MD5 必须与设备端一致）")
        # 只给实际被测的小分区算期望值：system/userdata 是 GB 级，
        # 一次性全量生成会把内存打爆（这正是旧版自测卡死的真因）
        test_names = ("boot", "logo", "dtb")
        expect = {n: hashlib.md5(fake._data_for(names[n]["path"])).hexdigest()
                  for n in test_names}

        r1 = stb_api.backup_one(fake, "boot", out_dir, "stream", True, quiet=True)
        ok &= check("stream: 原始数据 MD5 与设备一致", r1["md5_raw"] == expect["boot"], r1["md5_raw"])
        ok &= check("stream: 产出 .img.gz", r1["file"].endswith(".img.gz"))
        ok &= check("stream: 压缩文件 MD5 可信", r1["md5_file"] == stb_api.local_md5(r1["file"]))

        r2 = stb_api.backup_one(fake, "logo", out_dir, "stable", True, quiet=True)
        ok &= check("stable: 分块后 MD5 一致", r2["md5_raw"] == expect["logo"], r2["md5_raw"])

        r3 = stb_api.cmd_backup(fake, {"partitions": "dtb,boot", "out": out_dir,
                                       "mode": "parallel", "gzip": True, "quiet": True,
                                       "verify": True})
        ok &= check("parallel: 两个都成功", len(r3["success"]) == 2 and not r3["failed"],
                    r3["message"])
        for item in r3["success"]:
            ok &= check("parallel: %s MD5 一致" % item["partition"],
                        item["md5_raw"] == expect[item["partition"]], item["md5_raw"])
            ok &= check("parallel: %s 设备端校验通过" % item["partition"],
                        item.get("verified") is True, item.get("device_md5"))

        print("[4] 无压缩模式 + 本地 MD5")
        r4 = stb_api.backup_one(fake, "dtb", out_dir, "stream", False, quiet=True)
        ok &= check("no-gzip: 产出 .img", r4["file"].endswith(".img"))
        ok &= check("no-gzip: 本地重算 MD5 一致",
                    stb_api.local_md5(r4["file"]) == expect["dtb"])

        print("[5] 设备端 MD5 校验")
        m = stb_api.cmd_md5(fake, {"file": r4["file"], "partition": "dtb"})
        ok &= check("本地与设备 MD5 匹配", m.get("match") is True, m)

        print("[6] partition.xml")
        x = stb_api.cmd_partition_xml(fake, {"dir": out_dir, "backup_dir": out_dir})
        content = open(x["file"], encoding="utf-8").read()
        ok &= check("xml 含 boot 且带 file 属性",
                    'name="boot"' in content and 'file="boot.img.gz"' in content)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)

    print("\n结果：", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
