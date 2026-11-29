"""Pytest configuration and shared fixtures."""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, Optional
from unittest.mock import MagicMock

# Set matplotlib to non-interactive backend BEFORE importing pyplot
os.environ.setdefault("MPLBACKEND", "Agg")

import matplotlib.pyplot as plt
import pytest


# Mock tkinter before any tests run to avoid _tkinter not found errors
class MockStringVar:
    """Mock StringVar that stores and returns values properly."""

    def __init__(self, initial: str = "") -> None:
        self._value = initial

    def get(self) -> str:
        return self._value

    def set(self, value: str) -> None:
        self._value = value


class MockBooleanVar:
    """Mock BooleanVar that stores and returns boolean values properly."""

    def __init__(self, initial: bool = False) -> None:
        self._value = initial

    def get(self) -> bool:
        return self._value

    def set(self, value: bool) -> None:
        self._value = value


class MockDoubleVar:
    """Mock DoubleVar that stores and returns float values properly."""

    def __init__(self, initial: float = 0.0) -> None:
        self._value = initial

    def get(self) -> float:
        return self._value

    def set(self, value: float) -> None:
        self._value = value


def _install_tkinter_mocks() -> None:
    """Install tkinter mocks at the earliest possible moment."""

    class FiledialogModule:
        """Mock tkinter.filedialog module."""

        @staticmethod
        def askdirectory(
            title: str = "",
            initialdir: str = "",
            parent: Optional[Any] = None,
        ) -> str:
            return ""

    class MessageboxModule:
        """Mock tkinter.messagebox module."""

        @staticmethod
        def showerror(title: str, message: str, **kwargs: Any) -> None:
            pass

        @staticmethod
        def showinfo(title: str, message: str, **kwargs: Any) -> None:
            pass

        @staticmethod
        def showwarning(title: str, message: str, **kwargs: Any) -> None:
            pass

        @staticmethod
        def askyesno(title: str, message: str, **kwargs: Any) -> bool:
            return False

    class TtkModule:
        """Mock tkinter.ttk module."""

        Frame = MagicMock()
        Label = MagicMock()
        LabelFrame = MagicMock()
        Entry = MagicMock()
        Checkbutton = MagicMock()
        Button = MagicMock()
        Style = MagicMock()

        def __getattr__(self, name: str) -> Any:
            return MagicMock()

    class MockTkRoot:
        """Mock tk.Tk root window."""

        @property
        def title(self) -> MagicMock:
            return MagicMock()

        @title.setter  # type: ignore[attr-defined]
        def title(self, value: str) -> None:
            pass

        def resizable(self, x: bool, y: bool) -> None:
            pass

        def transient(self, parent: Any = None) -> None:
            pass

        def withdraw(self) -> None:
            pass

        def deiconify(self) -> None:
            pass

        def focus_force(self) -> None:
            pass

        # These are methods in real tkinter
        def winfo_screenwidth(self) -> int:
            return 1920

        def winfo_screenheight(self) -> int:
            return 1080

        def winfo_width(self) -> int:
            return 580

        def winfo_height(self) -> int:
            return 480

        def update_idletasks(self) -> None:
            pass

        def geometry(self, geom: str = "") -> None:
            pass

        def mainloop(self) -> None:
            pass

        def destroy(self) -> None:
            pass

        def protocol(self, name: str, func: Any) -> None:
            pass

    class MockToplevel:
        """Mock tk.Toplevel window."""

        def __init__(self, parent: Optional[Any] = None) -> None:
            self._parent = parent
            self.winfo_screenwidth = MagicMock(return_value=1920)
            self.winfo_screenheight = MagicMock(return_value=1080)
            self.winfo_width = MagicMock(return_value=580)
            self.winfo_height = MagicMock(return_value=480)

        @property
        def title(self) -> str:
            return ""

        @title.setter  # type: ignore[attr-defined]
        def title(self, value: str) -> None:
            pass

        def geometry(self, geom: str = "") -> None:
            pass

        def resizable(self, x: bool, y: bool) -> None:
            pass

        def transient(self, parent: Any) -> None:
            pass

        def withdraw(self) -> None:
            pass

        def deiconify(self) -> None:
            pass

        def focus_force(self) -> None:
            pass

        def mainloop(self) -> None:
            pass

        def protocol(self, name: str, func: Any) -> None:
            pass

        def destroy(self) -> None:
            pass

    class TkinterModule:
        """Mock tkinter module."""

        filedialog = FiledialogModule()
        messagebox = MessageboxModule()
        ttk = TtkModule()

        Tk = MockTkRoot
        Toplevel = MockToplevel
        StringVar = MockStringVar
        BooleanVar = MockBooleanVar
        DoubleVar = MockDoubleVar

        BOTH = "both"
        LEFT = "left"
        RIGHT = "right"
        TOP = "top"
        X = "x"
        EW = "ew"
        W = "w"

    # Install mocks - must set submodules BEFORE the main tkinter module
    sys.modules["tkinter.filedialog"] = FiledialogModule()
    sys.modules["tkinter.messagebox"] = MessageboxModule()
    sys.modules["tkinter.ttk"] = TtkModule()

    # Now install the main tkinter mock with submodule references
    sys.modules["tkinter"] = TkinterModule()  # type: ignore[assignment]


