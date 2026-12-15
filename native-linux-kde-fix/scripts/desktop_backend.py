"""为 KDE Wayland 桥接提供只读的 Plasma 环境判断和 KScreen 几何查询。"""
import json
import os
import subprocess
import time


def plasma_wayland(environ=None):
    environ = os.environ if environ is None else environ
    return (environ.get('XDG_SESSION_TYPE') == 'wayland' and
            'KDE' in environ.get('XDG_CURRENT_DESKTOP', '').split(':'))


def _kscreen_environment():
    # Qt 只检查 ALWAYS_ON 是否存在，因此即使值为 '0' 也会启用 AT-SPI；
    # 显式总线地址同样会绕过桌面策略。只在短命的 KScreen 调用里去掉它们，
    # 不影响父进程。
    environment = dict(os.environ, QT_ACCESSIBILITY='0', NO_AT_BRIDGE='1')
    environment.pop('QT_LINUX_ACCESSIBILITY_ALWAYS_ON', None)
    environment.pop('AT_SPI_BUS_ADDRESS', None)
    return environment


def plasma_state():
    # KWin 在重配输出期间会阻塞 KScreen，而插拔显示器或改模式都会触发重配。
    # 这里用短退避重试，让一次重配只是延后一个采样，而不是判定为无显示器。
    last = None
    for attempt in range(4):
        try:
            result = subprocess.run(['kscreen-doctor', '-j'], capture_output=True, text=True,
                                    timeout=5, check=True, env=_kscreen_environment())
            return json.loads(result.stdout)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, ValueError) as error:
            last = error
            if attempt < 3:
                time.sleep(0.4 * (attempt + 1))
    raise last


def apply_kscreen_config(arguments, timeout=10):
    try:
        subprocess.run(['kscreen-doctor', *arguments], capture_output=True, text=True,
                       timeout=timeout, check=True, env=_kscreen_environment())
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        detail = getattr(error, 'stderr', '') or str(error)
        raise RuntimeError(f'kscreen-doctor failed: {detail.strip()}') from error
