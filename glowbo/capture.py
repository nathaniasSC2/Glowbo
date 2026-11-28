"""Low-overhead screen capture for sync modes.

DXGI Desktop Duplication hands us the composed desktop as a GPU texture. Instead of
copying a 4K frame (33 MB) to the CPU, we copy it into a mip-mapped texture, let the
GPU build the mip chain, and read back one small level (~240 px wide, ~130 KB).
Cost per frame is well under a millisecond of CPU, so it doesn't touch game FPS.
When the screen hasn't changed, AcquireNextFrame times out and we do nothing at all.

Plain ctypes COM calls (vtable indices from the Windows SDK headers), no extra deps.
Falls back to mss (GDI) if duplication isn't available.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import uuid

import numpy as np

log = logging.getLogger("glowbo.capture")

HRESULT = ctypes.c_long
c_uint = ctypes.c_uint
c_void_p = ctypes.c_void_p

DXGI_ERROR_NOT_FOUND = 0x887A0002
DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
DXGI_ERROR_ACCESS_LOST = 0x887A0026
DXGI_FORMAT_R8G8B8A8_UNORM = 28
DXGI_FORMAT_B8G8R8A8_UNORM = 87
D3D11_USAGE_DEFAULT = 0
D3D11_USAGE_STAGING = 3
D3D11_BIND_SHADER_RESOURCE = 0x8
D3D11_BIND_RENDER_TARGET = 0x20
D3D11_RESOURCE_MISC_GENERATE_MIPS = 0x1
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7


class GUID(ctypes.Structure):
    _fields_ = [("raw", ctypes.c_ubyte * 16)]

    @classmethod
    def of(cls, s: str) -> GUID:
        g = cls()
        ctypes.memmove(ctypes.byref(g), uuid.UUID(s).bytes_le, 16)
        return g


IID_IDXGIFactory1 = GUID.of("770aae78-f26f-4dba-a829-253c83d1b387")
IID_IDXGIOutput1 = GUID.of("00cddea8-939b-4b83-a340-a685226666cc")
IID_ID3D11Texture2D = GUID.of("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [
        ("DeviceName", ctypes.c_wchar * 32),
        ("DesktopCoordinates", wt.RECT),
        ("AttachedToDesktop", wt.BOOL),
        ("Rotation", c_uint),
        ("Monitor", wt.HANDLE),
    ]


class DXGI_OUTDUPL_POINTER_POSITION(ctypes.Structure):
    _fields_ = [("Position", wt.POINT), ("Visible", wt.BOOL)]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [
        ("LastPresentTime", ctypes.c_longlong),
        ("LastMouseUpdateTime", ctypes.c_longlong),
        ("AccumulatedFrames", c_uint),
        ("RectsCoalesced", wt.BOOL),
        ("ProtectedContentMaskedOut", wt.BOOL),
        ("PointerPosition", DXGI_OUTDUPL_POINTER_POSITION),
        ("TotalMetadataBufferSize", c_uint),
        ("PointerShapeBufferSize", c_uint),
    ]


class DXGI_SAMPLE_DESC(ctypes.Structure):
    _fields_ = [("Count", c_uint), ("Quality", c_uint)]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", c_uint),
        ("Height", c_uint),
        ("MipLevels", c_uint),
        ("ArraySize", c_uint),
        ("Format", c_uint),
        ("SampleDesc", DXGI_SAMPLE_DESC),
        ("Usage", c_uint),
        ("BindFlags", c_uint),
        ("CPUAccessFlags", c_uint),
        ("MiscFlags", c_uint),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [("pData", c_void_p), ("RowPitch", c_uint), ("DepthPitch", c_uint)]


def _hr(hr: int) -> int:
    return hr & 0xFFFFFFFF


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(f"{what} failed: HRESULT 0x{_hr(hr):08X}")


class Com:
    """Minimal COM interface pointer wrapper: call methods by vtable index."""

    def __init__(self, ptr: c_void_p):
        self.ptr = ptr

    def fn(self, index: int, restype, *argtypes):
        vtbl = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(c_void_p)))[0]
        f = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])
        return lambda *a: f(self.ptr, *a)

    def query(self, iid: GUID) -> Com:
        out = c_void_p()
        hr = self.fn(0, HRESULT, ctypes.POINTER(GUID), ctypes.POINTER(c_void_p))(ctypes.byref(iid), ctypes.byref(out))
        _check(hr, "QueryInterface")
        return Com(out)

    def release(self) -> None:
        if self.ptr:
            self.fn(2, ctypes.c_ulong)()
            self.ptr = None


def _factory() -> Com:
    out = c_void_p()
    _check(ctypes.windll.dxgi.CreateDXGIFactory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(out)), "CreateDXGIFactory1")
    return Com(out)


def _enum(com: Com, index: int):
    """Yield interfaces from an EnumAdapters1/EnumOutputs-style method until NOT_FOUND."""
    f = com.fn(index, HRESULT, c_uint, ctypes.POINTER(c_void_p))
    i = 0
    while True:
        out = c_void_p()
        hr = f(i, ctypes.byref(out))
        if _hr(hr) == DXGI_ERROR_NOT_FOUND:
            return
        _check(hr, "Enum")
        yield i, Com(out)
        i += 1


def list_monitors() -> list[dict]:
    """All desktop outputs, primary first: {id, name, left, top, width, height, primary}."""
    mons = []
    try:
        factory = _factory()
        for ai, adapter in _enum(factory, 12):  # IDXGIFactory1::EnumAdapters1
            for oi, output in _enum(adapter, 7):  # IDXGIAdapter::EnumOutputs
                desc = DXGI_OUTPUT_DESC()
                output.fn(7, HRESULT, ctypes.POINTER(DXGI_OUTPUT_DESC))(ctypes.byref(desc))  # GetDesc
                r = desc.DesktopCoordinates
                if desc.AttachedToDesktop:
                    mons.append(
                        {
                            "id": desc.DeviceName,
                            "adapter": ai,
                            "output": oi,
                            "left": r.left,
                            "top": r.top,
                            "width": r.right - r.left,
                            "height": r.bottom - r.top,
                            "primary": r.left == 0 and r.top == 0,
                        }
                    )
                output.release()
            adapter.release()
        factory.release()
    except OSError as e:
        log.warning("DXGI monitor enumeration failed: %s", e)
    mons.sort(key=lambda m: (not m["primary"], m["left"], m["top"]))
    for n, m in enumerate(mons, 1):
        m["name"] = f"Display {n}" + (" (main)" if m["primary"] else "")
    return mons


class DxgiCapture:
    """Desktop Duplication of one output, returning small RGB frames."""

    def __init__(self, monitor: dict, max_width: int = 256):
        self.monitor = monitor
        self.max_width = max_width
        self.method = "gpu"
        self._open()

    def _open(self) -> None:
        self._tex = self._srv = self._staging = None
        factory = _factory()
        adapter = output = None
        try:
            for ai, a in _enum(factory, 12):
                if ai == self.monitor["adapter"]:
                    adapter = a
                    break
                a.release()
            if adapter is None:
                raise OSError("adapter gone")
            for oi, o in _enum(adapter, 7):
                if oi == self.monitor["output"]:
                    output = o
                    break
                o.release()
            if output is None:
                raise OSError("output gone")
            device, ctx = c_void_p(), c_void_p()
            level = c_uint()
            create = ctypes.windll.d3d11.D3D11CreateDevice
            create.argtypes = [c_void_p, c_uint, c_void_p, c_uint, c_void_p, c_uint, c_uint,
                               ctypes.POINTER(c_void_p), ctypes.POINTER(c_uint), ctypes.POINTER(c_void_p)]
            create.restype = HRESULT
            _check(create(adapter.ptr, 0, None, D3D11_CREATE_DEVICE_BGRA_SUPPORT, None, 0, D3D11_SDK_VERSION,
                          ctypes.byref(device), ctypes.byref(level), ctypes.byref(ctx)), "D3D11CreateDevice")
            self.device, self.ctx = Com(device), Com(ctx)
            out1 = output.query(IID_IDXGIOutput1)
            dup = c_void_p()
            _check(out1.fn(22, HRESULT, c_void_p, ctypes.POINTER(c_void_p))(self.device.ptr, ctypes.byref(dup)),
                   "DuplicateOutput")
            out1.release()
            self.dup = Com(dup)
        finally:
            for c in (output, adapter, factory):
                if c:
                    c.release()
        # Bind the per-frame methods once.
        self._acquire = self.dup.fn(8, HRESULT, c_uint, ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO), ctypes.POINTER(c_void_p))
        self._release_frame = self.dup.fn(14, HRESULT)
        self._copy_region = self.ctx.fn(46, None, c_void_p, c_uint, c_uint, c_uint, c_uint, c_void_p, c_uint, c_void_p)
        self._gen_mips = self.ctx.fn(54, None, c_void_p)
        self._map = self.ctx.fn(14, HRESULT, c_void_p, c_uint, c_uint, c_uint, ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE))
        self._unmap = self.ctx.fn(15, None, c_void_p, c_uint)

    def _make_targets(self, src: Com) -> None:
        desc = D3D11_TEXTURE2D_DESC()
        src.fn(10, None, ctypes.POINTER(D3D11_TEXTURE2D_DESC))(ctypes.byref(desc))  # ID3D11Texture2D::GetDesc
        if desc.Format not in (DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_R8G8B8A8_UNORM):
            raise OSError(f"unsupported desktop format {desc.Format} (HDR?)")
        self.fmt = desc.Format
        w, h = desc.Width, desc.Height
        level = 0
        while (w >> level) > self.max_width:
            level += 1
        self.level = level
        self.out_w, self.out_h = max(1, w >> level), max(1, h >> level)
        create_tex = self.device.fn(5, HRESULT, ctypes.POINTER(D3D11_TEXTURE2D_DESC), c_void_p, ctypes.POINTER(c_void_p))
        mip = D3D11_TEXTURE2D_DESC(w, h, level + 1, 1, desc.Format, DXGI_SAMPLE_DESC(1, 0), D3D11_USAGE_DEFAULT,
                                   D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET, 0,
                                   D3D11_RESOURCE_MISC_GENERATE_MIPS)
        tex = c_void_p()
        _check(create_tex(ctypes.byref(mip), None, ctypes.byref(tex)), "CreateTexture2D(mip)")
        self._tex = Com(tex)
        srv = c_void_p()
        _check(self.device.fn(7, HRESULT, c_void_p, c_void_p, ctypes.POINTER(c_void_p))(self._tex.ptr, None,
                                                                                         ctypes.byref(srv)),
               "CreateShaderResourceView")
        self._srv = Com(srv)
        stg = D3D11_TEXTURE2D_DESC(self.out_w, self.out_h, 1, 1, desc.Format, DXGI_SAMPLE_DESC(1, 0),
                                   D3D11_USAGE_STAGING, 0, D3D11_CPU_ACCESS_READ, 0)
        staging = c_void_p()
        _check(create_tex(ctypes.byref(stg), None, ctypes.byref(staging)), "CreateTexture2D(staging)")
        self._staging = Com(staging)
        log.info("GPU capture %s: %dx%d -> mip %d (%dx%d)", self.monitor["name"], w, h, level, self.out_w, self.out_h)

    def grab(self, timeout_ms: int = 0) -> np.ndarray | None:
        """Small RGB uint8 frame, or None when nothing changed since the last call."""
        info = DXGI_OUTDUPL_FRAME_INFO()
        res = c_void_p()
        hr = self._acquire(timeout_ms, ctypes.byref(info), ctypes.byref(res))
        if _hr(hr) == DXGI_ERROR_WAIT_TIMEOUT:
            return None
        if _hr(hr) == DXGI_ERROR_ACCESS_LOST:  # mode change, UAC prompt, fullscreen switch...
            log.info("desktop duplication lost, reopening")
            self.close()
            self._open()
            return None
        _check(hr, "AcquireNextFrame")
        resource = Com(res)
        try:
            if info.LastPresentTime == 0:  # only the mouse moved
                return None
            src = resource.query(IID_ID3D11Texture2D)
            try:
                if self._tex is None:
                    self._make_targets(src)
                self._copy_region(self._tex.ptr, 0, 0, 0, 0, src.ptr, 0, None)
            finally:
                src.release()
            self._gen_mips(self._srv.ptr)
            self._copy_region(self._staging.ptr, 0, 0, 0, 0, self._tex.ptr, self.level, None)
        finally:
            resource.release()
            self._release_frame()
        m = D3D11_MAPPED_SUBRESOURCE()
        _check(self._map(self._staging.ptr, 0, D3D11_MAP_READ, 0, ctypes.byref(m)), "Map")
        try:
            buf = (ctypes.c_ubyte * (m.RowPitch * self.out_h)).from_address(m.pData)
            px = np.frombuffer(buf, np.uint8).reshape(self.out_h, m.RowPitch // 4, 4)[:, : self.out_w, :3]
            rgb = px[:, :, ::-1].copy() if self.fmt == DXGI_FORMAT_B8G8R8A8_UNORM else px.copy()
        finally:
            self._unmap(self._staging.ptr, 0)
        return rgb

    def close(self) -> None:
        for name in ("_staging", "_srv", "_tex", "dup", "ctx", "device"):
            c = getattr(self, name, None)
            if c:
                c.release()
            setattr(self, name, None)


class MssCapture:
    """GDI fallback. Copies the full frame every time, so it costs real CPU at 4K."""

    def __init__(self, monitor: dict, max_width: int = 256):
        import mss

        self.method = "gdi"
        self.sct = mss.mss()
        self.region = {k: monitor[k] for k in ("left", "top", "width", "height")}
        self.step = max(1, monitor["width"] // max_width)

    def grab(self, timeout_ms: int = 0) -> np.ndarray | None:
        shot = self.sct.grab(self.region)
        img = np.frombuffer(shot.bgra, np.uint8).reshape(shot.height, shot.width, 4)
        return img[:: self.step, :: self.step, 2::-1].copy()

    def close(self) -> None:
        self.sct.close()


def open_capture(monitor: dict, max_width: int = 256):
    """GPU duplication if possible, GDI otherwise. Must be called on the capture thread."""
    if "adapter" in monitor:
        try:
            return DxgiCapture(monitor, max_width)
        except OSError as e:
            log.warning("GPU capture unavailable (%s), falling back to GDI", e)
    return MssCapture(monitor, max_width)
