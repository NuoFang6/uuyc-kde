#!/usr/bin/python3
"""把 UU 客户端使用的 Mutter 接口子集翻译为 KDE 的 Portal 调用。

运行于已登录的 Plasma Wayland 会话。授权弹窗与撤销由 Portal 负责，
不会修改合成器的安全设置。
"""
import argparse
import array
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import struct
import threading
import time

from gi.repository import Gio, GLib, GLibUnix

from desktop_backend import apply_kscreen_config, plasma_state, plasma_wayland
import portal_state as restore

RD = 'org.gnome.Mutter.RemoteDesktop'
SC = 'org.gnome.Mutter.ScreenCast'
DC = 'org.gnome.Mutter.DisplayConfig'
PORTAL = 'org.freedesktop.portal.Desktop'
PORTAL_PATH = '/org/freedesktop/portal/desktop'
REMOTE = 'org.freedesktop.portal.RemoteDesktop'
CAST = 'org.freedesktop.portal.ScreenCast'
STATE_SIGNATURE = '(ua((ssss)a(siiddada{sv})a{sv})a(iiduba(ssss)a{sv})a{sv})'
LAYOUT_REFRESH_SECONDS = 15
DISPLAY_QUERY_LOG_INTERVAL_SECONDS = 60
ROTATION_NAMES = {0: 'none', 1: 'left', 2: 'inverted', 3: 'right'}
SUPPORTED_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
MIN_LOGICAL_MODE_WIDTH = 640
MIN_LOGICAL_MODE_HEIGHT = 480


class UnsupportedDisplayConfig(RuntimeError):
    """客户端请求了当前兼容层不支持的显示布局配置。"""


