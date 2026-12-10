# -*- coding: utf-8 -*-
"""
adb-watchV —— Python + tkinter 版（原 PowerShell 版的 GUI 重构）

启动就是一个连接窗口，先自动扫 mDNS（2.5 秒一轮）：
    · 扫到就自动连，连上就收起窗口、放出悬浮操作条
    · 按 Esc → 窗口下面长出 IP:端口 输入模块，点右侧 ✓ 主动连接
    · 端口通但握不上手（没配对 / 配对码过期）→ 模块换成配对，填配对端口 + 配对码，点 ✓ 主动配对

悬浮操作条（默认屏幕正中，可拖动；右键可退出）：
    ↑ 上滑      ◎ 点按      ↓ 下滑      ↺ 重启（重新走一遍连接流程）
    右列：＋ 媒体音量 +1 / － 减 1，中间显示当前音量（步进固定 1）
    Pillow 超采样画图标 + 竖向渐变 + Win11 圆角；悬停那格垫青色圆角底、图标转青

连接逻辑与原版一致：
    · 开扫前 adb kill-server，清掉死连接和旧 mDNS 缓存
    · 每个地址先探端口，端口不通就判失败，不让 adb 干等
    · adb connect 有硬超时（20 秒）
    · 端口通、但连续 3 次握不上手 → 直接进配对，不再无限重试
"""

import ctypes
import os
import queue
import re
import socket
import subprocess
import threading
import time
import tkinter as tk
import tkinter.ttk as ttk

# 悬浮条的渐变和图标用 Pillow 画：tk 的 Canvas 不抗锯齿，圆和斜边全是毛刺。
# 没装 Pillow 也能跑，只是退回 Canvas 画法，会有点锯齿。
try:
    from PIL import Image as _PILImage
    from PIL import ImageDraw as _PILDraw
    from PIL import ImageTk as _PILTk
    _PIL_OK = True
except Exception:
    _PILImage = _PILDraw = _PILTk = None
    _PIL_OK = False

# ---------------------------------------------------------------- 高 DPI

def _setup_dpi():
    """声明 DPI 感知，返回缩放比（96 DPI 为 1.0）。

    不声明的话，Windows 会把窗口当成 96 DPI 的位图整体拉伸到实际缩放 ——
    在 150% 的屏上字全是糊的。声明之后由我们自己按比例放大，才是清晰渲染。
    """
    if os.name != "nt":
        return 1.0
    ok = False
    try:
        ok = ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0   # 每显示器 DPI 感知
    except Exception:
        ok = False
    if not ok:                                  # Win7 没有 shcore，或已被别的方式设过
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    dpi = 96
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
    except Exception:
        try:
            hdc = ctypes.windll.user32.GetDC(0)
            dpi = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))   # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, hdc)
        except Exception:
            dpi = 96
    return max(1.0, dpi / 96.0)


SCALE = _setup_dpi()


def px(value):
    """逻辑像素 -> 实际像素。字体走 tk scaling，这里只管间距和尺寸。"""
    return int(round(value * SCALE))


# ---------------------------------------------------------------- 常量

APP_NAME = "adb-watchV"
FONT = "Microsoft YaHei UI"
SYMBOL_FONT = "Segoe UI Symbol"

BG = "#1f2023"
PANEL = "#26282c"
ENTRY_BG = "#2f3237"
BORDER = "#3a3d43"
FG = "#e6e6e6"
MUTED = "#9aa0a6"
ACCENT = "#4ec9b0"
WARN = "#e2c08d"
ERR = "#f28b82"
BTN_BG = "#34373d"
BTN_HOVER = "#43474e"

# 悬浮条：冷蓝黑渐变 + 青色强调，Win11 圆角
BAR_CV_TOP = "#0c141f"      # 渐变顶色
BAR_CV_BOT = "#121e2c"      # 渐变底色
BAR_EDGE = "#24425f"        # 1px 细边
BAR_GRIP = "#33566f"        # 顶部把手
BAR_ICON = "#9cb4cc"        # 图标静默色
BAR_HOT = "#16304a"         # 悬停按钮的底
BAR_HOT_EDGE = "#2c7ba0"    # 悬停按钮的描边
BAR_WARM = "#e8b27a"        # 重启键：暖色，跟三个手势区分开

BAR_ALPHA = 0.10            # 平时 10% 不透明：几乎只剩个影子，压在最上层也不挡
BAR_ALPHA_HOVER = 0.98      # 鼠标移上去变清晰，方便点准
BAR_ALPHA_MSG = 0.92        # 有提示文字时临时提亮，否则 10% 下根本读不出来

# 全局热键：沿用老版定下来的 Alt+F1/F2/F3，左手一只，右手不用离鼠标。
# 想换键改这里就行，支持 F1~F24、单个字母/数字，修饰键写 Ctrl / Alt / Shift / Win。
HOTKEYS = (
    ("Alt+F1", "up",   "上滑"),
    ("Alt+F2", "down", "下滑"),
    ("Alt+F3", "tap",  "点按"),
)
MOD_ALT = 0x0001
MOD_CTRL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_EXTRA = {
    "SPACE": 0x20, "ENTER": 0x0D, "TAB": 0x09, "ESC": 0x1B,
    "BACKSPACE": 0x08, "INSERT": 0x2D, "DELETE": 0x2E,
    "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
    "UP": 0x26, "DOWN": 0x28, "LEFT": 0x25, "RIGHT": 0x27,
    "PAUSE": 0x13, "SCROLLLOCK": 0x91, "CAPSLOCK": 0x14,
    "OEM_3": 0xC0,      # 反引号 `
    "OEM_5": 0xDC,      # 反斜杠
    # 符号键直接写符号也行（原版支持 Alt+` 这种写法）
    "`": 0xC0, "~": 0xC0,
    "\\": 0xDC, "|": 0xDC,
    "-": 0xBD, "=": 0xBB,
    "[": 0xDB, "]": 0xDD,
    ";": 0xBA, "'": 0xDE,
    ",": 0xBC, ".": 0xBE, "/": 0xBF,
}

WIN_W = px(474)
IP_SEGS = 4                                  # IPv4 就四段，多一段少一段都不叫 IP
OCTET_VALUES = [str(i) for i in range(256)]  # 每段的下拉候选，0~255
MSG_MAX_H = px(190)       # 文本区最多这么高，再长就滚动
MSG_MIN_H = px(58)        # 太短会显得窗口在抖
DURATION_MS = 300
NEAR_RATIO = 0.8
FAR_RATIO = 0.2
SCAN_INTERVAL = 2.5
MAX_HANDSHAKE_FAILS = 3

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

KNOWN_STATES = {
    "device", "offline", "unauthorized", "bootloader",
    "recovery", "sideload", "rescue", "host", "no",
}


# ---------------------------------------------------------------- 小工具

def decode(raw):
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def work_area():
    """桌面可用区域 (left, top, right, bottom)，扣掉任务栏；拿不到就给整块屏幕。"""
    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    if os.name == "nt":
        try:
            r = RECT()
            # SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(
                    0x0030, 0, ctypes.byref(r), 0):
                if r.right > r.left and r.bottom > r.top:
                    return r.left, r.top, r.right, r.bottom
        except Exception:
            pass
    return None


def parse_hostport(text, default_port=5555):
    """'192.168.88.9:42123' -> ('192.168.88.9', 42123)；裸 IP 补默认端口。"""
    t = (text or "").strip()
    if not t:
        return None
    m = re.fullmatch(r"(.+):(\d{1,5})", t)
    if m:
        return m.group(1).strip(), int(m.group(2))
    if re.fullmatch(r"[0-9A-Za-z_.\-]+", t):
        return t, default_port
    return None


