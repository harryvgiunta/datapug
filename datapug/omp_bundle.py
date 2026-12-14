"""Pinned standalone OMP for both the isolated Hatch build and editable installs.

Keep this module stdlib-only: the build environment has no DataPug dependencies.
"""
from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
import hashlib
from http.client import HTTPException
import os
from pathlib import Path
import platform
import stat
import sysconfig
import tempfile
import threading
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

OMP_VERSION_TUPLE = (19, 4, 4)
OMP_VERSION = ".".join(map(str, OMP_VERSION_TUPLE))
# Release asset sizes and SHA-256 digests from can1357/oh-my-pi. Update together
# with the version; never trust a checksum sent alongside the downloaded bytes.
_ASSETS = {
    "darwin-arm64": (292505904, "6a1e00c7cfc55019e4dd064ce34e13743f3425d16dba672d035441e683571e5b"),
    "darwin-x64": (305919648, "97117f07850757b26690e6dfe726a74a89eae9dfeae787fe085d12764609d1e3"),
    "linux-arm64": (313641976, "b203832b7a232d50148c4e7b070fb897a09156f1bc9a13111525491c90c59ef6"),
    "linux-x64": (316377264, "4dd0a99606debdb0cc3bf374583ef687216cf977837d06c6d3cc998ce550f9f6"),
    "linux-musl-arm64": (305798360, "26acc0738657c8055dbfd2b322b330b056c4efde499f7428c0ab457096f05646"),
    "linux-musl-x64": (310113816, "326e5ec29cf64f601db76e1716c23e6a28548880cf8cd60f4bba3c7e6cf095f9"),
    "windows-arm64": (303520512, "70c3d23909628396dae83c6e0ac1ad864e59c583bd48eae5fc491aa236a44188"),
    "windows-x64": (321485568, "1d45dcd283fb75bff3582f1d7b0bfc3a9ceaa8da67a8ca3c8999342e3a1dfd78"),
}
_BIN_DIR = Path(__file__).with_name("_bin")
_download_lock = threading.Lock()


class OmpBundleError(RuntimeError):
    """Safe installation diagnostic, without proxy credentials or signed URLs."""


def platform_target() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    if system == "linux" and ("musl" in str(sysconfig.get_config_var("MULTIARCH")) or platform.libc_ver()[0] == "musl"):
        system = "linux-musl"
    target = f"{system}-{arch}"
    if target not in _ASSETS:
        raise OmpBundleError(f"No OMP {OMP_VERSION} build for {target}. Configure an OMP binary override in Settings.")
    return target


class _ReleaseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != "https" or url.netloc not in {
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
        }:
            raise OmpBundleError("OMP download redirected outside GitHub release storage.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@lru_cache(maxsize=8)
def _digest(path: Path, identity: tuple[int, ...]) -> str:
    # A new chat needn't rehash a 300 MiB binary already verified in this process.
    with path.open("rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest()


def _verified(path: Path, target: str) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    size, digest = _ASSETS[target]
    if not stat.S_ISREG(info.st_mode) or info.st_size != size or not os.access(path, os.X_OK):
        return False
    return _digest(path, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)) == digest


def bundled_omp_path(target: str | None = None) -> Path:
    resolved_target = target or platform_target()
    return _BIN_DIR / ("omp.exe" if resolved_target.startswith("windows-") else "omp")


def is_bundled_omp(path: Path) -> bool:
    try:
        return path.resolve().is_relative_to(_BIN_DIR.resolve())
    except OSError:
        return False


def _download(target: str, destination: Path, progress: Callable[[int], None] | None) -> None:
    size, expected = _ASSETS[target]
    asset = f"omp-{target}{destination.suffix}"
    url = f"https://github.com/can1357/oh-my-pi/releases/download/v{OMP_VERSION}/{asset}"
    request = Request(url, headers={"User-Agent": "DataPug", "Accept-Encoding": "identity"})
    digest = hashlib.sha256()
    received = 0
    deadline = monotonic() + 600
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Publish only a closed, verified executable. Concurrent processes may win
    # the race, but no reader can observe a partial download.
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".omp-", delete=False) as out:
            staged = Path(out.name)
            with build_opener(_ReleaseRedirects()).open(request, timeout=30) as response:
                while chunk := response.read(1024 * 1024):
                    received += len(chunk)
                    if received > size or monotonic() >= deadline:
                        raise OmpBundleError("OMP download exceeded its size or time limit. Retry Check OMP runtime.")
                    digest.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(received * 100 // size)
            if received != size or digest.hexdigest() != expected:
                raise OmpBundleError("OMP download failed SHA-256 verification. Nothing was installed.")
        staged.chmod(0o755)
        if not _verified(destination, target):
            os.replace(staged, destination)
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass


def fetch_omp(target: str, cache_dir: Path | None = None, *, download: bool = True,
              progress: Callable[[int], None] | None = None) -> Path:
    """Return the verified pinned asset for a wheel build or a checkout."""
    if target not in _ASSETS:
        raise OmpBundleError(f"Unknown OMP release target: {target}")
    if cache_dir is None:
        home = os.environ.get("DATAPUG_DATA_DIR") or Path.home() / ".datapug"
        cache_dir = Path(home).expanduser() / "runtimes" / "omp"
    binary = cache_dir / OMP_VERSION / target / ("omp.exe" if target.startswith("windows-") else "omp")
    try:
        with _download_lock:
            if _verified(binary, target):
                return binary
            if not download or os.environ.get("UV_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}:
                raise OmpBundleError(f"OMP {OMP_VERSION} is not cached or failed verification. Run Check OMP runtime online.")
            _download(target, binary, progress)
            return binary
    except (OSError, HTTPException):
        raise OmpBundleError(
            f"Could not install OMP {OMP_VERSION}. Check GitHub access and cache permissions, then retry Check OMP runtime."
        ) from None


def managed_omp(*, data_dir: Path | None = None, download: bool = True,
                progress: Callable[[int], None] | None = None) -> Path:
    target = platform_target()
    packaged = bundled_omp_path(target)
    if packaged.exists():
        if not _verified(packaged, target):
            raise OmpBundleError("Bundled OMP failed verification. Reinstall DataPug.")
        return packaged
    cache = data_dir / "runtimes" / "omp" if data_dir is not None else None
    return fetch_omp(target, cache, download=download, progress=progress)
