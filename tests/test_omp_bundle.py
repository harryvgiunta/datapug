"""Tests for pinned OMP bundling, auto-download, version sync, and Hatch wheel hook."""
from __future__ import annotations

import asyncio
import hashlib
import io
from pathlib import Path
import subprocess
from typing import Any
from urllib.request import Request

import pytest

from datapug import omp_bundle
from datapug.ai import omp_rpc
from datapug.ai.client import AIConfig
from datapug.ai.runtime import OmpSessionRuntime, RuntimeEvent
from datapug.ai.tasks import TaskEnvelope


class _FakeResponse:
    def __init__(self, payload: bytes, *, chunk_size: int = 16) -> None:
        self._buf = io.BytesIO(payload)
        self._chunk_size = chunk_size

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(min(n, self._chunk_size) if n > 0 else self._chunk_size)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _patch_asset(monkeypatch: pytest.MonkeyPatch, target: str, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    assets = dict(omp_bundle._ASSETS)
    assets[target] = (len(payload), digest)
    monkeypatch.setattr(omp_bundle, "_ASSETS", assets)
    omp_bundle._digest.cache_clear()
    return digest


def test_managed_omp_prefers_verified_bundled_binary_and_rejects_tampered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = omp_bundle.platform_target()
    payload = b"#!/bin/sh\necho omp/19.4.4\n"
    _patch_asset(monkeypatch, target, payload)
    bin_dir = tmp_path / "_bin"
    bin_dir.mkdir()
    monkeypatch.setattr(omp_bundle, "_BIN_DIR", bin_dir)
    bundled = omp_bundle.bundled_omp_path(target)
    bundled.write_bytes(payload)
    bundled.chmod(0o755)

    resolved = omp_bundle.managed_omp(data_dir=tmp_path / "state", download=False, progress=None)
    assert resolved == bundled and omp_bundle.is_bundled_omp(resolved)

    # Tampered bundled binary must fail closed rather than silently downloading or executing.
    bundled.write_bytes(payload[:-1] + b"X")
    with pytest.raises(omp_bundle.OmpBundleError, match="Bundled OMP failed verification"):
        omp_bundle.managed_omp(data_dir=tmp_path / "state", download=True, progress=None)


def test_fetch_omp_auto_downloads_verifies_sha256_reports_progress_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = omp_bundle.platform_target()
    payload = b"OMP-PINNED-BINARY-CONTENT-" * 20
    _patch_asset(monkeypatch, target, payload)
    monkeypatch.setattr(omp_bundle, "_BIN_DIR", tmp_path / "empty_bin")
    monkeypatch.delenv("UV_OFFLINE", raising=False)

    requested_urls: list[str] = []

    class _FakeOpener:
        def open(self, req: Request, timeout: float = 30) -> _FakeResponse:
            requested_urls.append(req.full_url)
            return _FakeResponse(payload, chunk_size=64)

    monkeypatch.setattr(omp_bundle, "build_opener", lambda *a, **kw: _FakeOpener())

    # Offline / download=False must fail cleanly before first download.
    with pytest.raises(omp_bundle.OmpBundleError, match="not cached"):
        omp_bundle.managed_omp(data_dir=tmp_path / "state", download=False, progress=None)

    percentages: list[int] = []
    first = omp_bundle.managed_omp(data_dir=tmp_path / "state", download=True, progress=percentages.append)
    assert first.is_file() and first.read_bytes() == payload
    assert omp_bundle.OMP_VERSION in first.parts
    assert percentages and percentages[-1] == 100
    assert len(requested_urls) == 1
    assert f"/releases/download/v{omp_bundle.OMP_VERSION}/omp-{target}" in requested_urls[0]
    # No leftover temp files in destination folder.
    assert [p.name for p in first.parent.iterdir()] == [first.name]

    # Second call hits verified cache without downloading again.
    second = omp_bundle.managed_omp(data_dir=tmp_path / "state", download=True, progress=None)
    assert second == first and len(requested_urls) == 1


def test_fetch_omp_rejects_corrupt_download_and_disallowed_redirect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = omp_bundle.platform_target()
    expected = b"GOOD-BYTES-" * 10
    _patch_asset(monkeypatch, target, expected)
    monkeypatch.setattr(omp_bundle, "_BIN_DIR", tmp_path / "empty_bin")
    monkeypatch.delenv("UV_OFFLINE", raising=False)

    class _BadOpener:
        def open(self, req: Request, timeout: float = 30) -> _FakeResponse:
            return _FakeResponse(b"EVIL-BYTES-" * 10)

    monkeypatch.setattr(omp_bundle, "build_opener", lambda *a, **kw: _BadOpener())
    with pytest.raises(omp_bundle.OmpBundleError, match="SHA-256 verification"):
        omp_bundle.managed_omp(data_dir=tmp_path / "state", download=True, progress=None)
    cache_target = tmp_path / "state" / "runtimes" / "omp" / omp_bundle.OMP_VERSION / target
    assert not list(cache_target.glob("*"))

    # Redirect outside GitHub release hosts is refused.
    handler = omp_bundle._ReleaseRedirects()
    with pytest.raises(omp_bundle.OmpBundleError, match="outside GitHub release storage"):
        handler.redirect_request(Request("https://github.com/x"), None, 302, "Found", {}, "https://evil.example.com/omp")


def test_check_omp_runtime_enforces_exact_managed_version_sync_and_ignores_ambient_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = omp_bundle.platform_target()
    payload = b"pinned-omp"
    _patch_asset(monkeypatch, target, payload)
    bin_dir = tmp_path / "_bin"
    bin_dir.mkdir()
    monkeypatch.setattr(omp_bundle, "_BIN_DIR", bin_dir)
    monkeypatch.delenv("DATAPUG_OMP_BIN", raising=False)

    # Even if an unrelated ambient `omp` exists on PATH, managed mode must not pick it up.
    ambient = tmp_path / "ambient_omp"
    ambient.write_bytes(b"ambient")
    monkeypatch.setattr(omp_rpc.shutil, "which", lambda name: str(ambient) if name == "omp" else None)
    missing = omp_rpc.check_omp_runtime("", data_dir=tmp_path / "state", download=False)
    assert not missing.available and missing.managed and missing.path == ""

    # Install verified bundled binary and check exact version sync.
    bundled = omp_bundle.bundled_omp_path(target)
    bundled.write_bytes(payload)
    bundled.chmod(0o755)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=f"omp/{omp_bundle.OMP_VERSION}\n", stderr="")

    monkeypatch.setattr(omp_rpc.subprocess, "run", fake_run)
    ok = omp_rpc.check_omp_runtime("", data_dir=tmp_path / "state", download=False)
    assert ok.available and ok.compatible and ok.managed and ok.source == "bundled"
    assert ok.version == omp_bundle.OMP_VERSION

    # Out-of-sync reported version on managed binary must fail compatibility check (bypassing stat cache via force=True).
    def drifted_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="omp/19.1.0\n", stderr="")

    monkeypatch.setattr(omp_rpc.subprocess, "run", drifted_run)
    drifted = omp_rpc.check_omp_runtime("", data_dir=tmp_path / "state", download=False, force=True)
    assert drifted.available and not drifted.compatible and "out of sync" in drifted.error

    # Explicit override honors >= MIN_OMP_VERSION.
    override_bin = tmp_path / "custom_omp"
    override_bin.write_bytes(b"custom")
    override_ok = omp_rpc.check_omp_runtime(str(override_bin), data_dir=tmp_path / "state", download=False)
    assert override_ok.available and override_ok.compatible and not override_ok.managed and override_ok.source == "override"


