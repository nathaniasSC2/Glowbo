"""Just enough Windows HID, with ctypes: list devices, open one, write and read reports.

Glowbo only needs to push packets at a vendor HID interface, so this talks to hid.dll and
setupapi.dll directly instead of bundling hidapi.

    for d in winhid.enumerate(vendor_id=0x043E):
        print(d["product"], hex(d["usage_page"]))
    dev = winhid.open_device(d["path"])
    dev.write(b"...")            # one output report; the report-ID byte is added for you
    reply = dev.read(0.3)        # one input report, or HidTimeout
    dev.close()

Reads and writes are overlapped with a timeout, so a monitor that's asleep or a cable
pulled mid-write raises instead of hanging a thread (and Quit) forever. They block for a
few milliseconds, so call them from a thread, not the event loop.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes

DIGCF_PRESENT, DIGCF_DEVICEINTERFACE = 0x02, 0x10
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
FILE_SHARE_READ, FILE_SHARE_WRITE = 0x01, 0x02
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0
INVALID_HANDLE = ctypes.c_void_p(-1).value
HIDP_STATUS_SUCCESS = 0x00110000


class HidError(OSError):
    """The device is gone, or Windows refused the read or write."""


class HidTimeout(HidError):
    """The device didn't take or send a report in time."""


class _GUID(ctypes.Structure):
    _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]


class _InterfaceData(ctypes.Structure):  # SP_DEVICE_INTERFACE_DATA
    _fields_ = [("cbSize", wintypes.DWORD), ("guid", _GUID), ("flags", wintypes.DWORD), ("reserved", ctypes.c_void_p)]


class _Attributes(ctypes.Structure):  # HIDD_ATTRIBUTES
    _fields_ = [("size", wintypes.ULONG), ("vendor", wintypes.USHORT), ("product", wintypes.USHORT),
                ("version", wintypes.USHORT)]


class _Caps(ctypes.Structure):  # HIDP_CAPS
    _fields_ = [("usage", wintypes.USHORT), ("usage_page", wintypes.USHORT), ("input_len", wintypes.USHORT),
                ("output_len", wintypes.USHORT), ("feature_len", wintypes.USHORT),
                ("reserved", wintypes.USHORT * 17), ("counts", wintypes.USHORT * 10)]


class _Overlapped(ctypes.Structure):  # OVERLAPPED
    _fields_ = [("internal", ctypes.c_void_p), ("internal_high", ctypes.c_void_p), ("offset", wintypes.DWORD),
                ("offset_high", wintypes.DWORD), ("event", ctypes.c_void_p)]


_libs = None


def _load():
    """hid.dll, setupapi.dll and kernel32.dll, with signatures (handles are 64-bit)."""
    global _libs
    if _libs is None:
        if sys.platform != "win32":
            raise HidError("USB lights need Windows")
        hid = ctypes.WinDLL("hid", use_last_error=True)
        setup = ctypes.WinDLL("setupapi", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        vp, dw, bo = ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL
        ov, pdw = ctypes.POINTER(_Overlapped), ctypes.POINTER(wintypes.DWORD)
        for fn, res, args in [
            (hid.HidD_GetHidGuid, None, [ctypes.POINTER(_GUID)]),
            (hid.HidD_GetAttributes, wintypes.BOOLEAN, [vp, ctypes.POINTER(_Attributes)]),
            (hid.HidD_GetPreparsedData, wintypes.BOOLEAN, [vp, ctypes.POINTER(vp)]),
            (hid.HidD_FreePreparsedData, wintypes.BOOLEAN, [vp]),
            (hid.HidP_GetCaps, wintypes.LONG, [vp, ctypes.POINTER(_Caps)]),
            (hid.HidD_GetSerialNumberString, wintypes.BOOLEAN, [vp, vp, wintypes.ULONG]),
            (hid.HidD_GetProductString, wintypes.BOOLEAN, [vp, vp, wintypes.ULONG]),
            (hid.HidD_FlushQueue, wintypes.BOOLEAN, [vp]),
            (setup.SetupDiGetClassDevsW, vp, [ctypes.POINTER(_GUID), wintypes.LPCWSTR, vp, dw]),
            (setup.SetupDiEnumDeviceInterfaces, bo, [vp, vp, ctypes.POINTER(_GUID), dw,
                                                     ctypes.POINTER(_InterfaceData)]),
            (setup.SetupDiGetDeviceInterfaceDetailW, bo, [vp, ctypes.POINTER(_InterfaceData), vp, dw, pdw, vp]),
            (setup.SetupDiDestroyDeviceInfoList, bo, [vp]),
            (k32.CreateFileW, vp, [wintypes.LPCWSTR, dw, dw, vp, dw, dw, vp]),
            (k32.WriteFile, bo, [vp, vp, dw, pdw, ov]),
            (k32.ReadFile, bo, [vp, vp, dw, pdw, ov]),
            (k32.GetOverlappedResult, bo, [vp, ov, pdw, bo]),
            (k32.CancelIoEx, bo, [vp, ov]),
            (k32.CreateEventW, vp, [vp, bo, bo, wintypes.LPCWSTR]),
            (k32.ResetEvent, bo, [vp]),
            (k32.WaitForSingleObject, dw, [vp, dw]),
            (k32.CloseHandle, bo, [vp]),
        ]:
            fn.restype, fn.argtypes = res, args
        _libs = (hid, setup, k32)
    return _libs


def _why() -> str:
    return ctypes.FormatError(ctypes.get_last_error()).strip().rstrip(".")


def _paths() -> list[str]:
    hid, setup, _ = _load()
    guid = _GUID()
    hid.HidD_GetHidGuid(ctypes.byref(guid))
    info = setup.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if info in (None, INVALID_HANDLE):
        raise HidError(f"Windows wouldn't list its USB devices ({_why()})")
    out = []
    try:
        iface = _InterfaceData()
        iface.cbSize = ctypes.sizeof(_InterfaceData)
        i = 0
        while setup.SetupDiEnumDeviceInterfaces(info, None, ctypes.byref(guid), i, ctypes.byref(iface)):
            i += 1
            need = wintypes.DWORD(0)
            setup.SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(iface), None, 0, ctypes.byref(need), None)
            if not need.value:
                continue
            buf = ctypes.create_string_buffer(need.value)
            # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize: 8 on 64-bit Windows, 6 on 32-bit
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if setup.SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(iface), buf, need, None, None):
                out.append(ctypes.wstring_at(ctypes.addressof(buf) + 4))
    finally:
        setup.SetupDiDestroyDeviceInfoList(info)
    return out


