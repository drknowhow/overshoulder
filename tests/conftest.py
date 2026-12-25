import os
import sys

import pytest


@pytest.fixture(autouse=True)
def _own_data_folder(tmp_path_factory, monkeypatch):
    """Every test gets its own Overshoulder data folder, so the person's settings (the mark switch, input
    mode, profiles) never change what a test sees. A test that sets OVERSHOULDER_HOME itself still wins."""
    monkeypatch.setenv("OVERSHOULDER_HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture(autouse=True)
def _no_guard_left():
    """The guard of the person's window looks on for 2 s after an action. It ends with its test: the next one may
    have a made-up desk."""
    yield
    bg = sys.modules.get("overshoulder.driver.background")
    guard = bg and bg.ForegroundGuard._last
    if guard:
        bg.ForegroundGuard.end()
        guard._thread.join(3)


def pytest_collection_modifyitems(config, items):
    if os.environ.get("OVERSHOULDER_DESKTOP_TESTS") == "1":
        return
    skip = pytest.mark.skip(reason="desktop test; set OVERSHOULDER_DESKTOP_TESTS=1 on an interactive session")
    for item in items:
        if item.get_closest_marker("desktop"):  # not by keyword, which a folder of that name is too
            item.add_marker(skip)
