"""Own the verifier and all of its child processes for the duration of a check."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w


class Basic(ctypes.Structure):
    _fields_ = [("process_time",ctypes.c_int64),("job_time",ctypes.c_int64),("flags",w.DWORD),
                ("min_set",ctypes.c_size_t),("max_set",ctypes.c_size_t),("processes",w.DWORD),
                ("affinity",ctypes.c_size_t),("priority",w.DWORD),("scheduling",w.DWORD)]


class Extended(ctypes.Structure):
    _fields_ = [("basic",Basic),("io",ctypes.c_uint64*6),("memory",ctypes.c_size_t*4)]


@contextmanager
def child_job(proc):
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = [ctypes.c_void_p,w.LPCWSTR]
    api.CreateJobObjectW.restype = w.HANDLE
    api.SetInformationJobObject.argtypes = [w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.DWORD]
    api.AssignProcessToJobObject.argtypes = [w.HANDLE,w.HANDLE]
    api.CloseHandle.argtypes = [w.HANDLE]
    job = api.CreateJobObjectW(None,None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(job,9,ctypes.byref(limits),ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not api.AssignProcessToJobObject(job,int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield
    finally:
        api.CloseHandle(job)