def _install_pystray_mocks() -> None:
    """Install pystray mocks at the earliest possible moment.

    Pystray's real implementation imports Xlib transitively on Linux/macOS,
    which fails on headless CI runners where no ``DISPLAY`` environment
    variable is set::

        Xlib.error.DisplayNameError: Bad display name ""

    ``plt_optimizer/ui/tray.py`` imports pystray lazily inside ``_setup_pystray``
    and ``_create_pystray_menu``, but the tests use
    ``with patch("pystray.Menu")`` which forces Python to ``import pystray``
    before patching can take effect. That import chain is what triggers the
    Xlib failure on Ubuntu/macOS CI runners.

    Installing a stand-in mock module in ``sys.modules`` prevents the real
    ``pystray`` package (and its ``Xlib`` dependency) from being loaded
    during test collection. The mock exposes the same public attributes
    (``Icon``, ``Menu``, ``MenuItem`` and ``Menu.SEPARATOR``) that the
    production code references, so existing ``patch("pystray.X")`` calls
    continue to work without modification. This mirrors the tkinter-mock
    strategy above and avoids scattering platform-specific guards across
    individual tests.

    The mock is given a ``__spec__`` (a ``ModuleSpec`` with ``loader=None``)
    so ``importlib.util.find_spec("pystray")`` still resolves to a non-None
    spec. Without this, production code paths that probe for pystray via
    ``_safe_find_spec("pystray")`` (e.g. ``TrayIconManager.run`` -> ``_check_dependencies``)
    would see the mock as "missing" and raise ``ImportError`` even though
    ``pystray`` is technically present in ``sys.modules``.
    """

    import importlib.machinery

    class MockIcon:
        """Mock pystray.Icon class used by TrayIconManager._setup_pystray."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._init_args = args
            self._init_kwargs = kwargs

        def run(self) -> None:
            """Stand-in for pystray.Icon.run (blocking message loop)."""

        def run_detached(self) -> None:
            """Stand-in for pystray.Icon.run_detached."""

        def stop(self) -> None:
            """Stand-in for pystray.Icon.stop."""

    class MockMenu:
        """Mock pystray.Menu class used by TrayIconManager._create_pystray_menu.

        ``Menu.SEPARATOR`` is referenced as a class attribute in production
        code and must therefore be defined on the class itself rather than on
        instances.
        """

        SEPARATOR = "---"

        def __init__(self, *items: Any) -> None:
            self._items = items

    class MockMenuItem:
        """Mock pystray.MenuItem class used by TrayIconManager._create_pystray_menu."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._init_args = args
            self._init_kwargs = kwargs

    class PystrayModule:
        """Stand-in for the ``pystray`` package module."""

        Icon = MockIcon
        Menu = MockMenu
        MenuItem = MockMenuItem

        # Mimic a real package so ``importlib.util.find_spec`` returns a
        # non-None spec and ``_safe_find_spec`` reports pystray as present.
        __name__ = "pystray"
        __package__ = "pystray"
        __file__ = __file__
        __spec__ = importlib.machinery.ModuleSpec(name="pystray", loader=None)

    # Only install if pystray isn't already in sys.modules - if a prior test
    # or import successfully brought in real pystray we leave it alone so
    # behavior matches what was loaded at interpreter startup.
    if "pystray" not in sys.modules:
        sys.modules["pystray"] = PystrayModule()  # type: ignore[assignment]


