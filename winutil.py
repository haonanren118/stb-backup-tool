#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""winutil.py —— 让子进程不弹黑框。

GUI 版（console=False）的 exe 调用 adb / powershell / update.exe / dtc 这类
控制台程序时，Windows 会给每个子进程新建一个控制台窗口，于是满屏闪 cmd。
统一用 CREATE_NO_WINDOW + STARTF_USESHOWWINDOW(SW_HIDE) 把它们藏掉。
"""

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000
SW_HIDE = 0


def hidden_kw():
    """返回可直接 ** 展开给 subprocess 的参数。"""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    return {"creationflags": CREATE_NO_WINDOW, "startupinfo": si}