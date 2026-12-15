"""两套私有 Xvfb 上的剪贴板桥测试：分别代替 UU 的显示与桌面的 Xwayland。
不需要 Wine：用 xclip 扮演应用，用一个原生 Xlib 客户端扮演永不响应的所有者。"""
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
import urllib.parse


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ("Xvfb", "xclip", "xprop")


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
        # 代替 Wine 运行 uu-clipboard-files.exe：把一个文件保存进给定的
        # Z:\ 目录，延迟时间取自 "delay" 文件。
        (cls.build / "uu-clipboard-files.exe").write_bytes(b"")
        cls.wine = cls.build / "wine"
        cls.wine.write_text("#!/bin/sh\n"
                            "directory=$(printf '%s' \"$2\" | sed 's/^Z://; s|\\\\|/|g')\n"
                            "sleep \"$(cat \"$XDG_CACHE_HOME/delay\" 2>/dev/null || echo 0)\"\n"
                            "printf 'phone bytes' > \"$directory/phone file.pdf\"\n")
        cls.wine.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.build)

    def setUp(self):
        self.environment = {key: value for key, value in os.environ.items() if key != "XAUTHORITY"}
        self.cache = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache.cleanup)
        # 不连接会话总线：传输通知不能送到真实桌面。
        self.environment.update(WINELOADER=str(self.wine), WINEPREFIX=self.cache.name,
                                XDG_CACHE_HOME=self.cache.name,
                                DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent",
                                UURB_CLIPBOARD_KEEP_SECONDS="2",
                                UURB_CLIPBOARD_WAYLAND="0")
        self.stale = Path(self.cache.name) / "uurb-clipboard" / "files-stale"
        self.stale.mkdir(parents=True)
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
        # Wine 把刚导入的内容又放回 UU 的剪贴板：这是一次回声。
        self.copy(self.uu, "desktop copy")
        self.wait_for(lambda: b"unchanged uu->desktop" in self.read_log(), "echo was not recognised")
        self.assertFalse(self.bridge_owns(self.desktop))
        self.copy(self.uu, "phone copy")
        self.wait_for(lambda: self.paste(self.desktop) == "phone copy", "phone copy did not reach desktop")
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

    @staticmethod
    def descriptor(*names):
        """构造 FILEGROUPDESCRIPTORW：条目数，随后每项 592 字节的描述符，
        UTF-16 名称位于第 72 字节。"""
        data = struct.pack("<I", len(names))
        for name in names:
            encoded = name.encode("utf-16-le")
            data += bytes(72) + encoded + bytes(520 - len(encoded))
        return data

    def paste_files(self):
        """像文件管理器那样粘贴，返回列出的路径。"""
        listing = self.paste(self.desktop, "x-special/gnome-copied-files")
        action, *uris = listing.split("\n")
        self.assertEqual(action, "copy")
        return [Path(urllib.parse.unquote(uri[len("file://"):])) for uri in uris]

    def offer_phone_file(self):
        self.copy(self.uu, self.descriptor("phone file.pdf"), "FileGroupDescriptorW")
        self.wait_for(lambda: b"offered uu->desktop" in self.read_log(), "phone file was not offered")

    def test_phone_files_are_saved_only_when_pasted(self):
        self.offer_phone_file()
        self.assertEqual(self.paste(self.desktop, "TARGETS").split(),
                         ["TARGETS", "TIMESTAMP", "x-special/gnome-copied-files", "text/uri-list"])
        # 剪贴板管理器按文本读取；这里没有文本，也不应触发任何取数。
        self.assertIsNone(self.paste(self.desktop))
        time.sleep(0.5)
        self.assertNotIn(b"saving files", self.read_log())
        [path] = self.paste_files()
        self.assertEqual(path.name, "phone file.pdf")
        self.assertEqual(path.read_bytes(), b"phone bytes")
        self.assertEqual(self.paste(self.desktop, "text/uri-list"), path.as_uri() + "\r\n")

    def test_paste_waits_for_phone_files_being_saved(self):
        (Path(self.cache.name) / "delay").write_text("1")
        self.offer_phone_file()
        started = time.monotonic()
        [path] = self.paste_files()
        self.assertGreater(time.monotonic() - started, 0.5)
        self.assertEqual(path.read_bytes(), b"phone bytes")

    def test_copying_the_same_files_again_keeps_saving(self):
        (Path(self.cache.name) / "delay").write_text("1")
        self.offer_phone_file()
        paste = subprocess.Popen(["xclip", "-display", self.desktop, "-selection", "clipboard", "-o",
                                  "-t", "x-special/gnome-copied-files"], env=self.environment,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: b"saving files" in self.read_log(), "paste did not start saving")
        self.copy(self.uu, self.descriptor("phone file.pdf"), "FileGroupDescriptorW")
        self.wait_for(lambda: b"same files copied again" in self.read_log(), "same copy was not recognised")
        self.assertIn(b"phone%20file.pdf", paste.communicate(timeout=5)[0])
        self.assertNotIn(b"abandoned", self.read_log())

    def test_unused_saved_files_are_removed_and_saved_again(self):
        self.offer_phone_file()
        [path] = self.paste_files()
        self.assertTrue(path.exists())
        self.wait_for(lambda: not path.exists(), "unused saved file was kept", seconds=5)
        self.assertEqual(self.paste_files(), [path])
        self.assertEqual(path.read_bytes(), b"phone bytes")

    def test_saved_files_of_an_earlier_bridge_are_removed(self):
        self.assertFalse(self.stale.exists())

    def test_a_paste_that_gave_up_does_not_end_the_bridge(self):
        (Path(self.cache.name) / "delay").write_text("1")
        self.offer_phone_file()
        paste = subprocess.Popen(["xclip", "-display", self.desktop, "-selection", "clipboard", "-o",
                                  "-t", "x-special/gnome-copied-files"], env=self.environment,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: b"saving files" in self.read_log(), "paste did not start saving")
        paste.kill()
        paste.wait()
        # 应答已消失的请求方会触发 X error，并被记录到日志。
        self.wait_for(lambda: b"X error" in self.read_log(), "late answer raised no X error", seconds=5)
        self.copy(self.desktop, "after")
        self.wait_for(lambda: self.paste(self.uu) == "after", "bridge stopped serving")
        self.assertEqual(self.read_log().count(b"bridge connected"), 1)

    def test_names_windows_would_alter_or_refuse_are_not_offered(self):
        hostile = ["..", ".", "...", "trailing.", "trailing ", "C:x", "a<b", "q?", "star*", "pipe|x"]
        for count, name in enumerate(hostile, 1):
            self.copy(self.uu, self.descriptor(name), "FileGroupDescriptorW")
            self.wait_for(lambda: self.read_log().count(b"unsupported files") == count, "accepted " + name)
        self.assertFalse(self.bridge_owns(self.desktop))

    def test_unreadable_file_list_is_not_offered(self):
        self.copy(self.uu, "descriptor", "FileGroupDescriptorW")
        self.wait_for(lambda: b"unsupported files" in self.read_log(), "bad file list was not refused")
        self.assertFalse(self.bridge_owns(self.desktop))

    def test_paste_in_progress_is_not_copied(self):
        self.copy(self.desktop, "typed text", "application/x-uurb-transient")
        self.wait_for(lambda: b"transient on desktop" in self.read_log(), "transient selection was copied")
        self.assertIsNone(self.paste(self.uu))

    def test_touches_uu_root_so_wine_flushes_its_selection(self):
        def touched(display):
            result = subprocess.run(["xprop", "-display", display, "-root", "UURB_CLIPBOARD_WAKE"],
                                    env=self.environment, capture_output=True, text=True)
            return "UURB_CLIPBOARD_WAKE(CARDINAL)" in result.stdout
        self.wait_for(lambda: touched(self.uu), "UU root property was never touched")
        self.assertFalse(touched(self.desktop))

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
