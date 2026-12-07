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

from __future__ import annotations

import asyncio
import dataclasses
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from concurrent import futures
from enum import Enum
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Protocol

import jinja2

from datam8 import config, errors, logging, model, utils
from datam8.utils import cache, importer
from datam8.utils.file_safety import absolute_path, solution_lock, validate_clean_output
from datam8_model.solution import GeneratorTarget

logger = logging.getLogger(__name__)
payload_functions: dict[PayloadOrder, list[PayloadDefinition]] = {}

type PayloadFunction = Callable[[model.Model, cache.Cache], Sequence[IPayload]]
type PayloadOrder = int


def _get_function_name(callable: Callable[..., Any], /) -> str:
    return callable.__name__  # type: ignore


def generate_output(
    model: model.Model,
    /,
    target: str,
    payloads: Sequence[str],
    *,
    generate_all: bool,
    clean_output: bool,
) -> Path:
    """
    Runs the output generation in a terminal context, which causes the cli to exit when a "known" error occurs.
    Mainly wraps `datam8.generate.__generate_output_unsafe` with `try-except` and `sys.exit()` calls.

    When running in api different error types get raised, which results in not triggering the except cases.
    """
    try:
        result = __generate_output_unsafe(
            model,
            _config=GeneratorConfig(
                target=model.get_generator_target(target),
                payloads=payloads,
                generate_all=generate_all,
                clean_output=clean_output,
            ),
        )
    except errors.InvalidGeneratorTargetError as err:
        logger.error(err)
        sys.exit(1)
    except RenderError as _:
        sys.exit(1)

    return result


def __generate_output_unsafe(
    model: model.Model,
    /,
    _config: GeneratorConfig,
) -> Path:
    clean_destination = None
    if _config.clean_output:
        root = config.solution_folder_path.resolve()
        solution = model.solution
        protected = [
            root / path
            for path in (
                solution.modelPath,
                solution.basePath,
                solution.pluginsPath,
                solution.diagramPath,
            )
            if path is not None
        ]
        protected.extend(root / target.sourcePath for target in solution.generatorTargets)
        clean_destination = validate_clean_output(_config.output_path, root, protected)
    importer.enable_target_modules(_config.module_path)
    modules = importer.load_modules(_config.module_path)

    logger.info(f"Loaded {len(modules)} modules with {len(payload_functions)} payload(s)")

    if clean_destination is not None:
        _render_clean_output(model, _config, clean_destination)
    else:
        if not _config.output_path.exists():
            utils.mkdir(_config.output_path, recursive=True)
        _render_payloads(model, _config)
    return _config.output_path


def _render_clean_output(model: model.Model, config_: GeneratorConfig, output: Path) -> None:
    with solution_lock(output):
        output.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(mkdtemp(prefix=".datam8-output-", dir=output.parent))
        pending, previous = staging / "output", staging / "previous"
        published = False
        try:
            pending.mkdir()
            _render_payloads(model, dataclasses.replace(config_, staging_path=pending))
            if output.exists():
                output.rename(previous)
            try:
                pending.rename(output)
            except BaseException:
                if previous.exists():
                    previous.rename(output)
                raise
            published = True
        finally:
            if published or not previous.exists():
                try:
                    shutil.rmtree(staging)
                except OSError as err:
                    logger.warning("Cannot clean up generation directory %s: %s", staging, err)
            else:
                logger.error("Previous output retained at %s", previous)


def _render_payloads(model: model.Model, config_: GeneratorConfig) -> None:
    payload_cache = cache.Cache()
    selected_payloads = {
        order: [
            payload
            for payload in payload_functions[order]
            if payload.name in config_.payloads or len(config_.payloads) == 0
        ]
        for order in sorted(payload_functions)
    }

    for order in selected_payloads:
        executor = futures.ThreadPoolExecutor()

        def render_payload_for_order(payload: PayloadDefinition) -> Exception | None:
            return asyncio.run(render_payload(payload, model, payload_cache, _config=config_))

        results = executor.map(render_payload_for_order, selected_payloads[order])
        executor.shutdown()
        errors = [_result for _result in results if _result]
        if errors:
            raise RenderError()


def register_payload(
    template: Path | str, /, *, order: int = 1
) -> Callable[[PayloadFunction], PayloadFunction]:
    """Register payload.

    Parameters
    ----------
    template : Path | str
        template parameter value.
    order : int
        order parameter value.

    Returns
    -------
    Callable[[PayloadFunction], PayloadFunction]
        Computed return value.

    Raises
    ------
    PayloadRegisteredMultipleTimesError
        Raised when validation or runtime execution fails."""

    def register_payload(func: PayloadFunction) -> PayloadFunction:
        func_name = _get_function_name(func)
        logger.debug(f"Registering payload {func.__module__}:{func_name}")

        if func.__name__ in [  # type: ignore
            payload.name for payloads in payload_functions.values() for payload in payloads
        ]:
            raise errors.PayloadRegisteredMultipleTimesError(func_name)

        if order not in payload_functions:
            payload_functions[order] = []

        payload_functions[order].append(
            PayloadDefinition(
                name=func_name,
                _function=func,
                template_path=template if isinstance(template, Path) else Path(template),
                order=order,
            )
        )
        return func

    return register_payload


