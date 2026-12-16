# UU 远程 KDE Wayland 兼容层

本目录是本项目与 `packaging/arch/PKGBUILD` 一起构建出 `uuyc-kde` 包的兼容层源码：Python 桥接、两个 C 组件、systemd 用户单元与自检测试。它不提供独立安装脚本，安装方式见[根 README](../README.md)。

包内同时包含从官方 `.deb` 解出的 UU 客户端（由第三方重新打包、非官方维护），客户端安装目录为 `/opt/uuyc`。

## 验证状态

- 支持环境：Arch 系、KDE Plasma Wayland、x86_64。
- `sh test.sh` 覆盖桥接 D-Bus 分派、Wayland 代理转发、剪贴板桥（X11 与原生 Wayland）、几何/缩放/旋转转换和桌面总线身份（bus-probe），并校验两个 systemd 用户单元。
- 其他发行版、KDE 与客户端版本未经验证。兼容层依赖客户端使用的 Mutter 私有接口，不保证未来版本兼容。
- 已验证锁屏状态下可以从远程查看并解锁，以及通过远控修改分辨率与显示缩放（每个逻辑显示器对应单个物理输出；镜像/跨屏、增删显示器、修改主屏等复杂布局返回 `NotSupported`）。修改分辨率/缩放/布局后会保留远控与 Portal 会话，通过 `MonitorsChanged` 自动更新流几何与输入坐标，不需要在手机端手动重连。登录界面和无人登录远控不在验证范围内。
- 已知限制：在当前 Linux 端，通过 Android 客户端修改被控端分辨率后，可能无法再切回被控端原本的默认分辨率（实测机型默认为 1920×1080，其他分辨率同理）。该问题属于当前 Linux 端问题，不是手机端问题，清除手机端 UU 应用数据也无法恢复；Android/HarmonyOS 客户端“跟随被控端”入口在部分版本还可能提示需要更新被控端。临时处理步骤见根 README 的[临时解决方案](../README.md#临时解决方案分辨率切不回被控端默认分辨率)。

## 构建内容

`build.sh` 编译两个 C 组件，`scripts/` 提供 Python 桥接，`systemd/` 提供用户单元。`package()` 另外会解包客户端 `.deb`、给 `uuyc-gui-session-start` 插入启动钩子、把 bus 预加载写进 `uuyc.service`，并安装客户端的 tmpfiles 与许可证。

## 文件及用途

| 文件 | 用途 |
| --- | --- |
| `scripts/uuyc-kde-bridge.py` | Mutter D-Bus 接口、KDE Portal 取屏输入、Wayland 转发端点 |
| `scripts/desktop_backend.py` | KScreen 查询与 Plasma 环境判断 |
| `scripts/portal_state.py` | Portal restore token 的安全读取与持久化 |
| `scripts/probe-wayland-portal.py` | 开发期 Wayland/Portal 诊断工具（不随包安装，需要另建 native-presenter） |
| `src/uuyc_kde_bus.c` | UU 后台连接桌面总线的身份修正及 Wayland 端点选择 |
| `src/uu_clipboard_bridge.c` | UU 客户端与 KDE Wayland 剪贴板适配（`--auto` / `--native-x11`） |
| `build.sh` | 编译两个 C 组件 |
| `systemd/` | 两个用户单元（安装到 `/usr/lib/systemd/user/`） |
| `test.sh` | 隔离测试与服务单元校验 |

代码沿用项目许可证，见 `LICENSE`（AGPL-3.0）；Wayland 协议的授权声明保留在 XML 内。

## 检查与测试

```sh
systemctl --user status uuyc-kde-bridge uuyc-kde-clipboard
journalctl --user -u uuyc-kde-bridge -u uuyc-kde-clipboard -n 40 --no-pager
systemctl status uuyc.service
```

`portal_ready` 表示取得共享授权；`remote_session_created`、`capture_session_created` 和
`pipewire_stream_announced` 表示 UU 客户端已开始使用取屏接口；最终以控制端实际显示和操作为准。
剪贴板日志记录格式大小和摘要，不记录文本内容。

可选自动测试需要额外安装 `xorg-server-xvfb`、`xclip`、`xorg-xprop` 和 `kwin`：

```sh
sh test.sh
```

剪贴板测试使用独立的虚拟 KWin/Xvfb，不连接真实桌面的剪贴板。依赖缺失时相关测试会显示跳过，
不要将跳过视为验证通过。`bus-probe` 是可选的真实桌面总线身份测试，不自动以 root 执行。

## 卸载

```sh
sudo pacman -R uuyc-kde
```

不需要额外命令：卸载会同时移除客户端本体、`uuyc.service`/socket、兼容单元与二进制文件；
`pre_remove` 会停止 socket 和正在运行的客户端。运行中的兼容服务在注销时停止。
`~/.local/state/uuyc-kde/` 里的 Portal 授权状态和 UU 账号数据会保留，可按需手动删除。
包安装位置为 `/opt/uuyc/`、`/usr/lib/uuyc/`、`/usr/lib/uuyc-kde/`、
`/usr/lib/systemd/{user,system}/` 和 `/usr/bin/uuyc-kde-check`。
