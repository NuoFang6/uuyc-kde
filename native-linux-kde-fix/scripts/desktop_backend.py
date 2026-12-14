"""为原生采集/输入进程提供只读的桌面拓扑信息。"""
import hashlib
import json
import math
import os
import subprocess
import time


def plasma_wayland(environ=None):
    environ = os.environ if environ is None else environ
    return (environ.get('XDG_SESSION_TYPE') == 'wayland' and
            'KDE' in environ.get('XDG_CURRENT_DESKTOP', '').split(':'))


# Windows 显示 ABI 最多枚举 8 个输出，并按这些上限校验每个输出的当前模式。
MAX_WINDOWS_OUTPUTS = 8
MAX_OUTPUT_PIXELS = 4096
MAX_WINDOWS_REFRESH_HZ = 144
# uinput 绝对轴与 SendInput 都是 0..65535；KWin 会把整个逻辑桌面
# 映射到这个范围。
ABSOLUTE_AXIS_MAX = 65535
# Windows 显示器按物理尺寸排布，小数缩放取整后可能挤在一起；
# 位置略微放大，保证相邻矩形不重叠。
WINDOWS_LAYOUT_MARGIN = 1.001
# KScreen 旋转标志：1 不旋转，2 左转，4 翻转，8 右转。
KSCREEN_ROTATION_NONE = 1
KSCREEN_QUARTER_TURNS = (2, 8)


def _even_size(size):
    return isinstance(size, dict) and all(
        type(size.get(key)) is int and 2 <= size[key] <= MAX_OUTPUT_PIXELS and size[key] % 2 == 0
        for key in ('width', 'height'))


def _plasma_output(output):
    """校验并返回一个启用输出的几何信息；Windows 无法呈现时返回 None。"""
    name, position, size, scale = output.get('name'), output.get('pos'), output.get('size'), output.get('scale')
    if (output.get('connected') is not True or not isinstance(name, str) or not 0 < len(name) <= 128 or
            not isinstance(position, dict) or any(type(position.get(axis)) is not int or
                                                  not -32768 <= position[axis] <= 32767 for axis in ('x', 'y')) or
            type(scale) not in (int, float) or not math.isfinite(scale) or not 0.5 <= scale <= 4):
        raise RuntimeError('Invalid KDE output geometry')
    rotation = output.get('rotation')
    turned = rotation in KSCREEN_QUARTER_TURNS
    if not isinstance(size, dict) or any(type(size.get(key)) is not int or size[key] < 1 for key in ('width', 'height')):
        raise RuntimeError('Invalid KDE output size')
    logical = dict(x=position['x'], y=position['y'],
                   width=(size['height'] if turned else size['width']) / scale,
                   height=(size['width'] if turned else size['height']) / scale)
    modes = output.get('modes')
    current = [mode for mode in modes if isinstance(mode, dict) and mode.get('id') == output.get('currentModeId')] \
        if isinstance(modes, list) and 1 <= len(modes) <= 256 else []
    refresh = current[0].get('refreshRate') if len(current) == 1 else None
    shown = (rotation == KSCREEN_ROTATION_NONE and output.get('replicationSource', 0) == 0 and _even_size(size) and
             len(current) == 1 and current[0].get('size') == size and
             type(refresh) in (int, float) and math.isfinite(refresh) and refresh >= 1)
    return dict(name=name, logical=logical, primary=output.get('priority') == 1, shown=shown,
                width=size['width'], height=size['height'], scale=float(scale), mode=output.get('currentModeId'),
                refresh=round(min(float(refresh), float(MAX_WINDOWS_REFRESH_HZ)), 3) if shown else None)


