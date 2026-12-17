# DataM8
# Copyright (C) 2024-2025 ORAYLIS GmbH
#
# This file is part of DataM8.
#
# DataM8 is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# DataM8 is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
Helpers to resolve, read and update the functions behind model transformations.

A function is the source code of a model transformation, stored in a file next to
the entity definition. This module provides lookups by step number and/or name as
well as reading and writing of the corresponding source files.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pydantic import BaseModel, SkipValidation

from datam8 import errors, logging
from datam8.model import EntityWrapper, Locator
from datam8.utils import relative_path
from datam8.utils.file_safety import FileIdentity, atomic_write, file_identity
from datam8_model import model as m

if TYPE_CHECKING:
    from datam8.model import Model

__all__ = ["get_functions", "get_function", "update_function", "Function"]
logger = logging.getLogger(__name__)


class SourceReference(NamedTuple):
    """Unresolved reference. Links and legacy fallbacks can change between saves."""

    file: Path
    name: str
    source: str

    def identity(self, targets: set[Path]) -> FileIdentity:
        # stat follows links and identifies hard links too. Only missing files
        # and filesystems without inode IDs need full path/fallback resolution.
        identity = file_identity(self.file.parent / self.source)
        if isinstance(identity, tuple):
            return identity
        return file_identity(self.resolve(targets=targets))

    def resolve(
        self,
        *,
        pending: dict[Path, Path] | None = None,
        targets: set[Path] | None = None,
    ) -> Path:
        directory = self.file.parent
        path = (directory / self.source).resolve()
        if (pending and path in pending) or Path(self.source).name != self.source or path.exists():
            return path

        directory = directory.resolve()
        shadow = path if targets and path in targets else None
        for name in dict.fromkeys((self.name, self.file.stem)):
            fallback = (directory / name / self.source).resolve()
            if not fallback.is_relative_to(directory):
                continue
            if fallback.is_file():
                if shadow is not None:
                    raise errors.Datam8Error(
                        code="conflict",
                        message=f"Creating {shadow} would redirect a legacy function in {self.file}.",
                        details={"files": [str(shadow), str(fallback)]},
                    )
                return fallback
            if targets and fallback in targets:
                shadow = fallback
        return path


def references(
    file: Path, entity: m.ModelEntity, *, exclude: m.ModelTransformation | None = None
) -> tuple[SourceReference, ...]:
    return tuple(
        SourceReference(file, entity.name, step.function.source)
        for step in entity.transformations
        if step is not exclude and step.kind == m.TransformationKind.FUNCTION and step.function
    )


def _build_source_file_path(
    wrapper: EntityWrapper[m.ModelEntity], transformation: m.ModelTransformation
) -> Path:
    assert transformation.function is not None
    ref = SourceReference(wrapper.source_file, wrapper.entity.name, transformation.function.source)
    return ref.resolve(pending=wrapper._function_moves)


def get_functions(wrapper: EntityWrapper[m.ModelEntity], /) -> list[Function]:
    """
    Get all functions of the transformations of a model entity.

    Parameters
    ----------
    wrapper : `EntityWrapper[ModelEntity]`
        The wrapper of the entity to get the functions from.

    Returns
    -------
    `list[Function]`
        The functions of all transformations of the entity.
    """
    assert isinstance(wrapper.entity, m.ModelEntity)
    return [
        get_function(wrapper, func.stepNo)
        for func in wrapper.entity.transformations
        if func.kind == m.TransformationKind.FUNCTION
    ]


def get_function(wrapper: EntityWrapper[m.ModelEntity], /, step_no_or_name: int | str) -> Function:
    """
    Get a single function of a model entity by step number and/or name.

    Parameters
    ----------
    wrapper : `EntityWrapper[ModelEntity]`
        The wrapper of the entity owning the function.
    step_no : `int | None`
        The step number of the transformation. At least `step_no` or `name` must be provided.
    name : `str | None`, optional
        The name of the transformation function.

    Returns
    -------
    `Function`
        The resolved function.

    Raises
    ------
    ValueError
        If neither `step_no` nor `name` is provided or if no unique function is found.
    NotImplementedError
        If the matching transformation is not of kind `FUNCTION`.
    """
    transformation = find_transformation(wrapper, step_no_or_name)
    source_file_path = _build_source_file_path(wrapper, transformation)
    function = Function.from_path(
        wrapper.locator,
        wrapper._function_moves.get(source_file_path, source_file_path),
        transformation,
    )
    function.source_file_path = source_file_path
    return function


def find_transformation(
    wrapper: EntityWrapper[m.ModelEntity],
    selector: int | str,
) -> m.ModelTransformation:
    candidates = [
        t
        for t in wrapper.entity.transformations
        if (t.stepNo if isinstance(selector, int) else t.name) == selector
    ]
    if len(candidates) != 1:
        raise ValueError(f"No unique function found for the provided step or name: {selector}")
    transformation = candidates[0]
    if transformation.kind != m.TransformationKind.FUNCTION or transformation.function is None:
        raise NotImplementedError(
            f"Transformations of type {transformation.kind.value} are not implemented."
        )
    return transformation


