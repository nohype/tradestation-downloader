"""Shared pytest fixtures."""

from pathlib import Path

import pytest


@pytest.fixture
def temp_data_dir(tmp_path):
    """Create a temporary data directory under pytest's tmp_path.

    Keeping it under tmp_path ensures the derived sibling ``plain_data``
    directory (``temp_data_dir.parent / "plain_data"``) is also confined to
    the test's own tmp_path instead of the shared system temp directory.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return Path(data_dir)
