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

import io
import json
import os
import shutil
import urllib.request
import zipfile
from http.client import HTTPResponse
from importlib import resources
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from datam8 import config, errors, parser, utils
from datam8.utils.file_safety import solution_lock
from datam8_model import base as b
from datam8_model import solution as s

SAMPLE_SOLUTION_VERSION: Final[str] = "2.0.0-beta.1"
SAMPLE_SOLUTION_REPO_URL: Final[str] = "https://github.com/oraylis/datam8-sample-solution"
SAMPLE_SOLUTION_DOWNLOAD_URL: Final[str] = (
    f"{SAMPLE_SOLUTION_REPO_URL}/archive/refs/tags/v{SAMPLE_SOLUTION_VERSION}.zip"
)


def _default_base_files(base_path: Path) -> dict[Path, bytes]:
    defaults = resources.files("datam8.solution")
    files = [
        f"{kind.value[0].upper() + kind.value[1:]}.json"
        for kind in b.EntityType
        if kind
        not in (b.EntityType.MODEL_ENTITIES, b.EntityType.FOLDERS, b.EntityType.DATA_MODULES)
    ]
    return {base_path / name: defaults.joinpath(name).read_bytes() for name in files}


def init_solution(solution_path: Path, settings: dict[str, Any] | None = None) -> None:
    default_solution = s.Solution(
        schemaVersion=config.latest_schema_version(),  # take newest/left version
        modelPath=Path("model"),
        basePath=Path("base"),
        pluginsPath=Path("plugins"),
        generatorTargets=[
            s.GeneratorTarget(
                name="default",
                sourcePath=Path("generate"),
                outputPath=Path("output"),
                isDefault=True,
            )
        ],
    )
    values = default_solution.model_dump(mode="json", by_alias=True, exclude_unset=True)
    settings = settings or {}
    if "schemaVersion" in settings or "schema_version" in settings:
        raise errors.Datam8ValidationError(message="schemaVersion is managed by migrations")
    values.update(settings)
    try:
        solution = s.Solution.model_validate(values)
    except ValidationError as err:
        raise errors.Datam8ValidationError(message=f"Invalid solution settings: {err}") from err

    solution_path = solution_path.parent.resolve() / solution_path.name
    solution_root = solution_path.parent
    base_path = config.resolve_solution_path(solution.basePath, root=solution_root)
    configured = [solution.basePath, solution.modelPath, solution.pluginsPath]
    if solution.diagramPath is not None:
        configured.append(solution.diagramPath)
    for target in solution.generatorTargets:
        configured.extend((target.sourcePath, target.outputPath))
    directories = {config.resolve_solution_path(path, root=solution_root) for path in configured}
    data = parser.dump_solution_settings(solution, values, exclude_unset=True, exclude_none=True)
    descriptor = (json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n").encode()

    with solution_lock(solution_path):
        needed = set()
        for directory in directories | {solution_root}:
            for parent in (directory, *directory.parents):
                if parent.is_dir():
                    break
                if parent.exists() or parent.is_symlink() or parent == solution_path:
                    raise errors.Datam8ValidationError(message=f"Expected a directory: {parent}")
                needed.add(parent)

        if any(path.is_file() for path in base_path.rglob("*.json")):
            # Base files can use custom names and collections. Reuse the whole existing layout.
            files = {}
        else:
            files = _default_base_files(base_path)
        files.update({directory / ".gitkeep": b"" for directory in directories & needed})
        files[solution_path] = descriptor
        for path in files:
            if path.exists() or path.is_symlink() or path in needed:
                raise errors.Datam8ValidationError(
                    message=f"Solution initialization conflicts with: {path}"
                )

        made_directories = []
        made_files = []
        try:
            for directory in sorted(needed, key=lambda p: len(p.parts)):
                directory.mkdir()
                made_directories.append(directory)
            # Publish the descriptor last. Exclusive creation also guards against late collisions.
            for path, content in files.items():
                with path.open("xb") as stream:
                    made_files.append(path)
                    stream.write(content)
        except BaseException:
            for path in reversed(made_files):
                path.unlink()
            for directory in reversed(made_directories):
                if not any(directory.iterdir()):
                    directory.rmdir()
            raise


def init_solution_from_sample(solution_path: Path) -> str:
    "Downloads the sample solution and returns the initialed version"
    try:
        # urlopen() raises an exception for non-200 status codes
        with urllib.request.urlopen(SAMPLE_SOLUTION_DOWNLOAD_URL) as response:
            assert isinstance(response, HTTPResponse), (  # technically not possible?
                f"Received a non-http response from {SAMPLE_SOLUTION_DOWNLOAD_URL}"
            )
            data = response.read()
    except Exception as err:
        raise utils.create_error(f"Could not download sample solution: {err}")

    with zipfile.ZipFile(io.BytesIO(data)) as zip_file:
        zip_file.extractall(solution_path.parent)

    # the repository is in a sub directory, so its needs to be moved one directory up
    for _sub in (solution_path.parent / f"datam8-sample-solution-{SAMPLE_SOLUTION_VERSION}").glob(
        "*"
    ):
        shutil.move(_sub, solution_path.parent)

    # cleanup now empty dir
    os.rmdir(solution_path.parent / f"datam8-sample-solution-{SAMPLE_SOLUTION_VERSION}/")

    return SAMPLE_SOLUTION_VERSION
