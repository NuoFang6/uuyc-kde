"""两套私有 Xvfb 上的剪贴板桥测试：分别代替 UU 的显示与桌面的 Xwayland。
用 xclip 扮演应用，用一个原生 Xlib 客户端扮演永不响应的所有者。"""
import ctypes
import ctypes.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ("Xvfb", "xclip")


def start_xvfb(environment):
    read, write = os.pipe()
    server = subprocess.Popen(
        ["Xvfb", "-displayfd", str(write), "-nolisten", "tcp", "-screen", "0", "64x64x24"],
        pass_fds=(write,), env=environment,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(write)
    with os.fdopen(read) as reader:
        number = reader.readline().strip()
    return server, ":" + number


class SilentOwner:
    """拿到 CLIPBOARD 却永不响应请求，模拟卡住的应用。"""

    def __init__(self, display):
        xlib = ctypes.CDLL(ctypes.util.find_library("X11"))
        xlib.XOpenDisplay.restype = ctypes.c_void_p
        xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        xlib.XDefaultRootWindow.restype = ctypes.c_ulong
        xlib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        xlib.XCreateSimpleWindow.restype = ctypes.c_ulong
        xlib.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_int] * 4 + \
            [ctypes.c_uint, ctypes.c_ulong, ctypes.c_ulong]
        xlib.XInternAtom.restype = ctypes.c_ulong
        xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        xlib.XSetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        xlib.XFlush.argtypes = [ctypes.c_void_p]
        xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.xlib = xlib
        self.display = xlib.XOpenDisplay(display.encode())
        window = xlib.XCreateSimpleWindow(self.display, xlib.XDefaultRootWindow(self.display),
                                          0, 0, 1, 1, 0, 0, 0)
        xlib.XSetSelectionOwner(self.display, xlib.XInternAtom(self.display, b"CLIPBOARD", 0),
                                window, 0)
        xlib.XFlush(self.display)

    def close(self):
        self.xlib.XCloseDisplay(self.display)


def clear_clipboard(display):
    xlib = ctypes.CDLL(ctypes.util.find_library("X11"))
    xlib.XOpenDisplay.restype = ctypes.c_void_p
    xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    xlib.XInternAtom.restype = ctypes.c_ulong
    xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    xlib.XSetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    xlib.XFlush.argtypes = [ctypes.c_void_p]
    xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    handle = xlib.XOpenDisplay(display.encode())
    xlib.XSetSelectionOwner(handle, xlib.XInternAtom(handle, b"CLIPBOARD", 0), 0, 0)
    xlib.XFlush(handle)
    xlib.XCloseDisplay(handle)


