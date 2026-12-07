from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dsh_shell.api import ShellApi, _linux_screen_work_area, _make_qt_action_bridge

CHROME_JS = Path(__file__).resolve().parents[1] / "ui" / "chrome.js"


class _FakeWindowHandle:
    def __init__(self) -> None:
        self.resize_edges: list[Any] = []
        self.resize_threads: list[str] = []
        self.move_threads: list[str] = []

    def startSystemResize(self, edges: Any) -> bool:  # noqa: N802
        self.resize_edges.append(edges)
        self.resize_threads.append(threading.current_thread().name)
        return True

    def startSystemMove(self) -> bool:  # noqa: N802
        self.move_threads.append(threading.current_thread().name)
        return True


class _FakeView:
    def __init__(self, handle: _FakeWindowHandle | None) -> None:
        self._handle = handle

    def windowHandle(self) -> _FakeWindowHandle | None:  # noqa: N802
        return self._handle


def _api_with_view(view: _FakeView | None) -> ShellApi:
    api = ShellApi(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    api._main = SimpleNamespace(uid="main")
    api._qt_browser_view = lambda: view  # type: ignore[method-assign]
    return api


@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("n", 1),
        ("s", 8),
        ("w", 2),
        ("e", 4),
        ("nw", 2 | 1),
        ("ne", 4 | 1),
        ("sw", 2 | 8),
        ("se", 4 | 8),
    ],
)
def test_begin_system_resize_maps_all_edges_to_qt(direction: str, expected: int) -> None:
    handle = _FakeWindowHandle()
    api = _api_with_view(_FakeView(handle))

    assert api.begin_system_resize(direction) is True

    assert len(handle.resize_edges) == 1
    # Qt's flag values are stable: Top=1, Left=2, Right=4, Bottom=8.
    assert handle.resize_edges[0].value == expected


def test_begin_system_resize_rejects_empty_direction() -> None:
    handle = _FakeWindowHandle()
    api = _api_with_view(_FakeView(handle))

    assert api.begin_system_resize("") is False
    assert handle.resize_edges == []


def test_begin_system_move_uses_native_qt_move() -> None:
    handle = _FakeWindowHandle()
    api = _api_with_view(_FakeView(handle))

    assert api.begin_system_move() is True

    assert len(handle.move_threads) == 1


def test_native_window_controls_are_unavailable_without_qt_window() -> None:
    api = _api_with_view(None)

    assert api.begin_system_resize("se") is False
    assert api.begin_system_move() is False


def test_native_window_actions_are_marshalled_to_the_gui_thread() -> None:
    qtcore = pytest.importorskip("PySide6.QtCore")
    app = qtcore.QCoreApplication.instance() or qtcore.QCoreApplication([])
    handle = _FakeWindowHandle()
    api = _api_with_view(_FakeView(handle))
    api._qt_actions = _make_qt_action_bridge(api)
    results: list[bool] = []

    def call_from_worker() -> None:
        results.append(api.begin_system_resize("se"))
        results.append(api.begin_system_move())

    worker = threading.Thread(target=call_from_worker, name="pywebview-js-api")
    worker.start()
    qtcore.QTimer.singleShot(2000, app.quit)
    app.exec()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [True, True]
    assert handle.resize_threads == [threading.main_thread().name]
    assert handle.move_threads == [threading.main_thread().name]


def test_chrome_uses_native_move_and_resize_with_pointer_capture_fallback() -> None:
    script = CHROME_JS.read_text(encoding="utf-8")

    assert 'safeCall("begin_system_resize", [direction])' in script
    assert 'safeCall("begin_system_move")' in script
    assert "setPointerCapture" in script
    assert "releasePointerCapture" in script
    assert "moveEvent.buttons & 1" in script
    assert "DRAG_THRESHOLD" in script


def test_resize_handles_stay_above_title_bar() -> None:
    script = CHROME_JS.read_text(encoding="utf-8")

    # Chromium clamps larger CSS z-index values to 2147483647.  If the title
    # bar shares that value and is appended later, it swallows clicks on the
    # top resize corners.
    assert "z-index: 2147483647; background: transparent" in script
    assert "z-index: 2147483646;" in script
    assert "2147483648" not in script


def test_window_actions_define_animations_for_all_transition_states() -> None:
    script = CHROME_JS.read_text(encoding="utf-8")

    for animation in (
        "dsh-window-anim-maximize",
        "dsh-window-anim-restore",
        "dsh-window-anim-minimize",
        "dsh-window-anim-close",
    ):
        assert animation in script
    for keyframe in (
        "dsh-window-maximize-in",
        "dsh-window-restore-in",
        "dsh-window-minimize-out",
        "dsh-window-close-out",
    ):
        assert keyframe in script
    assert "prefers-reduced-motion: reduce" in script
    assert "animationend" in script
    assert 'window.addEventListener("resize", refreshWindowStateSoon)' in script
    assert 'window.addEventListener("focus", refreshWindowState)' in script


