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

from collections.abc import Iterator, Sequence
from copy import copy
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from threading import Lock
from typing import Annotated, Any, cast, overload

from pydantic import ConfigDict, Field, ValidationError

from datam8 import config, errors, functions, logging, opts, utils
from datam8.utils.file_safety import (
    FileIdentity,
    Fingerprint,
    atomic_write,
    check_fingerprints,
    file_identity,
    fingerprint,
    model_save_files,
    require_recovered_save,
    solution_lock,
)
from datam8.utils.ids import generate_entity_id, validate_entity_id
from datam8_model import attribute as a
from datam8_model import base as b
from datam8_model import data_product as dp
from datam8_model import data_source as ds
from datam8_model import data_type as dt
from datam8_model import folder as f
from datam8_model import model as m
from datam8_model import property as p
from datam8_model import solution as s
from datam8_model import zone as z

from . import entity_wrapper as ew
from .entity_wrapper import EntityRepository, EntityWrapper, EntityWrapperVariant
from .locator import ROOT_LOCATOR, Locator, LocatorOrString, _ensure_locator

logger = logging.getLogger(__name__)

MODEL_DUMP_OPTIONS: dict[str, Any] = {
    "indent": 2,
    "exclude_defaults": True,
    "exclude_none": True,
}

def class_from_type(_type: b.EntityType) -> type[b.BaseEntityType]:
    match _type:
        case b.EntityType.PROPERTIES:
            _class = p.Property
        case b.EntityType.PROPERTY_VALUES:
            _class = p.PropertyValue
        case b.EntityType.ZONES:
            _class = z.Zone
        case b.EntityType.MODEL_ENTITIES:
            _class = m.ModelEntity
        case b.EntityType.FOLDERS:
            _class = f.Folder
        case b.EntityType.DATA_TYPES:
            _class = dt.DataTypeDefinition
        case b.EntityType.DATA_SOURCES:
            _class = ds.DataSource
        case b.EntityType.DATA_SOURCE_TYPES:
            _class = ds.DataSourceType
        case b.EntityType.DATA_PRODUCTS:
            _class = dp.DataProduct
        case b.EntityType.DATA_MODULES:
            _class = dp.DataModule
        case b.EntityType.ATTRIBUTE_TYPES:
            _class = a.AttributeType

    return _class


class PropertyReference(p.PropertyReference):
    """
    Sub-class of `datam8.property.PropertyReference` for actual use with the
    generator offering further functionality.
    """

    def __eq__(self, other: object) -> bool:
        if isinstance(other, p.PropertyReference):
            return self.property == other.property and self.value == other.value
        elif not isinstance(other, PropertyReference):
            return False

        return self.property == other.property and self.value == other.value

    def __hash__(self):
        return hash((self.property, self.value))

    @staticmethod
    def from_model_ref(ref: p.PropertyReference, /):
        """
        Converts a PropertyReference parsed from a json file into the
        internally used one.

        # Parameters
        ----------
        ref : `datam8_model.property.PropertyReference`
            Reference to a property value, directly parsed from the json files.
        """
        return PropertyReference(
            property=ref.property,
            value=ref.value,
        )


