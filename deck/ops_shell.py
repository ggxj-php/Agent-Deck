"""FishOps: short-lived systemd units. Never invoke the requested shell on the host."""

import os
import secrets
import selectors
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import ops_snapshot

_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "SYSTEMD_PAGER": "cat"}
_slots = threading.BoundedSemaphore(2)


def _argv(unit, root, timeout):
    # An empty root with distribution binaries only. No bind of /etc, /run,
    # the app tree, homes, journal, service sockets or the host's writable tmp.
    props = [
        f"RootDirectory={root}",
        "DynamicUser=yes",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "PrivateNetwork=yes",
        "PrivateDevices=yes",
        "PrivateIPC=yes",
        "PrivateUsers=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "MountAPIVFS=yes",
        "ProtectKernelTunables=yes",
        "ProtectControlGroups=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "LockPersonality=yes",
        "RestrictNamespaces=yes",
        "RestrictSUIDSGID=yes",
        "RestrictRealtime=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "IPAddressDeny=any",
        "SystemCallArchitectures=native",
        "SystemCallFilter=@system-service",
        "SystemCallFilter=~@privileged @mount @debug @reboot @swap @raw-io @module @obsolete",
        "SystemCallErrorNumber=EPERM",
        "MemoryDenyWriteExecute=yes",
        "UMask=0077",
        "TasksMax=32",
        "MemoryMax=192M",
        "MemorySwapMax=0",
        "CPUQuota=50%",
        "LimitNOFILE=128",
        "LimitFSIZE=8388608",
        "LimitCORE=0",
        "KillMode=control-group",
        "TimeoutStopSec=1s",
        f"RuntimeMaxSec={timeout}s",
        "WorkingDirectory=/work",
        "TemporaryFileSystem=/work:rw,nosuid,nodev,size=24M,mode=1777",
        "TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=8M,mode=1777",
        "BindReadOnlyPaths=/usr/bin /usr/lib /usr/bin:/bin /usr/lib:/lib -/usr/lib64:/lib64",
    ]
    return [
        "/usr/bin/systemd-run",
        "--quiet",
        "--collect",
        "--wait",
        "--pipe",
        "--service-type=exec",
        "--unit=" + unit,
        *["--property=" + x for x in props],
        "--",
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin",
        "HOME=/work",
        "LANG=C.UTF-8",
        "TMPDIR=/tmp",
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-s",
    ]


def _stop(unit):
    subprocess.run(
        ["/usr/bin/systemctl", "stop", unit],
        timeout=5,
        env=_ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _capture(proc, deadline, cancelled):
    buffers = [bytearray(), bytearray()]
    reason = ""
    with selectors.DefaultSelector() as sel:
        for idx, stream in enumerate((proc.stdout, proc.stderr)):
            sel.register(stream, selectors.EVENT_READ, idx)
        while sel.get_map() or proc.poll() is None:
            if cancelled():
                reason = "cancelled"
                break
            if time.monotonic() >= deadline:
                reason = "timeout"
                break
            for key, _ in sel.select(0.1):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    sel.unregister(key.fd)
                    continue
                buf = buffers[key.data]
                left = 8192 - len(buf)
                buf.extend(chunk[:left])
                if len(chunk) > left:
                    return buffers, "output_limit"
    return buffers, reason


def run(command, timeout, cancelled):
    if not (
        os.geteuid() == 0
        and os.path.isdir("/run/systemd/system")
        and os.path.isfile("/sys/fs/cgroup/cgroup.controllers")
    ):
        raise RuntimeError("需要宿主机 systemd 和 cgroup v2")
    if not _slots.acquire(blocking=False):
        raise RuntimeError("busy")
    try:
        unit = "fishops-" + secrets.token_hex(8) + ".service"
        with tempfile.TemporaryDirectory(dir="/run", prefix="fishops-") as private:
            root = Path(private) / "root"
            root.mkdir()
            root.chmod(0o755)
            # Ubuntu 的 /usr/bin/awk 指向 /etc/alternatives；只在空根中补这一条链接。
            for binary in ("/usr/bin/mawk", "/usr/bin/gawk"):
                if Path(binary).is_file():
                    (root / "etc").mkdir()
                    (root / "etc").chmod(0o755)
                    (root / "etc/alternatives").mkdir()
                    (root / "etc/alternatives").chmod(0o755)
                    (root / "etc/alternatives/awk").symlink_to(binary)
                    break
            ops_snapshot.populate(root)
            if cancelled():
                raise RuntimeError("cancelled")
            start = time.monotonic()
            with subprocess.Popen(
                _argv(unit, root, timeout),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_ENV,
                cwd="/",
                close_fds=True,
            ) as proc:
                try:
                    # User text is never a systemd option, argv, env var or unit description.
                    proc.stdin.write(command.encode() + b"\n")
                    proc.stdin.close()
                    buffers, reason = _capture(proc, start + timeout + 1, cancelled)
                finally:
                    if proc.poll() is None:
                        try:
                            _stop(unit)
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                            proc.wait(timeout=2)
            return {
                "exit_code": proc.returncode,
                "elapsed_ms": round(1000 * (time.monotonic() - start)),
                "stop": reason
                or (
                    "time_limit_possible"
                    if proc.returncode and time.monotonic() - start >= timeout
                    else ""
                ),
                "stdout": buffers[0].decode(errors="replace"),
                "stderr": buffers[1].decode(errors="replace"),
            }
    finally:
        _slots.release()
