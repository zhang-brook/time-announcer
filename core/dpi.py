"""Windows 高 DPI 适配。

Tk 8.6 只在启动时读一次屏幕 DPI，之后既不跟着显示器缩放变化，也不会重建界面；
进程若不声明 DPI 感知，Windows 还会把整个窗口按 96 DPI 画成位图再放大
（标题栏由系统绘制所以清晰，客户区的文字和控件是位图拉伸，看起来发虚）。

这里做三件事：

1. ``enable()`` 在创建窗口之前声明「逐显示器 v2」感知，窗口直接按真实像素渲染，
   拖动窗口换屏时系统也不再拉伸，而是把新 DPI 交给程序；
2. ``px()`` 把设计稿像素换算成真实像素，界面构建时用它写死窗口尺寸、内边距、换行宽度；
3. ``install()`` + ``check()`` 在 DPI 变化时原地重排：改 ``tk scaling``、重建具名字体
   （Tk 按规格缓存了旧 DPI 的字体度量，只有具名字体改 ``-size`` 才会重新测量），
   再把记录下来的设计稿像素按新倍数重算一遍。界面不销毁、也不重建。
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
import tkinter.font as tkfont
from typing import Dict, Iterable, Optional, Tuple

_factor: float = 1.0
_enabled = False

# install() 之后才有效
_hwnd: Optional[int] = None
_dpi = 0
_pending_dpi = 0
_design: Optional[Tuple[int, int]] = None
_min_design: Optional[Tuple[int, int]] = None
# 控件 -> {选项名: 设计稿像素}，只在 install() 时采集一次
_layout: Dict[tk.Misc, Dict[str, Tuple[int, ...]]] = {}
# 按「屏幕像素」计长的控件选项，换 DPI 时要按倍数重算
_PIXEL_OPTIONS = ("padding", "wraplength", "length")


def enable() -> float:
    """声明 DPI 感知并返回缩放倍数（96 DPI 为 1.0）。可重复调用。

    必须在创建 Tk 根窗口之前调用，否则窗口已经按「无感知」渲染过了。
    """
    global _factor, _enabled
    if _enabled or sys.platform != "win32":
        return _factor
    _enabled = True
    if not _declare_aware():
        return _factor
    try:
        # 逐显示器 v2 感知后系统按主屏 DPI 上报；窗口不在主屏时由 install() 纠正
        _factor = max(1.0, int(ctypes.windll.user32.GetDpiForSystem()) / 96.0)
    except Exception:  # noqa: BLE001  老系统上退回 100%
        pass
    return _factor


def _declare_aware() -> bool:
    """逐显示器 v2 优先，系统太老则逐级退回。"""
    user32 = ctypes.windll.user32
    try:
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:  # S_OK
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:  # noqa: BLE001
        return False


def factor() -> float:
    """当前缩放倍数。"""
    return _factor


def px(value: int) -> int:
    """把设计稿像素换算成真实像素。"""
    return int(round(value * _factor))


def install(root: tk.Misc, design: Tuple[int, int], min_size: Optional[Tuple[int, int]] = None) -> None:
    """记录界面里的设计稿尺寸，之后由 check() 负责跟着显示器缩放重排。

    在界面构建完成、控件都已按当前倍数摆放好之后调用一次。
    """
    global _hwnd, _dpi, _design, _min_design
    if sys.platform != "win32" or _design is not None:
        return
    _design = design
    _min_design = min_size or design
    _hwnd = _handle_of(root)
    # 字体先换成具名字体，换屏时才追得上新 DPI
    _adopt_fonts(root)
    _capture(root)
    # 启动时窗口可能就落在缩放不同的副屏上，先按真实 DPI 纠正一次
    current = _window_dpi(_hwnd)
    if current and abs(current / 96.0 - _factor) > 0.001:
        _apply(root, current)
    else:
        _dpi = current


def check(root: tk.Misc) -> bool:
    """发现窗口所在显示器的缩放变了就原地重排，返回是否重排过。"""
    global _pending_dpi
    if not _hwnd or _design is None:
        return False
    current = _window_dpi(_hwnd)
    if not current or current == _dpi:
        _pending_dpi = 0
        return False
    if current != _pending_dpi:
        # 连续两次读到同一比例才动手：窗口正好压在两块缩放不同的屏幕中间时，
        # 重排会改变「窗口主要在哪块屏」，只认一次读数会来回跳
        _pending_dpi = current
        return False
    _pending_dpi = 0
    _apply(root, current)
    return True


# ---------------- 内部实现 ----------------


def _handle_of(widget: tk.Misc) -> int:
    """取顶层窗口（带标题栏那一层）的句柄。"""
    try:
        hwnd = int(widget.winfo_id())
        parent = ctypes.windll.user32.GetParent(hwnd)
        return int(parent) if parent else hwnd
    except Exception:  # noqa: BLE001
        return 0


def _window_dpi(hwnd: int) -> int:
    if not hwnd:
        return 0
    try:
        return int(ctypes.windll.user32.GetDpiForWindow(hwnd)) or 0
    except Exception:  # noqa: BLE001  旧系统没有这个接口
        return 0


def _walk(widget: tk.Misc) -> Iterable[tk.Misc]:
    yield widget
    try:
        children = widget.winfo_children()
    except tk.TclError:
        return
    for child in children:
        yield from _walk(child)


def _numbers(value) -> Tuple[int, ...]:
    """把 padding / padx 这类「1 个或 4 个像素值」统一成整数元组。"""
    if value is None or value == "":
        return ()
    if isinstance(value, (tuple, list)):
        return tuple(int(v) for v in value)
    text = str(value)
    for char in "{}()":
        text = text.replace(char, " ")
    parts = text.replace(",", " ").split()
    try:
        return tuple(int(round(float(part))) for part in parts)
    except ValueError:
        return ()


def _capture(root: tk.Misc) -> None:
    """把已经按 _factor 放大过的像素值还原成设计稿像素记下来。"""
    _layout.clear()
    for widget in _walk(root):
        saved: Dict[str, Tuple[int, ...]] = {}
        for name in _PIXEL_OPTIONS:
            try:
                numbers = _numbers(widget.cget(name))
            except tk.TclError:
                continue
            if numbers and any(numbers):
                saved["widget:" + name] = tuple(_shrink(n) for n in numbers)
        manager = widget.winfo_manager()
        if manager in ("pack", "grid"):
            try:
                info = widget.pack_info() if manager == "pack" else widget.grid_info()
            except tk.TclError:
                info = {}
            for name in ("padx", "pady"):
                numbers = _numbers(info.get(name))
                if numbers and any(numbers):
                    saved[f"{manager}:{name}"] = tuple(_shrink(n) for n in numbers)
        if saved:
            _layout[widget] = saved


def _shrink(value: int) -> int:
    return max(0, int(round(value / _factor)))


def _apply_fonts(root: tk.Misc) -> None:
    """让按旧 DPI 算过的字体度量全部作废。

    具名字体改一次 -size 就会重新实例化，宽度、行高随之换算成新 DPI 的值，
    用它的控件也会跟着重排；写死在控件上的匿名规格则不会（Tk 按规格字符串
    缓存过一份旧度量的字体），所以先把这些规格换成具名字体，再统一重建。
    """
    for name in tkfont.names(root):
        try:
            _rebuild(tkfont.Font(root=root, name=name, exists=True))
        except tk.TclError:
            continue
    # 换屏期间才出现的控件（例如弹窗）还挂着写死的规格，就地换成具名字体
    _adopt_fonts(root)


def _adopt_fonts(root: tk.Misc) -> None:
    """把控件上写死的字体规格换成具名字体，同一份规格只建一个。"""
    named = set(tkfont.names(root))
    created: Dict[str, tkfont.Font] = {}
    for widget in _walk(root):
        try:
            spec = str(widget.cget("font"))
        except tk.TclError:
            continue
        if not spec or spec in named:
            continue
        font = created.get(spec)
        if font is None:
            try:
                source = tkfont.Font(root=root, font=spec)
                font = tkfont.Font(
                    root=root,
                    family=source.actual("family"),
                    size=int(source.cget("size")),
                    weight=source.actual("weight"),
                    slant=source.actual("slant"),
                )
            except (tk.TclError, ValueError):
                continue
            created[spec] = font
        try:
            widget.configure(font=font)
        except tk.TclError:
            continue


def _rebuild(font: tkfont.Font) -> None:
    try:
        size = int(font.cget("size"))
    except (tk.TclError, ValueError):
        return
    font.configure(size=size + 1 if size > 0 else size - 1)
    font.configure(size=size)


def _apply_layout() -> None:
    """按新倍数重算记录下来的内边距与换行宽度。"""
    for widget, saved in list(_layout.items()):
        try:
            if not widget.winfo_exists():
                continue
        except tk.TclError:
            continue
        for key, values in saved.items():
            scaled = tuple(px(value) for value in values)
            argument = scaled if len(scaled) > 1 else scaled[0]
            kind, name = key.split(":", 1)
            try:
                if kind == "widget":
                    widget.configure({name: argument})
                elif widget.winfo_manager() == kind:
                    if kind == "pack":
                        widget.pack_configure(**{name: argument})
                    else:
                        widget.grid_configure(**{name: argument})
            except tk.TclError:
                continue


def _apply(root: tk.Misc, current: int) -> None:
    """按新的显示器 DPI 原地重排一次。"""
    global _dpi, _factor
    _dpi = current
    _factor = max(1.0, current / 96.0)
    try:
        # tk scaling 是「点 -> 像素」的换算比例，字体按它重新测量
        root.tk.call("tk", "scaling", current / 72.0)
    except tk.TclError:
        pass
    _apply_fonts(root)
    _apply_layout()
    # 最大化时由系统决定尺寸，改回去反而会把窗口变小
    if _design is not None and root.state() == "normal":
        width, height = _design
        root.geometry(f"{px(width)}x{px(height)}")
    if _min_design is not None:
        min_width, min_height = _min_design
        root.minsize(px(min_width), px(min_height))