def update_function(
    wrapper: EntityWrapper[m.ModelEntity],
    /,
    step_no_or_name: int | str,
    content: str,
    *,
    model: Model | None = None,
) -> None:
    """Update a model Function through its owning model.

    The active factory model is used by default. Pass the owning model
    explicitly when working with an independently loaded solution.
    """
    if model is None:
        from datam8.factory import get_model

        model = get_model()
    model.update_function(wrapper, step_no_or_name, content)


def source_paths(
    wrapper: EntityWrapper[m.ModelEntity],
    *,
    exclude: m.ModelTransformation | None = None,
    targets: set[Path] | None = None,
) -> Iterator[Path]:
    for ref in references(wrapper.source_file, wrapper.entity, exclude=exclude):
        yield ref.resolve(pending=wrapper._function_moves, targets=targets)


def pending_moves(wrapper: EntityWrapper[m.ModelEntity]) -> Iterator[tuple[Path, Path]]:
    for target in source_paths(wrapper):
        if (source := wrapper._function_moves.get(target)) is not None:
            yield target, source


def move_destination(
    wrapper: EntityWrapper[m.ModelEntity], transformation: m.ModelTransformation, path: str
) -> Path:
    candidate = transformation.model_copy(deep=True)
    assert candidate.function is not None
    candidate.function.source = path
    destination = _build_source_file_path(wrapper, candidate)
    if Path(path).suffix.lower() != ".py" or destination.suffix.lower() != ".py":
        raise errors.Datam8ValidationError(message="Function move destinations must end in .py.")
    return destination


def stage_function_move(
    wrapper: EntityWrapper[m.ModelEntity],
    transformation: m.ModelTransformation,
    source: Path,
    destination: Path,
    *,
    directory: Path,
    force: bool = False,
) -> None:
    assert transformation.function is not None
    original = wrapper._function_moves.get(source, source)
    previous = wrapper._function_moves.get(destination)
    if destination != source:
        if previous is not None and previous != original or destination.exists() and not force:
            raise FileExistsError(f"Target function file already exists: {destination}")
        if original != destination:
            wrapper._function_moves[destination] = original
        else:
            wrapper._function_moves.pop(destination, None)
    transformation.function.source = relative_path(destination, directory).as_posix()
    wrapper._changed = True


def stage_entity_functions(
    wrapper: EntityWrapper[m.ModelEntity],
    destination_directory: Path,
    *,
    check_destination: Callable[[Path], None],
    force: bool,
) -> None:
    """Rebase references on a prepared entity and stage copies of its local sources."""
    source_directory = wrapper.source_file.parent.resolve()
    sources_by_target: dict[FileIdentity, FileIdentity] = {}
    planned: list[tuple[m.ModelTransformation, Path, Path]] = []
    for transformation in wrapper.entity.transformations:
        if transformation.kind != m.TransformationKind.FUNCTION or not transformation.function:
            continue
        source = _build_source_file_path(wrapper, transformation)
        destination = source
        if source.is_relative_to(source_directory):
            destination = (destination_directory / source.relative_to(source_directory)).resolve()
        if source != destination:
            check_destination(destination)
        # A local copy must not overwrite a shared reference that stays in place.
        original = file_identity(source)
        if sources_by_target.setdefault(file_identity(destination), original) != original:
            raise FileExistsError(f"Several functions move to the same file: {destination}")
        planned.append((transformation, source, destination))

    for transformation, source, destination in planned:
        stage_function_move(
            wrapper,
            transformation,
            source,
            destination,
            directory=destination_directory,
            force=force,
        )


class Function(BaseModel):
    """
    The source code of a transformation function together with its source file
    path and the transformation it belongs to.
    """

    locator: Locator
    source_file_path: Path
    source_code: str
    transformation: SkipValidation[m.ModelTransformation]
    """
    Skip validation as that creates a new pydantic object, but we need a reference to the original
    object. The validation is also already done when reading the model file from disk or when it is
    being updated.
    """

    @classmethod
    def from_path(
        cls, locator: Locator, path: Path, transformation: m.ModelTransformation
    ) -> Function:
        """
        Create a `Function` by reading the source code from a file.

        Parameters
        ----------
        path : `pathlib.Path`
            The path to the source file to read.
        func : `datam8_model.model.ModelTransformation`
            The transformation the function belongs to.

        Returns
        -------
        `Function`
            The created function.
        """
        with open(path, encoding="UTF-8") as file:
            content = file.read()

        return Function(
            locator=locator,
            source_file_path=path,
            source_code=content,
            transformation=transformation,
        )

    def to_path(self, path: Path) -> None:
        """
        Export the source text to a file. Use `update_function` for model sources.

        Parameters
        ----------
        path : `pathlib.Path`
            The path of the file to write the source code to.
        """
        atomic_write(path, self.source_code.encode("utf-8"))
