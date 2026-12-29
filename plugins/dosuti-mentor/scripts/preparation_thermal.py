"""Bound the experimental pipeline and leave completed checkpoints on thermal pause."""
from contextvars import ContextVar
from functools import lru_cache
import ctypes
import platform

ACTIVE = ContextVar('lecture_thermal_guard', default=False)


class ThermalPause(RuntimeError):
    pass


@lru_cache(maxsize=1)
def _probe():
    ctypes.CDLL('/System/Library/Frameworks/Foundation.framework/Foundation')
    objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
    objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p
    address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(address)
    read = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(address)
    obj = send(objc.objc_getClass(b'NSProcessInfo'), objc.sel_registerName(b'processInfo'))
    selector = objc.sel_registerName(b'thermalState')
    return lambda: read(obj, selector)


def state():
    if platform.system() != 'Darwin':
        raise ValueError('Experimental lecture preparation requires macOS')
    return _probe()()


def check():
    level = state()
    if level not in (0, 1):
        raise ThermalPause(f'Thermal pause (macOS thermal state {level}); checkpoints preserved')
    return level


def ffmpeg_threads():
    return 1 if check() else 2