class Model:
    """
    The main class that all data from the datam8 solution will be stored in.

    It will also be the main interface for use in templates. Nothing else should
    be available there directly.
    """

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
    )
    solution: Annotated[s.Solution, Field(frozen=True)]
    properties: EntityRepository[p.Property]
    propertyValues: EntityRepository[p.PropertyValue]
    zones: EntityRepository[z.Zone]
    dataTypes: EntityRepository[dt.DataTypeDefinition]
    dataSources: EntityRepository[ds.DataSource]
    dataSourceTypes: EntityRepository[ds.DataSourceType]
    dataProducts: EntityRepository[dp.DataProduct]
    attributeTypes: EntityRepository[a.AttributeType]
    folders: EntityRepository[f.Folder]
    modelEntities: EntityRepository[m.ModelEntity]

    def __init__(
        self,
        solution: s.Solution,
        /,
        *,
        solution_settings: dict[str, Any] | None = None,
        **kwargs: EntityRepository[b.BaseEntityType],
    ):
        self.lock = Lock()
        self.solution = solution
        self.solution_settings = (
            solution_settings
            if solution_settings is not None
            else solution.model_dump(mode="json", by_alias=True)
        )

        for k, v in kwargs.items():
            v.model = self
            setattr(self, k, v)

        self._model_files: dict[Path, EntityFileRef] = {}
        """Internal dictionary to allow easy mapping of files and their entities"""
        self._fingerprints: dict[Path, Fingerprint] = {}
        self._persisted_functions: dict[Path, tuple[functions.SourceReference, ...]] = {}
        self.empty_base_collections: dict[Path, b.EntityType] = {}
        self._descriptor: Path | None = None
        self._reference_moves: set[Locator] = set()

        self.validate_entity_ids()
        self._used_entity_ids = {
            wrapper.entity.id
            for repo in (self.modelEntities, self.folders)
            for wrapper in repo.values()
        }

    def __getitem__(self, type_: str) -> EntityRepository[b.BaseEntityType]:
        return getattr(self, type_)

    def get_next_entity_id(self) -> int:
        return generate_entity_id(self._used_entity_ids)

    get_next_model_id = get_next_entity_id

    def validate_entity_ids(self) -> None:
        for entity_type, repo in (
            (b.EntityType.MODEL_ENTITIES, self.modelEntities),
            (b.EntityType.FOLDERS, self.folders),
        ):
            locators_by_id: dict[int, list[str]] = {}
            for wrapper in repo.values():
                if wrapper.is_deleted:
                    continue
                entity_id = wrapper.entity.id
                locator = str(wrapper.locator)
                validate_entity_id(entity_id, locator=locator)
                locators_by_id.setdefault(entity_id, []).append(locator)

            duplicates = {key: value for key, value in locators_by_id.items() if len(value) > 1}
            if duplicates:
                raise errors.Datam8ValidationError(
                    message=f"Duplicate IDs in {entity_type.value}: "
                    + "; ".join(f"{key}: {', '.join(value)}" for key, value in duplicates.items()),
                    details={"entityType": entity_type.value, "duplicates": duplicates},
                )

    def init_file_references(self) -> None:
        self._model_files = {}

        for _wrapper in self.get_entity_iterator():
            if _wrapper.source_file not in self._model_files:
                self._model_files[_wrapper.source_file] = EntityFileRef(
                    _type=b.EntityType(_wrapper.locator.entityType), file_path=_wrapper.source_file
                )

            self._model_files[_wrapper.source_file].locators.append(_wrapper.locator)

        self._persisted_functions = {
            wrapper.source_file: functions.references(wrapper.source_file, wrapper.entity)
            for wrapper in self.modelEntities.values()
        }
        for group in self._persisted_functions.values():
            for ref in group:
                path = ref.resolve()
                if path not in self._fingerprints:
                    self._fingerprints[path] = fingerprint(path, resolved=True)

    def track_function_references(self, wrapper: EntityWrapper[Any]) -> None:
        """Snapshot new sources without accepting external edits to known files."""
        if not isinstance(wrapper.entity, m.ModelEntity):
            return
        for path in functions.source_paths(wrapper):
            if path not in self._fingerprints and path not in wrapper._function_moves:
                self._fingerprints[path] = fingerprint(path)

    def update_file_reference(
        self, *, _type: b.EntityType, file_path: Path, locators: list[Locator] | None = None
    ) -> None:
        if file_path not in self._model_files:
            logger.debug(f"Adding new file ref for {file_path}")
            self._model_files[file_path] = EntityFileRef(_type, file_path)

        if locators is not None and len(locators) > 0:
            logger.debug(f"Adding {locators} to {file_path}")
            self._model_files[file_path].locators.extend(locators)

    def resolve_wrapper[T: b.BaseEntityType](
        self, wrapper: EntityWrapper[T], /
    ) -> EntityWrapper[T]:
        """
        Recursively lookup concrete property value objects and write them to
        `EntityWrapper.properties`

        Parameters
        ----------
        model : `model.Model`
            The DataM8 model to lookup up the property values. This normally is the same
            model as the one this EntityWrapper resides in, but could also be a separate model.

        Returns
        -------
        `EntityWrapper[T]`
            The resolved entity itself.
        """
        if wrapper.resolved:
            logger.warning(
                "Tried resolving an already resolved entity, this should not be done"
                f" - {wrapper.locator}"
            )
            return wrapper

        if not hasattr(wrapper.entity, "properties"):
            wrapper.resolved = True
            return wrapper

        property_references: list[p.PropertyReference] = list(
            getattr(wrapper.entity, "properties") or []
        )
        property_references += [
            pr
            for pr in self.get_inherited_property_references(wrapper)
            # NOTE: properties set on the entity itself takes precedene to
            # inherited properties
            if pr not in property_references
        ]

        if len(property_references) > 0:
            self._resolve_properties(wrapper, property_references)

        wrapper.resolved = True

        logger.info("Resolved %s", str(wrapper.locator))

        return wrapper

    def resolve(self) -> None:
        "Resolve all entities by iterating over them."
        for wrapper in self.get_entity_iterator():
            if not wrapper.resolved:
                self.resolve_wrapper(wrapper)  # pyright: ignore[reportArgumentType]

    def get_inherited_property_references[T: b.BaseEntityType](
        self, wrapper: EntityWrapper[T], /
    ) -> list[p.PropertyReference]:
        """
        Get a distinct list of properties of parent Entities (most likely foldres).

        Returns
        -------
        `list[PropertyReference]`
            A list of PropertyReference of parent locators. They are not yet resolved recursively.
        """
        parent_properties: list[p.PropertyReference] = []

        for parent in wrapper.locator.parents:
            if parent not in self.folders:
                continue

            parent_folder = self.folders[parent].entity

            if not parent_folder.properties:
                continue

            parent_properties.extend(
                iter([pr for pr in parent_folder.properties if pr not in parent_properties])
            )

        # in case the entity is a model also get the zones properties
        if wrapper.locator.entityType == b.EntityType.MODEL_ENTITIES.value:
            zone = self.get_zone_for_entity(cast(EntityWrapper[m.ModelEntity], wrapper))
            if not zone.resolved:
                self.resolve_wrapper(zone)

            if zone.entity.properties is not None:
                parent_properties.extend(
                    iter([pr for pr in zone.entity.properties if pr not in parent_properties])
                )

        return parent_properties

    def _resolve_properties[T: b.BaseEntityType](
        self, wrapper: EntityWrapper[T], /, properties: Sequence[p.PropertyReference]
    ) -> None:
        """
        Recursively resolve properties assigned to this entity, directly or indirectly via
        folders.

        Parent property references are currently only being resolved for modelEntities.

        Parameters
        ----------
        model : `model.model`
            The DataM8 model to lookup up the property values. This normally is the same
            model as the one this EntityWrapper resides in, but could technically be a
            separate model.
        properties : `Sequence[PropertyReference]`
            PropertyReferences that should be looked up recursively.
        """
        if len(properties) == 0:
            return

        converted_properties = [PropertyReference.from_model_ref(pr) for pr in properties]

        logger.debug(
            "%s - %s",
            wrapper.locator,
            [f"{p.property}:{p.value}" for p in converted_properties],
        )

        for ref in converted_properties:
            property_value = self.propertyValues.get(f"{ref.property}/{ref.value}")
            wrapper._properties[property_value.locator] = property_value.entity

            # NOTE: break recursion
            if property_value.entity.properties:
                self._resolve_properties(wrapper, property_value.entity.properties)

    def get_entity_iterator(self) -> Iterator[EntityWrapperVariant]:
        """Iterates over all (including deleted) entities currently registered in this model"""
        for entity_type in b.EntityType:
            logger.log(5, f"Iterating... {entity_type}")

            for _, wrapper in self[entity_type.value].items():
                logger.log(5, "Iterating... %s", wrapper.locator)
                yield wrapper  # type: ignore[ty:invalid-yield]

    def get_generator_target(self, name: str, /) -> s.GeneratorTarget:
        if name == opts.default_target:
            return self.get_generator_default_target()

        for target in self.solution.generatorTargets:
            if target.name == name:
                return target

        raise utils.create_error(errors.InvalidGeneratorTargetError(name))

    def get_generator_default_target(self) -> s.GeneratorTarget:
        default_targets = list(filter(lambda t: t.isDefault, self.solution.generatorTargets))

        match len(default_targets):
            case 0:
                raise Exception("No default target defined")
            case 1:
                return default_targets.pop()
            case _:
                raise Exception("Multiple default targets defined")

    def get_entity(
        self, name: str, /, entity_type: b.EntityType
    ) -> EntityWrapper[b.BaseEntityType]:
        locator = Locator.from_path(f"{entity_type.value}/{name}")
        entity = self[entity_type.value].get(locator)

        if not entity.resolved:
            self.resolve_wrapper(entity)

        return entity

    def get_zone_for_entity(
        self, wrapper: EntityWrapper[m.ModelEntity], /
    ) -> EntityWrapper[z.Zone]:
        if len(wrapper.locator.folders) == 0:
            raise utils.create_error(errors.InvalidLocatorError(str(wrapper.locator)))

        try:
            zone = self.zones.get_where(
                lambda w: (w.entity.localFolderName or w.entity.name) == wrapper.locator.folders[0]
            )
        except Exception as err:
            raise utils.create_error(f"No Zone found for '{wrapper.locator}'") from err

        return zone

    def get_data_module(self, name: str, /, data_product: str) -> dp.DataModule:
        """Get a data module for a data  product by name."""
        # TODO: split data module up from data product and fill `self.dataModules`
        for data_module in self.dataProducts[data_product].entity.dataModules:
            if data_module.name == name:
                return data_module

        raise errors.EntityNotFoundError(f"dataModule {data_product}:{name}")

    def has_locator(self, locator: Locator | str, /) -> bool:
        locator_ = _ensure_locator(locator)
        return locator_ in self[locator_.entityType]

    def __contains__(self, locator: LocatorOrString, /) -> bool:
        return self.has_locator(locator)

    def get_entity_by_locator(self, locator: str | Locator, /) -> EntityWrapperVariant:
        """
        Retrieve a single entity by its locator.

        This is implemented as a directly dictionary key lookup, and will fail if
        the entity / locator does not exist.

        Parameters
        ----------
        locator : `str` or `Locator`
            The locator of the entity to retrieve.

        Returns
        -------
        `EntityWrapper`
            Of an unknown entity type. Needs to be type hinted manually if required.
        """
        locator = _ensure_locator(locator)
        wrapper = self[locator.entityType].get(locator)

        if wrapper.is_deleted:
            raise utils.create_error(Exception("Entity has been deleted"))

        return wrapper  # type: ignore

    def get_base_path_for_entity_type(self, _type: b.EntityType, /) -> Path:
        # TODO: probably not the best to have this hardcoded for folders, as in theory it could be
        # helpful to organize property values or similar in folders two, which would not work
        # using this function
        match _type:
            case b.EntityType.MODEL_ENTITIES | b.EntityType.FOLDERS:
                base_file_path = self.model_roots[1]
            case _:
                base_file_path = self.model_roots[0]

        return base_file_path

    @overload
    def add_entity(
        self,
        locator: Locator | str,
        /,
        content: dict[str, Any],
        *,
        source_file: str | Path | None = None,
    ) -> EntityWrapper[b.BaseEntityType]: ...

    @overload
    def add_entity[T: b.BaseEntityType](
        self, locator: Locator | str, /, content: T, *, source_file: str | Path | None = None
    ) -> EntityWrapper[T]: ...

    def add_entity[T: b.BaseEntityType](
        self,
        locator: Locator | str,
        /,
        content: dict[str, Any] | T,
        *,
        source_file: str | Path | None = None,
    ) -> EntityWrapper[T]:
        _locator = _ensure_locator(locator)
        _type = b.EntityType(_locator.entityType)

        assert _locator.entityName is not None, (
            "Only locators for entities should be provided to 'add_entity'"
        )
        base_file_path = self.get_base_path_for_entity_type(_type)
        source_file_path = Path(base_file_path, *_locator.folders, _locator.default_file_name())
        if _type == b.EntityType.FOLDERS:
            source_file_path = source_file_path.parent / _locator.entityName / source_file_path.name
        if source_file is not None:
            source_file_path = self._existing_base_target(_type, source_file)

        match content:
            case dict() as c:
                c["name"] = _locator.entityName
                if _type in (b.EntityType.MODEL_ENTITIES, b.EntityType.FOLDERS):
                    c["id"] = self.get_next_entity_id()
                if _type == b.EntityType.FOLDERS:
                    c["path"] = "/".join([*_locator.folders, _locator.entityName])
                new_entity = class_from_type(_type).from_dict(content)
            case (m.ModelEntity() | f.Folder()) as identified:
                new_entity = identified.model_copy(deep=True)
                new_entity.id = self.get_next_entity_id()
                new_entity.name = _locator.entityName
                if isinstance(new_entity, f.Folder):
                    new_entity.path = "/".join([*_locator.folders, _locator.entityName])
            case _ as rest:
                new_entity = rest

        try:
            new_wrapper: EntityWrapper[b.BaseEntityType] = EntityWrapper(
                locator=_locator,
                source_file=source_file_path,
                entity=new_entity,
            )
            new_wrapper._changed = True
            self.resolve_wrapper(new_wrapper)
        except ValidationError as err:
            raise utils.create_error(err)

        self.track_function_references(new_wrapper)
        self[_type.value].add(_locator, new_wrapper)
        self.update_file_reference(
            _type=_type, file_path=source_file_path, locators=[new_wrapper.locator]
        )

        return cast(EntityWrapper[T], new_wrapper)

    def _existing_base_target(self, _type: b.EntityType, source_file: str | Path) -> Path:
        """Validate explicit collection placement before mutating model state."""
        if _type in (b.EntityType.MODEL_ENTITIES, b.EntityType.FOLDERS, b.EntityType.DATA_MODULES):
            raise errors.Datam8ValidationError(
                message="sourceFile requires a Base collection type."
            )
        base = self.model_roots[0]
        requested = Path(source_file)
        target = next(
            (
                path.resolve()
                for path in base.rglob("*.json")
                if requested in (path, utils.relative_path(path, self.solution_root))
            ),
            None,
        )
        if (
            target is None
            or not target.is_relative_to(base)
            or target.suffix.lower() != ".json"
            or not target.is_file()
        ):
            raise errors.Datam8ValidationError(
                message="sourceFile must select an existing JSON file inside the Base directory."
            )
        try:
            collection = b.BaseEntities.from_json_file(target)
        except ValueError as exc:
            raise errors.Datam8ValidationError(
                message="Invalid sourceFile collection JSON."
            ) from exc
        if collection.root.type != _type.value:
            raise errors.Datam8ValidationError(message="sourceFile has a different entity type.")
        return target

    def clone_entity(
        self,
        locator: Locator | str,
        /,
        new_locator: Locator | str,
    ) -> EntityWrapper[b.BaseEntityType]:
        to_clone = _ensure_locator(locator)
        new_locator = _ensure_locator(new_locator)

        if to_clone.entityType != new_locator.entityType:
            raise utils.create_error(
                Exception(
                    "The entity type of both locators need to be the same when cloning an entity"
                )
            )

        cloned_entity: dict[str, Any] = (
            self.get_entity_by_locator(to_clone).entity.model_copy().model_dump()
        )
        new_wrapper = self.add_entity(new_locator, cloned_entity)

        return new_wrapper

    def delete_entities(self, locator: Locator | str, /) -> list[Locator]:
        search_locator = _ensure_locator(locator)
        to_delete = [
            w.locator
            for w in self[search_locator.entityType].get_many_where(ew.locator_in(search_locator))
        ]

        # also remove folders
        folder_search_locator = search_locator.clone_as(b.EntityType.FOLDERS)
        to_delete.extend(
            wrapper.locator
            for wrapper in self.folders.get_many_where(ew.locator_in(folder_search_locator))
        )

        if len(to_delete) == 0:
            raise utils.create_error(errors.InvalidLocatorError(str(locator)))

        for loc in to_delete:
            self.delete_entity(loc)

        return to_delete

    def delete_entity(self, locator: Locator, /) -> None:
        if locator.entityName is None:
            raise utils.create_error("When deleting an entity, the locator must point to an entity")

        repo = self[locator.entityType]
        if locator not in repo:
            raise ValueError(f"Tried to delete a non-existing entity: {locator}")

        repo[locator]._deleted = True

    def move_entities(
        self, _from: Locator | str, /, _to: Locator | str, force: bool = False
    ) -> list[EntityWrapperVariant]:
        """
        Move one or more entities from one locator into another.
        """
        from_locator = _ensure_locator(_from)
        to_locator = _ensure_locator(_to)

        if from_locator == to_locator:
            return []

        new_wrappers: list[EntityWrapperVariant] = []

        with self.lock:
            match [from_locator.entityName, to_locator.entityName]:
                case None, None:

                    def build_new_locator(
                        loc: Locator, from_: Locator = from_locator, to: Locator = to_locator
                    ) -> Locator:
                        """when moving "folders" built up a relative path on top of the target path"""
                        relative_path = loc.relative_to(from_)
                        new_locator_path = Path(str(to)) / relative_path
                        return Locator.from_path(new_locator_path)

                    # Include the source folder itself and all descendants.
                    folder_from = from_locator.clone_as(b.EntityType.FOLDERS)
                    folder_to = to_locator.clone_as(b.EntityType.FOLDERS)
                    moves = [
                        (cast(EntityWrapperVariant, wrapper), build_new_locator(wrapper.locator))
                        for wrapper in self[from_locator.entityType].values()
                        if not wrapper.is_deleted and wrapper.locator in from_locator
                    ] + [
                        (wrapper, build_new_locator(wrapper.locator, folder_from, folder_to))
                        for wrapper in self.folders.values()
                        if not wrapper.is_deleted
                        and Path(str(wrapper.locator)).is_relative_to(str(folder_from))
                    ]
                    prepared = [
                        (wrapper, self._prepare_entity_move(wrapper, target, force=force))
                        for wrapper, target in moves
                    ]
                    self._validate_entity_moves(prepared, force=force)
                    self._apply_entity_moves(prepared, force=force)
                    new_wrappers = [target for _, target in prepared]

                case str() as name, None:
                    # moving a single entity into a folder
                    new_locator = to_locator.clone()
                    new_locator.entityName = name
                    new_wrappers = [self.move_entity(from_locator, new_locator, force=force)]

                case str(), str():
                    # move a single entity to a specific new loator, could also be a rename
                    new_wrappers = [self.move_entity(from_locator, to_locator, force=force)]

                case None, str():
                    raise ValueError("Cannot move multiple entities to the same target locator")

                case _:
                    assert False, "Unreachable"

        logger.debug("%s entities have been moved to %s", len(new_wrappers), str(to_locator))

        return new_wrappers

    def move_entity(
        self, _from: Locator, /, _to: Locator, *, force: bool = False
    ) -> EntityWrapperVariant:
        """
        Move a specific entity to a new locator or into a different folder. This will only move a
        single entity.
        """
        if _from.entityName is None:
            raise utils.create_error(
                Exception(
                    "When moving an entity a locator pointing to a single entity must be used"
                )
            )

        original = cast(EntityWrapperVariant, self[_from.entityType][_from])
        moved = self._prepare_entity_move(original, _to, force=force)
        prepared = [(original, moved)]
        self._validate_entity_moves(prepared, force=force)
        self._apply_entity_moves(prepared, force=force)
        return moved

    def _prepare_entity_move(
        self, from_wrapper: EntityWrapperVariant, _to: Locator, *, force: bool
    ) -> EntityWrapperVariant:
        _from = from_wrapper.locator
        new_locator = _to.clone()
        new_locator.entityType = _from.entityType
        new_locator.entityName = _to.entityName or _from.entityName

        if self.has_locator(new_locator):
            raise errors.Datam8Error(
                code="conflict", message=f"Target of entity move already exists: {new_locator}"
            )

        # built the new source file path
        _type = b.EntityType(_from.entityType)

        new_source_file_parts = [
            self.get_base_path_for_entity_type(_type),
            *_to.folders,
            new_locator.default_file_name(),
        ]

        # in case of folders add the folder name itself before the actual filename, which is just
        # .properties.json. otherwise it would add the folder to the parent folder of the target
        # locator
        if _type == b.EntityType.FOLDERS:
            assert _to.entityName is not None, (
                "This function moves a single entity, the name cannot be None"
            )
            new_source_file_parts.insert(-1, _to.entityName)

        new_source_file = Path(*new_source_file_parts)
        # The final Property Value locator folder identifies its property, not a disk folder.
        source_folders = (
            _from.folders[:-1] if _type == b.EntityType.PROPERTY_VALUES else _from.folders
        )
        target_folders = _to.folders[:-1] if _type == b.EntityType.PROPERTY_VALUES else _to.folders
        if (
            _type not in (b.EntityType.MODEL_ENTITIES, b.EntityType.FOLDERS)
            and source_folders == target_folders
        ):
            new_source_file = from_wrapper.source_file
        if not any(new_source_file.resolve().is_relative_to(root) for root in self.model_roots):
            raise errors.Datam8ValidationError(
                message=f"Entity move is outside the configured model and base paths: {new_source_file}"
            )

        # clone the original wrapper and reset the locator, source file etc.
        to_wrapper = from_wrapper.model_copy(deep=True)

        if isinstance(to_wrapper.entity, m.ModelEntity):
            functions.stage_entity_functions(
                cast(EntityWrapper[m.ModelEntity], to_wrapper),
                new_source_file.parent.resolve(),
                check_destination=self.require_managed_function_path,
                force=force,
            )

        to_wrapper.reset(new_locator, source_file=new_source_file)
        to_wrapper._changed = True

        return to_wrapper

    def _validate_entity_moves(
        self, moves: Sequence[tuple[EntityWrapperVariant, EntityWrapperVariant]], *, force: bool
    ) -> None:
        source_locators = {original.locator for original, _ in moves}
        destinations: set[Locator] = set()
        metadata_targets: set[Path] = set()
        function_targets: dict[FileIdentity, Path] = {}
        retained_sources: set[FileIdentity] = set()
        targets = {target for _, moved in moves for target in moved._function_moves}
        if targets:
            for wrapper in self.modelEntities.values():
                if wrapper.locator in source_locators or wrapper.is_deleted:
                    continue
                for path in functions.source_paths(wrapper, targets=targets):
                    identity = file_identity(path)
                    retained_sources.add(identity)
                    if (source := wrapper._function_moves.get(path)) is not None:
                        function_targets[identity] = source

        for original, moved in moves:
            if moved.locator in source_locators or moved.locator in destinations:
                raise errors.Datam8Error(
                    code="conflict", message=f"Entity move overlaps another entity: {moved.locator}"
                )
            destinations.add(moved.locator)
            if isinstance(moved.entity, (m.ModelEntity, f.Folder)):
                path = moved.source_file.resolve()
                if file_identity(path) == file_identity(original.source_file.resolve()):
                    raise errors.Datam8Error(
                        code="conflict",
                        message=f"Source and destination refer to the same metadata file: {path}",
                    )
                if (
                    path in metadata_targets
                    or any(parent.is_file() for parent in path.parents)
                    or (
                        path.exists()
                        and (
                            not force
                            or self._fingerprints.get(moved.source_file.absolute()) is None
                        )
                    )
                ):
                    raise FileExistsError(f"Target metadata file already exists: {path}")
                metadata_targets.add(path)
            if isinstance(moved.entity, m.ModelEntity):
                for target, source in functions.pending_moves(
                    cast(EntityWrapper[m.ModelEntity], moved)
                ):
                    identity = file_identity(target)
                    if function_targets.setdefault(identity, source) != source or (
                        identity in retained_sources and target.exists()
                    ):
                        raise FileExistsError(f"Several functions move to the same file: {target}")

    def _apply_entity_moves(
        self, moves: Sequence[tuple[EntityWrapperVariant, EntityWrapperVariant]], *, force: bool
    ) -> None:
        if force:
            fingerprints = {
                path: fingerprint(path)
                for _, moved in moves
                for path in moved._function_moves
                if path not in self._fingerprints
            }
            self._fingerprints.update(fingerprints)
        for original, moved in moves:
            source, target = original.locator, moved.locator
            _type = b.EntityType(source.entityType)
            self[source.entityType][target] = cast(EntityWrapper[b.BaseEntityType], moved)
            original._deleted = True
            self.update_file_reference(_type=_type, file_path=moved.source_file, locators=[target])
            if original.source_file == moved.source_file:
                self._model_files[moved.source_file].renamed_locators[source] = target
            logger.info("Moved %s to %s", source, target)

        # Rewrite references only after all deep copies have replaced their originals.
        for original, moved in moves:
            source, target = original.locator, moved.locator
            if b.EntityType(source.entityType) in (
                b.EntityType.PROPERTIES,
                b.EntityType.PROPERTY_VALUES,
                b.EntityType.ATTRIBUTE_TYPES,
                b.EntityType.DATA_TYPES,
                b.EntityType.DATA_SOURCE_TYPES,
                b.EntityType.DATA_SOURCES,
            ):
                self._reference_moves.update((source, target))
                for wrapper in self.get_entity_iterator():
                    if not wrapper.is_deleted and wrapper.update_references(source, target):
                        self._reference_moves.add(wrapper.locator)

    def rename_entity(self, locator: LocatorOrString, /, new_name: str) -> EntityWrapperVariant:
        source_locator = _ensure_locator(locator)
        target_locator = source_locator.clone()
        target_locator.entityName = new_name

        if source_locator.entityType == b.EntityType.PROPERTIES.value:
            property_values = [
                wrapper
                for wrapper in self.propertyValues.values()
                if not wrapper.is_deleted and wrapper.entity.property == source_locator.entityName
            ]
            if property_values:
                with self.lock:
                    property_wrapper = cast(EntityWrapperVariant, self[source_locator.entityType][source_locator])
                    moves: list[tuple[EntityWrapperVariant, EntityWrapperVariant]] = [
                        (
                            property_wrapper,
                            self._prepare_entity_move(property_wrapper, target_locator, force=False),
                        )
                    ]
                    for wrapper in property_values:
                        value_locator = wrapper.locator.clone()
                        value_locator.folders = [*value_locator.folders[:-1], new_name]
                        moves.append(
                            (wrapper, self._prepare_entity_move(wrapper, value_locator, force=False))
                        )
                    self._validate_entity_moves(moves, force=False)
                    self._apply_entity_moves(moves, force=False)
                    return moves[0][1]

        moved_wrapper = self.move_entity(source_locator, target_locator)
        return moved_wrapper

    def get_entities_by_property(
        self,
        property_locator: str | Locator,
        /,
        model_locator: str | Locator = "modelEntities/",
    ) -> list[EntityWrapperVariant]:
        locator = _ensure_locator(property_locator)
        if locator.entityName is None or locator.entityType not in [
            b.EntityType.PROPERTIES.value,
            b.EntityType.PROPERTY_VALUES.value,
        ]:
            raise utils.create_error(errors.InvalidLocatorError(str(locator)))

        property_value = self.propertyValues.get(locator)

        results = [
            wrapper
            for wrapper in self.get_entities(model_locator)
            if property_value.locator in wrapper.properties
        ]

        return results

    def get_entity_by_selector(
        self, selector: str, /, *, by: opts.Selectors
    ) -> EntityWrapperVariant:
        match by:
            case opts.Selectors.NAME:
                for wrapper in self.modelEntities.values():
                    if wrapper.entity.name == selector:
                        return wrapper
                raise errors.EntityNotFoundError(selector)
            case opts.Selectors.ID:
                try:
                    id = int(selector)
                except ValueError as err:
                    raise utils.create_error(
                        ValueError(f"Model ID '{selector}' is not a valid number")
                    ) from err
                return self.modelEntities.get_by_id(id)
            case opts.Selectors.LOCATOR:
                return self.get_entity_by_locator(selector)
            case _:
                raise NotImplementedError(f"by {by}")

    def get_all_entities(self) -> list[EntityWrapperVariant]:
        return list(self.get_entity_iterator())

    def get_entities(self, search_locator: str | Locator, /) -> list[EntityWrapperVariant]:
        """
        Retrieve a list of EntityWrappers that are hierarchically underneath the
        given locator.

        Parameters
        ----------
        search_locator : `str` or `Locator`
            The parent locator to search for entities.

        Returns
        -------
        `list[EntityWrapper]`
            Since the entityType is not known beforehand type hints for the
            entities are not available automatically and need to be added manually.
        """
        search_locator = _ensure_locator(search_locator)

        if search_locator == ROOT_LOCATOR:
            return self.get_all_entities()

        child_locators = self.get_child_locators(search_locator)

        if len(child_locators) == 0:
            return []

        entity_repository = self[search_locator.entityType]
        entities = [
            entity_repository[_loc]
            if entity_repository[_loc].resolved
            else self.resolve_wrapper(entity_repository[_loc])
            for _loc in child_locators
        ]

        return entities  # type: ignore

    def get_child_locators(self, search_locator: str | Locator, /) -> list[Locator]:
        """
        Retrieve all enties located underneath the given locator, works for all
        items not only model entities.

        Only locators to actual entities are return, no "intermediate" locators point to folders.

        Parameters
        ----------
        search_locator : `str` or `Locator`
            The locator used for searching. It itself is not included in the results.

        Returns
        -------
        `list[Locator]`
            Since the entityType is not known beforehand type hints for the
            entities are not available automatically and need to be added manually.
        """
        search_locator = _ensure_locator(search_locator)
        found_wrappers = self[search_locator.entityType].get_many(search_locator)
        found_locators = [wrapper.locator for wrapper in found_wrappers]

        return found_locators

    def bind_descriptor(self, path: Path, *, content: bytes | None = None) -> None:
        if self._descriptor is not None:
            self._fingerprints.pop(self._descriptor, None)
        self._descriptor = path.absolute()
        self._fingerprints[self._descriptor] = fingerprint(path, content)

    def check_files(self, paths: Sequence[Path] = (), *, absent: Path | None = None) -> None:
        expected = {}
        if self._descriptor is not None:
            expected.update(
                (path.absolute(), self._fingerprints.get(path.absolute()))
                for path in [self._descriptor, *paths]
            )
        if absent is not None:
            expected[absent.absolute()] = None
        check_fingerprints(expected)

    def stage_function_move(
        self,
        wrapper: EntityWrapper[m.ModelEntity],
        transformation: m.ModelTransformation,
        source: Path,
        destination: Path,
        *,
        directory: Path,
        force: bool,
    ) -> None:
        if source != destination:
            self.require_managed_function_path(destination)
            identity = file_identity(destination)
            targets = {destination}
            if identity == file_identity(source) or any(
                identity == ref.identity(targets)
                for owner in self.modelEntities.values()
                if not owner.is_deleted
                for ref in functions.references(
                    owner.source_file, owner.entity, exclude=transformation
                )
            ):
                raise errors.Datam8Error(
                    code="conflict",
                    message=f"The destination is already a function source: {destination}",
                )
        functions.stage_function_move(
            wrapper, transformation, source, destination, directory=directory, force=force
        )
        if (
            force
            and destination in wrapper._function_moves
            and destination not in self._fingerprints
        ):
            self._fingerprints[destination] = fingerprint(destination)

    def update_function(
        self, wrapper: EntityWrapper[m.ModelEntity], selector: int | str, content: str
    ) -> Path:
        if wrapper.is_deleted or not any(item is wrapper for item in self.modelEntities.values()):
            raise errors.Datam8ValidationError(
                message="Function updates require a wrapper from the selected model."
            )
        descriptor, _ = self._save_paths()
        with solution_lock(descriptor):
            require_recovered_save(descriptor)
            transformation = functions.find_transformation(wrapper, selector)
            path = functions._build_source_file_path(wrapper, transformation)
            identity = file_identity(path)
            if any(
                identity in (file_identity(target), file_identity(source))
                for owner in self.modelEntities.values()
                if not owner.is_deleted and owner._function_moves
                for target, source in functions.pending_moves(owner)
            ):
                raise errors.Datam8Error(
                    code="conflict",
                    message="Save the pending function move before updating its source code.",
                )
            if any(
                w.is_deleted and w.entity.id == wrapper.entity.id
                for w in self.modelEntities.values()
            ):
                raise errors.Datam8Error(
                    code="conflict",
                    message="Save the pending entity move before updating its function source code.",
                )
            self.require_managed_function_path(path)
            self.check_files([wrapper.source_file, path])
            if not path.is_file():
                raise FileNotFoundError(path)
            data = content.encode("utf-8")
            atomic_write(path, data)
            self._fingerprints[path] = fingerprint(path, data)
        return path

    @property
    def solution_root(self) -> Path:
        return (
            self._descriptor.parent
            if self._descriptor is not None
            else config.solution_folder_path.resolve()
        )

    @property
    def model_roots(self) -> tuple[Path, Path]:
        return (
            config.resolve_solution_path(self.solution.basePath, root=self.solution_root),
            config.resolve_solution_path(self.solution.modelPath, root=self.solution_root),
        )

    def _managed_function_path(self, path: Path) -> bool:
        return (
            path.suffix.lower() not in {".json", ".dm8s"}
            and path != self._save_paths()[0].resolve()
            and any(path.is_relative_to(root) for root in self.model_roots)
        )

    def require_managed_function_path(self, path: Path) -> None:
        if not self._managed_function_path(path) or path.is_dir():
            raise errors.Datam8ValidationError(
                message=f"Function path must be a source file inside the configured model or base directory: {path}"
            )
        if any(parent.is_file() for parent in path.parents):
            raise FileExistsError(f"A file blocks the function path: {path}")

    def is_local_function_path(self, wrapper: EntityWrapper[m.ModelEntity], path: Path) -> bool:
        return path.is_relative_to(
            wrapper.source_file.parent.resolve()
        ) and self._managed_function_path(path)

    def _save_paths(self) -> tuple[Path, tuple[Path, Path]]:
        descriptor = self._descriptor or config.solution_path
        if self._descriptor is None and (
            descriptor.parent.resolve() != self.solution_root or not descriptor.is_file()
        ):
            # Library callers can construct a Model without a descriptor on disk.
            descriptor = self.solution_root / ".in-memory-model"
        return descriptor, self.model_roots

    def _persisted_references(self, file: Path) -> tuple[functions.SourceReference, ...]:
        # Always check content, even when timestamps or sizes happen to match. Never
        # refresh the loaded fingerprint here: a later save still needs to see conflicts.
        data = file.read_bytes()
        known = self._fingerprints.get(file)
        cached = self._persisted_functions.get(file)
        if cached is not None and known is not None and sha256(data).hexdigest() == known[1]:
            return cached
        return functions.references(file, m.ModelEntity.model_validate_json(data))

    def _retained_function_files(
        self, changed: set[Locator], deleted: set[Locator], model_root: Path, targets: set[Path]
    ) -> set[FileIdentity]:
        # Include unsaved edits as well as persisted references outside this save.
        # Deduplicate before resolving, so each link/fallback is checked just once.
        replaced: set[Path] = set()
        refs: set[functions.SourceReference] = set()
        retained: set[FileIdentity] = set()
        for wrapper in self.modelEntities.values():
            if wrapper.locator in changed or wrapper.locator in deleted:
                replaced.add(wrapper.source_file)
            if wrapper.is_deleted:
                continue
            if not wrapper._function_moves:
                refs.update(functions.references(wrapper.source_file, wrapper.entity))
                continue
            for path in functions.source_paths(wrapper, targets=targets):
                original = wrapper._function_moves.get(path)
                if original is not None:
                    if wrapper.locator in changed:
                        continue
                    retained.add(file_identity(original))
                retained.add(file_identity(path))

        for file in model_root.rglob("*.json"):
            if file.name != ".properties.json" and file not in replaced:
                refs.update(self._persisted_references(file))
        retained.update(ref.identity(targets) for ref in refs)
        return retained

    def patch_schema_entities(
        self, items: Sequence[tuple[str, dict[str, Any], int | None]], /
    ) -> None:
        """Apply schema-refresh metadata atomically to a clean model."""
        if any(w.has_changed or w.is_deleted for w in self.get_entity_iterator()):
            raise errors.Datam8Error(
                code="conflict", message="Save or discard pending model changes before applying a batch."
            )

        editable = {"attributes", "description", "properties", "sources"}
        seen: set[Locator] = set()
        changes: list[tuple[EntityWrapper[m.ModelEntity], dict[str, Any]]] = []
        for raw_locator, patch, expected_id in items:
            if not raw_locator.removeprefix("/").startswith("modelEntities/"):
                raise errors.Datam8ValidationError(
                    message=f"Expected a model entity locator: {raw_locator}"
                )
            locator = Locator.from_path(raw_locator)
            if locator.entityName is None or locator in seen:
                raise errors.Datam8ValidationError(
                    message=f"Expected a distinct model entity locator: {raw_locator}"
                )
            if not patch or patch.keys() - editable:
                raise errors.Datam8ValidationError(
                    message="Supply only attributes, description, properties or sources.",
                    details={"locator": raw_locator},
                )
            if locator not in self.modelEntities:
                raise errors.Datam8Error(
                    code="not_found", message=f"Entity was not found in model: {raw_locator}"
                )
            wrapper = self.modelEntities[locator]
            if expected_id is not None and wrapper.entity.id != expected_id:
                raise errors.Datam8Error(
                    code="conflict", message=f"Entity has changed identity: {raw_locator}"
                )
            seen.add(locator)
            changes.append((wrapper, patch))

        # apply_patch replaces rather than mutates the original entity. Keep the
        # originals for retries if validation, fingerprinting or the journal fails.
        original_entities = [
            (wrapper, wrapper.entity, wrapper.resolved, wrapper._properties)
            for wrapper, _ in changes
        ]
        original_fingerprints = self._fingerprints.copy()
        try:
            for wrapper, patch in changes:
                wrapper.apply_patch(patch)
                if "properties" in patch:
                    wrapper._properties = {}
                    wrapper.resolved = False
                    try:
                        self.resolve_wrapper(wrapper)
                    except Exception as error:
                        raise errors.Datam8ValidationError(
                            message=f"Cannot resolve property references at {wrapper.locator}."
                        ) from error
            self.save()
        except Exception:
            for wrapper, original, resolved, properties in original_entities:
                wrapper.entity = original
                wrapper.resolved = resolved
                wrapper._properties = properties
                wrapper._changed = False
            self._fingerprints = original_fingerprints
            raise

    def save(
        self,
        locator: str | None = None,
        /,
        *,
        delete_source: Path | None = None,
        create_source: tuple[Path, bytes] | None = None,
    ) -> None:
        # Keep file operations together with the affected metadata.
        self.validate_entity_ids()
        wrappers = self.get_entities(locator or ROOT_LOCATOR)
        changed_wrappers = [w for w in wrappers if w.has_changed and not w.is_deleted]
        deleted_wrappers = [w for w in wrappers if w.is_deleted]

        no_of_changes = len(changed_wrappers)
        no_of_deletions = len(deleted_wrappers)
        if no_of_changes == 0 and no_of_deletions == 0:
            logger.info("Nothing has changed")
            return

        if locator is not None:
            selected = {w.locator for w in wrappers}
            remaining = {
                w.entity.id: w.locator for w in self.modelEntities.values() if not w.is_deleted
            }
            if any(
                w.is_deleted
                and w.entity.id in remaining
                and (w.locator in selected) != (remaining[w.entity.id] in selected)
                for w in self.modelEntities.values()
            ):
                raise errors.Datam8Error(
                    code="conflict", message="Save the entire model to commit the entity move."
                )

        selected_changes = {w.locator for w in [*changed_wrappers, *deleted_wrappers]}
        rewrites_references = bool(selected_changes & self._reference_moves)
        if rewrites_references and not self._reference_moves <= selected_changes:
            raise errors.Datam8Error(
                code="conflict", message="Save the entire model to commit reference changes."
            )

        # Every registered wrapper points to its metadata file. Group by that
        # exact path (not a resolved path), so existing file references, including
        # collections and same-file renames, keep their original keys.
        file_to_wrappers: dict[Path, dict[str, list[EntityWrapperVariant]]] = {}
        for state, group in (("changed", changed_wrappers), ("deleted", deleted_wrappers)):
            for wrapper in group:
                path = wrapper.source_file
                file_to_wrappers.setdefault(path, {"changed": [], "deleted": []})[state].append(
                    wrapper
                )

        logger.info(
            "Saving %s changed files, with %s changed entities and %s deleted entities",
            len(file_to_wrappers.keys()),
            no_of_changes,
            no_of_deletions,
        )

        descriptor, roots = self._save_paths()
        with solution_lock(descriptor):
            require_recovered_save(descriptor)
            self.check_files(list(file_to_wrappers))
            if rewrites_references and self._descriptor is not None:
                on_disk = {p.absolute() for root in roots for p in root.rglob("*.json")}
                loaded = {
                    p
                    for p, known in self._fingerprints.items()
                    if known is not None
                    and p.suffix.lower() == ".json"
                    and any(p.is_relative_to(root) for root in roots)
                }
                self.check_files(list(on_disk | loaded))
            created = create_source[0] if create_source is not None else None
            moves, deleted_functions, move_sources = self._prepare_function_save(
                changed_wrappers, deleted_wrappers, roots[1], delete_source, created
            )
            self.check_files([*moves, *moves.values(), *deleted_functions], absent=created)
            for wrapper in changed_wrappers:
                self.track_function_references(wrapper)
            paths = [
                *file_to_wrappers,
                *moves,
                *deleted_functions,
                *move_sources,
            ]
            if created is not None:
                paths.append(created)
            with model_save_files(descriptor, paths, roots=roots):
                saved_refs, deleted_files = self._write_save_files(
                    file_to_wrappers, moves, create_source, deleted_functions
                )
                saved_fingerprints = {path.absolute(): fingerprint(path) for path in paths}

            self._fingerprints.update(saved_fingerprints)
            self._reference_moves.difference_update(selected_changes)
            self._model_files.update(saved_refs)
            for path, ref in saved_refs.items():
                if not ref.locators and path not in deleted_files and path.is_relative_to(roots[0]):
                    self.empty_base_collections[path] = ref._type
                else:
                    self.empty_base_collections.pop(path, None)
            for wrapper in changed_wrappers:
                if isinstance(wrapper.entity, m.ModelEntity):
                    self._persisted_functions[wrapper.source_file] = functions.references(
                        wrapper.source_file, wrapper.entity
                    )
                wrapper._function_moves.clear()
                wrapper._changed = False
            for wrapper in deleted_wrappers:
                self._persisted_functions.pop(wrapper.source_file, None)
                del self[wrapper.locator.entityType][wrapper.locator]

            self.cleanup_entity_file_references()

        self._cleanup_saved_directories(deleted_files, roots)

    def _prepare_function_save(
        self,
        changed_wrappers: Sequence[EntityWrapperVariant],
        deleted_wrappers: Sequence[EntityWrapperVariant],
        model_root: Path,
        delete_source: Path | None,
        created: Path | None,
    ) -> tuple[dict[Path, Path], set[Path], set[Path]]:
        # Check references against what will remain on disk after this save.
        moves: dict[Path, Path] = {}
        deleted_functions = {delete_source} if delete_source is not None else set()
        for wrapper in changed_wrappers:
            if isinstance(wrapper.entity, m.ModelEntity):
                for target, source in functions.pending_moves(
                    cast(EntityWrapper[m.ModelEntity], wrapper)
                ):
                    if moves.setdefault(target, source) != source:
                        raise errors.Datam8ValidationError(
                            message=f"Several functions move to the same file: {target}"
                        )
        for wrapper in deleted_wrappers:
            if isinstance(wrapper.entity, m.ModelEntity) and wrapper.source_file.is_file():
                for ref in self._persisted_references(wrapper.source_file):
                    path = ref.resolve()
                    if self.is_local_function_path(
                        cast(EntityWrapper[m.ModelEntity], wrapper), path
                    ):
                        deleted_functions.add(path)

        move_sources = {p for p in moves.values() if self._managed_function_path(p)}
        if moves or deleted_functions or created is not None:
            targets = set(moves)
            if created is not None:
                targets.add(created)
            retained_files = self._retained_function_files(
                {w.locator for w in changed_wrappers},
                {w.locator for w in deleted_wrappers},
                model_root,
                targets,
            )
            shared_targets = [
                path for path in moves if path.exists() and file_identity(path) in retained_files
            ]
            if shared_targets:
                raise errors.Datam8ValidationError(
                    message="Function move would overwrite a source that is still referenced.",
                    details={"files": sorted(str(path) for path in shared_targets)},
                )
            deleted_functions.update(move_sources)
            retained_files.update(map(file_identity, moves))
            deleted_functions = {
                path for path in deleted_functions if file_identity(path) not in retained_files
            }
        return moves, deleted_functions, move_sources

    def _write_save_files(
        self,
        file_to_wrappers: dict[Path, dict[str, list[EntityWrapperVariant]]],
        moves: dict[Path, Path],
        create_source: tuple[Path, bytes] | None,
        deleted_functions: set[Path],
    ) -> tuple[dict[Path, EntityFileRef], list[Path]]:
        # Read all move sources before replacing any target.
        saved_refs: dict[Path, EntityFileRef] = {}
        deleted_files: list[Path] = []
        sources = {
            path: (path.read_bytes(), S_IMODE(path.stat().st_mode)) for path in set(moves.values())
        }
        for target, source in moves.items():
            data, mode = sources[source]
            atomic_write(target, data, mode=mode)
        if create_source is not None:
            atomic_write(*create_source)
        for path, wrappers in file_to_wrappers.items():
            # Defer the changes to file references and dirty flags until the save commits.
            file_ref = copy(self._model_files[path])
            file_ref.renamed_locators = file_ref.renamed_locators.copy()
            if path.exists():
                if file_ref.update(wrappers=wrappers["changed"], deleted=wrappers["deleted"]):
                    deleted_files.append(path)
            else:
                file_ref.create(wrappers=wrappers["changed"])
            saved_refs[path] = file_ref

        for source in deleted_functions:
            if source.is_file():
                source.unlink()
                deleted_files.append(source)
        return saved_refs, deleted_files

    def _cleanup_saved_directories(
        self, deleted_files: Sequence[Path], roots: tuple[Path, Path]
    ) -> None:
        for path in sorted(deleted_files, key=lambda path: len(path.parts), reverse=True):
            try:
                directory = path.parent.resolve()
                root = max(
                    (root for root in roots if directory.is_relative_to(root)),
                    key=lambda root: len(root.parts),
                    default=None,
                )
                if root is not None and directory.is_dir():
                    utils.cleanup_directory(directory, root, preserve=roots)
            except OSError as err:
                logger.warning("Cannot clean up empty directories around %s: %s", path, err)

    def cleanup_entity_file_references(self) -> None:
        deleted_files: list[Path] = []

        for file_ref in self._model_files:
            if len(self._model_files[file_ref].locators) == 0:
                deleted_files.append(file_ref)

        for _file in deleted_files:
            del self._model_files[_file]

    def get_unsaved_entities(self) -> tuple[list[Locator], list[Locator]]:
        """Returns a list of changed and delete locators"""
        changed = [wrapper.locator for wrapper in self.get_entity_iterator() if wrapper.has_changed]
        deleted = [wrapper.locator for wrapper in self.get_entity_iterator() if wrapper.is_deleted]
        return changed, deleted


