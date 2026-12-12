"""GPU Tasks on GCE, end to end with the oracle: a Linux agent computes on its T4; a Windows
agent's desktop is drawn by its T4 virtual workstation, the one display, which OpenGL
renders on; and a Task that prefers an L4 gets a T4 where no configured zone has an L4 now.
Each RunLock records the machine and the GPUs the guest's driver showed.

Creates billable GPU VMs in ``$ORBIT_TEST_GCE_CONFIG``'s project; the first run of an engine
also builds each GPU image, NVIDIA's driver on the base, in a VM with that GPU.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from orbit.core.config import RunConfig
from orbit.core.lock import RunLock, TaskSource
from orbit.core.verdict import Status
from orbit.run.episode import EpisodeResult, run_episode
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.provenance import ProvenanceInputs, agent_provenance, gateway_provenance
from orbit.run.providers.gce import GceProvider
from orbit.run.tasksets.manifest import load_tasks
from tests.support import VM_BASE, WINDOWS_BASE, gce_config, provider_registry, write_task

pytestmark = [pytest.mark.needs_gce, pytest.mark.needs_gpu, pytest.mark.needs_docker]

#: As the agent: the GPUs the driver shows, a CUDA context with 1 GiB on the first, through
#: the driver alone, and the driver's video decoder, encoder and frame capture, which the
#: linker finds by name.
LINUX_SOLVE = r"""#!/usr/bin/env bash
set -euo pipefail
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader \
    > /home/user/gpu.txt
python3 - <<'EOF' > /home/user/cuda.txt
import ctypes
cuda = ctypes.CDLL("libcuda.so.1")
assert cuda.cuInit(0) == 0, "cuInit failed"
count = ctypes.c_int()
assert cuda.cuDeviceGetCount(ctypes.byref(count)) == 0
device, context, memory = ctypes.c_int(), ctypes.c_void_p(), ctypes.c_uint64()
assert cuda.cuDeviceGet(ctypes.byref(device), 0) == 0
assert cuda.cuCtxCreate_v2(ctypes.byref(context), 0, device) == 0, "no CUDA context"
assert cuda.cuMemAlloc_v2(ctypes.byref(memory), 1 << 30) == 0, "could not allocate 1 GiB"
assert cuda.cuMemFree_v2(memory) == 0
print(count.value)
EOF
python3 -c 'import ctypes, sys; [ctypes.CDLL(name) for name in sys.argv[1:]]; print("loaded")' \
    libnvcuvid.so.1 libnvidia-encode.so.1 libnvidia-fbc.so.1 > /home/user/codecs.txt
"""
LINUX_VERIFY = """\
from pathlib import Path
from orbit_verify import write

