#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
stb_mcp.py —— 把 stb_api.py 的功能包成 MCP 服务器（stdio，JSON-RPC 2.0）

任何支持 MCP 的智能体（Claude Code / Cursor / Cline / 自研 Agent）把它接进去，
就能像调函数一样调这些机顶盒备份能力。零第三方依赖。

配置示例（客户端 JSON）：
  {
    "mcpServers": {
      "stb-backup": {
        "command": "python",
        "args": ["C:\\\\path\\\\to\\\\stb_mcp.py"],
        "env": {"STB_ADB": "C:\\\\Android\\\\platform-tools\\\\adb.exe"}
      }
    }
  }

手测：
  echo {"jsonrpc":"2.0","id":1,"method":"tools/list"} | python stb_mcp.py
"""

import json
import sys
import traceback

import stb_api

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "stb-backup-tool", "version": stb_api.VERSION}

# JSON Schema 类型按参数名猜，够用即可
_BOOL_HINT = ("gzip", "quiet", "resume", "common_only", "supported", "zip", "reboot",
              "replace", "grant", "sdcard", "downgrade", "test", "recursive",
              "dry_run", "remove")

# 这几个是计数/时长，标成 integer 智能体才知道填数字
_INT_HINT = ("port", "chunk_mb", "workers", "timeout", "max_bytes",
             "seconds", "max_events")


def tool_schema(name, meta):
    props = {}
    for pname, desc in meta.get("params", {}).items():
        ptype = "boolean" if pname in _BOOL_HINT else (
            "integer" if pname in _INT_HINT else "string")
        if pname in ("partitions", "files"):
            ptype = "array"
            props[pname] = {"type": "array", "items": {"type": "string"},
                            "description": desc + "（也可传逗号分隔的字符串）"}
            continue
        props[pname] = {"type": ptype, "description": desc}
    # 每台工具都能指定目标设备：adb 同时连着盒子和模拟器时不指定会报 more than one device
    props["serial"] = {"type": "string",
                       "description": "目标设备串号，如 192.168.1.100:5555；"
                                      "电脑上同时有多个 adb 设备时必填"}
    props["adb"] = {"type": "string", "description": "adb 可执行文件路径，默认自动查找"}
    required = [k for k in meta.get("params", {})
                if k in ("ip", "partitions", "out", "cmd", "name")]
    return {
        "name": name.replace("-", "_"),
        "description": meta["help"],
        "inputSchema": {"type": "object", "properties": props, "required": required,
                        "additionalProperties": False},
    }


TOOL_MAP = {name.replace("-", "_"): name for name in stb_api.COMMANDS}


def tools_list():
    return [tool_schema(n, m) for n, m in stb_api.COMMANDS.items()]


def call_tool(tool_name, arguments):
    real = TOOL_MAP.get(tool_name)
    if not real:
        return {"content": [{"type": "text", "text": json.dumps(
            {"ok": False, "error": "未知工具：%s" % tool_name}, ensure_ascii=False)}],
            "isError": True}
    try:
        args = dict(arguments or {})
        serial = args.pop("serial", None) or None
        adb_path = args.pop("adb", None) or None
        res = stb_api.api_call(real, args, adb_path=adb_path, serial=serial)
        text = json.dumps(res, ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": not res.get("ok", False)}
    except stb_api.ApiError as e:
        return {"content": [{"type": "text", "text": json.dumps(
            {"ok": False, "error": str(e)}, ensure_ascii=False)}], "isError": True}
    except Exception as e:
        return {"content": [{"type": "text", "text": json.dumps(
            {"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
            ensure_ascii=False)}], "isError": True}


def handle(req):
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": tools_list()}}
    if method == "tools/call":
        return {"jsonrpc": "2.0", "id": rid,
                "result": call_tool(params.get("name"), params.get("arguments") or {})}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"prompts": []}}
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": "Method not found: %s" % method}}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            out.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": -32700, "message": "Parse error"}}) + "\n")
            out.flush()
            continue
        try:
            resp = handle(req)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            resp = {"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32603, "message": str(e)}}
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    main()