def port_open(host, port, timeout=1.5):
    """端口通不通。比 adb connect 快得多，也不会有 20 秒的等待。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class Device:
    __slots__ = ("serial", "state", "model")

    def __init__(self, serial, state, model=""):
        self.serial = serial
        self.state = state
        self.model = model

    def __repr__(self):
        return "%s(%s)" % (self.serial, self.state)


def link_kind(serial):
    if re.search(r"\._adb-tls-connect\._tcp$", serial):
        return "无线"
    if ":" in serial:
        return "无线"
    if serial.startswith("emulator-"):
        return "模拟器"
    return "USB"


def state_text(state):
    return {"device": "在线", "offline": "离线",
            "unauthorized": "未授权", "no": "未授权"}.get(state, state)


# ---------------------------------------------------------------- adb 封装

class Adb:
    def __init__(self):
        self.path = self._resolve()

    @staticmethod
    def _resolve():
        here = os.path.dirname(os.path.abspath(__file__))
        for c in (os.path.join(here, "adb", "adb.exe"),
                  os.path.join(here, "adb.exe"),
                  os.path.join(here, "platform-tools", "adb.exe")):
            if os.path.isfile(c):
                return c
        from shutil import which
        return which("adb") or ""

    @property
    def bundled(self):
        return bool(self.path) and self.path.lower().startswith(
            os.path.dirname(os.path.abspath(__file__)).lower())

    def run(self, args, timeout=30):
        """返回 (code, stdout, stderr, timed_out)。超时到点强制结束。"""
        if not self.path:
            return 127, "", "找不到 adb", False
        try:
            p = subprocess.run(
                [self.path] + [str(a) for a in args],
                capture_output=True, timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
            return p.returncode, decode(p.stdout), decode(p.stderr), False
        except subprocess.TimeoutExpired:
            return 124, "", "超时", True
        except Exception as exc:                      # noqa: BLE001
            return 1, "", str(exc), False

    # ---- 设备 ----

    def devices(self):
        code, out, err, _ = self.run(["devices", "-l"], 15)
        found = []
        for line in (out or "").splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            if state not in KNOWN_STATES:
                continue
            m = re.search(r"model:(\S+)", line)
            found.append(Device(serial, state, m.group(1) if m else ""))
        return self._drop_alias(found)

    @staticmethod
    def _drop_alias(items):
        """同一台手机既以 IP 又以 mDNS 别名出现时，只留 IP 那条。"""
        plain = [d for d in items if not d.serial.endswith("._adb-tls-connect._tcp")]
        alias = [d for d in items if d.serial.endswith("._adb-tls-connect._tcp")]
        if not alias:
            return items
        kept = list(plain)
        for a in alias:
            dup = any(p.model and a.model and p.model == a.model for p in plain)
            if not dup:
                kept.append(a)
        return kept

    def is_online(self, serial):
        return any(d.serial == serial and d.state == "device" for d in self.devices())

    # ---- mDNS ----

    def mdns_services(self):
        _, out, _, _ = self.run(["mdns", "services"], 8)
        found = []
        pat = re.compile(r"_adb-tls-(connect|pairing)\._tcp\.?\s+([0-9.]+):(\d+)")
        for line in (out or "").splitlines():
            m = pat.search(line)
            if m:
                found.append((m.group(1), m.group(2), int(m.group(3))))
        return found

    def connect_targets(self, host=None):
        seen, out = set(), []
        for svc, h, p in self.mdns_services():
            if svc != "connect":
                continue
            if host and h != host:
                continue
            addr = "%s:%d" % (h, p)
            if addr not in seen:
                seen.add(addr)
                out.append(addr)
        return out

    # ---- 连接 / 配对 ----

    def connect(self, target, timeout=20):
        return self.run(["connect", target], timeout)

    def pair(self, addr, code, timeout=20):
        return self.run(["pair", addr, code], timeout)

    def disconnect_all(self):
        self.run(["disconnect"], 10)

    # ---- 设备能力 ----

    def screen_size(self, serial, timeout=8):
        code, out, _, _ = self.run(["-s", serial, "shell", "wm", "size"], timeout)
        if code != 0 or not out:
            return None
        m = re.search(r"Override size:\s*(\d+)x(\d+)", out) or \
            re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if not m:
            return None
        return int(m.group(1)), int(m.group(2))

    def input_swipe(self, serial, x, y1, y2, duration=DURATION_MS):
        return self.run(["-s", serial, "shell", "input", "swipe",
                         str(x), str(y1), str(x), str(y2), str(duration)], 15)

    def input_tap(self, serial, x, y):
        return self.run(["-s", serial, "shell", "input", "tap",
                         str(x), str(y)], 15)

    # ---- 媒体音量 ----
    # 命令入口换过代：Android 10 起 /system/bin/media 被砍掉，只剩
    #   cmd media_session volume --stream 3 --get|--set N
    # 老机器反过来只有 media volume。两个都试一遍，谁先认就记住谁。
    #
    # 另外 --set 在个别加固 ROM 上会被静默忽略（AudioHardening 只放行
    # 系统 UI 的调用），这时退回音量键 input keyevent 24/25 —— 一格就是
    # 设备自己的档位（有的机器 15 档对应 150 级，一按跳 10），没法再细分。

    VOL_STREAM = 3                  # STREAM_MUSIC
    VOL_RE = re.compile(r"volume is (\d+) in range \[(\d+)\.\.(\d+)\]")

    def _vol_heads(self):
        return (["shell", "cmd", "media_session", "volume"],
                ["shell", "media", "volume"])

    def _vol_run(self, serial, tail, timeout=8):
        """跑一条 volume 命令，返回输出文本；两代命令都不认返回 None。"""
        heads = self._vol_heads()
        known = getattr(self, "_vol_head", None)
        if known:                                  # 上次生效的排前面
            heads = (known,) + tuple(h for h in heads if h != known)
        for head in heads:
            code, out, err, _ = self.run(
                ["-s", serial] + head + ["--stream", str(self.VOL_STREAM)] + tail,
                timeout)
            text = (out or "") + (err or "")
            if code == 127 or "not found" in text or "inaccessible" in text:
                continue
            self._vol_head = head
            return text
        return None

    def volume_get(self, serial, timeout=8):
        """返回 (当前值, 上限)，读不到返回 None。"""
        text = self._vol_run(serial, ["--get"], timeout)
        m = self.VOL_RE.search(text or "")
        if not m:
            return None
        return int(m.group(1)), int(m.group(3))

    def volume_set(self, serial, value, known=None, timeout=8):
        """尽量设成 value，返回实际回读到的 (值, 上限)；读不到返回 None。

        --set 生效就照精确值走；被 ROM 拦掉时改按一次音量键，
        返回的仍是回读值 —— 调用方拿它显示，界面才不会和真机对不上。
        """
        got = known or self.volume_get(serial, timeout)
        if not got:
            return None
        cur, top = got
        want = max(0, min(top, int(value)))
        if want == cur:
            return got
        self._vol_run(serial, ["--set", str(want)], timeout)
        again = self.volume_get(serial, timeout)
        if again and again[0] == want:
            return again
        # 精确设定没落地：退回音量键，只按一次，避免在 10 级步长上来回过冲
        key = "24" if want > cur else "25"
        self.run(["-s", serial, "shell", "input", "keyevent", key], 8)
        return self.volume_get(serial, timeout) or again or got


# ---------------------------------------------------------------- 全局热键

def parse_hotkey(spec):
    """'Alt+F1' -> (modifiers, vk)；写错了抛 ValueError。"""
    mods = 0
    key = ""
    for part in spec.split("+"):
        p = part.strip().upper()
        if p in ("CTRL", "CONTROL"):
            mods |= MOD_CTRL
        elif p == "ALT":
            mods |= MOD_ALT
        elif p == "SHIFT":
            mods |= MOD_SHIFT
        elif p in ("WIN", "META"):
            mods |= MOD_WIN
        elif p:
            key = p
    if not key:
        raise ValueError("热键没有主键：%s" % spec)

    vk = VK_EXTRA.get(key)
    if vk is None:
        if len(key) == 1 and ("0" <= key <= "9" or "A" <= key <= "Z"):
            vk = ord(key)
        elif key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
            vk = 0x6F + int(key[1:])          # F1 = 0x70
        else:
            raise ValueError("不认识的键：%s" % key)
    return mods, vk


class HotKeys:
    """Windows 全局热键（RegisterHotKey）。

    注册和取消息必须在**同一个线程**：WM_HOTKEY 只投递到调用 RegisterHotKey
    的那个线程的消息队列，而 Tk 的主循环会先把这类线程消息取走再丢掉。
    所以这里自己起一条线程，注册完就守着自己的队列。
    """

    WM_HOTKEY = 0x0312
    PM_REMOVE = 0x0001

    def __init__(self, app):
        self.app = app
        self.live = False
        self.thread = None

    # ---- 开关 ----

    def start(self):
        if os.name != "nt" or self.live:
            return
        self.live = True
        self.thread = threading.Thread(target=self._loop, name="hotkeys",
                                       daemon=True)
        self.thread.start()

    def stop(self):
        self.live = False
        t = self.thread
        if t and t.is_alive():
            t.join(1.0)          # 线程 20ms 一轮，清得很快
        self.thread = None

    # ---- 后台线程 ----

    def _loop(self):
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int,
                                       wintypes.UINT, wintypes.UINT]
        u32.RegisterHotKey.restype = wintypes.BOOL
        u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.UnregisterHotKey.restype = wintypes.BOOL
        u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                     wintypes.UINT, wintypes.UINT, wintypes.UINT]
        u32.PeekMessageW.restype = wintypes.BOOL

        ids = []
        failed = []
        for idx, (spec, _action, _label) in enumerate(HOTKEYS, start=1):
            try:
                mods, vk = parse_hotkey(spec)
            except ValueError:
                failed.append(spec)
                continue
            # 老系统不认 MOD_NOREPEAT，退一步再试
            if u32.RegisterHotKey(None, idx, mods | MOD_NOREPEAT, vk) or \
               u32.RegisterHotKey(None, idx, mods, vk):
                ids.append(idx)
            else:
                failed.append(spec)        # 多半是被别的软件占了

        if failed:
            self.app.ui(lambda: self.app.notify_hotkeys(failed))
        if not ids:
            return

        msg = wintypes.MSG()
        try:
            while self.live:
                if u32.PeekMessageW(ctypes.byref(msg), None, self.WM_HOTKEY,
                                    self.WM_HOTKEY, self.PM_REMOVE):
                    idx = int(msg.wParam)
                    if 1 <= idx <= len(HOTKEYS):
                        action = HOTKEYS[idx - 1][1]
                        self.app.ui(lambda a=action: self.app.gesture(a))
                    continue
                time.sleep(0.02)
        finally:
            for idx in ids:
                u32.UnregisterHotKey(None, idx)


# ---------------------------------------------------------------- 悬浮操作条

def _rgb(hex_color):
    """'#0c141f' -> (12, 20, 31)，给 Pillow 用。"""
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))


def _round_rect(cv, x0, y0, x1, y1, r, **kw):
    """Canvas 画圆角矩形。tk 没有原生圆角，用平滑多边形凑，深色底上看不出锯齿。"""
    r = max(1, int(r))
    pts = (x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r,
           x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1,
           x0, y1, x0, y1 - r, x0, y0 + r, x0, y0)
    return cv.create_polygon(pts, smooth=True, **kw)


class Bar:
    """竖着的悬浮条：左列上滑 / 点按 / 下滑 / 重启，右列媒体音量 ±1 和当前值。"""

    W = 58              # 主列逻辑宽度（再窄「设备已离线」就折行了）
    VOL_W = 40          # 右侧音量列宽度
    VOL_GAP = 4         # 两列之间的缝
    WIN_W = W + VOL_GAP + VOL_W
    GRIP_H = 13         # 顶部把手区
    BTN_H = 42
    GAP = 2
    PAD_B = 6
    MSG_H = 17
    MSG_GAP = 3

    ORDER = (("up", "上滑"), ("tap", "点按"), ("down", "下滑"), ("reset", "重启"))
    VOL_ORDER = (("vol_up", "音量+"), ("vol_down", "音量−"))

    def __init__(self, app):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", BAR_ALPHA)
        self.win.configure(bg=BAR_CV_TOP)

        self._hover_job = None
        self._flash_seq = 0
        self._hovering = False
        self._alert = False
        self._hot = None            # 鼠标正压在哪个按钮上
        self._msg_text = ""
        self._press = None          # (x_root, y_root, 按下的按钮)
        self._grab_off = None       # 拖动时鼠标相对窗口左上角的偏移
        self._moved = False
        self._cur = None            # 当前鼠标样式，避免每帧重复设置
        self._h = px(self._height())    # 画布当前高度（物理像素）

        # 音量：步进按 1 算，但连点时把步数攒起来，一次 adb 走完
        self._vol = None            # 当前媒体音量；还没读到就是 None
        self._vol_steps = 0
        self._vol_busy = False
        self._vol_lock = threading.Lock()
        self._edit = None           # 点数字后就地弹出的输入框，结束即销毁

        self.cv = tk.Canvas(self.win, bg=BAR_CV_TOP, bd=0, highlightthickness=0,
                            width=px(self.WIN_W), height=self._h)
        self.cv.pack()

        self._build()
        self._bind()
        self._corner()
        try:
            self.win.after(400, self.sync_volume)   # 起来后补一次音量初值
        except tk.TclError:
            pass

    # ---- 构建 ----

    def _base_h(self):
        """四个按钮 + 顶部把手，不含底部提示行。"""
        return (self.GRIP_H + len(self.ORDER) * self.BTN_H
                + (len(self.ORDER) - 1) * self.GAP)

    def _height(self):
        """没有提示时的逻辑高度；有提示由 _resize() 按文字实际行数算。"""
        return self._base_h() + self.PAD_B

    def _span(self, key):
        """某个按钮的上下边界（物理像素）。"""
        y = px(self.GRIP_H)
        for k, _ in self.ORDER:
            if k == key:
                return y, y + px(self.BTN_H)
            y += px(self.BTN_H) + px(self.GAP)
        return y, y

    def _vol_span(self, key):
        """音量列按三段分：上 +、中数字、下 −，整列跟左边四格一样高。"""
        y0, y1 = px(self.GRIP_H), px(self._base_h())
        step = (y1 - y0) // 3
        if key == "vol_up":
            return y0, y0 + step
        return y1 - step, y1

    def _vol_mid(self):
        """音量列中间那块显示数字的区域（上下边界）。"""
        y0, y1 = px(self.GRIP_H), px(self._base_h())
        step = (y1 - y0) // 3
        return y0 + step, y1 - step

    def _rect(self, key):
        """某个可点区域的矩形 (x0, y0, x1, y1)，物理像素。"""
        if key in ("vol_up", "vol_down", "vol_mid"):
            y0, y1 = (self._vol_mid() if key == "vol_mid"
                      else self._vol_span(key))
            return px(self.W + self.VOL_GAP), y0, px(self.WIN_W), y1
        y0, y1 = self._span(key)
        return 0, y0, px(self.W), y1

    def _build(self):
        cv = self.cv
        self._rects = {}
        # vol_mid 也塞进来：悬停时能跟按钮一样亮起一块，告诉人这块能点
        for key, _label in self.ORDER + self.VOL_ORDER + (("vol_mid", "音量"),):
            self._rects[key] = self._rect(key)

        self._photo = None
        self._cache = {}        # (hot, 高度) -> 画好的图，来回划的时候不用重画
        self._img_item = cv.create_image(0, 0, anchor="nw")

        # 底部提示文字：字体本身有抗锯齿，这行留给 Canvas 画
        self._msg_item = cv.create_text(
            px(self.WIN_W) // 2, px(self._height()), text="", fill=ERR,
            font=(FONT, 8), width=px(self.WIN_W - 4), justify="center", anchor="n")

        # 音量数字：也跟着一块画布走，不参与位图缓存
        vx = (px(self.W + self.VOL_GAP) + px(self.WIN_W)) // 2
        a, b = self._vol_mid()
        self._vol_item = cv.create_text(vx, (a + b) // 2, text="", fill=BAR_ICON,
                                        font=(FONT, 10))

        self._render()

    # ---- 绘制 ----

    def _render(self):
        """把条身（渐变 + 把手 + 高亮块 + 图标）画成一张位图贴上去。"""
        w, h = px(self.WIN_W), self._h
        if not _PIL_OK:
            self._render_plain(w, h)
            return

        key = (self._hot, h)
        if key in self._cache:
            self._photo = self._cache[key]
            self.cv.itemconfigure(self._img_item, image=self._photo)
            self.cv.tag_lower(self._img_item)
            return

        # 渐变先在 1 倍尺寸铺好，再整体放大 4 倍当底 —— 渐变本身不需要超采样
        s = 4
        base = _PILImage.new("RGB", (w, h), BAR_CV_TOP)
        d = _PILDraw.Draw(base)
        top, bot = _rgb(BAR_CV_TOP), _rgb(BAR_CV_BOT)
        for i in range(h):
            t = i / max(h - 1, 1)
            d.line([(0, i), (w, i)],
                   fill=tuple(int(top[k] + (bot[k] - top[k]) * t) for k in range(3)))

        big = base.resize((w * s, h * s), _PILImage.BILINEAR)
        bd = _PILDraw.Draw(big)
        bd.rectangle([0, 0, w * s - 1, h * s - 1], outline=BAR_EDGE, width=s)

        # 顶部把手（只压在主列上，音量那一列留空好拖）
        cx = px(self.W) // 2
        gy = px(self.GRIP_H) // 2
        bd.rounded_rectangle([(cx - px(7)) * s, (gy - px(2)) * s,
                              (cx + px(7)) * s, (gy + px(2)) * s],
                             radius=px(2) * s, fill=BAR_GRIP)

        # 两列之间的分隔线，让音量像挂在旁边的独立小柱
        sx = px(self.W + self.VOL_GAP // 2) * s
        bd.line([sx, px(self.GRIP_H) * s, sx, px(self._base_h()) * s],
                fill=BAR_EDGE, width=s)

        # 悬停那一格的底：圆角矩形 + 一圈青色描边
        if self._hot in self._rects:
            x0, y0, x1, y1 = self._rects[self._hot]
            bd.rounded_rectangle([(x0 + px(3)) * s, (y0 + px(2)) * s,
                                  (x1 - px(3)) * s, (y1 - px(2)) * s],
                                 radius=px(9) * s, fill=BAR_HOT,
                                 outline=BAR_HOT_EDGE, width=s)

        for btn, _label in self.ORDER:      # 别用 key 命名，下面缓存还要用这个变量
            y0, y1 = self._rects[btn][1], self._rects[btn][3]
            color = ((BAR_WARM if btn == "reset" else ACCENT)
                     if btn == self._hot else self._idle_color(btn))
            self._draw_icon(bd, btn, cx, (y0 + y1) // 2, color, s)

        vx = (px(self.W + self.VOL_GAP) + w) // 2
        for btn, _label in self.VOL_ORDER:
            y0, y1 = self._rects[btn][1], self._rects[btn][3]
            color = ACCENT if btn == self._hot else self._idle_color(btn)
            self._draw_icon(bd, btn, vx, (y0 + y1) // 2, color, s)

        im = big.resize((w, h), _PILImage.LANCZOS)
        self._photo = _PILTk.PhotoImage(im)
        self._cache[key] = self._photo
        self.cv.itemconfigure(self._img_item, image=self._photo)
        self.cv.tag_lower(self._img_item)

    def _draw_icon(self, d, key, cx, cy, color, s):
        """四个图标都用多边形/椭圆画，4 倍超采样后缩小，边上不带毛刺。"""
        def z(v):
            return int(round(v * s))

        if key in ("up", "down"):
            hd = px(9)          # 圆心到箭尖
            sh = px(6)          # 箭头半宽
            st = px(1.3)        # 杆半宽
            sign = -1 if key == "up" else 1
            tip = cy + sign * hd
            neck = cy + sign * px(1)
            tail = cy - sign * hd
            pts = [(cx, tip), (cx + sh, neck), (cx + st, neck),
                   (cx + st, tail), (cx - st, tail), (cx - st, neck),
                   (cx - sh, neck)]
            d.polygon([(z(x), z(y)) for x, y in pts], fill=color)

        elif key == "tap":
            r = px(8)
            d.ellipse([z(cx - r), z(cy - r), z(cx + r), z(cy + r)],
                      outline=color, width=z(px(1.8)))
            r2 = px(2.6)
            d.ellipse([z(cx - r2), z(cy - r2), z(cx + r2), z(cy + r2)], fill=color)

        elif key in ("vol_up", "vol_down"):     # 音量：粗横杠，+ 再加一竖
            arm = px(7)
            th = px(1.5)
            d.rounded_rectangle([z(cx - arm), z(cy - th),
                                 z(cx + arm), z(cy + th)],
                                radius=z(th), fill=color)
            if key == "vol_up":
                d.rounded_rectangle([z(cx - th), z(cy - arm),
                                     z(cx + th), z(cy + arm)],
                                    radius=z(th), fill=color)

        else:                   # reset：右上方留口的回环箭头
            r = px(8)
            d.arc([z(cx - r), z(cy - r), z(cx + r), z(cy + r)],
                  start=40, end=320, fill=color, width=z(px(1.8)))
            # 箭头尖钉在弧的右上端点（320° 处），沿着顺时针切线方向伸出去，
            # 不然会像凭空多出来的一撇，接不上弧。
            tip_x, tip_y = cx + px(6.1), cy - px(5.1)
            tri = [(tip_x + px(2.4), tip_y + px(2.9)),
                   (tip_x - px(3.1), tip_y + px(2.6)),
                   (tip_x + px(3.1), tip_y - px(2.6))]
            d.polygon([(z(x), z(y)) for x, y in tri], fill=color)

    def _render_plain(self, w, h):
        """没有 Pillow 的退路：纯色底 + 字体图标，锯齿认了。"""
        cv = self.cv
        cv.delete("fb")
        cv.create_rectangle(0, 0, w, h, fill=BAR_CV_TOP, outline=BAR_EDGE, tags="fb")
        cx = px(self.W) // 2
        gy = px(self.GRIP_H) // 2
        _round_rect(cv, cx - px(7), gy - px(2), cx + px(7), gy + px(2), px(2),
                    fill=BAR_GRIP, outline="", tags="fb")
        # 两列之间的分隔线
        sx = px(self.W + self.VOL_GAP // 2)
        cv.create_line(sx, px(self.GRIP_H), sx, px(self._base_h()),
                       fill=BAR_EDGE, tags="fb")
        if self._hot in self._rects:
            x0, y0, x1, y1 = self._rects[self._hot]
            _round_rect(cv, x0 + px(3), y0 + px(2), x1 - px(3), y1 - px(2), px(9),
                        fill=BAR_HOT, outline=BAR_HOT_EDGE, tags="fb")
        glyph = {"up": "\u2191", "tap": "\u25ce", "down": "\u2193",
                 "reset": "\u21ba", "vol_up": "+", "vol_down": "\u2212"}
        for key, _label in self.ORDER + self.VOL_ORDER:
            x0, y0, x1, y1 = self._rects[key]
            color = (ACCENT if key in ("up", "tap", "down", "vol_up", "vol_down")
                     else BAR_WARM) if key == self._hot else self._idle_color(key)
            cv.create_text((x0 + x1) // 2, (y0 + y1) // 2, text=glyph[key],
                           fill=color, font=(SYMBOL_FONT, 15), tags="fb")
        cv.tag_lower("fb")

    def _idle_color(self, key):
        return BAR_WARM if key == "reset" else BAR_ICON

    # ---- 事件 ----

    def _bind(self):
        cv = self.cv
        cv.bind("<Button-1>", self._press_ev)
        cv.bind("<B1-Motion>", self._motion_ev)
        cv.bind("<ButtonRelease-1>", self._release_ev)
        cv.bind("<Motion>", self._hover_ev)
        cv.bind("<Enter>", self._on_enter)
        cv.bind("<Leave>", self._on_leave)
        for w in (self.win, cv):
            w.bind("<Button-3>", self._menu)

    def _hit(self, x, y):
        """按坐标找落在哪个区域：grip / 四个手势键 / 音量加减 / 中间数字。"""
        if y < px(self.GRIP_H):
            return "grip"
        for key, (x0, y0, x1, y1) in self._rects.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return key
        return None

    def _press_ev(self, event):
        self._press = (event.x_root, event.y_root, self._hit(event.x, event.y))
        self._grab_off = (event.x_root - self.win.winfo_x(),
                          event.y_root - self.win.winfo_y())
        self._moved = False

    def _motion_ev(self, event):
        if not self._press:
            return
        if not self._moved:
            if (abs(event.x_root - self._press[0])
                    + abs(event.y_root - self._press[1]) <= px(3)):
                return
            # 抖了一下就当作拖，别误触发手势
            self._moved = True
            self._set_hot(None)
            self._cursor("grip")
        self.win.geometry("+%d+%d" % (event.x_root - self._grab_off[0],
                                      event.y_root - self._grab_off[1]))

    def _release_ev(self, event):
        press, self._press = self._press, None
        moved, self._moved = self._moved, False     # 复位，否则拖完之后 hover 一直不亮
        if not press:
            return
        if moved:
            # 拖完手还压在条上：立刻把那一格的高亮补回来，不用再晃一下鼠标
            self._set_hot(self._hit(event.x, event.y))
            return
        key = press[2]
        if key and key == self._hit(event.x, event.y) and key in self._rects:
            self._fire(key)

    def _fire(self, key):
        if key == "reset":
            self.app.restart()
        elif key in ("vol_up", "vol_down"):
            self._vol_bump(1 if key == "vol_up" else -1)
        elif key == "vol_mid":
            self._vol_edit()
        else:
            self.app.gesture(key)

    def _hover_ev(self, event):
        if self._moved:
            return
        key = self._hit(event.x, event.y)
        self._set_hot(key)
        self._cursor(key)

    def _cursor(self, key):
        """把手区「可移动」、数字区「可输入」，按钮区手型 —— 告诉人这里能干嘛。"""
        if key == "grip":
            want = "fleur"
        elif key == "vol_mid":
            want = "xterm"
        else:
            want = "hand2" if key else ""
        if want != self._cur:
            self._cur = want
            try:
                self.cv.configure(cursor=want)
            except tk.TclError:
                pass

    def _set_hot(self, key):
        """悬停高亮：按钮垫一块圆角亮底、图标转成强调色，然后整张图重绘。"""
        if key == self._hot:
            return
        self._hot = key
        self._render()

    # ---- 媒体音量 ----

    def sync_volume(self):
        """连上后读一次当前音量填到中间那格；adb 放后台，别卡 UI。"""
        if not self.app.device:
            return
        threading.Thread(target=self._vol_sync_worker, daemon=True).start()

    def _vol_sync_worker(self):
        got = self.app.adb.volume_get(self.app.device)
        if got:
            self.app.ui(lambda v=got[0]: self._vol_show(v))

    def _vol_bump(self, delta):
        """点一下走 1 格。连点就把步数攒着，轮到 worker 时一次走完。"""
        if not self.app.device:
            return
        with self._vol_lock:
            self._vol_steps += delta
            if self._vol_busy:
                return
            self._vol_busy = True
        threading.Thread(target=self._vol_worker, daemon=True).start()

    def _vol_worker(self):
        while True:
            with self._vol_lock:
                steps, self._vol_steps = self._vol_steps, 0
                if not steps:
                    self._vol_busy = False
                    return
            got = self.app.adb.volume_get(self.app.device)
            if not got:
                self.app.ui(lambda: self.flash("音量读不到"))
                with self._vol_lock:
                    self._vol_steps = 0
                    self._vol_busy = False
                return
            cur, top = got
            new = max(0, min(top, cur + steps))
            real = self.app.adb.volume_set(
                self.app.device, new, known=got) if new != cur else got
            shown = real[0] if real else new
            self.app.ui(lambda v=shown: self._vol_show(v, hot=True))

    def _vol_to(self, value):
        """直接设到某个值（输入框用）；越界在 worker 里夹到 [0, 上限]。"""
        if not self.app.device:
            return
        threading.Thread(target=self._vol_to_worker,
                         args=(value,), daemon=True).start()

    def _vol_to_worker(self, value):
        got = self.app.adb.volume_get(self.app.device)
        if not got:
            self.app.ui(lambda: self.flash("音量读不到"))
            return
        cur, top = got
        want = max(0, min(top, int(value)))
        real = (self.app.adb.volume_set(self.app.device, want, known=got)
                if want != cur else got)
        shown = real[0] if real else want
        self.app.ui(lambda v=shown: self._vol_show(v, hot=True))

    def _vol_show(self, value, hot=False):
        try:
            self._vol = value
            self.cv.itemconfigure(self._vol_item, text=str(value),
                                  fill=ACCENT if hot else BAR_ICON)
        except tk.TclError:          # 条已经被重启销毁了
            return
        if hot:
            self.flash("音量 %d" % value, ms=1200)
            try:
                self.win.after(1400, self._vol_cool)
            except tk.TclError:
                pass

    def _vol_cool(self):
        try:
            if self._hot not in ("vol_up", "vol_down"):
                self.cv.itemconfigure(self._vol_item, fill=BAR_ICON)
        except tk.TclError:
            pass

    # ---- 直接输入音量 ----

    def _vol_edit(self):
        """点中间的数字就地变成输入框，敲个数回车就设过去。"""
        if self._edit is not None or not self.app.device:
            return
        a, b = self._vol_mid()
        x0 = px(self.W + self.VOL_GAP)
        w = px(self.WIN_W) - x0
        ent = tk.Entry(
            self.cv, bd=0, relief="flat", justify="center",
            bg=BAR_HOT, fg=BAR_WARM, insertbackground=BAR_WARM,
            selectbackground=BAR_HOT_EDGE, selectforeground="#ffffff",
            highlightthickness=max(px(1), 1),
            highlightbackground=BAR_HOT_EDGE, highlightcolor=ACCENT,
            font=(FONT, 9))
        ent.place(x=x0 + px(3), y=a + px(4),
                  width=max(w - px(6), px(18)),
                  height=max((b - a) - px(8), px(16)))
        ent.configure(validate="key", validatecommand=(
            self.win.register(lambda s: s == "" or (s.isdigit() and len(s) <= 4)),
            "%P"))
        if self._vol is not None:
            ent.insert(0, str(self._vol))
            ent.select_range(0, "end")

        self._edit = ent
        self.cv.itemconfigure(self._vol_item, state="hidden")
        self._set_alpha(1.0)          # 10% 透明下根本看不清输入框
        ent.bind("<Return>", lambda e: self._vol_commit())
        ent.bind("<KP_Enter>", lambda e: self._vol_commit())
        ent.bind("<Escape>", lambda e: self._vol_cancel())
        ent.bind("<FocusOut>", lambda e: self._vol_commit())   # 点别处也算确认
        self.win.lift()
        self.win.focus_force()        # overrideredirect 窗口得硬抢一次焦点
        ent.focus_force()
        ent.icursor("end")

    def _vol_commit(self):
        ent = self._edit
        if ent is None:
            return
        try:
            text = ent.get().strip()
        except tk.TclError:
            text = ""
        self._close_edit()
        if not text:
            return
        try:
            self._vol_to(int(text))
        except ValueError:
            pass

    def _vol_cancel(self):
        self._close_edit()

    def _close_edit(self):
        ent, self._edit = self._edit, None
        if ent is not None:
            try:
                ent.destroy()
            except tk.TclError:
                pass
        try:
            self.cv.itemconfigure(self._vol_item, state="normal")
        except tk.TclError:
            pass
        self._set_hot(None)
        self._cursor(None)
        self._refresh_alpha()

    # ---- 位置 / 拖动 ----

    def show_default(self):
        """连上后默认摆在屏幕正中（按工作区算，扣掉任务栏）。"""
        self.win.update_idletasks()
        w = max(self.win.winfo_width(), self.win.winfo_reqwidth())
        h = max(self.win.winfo_height(), self.win.winfo_reqheight())
        wa = work_area()
        if wa:
            left, top, right, bottom = wa
        else:
            left = top = 0
            right, bottom = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        x = left + max((right - left - w) // 2, 0)
        y = top + max((bottom - top - h) // 2, 0)
        self.win.geometry("+%d+%d" % (x, y))
        self._refresh_alpha()        # overrideredirect 窗口要在 map 之后设一次才稳
        self.win.lift()

    def _corner(self):
        """Win11 的窗口圆角：无边框窗口不会自动有，得手动申请一次。没有这 API 就算了。"""
        if os.name != "nt":
            return
        try:
            self.win.update_idletasks()
            raw = self.win.winfo_id()
            hwnd = ctypes.windll.user32.GetParent(raw) or raw
            # DWMWA_WINDOW_CORNER_PREFERENCE=33, DWMWCP_ROUND=2
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        except Exception:
            pass

    # ---- 透明度 ----

    def _on_enter(self, _event=None):
        self._cancel_hover()
        self._hovering = True
        self._refresh_alpha()

    def _on_leave(self, _event=None):
        self._set_hot(None)
        self._cancel_hover()
        self._hovering = False
        try:
            self._hover_job = self.win.after(150, self._fade_out)
        except tk.TclError:
            pass

    def _fade_out(self):
        self._hover_job = None
        self._refresh_alpha()

    def _cancel_hover(self):
        if self._hover_job is not None:
            try:
                self.win.after_cancel(self._hover_job)
            except tk.TclError:
                pass
            self._hover_job = None

    def _set_alpha(self, value):
        try:
            self.win.attributes("-alpha", value)
        except tk.TclError:
            pass

    def _refresh_alpha(self):
        """三条路：在输入 > 鼠标在上面 > 有提示文字 > 平时。10% 下文字读不出来，所以会提亮。"""
        if self._edit is not None:
            value = 1.0
        elif self._hovering:
            value = BAR_ALPHA_HOVER
        elif self._alert:
            value = BAR_ALPHA_MSG
        else:
            value = BAR_ALPHA
        self._set_alpha(value)

    # ---- 提示行 ----

    def _set_msg(self, text, color):
        """提示文字：有内容才把条撑长一行，清空就缩回去，不留死白。"""
        if text == self._msg_text:
            self.cv.itemconfigure(self._msg_item, fill=color)
            return
        self._msg_text = text
        self.cv.itemconfigure(self._msg_item, text=text, fill=color)
        self._resize()

    def _resize(self):
        """提示文字有几行就长多高 —— 不写死，免得换行后被裁掉。"""
        base = px(self._base_h())
        if self._msg_text:
            box = self.cv.bbox(self._msg_item) or (0, 0, 0, px(self.MSG_H))
            self._h = (base + px(self.MSG_GAP)
                       + max(box[3] - box[1], px(10)) + px(self.PAD_B))
        else:
            self._h = px(self._height())
        if len(self._cache) > 24:   # 高度组合就那几种，攒多了才清一次
            self._cache.clear()
        self.cv.configure(height=self._h)
        self.cv.coords(self._msg_item, px(self.WIN_W) // 2, base + px(self.MSG_GAP))
        self._render()

    def note(self, text):
        self._flash_seq += 1        # 常驻提示一出现，就别让 flash 的定时器再清它
        self._set_msg(text or "", ERR)
        self._alert = bool(text)
        self._refresh_alpha()

    def flash(self, text, ms=4000):
        """临时提示，几秒后自己消失。"""
        self._flash_seq += 1
        seq = self._flash_seq
        self._set_msg(text, WARN)
        self._alert = True
        self._refresh_alpha()

        def clear():
            if seq == self._flash_seq and self._msg_text == text:
                self._set_msg("", ERR)
                self._alert = False
                self._refresh_alpha()

        try:
            self.win.after(ms, clear)
        except tk.TclError:
            pass

    def clear_note(self):
        self._set_msg("", ERR)
        self._alert = False
        self._refresh_alpha()

    # ---- 其它 ----

    def _menu(self, event):
        m = tk.Menu(self.win, tearoff=0)
        m.add_command(label="重新连接", command=self.app.restart)
        m.add_separator()
        m.add_command(label="退出", command=self.app.quit)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def destroy(self):
        self._cancel_hover()
        self._edit = None            # 输入框跟着窗口一起没了，别留悬挂引用
        try:
            self.win.destroy()
        except tk.TclError:
            pass


# ---------------------------------------------------------------- 主程序

class App:
    def __init__(self):
        self.adb = Adb()
        self.root = tk.Tk()
        try:
            # 一个 point 占多少像素；设对了字体才会按真实 DPI 渲染
            self.root.tk.call("tk", "scaling", (SCALE * 96.0) / 72.0)
        except tk.TclError:
            pass
        self.root.title(APP_NAME)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

        self.state = "idle"          # idle / scan / manual / pair / bar
        self.run_id = 0              # 每重启一次 +1，旧线程看到不一致就自己退
        self.device = ""
        self.size = (0, 0)
        self.bar = None
        self.ok_btn = None
        self.octets = []             # 4 段 IP 输入框
        self.port_entry = None
        self.code_entry = None
        self.manual_cp = None        # 手动连接时输入的地址，配对后还要用它兜底
        self.notes = set()           # 扫到过的连接地址，配对时反查
        self.recent = []             # [(host, port)] 见过的地址，最近的在前，喂给下拉框
        self.ui_queue = queue.Queue()
        self.gesture_lock = threading.Lock()
        self.busy = False
        self._bar_shown = False    # 文本区滚动条当前是不是露着
        self._sync_guard = False
        self._pos = None           # 窗口左上角；None 表示还没摆过（首次居中）
        self.hotkeys = HotKeys(self)

        self._build()
        self._pump()
        self.root.after(150, self.start)

    # ============================================================ 界面骨架

    def _init_ttk(self):
        """把 ttk 拉成深色，并且统一成可自定义颜色的 clam 主题。

        Windows 默认的 vista 主题会把 Combobox 的底色画成系统白，改不动；
        clam 是纯 Tk 绘制的，颜色全听样式表的。这个程序别处没用 ttk，
        换主题不会影响任何现有控件。
        """
        st = ttk.Style(self.root)
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        try:
            st.configure("Dark.TCombobox",
                         fieldbackground=ENTRY_BG, background=BTN_BG,
                         foreground=FG, arrowcolor=FG, arrowsize=px(9),
                         bordercolor=BORDER, lightcolor=ENTRY_BG,
                         darkcolor=ENTRY_BG, insertcolor=FG,
                         selectbackground=ACCENT, selectforeground=BG,
                         padding=(px(6), px(2)))
            st.map("Dark.TCombobox",
                   fieldbackground=[("readonly", ENTRY_BG), ("disabled", PANEL)],
                   bordercolor=[("focus", ACCENT)],
                   lightcolor=[("focus", ENTRY_BG)],
                   darkcolor=[("focus", ENTRY_BG)],
                   arrowcolor=[("active", ACCENT)])
        except tk.TclError:
            pass
        # 普通输入框也换成 ttk，否则和下拉框放一行会一边有描边一边没有
        try:
            st.configure("Dark.TEntry",
                         fieldbackground=ENTRY_BG, foreground=FG,
                         insertcolor=FG, bordercolor=BORDER,
                         lightcolor=BORDER, darkcolor=BORDER,
                         selectbackground=ACCENT, selectforeground=BG,
                         padding=(px(6), px(2)))
            st.map("Dark.TEntry",
                   bordercolor=[("focus", ACCENT)],
                   lightcolor=[("focus", ACCENT)],
                   darkcolor=[("focus", ACCENT)])
        except tk.TclError:
            pass
        # 下拉列表自带的那根滚动条是 ttk 的，漏掉它就露出一条浅灰。
        # 注意 ttk::scrollbar 的实际样式名是 Vertical.TScrollbar，
        # 只配 TScrollbar 是不生效的（踩过）。
        for sb in ("TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"):
            try:
                st.configure(sb, background=BTN_BG, troughcolor=BG,
                             bordercolor=BG, lightcolor=BTN_BG,
                             darkcolor=BTN_BG, arrowcolor=MUTED, gripcount=0)
                st.map(sb, background=[("active", BORDER)])
            except tk.TclError:
                pass
        # 下拉列表外面还包了一圈 ComboboxPopdownFrame，默认也是浅色
        try:
            st.configure("ComboboxPopdownFrame", background=PANEL,
                         bordercolor=BORDER, borderwidth=1, relief="solid")
        except tk.TclError:
            pass
        # 下拉那个列表是个普通 Tk Listbox，不走 ttk 样式，只能走 option 数据库
        for k, v in (("background", PANEL), ("foreground", FG),
                     ("selectBackground", ACCENT), ("selectForeground", BG),
                     ("font", (FONT, 10)), ("borderWidth", 0)):
            self.root.option_add("*TCombobox*Listbox." + k, v)

    def _build(self):
        self._init_ttk()
        wrap = tk.Frame(self.root, bg=BG, padx=px(18), pady=px(14))
        wrap.pack(fill="both", expand=True)

        head = tk.Frame(wrap, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text=APP_NAME, bg=BG, fg=FG,
                 font=(FONT, 11, "bold")).pack(side="left")
        self.dot = tk.Label(head, text="●", bg=BG, fg=MUTED, font=(FONT, 9))
        self.dot.pack(side="right")

        # 输入模块先占住底部，文本再长也压不到它
        self.body = tk.Frame(wrap, bg=BG)
        self.body.pack(side="bottom", fill="x", pady=(px(12), 0))

        # 中间的文本区：超过 MSG_MAX_H 就在自己内部滚动，不撑窗口
        self.msg_box = tk.Frame(wrap, bg=BG)
        self.msg_box.pack(fill="both", expand=True, pady=(px(8), 0))

        self.msg_canvas = tk.Canvas(self.msg_box, bg=BG, bd=0,
                                    highlightthickness=0, height=px(MSG_MIN_H))
        self.msg_bar = tk.Scrollbar(self.msg_box, orient="vertical",
                                    command=self.msg_canvas.yview,
                                    width=px(8), bg=BG, troughcolor=BG,
                                    activebackground=BORDER, relief="flat", bd=0)
        self.msg_canvas.configure(yscrollcommand=self._scroll_set)
        self.msg_canvas.pack(side="left", fill="both", expand=True)

        self.msg_inner = tk.Frame(self.msg_canvas, bg=BG)
        self._msg_win = self.msg_canvas.create_window(
            (0, 0), window=self.msg_inner, anchor="nw")
        self.msg_canvas.bind("<Configure>", self._msg_wide)

        self.lbl_status = tk.Label(self.msg_inner, text="准备中…", bg=BG, fg=FG,
                                   font=(FONT, 10), anchor="w", justify="left",
                                   wraplength=WIN_W - px(40))
        self.lbl_status.pack(fill="x", pady=(0, px(2)))

        self.lbl_detail = tk.Label(self.msg_inner, text="", bg=BG, fg=MUTED,
                                   font=(FONT, 9), anchor="w", justify="left",
                                   wraplength=WIN_W - px(40))
        self.lbl_detail.pack(fill="x")

        self.lbl_error = tk.Label(self.msg_inner, text="", bg=BG, fg=ERR,
                                  font=(FONT, 9), anchor="w", justify="left",
                                  wraplength=WIN_W - px(40))
        self.lbl_error.pack(fill="x")

        self._wheel_bind(self.msg_inner)

        self.root.bind("<Configure>", self._on_move, add="+")
        self.place(px(150))
        self.root.bind("<Escape>", self.on_escape)

    def fit(self):
        self.root.update_idletasks()
        h = self.root.winfo_reqheight()
        self.place(max(h, px(130)))

    # ---- 文本区：超高了就滚动 ----

    def _scroll_set(self, first, last):
        self.msg_bar.set(first, last)

    def _msg_wide(self, event):
        """内层 Frame 跟着 canvas 的宽度走，否则文字会按最宽那行排版。"""
        self.msg_canvas.itemconfigure(self._msg_win, width=max(event.width, 1))

    def _wheel(self, event):
        if not self._bar_shown:
            return
        self.msg_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _wheel_bind(self, widget):
        widget.bind("<MouseWheel>", self._wheel, add="+")
        for child in widget.winfo_children():
            self._wheel_bind(child)

    def _sync_msg(self):
        """按文本实际高度调整滚动区：不超过上限就原样显示，超了就出滚动条。"""
        if self._sync_guard:
            return
        self._sync_guard = True
        try:
            self.msg_inner.update_idletasks()
            h = self.msg_inner.winfo_reqheight()
            maxh = MSG_MAX_H
            show = h > maxh
            if show != self._bar_shown:
                self._bar_shown = show
                if show:
                    self.msg_bar.pack(side="right", fill="y")
                    # 有滚动条了，文字宽度要缩一点，重新量一次
                    wrap_w = WIN_W - px(40) - px(10)
                    for lbl in (self.lbl_status, self.lbl_detail, self.lbl_error):
                        lbl.configure(wraplength=wrap_w)
                else:
                    self.msg_bar.pack_forget()
                    wrap_w = WIN_W - px(40)
                    for lbl in (self.lbl_status, self.lbl_detail, self.lbl_error):
                        lbl.configure(wraplength=wrap_w)
                self.msg_inner.update_idletasks()
                h = self.msg_inner.winfo_reqheight()
            height = max(MSG_MIN_H, min(h, maxh))
            self.msg_canvas.configure(height=height)
            self.msg_canvas.configure(
                scrollregion=(0, 0, max(self.msg_inner.winfo_reqwidth(), 1), h))
            if show:
                self.msg_canvas.yview_moveto(1.0)   # 最新那行在下面，滚到底
        finally:
            self._sync_guard = False
        self.fit()

    def place(self, height):
        """摆窗口：第一次放屏幕正中，之后只改高度，位置跟着窗口走。

        以前每次刷新都重算居中，用户把窗口拖到别处、一刷新又弹回中间，很难受。
        现在位置记住在 _pos 里（用户拖动时由 _on_move 更新），只做防出屏的夹取。
        """
        w = WIN_W
        area = work_area() or (0, 0, self.root.winfo_screenwidth(),
                               self.root.winfo_screenheight())
        left, top, right, bottom = area
        if self._pos is None:
            x = left + (right - left - w) // 2
            y = top + (bottom - top - height) // 2
        else:
            x, y = self._pos
            x = max(left, min(x, right - w))
            y = max(top, min(y, bottom - height))   # 变高之后别被任务栏吃掉
        self._pos = (x, y)
        self.root.geometry("%dx%d+%d+%d" % (w, height, x, y))

    def _on_move(self, event):
        """窗口被拖到别处时记住位置，下次变高就按这个位置长。"""
        if event.widget is not self.root:
            return
        try:
            if self.root.state() != "normal":
                return
            pos = (self.root.winfo_x(), self.root.winfo_y())
        except tk.TclError:
            return
        if pos != self._pos:
            self._pos = pos

    # ---- 文案 ----

    def say(self, status, detail="", color=FG):
        self.lbl_status.configure(text=status, fg=color)
        self.lbl_detail.configure(text=detail)
        self._sync_msg()

    def error(self, text=""):
        self.lbl_error.configure(text=text)
        self._sync_msg()

    def dot_color(self, color):
        self.dot.configure(fg=color)

    # ---- 线程 → UI ----

    def ui(self, fn):
        self.ui_queue.put(fn)

    def ui_if(self, rid, fn):
        if rid == self.run_id:
            self.ui(fn)

    def _pump(self):
        if getattr(self, "_closed", False):
            return
        try:
            while True:
                fn = self.ui_queue.get_nowait()
                try:
                    fn()
                except Exception:                    # noqa: BLE001
                    pass
        except queue.Empty:
            pass
        try:
            self._pump_id = self.root.after(50, self._pump)
        except tk.TclError:
            pass

    # ============================================================ 启动 / 扫描

    def start(self):
        if not self.adb.path:
            self.say("找不到 adb", "把 platform-tools 里的 adb.exe 和两个 DLL 放进 adb\\ 子目录。", ERR)
            self.dot_color(ERR)
            return
        self.start_scan()

    def start_scan(self):
        self.run_id += 1
        rid = self.run_id
        self.state = "scan"
        self.clear_body()
        self.error("")
        self.say("正在扫描 mDNS …", "每 2.5 秒一轮，扫到就自动连。按 Esc 手动输入。")
        self.dot_color(ACCENT)
        threading.Thread(target=self._scan_loop, args=(rid,), daemon=True).start()

    def _alive(self, rid):
        return rid == self.run_id

    def _scan_loop(self, rid):
        # 开扫前清一遍 adb 服务：死连接和旧 mDNS 缓存不清，会一直扫到已经没用的端口
        self.adb.run(["kill-server"], 10)
        t0 = time.time()
        n = 0
        fails = 0
        hinted = False

        while self._alive(rid):
            n += 1
            elapsed = int(time.time() - t0)
            self.ui_if(rid, lambda n=n, e=elapsed: self.say(
                "正在扫描 mDNS …",
                "第 %d 次 · 已等 %d 秒 · 按 Esc 手动输入" % (n, e)))

            targets = self.adb.connect_targets()
            self.notes.update(targets)
            for t in targets:                       # 扫到的地址顺手存进下拉候选
                saw = parse_hostport(t)
                if saw:
                    self._remember(*saw)

            for t in targets:
                if not self._alive(rid):
                    return
                self.ui_if(rid, lambda t=t: self.say("连接 %s …" % t, "mDNS 已报出端口，正在连"))
                ok, reason = self._try_connect(t)
                if ok:
                    self.ui_if(rid, lambda t=t: self._connected(t))
                    return
                if reason in ("handshake", "timeout"):
                    fails += 1
                    self.ui_if(rid, lambda f=fails: self.error(
                        "端口通，但没握上手（第 %d/%d 次）。" % (f, MAX_HANDSHAKE_FAILS)))
                    if fails >= MAX_HANDSHAKE_FAILS:
                        self.ui_if(rid, lambda: self.enter_pair(direct=True))
                        return
                else:
                    self.ui_if(rid, lambda: self.error(""))

            # 顺手看 adb：插着 USB、或上次的连接还活着，不用等 mDNS
            devs = self.adb.devices()
            online = [d for d in devs if d.state == "device"]
            pending = [d for d in devs if d.state != "device"]

            if len(online) == 1:
                self.ui_if(rid, lambda s=online[0].serial: self._connected(s))
                return
            if len(online) > 1:
                self.ui_if(rid, lambda lst=list(online): self.show_picker(lst))
                return

            if pending and not hinted:
                hinted = True
                d = pending[0]
                self.ui_if(rid, lambda d=d: self.error(
                    "adb 里有「%s」：%s（%s）— 多半是端口变了，继续等；不想等按 Esc。"
                    % (state_text(d.state), d.serial, link_kind(d.serial))))

            # 补足 2.5 秒间隔，期间随时能被 Esc 打断
            deadline = time.time() + SCAN_INTERVAL
            while time.time() < deadline and self._alive(rid):
                time.sleep(0.1)

    # ---- 单次连接 ----

    def _try_connect(self, target, attempts=1, timeout=20):
        """返回 (是否连上, 失败原因)。原因：port / handshake / timeout。"""
        hp = parse_hostport(target)
        if not hp:
            return False, "port"
        host, port = hp
        if not port_open(host, port):
            return False, "port"

        self.adb.disconnect_all()
        reason = "handshake"
        for i in range(attempts):
            if i:
                time.sleep(1.2)
            code, out, err, timed_out = self.adb.connect(target, timeout)
            if timed_out:
                reason = "timeout"
            time.sleep(0.7)
            if self.adb.is_online(target):
                return True, ""
            if timed_out:
                break
            text = (out or "") + (err or "")
            if "connected to" in text or "already connected" in text:
                on = [d for d in self.adb.devices() if d.state == "device"]
                if len(on) == 1:
                    return True, ""          # adb 登记的可能是别名，认这一台
        return False, reason

    # ============================================================ 连接成功 → 悬浮条

    def _connected(self, serial):
        self.device = serial
        self.state = "bar"
        self.error("")
        self.say("已连接", serial)
        self.dot_color(ACCENT)
        # 分辨率要跑 adb，别在 UI 线程里等
        threading.Thread(target=self._finish_connect, args=(serial,),
                         daemon=True).start()

    def _finish_connect(self, serial):
        size = None
        for _ in range(3):
            size = self.adb.screen_size(serial)
            if size:
                break
            time.sleep(0.6)
        if not size:
            self.ui(lambda: (self.error(
                "拿不到分辨率（adb shell wm size 失败），再试一次？"), self.show_retry()))
            return
        self.ui(lambda: self._open_bar(size))

    def _open_bar(self, size):
        self.size = size
        try:
            self.root.withdraw()
        except tk.TclError:
            return
        self.show_bar()

    def show_bar(self):
        if self.bar:
            self.bar.destroy()
        self.bar = Bar(self)
        self.bar.show_default()
        self.hotkeys.start()        # 悬浮条出现才占热键，没连上时不抢键

    # ============================================================ 手动连接模块

    def clear_body(self):
        for w in self.body.winfo_children():
            w.destroy()
        self.ok_btn = None
        self.octets = []
        self.port_entry = None
        self.code_entry = None
        self.busy = False

    def _entry(self, parent, value="", width=17):
        e = ttk.Entry(parent, font=(FONT, 10), width=width, style="Dark.TEntry")
        e.insert(0, value)
        if value:
            e.icursor("end")
        return e

    def _picker(self, parent, value="", width=14, values=()):
        """能打字也能下拉选的输入框：ttk.Combobox 套深色样式。

        state="normal" 是关键，readonly 就只让选了。
        """
        cb = ttk.Combobox(parent, values=list(values), width=width,
                          font=(FONT, 10), style="Dark.TCombobox",
                          state="normal", justify="left")
        cb.set(value)
        if value:
            cb.icursor("end")
        return cb

    # ---- 地址历史：喂下拉框，只存内存，不落盘 ----

    def _remember(self, host, port):
        try:
            item = (host, int(port))
        except (TypeError, ValueError):
            return
        if item in self.recent:
            self.recent.remove(item)
        self.recent.insert(0, item)
        del self.recent[12:]

    def _hist_ports(self, host=""):
        """传了 host 就只列这台机器的端口；没传就全列，末尾垫个 5555。"""
        out = []
        for h, p in self.recent:
            if host and h != host:
                continue
            s = str(p)
            if s not in out:
                out.append(s)
        if not host and "5555" not in out:
            out.append("5555")
        return out

    def _num_picker(self, parent, value, width, lo, hi, values=(), step=1):
        """数字框：能打字、能下拉、滚轮直接加减。"""
        cb = self._picker(parent, value, width, values)
        cb.bind("<MouseWheel>", lambda e, w=cb: self._bump(w, lo, hi, step, e))
        return cb

    def _bump(self, w, lo, hi, step, event):
        try:
            n = int(w.get().strip())
        except ValueError:
            n = lo
        n = max(lo, min(hi, n + (step if event.delta > 0 else -step)))
        w.set(str(n))
        w.icursor("end")
        return "break"                  # 别让滚轮事件再冒泡去滚文本区

    def _sync_ports(self, _event=None):
        """前四段拼出 host，端口候选就跟着换。"""
        if not self.port_entry or not self.octets:
            return
        host = ".".join(w.get().strip() for w in self.octets)
        self.port_entry.configure(values=self._hist_ports(host))

    def _spread(self, txt, idx):
        """把一整串地址铺到各段上（粘贴 192.168.88.9:42123 这种）。"""
        host, _, port = txt.partition(":")
        parts = [p for p in host.split(".") if p != ""]
        for i, p in enumerate(parts[:IP_SEGS - idx]):
            if p.isdigit():
                self.octets[idx + i].set(str(min(255, int(p))))
        port = port.strip()
        if port.isdigit():
            self.port_entry.set(str(min(65535, int(port))))

    def _octet_typed(self, idx):
        """打一个 . 就跳到下一段；粘进整串就整行拆开。"""
        w = self.octets[idx]
        txt = w.get().strip()
        if txt.endswith("."):
            w.set(txt[:-1].strip())
            if idx + 1 < IP_SEGS:
                nxt = self.octets[idx + 1]
                nxt.focus_set()
                nxt.selection_range(0, "end")
            return
        if ":" in txt or "." in txt:
            self._spread(txt, idx)
        self._sync_ports()

    def _addr_row(self, f, host="", port="", row=0, label="IP", pady=0):
        """一行地址：4 段数字 + 固定小数点 + 固定冒号 + 端口。

        返回下一列列号，按钮由调用方接着往右摆。
        """
        octs = [o for o in host.split(".") if o != ""][:IP_SEGS]
        octs += [""] * (IP_SEGS - len(octs))
        if not any(octs):
            octs = ["192", "168", "88", ""]

        tk.Label(f, text=label, bg=BG, fg=MUTED, font=(FONT, 9)).grid(
            row=row, column=0, sticky="w", pady=pady)

        self.octets = []
        col = 1
        for i in range(IP_SEGS):
            if i:
                # 小数点也是死标签，跟冒号一个道理
                tk.Label(f, text=".", bg=BG, fg=MUTED,
                         font=(FONT, 11)).grid(row=row, column=col, padx=px(1))
                col += 1
            w = self._num_picker(f, octs[i], 3, 0, 255, OCTET_VALUES)
            w.grid(row=row, column=col, sticky="we",
                   padx=(px(6) if i == 0 else 0, 0), pady=pady)
            w.bind("<KeyRelease>", lambda e, idx=i: self._octet_typed(idx))
            w.bind("<<ComboboxSelected>>", lambda e, idx=i: self._octet_typed(idx))
            self.octets.append(w)
            col += 1

        tk.Label(f, text=":", bg=BG, fg=MUTED,
                 font=(FONT, 11)).grid(row=row, column=col, padx=px(6))
        col += 1

        self.port_entry = self._num_picker(f, port, 6, 1, 65535,
                                           self._hist_ports(host))
        self.port_entry.grid(row=row, column=col, sticky="we",
                             padx=(0, px(8)), pady=pady)
        return col + 1

    def _read_addr(self):
        """四段 + 端口 -> ((host, port), "") 或 (None, 错误文案)。"""
        seg = []
        for i, w in enumerate(self.octets):
            t = w.get().strip()
            if not t:
                return None, "第 %d 段是空的。" % (i + 1)
            if not t.isdigit():
                return None, "第 %d 段只认半角数字。" % (i + 1)
            n = int(t)
            if not 0 <= n <= 255:
                return None, "第 %d 段得在 0~255 之间。" % (i + 1)
            seg.append(str(n))

        port = self.port_entry.get().strip()
        if not port:
            return None, "端口不能空 —— IP 后面冒号右边那串数字。"
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            return None, "端口应该是 1~65535 的数字。"
        return (".".join(seg), port), ""

    def _ok(self, parent, command, text="✓", color=ACCENT, height=0):
        """方形图标按钮。给了 height（像素）就钉死高度，跟输入框对齐。

        tk.Button 的高度只能按"行"算，跟 ttk 输入框的自然高度差几个像素，
        sticky="ns" 又会被格子拉长。所以塞进一个固定尺寸的 Frame 里用 place 铺满。
        """
        box = tk.Frame(parent, bg=BG)
        b = tk.Button(box, text=text, command=command, font=(SYMBOL_FONT, 12),
                      bg=BTN_BG, fg=color, activebackground=BTN_HOVER,
                      activeforeground=color, relief="flat", bd=0,
                      highlightthickness=0, width=3, cursor="hand2")
        b.bind("<Enter>", lambda e: b.configure(bg=BTN_HOVER))
        b.bind("<Leave>", lambda e: b.configure(bg=BTN_BG))
        # 按钮的父必须是这个盒子：place 是相对父控件算的，
        # 挂到外层 Frame 上的话 relwidth=1 会把整行铺满、盖住输入框
        box.configure(width=b.winfo_reqwidth(),
                      height=height or b.winfo_reqheight())
        box.pack_propagate(False)
        b.place(x=0, y=0, relwidth=1, relheight=1)
        box.btn = b
        return box

    def _scan_btn(self, parent, height=0):
        """⟳ —— 回到扫描模式。跟 ✓ 一样高，跟输入框一样高。"""
        return self._ok(parent, self.start_scan, "⟳", MUTED, height)

    def on_escape(self, _event=None):
        """Esc 只在扫描阶段有意义：停下扫描，长出输入模块。"""
        if self.state == "scan":
            self.run_id += 1              # 让扫描线程看到 run_id 变了，自己退出
            self.show_manual()
        elif self.state == "pair":
            self.show_manual()
        elif self.state == "pick":
            self.start_scan()

    def show_manual(self):
        self.state = "manual"
        self.clear_body()
        self.error("")
        self.say("手动连接",
                 "照着手机『无线调试』首页那行填：四段 IP 和端口。每段能打字、能下拉，"
                 "滚轮压上去加减；打完一段自动跳下一段。")
        self.dot_color(WARN)

        f = tk.Frame(self.body, bg=BG)
        f.pack(fill="x")

        col = self._addr_row(f, self._last_host(), self._last_port(), row=0)

        f.update_idletasks()
        h = self.port_entry.winfo_reqheight()      # 按钮照着输入框的实测高度做
        box = self._ok(f, self.do_manual, height=h)
        self.ok_btn = box.btn
        box.grid(row=0, column=col)
        self._scan_btn(f, h).grid(row=0, column=col + 1, padx=(px(6), 0))

        for w in self.octets + [self.port_entry]:
            w.bind("<Return>", lambda e: self.do_manual())
        self.octets[-1].bind("<Return>", lambda e: self.port_entry.focus_set())

        # 主动入口：没配对过的机器连不上时，不用等它自动转，自己点进来
        pair_link = tk.Label(f, text="没配对过？用配对码配对 →", bg=BG, fg=MUTED,
                             font=(FONT, 8), cursor="hand2")
        pair_link.grid(row=1, column=0, columnspan=col + 2, sticky="w",
                       pady=(px(7), 0))
        pair_link.bind("<Button-1>", lambda e: self.enter_pair(direct=False))
        pair_link.bind("<Enter>", lambda e: pair_link.configure(fg=FG))
        pair_link.bind("<Leave>", lambda e: pair_link.configure(fg=MUTED))

        self._focus_octet()
        self.fit()

    def _focus_octet(self):
        """光标落在第一个还空着的段，否则落在最后一段（改它最快）。"""
        for w in self.octets:
            if not w.get().strip():
                w.focus_set()
                return
        self.octets[-1].focus_set()
        self.octets[-1].selection_range(0, "end")

    def _current_host(self):
        """把四段拼成 IP；有一段不合法就返回空串。"""
        seg = []
        for w in self.octets:
            t = w.get().strip()
            if not t.isdigit() or not 0 <= int(t) <= 255:
                return ""
            seg.append(str(int(t)))
        return ".".join(seg) if len(seg) == IP_SEGS else ""

    def _last_host(self):
        return self.recent[0][0] if self.recent else ""

    def _last_port(self):
        return str(self.recent[0][1]) if self.recent else ""

    def do_manual(self):
        if self.busy or self.state != "manual":
            return
        hp, why = self._read_addr()
        if not hp:
            self.error(why)
            return
        target = "%s:%s" % hp
        self._remember(hp[0], hp[1])
        self.manual_cp = target
        self.notes.add(target)

        self.set_busy(True)
        self.error("")
        self.say("正在连接 %s …" % target, "先探端口，再 adb connect（最多 20 秒）")
        rid = self.run_id
        threading.Thread(target=self._manual_worker, args=(rid, target),
                         daemon=True).start()

    def _manual_worker(self, rid, target):
        host, port = parse_hostport(target)

        if not port_open(host, port):
            self.ui_if(rid, lambda: self.fail_manual(
                "%s 端口没开 —— 端口变了 / 无线调试关了 / IP 换了。回手机看一眼再填。" % target))
            return

        ok, reason = self._try_connect(target, attempts=3)
        if ok:
            self.ui_if(rid, lambda: self._connected(target))
            return
        if reason == "port":
            self.ui_if(rid, lambda: self.fail_manual("%s 端口没开，再确认一下端口。" % target))
        else:
            self.ui_if(rid, lambda: self.enter_pair(direct=False))

    def fail_manual(self, msg):
        self.set_busy(False)
        self.error(msg)
        self.say("手动连接", "改一下地址再点 ✓。", WARN)

    # ============================================================ 配对模块

    def enter_pair(self, direct=False):
        """换成配对模块。direct=True 表示是扫描阶段自动转过来的，否则是手动点的。"""
        # 手动页里已经填好的 IP 可以带过去，省得配对时再抄一遍
        typed_host = self._current_host()
        self.state = "pair"
        self.clear_body()
        self.dot_color(WARN)

        if direct:
            self.say("配对",
                     "扫到的端口是通的，但三次都没握上手。\n"
                     "多半是这台设备还没配对过 —— 配一次就好。")
        else:
            # 手动换行：让「六位码。」和「配对端口…」各占一行，别在词中间断开
            self.say("配对",
                     "手机上点『使用配对码配对设备』，照弹窗填地址和六位码。\n"
                     "配对端口每次都不一样，别填成连接端口。")

        # 手动页点进来的用当前填的地址；扫描自动转过来的沿用刚连的那个目标
        hint_host = typed_host
        if not hint_host and direct and self.manual_cp:
            hint_host = parse_hostport(self.manual_cp)[0]

        f = tk.Frame(self.body, bg=BG)
        f.pack(fill="x")

        col = self._addr_row(f, hint_host, "", row=0, label="配对 IP", pady=px(2))

        tk.Label(f, text="配对码", bg=BG, fg=MUTED,
                 font=(FONT, 9)).grid(row=1, column=0, sticky="w", pady=px(2))
        self.code_entry = self._entry(f, "", 15)
        self.code_entry.grid(row=1, column=1, columnspan=col - 1, sticky="we",
                             padx=(px(6), px(8)), pady=px(2))

        f.update_idletasks()
        h = self.port_entry.winfo_reqheight()
        box = self._ok(f, self.do_pair, height=h)
        self.ok_btn = box.btn
        box.grid(row=0, column=col, pady=px(2))
        self._scan_btn(f, h).grid(row=0, column=col + 1, padx=(px(6), 0),
                                  pady=px(2))

        back = tk.Label(f, text="← 返回手动连接", bg=BG, fg=MUTED,
                        font=(FONT, 8), cursor="hand2")
        back.grid(row=2, column=0, columnspan=col + 2, sticky="w",
                  pady=(px(6), 0))
        back.bind("<Button-1>", lambda e: self.show_manual())
        back.bind("<Enter>", lambda e: back.configure(fg=FG))
        back.bind("<Leave>", lambda e: back.configure(fg=MUTED))

        for w in self.octets:
            w.bind("<Return>", lambda e: self.port_entry.focus_set())
        self.port_entry.bind("<Return>", lambda e: self.code_entry.focus_set())
        self.code_entry.bind("<Return>", lambda e: self.do_pair())
        if hint_host:
            self.port_entry.focus_set()
        else:
            self._focus_octet()
        self.fit()

    def do_pair(self):
        if self.busy or self.state != "pair":
            return
        hp, why = self._read_addr()
        code = self.code_entry.get().strip()

        if not hp:
            self.error(why)
            return
        if not re.fullmatch(r"\d{6}", code):
            self.error("配对码是 6 位数字，在手机的配对弹窗里。")
            return

        addr = "%s:%s" % hp
        # 拿连接端口去配对必卡死：端口开着，但对面不是配对服务
        if addr in self.notes:
            self.error("%s 是【连接端口】，配对要填弹窗里那个（每次都不一样）。" % addr)
            return

        self.set_busy(True)
        self.error("")
        self.say("正在配对 %s …" % addr, "adb pair，最多等 20 秒")
        rid = self.run_id
        threading.Thread(target=self._pair_worker, args=(rid, addr, hp[0], code),
                         daemon=True).start()

    def _pair_worker(self, rid, addr, host, code):
        if not port_open(host, hp_port(addr), timeout=2.0):
            self.ui_if(rid, lambda: self.fail_pair(
                "%s 连不上 —— 手机上的配对弹窗还开着吗？弹窗一关端口就没了。" % addr))
            return

        code_, out, err, timed_out = self.adb.pair(addr, code)
        text = (out or "") + (err or "")
        if "Successfully paired" not in text:
            extra = "（adb pair 等了 20 秒没回应，那个端口上没有配对服务）" if timed_out else ""
            self.ui_if(rid, lambda: self.fail_pair(
                "配对没成功：配对码或端口过期了%s。弹窗重开会同时换掉这两个。" % extra))
            return

        # 配对成功后端口又变了：按 mDNS 现端口 → 刚才输的 → 5555 依次试
        time.sleep(1.2)
        candidates = []
        for c in self.adb.connect_targets(host=host):
            if c not in candidates:
                candidates.append(c)
        for c in (self.manual_cp, "%s:5555" % host):
            if c and c not in candidates:
                candidates.append(c)

        for c in candidates:
            if not self._alive(rid):
                return
            self.ui_if(rid, lambda c=c: self.say("配对成功，正在连接 %s …" % c, ""))
            ok, _ = self._try_connect(c, attempts=2)
            if ok:
                self.ui_if(rid, lambda c=c: self._connected(c))
                return

        self.ui_if(rid, lambda: self.fail_pair(
            "配对成功了，但重连没成功。手机上确认无线调试还开着，然后回手动连接填新端口。"))

    def fail_pair(self, msg):
        self.set_busy(False)
        self.error(msg)
        self.dot_color(WARN)

    def set_busy(self, busy, text=None):
        self.busy = busy
        if self.ok_btn is not None:
            try:
                self.ok_btn.configure(state="disabled" if busy else "normal",
                                      text=text or "✓")
            except tk.TclError:
                pass

    # ============================================================ 手势

    def gesture(self, kind):
        if self.state != "bar" or not self.device:
            return
        threading.Thread(target=self._gesture_worker, args=(kind,),
                         daemon=True).start()

    def _gesture_worker(self, kind):
        with self.gesture_lock:
            w, h = self.size
            if not w or not h:
                return
            x = w // 2
            if kind == "tap":
                code, out, err, _ = self.adb.input_tap(self.device, x, h // 2)
                what = "点按"
            else:
                near, far = int(h * NEAR_RATIO), int(h * FAR_RATIO)
                y1, y2 = (near, far) if kind == "up" else (far, near)
                code, out, err, _ = self.adb.input_swipe(self.device, x, y1, y2)
                what = "上滑" if kind == "up" else "下滑"

            if code == 0:
                self.ui(self.bar.clear_note if self.bar else (lambda: None))
                return

            online = self.adb.is_online(self.device)
            msg = "设备已离线" if not online else "%s失败" % what
            self.ui(lambda: self._bar_note(msg))

    def _bar_note(self, text):
        if self.bar:
            self.bar.note(text)

    def notify_hotkeys(self, failed):
        """热键被别的软件占了就说一声，不然按了没反应会以为坏了。

        条只有 4 个汉字宽，所以只报末位键名（F1 / F2 / F3），不再带前缀。
        """
        if self.bar and failed:
            keys = "、".join(f.split("+")[-1] for f in failed)
            self.bar.flash("%s 被占" % keys)

    # ============================================================ 多设备选择

    def show_picker(self, devices):
        self.state = "pick"
        self.clear_body()
        self.say("检测到 %d 台在线设备" % len(devices), "点一台用，或者按 Esc 重新扫描。")
        self.dot_color(ACCENT)

        box = tk.Frame(self.body, bg=BG)
        box.pack(fill="x")
        for d in devices:
            row = tk.Frame(box, bg=PANEL, cursor="hand2")
            row.pack(fill="x", pady=px(2))
            label = "%s   %s  (%s)" % (d.serial, d.model or "", link_kind(d.serial))
            lbl = tk.Label(row, text=label, bg=PANEL, fg=FG, font=(FONT, 9),
                           anchor="w", padx=px(8), pady=px(5), cursor="hand2")
            lbl.pack(fill="x")
            for w in (row, lbl):
                w.bind("<Button-1>", lambda e, s=d.serial: self._pick(s))
                w.bind("<Enter>", lambda e, l=lbl: l.configure(bg=BTN_HOVER))
                w.bind("<Leave>", lambda e, l=lbl: l.configure(bg=PANEL))
        self.fit()

    def _pick(self, serial):
        if self.state != "pick":
            return
        self.error("")
        self._connected(serial)

    def show_retry(self):
        self.state = "retry"
        self.clear_body()
        b = tk.Button(self.body, text="重试连接", command=lambda: self.start_scan(),
                      bg=BTN_BG, fg=FG, activebackground=BTN_HOVER,
                      relief="flat", bd=0, font=(FONT, 9), padx=px(12), pady=px(4),
                      cursor="hand2")
        b.pack(anchor="w")
        self.fit()

    # ============================================================ 重启 / 退出

    def restart(self):
        self.hotkeys.stop()
        if self.bar:
            self.bar.destroy()
            self.bar = None
        self.device = ""
        self.size = (0, 0)
        self.manual_cp = None
        self.notes.clear()
        try:
            self.root.deiconify()
            self.root.lift()
        except tk.TclError:
            return
        self.start_scan()

    def quit(self):
        self.hotkeys.stop()
        self._closed = True
        self.run_id += 1
        try:
            if getattr(self, "_pump_id", None):
                self.root.after_cancel(self._pump_id)
        except tk.TclError:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run(self):
        self.root.mainloop()


def hp_port(addr):
    hp = parse_hostport(addr)
    return hp[1] if hp else 0


def main():
    try:
        App().run()
    except Exception:                                  # noqa: BLE001
        import traceback
        import tempfile
        path = os.path.join(tempfile.gettempdir(), "adb-watchV-error.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(traceback.format_exc())
        try:
            from tkinter import messagebox
            messagebox.showerror(APP_NAME, "启动失败，日志：\n" + path)
        except Exception:                              # noqa: BLE001
            pass
        raise


if __name__ == "__main__":
    main()
