"""Linux execution boundary. Never fall back to an unrestricted subprocess."""

import logging
import os
import resource
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


# Per-exec resource limits. Generous enough for normal builds/tests; 0 disables a limit.
RLIMIT_NPROC = _env_int("SANDBOX_RLIMIT_NPROC", 1024)  # processes+threads inside one sandbox
RLIMIT_AS_MB = _env_int("SANDBOX_RLIMIT_AS_MB", 4096)  # address space per process
RLIMIT_FSIZE_MB = _env_int("SANDBOX_RLIMIT_FSIZE_MB", 2048)  # largest single file
RLIMIT_NOFILE = _env_int("SANDBOX_RLIMIT_NOFILE", 4096)  # open file descriptors per process
RLIMIT_CPU_SECONDS = _env_int("SANDBOX_RLIMIT_CPU_SECONDS", 7200)  # CPU time per process
TMPFS_SIZE_MB = _env_int("SANDBOX_TMPFS_MB", 1024)  # /tmp (also HOME) inside the sandbox


@lru_cache(maxsize=4)
def bwrap_features(binary: str) -> frozenset[str]:
    """Optional bwrap options this build supports AND that work on this host (probed once)."""
    features: set[str] = set()
    try:
        probe = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=5, env=launcher_env()
        )
        text = (probe.stdout or "") + (probe.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if "--size" in text:
        features.add("--size")
    if "--disable-userns" in text:
        # Supported by the binary; only use it if it actually works under this container runtime.
        args = [binary, "--unshare-all", "--unshare-user", "--disable-userns"]
        for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        try:
            ok = (
                subprocess.run(
                    [*args, "--", "true"], capture_output=True, timeout=10, env=launcher_env()
                ).returncode
                == 0
            )
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            features.add("--disable-userns")
        else:
            logger.warning("bwrap --disable-userns is not usable on this host; continuing without it")
    return frozenset(features)


def apply_rlimits() -> None:
    """preexec_fn for the bwrap launcher: limits are inherited by everything in the sandbox.

    RLIMIT_NPROC is deliberately not set here: on the launcher it would be checked against every
    process of the service UID outside the sandbox. It is applied inside via ``prlimit`` instead.
    """
    mib = 1024 * 1024
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    for limit, value in (
        (resource.RLIMIT_AS, RLIMIT_AS_MB * mib),
        (resource.RLIMIT_FSIZE, RLIMIT_FSIZE_MB * mib),
        (resource.RLIMIT_NOFILE, RLIMIT_NOFILE),
        (resource.RLIMIT_CPU, RLIMIT_CPU_SECONDS),
    ):
        if value <= 0:
            continue
        _soft, hard = resource.getrlimit(limit)
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(limit, (value, value))


@lru_cache(maxsize=1)
def runtime_config() -> Path:
    # Container runtimes mount hosts/resolv.conf with locked mount flags that
    # cannot be rebound read-only inside an unprivileged user namespace.
    # Copy only these nonsecret runtime files into a private, unmounted directory.
    directory = Path(tempfile.mkdtemp(prefix="sandbox-runtime-"))
    for name in (
        "resolv.conf",
        "hosts",
        "nsswitch.conf",
        "ld.so.cache",
        "passwd",
        "group",
    ):
        source = Path("/etc") / name
        if source.exists():
            shutil.copyfile(source, directory / name)
    return directory


def isolated_command(
    workspace: Path, cwd: Path, command: list[str], env: dict[str, str]
) -> list[str]:
    binary = shutil.which("bwrap", path="/usr/bin:/bin")
    if not binary:
        raise RuntimeError(
            "Sandbox execution requires bubblewrap and unprivileged Linux user namespaces"
        )
    if not command or not command[0] or any("\x00" in arg for arg in command):
        raise ValueError("A valid command is required")
    cwd.relative_to(workspace)
    features = bwrap_features(binary)
    args = [
        binary,
        "--unshare-all",
        "--unshare-user",
    ]
    if "--disable-userns" in features:
        # No nested user namespaces: removes most kernel attack surface reachable from a userns.
        args.append("--disable-userns")
    args += [
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    # Only immutable runtime files and this workspace are visible. In particular,
    # do not bind /, /app, /home, host /proc, /run, or the shared /workspaces root.
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
        if Path(path).exists():
            args += ["--ro-bind", path, path]
    if Path("/etc/ssl/certs").exists():
        args += ["--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs"]
    for path in runtime_config().iterdir():
        args += ["--ro-bind", str(path), "/etc/" + path.name]
    args += ["--dir", "/proc", "--dir", "/dev"]
    # No terminal is exposed by this API. Bind only inert standard devices,
    # avoiding a devpts mount (and any host terminal or block device).
    for name in ("null", "zero", "random", "urandom"):
        args += ["--dev-bind", "/dev/" + name, "/dev/" + name]
    if TMPFS_SIZE_MB and "--size" in features:
        args += ["--size", str(TMPFS_SIZE_MB * 1024 * 1024)]
    args += [
        "--tmpfs",
        "/tmp",
        "--bind",
        str(workspace),
        str(workspace),
        "--chdir",
        str(cwd),
    ]
    for key, value in env.items():
        if not key or "=" in key or "\x00" in key or "\x00" in value:
            raise ValueError("Invalid environment variable")
        args += ["--setenv", key, value]
    prlimit = shutil.which("prlimit", path="/usr/bin:/bin")
    if RLIMIT_NPROC and prlimit:
        # Applied inside the sandbox so the count is this sandbox's processes (fork-bomb cap).
        return [*args, "--", prlimit, f"--nproc={RLIMIT_NPROC}:{RLIMIT_NPROC}", "--", *command]
    return [*args, "--", *command]


def launcher_env() -> dict[str, str]:
    # Caller-controlled LD_PRELOAD/PYTHONPATH/etc. must never affect bwrap itself.
    return {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
