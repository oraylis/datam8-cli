"""Atomic file replacement and recovery for model saves."""

import base64
import hashlib
import json
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir

from datam8.errors import Datam8Error


@contextmanager
def solution_lock(solution: Path) -> Iterator[None]:
    # Keep the lock independent of the descriptor, which may be replaced.
    key = hashlib.sha256(os.path.normcase(str(solution.resolve())).encode()).hexdigest()
    with (Path(gettempdir()) / f"datam8-{key}.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            raise Datam8Error(
                code="conflict", message="Solution is in use by another operation."
            ) from err
        yield


@contextmanager
def staged_file(path: Path, data: bytes, *, mode: int | None = None) -> Iterator[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is None and path.exists():
            mode = stat.S_IMODE(path.stat().st_mode)
        if mode is not None:
            temporary.chmod(mode)
        yield temporary
    finally:
        if temporary is not None and temporary.exists():
            temporary.chmod(0o600)
            temporary.unlink()


def atomic_write(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path = path.resolve()
    with staged_file(path, data, mode=mode) as temporary:
        temporary.replace(path)


def _journal(solution: Path) -> Path:
    return solution.resolve().with_name(f".{solution.name}.save-journal")


def _read_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _model_roots(solution: Path) -> tuple[Path, Path]:
    from datam8.parser import read_solution_file

    settings, _ = read_solution_file(solution)
    return (
        (solution.parent / settings.basePath).resolve(),
        (solution.parent / settings.modelPath).resolve(),
    )


def _check_path(path: Path, solution: Path, roots: tuple[Path, Path]) -> None:
    if path == solution.resolve() or not any(path.is_relative_to(root) for root in roots):
        raise ValueError(f"Model file is outside the configured model and base paths: {path}")


def recover_model_save(solution: Path, *, roots: tuple[Path, Path] | None = None) -> None:
    """Restore a pending save while holding the solution lock."""
    journal = _journal(solution)
    if not journal.exists():
        return
    roots = roots if roots is not None else _model_roots(solution)
    entries = json.loads(journal.read_text(encoding="utf-8"))
    for filename, *_ in entries:
        path = Path(filename)
        if path != path.parent.resolve() / path.name:
            raise ValueError(f"Invalid path in model save journal: {path}")
        _check_path(path, solution, roots)
    for filename, encoded, mode in entries:
        path = Path(filename)
        if encoded is not None and mode is None:  # Original was a symbolic link.
            if not path.is_symlink() or str(path.readlink()) != encoded:
                path.unlink(missing_ok=True)
                path.symlink_to(encoded)
            continue
        if path.is_symlink():
            path.unlink()
        data = None if encoded is None else base64.b64decode(encoded)
        if data is None:
            path.unlink(missing_ok=True)
        elif _read_file(path) != data:
            atomic_write(path, data, mode=mode)
    journal.unlink()


@contextmanager
def model_save_files(
    solution: Path, paths: Iterable[Path], *, roots: tuple[Path, Path]
) -> Iterator[None]:
    """Keep the original file contents until all writes have completed."""
    journal = _journal(solution)
    with solution_lock(solution):
        if journal.exists():
            raise Datam8Error(
                code="conflict", message="Reload the solution to recover an interrupted save."
            )
        if solution.is_file() and _model_roots(solution) != roots:
            raise Datam8Error(
                code="conflict", message="Solution paths have changed. Reload before saving."
            )
        paths = {path.parent.resolve() / path.name for path in paths}
        entries = []
        for path in sorted(paths):
            _check_path(path, solution, roots)
            if path.is_symlink():
                entries.append((str(path), str(path.readlink()), None))
        for path in sorted({path.resolve() for path in paths}):
            _check_path(path, solution, roots)
            data = _read_file(path)
            entries.append(
                (
                    str(path),
                    None if data is None else base64.b64encode(data).decode("ascii"),
                    None if data is None else stat.S_IMODE(path.stat().st_mode),
                )
            )
        atomic_write(journal, json.dumps(entries).encode("utf-8"))
        try:
            yield
            journal.unlink()
        except Exception:
            recover_model_save(solution, roots=roots)
            raise
