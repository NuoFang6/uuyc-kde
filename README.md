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

## 实现原理与能力边界

- 网易 UU 远程官方 Linux 版通过 GNOME Mutter 的私有 D-Bus 接口（`RemoteDesktop`、`ScreenCast`、`DisplayConfig`）支持 Wayland；当前包内的 UU GUI 仍通过 XWayland 运行（官方 Qt 包未带 Wayland 平台插件）。
- 本兼容包在 KDE Wayland 上冒充这些 Mutter 接口，将其转换为 `xdg-desktop-portal` 的 `RemoteDesktop` / `ScreenCast` 与 PipeWire 取屏；剪贴板桥使用 KWin 的 `ext-data-control-v1` 与 XWayland 剪贴板互通。
- 已验证：取屏与键鼠输入、分数缩放输入换算、远程修改被控端分辨率与显示缩放、剪贴板文本/图片/文件列表双向互通、锁屏状态下远程查看并解锁。修改分辨率/缩放会触发 Portal 会话撤销，手机端需要手动重连。
- 未验证或暂不支持：镜像/跨屏、增删显示器、修改主屏等复杂多屏布局配置（`ApplyMonitorsConfig` 返回 `NotSupported`）、GNOME Shell 拖拽扩展对应的拖拽会话能力、登录界面及未登录远控；其他桌面环境或 KDE/UU 版本不保证兼容。Android/HarmonyOS 客户端“跟随被控端”入口在部分版本可能提示需要更新被控端；可清除手机端 UU 应用数据恢复默认分辨率偏好。

## 致谢

本项目参考并使用了以下项目的实现思路或代码：

- [zyk-miao/UUWay](https://github.com/zyk-miao/UUWay)
- [GaryOAO/UUWay](https://github.com/GaryOAO/UUWay)
- [mlfc666/uuyc-kde-native](https://github.com/mlfc666/uuyc-kde-native)
- [uuyc-bin](https://aur.archlinux.org/pkgbase/uuyc-bin)

