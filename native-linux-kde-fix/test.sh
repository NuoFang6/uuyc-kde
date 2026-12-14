#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
cd "$root"
sh ./build.sh
/usr/bin/python3 -m unittest tests.test_uuyc_kde_bridge tests.test_clipboard_bridge tests.test_clipboard_wayland tests.test_desktop_backend
# systemd-analyze 会解析 ExecStart 并要求目标存在。单元安装到
# /usr/lib/uuyc-kde，全新检出中并不存在，因此先改写到临时目录再校验。
unit_home=$(mktemp -d)
unit_runtime=$(mktemp -d)
trap 'rm -rf "$unit_home" "$unit_runtime"' EXIT
unit_lib="$unit_home/lib/uuyc-kde"
mkdir -p "$unit_lib"
: > "$unit_lib/uuyc-kde-bridge.py"
: > "$unit_lib/uu-clipboard-bridge"
chmod +x "$unit_lib/uu-clipboard-bridge"
for unit in systemd/*.service; do
    sed "s|/usr/lib/uuyc-kde|$unit_lib|g" "$unit" > "$unit_home/${unit##*/}"
done
HOME="$unit_home" XDG_RUNTIME_DIR="$unit_runtime" \
    systemd-analyze --user verify "$unit_home"/*.service
cc -O2 -Wall -Wextra -Werror tests/uuyc_kde_bus_probe.c \
    -o build/helpers/bus-probe $(pkg-config --cflags --libs dbus-1) -pthread
# 在私有会话总线上真正运行探针，而不是仅打印命令。普通用户下 shim 不介入，
# 这里验证 20 个已认证连接保持调用者的 UID。
if command -v dbus-run-session >/dev/null 2>&1; then
    dbus-run-session -- sh -c \
        'cd "$1" && LD_PRELOAD="$PWD/build/helpers/bus.so" build/helpers/bus-probe "$(id -u)"' \
        sh "$root"
else
    printf '%s\n' '未找到 dbus-run-session，跳过 bus-probe 执行' >&2
fi
