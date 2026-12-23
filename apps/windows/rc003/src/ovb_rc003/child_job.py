"""Windows lifetime management for private helper processes."""
import ctypes as C
from ctypes import wintypes as W


class ChildJob:
    """Reap the assigned helper and its descendants if the owner exits."""
    def __init__(self):
        self.kernel = C.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = (C.c_void_p, W.LPCWSTR)
        self.kernel.CreateJobObjectW.restype = W.HANDLE
        self.kernel.SetInformationJobObject.argtypes = (W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
        self.kernel.SetInformationJobObject.restype = W.BOOL
        self.kernel.AssignProcessToJobObject.argtypes = (W.HANDLE, W.HANDLE)
        self.kernel.AssignProcessToJobObject.restype = W.BOOL
        self.kernel.CloseHandle.argtypes = (W.HANDLE,)
        self.handle = self.kernel.CreateJobObjectW(None, None)
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION: basic limits begins with two
        # LARGE_INTEGERs, then DWORD LimitFlags. x64 structure size is 144.
        data = C.create_string_buffer(144 if C.sizeof(C.c_void_p) == 8 else 112)
        C.c_uint32.from_buffer(data, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
        if not self.handle or not self.kernel.SetInformationJobObject(self.handle, 9, data, len(data)):
            self.close()
            raise C.WinError(C.get_last_error())

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise C.WinError(C.get_last_error())

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None