def test_omp_runtime_auto_downloads_with_status_progress_in_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen_events: list[RuntimeEvent] = []
    seen_download_flags: list[bool] = []

    def fake_check(
        configured_path: str = "",
        *,
        data_dir: Path | None = None,
        download: bool = False,
        progress: Any = None,
        timeout: float = 15.0,
        force: bool = False,
    ) -> omp_rpc.OmpRuntimeInfo:
        seen_download_flags.append(download)
        if progress:
            progress(25)
            progress(100)
        return omp_rpc.OmpRuntimeInfo(
            available=False,
            managed=True,
            source="managed",
            error="stop-after-download-check",
        )

    monkeypatch.setattr("datapug.ai.runtime.check_omp_runtime", fake_check)
    rt = OmpSessionRuntime(tmp_path / "state")
    envelope = TaskEnvelope(action_id="a1", source_key="pg", dialect="postgres")
    cfg = AIConfig(base_url="http://127.0.0.1:9/v1", api_key="k", model="m")

    async def run() -> None:
        try:
            with pytest.raises(Exception, match="stop-after-download-check"):
                await rt._ensure_worker(
                    chat_id="c1",
                    envelope=envelope,
                    config=cfg,
                    effort="",
                    on_diagnostic=None,
                    on_usage=None,
                    on_event=seen_events.append,
                )
            await asyncio.sleep(0)  # flush call_soon_threadsafe status callbacks
        finally:
            await rt.shutdown()

    asyncio.run(run())
    assert seen_download_flags == [True]
    statuses = [ev.text for ev in seen_events if ev.kind == "status"]
    assert any("Checking OMP" in s for s in statuses)
    assert any("Downloading OMP" in s and "25%" in s for s in statuses)
    assert any("Downloading OMP" in s and "100%" in s for s in statuses)


