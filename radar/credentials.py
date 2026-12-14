"""Protect app-owned secrets with the current Windows user's DPAPI key."""

import ctypes
from ctypes import wintypes
import os


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def protect(data, decrypt=False):
    if os.name != "nt":
        raise ValueError("本机加密保存目前需要 Windows；其他系统请使用 RADAR_LLM_API_KEY 环境变量")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    raw = ctypes.create_string_buffer(data)
    blob = DataBlob(len(data), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte)))
    entropy_raw = ctypes.create_string_buffer(b"CNCFResearchRadar.APIKey.v1")
    entropy = DataBlob(len(entropy_raw.value), ctypes.cast(entropy_raw, ctypes.POINTER(ctypes.c_ubyte)))
    output = DataBlob()
    if decrypt:
        operation = crypt32.CryptUnprotectData
        description_type = ctypes.POINTER(wintypes.LPWSTR)
        description = None
    else:
        operation = crypt32.CryptProtectData
        description_type = wintypes.LPCWSTR
        description = "CNCF Research Radar API key"
    operation.argtypes = [ctypes.POINTER(DataBlob), description_type, ctypes.POINTER(DataBlob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    operation.restype = wintypes.BOOL
    # UI_FORBIDDEN, without LOCAL_MACHINE, binds protection to the current Windows account.
    if not operation(ctypes.byref(blob), description, ctypes.byref(entropy), None, None, 1, ctypes.byref(output)):
        raise ValueError("Windows 无法解密已保存的密钥，请重新输入并保存" if decrypt else "Windows 加密保存失败，原设置未修改")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))