def plasma_layout(data):
    """把所有启用的 KScreen 输出映射为一块 Windows 虚拟桌面。

    Windows 按输出的物理模式尺寸呈现，这样 UU 的视频帧与显示器矩形一致。
    位置取自 KWin 的逻辑坐标，相对主输出并乘以最大缩放，混合 DPI 的相邻
    输出因此不会重叠。``input`` 保留每个可见输出在 KWin 绝对轴空间中的
    逻辑矩形，供输入进程使用。镜像、旋转或奇数尺寸的输出仍计入 KWin 的
    包围盒，但不提供给 Windows。
    """
    outputs = data.get('outputs') if isinstance(data, dict) else None
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= 16:
        raise RuntimeError('Invalid KDE output list')
    enabled = [_plasma_output(item) for item in outputs if isinstance(item, dict) and item.get('enabled') is True]
    shown = [item for item in enabled if item['shown']]
    if not shown:
        raise RuntimeError('KDE 没有可串流的显示器；请保持至少一台显示器未镜像、未旋转')
    if len(shown) > MAX_WINDOWS_OUTPUTS:
        raise RuntimeError('KDE enables more outputs than the Windows display API supports')
    primary = next((item for item in shown if item['primary']), None) or \
        next((item for item in shown if not item['logical']['x'] and not item['logical']['y']), None) or \
        min(shown, key=lambda item: (item['logical']['y'], item['logical']['x'], item['name']))
    ordered = [primary] + sorted((item for item in shown if item is not primary),
                                 key=lambda item: (item['logical']['y'], item['logical']['x'], item['name']))
    stretch = max(item['scale'] for item in shown) * WINDOWS_LAYOUT_MARGIN
    left = min(item['logical']['x'] for item in enabled)
    top = min(item['logical']['y'] for item in enabled)
    right = max(item['logical']['x'] + item['logical']['width'] for item in enabled)
    bottom = max(item['logical']['y'] + item['logical']['height'] for item in enabled)

    def windows_offset(value, origin):
        # 始终从主输出原点向外取整：间距因此不会小于已放大的逻辑间隔，
        # 而后者本就大于单个输出宽度。
        delta = (value - origin) * stretch
        return math.ceil(delta) if delta >= 0 else math.floor(delta)

    def axis(value, low, high):
        return round((value - low) / (high - low) * ABSOLUTE_AXIS_MAX)

    monitors = []
    for index, item in enumerate(ordered):
        logical = item['logical']
        x0, y0 = axis(logical['x'], left, right), axis(logical['y'], top, bottom)
        monitors.append(dict(
            index=index, connector=item['name'], gdi_name='\\\\.\\DISPLAY%d' % (index + 1),
            friendly=item['name'], virtual=False, primary=index == 0, mode=item['mode'],
            x=windows_offset(logical['x'], primary['logical']['x']),
            y=windows_offset(logical['y'], primary['logical']['y']),
            width=item['width'], height=item['height'], refresh=item['refresh'], scale=item['scale'],
            device_path='\\\\?\\DISPLAY#UURB#%s#%d' % (item['name'], index),
            modes=[dict(width=item['width'], height=item['height'], refresh=item['refresh'], scales=[item['scale']])],
            input=dict(x=x0, y=y0, width=axis(logical['x'] + logical['width'], left, right) - x0,
                       height=axis(logical['y'] + logical['height'], top, bottom) - y0)))
    # KScreen 不提供 Mutter 的 serial。用状态指纹让原有 worker 能检测变化，
    # 又不暴露 EDID 或显示器 ID。
    state = [[item['name'], item['mode'], item['logical'], item['scale'], item['shown']] for item in enabled]
    serial = int.from_bytes(hashlib.sha256(json.dumps(state, sort_keys=True).encode()).digest()[:4], 'big')
    return dict(serial=serial, monitors=monitors)


def input_map(monitors):
    """生成 ``--output-map``：Windows 矩形到绝对轴矩形，主输出在前。"""
    return ';'.join('%d,%d,%d,%d,%d,%d,%d,%d' % (
        item['x'], item['y'], item['width'], item['height'],
        item['input']['x'], item['input']['y'], item['input']['width'], item['input']['height'])
        for item in monitors)


def plasma_topology(data):
    """worker 拓扑：以主输出为跟踪原点，并给出完整的输入映射。

    映射覆盖所有可见输出，因此其中任何一个变化都会被视为拓扑变化，
    从而以新的输入映射重启 worker。
    """
    layout = plasma_layout(data)
    primary = layout['monitors'][0]
    return dict(generation=layout['serial'], connectors=[primary['connector']],
                layout=[dict(x=0, y=0, scale=primary['scale'], transform=0, outputs=1)],
                modes=[dict(width=primary['width'], height=primary['height'])],
                input_map=input_map(layout['monitors']))


def plasma_state():
    # Qt 只检查 ALWAYS_ON 是否存在，因此即使值为 '0' 也会启用 AT-SPI；
    # 显式总线地址同样会绕过桌面策略。只在这个短命的几何查询里去掉它们，
    # 不影响父进程。
    environment = dict(os.environ, QT_ACCESSIBILITY='0', NO_AT_BRIDGE='1')
    environment.pop('QT_LINUX_ACCESSIBILITY_ALWAYS_ON', None)
    environment.pop('AT_SPI_BUS_ADDRESS', None)
    # KWin 在重配输出期间会阻塞 KScreen，而插拔显示器或改模式都会触发重配。
    # 这里用短退避重试，让一次重配只是延后一个采样，而不是判定为无显示器。
    last = None
    for attempt in range(4):
        try:
            result = subprocess.run(['kscreen-doctor', '-j'], capture_output=True, text=True,
                                    timeout=5, check=True, env=environment)
            return json.loads(result.stdout)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, ValueError) as error:
            last = error
            if attempt < 3:
                time.sleep(0.4 * (attempt + 1))
    raise last


def current_plasma_topology():
    return plasma_topology(plasma_state())