async def render_payload(
    payload: PayloadDefinition,
    /,
    model: model.Model,
    cache: cache.Cache,
    *,
    _config: GeneratorConfig,
) -> Exception | None:
    """Render payload.

    Parameters
    ----------
    payload : 'PayloadDefinition'
        payload parameter value.
    model : model.Model
        model parameter value.
    cache : cache.Cache
        cache parameter value.

    Returns
    -------
    Exception | None
        Computed return value.

    Raises
    ------
    Exception
        Raised when validation or runtime execution fails."""
    logger.debug(f"Render payload: {payload.name}")

    try:
        payloads: Sequence[IPayload] = payload._function(model, cache)
    except Exception as err:
        file_path, func_name, line_no, summary = errors.extract_details(err)
        logger.error(
            "payload '%s' threw errors during payload creation in '%s' at line %s: %s",
            payload.name,
            file_path,
            line_no,
            err,
            exc_info=err if logger.getEffectiveLevel() <= logging.INFO else None,
        )
        return err

    template_loader = jinja2.FileSystemLoader([_config.template_path, config.solution_folder_path])
    template_env = jinja2.Environment(loader=template_loader, undefined=jinja2.StrictUndefined)
    template_path = _config.target.sourcePath / payload.template_path

    try:
        template = template_env.get_template(template_path.as_posix())
    except jinja2.TemplateNotFound as err:
        logger.error(f"{payload.name}: {err}")
        return err
    except jinja2.TemplateSyntaxError as err:
        file_path, func_name, line_no, _ = errors.extract_details(err)
        logger.error(
            "Template '%s' contains errors at line %s: %s",
            file_path,
            line_no,
            err,
        )
        return err

    coros = [
        render_template(
            payload.name, _p.get_data(), template, _p.get_output_path(), _config=_config
        )
        for _p in payloads
    ]
    results = [
        result
        for result in await asyncio.gather(*coros, return_exceptions=True)
        if result is not None
    ]

    for result in results:
        if isinstance(result, errors.Datam8ValidationError):
            raise result
    if results:
        return Exception(results)

    logger.info(f"Rendered template {payload.template_path} from payload {payload.name}")
    return None


async def render_template(
    payload_name: str,
    /,
    data: object,
    template: jinja2.Template,
    output_path: Path,
    *,
    _config: GeneratorConfig,
) -> None | Exception:
    """Render template.

    Parameters
    ----------
    payload_name : str
        payload_name parameter value.
    data : object
        data parameter value.
    template : jinja2.Template
        template parameter value.
    output_path : Path
        output_path parameter value.

    Returns
    -------
    None | Exception
        Computed return value."""
    output_root = _config.output_path.resolve()
    requested = _config.output_path / output_path
    _output_path = _resolve_payload_path(requested, output_root)
    if _config.staging_path is not None:
        lexical = absolute_path(requested)
        lexical_root = absolute_path(_config.output_path)
        relative = (
            lexical.relative_to(lexical_root)
            if lexical.is_relative_to(lexical_root)
            else _output_path.relative_to(output_root)
        )
        _output_path = _resolve_payload_path(
            _config.staging_path / relative, _config.staging_path.resolve()
        )
    logger.debug(f"[{payload_name}] Write output {template.filename} -> {_output_path}")

    try:
        output = template.render(data=data)
    except Exception as err:
        file_name, _, line_no, _ = errors.extract_details(err)
        logger.error(
            "Template '%s' threw error during rendering at line %s: %s",
            Path(file_name).relative_to(config.solution_folder_path),
            line_no,
            err,
        )
        return err

    if not _output_path.exists():
        os.makedirs(_output_path.parent, exist_ok=True)

    with open(_output_path, "w", encoding="utf-8") as file:
        file.write(output)

    return None


def _resolve_payload_path(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise errors.Datam8ValidationError(message=f"Payload output is outside {root}: {path}")
    return resolved


@dataclasses.dataclass
class PayloadDefinition:
    name: str
    _function: PayloadFunction
    template_path: Path
    order: int


@dataclasses.dataclass
class BasePayload:
    data: object
    output_path: Path

    def get_data(self) -> object:
        return self.data

    def get_output_path(self) -> Path:
        return self.output_path


@dataclasses.dataclass
class GeneratorConfig:
    target: GeneratorTarget
    payloads: Sequence[str]
    generate_all: bool
    clean_output: bool
    staging_path: Path | None = None

    @property
    def module_path(self) -> Path:
        return config.solution_folder_path / self.target.sourcePath / "__modules"

    @property
    def template_path(self) -> Path:
        return config.solution_folder_path / self.target.sourcePath

    @property
    def output_path(self) -> Path:
        return config.solution_folder_path / self.target.outputPath


class GenerateStatus(Enum):
    SUCCESS = 0
    FAILURE = 1


class GenerateResult(Protocol):
    status: GenerateStatus
    target: str | None
    output_path: str | None = None
    message: str | None = None


class IPayload(Protocol):
    def get_data(self) -> object: ...
    def get_output_path(self) -> Path: ...


class RenderError(Exception):
    def __init__(self):
        super().__init__("Error during payload rendering")