gpus = Path("/home/user/gpu.txt").read_text().strip().splitlines()
cuda = Path("/home/user/cuda.txt").read_text().strip()
codecs = Path("/home/user/codecs.txt").read_text().strip()
reward = float(len(gpus) == 1 and cuda == "1" and codecs == "loaded")
write({"reward": reward, "gpus": gpus, "cuda": cuda, "codecs": codecs})
"""
LINUX_TEST = (
    "#!/usr/bin/env bash\nset -euo pipefail\n"
    'exec "$ORBIT_VERIFY_PYTHON" "$ORBIT_STAGE_DIR/verify.py"\n'
)

#: As the agent, in its desktop session: the GPUs the driver shows, the display adapters
#: attached to the desktop with the primary one first, and OpenGL's renderer in a window of
#: the session.
WINDOWS_SOLVE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class Probe {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct DisplayDevice {
        public int cb;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string String;
        public int Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Id;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Key;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct PixelFormat {
        public ushort nSize, nVersion; public uint dwFlags;
        public byte iPixelType, cColorBits, cRedBits, cRedShift, cGreenBits, cGreenShift,
            cBlueBits, cBlueShift, cAlphaBits, cAlphaShift, cAccumBits, cAccumRedBits,
            cAccumGreenBits, cAccumBlueBits, cAccumAlphaBits, cDepthBits, cStencilBits,
            cAuxBuffers, iLayerType, bReserved;
        public uint dwLayerMask, dwVisibleMask, dwDamageMask;
    }
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern bool EnumDisplayDevices(
        string device, uint index, ref DisplayDevice found, uint flags);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr window);
    [DllImport("gdi32.dll")] static extern int ChoosePixelFormat(IntPtr dc, ref PixelFormat format);
    [DllImport("gdi32.dll")]
    static extern bool SetPixelFormat(IntPtr dc, int index, ref PixelFormat format);
    [DllImport("opengl32.dll")] static extern IntPtr wglCreateContext(IntPtr dc);
    [DllImport("opengl32.dll")] static extern bool wglMakeCurrent(IntPtr dc, IntPtr context);
    [DllImport("opengl32.dll")] static extern IntPtr glGetString(uint name);
    public static List<string> Displays() {
        var attached = new List<string>();
        for (uint index = 0; ; index++) {
            var device = new DisplayDevice();
            device.cb = Marshal.SizeOf(device);
            if (!EnumDisplayDevices(null, index, ref device, 0)) break;
            if ((device.Flags & 1) == 0) continue;  // not attached to the desktop
            if ((device.Flags & 4) != 0) attached.Insert(0, device.String);  // primary
            else attached.Add(device.String);
        }
        return attached;
    }
    public static string[] Renderer(IntPtr window) {
        IntPtr dc = GetDC(window);
        var format = new PixelFormat();
        format.nSize = (ushort)Marshal.SizeOf(format);
        format.nVersion = 1;
        format.dwFlags = 0x4 | 0x20 | 0x1;  // window, OpenGL, double buffered
        format.cColorBits = 32;
        format.cDepthBits = 24;
        int chosen = ChoosePixelFormat(dc, ref format);
        if (chosen == 0 || !SetPixelFormat(dc, chosen, ref format))
            throw new Exception("no pixel format");
        IntPtr context = wglCreateContext(dc);
        if (context == IntPtr.Zero || !wglMakeCurrent(dc, context))
            throw new Exception("no OpenGL context");
        return new[] {
            Marshal.PtrToStringAnsi(glGetString(0x1F00)),
            Marshal.PtrToStringAnsi(glGetString(0x1F01)),
            Marshal.PtrToStringAnsi(glGetString(0x1F02)),
        };
    }
}
'@
$form = New-Object System.Windows.Forms.Form
$gl = [Probe]::Renderer($form.Handle)
$smi = & 'C:\Windows\System32\nvidia-smi.exe' --format=csv,noheader `
    --query-gpu=name,driver_version,memory.total
if ($LASTEXITCODE) { throw "nvidia-smi exited $LASTEXITCODE" }
@{
    user = [Environment]::UserName
    gpus = @($smi | Where-Object { $_.Trim() })
    displays = @([Probe]::Displays())
    opengl = @{ vendor = $gl[0]; renderer = $gl[1]; version = $gl[2] }
} | ConvertTo-Json -Depth 3 | Set-Content -Encoding utf8 C:\Users\user\gpu.json
"""
WINDOWS_VERIFY = """\
import json
from pathlib import Path
from orbit_verify import write

seen = json.loads(Path("C:/Users/user/gpu.json").read_text(encoding="utf-8-sig"))
nvidia = len(seen["gpus"]) == 1 and seen["displays"] and "NVIDIA" in seen["displays"][0]
renders = "T4" in seen["opengl"]["renderer"]
write({"reward": float(bool(nvidia and renders and len(seen["displays"]) == 1)), **seen})
"""
WINDOWS_TEST = '& $env:ORBIT_VERIFY_PYTHON "$env:ORBIT_STAGE_DIR\\verify.py"\nexit $LASTEXITCODE\n'


def _linux_task(root: Path, gpu_types: list[str]) -> Path:
    write_task(
        root,
        name=f"agentslastexam/{root.name}",
        config={
            "artifacts": [],
            "environment": {
                "image": VM_BASE,
                "cpus": 4,
                "memory_mb": 16384,
                "gpus": 1,
                "gpu_types": gpu_types,
            },
            "agent": {"timeout_sec": 600},
            "verifier": {"timeout_sec": 300},
        },
        dockerfile=None,
        test=LINUX_TEST,
        solve=LINUX_SOLVE,
    )
    (root / "tests/verify.py").write_text(LINUX_VERIFY)
    return root


