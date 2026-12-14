"""系统主音量 / 静音状态读写（Windows Core Audio API）。"""

from __future__ import annotations

import threading
import time
from typing import NamedTuple, Optional, Tuple

try:
    from pycaw.pycaw import AudioUtilities
except Exception:  # pragma: no cover - 缺少依赖时降级为无操作
    AudioUtilities = None  # type: ignore

try:  # 直接调 Core Audio 底层接口，绕开 pycaw 的属性遍历（见 _device 注释）
    import comtypes
    import pythoncom
    from comtypes import GUID
    from pycaw.api.endpointvolume import IAudioEndpointVolume
    from pycaw.api.mmdeviceapi import IMMDeviceEnumerator, PROPERTYKEY
    from pycaw.constants import CLSID_MMDeviceEnumerator, EDataFlow, ERole
except Exception:  # pragma: no cover - pycaw 版本过旧时退回 AudioUtilities
    comtypes = None  # type: ignore


class VolumeUnavailable(Exception):
    """音频设备不可用或依赖缺失。"""


# 由显示器 / 电视引出音频的设备名关键字（HDMI、DisplayPort 输出）
_DISPLAY_HINTS = (
    "display audio",
    "hdmi",
    "displayport",
    "nvidia high definition audio",
    "amd high definition audio",
)

# PKEY_Device_FriendlyName，默认播放设备的显示名
_PKEY_FRIENDLY_NAME = (
    PROPERTYKEY(GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14) if comtypes else None
)

# 复查默认设备是否被切换的间隔：期间直接复用缓存的音量接口
_REFRESH_SECONDS = 2.0


class _Device(NamedTuple):
    """默认播放设备：只保留界面和播报用到的三样。"""

    FriendlyName: str
    EndpointVolume: object
    id: str


# COM 接口有线程套间归属，缓存必须按线程分开
_local = threading.local()


def _cache() -> dict:
    cache = getattr(_local, "cache", None)
    if cache is None:
        cache = _local.cache = {"enumerator": None, "device": None, "checked_at": 0.0}
    return cache


def _friendly_name(raw) -> str:
    """只读 FriendlyName 这一处属性（整表遍历一次要 200ms 以上）。"""
    store = raw.OpenPropertyStore(0)  # STGM_READ
    value = store.GetValue(_PKEY_FRIENDLY_NAME)
    try:
        return str(value.GetValue())
    finally:
        value.clear()


def _resolve(enumerator) -> _Device:
    raw = enumerator.GetDefaultAudioEndpoint(EDataFlow.eRender.value, ERole.eMultimedia.value)
    if raw is None:
        raise VolumeUnavailable("未找到默认播放设备")
    iface = raw.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
    return _Device(_friendly_name(raw), iface.QueryInterface(IAudioEndpointVolume), raw.GetId())


def _device(force: bool = False) -> _Device:
    """默认播放设备。

    pycaw 的 ``AudioUtilities.GetSpeakers()`` 每次都会 ``CreateDevice``，把设备的
    属性存储整表读一遍（本机实测 248ms）。界面每 500ms 查一次音量，等于 UI 线程
    一半时间卡在 COM 里，拖动窗口就会一顿一顿的。这里复用同一个设备枚举器，
    只读 FriendlyName 一处属性、只激活一次音量接口，并把结果按线程缓存下来，
    单次读取降到 0.2ms 以内；设备被切换最多滞后 ``_REFRESH_SECONDS`` 才反映。
    """
    if comtypes is None:
        return _device_via_pycaw()
    try:
        pythoncom.CoInitialize()
        cache = _cache()
        now = time.monotonic()
        if force or cache["device"] is None or now - cache["checked_at"] >= _REFRESH_SECONDS:
            if cache["enumerator"] is None:
                cache["enumerator"] = comtypes.CoCreateInstance(
                    CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER
                )
            cache["device"] = _resolve(cache["enumerator"])
            cache["checked_at"] = now
        return cache["device"]
    except VolumeUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise VolumeUnavailable(str(exc)) from exc


def _device_via_pycaw() -> _Device:
    """退路：pycaw 版本不支持底层接口时，沿用公开 API（较慢）。"""
    if AudioUtilities is None:
        raise VolumeUnavailable("未安装 pycaw，无法控制系统音量")
    try:
        import pythoncom

        pythoncom.CoInitialize()
        device = AudioUtilities.GetSpeakers()
        if device is None:
            raise VolumeUnavailable("未找到默认播放设备")
        return _Device(device.FriendlyName, device.EndpointVolume, device.id)
    except VolumeUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise VolumeUnavailable(str(exc)) from exc


def _endpoint():
    """默认播放设备的音量接口（写入前先确认设备没被切换）。"""
    return _device(force=True).EndpointVolume


def describe() -> Tuple[Optional[str], Optional[int], Optional[bool]]:
    """一次读取 (默认设备名, 音量 0~100, 是否静音)；失败时全为 None。"""
    try:
        device = _device()
        ep = device.EndpointVolume
        level = int(round(ep.GetMasterVolumeLevelScalar() * 100))
        return device.FriendlyName, max(0, min(100, level)), bool(ep.GetMute())
    except Exception:  # noqa: BLE001
        return None, None, None


def is_display_audio(name: str) -> bool:
    """设备名是否像是显示器/电视引出的音频（这类设备常常没有扬声器）。"""
    low = (name or "").lower()
    return any(hint in low for hint in _DISPLAY_HINTS)


def get_state() -> Tuple[Optional[int], Optional[bool]]:
    """返回 (音量百分比 0~100, 是否静音)；获取失败返回 (None, None)。"""
    _, level, muted = describe()
    return level, muted


def set_volume(percent: int) -> bool:
    """设置主音量百分比。"""
    try:
        ep = _endpoint()
        ep.SetMasterVolumeLevelScalar(max(0.0, min(1.0, percent / 100.0)), None)
        return True
    except Exception:  # noqa: BLE001
        return False


def set_mute(muted: bool) -> bool:
    """设置静音状态。"""
    try:
        ep = _endpoint()
        ep.SetMute(1 if muted else 0, None)
        return True
    except Exception:  # noqa: BLE001
        return False