@unittest.skipUnless(all(shutil.which(tool) for tool in TOOLS), "需要 Xvfb、xclip 和 xprop")
class ClipboardBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = Path(tempfile.mkdtemp(prefix="uurb-clipboard-build-"))
        cls.executable = cls.build / "uu-clipboard-bridge"
        subprocess.run(["bash", str(ROOT / "scripts/build-clipboard-bridge.sh"), str(cls.build)],
                       check=True, cwd=ROOT)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.build)

    def setUp(self):
        self.environment = {key: value for key, value in os.environ.items() if key != "XAUTHORITY"}
        self.cache = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache.cleanup)
        self.environment.update(XDG_CACHE_HOME=self.cache.name,
                                DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent",
                                UURB_CLIPBOARD_WAYLAND="0")
        self.servers = []
        self.uu = self.start_display()
        self.desktop = self.start_display()
        self.log = tempfile.TemporaryFile()
        self.bridge = subprocess.Popen(
            [str(self.executable), self.uu, self.desktop], env=self.environment,
            stdout=subprocess.DEVNULL, stderr=self.log)
        self.addCleanup(self.stop)
        self.wait_for(lambda: b"bridge connected" in self.read_log(), "bridge did not connect")

    def start_display(self):
        server, display = start_xvfb(self.environment)
        self.servers.append(server)
        return display

    def stop(self):
        self.bridge.terminate()
        self.bridge.wait(timeout=5)
        for server in self.servers:
            server.terminate()
            server.wait(timeout=5)
        self.log.close()

    def read_log(self):
        # 子进程共享这个打开的文件描述符。这里 seek 会与它的 fprintf 竞争，
        # 覆盖日志片段并丢失诊断信息。
        return os.pread(self.log.fileno(), os.fstat(self.log.fileno()).st_size, 0)

    def wait_for(self, predicate, message, seconds=3):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(message + "\n" + self.read_log().decode(errors="replace"))

    def copy(self, display, text, target="UTF8_STRING"):
        subprocess.run(["xclip", "-display", display, "-selection", "clipboard", "-i", "-t", target],
                       input=text if isinstance(text, bytes) else text.encode(), env=self.environment,
                       check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def paste(self, display, target="UTF8_STRING"):
        result = subprocess.run(["xclip", "-display", display, "-selection", "clipboard", "-o",
                                 "-t", target], env=self.environment, capture_output=True, timeout=3)
        return result.stdout.decode() if result.returncode == 0 else None

    def bridge_owns(self, display):
        # 只有桥接会提供 TIMESTAMP；xclip 只列出 TARGETS 和它自己的目标。
        return "TIMESTAMP" in (self.paste(display, "TARGETS") or "")

    def test_copies_both_ways_without_echo(self):
        self.copy(self.desktop, "desktop copy")
        self.wait_for(lambda: self.paste(self.uu) == "desktop copy", "desktop copy did not reach UU")
        self.assertFalse(self.bridge_owns(self.desktop))
        # UU 侧把刚导入的内容又放回剪贴板：这是一次回声。
        self.copy(self.uu, "desktop copy")
        self.wait_for(lambda: b"unchanged uu->desktop" in self.read_log(), "echo was not recognised")
        self.assertFalse(self.bridge_owns(self.desktop))
        self.copy(self.uu, "remote copy")
        self.wait_for(lambda: self.paste(self.desktop) == "remote copy", "remote copy did not reach desktop")
        self.assertTrue(self.bridge_owns(self.desktop))

    def test_falls_back_when_wayland_socket_is_unavailable(self):
        self.bridge.terminate()
        self.bridge.wait(timeout=5)
        self.log.seek(0)
        self.log.truncate()
        environment = dict(self.environment, UURB_CLIPBOARD_WAYLAND='1',
                           WAYLAND_DISPLAY=str(Path(self.cache.name) / 'missing-wayland-socket'))
        environment.pop('WAYLAND_SOCKET', None)
        self.bridge = subprocess.Popen([str(self.executable), self.uu, self.desktop],
                                       env=environment, stdout=subprocess.DEVNULL, stderr=self.log)
        self.wait_for(lambda: b'Wayland clipboard unavailable' in self.read_log(), 'no Xwayland fallback')
        self.copy(self.desktop, 'fallback clipboard')
        self.wait_for(lambda: self.paste(self.uu) == 'fallback clipboard', 'fallback did not transfer')

    def test_gnome_file_list_also_reaches_uu_as_uris(self):
        self.copy(self.desktop, "copy\nfile:///home/fixture/a%20b.txt\nfile:///home/fixture/c",
                  "x-special/gnome-copied-files")
        self.wait_for(lambda: self.paste(self.uu, "text/uri-list") is not None,
                      "file list did not reach UU as text/uri-list")
        self.assertEqual(self.paste(self.uu, "text/uri-list"),
                         "file:///home/fixture/a%20b.txt\r\nfile:///home/fixture/c\r\n")

    def test_paste_in_progress_is_not_copied(self):
        self.copy(self.desktop, "typed text", "application/x-uurb-transient")
        self.wait_for(lambda: b"transient on desktop" in self.read_log(), "transient selection was copied")
        self.assertIsNone(self.paste(self.uu))

    def test_same_content_is_reoffered_after_clipboard_is_cleared(self):
        self.copy(self.desktop, "same clipboard content")
        self.wait_for(lambda: self.paste(self.uu) == "same clipboard content",
                      "initial copy did not reach UU")
        clear_clipboard(self.uu)
        self.wait_for(lambda: self.paste(self.uu) is None, "clearing UU clipboard failed")
        self.copy(self.desktop, "same clipboard content")
        self.wait_for(lambda: self.paste(self.uu) == "same clipboard content",
                      "same content was not reoffered after SelectionClear")

    def test_keeps_serving_and_queueing_while_an_owner_hangs(self):
        self.copy(self.desktop, "desktop copy")
        self.wait_for(lambda: self.paste(self.uu) == "desktop copy", "desktop copy did not reach UU")
        silent = SilentOwner(self.desktop)
        self.addCleanup(silent.close)
        time.sleep(0.3)
        # 此时桥接正等待那个不响应的所有者；它提供给 UU 的内容
        # 仍要立即应答。
        started = time.monotonic()
        self.assertEqual(self.paste(self.uu), "desktop copy")
        self.assertLess(time.monotonic() - started, 1)
        # 期间产生的新复制会排队而不是被丢弃，并在之后生效。
        self.copy(self.desktop, "later desktop copy")
        self.wait_for(lambda: self.paste(self.uu) == "later desktop copy",
                      "copy made during a hung transfer was lost", seconds=8)


if __name__ == "__main__":
    unittest.main()
