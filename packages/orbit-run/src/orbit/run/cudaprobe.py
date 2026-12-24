"""Run inside a throwaway GPU Sandbox with the framework's Python and the CUDA driver."""

from __future__ import annotations

import ctypes as c
import sys

_KERNEL = b"""
.version 6.0
.target sm_70
.address_size 64
.visible .entry probe(.param .u64 output) {
    .reg .b64 address;
    .reg .b32 result;
    ld.param.u64 address, [output];
    mov.u32 result, 42;
    st.global.u32 [address], result;
    ret;
}
"""


def probe(count: int) -> None:
    cuda = c.CDLL("libcuda.so.1")

    def call(name: str, *args: object) -> None:
        status = getattr(cuda, name)(*args)
        if status:
            error = c.c_char_p()
            cuda.cuGetErrorName(status, c.byref(error))
            raise RuntimeError(f"{name} returned {status} ({error.value!r})")

    call("cuInit", 0)
    visible = c.c_int()
    call("cuDeviceGetCount", c.byref(visible))
    if visible.value != count:
        raise RuntimeError(f"CUDA sees {visible.value} devices, expected {count}")
    for index in range(count):
        device = c.c_int()
        context = c.c_void_p()
        call("cuDeviceGet", c.byref(device), index)
        call("cuCtxCreate_v2", c.byref(context), 0, device)
        try:
            module = c.c_void_p()
            function = c.c_void_p()
            pointer = c.c_uint64()
            result = c.c_uint32()
            size = c.c_size_t(c.sizeof(result))
            call("cuModuleLoadData", c.byref(module), _KERNEL)
            call("cuModuleGetFunction", c.byref(function), module, b"probe")
            call("cuMemAlloc_v2", c.byref(pointer), size)
            args = (c.c_void_p * 1)(c.addressof(pointer))
            call("cuLaunchKernel", function, 1, 1, 1, 1, 1, 1, 0, None, args, None)
            call("cuMemcpyDtoH_v2", c.byref(result), pointer, size)
            if result.value != 42:
                raise RuntimeError(f"device {index} returned {result.value}, expected 42")
        finally:
            call("cuCtxDestroy_v2", context)


if __name__ == "__main__":
    probe(int(sys.argv[1]))