def test_hatch_build_hook_bundles_pinned_omp_for_wheels_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sys
    import types

    class _BuildHookBase:
        def __init__(self, root: str, config: dict[str, Any], build_config: dict[str, Any], metadata: Any, directory: str, target_name: str) -> None:
            self.root = root
            self.config = config
            self.build_config = build_config
            self.metadata = metadata
            self.directory = directory
            self.target_name = target_name

    # Hatchling is installed in Hatch's isolated build env, not the runtime venv.
    fake_iface = types.ModuleType("hatchling.builders.hooks.plugin.interface")
    setattr(fake_iface, "BuildHookInterface", _BuildHookBase)
    for name in (
        "hatchling",
        "hatchling.builders",
        "hatchling.builders.hooks",
        "hatchling.builders.hooks.plugin",
    ):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "hatchling.builders.hooks.plugin.interface", fake_iface)
    sys.modules.pop("hatch_build", None)
    import hatch_build

    root = Path(__file__).resolve().parents[1]
    fake_bin = tmp_path / "omp.exe"
    fake_bin.write_bytes(b"binary")

    hook = hatch_build.OmpBuildHook(
        str(root),
        config={"platforms": {"windows-x64": "win_amd64", "linux-x64": "manylinux_2_17_x86_64"}},
        build_config={},
        metadata=None,
        directory=str(tmp_path),
        target_name="wheel",
    )

    # Editable builds must not bundle a 300 MiB native binary into the source tree.
    editable_data: dict[str, Any] = {"force_include": {}}
    hook.initialize("editable", editable_data)
    assert editable_data == {"force_include": {}}

    # Wheel builds fetch the pinned target binary and map it to datapug/_bin/<name>.
    monkeypatch.setenv("DATAPUG_OMP_TARGET", "windows-x64")
    monkeypatch.setattr(
        hatch_build.runpy,
        "run_path",
        lambda _p: {"platform_target": lambda: "windows-x64", "fetch_omp": lambda target: fake_bin},
    )
    wheel_data: dict[str, Any] = {"force_include": {}}
    hook.initialize("standard", wheel_data)
    assert wheel_data["pure_python"] is False
    assert wheel_data["tag"] == "py3-none-win_amd64"
    assert wheel_data["force_include"] == {str(fake_bin.resolve()): "datapug/_bin/omp.exe"}