# Install mocks immediately when this module is imported (before collection)
_install_tkinter_mocks()
_install_pystray_mocks()


@pytest.fixture(autouse=True)
def close_figures_after_test() -> None:
    """Close all matplotlib figures after each test to prevent memory warnings."""
    yield
    plt.close("all")


@pytest.fixture(autouse=True)
def isolate_log_level_env() -> Any:
    """Isolate the logging-policy env vars around every test.

    The benchmark CLI propagates ``--log-level`` into subprocesses by writing
    :data:`plt_optimizer.utils.logging.LOG_LEVEL_ENV_VAR` (``PLT_LOG_LEVEL``)
    to ``os.environ``. The ``generate`` CLI publishes its whole logging
    policy the same way (``PLT_LOG_LEVEL`` / ``PLT_LOG_CONSOLE`` /
    ``PLT_LOG_FILE``). Those in-process tests therefore leak the level into
    later tests: a subsequent CLI test's ``setup_logging()`` resolves the
    leaked level (e.g. CRITICAL) and its INFO records never reach
    ``caplog``. Snapshot and restore the env vars around every test so log
    verbosity is deterministic regardless of test order. (The logger
    singleton is deliberately left alone: many tests mock ``setup_logging``
    and rely on the singleton a previous test built.)
    """
    from plt_optimizer.utils.logging import (
        LOG_CONSOLE_ENV_VAR,
        LOG_FILE_ENV_VAR,
        LOG_LEVEL_ENV_VAR,
    )

    policy_vars = (LOG_LEVEL_ENV_VAR, LOG_CONSOLE_ENV_VAR, LOG_FILE_ENV_VAR)
    saved_env = {name: os.environ.get(name) for name in policy_vars}
    try:
        yield
    finally:
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@pytest.fixture(autouse=True)
def isolate_logger_level() -> Any:
    """Restore the ``plt_optimizer`` logger's level after every test.

    The logger is a process-wide singleton, and its level gates whether a
    record is *created* at all. A test that retunes it (the CLI tests do,
    at WARNING) would otherwise leave it quiet for the rest of the
    session, so a later test's ``caplog`` -- which hooks the root logger
    and relies on the record propagating -- would never see its INFO
    records. The level (and the handler levels) are restored on exit, so
    log verbosity is deterministic regardless of test order.
    """
    logger = logging.getLogger("plt_optimizer")
    saved_level = logger.level
    saved_handler_levels = [(handler, handler.level) for handler in logger.handlers]
    try:
        yield
    finally:
        logger.setLevel(saved_level)
        for handler, level in saved_handler_levels:
            handler.setLevel(level)


@pytest.fixture(autouse=True)
def isolate_global_logging_threshold() -> Any:
    """Restore the process-wide ``logging.disable()`` threshold after each test.

    :func:`logging.disable` is a threshold BELOW the whole logging system: a
    disabled severity is dropped inside ``Logger.isEnabledFor``, so no handler
    (including pytest's ``caplog``) ever sees the record. The packing-benchmark
    CLI calls it (``quiet_logging()`` -> ``logging.disable(logging.ERROR)`` plus
    a root level of ``ERROR``) to keep a measurement sweep readable, and its
    tests drive that entry point in-process. Without a restore the threshold
    leaks for the rest of the session and every later warning-capturing test
    reads an empty log, whatever the order.
    """
    saved_disable = logging.root.manager.disable
    saved_root_level = logging.root.level
    try:
        yield
    finally:
        logging.disable(saved_disable)
        logging.root.setLevel(saved_root_level)
