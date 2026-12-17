import os
import stat
from pathlib import Path

import pytest

from datam8.errors import Datam8Error
from datam8.utils import file_safety


@pytest.mark.skipif(os.name != "posix", reason="POSIX file creation modes")
@pytest.mark.parametrize("mask", [0o022, 0o002, 0o077])
def test_atomic_write_respects_umask_and_preserves_modes(tmp_path, mask):
    new = tmp_path / "Customer.json"
    existing = tmp_path / "clean.py"
    existing.write_bytes(b"old")
    existing.chmod(0o640)
    previous = os.umask(mask)
    try:
        file_safety.atomic_write(new, b"{}")
        file_safety.atomic_write(existing, b"new")
        file_safety.atomic_write(tmp_path / "moved.py", b"copy", mode=0o750)
        roots = (tmp_path / "Base", tmp_path)
        with file_safety.model_save_files(tmp_path / "Demo.dm8s", [new], roots=roots):
            journal = tmp_path / ".Demo.dm8s.save-journal"
            assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    finally:
        os.umask(previous)
    assert stat.S_IMODE(new.stat().st_mode) == 0o666 & ~mask
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640
    assert stat.S_IMODE((tmp_path / "moved.py").stat().st_mode) == 0o750
    assert not journal.exists()


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_atomic_write_retries_transient_windows_errors(tmp_path, monkeypatch, winerror):
    target = tmp_path / "Customer.json"
    target.write_bytes(b"original")
    replace = Path.replace
    attempts = []
    delays = []

    def busy(source, destination):
        attempts.append(source)
        assert target.read_bytes() == b"original"
        if len(attempts) < 3:
            error = PermissionError("busy")
            error.winerror = winerror
            raise error
        return replace(source, destination)

    monkeypatch.setattr(file_safety.time, "sleep", delays.append)
    monkeypatch.setattr(Path, "replace", busy)
    file_safety.atomic_write(target, b"updated")
    assert len(attempts) == 3 and len(set(attempts)) == 1
    assert len(delays) == 2
    assert target.read_bytes() == b"updated"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize(("winerror", "attempts"), [(5, 4), (None, 1), (87, 1)])
def test_atomic_write_propagates_persistent_or_unrelated_errors(
    tmp_path, monkeypatch, winerror, attempts
):
    target = tmp_path / "Customer.json"
    target.write_bytes(b"original")
    delays = []

    def denied(source, destination):
        error = PermissionError("denied")
        if winerror is not None:
            error.winerror = winerror
        raise error

    monkeypatch.setattr(file_safety.time, "sleep", delays.append)
    monkeypatch.setattr(Path, "replace", denied)
    with pytest.raises(PermissionError, match="denied"):
        file_safety.atomic_write(target, b"discard")
    assert len(delays) == attempts - 1
    assert sum(delays) < 0.5
    assert target.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [target]


def test_descriptor_retry_detects_concurrent_edit(tmp_path, monkeypatch):
    target = tmp_path / "Demo.dm8s"
    target.write_bytes(b"original")
    expected = {target: file_safety.fingerprint(target)}

    def busy(source, destination):
        error = PermissionError("busy")
        error.winerror = 32
        raise error

    monkeypatch.setattr(Path, "replace", busy)
    monkeypatch.setattr(file_safety.time, "sleep", lambda delay: target.write_bytes(b"external"))
    with pytest.raises(Datam8Error) as error, file_safety.staged_file(target, b"new") as staged:
        file_safety.replace_file(staged, target, expected=expected)
    assert error.value.code == "conflict"
    assert target.read_bytes() == b"external"
    assert list(tmp_path.iterdir()) == [target]
