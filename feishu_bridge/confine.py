"""Run one command that can only change files below the given directories (Linux Landlock + seccomp).

Members' (read-only) runs use it, through feishu_bridge.mcp_files, to work on the attachments of their topic. It
needs neither root nor user namespaces, so it also works where bubblewrap does not (Ubuntu's AppArmor restriction).
The command, and everything it starts, keeps these limits for good:

- it reads and executes the system directories (SYSTEM_READ), reads and writes the given directories, and opens
  nothing else: no home directory, no project, no /proc (other processes' environments);
- it has no network and no sockets of any kind. Landlock does not cover connecting to a unix socket by path, and
  the user's D-Bus socket alone would be enough to start unconfined processes;
- chmod, chown, touch -d and extended attributes do nothing: Landlock does not cover them, so they would reach any
  file of this user. Those programs treat as routine (unzip, cp -p) report success;
- it cannot create links, signal or trace processes outside, change other processes' limits, use the kernel
  keyring or shared memory of other programs, create namespaces, or leave its process group (stopping the run stops it).

Run as a script: `python -I confine.py '{"write": [dir, ...]}' command arg...`. Any step that fails ends the
process before the command starts.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import resource
import signal
import struct
import sys

SYSTEM_READ = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc/alternatives",
    "/etc/fonts",
    "/etc/group",
    "/etc/ld.so.cache",
    "/etc/localtime",
    "/etc/magic",
    "/etc/mime.types",
    "/etc/nsswitch.conf",
    "/etc/passwd",
    "/etc/python3",
    "/etc/python3.12",
    "/var/cache/fontconfig",
    "/dev/random",
    "/dev/urandom",
    "/dev/zero",
)
DEV_NULL = "/dev/null"
MAX_FILE_BYTES = 4 << 30

# Landlock ABI 6 (Linux 6.12) is the first that keeps signals inside the sandbox.
MIN_LANDLOCK_ABI = 6
_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR, _REMOVE_DIR, _REMOVE_FILE = (1 << bit for bit in range(6))
_MAKE_DIR, _MAKE_REG, _MAKE_FIFO = 1 << 7, 1 << 8, 1 << 10
_REFER, _TRUNCATE = 1 << 13, 1 << 14
_ALL_FS = (1 << 16) - 1  # every right up to ABI 5; what no rule grants is denied
_FILE_RIGHTS = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE
_READ = _EXECUTE | _READ_FILE | _READ_DIR
_WRITE = _READ | _WRITE_FILE | _REMOVE_DIR | _REMOVE_FILE | _MAKE_DIR | _MAKE_REG | _MAKE_FIFO | _REFER | _TRUNCATE

# x86-64 system call numbers (arch/x86/entry/syscalls/syscall_64.tbl).
_PRETEND = {
    "chmod": 90, "fchmod": 91, "fchmodat": 268, "fchmodat2": 452,
    "chown": 92, "fchown": 93, "lchown": 94, "fchownat": 260,
    "utime": 132, "utimes": 235, "futimesat": 261, "utimensat": 280,
}  # fmt: skip
_REFUSE = {
    "socket": 41, "socketpair": 53, "io_uring_setup": 425,
    "setxattr": 188, "lsetxattr": 189, "fsetxattr": 190, "setxattrat": 463,
    "removexattr": 197, "lremovexattr": 198, "fremovexattr": 199, "removexattrat": 466, "file_setattr": 469,
    "setsid": 112, "setpgid": 109, "setpriority": 141, "ioprio_set": 251,
    "add_key": 248, "request_key": 249, "keyctl": 250,
    # System V IPC also by the id of an existing object, which needs no *get call.
    "shmget": 29, "shmat": 30, "shmctl": 31, "semget": 64, "semop": 65, "semctl": 66, "semtimedop": 220,
    "msgget": 68, "msgsnd": 69, "msgrcv": 70, "msgctl": 71, "mq_open": 240, "mq_unlink": 241,
    "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311,
    "bpf": 321, "perf_event_open": 298, "userfaultfd": 323, "unshare": 272, "setns": 308, "mount": 165,
}  # fmt: skip
_OWN_PROCESS_ONLY = {  # the first argument is a pid; 0 is the caller
    "prlimit64": 302, "sched_setaffinity": 203, "sched_setparam": 142, "sched_setscheduler": 144, "sched_setattr": 314,
}  # fmt: skip
_CLONE, _CLONE3 = 56, 435
_CLONE_NEW_NAMESPACES = 0x7E020000  # clone3 passes its flags in memory, out of the filter's sight: libc falls back
_AUDIT_ARCH_X86_64 = 0xC000003E
_X32_SYSCALL_BIT = 0x40000000
_KILL, _ERRNO, _ALLOW = 0x80000000, 0x00050000, 0x7FFF0000
_EPERM, _ENOSYS = 1, 38
_PR_SET_PDEATHSIG, _PR_SET_SECCOMP, _PR_SET_NO_NEW_PRIVS = 1, 22, 38

_libc = ctypes.CDLL(None, use_errno=True)


def unavailable() -> str:
    """Why commands cannot be confined on this host; "" when they can."""
    if sys.platform != "linux" or platform.machine() != "x86_64" or sys.maxsize < 2**32:
        return "只支持 x86-64 Linux"
    _libc.syscall.restype = ctypes.c_long
    abi = _libc.syscall(_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint(1))
    if abi < MIN_LANDLOCK_ABI:
        return f"内核的 Landlock 版本是 {max(abi, 0)}，需要 {MIN_LANDLOCK_ABI}（Linux 6.12 起）"
    return ""


def _check(result: int, what: str) -> int:
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, f"{what}: {os.strerror(code)}")
    return result


def _landlock(write: list[str]) -> None:
    """Allow SYSTEM_READ and `write`; deny every other file, TCP, and signals or sockets to the outside."""
    _libc.syscall.restype = ctypes.c_long
    attributes = struct.pack("QQQ", _ALL_FS, 0b11, 0b11)  # file rights, TCP bind+connect, abstract sockets+signals
    size = ctypes.c_size_t(len(attributes))
    ruleset = _check(_libc.syscall(_CREATE_RULESET, attributes, size, ctypes.c_uint(0)), "landlock ruleset")
    rules = [(path, _READ, False) for path in SYSTEM_READ]
    rules += [(DEV_NULL, _READ_FILE | _WRITE_FILE, False)]
    rules += [(path, _WRITE, True) for path in write]
    for path, rights, required in rules:
        try:
            # A directory to write must be the real one, not a link to somewhere else.
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC | (os.O_NOFOLLOW | os.O_DIRECTORY if required else 0))
        except FileNotFoundError:
            if required:
                raise
            continue
        if not os.path.isdir(path):
            rights &= _FILE_RIGHTS
        rule = struct.pack("=Qi", rights, fd)
        _check(_libc.syscall(_ADD_RULE, ruleset, ctypes.c_int(1), rule, ctypes.c_uint(0)), f"landlock rule {path}")
        os.close(fd)
    _check(_libc.syscall(_RESTRICT_SELF, ruleset, ctypes.c_uint(0)), "landlock")
    os.close(ruleset)


def seccomp_program() -> bytes:
    """The BPF filter: _PRETEND succeed without effect, _REFUSE fail, _OWN_PROCESS_ONLY only with pid 0."""
    load, equal, at_least, any_bit, give = 0x20, 0x15, 0x35, 0x45, 0x06

    def op(code: int, value: int, yes: int = 0, no: int = 0) -> bytes:
        return struct.pack("HBBI", code, yes, no, value)

    program = [op(load, 4), op(equal, _AUDIT_ARCH_X86_64, 1, 0), op(give, _KILL)]
    program += [op(load, 0), op(at_least, _X32_SYSCALL_BIT, 0, 1), op(give, _ERRNO | _ENOSYS)]
    for numbers, error in ((_PRETEND, 0), (_REFUSE, _EPERM)):
        for number in numbers.values():
            program += [op(equal, number, 0, 1), op(give, _ERRNO | error)]
    for number in _OWN_PROCESS_ONLY.values():
        program += [op(equal, number, 0, 4), op(load, 16), op(equal, 0, 0, 1), op(give, _ALLOW)]
        program += [op(give, _ERRNO | _EPERM)]
    program += [op(equal, _CLONE3, 0, 1), op(give, _ERRNO | _ENOSYS)]
    program += [op(equal, _CLONE, 0, 3), op(load, 16), op(any_bit, _CLONE_NEW_NAMESPACES, 0, 1)]
    program += [op(give, _ERRNO | _EPERM), op(give, _ALLOW)]
    return b"".join(program)


def _seccomp() -> None:
    program = seccomp_program()
    buffer = ctypes.create_string_buffer(program, len(program))
    header = struct.pack("HxxxxxxP", len(program) // 8, ctypes.addressof(buffer))
    _check(_libc.prctl(_PR_SET_SECCOMP, 2, header, 0, 0), "seccomp")


def confine(write: list[str]) -> None:
    """Put the limits on this process and its future children. They cannot be lifted."""
    reason = unavailable()
    if reason:
        raise OSError(reason)
    os.closerange(3, resource.getrlimit(resource.RLIMIT_NOFILE)[0])  # an open file is not subject to the rules
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))
    _check(_libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0), "pdeathsig")
    _check(_libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs")
    _landlock(write)
    _seccomp()


def main() -> None:
    policy, command = json.loads(sys.argv[1]), sys.argv[2:]
    os.umask(0o022)
    try:
        confine(policy["write"])
    except OSError as exc:
        sys.exit(f"没有执行：无法把命令限制在附件目录内（{exc}）")
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