class WaylandProxy:
    """让转发端点的 Wayland 与 D-Bus 对端身份保持一致。

    把协议字节和文件描述符原样转发到真正的 KWin socket。
    取屏与输入仍需要 Portal 授权。
    """
    def __init__(self):
        runtime = Path(os.environ['XDG_RUNTIME_DIR'])
        self.path = runtime / 'uuyc-kde-wayland'
        original = Path(os.environ['WAYLAND_DISPLAY'])
        self.upstream = str(original if original.is_absolute() else runtime / original)
        if self.upstream == str(self.path):
            raise RuntimeError('Wayland proxy must connect directly to KWin')
        self.lock = open(str(self.path) + '.lock', 'a')
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.path.unlink(missing_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self.listener.listen(16)
        self.clients = set()
        self.guard = threading.Lock()
        self.closed = False
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while not self.closed:
            try:
                client, _ = self.listener.accept()
                _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid not in (0, os.getuid()):
                    client.close()
                    continue
                server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    server.connect(self.upstream)
                except OSError:
                    server.close()
                    client.close()
                    continue
                with self.guard:
                    if self.closed:
                        client.close()
                        server.close()
                        return
                    self.clients.update((client, server))
                threading.Thread(target=self.forward, args=(client, server), daemon=True).start()
                threading.Thread(target=self.forward, args=(server, client), daemon=True).start()
            except OSError:
                return

    def forward(self, source, destination):
        try:
            while True:
                data, controls, flags, _ = source.recvmsg(65536, socket.CMSG_SPACE(256 * 4), socket.MSG_CMSG_CLOEXEC)
                descriptors = []
                try:
                    for level, kind, payload in controls:
                        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                            descriptors.extend(array.array('i', payload))
                    if flags & socket.MSG_CTRUNC:
                        raise RuntimeError('Truncated Wayland descriptors')
                    if not data:
                        break
                    sent = destination.sendmsg([data], controls)
                    if sent < len(data):
                        destination.sendall(data[sent:])
                finally:
                    for descriptor in descriptors:
                        os.close(descriptor)
        except (OSError, RuntimeError):
            pass
        finally:
            for endpoint in (source, destination):
                try:
                    endpoint.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            # 每个转发线程只负责关闭自己那一侧的源 socket。
            with self.guard:
                self.clients.discard(source)
                source.close()

    def close(self):
        self.closed = True
        self.listener.close()
        with self.guard:
            for endpoint in self.clients:
                try:
                    endpoint.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.path.unlink(missing_ok=True)
        self.lock.close()

def log(event, **fields):
    print(json.dumps(dict(event=event, **fields)), flush=True)


def method(name, inputs='', outputs=''):
    def arguments(types, direction):
        # 每个条目都是一个完整的 D-Bus 类型，可能包含容器。
        return ''.join(f'<arg type="{item}" direction="{direction}"/>' for item in types.split('|') if item)
    return f'<method name="{name}">{arguments(inputs, "in")}{arguments(outputs, "out")}</method>'


def interface(name, members):
    return Gio.DBusNodeInfo.new_for_xml(f'<node><interface name="{name}">{members}</interface></node>').interfaces[0]


INTERFACES = {
    RD: interface(RD, method('CreateSession', outputs='o') +
                  '<property name="Version" type="i" access="read"/>' +
                  '<property name="SupportedDeviceTypes" type="u" access="read"/>'),
    SC: interface(SC, method('CreateSession', 'a{sv}', 'o') +
                  '<property name="Version" type="i" access="read"/>'),
    DC: interface(DC, method('GetCurrentState', outputs='u|a((ssss)a(siiddada{sv})a{sv})|a(iiduba(ssss)a{sv})|a{sv}') +
                  method('ApplyMonitorsConfig', 'u|u|a(iiduba(ssa{sv}))|a{sv}') +
                  '<signal name="MonitorsChanged"/>'),
    RD + '.Session': interface(RD + '.Session', method('Start') + method('Stop') +
        method('NotifyKeyboardKeycode', 'u|b') + method('NotifyKeyboardKeysym', 'u|b') +
        method('NotifyPointerButton', 'i|b') + method('NotifyPointerMotionAbsolute', 's|d|d') +
        method('NotifyPointerMotionRelative', 'd|d') + method('NotifyPointerAxis', 'd|d|u') +
        method('NotifyPointerAxisDiscrete', 'u|i') + '<signal name="Closed"/>' +
        '<property name="SessionId" type="s" access="read"/>' +
        '<property name="CapsLockState" type="b" access="read"/>' +
        '<property name="NumLockState" type="b" access="read"/>'),
    SC + '.Session': interface(SC + '.Session', method('Start') + method('Stop') +
        method('RecordMonitor', 's|a{sv}', 'o') + '<signal name="Closed"/>'),
    SC + '.Stream': interface(SC + '.Stream', method('Start') + method('Stop') +
        '<signal name="PipeWireStreamAdded"><arg type="u"/></signal>' +
        '<property name="Parameters" type="a{sv}" access="read"/>'),
}


def mode_supported_scales(width, height, current_scale):
    scales = [scale for scale in SUPPORTED_SCALES
              if width / scale >= MIN_LOGICAL_MODE_WIDTH and height / scale >= MIN_LOGICAL_MODE_HEIGHT]
    if not scales:
        scales = [1.0]
    if float(current_scale) not in scales:
        scales = sorted((*scales, float(current_scale)))
    return [float(scale) for scale in scales]


def display_state(layout):
    monitors, logical = [], []
    for monitor in layout['monitors']:
        identity = (monitor['connector'], 'KDE', monitor['friendly'], '')
        monitor_modes = monitor.get('modes') or [dict(
            id=monitor['mode'], width=monitor['width'], height=monitor['height'],
            refresh=monitor['refresh'], preferred=True)]
        modes = []
        for entry in monitor_modes:
            mode_id = str(entry['id'])
            current = mode_id == str(monitor['mode'])
            preferred = bool(entry.get('preferred', current))
            scales = mode_supported_scales(entry['width'], entry['height'], monitor['scale'])
            modes.append((mode_id, entry['width'], entry['height'], float(entry['refresh']),
                          float(monitor['scale']), scales,
                          {'is-current': GLib.Variant('b', current),
                           'is-preferred': GLib.Variant('b', preferred)}))
        monitors.append((identity, modes, {'display-name': GLib.Variant('s', monitor['friendly']),
                        'is-builtin': GLib.Variant('b', monitor['connector'].startswith('eDP'))}))
        # Portal 与 Mutter 都使用合成器的逻辑坐标。
        logical.append((monitor['logical_x'], monitor['logical_y'], float(monitor['scale']),
                        monitor['transform'], monitor['primary'], [identity], {}))
    # 使用 physical layout-mode（2）：UU 只在 layout-mode=1 时把流参数尺寸乘以
    # 逻辑显示器缩放来推导物理取屏尺寸，分数缩放（如 1600x900@150%）下整数
    # 逻辑尺寸乘回缩放会产生 1 像素偏差，导致 native capture target 失效。
    # physical 模式下 UU 直接使用物理像素参数，避免任何取整偏差。
    return GLib.Variant(STATE_SIGNATURE, (layout['serial'], monitors, logical,
                        {'layout-mode': GLib.Variant('u', 2),
                         'supports-changing-layout-mode': GLib.Variant('b', True)}))


def layout_state():
    raw = plasma_state()
    monitors = []
    for output in raw['outputs']:
        if not output.get('enabled') or not output.get('connected') or output.get('replicationSource', 0):
            continue
        modes = output.get('modes')
        if not isinstance(modes, list):
            raise RuntimeError(f"Invalid KDE mode list for output {output.get('name')}")
        mode = next((m for m in modes if m.get('id') == output.get('currentModeId')), None)
        if mode is None:
            raise RuntimeError(f"Unknown current mode {output.get('currentModeId')} for output {output.get('name')}")
        preferred_ids = {str(item) for item in (output.get('preferredModes') or []) if item is not None}
        if not preferred_ids:
            preferred_ids = {str(output.get('currentModeId'))}
        mode_entries = []
        for item in modes:
            size = item.get('size') if isinstance(item, dict) else None
            refresh = item.get('refreshRate') if isinstance(item, dict) else None
            if (not isinstance(size, dict) or type(size.get('width')) is not int or
                    type(size.get('height')) is not int or size['width'] <= 0 or size['height'] <= 0 or
                    type(refresh) not in (int, float) or not math.isfinite(refresh) or refresh <= 0 or
                    item.get('id') is None):
                continue
            mode_entries.append(dict(id=str(item['id']), width=size['width'], height=size['height'],
                                     refresh=float(refresh), preferred=str(item['id']) in preferred_ids))
        mode_entries.sort(key=lambda item: (item['id'], item['width'], item['height'], item['refresh']))
        if not any(item['id'] == str(mode['id']) for item in mode_entries):
            mode_entries.append(dict(id=str(mode['id']), width=mode['size']['width'],
                                     height=mode['size']['height'], refresh=float(mode['refreshRate']),
                                     preferred=str(mode['id']) in preferred_ids))
        scale = output['scale']
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError('Invalid KDE output scale')
        monitors.append(dict(connector=output['name'], friendly=output['name'], mode=str(mode['id']),
            width=mode['size']['width'], height=mode['size']['height'], refresh=mode['refreshRate'],
            modes=mode_entries,
            logical_x=output['pos']['x'], logical_y=output['pos']['y'], scale=scale,
            transform={1: 0, 2: 1, 4: 2, 8: 3}[output['rotation']], priority=output.get('priority', 0)))
    if not monitors:
        raise RuntimeError('No enabled KDE monitor')
    monitors.sort(key=lambda m: m['connector'])
    primary = min(monitors, key=lambda m: (m['priority'] or 999, m['logical_y'], m['logical_x']))
    for monitor in monitors:
        monitor['primary'] = monitor is primary
    serial = int.from_bytes(hashlib.sha256(json.dumps(monitors, sort_keys=True).encode()).digest()[:4], 'big')
    return dict(serial=serial, monitors=monitors)


class Portal:
    def __init__(self, bus, state_file, closed):
        self.bus, self.state_file, self.on_closed = bus, state_file, closed
        self.session = None
        self.streams = []
        self.subscription = None
        self.busy = False
        # Portal 注册表只接受每个 D-Bus 连接对应一个应用 ID。会话被撤销后
        # 再次注册会报 "Connection already associated with an application ID"，
        # 因此记住注册成功。
        self.registered = False

    def call(self, iface, name, signature=None, values=(), path=PORTAL_PATH):
        return self.bus.call_sync(PORTAL, path, iface, name,
            GLib.Variant(signature, values) if signature else None, None,
            Gio.DBusCallFlags.NONE, 10000, None)

    def request(self, iface, name, signature, values, options):
        token = 'uuyc_kde_' + secrets.token_hex(12)
        sender = self.bus.get_unique_name()[1:].replace('.', '_')
        path = f'{PORTAL_PATH}/request/{sender}/{token}'
        replies = []
        subscription = self.bus.signal_subscribe(PORTAL, 'org.freedesktop.portal.Request',
            'Response', path, None, Gio.DBusSignalFlags.NONE,
            lambda *args: replies.append(args[5].unpack()))
        try:
            handle = self.call(iface, name, signature,
                (*values, dict(options, handle_token=GLib.Variant('s', token)))).unpack()[0]
            if handle != path:
                raise RuntimeError('Unexpected portal request handle')
            context = GLib.MainContext.default()
            deadline = time.monotonic() + 120
            while not replies and time.monotonic() < deadline:
                for _ in range(32):
                    if not context.pending():
                        break
                    context.iteration(False)
                if not replies:
                    time.sleep(0.005)
            if not replies or replies[0][0] != 0:
                raise RuntimeError('Portal permission denied, cancelled or timed out')
            return replies[0][1]
        finally:
            self.bus.signal_unsubscribe(subscription)
            if not replies:
                try:
                    self.call('org.freedesktop.portal.Request', 'Close', path=path)
                except GLib.Error:
                    pass

    def start(self):
        if self.session and self.streams:
            return
        if self.busy:
            raise RuntimeError('Portal authorization is already in progress')
        self.busy = True
        try:
            if not self.registered:
                self.bus.call_sync(PORTAL, PORTAL_PATH, 'org.freedesktop.host.portal.Registry', 'Register',
                    GLib.Variant('(sa{sv})', ('uuyc', {})), None, Gio.DBusCallFlags.NONE, 10000, None)
                self.registered = True
            self.session = self.request(REMOTE, 'CreateSession', '(a{sv})', (),
                {'session_handle_token': GLib.Variant('s', 'uuyc_kde_' + secrets.token_hex(12))})['session_handle']
            self._unsubscribe()
            self.subscription = self.bus.signal_subscribe(PORTAL, 'org.freedesktop.portal.Session',
                'Closed', self.session, None, Gio.DBusSignalFlags.NONE, self._closed)
            options = {'types': GLib.Variant('u', 3), 'persist_mode': GLib.Variant('u', 2)}
            try:
                token = restore.load_restore_token(self.state_file)
            except (RuntimeError, ValueError, OSError) as error:
                try:
                    self.state_file.replace(self.state_file.with_name(self.state_file.name + '.invalid'))
                except OSError:
                    pass
                log('portal_state_reset', reason=str(error))
                token = None
            if token:
                options['restore_token'] = GLib.Variant('s', token)
            self.request(REMOTE, 'SelectDevices', '(oa{sv})', (self.session,), options)
            self.request(CAST, 'SelectSources', '(oa{sv})', (self.session,),
                {'types': GLib.Variant('u', 1), 'multiple': GLib.Variant('b', True),
                 'cursor_mode': GLib.Variant('u', 4)})
            log('portal_authorization_requested')
            result = self.request(REMOTE, 'Start', '(osa{sv})', (self.session, ''), {})
            if result.get('restore_token'):
                restore.save_restore_token(self.state_file, result['restore_token'])
            if result.get('devices', 0) & 3 != 3 or not result.get('streams'):
                raise RuntimeError('Screen, keyboard and pointer permissions are required')
            self.streams = result['streams']
            log('portal_ready', streams=len(self.streams), devices=result['devices'],
                nodes=[node for node, _ in self.streams])
        except Exception:
            self.close()
            raise
        finally:
            self.busy = False

    def _unsubscribe(self):
        if self.subscription:
            self.bus.signal_unsubscribe(self.subscription)
            self.subscription = None

    def _closed(self, *args):
        self._unsubscribe()
        self.session = None
        self.streams = []
        self.on_closed()

    def reset_after_portal_restart(self):
        self._unsubscribe()
        self.session = None
        self.streams = []
        self.registered = False

    def close(self):
        self._unsubscribe()
        if self.session:
            try:
                self.call('org.freedesktop.portal.Session', 'Close', path=self.session)
            except (GLib.Error, RuntimeError):
                pass
        self.session = None
        self.streams = []

    def stream(self, monitor, portal_position=None):
        self.start()
        position = (tuple(portal_position) if portal_position is not None
                    else (monitor['logical_x'], monitor['logical_y']))
        matches = [(node, props) for node, props in self.streams
                   if tuple(props.get('position', ())) == position]
        if len(matches) != 1:
            raise RuntimeError('Requested monitor was not selected in the KDE sharing dialog')
        return matches[0]

    def notify(self, name, signature, values):
        if not self.session or not self.streams:
            raise RuntimeError('Portal permission is no longer active')
        self.call(REMOTE, name, '(oa{sv}' + signature + ')', (self.session, {}, *values))


# UU Linux 4.50 sends IME text as Ctrl+Shift+U, hex digits, Enter.
# The Plasma locker has no Unicode composition context for this sequence.
KEYCODE = 'NotifyKeyboardKeycode'
CTRL, SHIFT, U, ENTER = 29, 42, 22, 28
HEX_KEYS = dict(zip((11, 2, 3, 4, 5, 6, 7, 8, 9, 10, 30, 48, 46, 32, 18, 33), range(16)))
US_KEYS = {}
for first, plain, shifted in (
        (2, '1234567890-=', '!@#$%^&*()_+'), (16, 'qwertyuiop[]', 'QWERTYUIOP{}'),
        (30, "asdfghjkl;'`", 'ASDFGHJKL:"~'), (43, '\\zxcvbnm,./', '|ZXCVBNM<>?'),
        (57, ' ', '')):
    for shift, row in enumerate((plain, shifted)):
        US_KEYS.update((ch, (code, bool(shift))) for code, ch in enumerate(row, first))


def led_active(suffix):
    return any(p.read_text().strip() == '1' for p in Path('/sys/class/leds').glob(f'*::{suffix}/brightness'))


class Bridge:
    def __init__(self, state_file):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.portal = Portal(self.bus, state_file, self.revoked)
        self.objects, self.names = {}, []
        self.layout = layout_state()
        self.display_cache = None
        self.last_query_log = None
        self.query_suppressed = 0
        self.last_verify_log = None
        self.verify_suppressed = 0
        self.last_layout_error = None
        self.serial = 0
        self.allowed = {}
        self.display_clients = set()
        self.unsupported_config_methods = set()
        self.loop = GLib.MainLoop()
        self.reauth_source = None
        self.reauth_failures = 0
        self.stopping = False
        for name in (RD, SC, DC):
            reply = self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                'org.freedesktop.DBus', 'RequestName', GLib.Variant('(su)', (name, 4)),
                None, Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
            if reply != 1:
                self.close()
                raise RuntimeError('Mutter service already exists; refusing to replace it')
            self.names.append(name)
            self.register('/' + name.replace('.', '/'), name)
        self.subscription = self.bus.signal_subscribe('org.freedesktop.DBus', 'org.freedesktop.DBus',
            'NameOwnerChanged', '/org/freedesktop/DBus', None, Gio.DBusSignalFlags.NONE, self.owner_changed)
        self.timer = GLib.timeout_add_seconds(LAYOUT_REFRESH_SECONDS, self.refresh)
        # 缓慢的 KScreen 查询不能阻塞 D-Bus 输入分发：放到工作线程执行，
        # 再把结果交回 GLib 主循环应用。
        self.layout_query_lock = threading.Lock()
        self.layout_query_pending = False

    def register(self, path, iface, **values):
        item = dict(interface=iface, path=path, **values)
        item['registration'] = self.bus.register_object(path, INTERFACES[iface], self.dispatch, self.property, None)
        self.objects[path] = item
        return item

    def new(self, iface, owner, **values):
        self.serial += 1
        return self.register('/' + iface.rsplit('.', 1)[0].replace('.', '/') + '/uuyc_kde_' + str(self.serial),
                             iface, owner=owner, started=False, **values)

    def authorize_caller(self, sender):
        if sender in self.allowed:
            return
        credentials = self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
            'org.freedesktop.DBus', 'GetConnectionCredentials', GLib.Variant('(s)', (sender,)),
            None, Gio.DBusCallFlags.NONE, 3000, None).unpack()[0]
        uid, pid = credentials.get('UnixUserID'), credentials.get('ProcessID')
        if uid == 0:
            self.allowed[sender] = True
            return
        if uid == os.getuid() and pid:
            try:
                executable = os.readlink(f'/proc/{pid}/exe')
            except OSError:
                executable = ''
                # 原生 root 后端会先以当前用户身份完成桌面总线认证，
                # 再恢复 root 凭据；它仍属于上面已信任的 root 调用方。
                try:
                    status = Path(f'/proc/{pid}/status').read_text()
                    if any(line.split()[1:2] == ['0'] for line in status.splitlines()
                           if line.startswith('Uid:')):
                        self.allowed[sender] = True
                        return
                except OSError:
                    pass
            if executable in ('/opt/uuyc/bin/uuyc', '/opt/uuyc/bin/uuyc_server',
                              '/opt/uuyc/bin/StreamerCodecDetector'):
                self.allowed[sender] = True
                return
        raise PermissionError('This compatibility service accepts only the installed native UU client')

    def current_display_state(self):
        serial = self.layout['serial']
        if self.display_cache is None or self.display_cache[0] != serial:
            self.display_cache = (serial, display_state(self.layout))
        return self.display_cache[1]

    def log_display_query(self, sender):
        self.display_clients.add(sender)
        now = time.monotonic()
        if self.last_query_log is None or now - self.last_query_log >= DISPLAY_QUERY_LOG_INTERVAL_SECONDS:
            log('native_display_query', client=sender, suppressed=self.query_suppressed)
            self.last_query_log = now
            self.query_suppressed = 0
        else:
            self.query_suppressed += 1

    def log_display_verify(self, serial, monitors):
        now = time.monotonic()
        last = getattr(self, 'last_verify_log', None)
        suppressed = getattr(self, 'verify_suppressed', 0)
        if last is None or now - last >= DISPLAY_QUERY_LOG_INTERVAL_SECONDS:
            log('display_config_verified', serial=serial, monitors=monitors, suppressed=suppressed)
            self.last_verify_log = now
            self.verify_suppressed = 0
        else:
            self.verify_suppressed = suppressed + 1

    @staticmethod
    def monitor_modes(monitor):
        return monitor.get('modes') or [dict(
            id=monitor['mode'], width=monitor['width'], height=monitor['height'],
            refresh=monitor['refresh'], preferred=True)]

    @staticmethod
    def kscreen_arguments(specs):
        arguments = []
        for connector in sorted(specs):
            spec = specs[connector]
            arguments.extend((
                f'output.{connector}.mode.{spec["mode"]}',
                f'output.{connector}.scale.{format(spec["scale"], ".6f").rstrip("0").rstrip(".")}',
                f'output.{connector}.rotation.{ROTATION_NAMES[spec["transform"]]}',
                f'output.{connector}.position.{spec["x"]},{spec["y"]}',
            ))
        return arguments

    def apply_monitors_config(self, args):
        if not isinstance(args, tuple) or len(args) != 4:
            raise RuntimeError('Invalid ApplyMonitorsConfig arguments')
        serial, method, logical_monitors, properties = args
        if type(serial) is not int:
            raise RuntimeError('Invalid monitor configuration serial')
        if not isinstance(logical_monitors, list) or not isinstance(properties, dict):
            raise RuntimeError('Invalid ApplyMonitorsConfig arguments')
        if serial != self.layout['serial']:
            raise RuntimeError('Invalid monitor configuration serial')
        if method not in (0, 1, 2):
            raise UnsupportedDisplayConfig(f'Unsupported monitor configuration method {method}')
        current_monitors = {m['connector']: m for m in self.layout['monitors']}
        if not current_monitors:
            raise UnsupportedDisplayConfig('No KDE monitor available')
        desired = {}
        requested_primary = None
        for logical in logical_monitors:
            if not isinstance(logical, (tuple, list)) or len(logical) != 6:
                raise RuntimeError('Invalid logical monitor')
            x, y, scale, transform, primary, physicals = logical
            if type(x) is not int or type(y) is not int:
                raise RuntimeError('Invalid logical monitor position')
            if type(scale) not in (int, float) or not math.isfinite(scale) or not 0.5 <= scale <= 4:
                raise RuntimeError('Invalid logical monitor scale')
            if type(transform) is not int or transform not in ROTATION_NAMES:
                raise UnsupportedDisplayConfig('Unsupported logical monitor transform')
            if type(primary) is not bool:
                raise RuntimeError('Invalid logical monitor primary flag')
            if not isinstance(physicals, list) or len(physicals) != 1:
                raise UnsupportedDisplayConfig('Mirrored or spanning logical monitors are not supported')
            physical = physicals[0]
            if not isinstance(physical, (tuple, list)) or len(physical) != 3:
                raise RuntimeError('Invalid physical monitor')
            connector, mode_id, monitor_properties = physical
            if (not isinstance(connector, str) or not isinstance(mode_id, str) or
                    not isinstance(monitor_properties, dict)):
                raise RuntimeError('Invalid physical monitor')
            monitor = current_monitors.get(connector)
            if monitor is None:
                raise UnsupportedDisplayConfig(f'Unsupported output {connector}')
            if connector in desired:
                raise RuntimeError(f'Duplicate output {connector}')
            mode = next((entry for entry in self.monitor_modes(monitor)
                         if str(entry['id']) == mode_id), None)
            if mode is None:
                raise UnsupportedDisplayConfig(f'Unknown mode {mode_id} for output {connector}')
            desired[connector] = dict(monitor=monitor, mode=str(mode['id']), x=x, y=y,
                                      scale=float(scale), transform=transform, primary=primary)
            if primary:
                if requested_primary is not None:
                    raise RuntimeError('Multiple primary monitors')
                requested_primary = connector
        if set(desired) != set(current_monitors):
            raise UnsupportedDisplayConfig('Disabling or adding monitors is not supported')
        current_primary = next((connector for connector, monitor in current_monitors.items()
                                if monitor.get('primary')), None)
        if requested_primary != current_primary:
            raise UnsupportedDisplayConfig('Changing primary monitor is not supported')
        requested_arguments = self.kscreen_arguments(desired)
        monitor_summary = [dict(connector=connector, mode=spec['mode'], scale=spec['scale'],
                                transform=spec['transform'], x=spec['x'], y=spec['y'])
                           for connector, spec in sorted(desired.items())]
        if method == 0:
            self.log_display_verify(serial, monitor_summary)
            return
        log('display_config_request', serial=serial, method=method, monitors=monitor_summary)
        current_specs = {
            connector: dict(monitor=monitor, mode=str(monitor['mode']),
                            x=monitor['logical_x'], y=monitor['logical_y'], scale=float(monitor['scale']),
                            transform=monitor['transform'], primary=bool(monitor.get('primary')))
            for connector, monitor in current_monitors.items()
        }
        try:
            apply_kscreen_config(requested_arguments)
        except Exception as error:
            try:
                apply_kscreen_config(self.kscreen_arguments(current_specs))
            except Exception as restore_error:
                log('display_config_restore_failed', reason=str(restore_error))
            log('display_config_apply_failed', method=method, reason=str(error))
            raise
        log('display_config_applied', method=method, monitors=monitor_summary)
        try:
            new_layout = layout_state()
        except Exception as error:
            log('display_config_refresh_failed', reason=str(error))
            return
        if new_layout['serial'] != self.layout['serial']:
            GLib.idle_add(self._apply_layout, new_layout, None)

    def dispatch(self, connection, sender, path, iface, name, params, invocation):
        try:
            if iface == DC:
                if name == 'GetCurrentState':
                    self.log_display_query(sender)
                    invocation.return_value(self.current_display_state())
                    return
                if name == 'ApplyMonitorsConfig':
                    self.authorize_caller(sender)
                    self.apply_monitors_config(params.unpack())
                    invocation.return_value(None)
                    return
                if name not in self.unsupported_config_methods:
                    self.unsupported_config_methods.add(name)
                    log('display_config_unsupported', method=name)
                invocation.return_dbus_error('org.freedesktop.DBus.Error.NotSupported',
                                             f'DisplayConfig method {name} is not supported')
                return
            self.authorize_caller(sender)
            item = self.objects[path]
            if item.get('owner', sender) != sender:
                raise PermissionError('Session belongs to another client')
            args = params.unpack()
            result = self.call(item, sender, name, args)
            invocation.return_value(result)
        except UnsupportedDisplayConfig as error:
            log('dbus_call_failed', interface=iface, method=name, reason=str(error))
            invocation.return_dbus_error('org.freedesktop.DBus.Error.NotSupported', str(error))
        except Exception as error:
            log('dbus_call_failed', interface=iface, method=name, reason=str(error))
            invocation.return_dbus_error('org.freedesktop.DBus.Error.Failed', str(error))

    def call(self, item, sender, name, args):
        iface, path = item['interface'], item['path']
        if iface == RD and name == 'CreateSession':
            session = self.new(RD + '.Session', sender, session_id=secrets.token_hex(12), keys=set(), buttons=set())
            log('remote_session_created')
            return GLib.Variant('(o)', (session['path'],))
        if iface == SC and name == 'CreateSession':
            parent = args[0].get('remote-desktop-session-id')
            if parent and not any(o.get('owner') == sender and o.get('session_id') == parent
                                  for o in self.objects.values()):
                raise PermissionError('Unknown remote desktop session')
            session = self.new(SC + '.Session', sender, parent=parent)
            log('capture_session_created', linked=bool(parent))
            return GLib.Variant('(o)', (session['path'],))
        if iface == SC + '.Session' and name == 'RecordMonitor':
            connector, properties = args
            if properties.get('cursor-mode', 0) not in (0, 1, 2):
                raise ValueError('Unsupported cursor mode')
            monitor = next((m for m in self.layout['monitors'] if m['connector'] == connector), None)
            if monitor is None:
                raise ValueError('Requested monitor is unavailable')
            # KDE 的 metadata 模式会分别提供干净画面与光标形状，
            # 这是客户端专用光标读取器所需要的。
            stream = self.new(SC + '.Stream', sender, parent=path, monitor=monitor)
            return GLib.Variant('(o)', (stream['path'],))
        if name == 'Stop':
            self.stop(item)
            return None
        if name == 'Start':
            self.portal.start()
            item['started'] = True
            if iface == RD + '.Session':
                sessions = [o for o in self.objects.values() if o.get('parent') == item['session_id']]
            else:
                sessions = [item]
            for session in sessions:
                streams = [o for o in self.objects.values() if o.get('parent') == session['path']]
                if session['interface'] == SC + '.Stream':
                    streams = [session]
                for stream in streams:
                    node, properties = self.portal.stream(stream['monitor'], stream.get('portal_position'))
                    position = properties.get('position')
                    if position is not None:
                        stream['portal_position'] = tuple(position)
                    stream['started'] = True
                    GLib.idle_add(self.announce, stream['path'], node)
            return None
        if iface == RD + '.Session' and name.startswith('Notify'):
            if not item['started']:
                raise RuntimeError('Remote session has not started')
            self.input(item, name, args)
            return None
        raise ValueError('Unsupported Mutter method')

    def locked(self):
        try:
            return self.bus.call_sync('org.freedesktop.ScreenSaver', '/ScreenSaver',
                'org.freedesktop.ScreenSaver', 'GetActive', None, GLib.VariantType.new('(b)'),
                Gio.DBusCallFlags.NO_AUTO_START, 250, None).unpack()[0]
        except GLib.Error:
            return False

    def us_layout(self):
        def query(method):
            return self.bus.call_sync('org.kde.keyboard', '/Layouts', 'org.kde.KeyboardLayouts',
                method, None, None, Gio.DBusCallFlags.NO_AUTO_START, 250, None).unpack()[0]
        try:
            return query('getLayoutsList')[query('getLayout')][0] == 'us'
        except (GLib.Error, IndexError):
            return False

    def send_key(self, item, name, code, down):
        self.portal.notify(name, 'iu', (code, int(down)))
        key = (name, code)
        item['keys'].add(key) if down else item['keys'].discard(key)

    def flush_prefix(self, item):
        prefix, _ = item.pop('ime_prefix')
        for key in prefix:
            self.send_key(item, KEYCODE, key, True)
        return GLib.SOURCE_REMOVE

    def locker_key(self, item, code, down):
        # UU starts each character with left Ctrl, Shift, U. Sending even just
        # Ctrl+Shift to Plasma can activate an input method shortcut.
        if 'ime_prefix' in item:
            prefix, timer = item['ime_prefix']
            if down and prefix == [CTRL] and code == SHIFT:
                prefix.append(SHIFT)
                return True
            GLib.source_remove(timer)
            if down and prefix == [CTRL, SHIFT] and code == U:
                del item['ime_prefix']
                item['ime_releases'] = {U, SHIFT, CTRL}
                item['compose'] = (time.monotonic() + 1, None, 0, 0)
                return True
            self.flush_prefix(item)

        releases = item.get('ime_releases')
        if releases:
            if not down and code in releases:
                releases.remove(code)
                if not releases:
                    del item['ime_releases']
                return True
            del item['ime_releases']
            item.pop('compose', None)

        state = item.pop('compose', None)
        if state and time.monotonic() < state[0]:
            deadline, expected, value, count = state
            if expected is not None:
                if not down and code == expected:
                    if code != ENTER:
                        item['compose'] = (deadline, None, value, count)
                    elif count and not item['keys'] and self.locked():
                        self.type_printable(item, value)
                    return True
            elif down and not item['keys']:
                if code == ENTER:
                    item['compose'] = (deadline, code, value, count)
                    return True
                if code in HEX_KEYS and count < 6:
                    item['compose'] = (deadline, code, value * 16 + HEX_KEYS[code], count + 1)
                    return True
        if down and code == CTRL and not item['keys'] and self.locked():
            item['ime_prefix'] = ([CTRL], GLib.timeout_add(150, self.flush_prefix, item))
            return True
        return False

    def type_printable(self, item, value):
        # Some phone IMEs insert a separator between Han and Latin text.
        # Ignore just one encoded space after a discarded Han character.
        deadline = item.pop('han_separator_until', 0)
        if 0x3400 <= value <= 0x4DBF or 0x4E00 <= value <= 0x9FFF:
            item['han_separator_until'] = time.monotonic() + 8
            return
        if value == 0x20 and time.monotonic() < deadline:
            return
        # Never replay unsupported code points as digits or submit a control character.
        if not 32 <= value <= 126 or not self.us_layout():
            return
        char = chr(value)
        code, shift = US_KEYS[char]
        if char.isalpha() and led_active('capslock'):
            shift = not shift
        if shift:
            self.send_key(item, KEYCODE, SHIFT, True)
        try:
            self.send_key(item, KEYCODE, code, True)
            self.send_key(item, KEYCODE, code, False)
        finally:
            if shift:
                self.send_key(item, KEYCODE, SHIFT, False)

    def input(self, item, name, args):
        if name != KEYCODE and 'ime_prefix' in item:
            GLib.source_remove(item['ime_prefix'][1])
            self.flush_prefix(item)
        if name in (KEYCODE, 'NotifyKeyboardKeysym'):
            code, down = args
            if name == KEYCODE and self.locker_key(item, code, down):
                return
            if down and (name != KEYCODE or code != 14):  # Backspace may precede the separator.
                item.pop('han_separator_until', None)
            self.send_key(item, name, code, down)
        elif name == 'NotifyPointerButton':
            item.pop('han_separator_until', None)
            code, down = args
            self.portal.notify(name, 'iu', (code, int(down)))
            item['buttons'].add(code) if down else item['buttons'].discard(code)
        elif name == 'NotifyPointerMotionRelative':
            self.portal.notify('NotifyPointerMotion', 'dd', args)
        elif name == 'NotifyPointerMotionAbsolute':
            stream = self.objects.get(args[0])
            if not stream or stream.get('owner') != item['owner'] or not stream.get('started'):
                raise ValueError('Unknown or inactive capture stream')
            monitor = stream['monitor']
            node, _ = self.portal.stream(monitor, stream.get('portal_position'))
            # UU 以它收到的物理缓冲尺寸定位流，而 Mutter 与 KDE 的 Portal
            # 用合成器逻辑坐标接收绝对指针位置。不做换算的话，小数缩放下
            # 指针会向右下偏移 scale 倍；旋转 90/270 度时先交换物理轴。
            scale = float(monitor['scale'])
            x, y = args[1], args[2]
            if monitor.get('transform') in (1, 3):
                x, y = y, x
            if scale != 1.0:
                x, y = x / scale, y / scale
            self.portal.notify(name, 'udd', (node, x, y))
        elif name == 'NotifyPointerAxis':
            dx, dy, flags = args
            # UU 的滚轮事件在 KDE Portal 输入路径上方向相反；
            # 触摸板等连续滚动来源保持不变。
            if flags & 2:
                dx, dy = -dx, -dy
            self.portal.notify(name, 'dd', (dx, dy))
        elif name == 'NotifyPointerAxisDiscrete':
            axis, steps = args
            self.portal.notify(name, 'ui', (axis, -steps))

    def announce(self, path, node):
        if path in self.objects and self.objects[path].get('started'):
            self.bus.emit_signal(self.objects[path]['owner'], path, SC + '.Stream',
                                 'PipeWireStreamAdded', GLib.Variant('(u)', (node,)))
            log('pipewire_stream_announced', node=node)
        return False

    def property(self, connection, sender, path, iface, name):
        item = self.objects[path]
        if name == 'Version':
            return GLib.Variant('i', 3 if iface == SC else 1)
        if name == 'SupportedDeviceTypes':
            return GLib.Variant('u', 3)
        if name == 'SessionId':
            return GLib.Variant('s', item['session_id'])
        if name in ('CapsLockState', 'NumLockState'):
            suffix = 'capslock' if name == 'CapsLockState' else 'numlock'
            return GLib.Variant('b', led_active(suffix))
        if name == 'Parameters':
            m = item['monitor']
            width, height = m['width'], m['height']
            if m['transform'] in (1, 3):
                width, height = height, width
            # physical layout-mode 下直接上报物理缓冲尺寸，避免分数缩放取整偏差。
            return GLib.Variant('a{sv}', {'position': GLib.Variant('(ii)', (m['logical_x'], m['logical_y'])),
                'size': GLib.Variant('(ii)', (width, height)),
                'output-name': GLib.Variant('s', m['connector'])})
        return None

    def stop(self, item):
        path = item['path']
        for child in list(self.objects.values()):
            if child.get('parent') in (path, item.get('session_id', path)):
                self.stop(child)
        if 'ime_prefix' in item:
            GLib.source_remove(item.pop('ime_prefix')[1])
        for name, code in item.get('keys', ()):
            try:
                self.portal.notify(name, 'iu', (code, 0))
            except (GLib.Error, RuntimeError):
                pass
        for code in item.get('buttons', ()):
            try:
                self.portal.notify('NotifyPointerButton', 'iu', (code, 0))
            except (GLib.Error, RuntimeError):
                pass
        if item['interface'].endswith('.Session'):
            self.bus.emit_signal(item['owner'], path, item['interface'], 'Closed', None)
        self.bus.unregister_object(item['registration'])
        self.objects.pop(path, None)
        if not any(entry['interface'].endswith('.Session') for entry in self.objects.values()):
            self.portal.close()

    def owner_changed(self, *args):
        name, old, new = args[5].unpack()
        if name == PORTAL and old and old != new:
            if not self.stopping:
                log('portal_owner_changed', old=old, new=new)
                self.portal.reset_after_portal_restart()
                self.revoked(reauth=True)
            return
        if not new:
            self.allowed.pop(name, None)
            self.display_clients.discard(name)
            for item in list(self.objects.values()):
                if item.get('owner') == name and item['path'] in self.objects:
                    self.stop(item)

    def revoked(self, reauth=False):
        log('portal_revoked')
        for item in list(self.objects.values()):
            if item.get('owner') and item['path'] in self.objects:
                self.stop(item)
        # 插拔显示器或改模式会关闭 Portal 会话。不要在这里主动重新授权：
        # 下一次控制端真正调用 Session.Start 时 Portal.start() 会按需恢复；
        # 否则断开远控（UU 恢复原分辨率）后会在没有远控连接时创建新的
        # RemoteDesktop Portal 会话，从而弹出 KDE 远程控制权限通知。
        if reauth:
            self.schedule_reauth()

    def schedule_reauth(self):
        """在布局变化或外部撤销后重新获取 Portal 会话。

        由定时器而不是调用者触发，这样 Portal 的等待不会重入刷新定时器。
        失败时退避，几次之后停止，避免在无法再次授权的机器上空转。
        """
        if self.stopping or self.reauth_source is not None:
            return
        delay = min(1500 << min(self.reauth_failures, 4), 30000)

        def attempt():
            self.reauth_source = None
            if self.stopping:
                return False
            if self.portal.busy:
                # 已有授权在进行中，稍后重试而不是丢掉请求。
                self.schedule_reauth()
                return False
            try:
                self.portal.start()
            except Exception as error:
                self.reauth_failures += 1
                log('portal_reauth_failed', reason=str(error), failures=self.reauth_failures)
                if self.reauth_failures < 5:
                    self.schedule_reauth()
            else:
                self.reauth_failures = 0
                log('portal_reauth_ready', streams=len(self.portal.streams))
            return False

        self.reauth_source = GLib.timeout_add(delay, attempt)

    def refresh(self):
        if self.portal.busy or self.stopping:
            # 授权正在迭代主上下文，此时关闭或重排会拆掉正在建立的会话。
            return True
        with self.layout_query_lock:
            if self.layout_query_pending:
                return True
            self.layout_query_pending = True
        # KWin 重配输出时 kscreen-doctor 可能阻塞数秒。放到线程里查询，
        # 让输入事件继续流动，结果回到主循环应用。
        threading.Thread(target=self._query_layout, daemon=True).start()
        return True

    def _query_layout(self):
        try:
            layout = layout_state()
            error = None
        except Exception as exc:
            layout, error = None, str(exc)
        GLib.idle_add(self._apply_layout, layout, error)

    def report_layout_error(self, reason):
        if reason != self.last_layout_error:
            log('display_query_failed', reason=reason)
            self.last_layout_error = reason

    def _apply_layout(self, layout, error):
        with self.layout_query_lock:
            self.layout_query_pending = False
        if self.stopping:
            return False
        if error is not None:
            self.report_layout_error(error)
            return False
        try:
            if layout['serial'] != self.layout['serial']:
                # 布局变化时保留 UU 的 Mutter 会话与 Portal 授权，只更新几何并通知
                # MonitorsChanged。UU 会据此更新流尺寸，KWin 的 PipeWire 流原地
                # 调整分辨率；若像以前一样发出 Closed，UU 会使整个远控会话失效。
                self.layout = layout
                self.display_cache = None
                monitors = {monitor['connector']: monitor for monitor in layout['monitors']}
                for item in self.objects.values():
                    monitor = item.get('monitor')
                    if isinstance(monitor, dict):
                        current = monitors.get(monitor.get('connector'))
                        if current is not None:
                            item['monitor'] = current
                self.bus.emit_signal(None, '/org/gnome/Mutter/DisplayConfig', DC, 'MonitorsChanged', None)
                log('display_layout_changed', outputs=len(layout['monitors']),
                    portal_active=bool(self.portal.session and self.portal.streams))
            self.last_layout_error = None
        except Exception as exc:
            self.report_layout_error(str(exc))
        return False

    def close(self):
        if self.stopping:
            return
        self.stopping = True
        if self.reauth_source is not None:
            GLib.source_remove(self.reauth_source)
            self.reauth_source = None
        self.revoked()
        self.portal.close()
        for name in self.names:
            self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                'ReleaseName', GLib.Variant('(s)', (name,)), None, Gio.DBusCallFlags.NONE, 3000, None)
        self.names.clear()
        self.loop.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--authorize', action='store_true', help='Obtain screen and input permission at startup')
    parser.add_argument('--state-file', type=Path, default=Path.home() / '.local/state/uuyc-kde/portal.json')
    args = parser.parse_args()
    if not plasma_wayland():
        parser.error('An active Plasma Wayland desktop is required')
    args.state_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    bridge = Bridge(args.state_file)
    wayland = WaylandProxy()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: (bridge.close(), False)[1])
    try:
        log('bridge_ready', monitors=len(bridge.layout['monitors']))
        if args.authorize:
            try:
                bridge.portal.start()
            except (GLib.Error, RuntimeError) as error:
                log('portal_authorization_failed', reason=str(error))
        endpoint = os.environ.get('NOTIFY_SOCKET')
        if endpoint:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as notifier:
                notifier.connect('\0' + endpoint[1:] if endpoint.startswith('@') else endpoint)
                notifier.sendall(b'READY=1\nSTATUS=KDE compatibility interfaces ready')
        bridge.loop.run()
    finally:
        bridge.close()
        wayland.close()


if __name__ == '__main__':
    main()
