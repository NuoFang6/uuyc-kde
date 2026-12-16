# uuyc-kde

针对 KDE + Wayland 进行修复的网易 UU 远程 Linux 客户端

本项目只面向 Arch 系 + KDE + Wayland 环境用户，以 Arch 包分发，由 pacman 管理。

注意：本项目内含从官方 `.deb` 重新打包的 UU 客户端，并非网易官方维护的软件包。

## 安装

### 方式一：GitHub Release 的 Arch 包（推荐）

从 [Releases](https://github.com/springtwr/uuyc-kde/releases) 下载 `.pkg.tar.zst` 并安装
```sh
sudo pacman -U ./uuyc-kde_<version>_linux_amd64.pkg.tar.zst
```

### 方式二：克隆仓库本地打包

```sh
git clone https://github.com/springtwr/uuyc-kde
cd uuyc-kde/packaging/arch
makepkg -si
```

PKGBUILD 从本地 git 仓库取源码，因此本地改动要先提交再构建。

安装后无需任何额外设置。兼容服务会在启动 UU 客户端时由客户端启动脚本拉起。首次启动会在 KDE 弹出屏幕共享授权框，勾选「记住」即可。

## 卸载

```sh
sudo pacman -R uuyc-kde
```

升级或卸载会停止客户端与 `uuyc.socket`，当前远控会短暂断开；账号数据和 Portal 授权会保留。

## 使用

安装后正常打开 UU 远程客户端即可使用，以下命令可检查兼容服务状态：

|命令|用途|
|---|---|
|`uuyc-kde-check status`|查看两个兼容服务（`uuyc-kde-bridge`、`uuyc-kde-clipboard`）当前是否在运行|
|`uuyc-kde-check doctor`|打印这两个服务最近的日志，用于排查取屏、授权或剪贴板问题|

## 已修复的问题

| 问题 | 现象 | 修法 |
| --- | --- | --- |
| 分数缩放下的指针偏移 | 125% 缩放时鼠标落点系统性偏右下 | `NotifyPointerMotionAbsolute` 转发前按显示器缩放折算到合成器逻辑坐标 |
| 输出查询超时判死 | 插拔显示器或改分辨率后远控永久失效 | `kscreen-doctor` 超时改为退避重试，而非直接判定无显示器 |
| 会话撤销后无法恢复 | `Could not register app ID: Connection already associated with an application ID` | Portal `Register` 只做一次；会话被撤销后异步重新授权（指数退避，最多 5 次） |
| 布局变化导致手机端断连 | 修改分辨率/缩放/旋转后远控断开，需要在手机端手动重连 | 保留 Mutter 会话与 Portal 授权，按 `MonitorsChanged` 更新流几何，不再发送 `Closed` |
| 分数缩放后无法取屏 | 1600×900 + 150% 时提示 `-1: native capture target is unavailable` | 使用 physical layout-mode 上报物理流尺寸，避免逻辑尺寸乘回缩放产生 1 像素取整偏差 |

## 实现原理与能力边界

- 网易 UU 远程官方 Linux 版通过 GNOME Mutter 的私有 D-Bus 接口（`RemoteDesktop`、`ScreenCast`、`DisplayConfig`）支持 Wayland；当前包内的 UU GUI 仍通过 XWayland 运行（官方 Qt 包未带 Wayland 平台插件）。
- 本兼容包在 KDE Wayland 上冒充这些 Mutter 接口，将其转换为 `xdg-desktop-portal` 的 `RemoteDesktop` / `ScreenCast` 与 PipeWire 取屏；剪贴板桥使用 KWin 的 `ext-data-control-v1` 与 XWayland 剪贴板互通。
- 已验证：取屏与键鼠输入、分数缩放输入换算、远程修改被控端分辨率与显示缩放、剪贴板文本/图片/文件列表双向互通、锁屏状态下远程查看并解锁。修改分辨率/缩放/布局触发 `MonitorsChanged` 后会保留会话并自动恢复画面与输入，不需要在手机端手动重连。
- 未验证或暂不支持：镜像/跨屏、增删显示器、修改主屏等复杂多屏布局配置（`ApplyMonitorsConfig` 返回 `NotSupported`）、GNOME Shell 拖拽扩展对应的拖拽会话能力、登录界面及未登录远控；其他桌面环境或 KDE/UU 版本不保证兼容。
- 已知限制：在当前 Linux 端，通过 Android 客户端修改被控端分辨率后，可能无法再切回被控端原本的默认分辨率（实测机型默认为 1920×1080，其他分辨率同理）。该问题属于当前 Linux 端问题，不是手机端问题，清除手机端 UU 应用数据也无法恢复；Android/HarmonyOS 客户端“跟随被控端”入口在部分版本还可能提示需要更新被控端。

### 临时解决方案：分辨率切不回被控端默认分辨率

当前 Linux 端 `uuyc_server` 会把首次看到的当前分辨率缓存为 `init_resolution`，并据此生成 Android 端“跟随被控端”选项；该选项与固定分辨率按宽高去重，导致与“跟随被控端”同分辨率的固定选项可能被隐藏。同时服务端会持久化上次选择的固定分辨率（如 1600×900），造成断开重连后反复自动应用、无法切回主机默认分辨率（记为 N×M）。桥接层规避已评估并放弃，等待官方客户端修复。

临时处理步骤如下（已实测有效）：

1. 手机端退出远控，并在主机上退出 UU 远程客户端 GUI。确认主机当前显示为本机默认分辨率 N×M，未恢复时先用系统显示设置或 `kscreen-doctor` 切回。
2. 删除整个 UU 状态目录：

   ```bash
   sudo rm -rf /var/lib/Netease/uuyc
   ```

3. 重新打开主机上的 UU 远程客户端，客户端会要求重新登录。重新登录后，服务端会把该主机作为一台新的远程设备注册，分辨率随之恢复为跟随主机默认分辨率 N×M。
4. 打开手机端 UU 远程，设备列表会出现两台名称相同的 Linux 设备：选择刚注册的新设备连接；旧设备已无法再远控，手动从列表中删除。

注意：删除 `/var/lib/Netease/uuyc` 会重置设备标识、登录信息与远程协助码。若之后再次在手机端选择非默认的固定分辨率，问题可能复发，需要重复上述步骤。

## 致谢

本项目参考并使用了以下项目的实现思路或代码：

- [zyk-miao/UUWay](https://github.com/zyk-miao/UUWay)
- [GaryOAO/UUWay](https://github.com/GaryOAO/UUWay)
- [mlfc666/uuyc-kde-native](https://github.com/mlfc666/uuyc-kde-native)
- [uuyc-bin](https://aur.archlinux.org/pkgbase/uuyc-bin)