def _windows_task(root: Path) -> Path:
    write_task(
        root,
        name="agentslastexam/gce-windows-gpu",
        config={
            "artifacts": [],
            "environment": {
                "os": "windows",
                "image": WINDOWS_BASE,
                "cpus": 4,
                "memory_mb": 16384,
                "gpus": 1,
                "gpu_types": ["T4"],
            },
            "agent": {"timeout_sec": 900},
            "verifier": {"timeout_sec": 300},
        },
        dockerfile=None,
        test=None,
        solve=None,
    )
    for directory in ("tests", "solution"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    (root / "solution/solve.ps1").write_text(WINDOWS_SOLVE)
    (root / "tests/test.ps1").write_text(WINDOWS_TEST)
    (root / "tests/verify.py").write_text(WINDOWS_VERIFY)
    return root


async def _run(root: Path, tmp_path: Path) -> tuple[EpisodeResult, dict[str, Any], RunLock]:
    task = load_tasks(root)[0]
    harness, settings = OracleHarness(), RunConfig.model_validate({})
    result = await run_episode(
        task,
        EpisodeProtocol(harness),
        provider_registry(GceProvider(gce_config())),
        run_dir=tmp_path / "runs",
        provenance=ProvenanceInputs(
            source=TaskSource(kind="local", path=str(root)),
            agent=agent_provenance(harness, ""),
            gateway=gateway_provenance(settings),
            config_hash=settings.config_hash,
        ),
    )
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    verification = json.loads((result.run_dir / "verification.json").read_text())
    lock = result.lock
    assert lock is not None and lock.resources is not None
    print(json.dumps(lock.resources.effective.model_dump(mode="json"), indent=2))
    print(json.dumps(verification, indent=2))
    return result, verification, lock


@pytest.mark.asyncio
async def test_a_linux_agent_computes_on_its_t4(tmp_path: Path) -> None:
    _, verification, lock = await _run(_linux_task(tmp_path / "gce-linux-t4", ["T4"]), tmp_path)
    assert verification["reward"] == 1.0, verification
    effective = lock.resources.effective  # type: ignore[union-attr]
    assert effective.gpu is not None
    (device,) = effective.gpu.observed_devices
    assert device.model == "Tesla T4"
    assert effective.gpu.provider_addresses == ("nvidia-tesla-t4",)
    assert (effective.cpus, effective.memory_mb) == (4, 16384)
    assert effective.node.endswith("/custom-4-16384")


@pytest.mark.asyncio
async def test_a_windows_desktop_is_drawn_by_its_t4_workstation(tmp_path: Path) -> None:
    _, verification, lock = await _run(_windows_task(tmp_path / "gce-windows-gpu"), tmp_path)
    assert verification["reward"] == 1.0, verification
    assert verification["user"].casefold() == "user"
    effective = lock.resources.effective  # type: ignore[union-attr]
    assert effective.gpu is not None
    assert effective.gpu.provider_addresses == ("nvidia-tesla-t4-vws",)
    assert effective.desktop_resolution is not None
    assert str(effective.desktop_resolution) == "1024x768"


@pytest.mark.asyncio
async def test_a_task_that_prefers_an_l4_gets_one_or_else_its_t4(tmp_path: Path) -> None:
    """``gpu_types`` is an order of preference: an L4, on a G2 machine of at least the Task's
    size, where a zone has one, and otherwise a T4."""
    _, verification, lock = await _run(
        _linux_task(tmp_path / "gce-l4-or-t4", ["L4", "T4"]), tmp_path
    )
    assert verification["reward"] == 1.0, verification
    effective = lock.resources.effective  # type: ignore[union-attr]
    assert effective.gpu is not None
    (device,) = effective.gpu.observed_devices
    assert device.model in {"NVIDIA L4", "Tesla T4"}
    expected = "nvidia-l4" if device.model == "NVIDIA L4" else "nvidia-tesla-t4"
    assert effective.gpu.provider_addresses == (expected,)
