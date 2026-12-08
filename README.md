# 机顶盒备份工具（STB Backup Tool）

Windows 平台上的机顶盒分区备份工具，图形界面 + 命令行 + MCP 服务三合一。通过 ADB 或芯片厂商的 USB 下载模式，把机顶盒的分区镜像完整备份到电脑，并支持备份后 MD5 校验。

当前版本 **v0.0.7**。

## 功能

- 自动 / 手动连接设备，读取型号、品牌、芯片、Android 版本、SDK、平台
- 读取设备全部分区并显示路径与大小，按分区勾选备份
- 快速流式、稳定断点续传、多分区并行三种备份模式
- 底部全宽进度条实时显示百分比与当前分区，完成后弹出汇总（成功数 / 用时 / 保存位置）
- 备份后 MD5 校验（可选）、gzip 压缩（可选）
- 运行日志自动落盘，便于远程排查
- 一键导出 `partition.xml`
- USB 直连烧录模式（晶晨 / 瑞芯微 / 全志，海思受官方工具限制）
- 内置 MCP 服务，可被支持 MCP 的智能体直接调用
- 工具箱：分区大小核对、系统可写、ADB 端口固化、应用管理、进程管理、应用安装、文件传送、文件管理、换开机动画、改分辨率 / DPI、抓全量日志、截屏、清 Data 分区、虚拟遥控、遥控键值、ADB 服务
- 虚拟遥控：屏幕上直接按方向 / OK / 返回 / 主页，不用找实体遥控器
- 遥控键值：采集遥控器实际按下的扫描码，把某个键改映射成别的 Android 键（或删掉映射），改前自动备份、可一键还原
- 安装包自带 adb，目标电脑无需安装 platform-tools

## 界面

主界面分为连接、设备信息、保存路径、分区列表、日志五个区域。分区列表标注「已勾选 / 总数」，类型列区分设备树分区（DTB）与芯片厂商（Amlogic / Rockchip / Allwinner / HiSilicon）。

## 连接方式

### ADB 模式（网络 / USB 调试）

适用面最广，晶晨、瑞芯微、全志、海思等方案只要系统开放 ADB 即可使用。

1. 盒子：设置 → 关于本机 → 连续点击「版本号」开启开发者选项 → 打开「USB 调试」或「ADB 网络调试」
2. 填入盒子 IP 与端口（默认 5555），或点「扫描局域网」自动查找
3. 点「检测设备」，状态显示「ADB 已连接」即成功

### USB 直连

盒子进入芯片厂商的 USB 烧录模式后，由程序直接与芯片通信。

| 厂商 | 依赖 | 说明 |
|---|---|---|
| 晶晨 Amlogic | 随包 `update.exe` | 功能完整，读写分区 |
| 瑞芯微 Rockchip | `rkdeveloptool.exe` | 放入 `bin/` 目录后可用 |
| 全志 Allwinner | `xfel.exe` | 放入 `bin/` 目录，主要支持内存 / SPI |
| 海思 HiSilicon | 无命令行工具 | 请使用 ADB 模式或官方 HiTool |

厂商工具不随仓库分发，需自行下载后放入 `bin/` 目录，详见 [`bin/厂商工具放置说明.txt`](bin/厂商工具放置说明.txt)（仓库中提供该说明，工具本体请自备）。

## 快速开始（源码运行）

```bash
git clone <本仓库地址>
cd stb-backup-tool
python stb_gui.py            # 启动图形界面
python stb_api.py info       # 命令行：读取设备信息
python selftest.py           # 离线自检（无需真机）
```

需要 Python 3.10 及以上，图形界面依赖标准库 `tkinter`；`Pillow` 仅用于生成图标。

### 命令行

```bash
python stb_api.py devices                       # 列出 ADB 设备
python stb_api.py connect --ip 192.168.1.10     # 连接设备
python stb_api.py partitions --supported        # 列出分区
python stb_api.py backup --partitions boot,dtb  # 备份指定分区
python stb_api.py --help                        # 全部命令
```

## MCP 服务

程序内置 MCP（stdio，JSON-RPC 2.0）服务，共 48 个工具，可被 Claude Code、Cursor、Cline、Cherry Studio 等客户端调用：

```json
{
  "mcpServers": {
    "stb-backup": {
      "command": "python",
      "args": ["/path/to/stb_mcp.py"]
    }
  }
}
```

打包后的 exe 可直接用 `机顶盒备份工具.exe mcp` 启动同一服务。

## 从源码打包

```bash
pip install pyinstaller pillow
pyinstaller --noconfirm "机顶盒备份工具.spec"
```

产物在 `dist/机顶盒备份工具/`，整个目录一起分发，`_internal` 不可缺失。

想带上包内 adb：把 platform-tools 的 `adb.exe`、`AdbWinApi.dll`、`AdbWinUsbApi.dll` 放进 `bin/` 再打包。不放也能用，程序会退回使用系统 `PATH` 里的 adb。

## 目录结构

```
stb_gui.py      图形界面（Tkinter，自绘表格与按钮）
stb_api.py      核心能力与命令行（ADB 通道）
usb_direct.py   USB 直连通道（晶晨 / 瑞芯微 / 全志）
stb_mcp.py      MCP 服务（stdio）
winutil.py      Windows 子进程无窗口封装
selftest.py     离线自检脚本
遥控键值_使用说明.md  遥控器扫描码采集与改映射的完整说明
docs/           安装与使用说明（docx）、历次发行说明
```

## 已知限制

- USB 直连需盒子进入芯片的烧录模式（通常断电后按住复位孔再上电），正常开机状态下插 USB 不会枚举成下载设备
- 瑞芯微、全志通道需要外部命令行工具，且未在真机上完成全流程验证
- 海思无命令行接口，USB 直连不支持
- 需要 root 的读取场景依赖设备已 root
- 程序未做代码签名，部分杀毒软件可能误报

## 故障排查

- 运行日志：`%APPDATA%\STBBackupTool\app.log`（超过 2MB 自动轮转为 `app.log.1`），反馈问题请附该文件
- 崩溃日志：`%APPDATA%\STBBackupTool\error.log`
- 日志里出现「MD5 校验不一致」的镜像不要用于救砖：说明读取的数据与设备端不一致

## 免责声明

本工具仅用于备份自己拥有或已获授权的设备。因使用本工具造成的设备损坏、数据丢失或其他损失，由使用者自行承担。

## 许可

MIT License，详见 [LICENSE](LICENSE)。