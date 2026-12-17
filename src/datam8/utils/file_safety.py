"""Atomic file replacement and recovery for model saves."""

import base64
import hashlib
import json
import os
import stat
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

from datam8.errors import Datam8Error, Datam8ValidationError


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
                code="locked",
                message="Solution is in use by another operation. Try again shortly.",
                hint="Wait for the other operation to finish, then retry the request.",
            ) from err
        yield


@contextmanager
def staged_file(path: Path, data: bytes, *, mode: int | None = None) -> Iterator[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None and path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
    # Let the OS apply the umask for new files without changing process-wide state.
    # Stage replacements privately until their original permissions are restored.
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temporary.chmod(mode)
        yield temporary
    finally:
        if temporary.exists():
            temporary.chmod(0o600)
            temporary.unlink()


def atomic_write(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path = path.resolve()
    with staged_file(path, data, mode=mode) as temporary:
        replace_file(temporary, path)


type Fingerprint = tuple[Path, str] | None
type FileIdentity = Path | tuple[int, int]


def file_identity(path: Path) -> FileIdentity:
    """Compare existing files like samefile(), and planned files by resolved path."""
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return path
    return (info.st_dev, info.st_ino) if info.st_ino else path


def fingerprint(path: Path, data: bytes | None = None, *, resolved: bool = False) -> Fingerprint:
    if data is None:
        if path.is_dir():
            return path.resolve(), "directory"
        data = _read_file(path)
    if data is None:
        return (path.resolve(), "broken link") if path.is_symlink() else None
    return (path if resolved else path.resolve()), hashlib.sha256(data).hexdigest()


def absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(path))


def check_fingerprints(expected: Mapping[Path, Fingerprint]) -> None:
    conflicts = [str(path) for path, known in expected.items() if fingerprint(path) != known]
    if conflicts:
        raise Datam8Error(
            code="conflict",
            message="Files changed on disk. Reload the solution before saving.",
            details={"files": sorted(conflicts)},
            hint="Reload the solution and reapply the changes.",
        )


def replace_file(
    temporary: Path, path: Path, *, expected: Mapping[Path, Fingerprint] | None = None
) -> None:
    """Retry short-lived Windows access, sharing and lock violations."""
    delays = iter((0.01, 0.03, 0.09))
    while True:
        if expected is not None:
            check_fingerprints(expected)
        try:
            temporary.replace(path)
            return
        except PermissionError as err:
            delay = next(delays, None)
            if delay is None or getattr(err, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def validate_clean_output(output: Path, solution: Path, protected: Iterable[Path]) -> Path:
    requested, output = absolute_path(output), output.resolve()
    git_dirs = []
    for directory in (solution, *solution.parents, output, *output.parents):
        marker = directory / ".git"
        if marker.is_file() and not marker.is_symlink():
            contents = marker.read_text(encoding="utf-8").strip()
            if contents.startswith("gitdir: "):
                git_dirs.append(directory / contents.removeprefix("gitdir: "))
        elif marker.exists():
            git_dirs.append(marker)
    if (
        output == output.parent
        or solution.is_relative_to(output)
        or any(part.lower() == ".git" for path in (requested, output) for part in path.parts)
        or any(
            output.is_relative_to(path) or path.is_relative_to(output)
            for path in (item.resolve() for item in [*protected, *git_dirs])
        )
        or any(output.rglob(".git"))
    ):
        raise Datam8ValidationError(message=f"Clean output overlaps a protected path: {output}")
    return output


def _journal(solution: Path) -> Path:
    return solution.resolve().with_name(f".{solution.name}.save-journal")


def _read_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _model_roots(solution: Path) -> tuple[Path, Path]:
    from datam8.config import resolve_solution_path
    from datam8.parser import read_solution_file

    settings, _ = read_solution_file(solution)
    return (
        resolve_solution_path(settings.basePath, root=solution.parent),
        resolve_solution_path(settings.modelPath, root=solution.parent),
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
        current = _read_file(path)
        current_mode = stat.S_IMODE(path.stat().st_mode) if current is not None else None
        if current == data and (data is None or current_mode == mode):
            continue
        if os.name == "nt" and current_mode is not None and not current_mode & stat.S_IWRITE:
            path.chmod(current_mode | stat.S_IWRITE)
        if data is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write(path, data, mode=mode)
    journal.unlink()


@contextmanager
def model_save_files(
    solution: Path, paths: Iterable[Path], *, roots: tuple[Path, Path]
) -> Iterator[None]:
    """Keep the original file contents until all writes have completed, under the solution lock."""
    journal = _journal(solution)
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
    atomic_write(journal, json.dumps(entries).encode("utf-8"), mode=0o600)
    try:
        yield
        journal.unlink()
    except Exception:
        recover_model_save(solution, roots=roots)
        raise


def require_recovered_save(solution: Path) -> None:
    if _journal(solution).exists():
        raise Datam8Error(
            code="conflict", message="Reload the solution to recover an interrupted save."
        )