class EntityFileRef:
    def __init__(
        self, /, _type: b.EntityType, file_path: Path, locators: list[Locator] | None = None
    ) -> None:
        self._type: b.EntityType = _type
        self.file_path: Path = file_path
        self.locators: list[Locator] = locators or []
        self.renamed_locators: dict[Locator, Locator] = {}

    def __repr__(self) -> str:
        return f"EntityFileRef({self._type} file={self.file_path})"

    def create(self, *, wrappers: list[EntityWrapperVariant]) -> None:
        logger.debug(f"Trying to create {self.file_path} with %s entities ", len(wrappers))

        if len(wrappers) == 0:
            return

        entities = [wrapper.entity for wrapper in wrappers]
        _model = None

        match self._type:
            case b.EntityType.MODEL_ENTITIES:
                # model entities are special, since those files only contain a single entry
                if len(entities) != 1:
                    raise utils.create_error(
                        Exception(
                            "Only one wrapper to update allowed when updating single model file"
                        )
                    )
                _model = entities[0]
            case b.EntityType.FOLDERS:
                _class = b.Folders
            case b.EntityType.PROPERTIES:
                _class = b.Properties
            case b.EntityType.PROPERTY_VALUES:
                _class = b.PropertyValues
            case b.EntityType.ZONES:
                _class = b.Zones
            case b.EntityType.DATA_TYPES:
                _class = b.DataTypes
            case b.EntityType.DATA_SOURCE_TYPES:
                _class = b.DataSourceTypes
            case b.EntityType.DATA_PRODUCTS:
                _class = b.DataProducts
            case b.EntityType.DATA_MODULES:
                _class = b.DataModules
            case b.EntityType.ATTRIBUTE_TYPES:
                _class = b.AttributeTypes
            case b.EntityType.DATA_SOURCES:
                _class = b.DataSources
            case _:
                raise utils.create_error(NotImplementedError(self._type.value))

        # one of both is always defined
        _model = _model or _class.from_dict(  # pyright: ignore [reportPossiblyUnboundVariable]
            {"type": self._type.value, self._type.value: entities},
        )

        if self.file_path.exists():
            raise FileExistsError(self.file_path)
        atomic_write(self.file_path, (_model.model_dump_json(**MODEL_DUMP_OPTIONS) + "\n").encode())

    def delete(self, *, wrappers: list[EntityWrapperVariant]) -> bool:
        return self.update(wrappers=[], deleted=wrappers)

    def update(
        self, *, wrappers: list[EntityWrapperVariant], deleted: Sequence[EntityWrapperVariant] = ()
    ) -> bool:
        """Apply changes and deletions together. Return whether the file was removed."""
        if not wrappers and not deleted:
            return False

        logger.debug(f"Trying to update {self.file_path} with %s entities", len(wrappers))

        # reverse the dictionary for easier access
        renamed_locators = {new: old for old, new in self.renamed_locators.items()}

        match self._type:
            case b.EntityType.MODEL_ENTITIES:
                if wrappers and deleted:
                    raise errors.Datam8Error(
                        code="conflict",
                        message=f"Cannot update and delete the same model file: {self.file_path}",
                    )
                if len(wrappers) > 1 or len(deleted) > 1:
                    raise utils.create_error(
                        "Only one wrapper to update allowed when updating single model file"
                    )
                if deleted:
                    self.file_path.unlink(missing_ok=True)
                    self.locators = []
                    return True
                current_content = wrappers[0].entity
            case _:
                current_content = b.BaseEntities.from_json_file(self.file_path)
                entities: list[b.BaseEntityType] = getattr(current_content.root, self._type.value)

                for wrapper in wrappers:
                    entity_exists = False
                    original_locator = wrapper.locator
                    while original_locator in renamed_locators:
                        original_locator = renamed_locators[original_locator]

                    for idx, existing_entity in enumerate(entities):
                        if existing_entity.name == original_locator.entityName and (
                            not isinstance(existing_entity, p.PropertyValue)
                            or existing_entity.property == original_locator.folders[-1]
                        ):
                            entities[idx] = wrapper.entity
                            entity_exists = True

                    # entity does not exist, so we add it to the file
                    if not entity_exists:
                        entities.append(wrapper.entity)

                if deleted:
                    entities = self._remove_entities(entities, deleted)

                try:
                    setattr(current_content.root, self._type.value, entities)
                except ValidationError as error:
                    validation_errors = error.errors()
                    error_context = (
                        validation_errors[0].get("ctx") or {} if len(validation_errors) == 1 else {}
                    )
                    if (
                        not entities
                        and len(validation_errors) == 1
                        and validation_errors[0]["type"] == "too_short"
                        and validation_errors[0]["loc"] == (self._type.value,)
                        and error_context.get("actual_length") == 0
                        and error_context.get("min_length", 0) > 0
                    ):
                        self.file_path.unlink(missing_ok=True)
                        return True
                    raise

        suffix = "" if deleted else "\n"
        atomic_write(
            self.file_path,
            (current_content.model_dump_json(**MODEL_DUMP_OPTIONS) + suffix).encode(),
        )
        logger.info("Saved %s entities to %s", len(wrappers), self.file_path)
        return False

    def _remove_entities(
        self, entities: list[b.BaseEntityType], deleted: Sequence[EntityWrapperVariant]
    ) -> list[b.BaseEntityType]:
        # A renamed row stays in the file under its new locator.
        def key(entity: b.BaseEntityType | m.ModelEntity):
            return (
                (entity.property, entity.name)
                if isinstance(entity, p.PropertyValue)
                else entity.name
            )

        removed = {key(w.entity) for w in deleted if w.locator not in self.renamed_locators}
        kept = [entity for entity in entities if key(entity) not in removed]
        obsolete = {w.locator for w in deleted}
        self.locators = [locator for locator in self.locators if locator not in obsolete]
        assert len(self.locators) == len(kept)
        for locator in obsolete:
            self.renamed_locators.pop(locator, None)
        return kept
