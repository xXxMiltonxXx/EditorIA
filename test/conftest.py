"""Keep the test run away from the user's real config.toml.

WebUI tests render widgets that call config.save_config(), and some tests start
child Python processes that load and save the config too. Without a sandbox
they rewrite the developer's own config.toml with test values (voice, music,
subtitle and video source settings).

MPT_CONFIG_FILE is set before the app is imported, so this process and every
child process it starts read and write a throwaway copy instead.
"""
import os
import shutil
import tempfile

import pytest

from app import paths as _paths

# Tests start from the shipped example, never from the developer's settings,
# so results do not depend on what someone last chose in their WebUI.
_TEMPLATE_CONFIG_FILE = str(_paths.config_template())
# Same drive as the project: some saves write a temp file next to the config and
# rename it, which Windows cannot do across drives.
_STORAGE_DIR = os.path.join(str(_paths.runtime_root()), "storage")
os.makedirs(_STORAGE_DIR, exist_ok=True)
_SANDBOX_DIR = tempfile.mkdtemp(prefix="test-config-", dir=_STORAGE_DIR)
_SANDBOX_CONFIG_FILE = os.path.join(_SANDBOX_DIR, "config.toml")
shutil.copyfile(_TEMPLATE_CONFIG_FILE, _SANDBOX_CONFIG_FILE)
os.environ["MPT_CONFIG_FILE"] = _SANDBOX_CONFIG_FILE
# WebUI tests save drafts on every page run; keep them out of the user's workspaces.
os.environ["MPT_WORKSPACE_DIR"] = os.path.join(_SANDBOX_DIR, "workspaces")

# Channels, characters and stories made by tests stay out of the user's library.
os.environ["MPT_LIBRARY_DIR"] = os.path.join(_SANDBOX_DIR, "library")
# Stock tests use fixtures or a stub matcher, independently of installed model weights.
os.environ["MPT_VISUAL_MODEL_DIR"] = os.path.join(_SANDBOX_DIR, "visual-models")

from app.config import config as _config  # noqa: E402  (needs the variable above)

assert _config.config_file == _SANDBOX_CONFIG_FILE, _config.config_file

# Schema defaults read these UI choices at import time. Pin them to the stock
# values so a developer's own subtitle style does not change test results.
for _key, _value in (("subtitle_display_mode", "sentence"), ("subtitle_animation", "none")):
    dict.__setitem__(_config.ui, _key, _value)


@pytest.fixture(autouse=True, scope="session")
def _sandboxed_config_file():
    yield
    shutil.rmtree(_SANDBOX_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _fresh_workspace():
    """Every test starts without drafts, a remembered view or a library from another test."""
    shutil.rmtree(os.environ["MPT_WORKSPACE_DIR"], ignore_errors=True)
    shutil.rmtree(os.environ["MPT_LIBRARY_DIR"], ignore_errors=True)
    yield
