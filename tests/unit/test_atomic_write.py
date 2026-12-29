"""Atomic file publication survives bounded Windows reader sharing conflicts."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from packages.application.trace import write_text_atomically


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_transient_reader_conflict_keeps_atomic_publication(tmp_path: Path, winerror: int) -> None:
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")
    original = os.replace
    calls = 0
    error = PermissionError("Windows reader temporarily prevents replacement")
    setattr(error, "winerror", winerror)  # noqa: B010 - emulate Windows errors on Linux too

    def replace(source: Path, dest: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert target.read_text(encoding="utf-8") == "old"
            raise error
        original(source, dest)

    with patch("packages.application.trace.os.replace", side_effect=replace):
        write_text_atomically(target, "new")
    assert target.read_text(encoding="utf-8") == "new" and calls == 2
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.parametrize("winerror", [None, 5])
def test_permanent_failure_preserves_original_and_removes_temporary(
    tmp_path: Path, winerror: int | None
) -> None:
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")
    error = PermissionError("Permanent denial")
    if winerror is not None:
        setattr(error, "winerror", winerror)  # noqa: B010 - emulate Windows errors on Linux too
    with patch("packages.application.trace.os.replace", side_effect=error) as replace:
        with pytest.raises(PermissionError):
            write_text_atomically(target, "new")
    assert replace.call_count == (4 if winerror else 1)
    assert target.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.glob(".*.tmp")) == []