def test_window_action_buttons_use_animated_transition_path() -> None:
    script = CHROME_JS.read_text(encoding="utf-8")

    assert 'invokeWindowAction(action, action)' in script
    assert 'invokeWindowAction("toggle_maximize", maximizedState ? "restore" : "maximize")' in script
    assert 'safeCall("main_action", ["toggle_maximize"])' not in script


class _FakeMaximizableView:
    def __init__(self) -> None:
        self.maximized = False

    def isMaximized(self) -> bool:  # noqa: N802 - Qt spelling
        return self.maximized


class _FakeMaximizeGui:
    """Qt gui module stand-in that applies window state like pywebview does."""

    def __init__(self, view: _FakeMaximizableView, *, honors_state: bool = True) -> None:
        self._view = view
        self.honors_state = honors_state
        self.calls: list[tuple[str, str]] = []

    def maximize(self, uid: str) -> None:
        self.calls.append(("maximize", uid))
        if self.honors_state:
            self._view.maximized = True

    def restore(self, uid: str) -> None:
        self.calls.append(("restore", uid))
        if self.honors_state:
            self._view.maximized = False


def _api_with_maximizable_window(*, honors_state: bool = True) -> tuple[ShellApi, _FakeMaximizeGui]:
    view = _FakeMaximizableView()
    gui = _FakeMaximizeGui(view, honors_state=honors_state)
    api = ShellApi(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    api._main = SimpleNamespace(uid="main", gui=gui)
    api._qt_browser_view = lambda: view  # type: ignore[method-assign]
    return api, gui


def test_qt_apply_maximized_reports_the_window_manager_state() -> None:
    api, gui = _api_with_maximizable_window()

    assert api._qt_apply_maximized(True) is True
    assert gui.calls == [("maximize", "main")]
    assert api._qt_apply_maximized(False) is True
    assert gui.calls == [("maximize", "main"), ("restore", "main")]


def test_qt_apply_maximized_reports_when_the_window_manager_ignores_it() -> None:
    api, _ = _api_with_maximizable_window(honors_state=False)

    assert api._qt_apply_maximized(True) is False


def test_linux_maximize_delegates_to_the_window_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = ShellApi(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    api._main = SimpleNamespace(uid="main")
    calls: list[Any] = []
    monkeypatch.setattr(api, "_qt_set_maximized", lambda maximized: calls.append(("wm", maximized)) or True)
    monkeypatch.setattr(api, "_linux_apply_bounds", lambda bounds: calls.append(("bounds", bounds)))

    api._linux_set_maximized(True)
    assert api._main_maximized is True
    api._linux_set_maximized(False)
    assert api._main_maximized is False
    assert calls == [("wm", True), ("wm", False)]


def test_linux_maximize_falls_back_to_the_screen_work_area(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = ShellApi(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    api._main = SimpleNamespace(uid="main")
    calls: list[Any] = []
    monkeypatch.setattr(api, "_qt_set_maximized", lambda maximized: False)
    monkeypatch.setattr(api, "_linux_apply_bounds", lambda bounds: calls.append(bounds))
    monkeypatch.setattr(
        api,
        "_linux_geometry",
        lambda: ((10, 20, 900, 600), (0, 32, 2560, 1408)),
    )

    api._linux_set_maximized(True)

    assert api._main_maximized is True
    assert api._restore_bounds == (10, 20, 900, 600)
    assert calls == [(0, 32, 2560, 1408)]


def test_native_maximize_is_marshalled_to_the_gui_thread() -> None:
    qtcore = pytest.importorskip("PySide6.QtCore")
    app = qtcore.QCoreApplication.instance() or qtcore.QCoreApplication([])
    view = _FakeMaximizableView()
    gui = _FakeMaximizeGui(view)
    api = ShellApi(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    api._main = SimpleNamespace(uid="main", gui=gui)
    api._qt_browser_view = lambda: view  # type: ignore[method-assign]
    api._qt_actions = _make_qt_action_bridge(api)
    results: list[bool] = []

    def call_from_worker() -> None:
        results.append(api._qt_set_maximized(True))

    worker = threading.Thread(target=call_from_worker, name="pywebview-js-api")
    worker.start()
    qtcore.QTimer.singleShot(2000, app.quit)
    app.exec()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [True]
    assert gui.calls == [("maximize", "main")]
    assert view.maximized is True


def test_linux_screen_work_area_excludes_panels_when_qt_reports_it() -> None:
    frame = SimpleNamespace(
        availableGeometry=lambda: SimpleNamespace(
            x=lambda: 0,
            y=lambda: 32,
            width=lambda: 2560,
            height=lambda: 1408,
        )
    )
    screen = SimpleNamespace(
        x=0,
        y=0,
        width=2560,
        height=1440,
        frame=frame,
    )

    assert _linux_screen_work_area(screen) == (0, 32, 2560, 1408)

    plain = SimpleNamespace(x=0, y=0, width=2560, height=1440)

    assert _linux_screen_work_area(plain) == (0, 0, 2560, 1440)
