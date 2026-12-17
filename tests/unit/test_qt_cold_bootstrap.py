"""Real Qt/Windows cold-start tests, exclusively on a never-switched desktop.

The child verifies its actual desktop before importing Qt or creating any UI.
No Resolve discovery, project API, mouse/keyboard input or active desktop switch.
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import site
import sys
import time
import types
import uuid
from pathlib import Path
from typing import Any

import pytest

from providers.resolve import windows_bootstrap as module

FIXTURES = Path(__file__).parents[1] / "fixtures"
ASSETS = Path(module.__file__).parent / "native"


def test_bundled_native_assets_match_source_and_both_host_pins() -> None:
    proof = json.loads((ASSETS / "build-proof.json").read_text(encoding="utf-8-sig"))
    for name, field in (
        ("ResolveQtBootstrap.dll", "dll_sha256"),
        ("ResolveQtWorker.dll", "worker_sha256"),
    ):
        digest = hashlib.sha256((ASSETS / name).read_bytes()).hexdigest()
        assert digest == proof[field] == module._QT_NATIVE_PINS[name]
        script = Path(module.__file__).with_name("ResolveBootstrapUI.ps1")
        assert digest in script.read_text(encoding="utf-8-sig")
    assert proof["source_sha256"] == module._QT_SOURCE_SHA
    assert module.hidden_bootstrap_revision() is not None


@pytest.fixture(scope="module")
def win32() -> tuple[Any, types.ModuleType]:
    if sys.platform != "win32":
        pytest.skip("Windows-specific owned native fixture")
    if importlib.util.find_spec("PyQt5") is None:
        pytest.fail("Install the Windows dev extra: PyQt5/Qt 5.15.2 is required")
    loader = importlib.machinery.SourceFileLoader(
        "private_windows_process", str(FIXTURES / "private_windows_process.fixture")
    )
    helper = types.ModuleType(loader.name)
    loader.exec_module(helper)
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    user.CreateDesktopW.restype = wintypes.HANDLE
    user.CloseDesktop.argtypes = [wintypes.HANDLE]
    return user, helper


def run_owned_qt(
    win32: tuple[Any, types.ModuleType], tmp_path: Path, mode: str,
) -> dict[str, Any]:
    """Use actual CreateProcessW desktop binding, never STARTUPINFO attributes."""
    user, helper = win32
    name = "ResolveBootstrapTest-" + uuid.uuid4().hex
    desktop = user.CreateDesktopW(name, None, None, 0, 0x10000000, None)
    assert desktop, "Cannot create the private test desktop"
    script = tmp_path / "qt_fixture.py"
    driver = tmp_path / "driver.ps1"
    shutil.copyfile(FIXTURES / "qt_cold_bootstrap.fixture", script)
    shutil.copyfile(FIXTURES / "qt_cold_driver.fixture", driver)
    state = tmp_path / "state.json"
    marker = tmp_path / "called.json"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(site.getsitepackages())
    if mode == "scaled":
        environment["QT_SCALE_FACTOR"] = "1.5"
    processes: list[Any] = []
    try:
        child = helper.PrivateProcess(
            [str(getattr(sys, "_base_executable", sys.executable)),
             "-S", script, state, marker, mode],
            name, tmp_path / "fixture.log", environment,
        )
        processes.append(child)
        # This covers interpreter/Qt startup, not the native shim's RPC budget.
        # A busy Windows host can take longer than 10s to load Qt on a private
        # desktop. The driver still tests its own short acknowledgement timeout.
        deadline = time.monotonic() + 30
        while (
            not state.exists() and child.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(.02)
        assert state.exists(), child.log.read_text(errors="replace")
        original = json.loads(state.read_text())
        assert original["desktop"] == name
        assert original["pid"] == child.info.pid
        assert original["initial_workspace_actions"] == 0
        if mode == "generic_title":
            assert original["qt_title"] == "Resolve"
        powershell = shutil.which("powershell.exe")
        assert powershell is not None
        host = helper.PrivateProcess(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", driver,
             state, ASSETS, ASSETS.parent / "ResolveQtBootstrap.cs"],
            name, tmp_path / "driver.log",
        )
        processes.append(host)
        assert host.wait(15) == 0, host.log.read_text(errors="replace")
        result: dict[str, Any] = json.loads(host.log.read_text(encoding="utf-8-sig"))
        deadline = time.monotonic() + 5
        while (
            result["dispatched"] and not marker.exists()
            and time.monotonic() < deadline
        ):
            time.sleep(.02)
        result["marker"] = json.loads(marker.read_text()) if marker.exists() else None
        result["dpi"] = original["dpi"]
        result["ratio"] = original["ratio"]
        return result
    finally:
        for process in reversed(processes):
            process.close()
        assert user.CloseDesktop(desktop)


@pytest.mark.parametrize("mode", [
    "success", "generic_title", "scaled", "msaa_unavailable", "resident",
])
def test_real_lazy_qt_bootstrap_and_replay_without_showing_menus(
    win32: tuple[Any, types.ModuleType], tmp_path: Path, mode: str,
) -> None:
    result = run_owned_qt(win32, tmp_path, mode)
    assert result["ok"] and result["dispatched"]
    assert not result["started_before_invoke"]
    assert result["blocked"] >= 1
    assert "QT_BOOTSTRAP_ALREADY_USED" in result["replay"]
    assert result["marker"]["calls"] == 1
    assert result["marker"]["visible_menus"] == 0
    probe = result["marker"]["focus_probe"]
    assert probe["before"] == probe["after"]
    if mode == "scaled":
        assert result["ratio"] > 1
    if mode == "resident":
        assert result["invoke_ms"] < 1000
        assert not result["resident_completed"]
        focus = result["marker"]["script_focus"]
        assert focus["after"] == focus["expected"] != focus["before"]


@pytest.mark.parametrize("mode,code", [
    ("missing", "BACKGROUND_SCRIPT_ACTION_UNAVAILABLE"),
    ("duplicate", "MENU_ITEM_AMBIGUOUS"),
    ("disabled", "BACKGROUND_SCRIPT_ACTION_UNAVAILABLE"),
])
def test_invalid_native_leaf_never_runs_a_script(
    win32: tuple[Any, types.ModuleType], tmp_path: Path, mode: str, code: str,
) -> None:
    result = run_owned_qt(win32, tmp_path, mode)
    assert not result["ok"] and not result["dispatched"]
    assert code in result["error"]
    assert result["marker"] is None


def test_lost_queue_acknowledgement_never_repeats_native_dispatch(
    win32: tuple[Any, types.ModuleType], tmp_path: Path,
) -> None:
    result = run_owned_qt(win32, tmp_path, "queue_timeout")
    assert not result["ok"] and result["dispatched"]
    assert "QT_BOOTSTRAP_DISPATCH_TIMEOUT" in result["error"]
    assert "QT_BOOTSTRAP_ALREADY_USED" in result["replay"]
    assert result["marker"]["calls"] == 1
