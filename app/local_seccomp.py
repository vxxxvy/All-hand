"""No-network seccomp filter for the opt-in local code path (app/tools.py _run_local, audit H-5).

Same BPF as the private runner's job filter (All-hand-private runner/runner.py): every socket but AF_UNIX is
refused (EPERM), and io_uring, ptrace, process_vm_* and pidfd_getfd are refused, as are kill/tkill/tgkill/pidfd_open
aimed at the agos process (its pid, its group, or -1). An unknown architecture kills the process. Linux only.
"""
from __future__ import annotations

import ctypes
import os
import resource
import signal
import sys
import time

_ARCH = {  # audit arch -> syscall numbers (socket, io_uring_setup, ptrace, process_vm_readv, process_vm_writev,
           #                                kill, tkill, tgkill, pidfd_open, pidfd_getfd)
    0xC000003E: dict(socket=41, io_uring_setup=425, ptrace=101, pvr=310, pvw=311, kill=62, tkill=200, tgkill=234,
                     pidfd_open=434, pidfd_getfd=438),  # x86_64
    0xC00000B7: dict(socket=198, io_uring_setup=425, ptrace=117, pvr=270, pvw=271, kill=129, tkill=130, tgkill=131,
                     pidfd_open=434, pidfd_getfd=438),  # aarch64
}
_RET_ALLOW, _RET_KILL, _EPERM = 0x7FFF0000, 0x80000000, 0x00050000 | 1
AF_UNIX = 1


def seccomp_program(protect_pid: int) -> list[tuple[int, int, int, int]]:
    """BPF for a job: deny every socket but AF_UNIX, io_uring, ptrace, process_vm_*, pidfd_getfd, and kill/tkill/
    tgkill/pidfd_open aimed at protect_pid (the runner), its group or -1. Unknown architecture: the process is killed."""
    LD, JEQ, JGE, RET = 0x20, 0x15, 0x35, 0x06
    prog: list = []
    labels: dict = {}
    fix: list = []

    def op(code, k=0, jt=None, jf=None):
        prog.append([code, jt, jf, k])

    def jeq(k, target_true):
        fix.append((len(prog), target_true, None))
        op(JEQ, k, 0, 0)

    def label(name):
        labels[name] = len(prog)

    op(LD, 4)  # arch
    for i, arch in enumerate(_ARCH):
        jeq(arch, f"arch{i}")
    op(RET, _RET_KILL)
    neg = lambda x: (-x) & 0xFFFFFFFF  # noqa: E731
    for i, nr in enumerate(_ARCH.values()):
        label(f"arch{i}")
        op(LD, 0)  # syscall number
        if i == 0:  # x86_64: the x32 ABI (bit 30) is refused outright
            fix.append((len(prog), "kill", None))
            op(JGE, 0x40000000, 0, 0)
        jeq(nr["socket"], f"sock{i}")
        for name in ("io_uring_setup", "ptrace", "pvr", "pvw", "pidfd_getfd"):
            jeq(nr[name], "eperm")
        for name in ("kill", "tkill", "tgkill", "pidfd_open"):
            jeq(nr[name], "pidarg")
        op(RET, _RET_ALLOW)
        label(f"sock{i}")
        op(LD, 16)  # args[0] low word: the address family
        jeq(AF_UNIX, "allow")
        op(RET, _EPERM)
    label("pidarg")
    op(LD, 16)  # args[0] low word: the target pid
    for pid in (protect_pid, neg(protect_pid), 0xFFFFFFFF):
        jeq(pid, "eperm")
    label("allow")
    op(RET, _RET_ALLOW)
    label("eperm")
    op(RET, _EPERM)
    label("kill")
    op(RET, _RET_KILL)
    for at, target, _ in fix:
        off = labels[target] - at - 1
        if not 0 <= off <= 255:
            raise RuntimeError("seccomp jump out of range")
        prog[at][1] = off
    return [(c, jt or 0, jf or 0, k) for c, jt, jf, k in prog]


class _SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(_SockFilter))]


def install_seccomp(protect_pid: int) -> None:
    """In the child, before exec. Raises (so the job does not start) if the kernel refuses the filter."""
    ins = seccomp_program(protect_pid)
    arr = (_SockFilter * len(ins))(*[_SockFilter(*x) for x in ins])
    fprog = _SockFprog(len(ins), arr)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")
    if libc.prctl(22, 2, ctypes.byref(fprog), 0, 0) != 0:  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
        raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP")


# ---------------------------------------------------------------- the reaper (run as a script, see app/tools.py)
def _children() -> list[int]:
    out: list[int] = []
    try:
        for tid in os.listdir("/proc/self/task"):
            with open(f"/proc/self/task/{tid}/children") as f:
                out += [int(x) for x in f.read().split()]
    except OSError:
        pass
    return out


JOB_EXTRA_PROCS = 32  # how many more processes the job may start (fork-bomb bound)


def _uid_procs() -> int:  # the kernel's RLIMIT_NPROC count: every task (thread) of the real uid
    uid, n = os.getuid(), 0
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                if os.stat(f"/proc/{d}").st_uid == uid:
                    n += len(os.listdir(f"/proc/{d}/task"))
            except OSError:
                pass
    return n


def reap_main(argv: list[str]) -> int:
    """python -I -B local_seccomp.py <agos pid> <timeout s> <script>: a child subreaper that runs the job, so a
    process the job detaches (setsid, double fork) is re-parented here instead of escaping, and is killed with
    everything else when the job ends or times out. The no-network filter protecting agos applies to the reaper and
    all below it; the job gets a second one protecting the reaper. Exit: the job's code, 124 on timeout."""
    protect, timeout_s, script = int(argv[0]), float(argv[1]), argv[2]
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        print("reaper: PR_SET_CHILD_SUBREAPER refused", file=sys.stderr)
        return 125
    libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE 0: the job cannot ptrace or read the reaper
    install_seccomp(protect)
    pid = os.fork()
    if pid == 0:
        try:
            n = _uid_procs() + JOB_EXTRA_PROCS  # RLIMIT_NPROC is per uid: a fixed 64 fails on a busy host
            resource.setrlimit(resource.RLIMIT_NPROC, (n, n))
            install_seccomp(os.getppid())
            os.execv(sys.executable, [sys.executable, "-I", "-B", script])
        finally:
            os._exit(127)
    deadline = time.monotonic() + timeout_s
    code = None
    while code is None:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            code = os.waitstatus_to_exitcode(status)
            break
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            code = 124
            print("reaper: timeout", file=sys.stderr)
            break
        time.sleep(0.02)
    for _ in range(200):  # whatever the job left behind: killed and reaped
        kids = _children()
        if not kids:
            break
        for k in kids:
            try:
                os.kill(k, signal.SIGKILL)
            except OSError:
                pass
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        time.sleep(0.01)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(reap_main(sys.argv[1:]))
