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

"""Local model operations shared by individual CLI commands and ordered batches."""

from __future__ import annotations

import copy
import json
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from datam8 import config, errors, factory, functions, source, utils
from datam8.model import EntityWrapper
from datam8.model.model import Model, class_from_type
from datam8.plugins.navigation import normalize_source_item
from datam8.utils.file_safety import (
    fingerprint,
    recover_model_save,
    replace_file,
    solution_lock,
    staged_file,
)
from datam8_model import base as b
from datam8_model import folder as f
from datam8_model import model as m
from datam8_model import solution as s


class Operation(BaseModel):
    """The same operation arguments are used by commands and batch input."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True)
    op: Literal[
        "create",
        "update",
        "delete",
        "clone",
        "rename",
        "move",
        "sources.import",
        "sources.refresh",
        "functions.create",
        "functions.update",
        "functions.delete",
        "functions.move",
        "secrets.set",
        "generate",
    ]
    locator: str | None = None
    at: list[str | int | dict[str, Any]] | None = None
    data: Any = None
    source_file: Annotated[str | None, Field(alias="sourceFile")] = None
    new_locator: Annotated[str | None, Field(alias="newLocator")] = None
    new_name: Annotated[str | None, Field(alias="newName")] = None
    data_source: Annotated[str | None, Field(alias="dataSource")] = None
    source_location: Annotated[str | None, Field(alias="sourceLocation")] = None
    mode: Literal["complete", "sources-only"] = "complete"
    step_no: Annotated[int | None, Field(alias="stepNo", ge=1)] = None
    name: str | None = None
    source_code: Annotated[str | None, Field(alias="sourceCode")] = None
    new_path: Annotated[str | None, Field(alias="newPath")] = None
    path: str | None = None
    value: str | None = None
    force: bool = False
    target: str | None = None
    payloads: list[str] = Field(default_factory=list)
    clean_output: Annotated[bool, Field(alias="cleanOutput")] = False
    lazy: bool = False

    @model_validator(mode="after")
    def check_arguments(self):
        required = {
            "create": {"locator", "data"},
            "update": {"locator", "data"},
            "delete": {"locator"},
            "clone": {"locator", "new_locator"},
            "rename": {"locator", "new_name"},
            "move": {"locator", "new_locator"},
            "sources.import": {"locator", "data_source", "source_location"},
            "sources.refresh": {"locator"},
            "functions.create": {"locator", "data", "source_code"},
            "functions.update": {"locator", "source_code"},
            "functions.delete": {"locator"},
            "functions.move": {"locator", "new_path"},
            "secrets.set": {"path", "value"},
            "generate": set(),
        }[self.op]
        optional = {
            "create": {"at", "source_file"},
            "update": {"at"},
            "delete": {"at"},
            "move": {"force"},
            "sources.refresh": {"mode"},
            "functions.update": {"step_no", "name"},
            "functions.delete": {"step_no", "name"},
            "functions.move": {"step_no", "name", "force"},
            "secrets.set": {"force"},
            "generate": {"target", "payloads", "clean_output", "lazy"},
        }.get(self.op, set())
        for field in required:
            if field not in self.model_fields_set or (
                field != "data" and getattr(self, field) is None
            ):
                raise ValueError(f"{self.op} requires {field}")
            value = getattr(self, field)
            if (
                field not in ("data", "value", "source_code")
                and isinstance(value, str)
                and not value.strip()
            ):
                raise ValueError(f"{field} cannot be empty")
        unexpected = self.model_fields_set - required - optional - {"op"}
        if unexpected:
            raise ValueError(
                f"Unsupported arguments for {self.op}: {', '.join(sorted(unexpected))}"
            )
        if self.at and self.source_file is not None:
            raise ValueError("sourceFile selects an entity collection, not a nested list")
        if self.op in {"functions.update", "functions.delete", "functions.move"}:
            if (self.step_no is None) == (self.name is None):
                raise ValueError("Provide exactly one of stepNo or name")
        for segment in self.at or []:
            if isinstance(segment, dict) and not segment:
                raise ValueError("A list selector must contain at least one key")
        return self


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operations: list[Operation]


async def update_solution_file(
    solution_path: Path, patch: Any, *, loaded_model: Model | None = None
) -> Model:
    """Load the candidate before replacing the solution descriptor."""
    if not isinstance(patch, dict) or not patch:
        raise errors.Datam8ValidationError(message="Solution update requires a non-empty object")
    if "schemaVersion" in patch or "schema_version" in patch:
        raise errors.Datam8ValidationError(message="schemaVersion is managed by migrations")

    from datam8 import parser

    with solution_lock(solution_path):
        recover_model_save(solution_path)
        if loaded_model is not None:
            loaded_model.check_files()
        original_content = solution_path.read_bytes()
        original_fingerprint = fingerprint(solution_path, original_content)
        _, original = parser.read_solution_file(solution_path, content=original_content)
        data = original | patch
        try:
            updated = s.Solution.model_validate(data)
        except ValidationError as err:
            raise errors.Datam8ValidationError(
                message="Invalid solution update",
                details=err.errors(include_input=False, include_url=False),
            ) from err
        for field, directory in (("basePath", updated.basePath), ("modelPath", updated.modelPath)):
            try:
                valid = config.resolve_solution_path(directory, root=solution_path.parent).is_dir()
            except (OSError, RuntimeError, ValueError):
                valid = False
            if not valid:
                raise errors.Datam8ValidationError(
                    message=f"{field} must point to an existing directory: {directory}",
                    details={"field": field, "path": str(directory)},
                )
        persisted = parser.dump_solution_settings(
            updated, data, exclude_unset=True, exclude_none=True
        )
        content = (json.dumps(persisted, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with staged_file(solution_path, content) as candidate:
            try:
                updated_model = await factory.load_model_from_descriptor(candidate)
            except (
                errors.ModelParseError,
                errors.EntityNotFoundError,
                errors.PropertiesNotResolvedError,
                ValidationError,
                ValueError,
            ) as err:
                raise errors.Datam8ValidationError(
                    message=f"Cannot load solution with the updated settings: {err}"
                ) from err
            replace_file(candidate, solution_path, expected={solution_path: original_fingerprint})
        updated_model.bind_descriptor(solution_path, content=content)
        return updated_model


def select_key(value: Any, segment: str | int | dict[str, Any]) -> str | int:
    if isinstance(segment, dict):
        if not isinstance(value, list):
            raise errors.Datam8ValidationError(message="A key selector requires a list")
        matches = [
            i
            for i, item in enumerate(value)
            if isinstance(item, dict)
            and all(k in item and cast(dict[str, Any], item)[k] == v for k, v in segment.items())
        ]
        if len(matches) != 1:
            raise errors.Datam8ValidationError(
                message=f"Selector must match exactly one item; found {len(matches)}",
                details={"selector": segment},
            )
        return matches[0]
    if isinstance(value, list) and isinstance(segment, int) and 0 <= segment < len(value):
        return segment
    if isinstance(value, dict) and isinstance(segment, str) and segment in value:
        return segment
    raise errors.Datam8NotFoundError(message=f"JSON path segment not found: {segment}")


def select(value: Any, at: list | None) -> Any:
    for segment in at or []:
        value = value[select_key(value, segment)]
    return value


def relative_file(path: Path, root: Path | None = None) -> str:
    return utils.relative_path(
        path.resolve(), (root or config.solution_folder_path).resolve()
    ).as_posix()


def schema_for(entity_type: str, at: list | None = None) -> dict:
    entity_class = class_from_type(b.EntityType(entity_type))
    schema = entity_class.model_json_schema(by_alias=True)
    definitions = schema.get("$defs", {})
    current = schema
    for field in at or []:
        while "$ref" in current:
            current = definitions[current["$ref"].rsplit("/", 1)[-1]]
        if "anyOf" in current:
            choices = [c for c in current["anyOf"] if c.get("type") != "null"]
            if len(choices) != 1:
                raise errors.Datam8ValidationError(message="Select a field before a schema union")
            current = choices[0]
            if "$ref" in current:
                current = definitions[current["$ref"].rsplit("/", 1)[-1]]
        if current.get("type") == "array":
            current = current["items"]
            if "$ref" in current:
                current = definitions[current["$ref"].rsplit("/", 1)[-1]]
        if not isinstance(field, str) or field not in current.get("properties", {}):
            raise errors.Datam8NotFoundError(message=f"Schema field not found: {field}")
        current = current["properties"][field]
    result = copy.deepcopy(current)
    needed = {}

    def references(node):
        if isinstance(node, dict):
            ref = node.get("$ref", "").removeprefix("#/$defs/")
            if ref in definitions and ref not in needed:
                needed[ref] = definitions[ref]
                references(definitions[ref])
            for key, child in node.items():
                if key != "$defs":
                    references(child)
        elif isinstance(node, list):
            for child in node:
                references(child)

    references(result)
    result.pop("$defs", None)
    if needed:
        result["$defs"] = needed
    return result


class ModelSession:
    def __init__(self, solution: Path | None = None, *, model: Model | None = None):
        if model is None:
            if solution is None:
                raise ValueError("A solution path or loaded model is required")
            config.set_solution(solution)
            config.lazy = True
            self.model = factory.create_model()
            factory._plugin_manager = None
        else:
            self.model = model

    def show(self, selector: str, by="locator", at=None, fields: str | None = None):
        from datam8 import opts

        wrapper = self.model.get_entity_by_selector(selector, by=opts.Selectors(by))
        data = select(wrapper.entity.model_dump(mode="json", by_alias=True, exclude_unset=True), at)
        if fields:
            if not isinstance(data, dict):
                raise errors.Datam8ValidationError(message="--fields requires an object")
            data = {key: data[key] for key in fields.split(",") if key in data}
        return {
            "item": {
                "locator": str(wrapper.locator),
                "sourceFile": relative_file(wrapper.source_file, self.model.solution_root),
                "data": data,
            }
        }

    def list(
        self, locator="modelEntities", fields=None, limit=100, offset=0, property_locator=None
    ):
        wrappers = (
            self.model.get_entities_by_property(property_locator, locator)
            if property_locator
            else self.model.get_entities(locator)
        )
        wrappers = sorted(wrappers, key=lambda w: str(w.locator))
        items = []
        for wrapper in wrappers[offset : offset + limit if limit else None]:
            row: dict[str, Any] = {
                "locator": str(wrapper.locator),
                "sourceFile": relative_file(wrapper.source_file, self.model.solution_root),
            }
            if hasattr(wrapper.entity, "id"):
                row["id"] = getattr(wrapper.entity, "id")
            if fields:
                data = wrapper.entity.model_dump(mode="json", by_alias=True, exclude_unset=True)
                row.update({key: data[key] for key in fields.split(",") if key in data})
            items.append(row)
        return {"count": len(wrappers), "offset": offset, "items": items}

    def persist(
        self,
        files=(),
        *,
        locator: str | None = None,
        delete_source: Path | None = None,
        create_source: tuple[Path, bytes] | None = None,
    ) -> dict[str, Any]:
        wrappers = (
            self.model.get_entities(locator)
            if locator is not None
            else self.model.get_entity_iterator()
        )
        changed, deleted, paths = [], [], set()
        for wrapper in wrappers:
            if wrapper.has_changed:
                changed.append(str(wrapper.locator))
            if wrapper.is_deleted:
                deleted.append(str(wrapper.locator))
            if wrapper.has_changed or wrapper.is_deleted:
                paths.add(relative_file(wrapper.source_file, self.model.solution_root))
        paths.update(relative_file(p, self.model.solution_root) for p in files)
        self.model.save(locator, delete_source=delete_source, create_source=create_source)
        if delete_source is not None and not delete_source.exists():
            paths.add(relative_file(delete_source, self.model.solution_root))
        factory._plugin_manager = None
        return {
            "changed": sorted(changed),
            "deleted": sorted(deleted),
            "files": sorted(paths),
        }

    def execute(self, operation: Operation) -> dict:
        op = operation
        created = None
        locator = cast(str, op.locator)
        if op.op not in ("secrets.set", "generate"):
            assert locator is not None
        if op.op.startswith("functions."):
            return self.function_operation(op)
        if op.op == "sources.import":
            assert op.data_source is not None and op.source_location is not None
            self.require_new(locator)
            created = source.import_from_source(
                op.data_source, op.source_location, locator, model=self.model
            )
        elif op.op == "sources.refresh":
            wrapper, diff = source.compare_entity_with_source(
                locator, model=self.model, mode=op.mode
            )
            if diff:
                self.model.modelEntities[wrapper.locator].apply_patch(
                    wrapper.entity.model_dump(), replace_extra_fields=True
                )
        elif op.op == "secrets.set":
            from datam8.secrets import SecretResolver

            assert op.path is not None and op.value is not None
            SecretResolver().set_secret(op.path, op.value, force=op.force)
            return {"path": op.path, "stored": True}
        elif op.op == "generate":
            from datam8 import generate, opts

            if not op.lazy:
                self.model.resolve()
            generate.payload_functions.clear()
            target = op.target or self.model.get_generator_default_target().name
            try:
                generate.generate_output(
                    self.model,
                    target=target or opts.default_target,
                    payloads=op.payloads,
                    clean_output=op.clean_output,
                    generate_all=False,
                )
            except SystemExit as exc:
                raise RuntimeError("Generation failed; see stderr") from exc
            return {
                "target": target,
                "outputPath": self.model.get_generator_target(target).outputPath.as_posix(),
            }
        elif op.at:
            wrapper = self.model.get_entity_by_locator(locator)
            original = wrapper.entity.model_dump(mode="json", by_alias=True, exclude_unset=True)
            data = copy.deepcopy(original)
            if op.op == "create":
                parent = select(data, op.at[:-1])
                field = op.at[-1]
                if (
                    isinstance(parent, dict)
                    and isinstance(field, str)
                    and parent.get(field) is None
                ):
                    parent[field] = []
                target = select(data, op.at)
                if not isinstance(target, list):
                    raise errors.Datam8ValidationError(message="create --at requires a list")
                target.append(op.data)
            else:
                parent = select(data, op.at[:-1])
                key = select_key(parent, op.at[-1])
                if op.op == "delete":
                    del parent[key]
                elif isinstance(parent[key], dict) and isinstance(op.data, dict):
                    parent[key].update(op.data)
                else:
                    parent[key] = op.data
            self.update_wrapper(wrapper, original, data)
        elif op.op == "create":
            self.require_new(locator)
            if not isinstance(op.data, dict):
                raise errors.Datam8ValidationError(message="Entity creation requires a JSON object")
            created = self.model.add_entity(
                locator, copy.deepcopy(op.data), source_file=op.source_file
            )
        elif op.op == "update":
            if not isinstance(op.data, dict):
                raise errors.Datam8ValidationError(message="Entity update requires a JSON object")
            wrapper = self.model.get_entity_by_locator(locator)
            original = wrapper.entity.model_dump(mode="json", by_alias=True, exclude_unset=True)
            self.update_wrapper(wrapper, original, {**original, **op.data})
        elif op.op == "delete":
            self.model.delete_entities(locator)
        elif op.op == "clone":
            assert op.new_locator is not None
            self.require_new(op.new_locator)
            created = self.model.clone_entity(locator, op.new_locator)
        elif op.op == "rename":
            assert op.new_name is not None
            self.model.rename_entity(locator, op.new_name)
        elif op.op == "move":
            assert op.new_locator is not None
            self.model.move_entities(locator, op.new_locator, force=op.force)
        result = self.persist()
        if created is not None and isinstance(created.entity, (m.ModelEntity, f.Folder)):
            result["item"] = {"locator": str(created.locator), "id": created.entity.id}
        return result

    def require_new(self, locator):
        if self.model.has_locator(locator):
            raise errors.Datam8ValidationError(message=f"Entity already exists: {locator}")

    def update_wrapper(self, wrapper, original, data):
        for field in ("id", "name", "path", "property"):
            if original.get(field) != data.get(field) and field in original:
                raise errors.Datam8ValidationError(
                    message=f"Use rename/move to change entity identity field: {field}"
                )
        validated = type(wrapper.entity).model_validate(data)
        wrapper.apply_patch(validated.model_dump(), replace_extra_fields=True)
        wrapper.resolved = False
        self.model.resolve_wrapper(wrapper)

    def source_info(self, action, data_source, location=None, limit=10):
        plugin = factory.get_plugin_for_data_source(data_source, model=self.model)
        if action == "capabilities":
            return {"item": plugin.get_source_capabilities()}
        if action == "test-connection":
            result = plugin.test_connection()
            if isinstance(result, Exception):
                raise result
            return {"item": {"connected": True}}
        if action == "list":
            items = [
                normalize_source_item(row, location)
                for row in plugin.list_source(location).to_dicts()
            ]
            return {"count": len(items), "items": items}
        if action == "preview":
            assert location is not None
            if not plugin.get_source_capabilities().get("previewData", False):
                raise errors.Datam8ValidationError(message="Source does not support preview")
            frame = next(
                plugin.preview_data(location, limit=limit).collect_batches(chunk_size=limit), None
            )
            items = [] if frame is None else frame.head(limit).to_dicts()
            return {"count": len(items), "items": items}
        if action == "metadata":
            assert location is not None
            metadata = plugin.get_table_metadata(location)
            items = [field.model_dump(mode="json") for field in metadata.iter_source_fields()]
            return {
                "count": len(items),
                "items": items,
                "object": metadata.source_object.model_dump(mode="json"),
                "sourceLocation": location,
                "sourceOverride": metadata.source_object.sourceOverride,
            }
        if action == "import-description":
            assert location is not None
            definitions = plugin.get_sources(location)
            entity = (
                None
                if definitions is None
                else source.read_from_data_source(
                    data_source, location, model=self.model, source_definitions=definitions
                )
            )
            return {
                "item": None
                if entity is None
                else entity.model_dump(mode="json", exclude_unset=True)
            }
        raise ValueError(f"Unknown source action: {action}")

    def compare(self, locator, mode: Literal["complete", "sources-only"] = "complete"):
        wrapper, diff = source.compare_entity_with_source(locator, model=self.model, mode=mode)
        return {
            "item": {
                "locator": str(wrapper.locator),
                "hasChanges": bool(diff),
                "diff": json.loads(diff.to_json()),
            }
        }

    def function_source(self, wrapper, transformation):
        if transformation.kind != m.TransformationKind.FUNCTION or transformation.function is None:
            raise errors.Datam8ValidationError(message="Transformation is not function-backed")
        return functions._build_source_file_path(wrapper, transformation)

    def find_function(self, wrapper, step_no=None, name=None):
        if not isinstance(wrapper.entity, m.ModelEntity):
            raise errors.Datam8ValidationError(message="Functions require a model entity")
        matches = [
            t
            for t in wrapper.entity.transformations
            if (t.stepNo == step_no if step_no is not None else t.name == name)
        ]
        if not matches:
            raise errors.Datam8NotFoundError(
                message="Function selector must identify exactly one transformation"
            )
        if len(matches) > 1:
            raise errors.Datam8ValidationError(message="Function selector is ambiguous")
        return matches[0]

    def function_operation(self, op: Operation):
        assert op.locator is not None
        wrapper = self.model.get_entity_by_locator(op.locator)
        if not isinstance(wrapper.entity, m.ModelEntity):
            raise errors.Datam8ValidationError(message="Functions require a model entity")
        wrapper = cast(EntityWrapper[m.ModelEntity], wrapper)
        if op.op in ("functions.create", "functions.delete") and any(
            item.is_deleted and item.entity.id == wrapper.entity.id
            for item in self.model.modelEntities.values()
        ):
            raise errors.Datam8Error(
                code="conflict", message="Save the entity move before editing its functions."
            )
        original, was_changed = wrapper.entity, wrapper.has_changed
        if op.op == "functions.create":
            assert op.source_code is not None
            transformation = m.ModelTransformation.model_validate(op.data)
            same_step = [
                (index, item)
                for index, item in enumerate(wrapper.entity.transformations)
                if item.stepNo == transformation.stepNo
            ]
            same_name = [
                item for item in wrapper.entity.transformations if item.name == transformation.name
            ]
            replace_index = None
            if same_step or same_name:
                if (
                    len(same_step) == 1
                    and same_step[0][1].name == transformation.name
                    and same_step[0][1].kind != m.TransformationKind.FUNCTION
                    and same_name == [same_step[0][1]]
                ):
                    replace_index = same_step[0][0]
                else:
                    raise errors.Datam8ValidationError(
                        message="Transformation stepNo or name already exists"
                    )
            path = self.function_source(wrapper, transformation)
            assert transformation.function is not None
            name = transformation.function.source
            if (
                PureWindowsPath(name).drive
                or name.startswith(("/", "\\"))
                or path.suffix.lower() != ".py"
                or Path(name).suffix.lower() != ".py"
            ):
                raise errors.Datam8ValidationError(
                    message="New function sources require a relative .py path."
                )
            self.model.require_managed_function_path(path)
            if path.exists() or path in wrapper._function_moves:
                raise FileExistsError("Function source already exists")
            data = wrapper.entity.model_dump(mode="json")
            if replace_index is None:
                data["transformations"].append(transformation.model_dump(mode="json"))
            else:
                data["transformations"][replace_index] = transformation.model_dump(mode="json")
            validated = m.ModelEntity.model_validate(data)
            try:
                wrapper.apply_patch(validated.model_dump(), replace_extra_fields=True)
                return self.persist(
                    [path], locator=op.locator, create_source=(path, op.source_code.encode("utf-8"))
                )
            except Exception:
                wrapper.entity, wrapper._changed = original, was_changed
                raise
        transformation = self.find_function(wrapper, op.step_no, op.name)
        path = self.function_source(wrapper, transformation)
        if op.op == "functions.update":
            assert op.source_code is not None
            key = op.step_no if op.step_no is not None else op.name
            assert key is not None
            written = self.model.update_function(wrapper, key, op.source_code)
            return {
                "changed": [],
                "deleted": [],
                "files": [relative_file(written, self.model.solution_root)],
            }
        if op.op == "functions.move":
            assert op.new_path is not None
            destination = functions.move_destination(wrapper, transformation, op.new_path)
            if path == destination:
                return {"changed": [], "deleted": [], "files": []}
            previous = wrapper.model_copy(deep=True)
            try:
                self.model.stage_function_move(
                    wrapper,
                    transformation,
                    path,
                    destination,
                    directory=wrapper.source_file.parent.resolve(),
                    force=op.force,
                )
                return self.persist([path, destination], locator=op.locator)
            except Exception:
                wrapper.entity, wrapper._changed = previous.entity, was_changed
                wrapper._function_moves = previous._function_moves
                raise
        if path.exists() and not path.is_file():
            raise errors.Datam8ValidationError(message="Function source is not a file")
        original_source = wrapper._function_moves.get(path, path)
        if not self.model.is_local_function_path(wrapper, original_source):
            original_source = None
        remaining = [t for t in wrapper.entity.transformations if t is not transformation]
        try:
            wrapper.update(transformations=remaining)
            return self.persist(locator=op.locator, delete_source=original_source)
        except Exception:
            wrapper.entity, wrapper._changed = original, was_changed
            raise
