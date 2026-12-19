# 小乐机器人 USB ADB、SSH 与热点接入

本指南用于 Windows 开发机通过 USB 进入小乐机器人，并在 Wi-Fi 地址未知或变化时保持可管理。
机器人是 Buildroot Linux，不是普通 Android；ADB 只是 USB 调试传输层。

## 结论先行

- ADB 可执行文件：`.tools\platform-tools\adb.exe`
- 当前设备序列号：`32815561120a0e9002de9e2b0012004`
- ADB shell 需要先执行 `adb shell auth`；调试密码保存在本机忽略文件
  `.tools/ROBOT_USB_ACCESS.local.md`，不要写入日志、提交或聊天转发。
- `usb0` 当前没有 IPv4 地址，不能猜一个 USB IP 直接 SSH。
- 正确的 USB SSH 方法是：ADB 转发本机 TCP 2222 到机器人 TCP 22，然后 SSH 到
  `root@127.0.0.1:2222`。
- 热点 DHCP 地址会变化。不要继续假设 `192.168.137.169`；每次用
  `wpa_cli -i wlan0 status` 读取当前 `ip_address`。

以下命令都从仓库根目录 `D:\projects\m1-robot` 执行。

## 1. 检查并认证 ADB

```powershell
$adb = '.\.tools\platform-tools\adb.exe'
& $adb devices -l
& $adb shell auth
& $adb shell 'id; hostname'
```

成功结果应包含一个状态为 `device` 的设备，随后输出 `uid=0(root)` 与 `buildroot`。
若状态为 `offline`，先重新插拔 USB，再执行：

```powershell
& $adb kill-server
& $adb start-server
& $adb devices -l
& $adb shell auth
```

不要运行 `adb tcpip 5555`：本项目不需要把 ADB 暴露到热点网络。

## 2. 通过 USB 建立 SSH

```powershell
$adb = '.\.tools\platform-tools\adb.exe'
& $adb forward tcp:2222 tcp:22
& $adb forward --list
ssh -p 2222 `
  -o UserKnownHostsFile=.tools/robot_usb_known_hosts `
  -o StrictHostKeyChecking=accept-new `
  root@127.0.0.1
```

当前开发机已经验证 SSH key 登录成功；若其他机器没有对应私钥，使用本机忽略文件中记录的
root 密码。不要把密码放在 `ssh` 命令参数、脚本参数或日志里。

该端口转发只在当前 ADB server 生命周期内有效。USB 重连或 `adb kill-server` 后重新执行
`adb forward`。删除转发：

```powershell
& $adb forward --remove tcp:2222
```

## 3. 判断机器人是否已经连上热点

先检查，不要一上来就重写配置：

```powershell
& $adb shell 'wpa_cli -i wlan0 status; ip -4 -brief addr show wlan0; ip route'
```

只有同时满足以下条件才算已联网：

- `wpa_state=COMPLETED`
- 有非空 `ssid=`
- 有 `ip_address=`
- `ip route` 有 `default via ... dev wlan0`

2026-12-13 实测机器人已经连接 Windows 热点，地址为 `192.168.137.13/24`、网关为
`192.168.137.1`。这是 DHCP 结果，不是固定地址。

## 4. 切换到新的 WPA2 热点

不要手工把热点明文密码拼进 `adb shell "..."`，否则容易进入进程列表和终端历史。使用仓库脚本：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File `
  .\scripts\connect-robot-hotspot.ps1 `
  -Ssid '你的热点名称'
```

脚本会一次性说明用途，然后安全提示输入热点密码。它会：

1. 验证只有一台已授权 ADB 设备；
2. 再次执行 ADB shell 认证；
3. 备份 `/userdata/wpa_supplicant.conf`；
4. 通过 `wpa_cli` 添加并选择新网络；
5. 等待 `COMPLETED`、IP 和默认路由；
6. 成功后才持久化配置；失败则删除新条目并选回原网络。

切换 Wi-Fi 不影响 USB ADB，因此即使热点密码错误，也能继续通过 USB 修复。不要直接覆盖
`/userdata/wpa_supplicant.conf`，也不要停止 `wpa_supplicant`。

## 5. 获得新 IP 后的直接 SSH

当开发机与机器人在同一热点，读取 `ip_address` 后可以直接连接：

```powershell
ssh root@<wpa_cli 返回的 ip_address>
```

若直接 SSH 不通，先保留 USB SSH，依次检查：

```bash
wpa_cli -i wlan0 status
ip -4 addr show wlan0
ip route
ss -lntp | grep ':22 '
```

不要根据历史文档继续尝试旧 IP。热点租约变化只影响 Wi-Fi 直连，不影响
`127.0.0.1:2222` 的 USB SSH。

## 给其他 Agent 的最短操作摘要

> 在仓库根目录使用 `.tools\platform-tools\adb.exe`。先运行 `adb devices -l` 和
> `adb shell auth`，认证信息只从 `.tools/ROBOT_USB_ACCESS.local.md` 读取。USB 没有可直接
> SSH 的 IP；运行 `adb forward tcp:2222 tcp:22`，再 `ssh -p 2222 root@127.0.0.1`。
> 进入后用 `wpa_cli -i wlan0 status` 读取真实热点状态和 DHCP 地址，不要假定旧 IP。
> 需要切换热点时运行 `scripts/connect-robot-hotspot.ps1 -Ssid '<SSID>'`，让脚本安全提示输入
> 密码并负责备份、验证和失败回滚；不要手改 wpa_supplicant 配置。