def _string(fn, handle) -> str:
    buf = ctypes.create_unicode_buffer(128)
    return buf.value.strip() if fn(handle, buf, ctypes.sizeof(buf)) else ""


def enumerate(vendor_id: int | None = None, product_id: int | None = None) -> list[dict]:  # noqa: A001
    """Every HID interface present (or one vendor's or product's): path, ids, usage, report sizes."""
    hid, _, k32 = _load()
    out = []
    for path in _paths():
        # access 0 is enough to ask what a device is, and works on the ones Windows keeps to itself
        h = k32.CreateFileW(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
        if h in (None, INVALID_HANDLE):
            continue
        try:
            attrs = _Attributes()
            attrs.size = ctypes.sizeof(_Attributes)
            if not hid.HidD_GetAttributes(h, ctypes.byref(attrs)):
                continue
            if vendor_id not in (None, attrs.vendor) or product_id not in (None, attrs.product):
                continue
            d = {"path": path, "vendor_id": attrs.vendor, "product_id": attrs.product, "version": attrs.version,
                 "usage_page": 0, "usage": 0, "input_len": 0, "output_len": 0,
                 "serial": _string(hid.HidD_GetSerialNumberString, h),
                 "product": _string(hid.HidD_GetProductString, h)}
            pp = ctypes.c_void_p()
            if hid.HidD_GetPreparsedData(h, ctypes.byref(pp)):
                caps = _Caps()
                if hid.HidP_GetCaps(pp, ctypes.byref(caps)) == HIDP_STATUS_SUCCESS:
                    d.update(usage_page=caps.usage_page, usage=caps.usage, input_len=caps.input_len,
                             output_len=caps.output_len)
                hid.HidD_FreePreparsedData(pp)
            out.append(d)
        finally:
            k32.CloseHandle(h)
    return out


class Device:
    """An open HID interface. One read or write at a time; any thread may call."""

    def __init__(self, handle: int, output_len: int, input_len: int):
        self._h: int | None = handle
        self.output_len, self.input_len = output_len, input_len  # both include the report-ID byte
        self._event = _load()[2].CreateEventW(None, True, False, None)
        self._lock = threading.Lock()

    def _io(self, fn, buf, size: int, timeout: float, what: str) -> int:
        k32 = _load()[2]
        if self._h is None:
            raise HidError("the USB device is closed")
        ov = _Overlapped()
        ov.event = self._event
        k32.ResetEvent(self._event)
        done = wintypes.DWORD(0)
        if not fn(self._h, buf, size, None, ctypes.byref(ov)):
            if ctypes.get_last_error() != ERROR_IO_PENDING:
                raise HidError(f"USB {what} failed ({_why()})")
            if k32.WaitForSingleObject(self._event, max(1, int(timeout * 1000))) != WAIT_OBJECT_0:
                k32.CancelIoEx(self._h, ctypes.byref(ov))
                k32.GetOverlappedResult(self._h, ctypes.byref(ov), ctypes.byref(done), True)  # let the cancel land
                raise HidTimeout(f"USB {what} timed out")
        if not k32.GetOverlappedResult(self._h, ctypes.byref(ov), ctypes.byref(done), False):
            raise HidError(f"USB {what} failed ({_why()})")
        return done.value

    def write(self, payload: bytes, timeout: float = 0.5) -> None:
        """One output report on report ID 0, zero-padded to the device's report size."""
        size = max(self.output_len, len(payload) + 1)
        buf = (ctypes.c_ubyte * size)()
        buf[1:1 + len(payload)] = payload
        with self._lock:
            self._io(_load()[2].WriteFile, buf, size, timeout, "write")

    def read(self, timeout: float = 0.5) -> bytes:
        """One input report, without its report-ID byte. Raises HidTimeout if none arrives."""
        buf = (ctypes.c_ubyte * self.input_len)()
        with self._lock:
            n = self._io(_load()[2].ReadFile, buf, self.input_len, timeout, "read")
        return bytes(buf[1:n])

    def flush(self) -> None:
        """Drop input reports that are waiting to be read."""
        with self._lock:
            if self._h is not None:
                _load()[0].HidD_FlushQueue(self._h)

    def close(self) -> None:
        with self._lock:
            if self._h is not None:
                k32 = _load()[2]
                k32.CloseHandle(self._h)
                k32.CloseHandle(self._event)
                self._h = None


def open_device(path: str, output_len: int = 65, input_len: int = 65) -> Device:
    h = _load()[2].CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                               OPEN_EXISTING, FILE_FLAG_OVERLAPPED, None)
    if h in (None, INVALID_HANDLE):
        raise HidError(f"can't open the USB device ({_why()})")
    return Device(h, output_len, input_len)
