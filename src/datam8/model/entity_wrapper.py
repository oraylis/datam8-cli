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

import inspect
from collections.abc import Callable, Generator, Iterable
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from datam8 import errors, logging, utils
from datam8.utils.ids import validate_entity_id
from datam8_model import attribute as a
from datam8_model import base as b
from datam8_model import data_product as dp
from datam8_model import data_source as ds
from datam8_model import data_type as dt
from datam8_model import folder as f
from datam8_model import model as m
from datam8_model import property as p
from datam8_model import zone as z

from .locator import Locator, LocatorOrString, _ensure_locator

logger = logging.getLogger(__name__)

__all__ = [
    # functions
    "_ensure_string",
    # types
    "BaseEntityDict",
    "EntityDict",
    "EntityWrapperVariant",
    # classes
    "EntityRepository",
    "EntityWrapper",
    "PropertyReference",
    # protocols
    "IModel",
]

type BaseEntityDict[T: b.BaseEntityType] = dict[b.EntityType, list[T]]
type EntityDict[T: b.BaseEntityType] = dict[Locator, EntityWrapper[T]]
type EntityWrapperVariant = (
    EntityWrapper[a.AttributeType]
    | EntityWrapper[dp.DataProduct]
    | EntityWrapper[dp.DataModule]
    | EntityWrapper[ds.DataSource]
    | EntityWrapper[ds.DataSourceType]
    | EntityWrapper[dt.DataTypeDefinition]
    | EntityWrapper[f.Folder]
    | EntityWrapper[m.ModelEntity]
    | EntityWrapper[p.Property]
    | EntityWrapper[p.PropertyValue]
    | EntityWrapper[z.Zone]
)


def _ensure_string(locator: LocatorOrString) -> str:
    if isinstance(locator, str):
        return locator
    return locator.without_type()


def _update_properties(
    obj: BaseModel,
    compare_func: Callable[[PropertyReference], bool],
    set_func: Callable[[PropertyReference], None],
) -> bool:
    """
    Internal function to walk through all attributes of a BaseModel and update properties with the
    provided functions.

    Returns
    -------
    true
        if a property was changed
    false
        if no property was changed
    """
    has_changed = False
    if properties := getattr(obj, "properties", []):
        for prop in properties:
            if compare_func(prop):
                set_func(prop)
                has_changed = True

    for attr in obj.__dict__.values():
        if isinstance(attr, BaseModel):
            if _update_properties(attr, compare_func, set_func):
                has_changed = True
        if isinstance(attr, list):
            item_checks = [
                _update_properties(item, compare_func, set_func)
                for item in attr
                if isinstance(item, BaseModel)
            ]
            if any(item_checks):
                has_changed = True
    return has_changed


def locator_in[T: b.BaseEntityType](
    iter: Iterable[Locator] | Locator,
) -> Callable[[EntityWrapper[T]], bool]:
    def inner(wrapper: EntityWrapper[T]) -> bool:
        return wrapper.locator in iter

    return inner


def id_equals[T: b.BaseEntityType](id: int) -> Callable[[EntityWrapper[T]], bool]:
    def filter_on_id(wrapper: EntityWrapper[T]):
        assert hasattr(wrapper.entity, "id"), (
            f"EntityType '{wrapper.locator.entityType}' does not provide an id"
        )
        return not wrapper.is_deleted and wrapper.entity.id == id

    return filter_on_id


def name_equals[T: b.BaseEntityType](name: str) -> Callable[[EntityWrapper[T]], bool]:
    def filter_on_name(wrapper: EntityWrapper[T]) -> bool:
        return wrapper.entity.name == name

    return filter_on_name


class EntityRepository[T: b.BaseEntityType]:
    """
    `EntityRepository`

    Notes
    -----
    Prefer using locators for lookups since it will be faster

    Examples
    --------
    Create a repository by instantiating it with a dictionary of EntityWrappers

    >>> repository = EntityRepository[ModelEntity]({...})

    Use it retrieve entities. Most methods throw errors if the entity does not exist.

    >>> repository.get("Sales/Other/Order") # get entity by locator (with or without type)
    ... repository.get_by_name("Order") # get by name, will return the first found

    The repository supports common dictionary syntax.

    >>> wrapper = repository["modelEntities/Sales/Other/Order"]
    ... repository["modelEntities/Sales/Other/Order2"] = wrapper
    ... del repository["modelEntities/Sales/Other/Order2"]
    """

    def __init__(
        self,
        items: dict[Locator, EntityWrapper[T]] | None = None,
        /,
        entity_type: str | None = None,
        model: IModel | None = None,
    ) -> None:
        self.__entities: dict[Locator, EntityWrapper[T]] = items or {}
        "Internal dictionary containing a mapping of locators and wrappers"
        self.__entity_type: str | None = entity_type
        "An optional entity type that will be prefixed if a locator without an entity type is requested"
        self.__model: IModel | None = model
        "A DataM8 Model that allows to resolve EntityWrappers"
        self.lock = Lock()
        "Mutex"

    @property
    def model(self) -> IModel:
        assert self.__model is not None, "Model on repository must be set before usage"
        return self.__model

    @model.setter
    def model(self, val: IModel) -> None:
        assert self.__model is None, "Model on repository can only be set ones"
        self.__model = val

    def __ensure_locator(self, locator: LocatorOrString) -> Locator:
        match [locator, self.__entity_type]:
            case [Locator() as loc, _]:
                return loc
            case [str() as loc, str() as pre] if not loc.startswith(pre):
                return _ensure_locator(f"{pre}/{loc}")
            case [str() as loc, _]:
                return _ensure_locator(loc)
            case _:
                raise utils.create_error(
                    f"Invalid combination {locator}:{self.__entity_type}. This should not happen and indicates a bug"
                )

    def get(self, locator: LocatorOrString, /) -> EntityWrapper[T]:
        locator_ = self.__ensure_locator(locator)

        if locator_ not in self:
            raise utils.create_error(errors.EntityNotFoundError(entity=str(locator)))

        # TODO: this is kind of unsafe running without a lock, as in theorey an entity could get
        # deleted while resolving... but it is not possible to simply lock as this results in a
        # deadlock as multiple repositories can be depended on each other. Need some other solution
        # later on.
        if not self.__entities[locator_].resolved:
            return self.model.resolve_wrapper(self.__entities[locator_])
        else:
            return self.__entities[locator_]

    def get_where(self, filter_: Callable[[EntityWrapper[T]], bool], /) -> EntityWrapper[T]:
        wrappers = self.get_many_where(filter_)

        if len(wrappers) > 1:
            logger.error(inspect.getsource(filter_))
            raise utils.create_error("More than one entity found for filter.")

        if len(wrappers) < 1:
            logger.error(inspect.getsource(filter_))
            raise utils.create_error("No entity found for filter")

        return wrappers.pop()

    def get_by_id(self, id: int, /) -> EntityWrapper[T]:
        try:
            return self.get_where(id_equals(id))
        except Exception as err:
            raise utils.create_error(f"No entity found for id: '{id}'") from err

    def get_by_name(self, name: str, /) -> EntityWrapper[T]:
        try:
            return self.get_where(name_equals(name))
        except Exception as err:
            raise utils.create_error(f"No entity found for name: '{name}'") from err

    def get_many_where(
        self, filter_: Callable[[EntityWrapper[T]], bool], /, locator: LocatorOrString | None = None
    ) -> list[EntityWrapper[T]]:
        iter = filter(filter_, self.__entities.values())
        wrappers: list[EntityWrapper[T]] = []

        with self.lock:
            for wrapper in iter:
                if locator is not None and wrapper.locator not in self.__ensure_locator(locator):
                    continue
                if not wrapper.resolved:
                    self.model.resolve_wrapper(wrapper)
                wrappers.append(wrapper)

        return wrappers

    def get_many(self, locator: LocatorOrString, /) -> list[EntityWrapper[T]]:
        locator_ = self.__ensure_locator(locator)
        return self.get_many_where(locator_in(locator_))

    def get_all(self, /) -> list[EntityWrapper[T]]:
        return list(self.values())

    def add(self, locator: LocatorOrString, /, wrapper: EntityWrapper[T]) -> None:
        with self.lock:
            locator_ = self.__ensure_locator(locator)
            if locator_ in self:
                raise utils.create_error(Exception(f"Locator already exists in model: {locator_}"))

            self.__entities[locator_] = wrapper

    def remove(self, locator: LocatorOrString, /) -> None:
        with self.lock:
            locator_ = self.__ensure_locator(locator)
            if locator_ not in self:
                raise utils.create_error(errors.EntityNotFoundError(entity=str(locator)))

            del self.__entities[locator_]

    # methods to provide a "dictionary-like" experience

    def __getitem__(self, locator: LocatorOrString) -> EntityWrapper[T]:
        return self.get(locator)

    def __setitem__(self, locator: LocatorOrString, /, wrapper: EntityWrapper[T]) -> None:
        self.add(locator, wrapper)

    def __delitem__(self, locator: LocatorOrString, /) -> None:
        self.remove(locator)

    def __contains__(self, locator: LocatorOrString) -> bool:
        return self.__ensure_locator(locator) in self.__entities

    def __len__(self) -> int:
        return len(self.__entities)

    def __iter__(self) -> Generator[Locator, None, None]:
        yield from self.__entities

    def values(self) -> Generator[EntityWrapper[T], None, None]:
        yield from self.__entities.values()

    def items(self) -> Generator[tuple[Locator, EntityWrapper[T]], None, None]:
        yield from self.__entities.items()

    def iter(self) -> Generator[Locator, None, None]:
        return self.__iter__()


class PropertyReference(p.PropertyReference):
    """
    Sub-class of `datam8.property.PropertyReference` for actual use with the
    generator offering further functionality.
    """

    def __eq__(self, other: object) -> bool:
        if isinstance(other, p.PropertyReference):
            return self.property == other.property and self.value == other.value
        else:
            return False

    def __hash__(self):
        return hash((self.property, self.value))

    @staticmethod
    def from_model_ref(ref: p.PropertyReference, /) -> PropertyReference:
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


class EntityWrapper[T: b.BaseEntityType](BaseModel):
    """
    A wrapper class around the actual solution files offering more information
    and functionality for further use of the model.

    This class should be used everywhere within the generator. The underlying
    objects parsed from the jso files should mostly not handled directly and
    seen only as data.
    Functionality will be implemented mostly on this wrapper.

    Attributes
    ----------
    locator : `Locator`
    entity : `T`, generic
    resolved : `bool`
    properties : `dict[PropertyReference, EntityWrapper[PropertyValue]]`
    """

    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)
    locator: Locator
    """
    A unique identifier for every entity/object within the solution.
    """
    source_file: Path
    """
    The path to the model file where this entity is stored in.
    """
    entity: T
    """
    The actual entity description read from the datam8 solution, e.g. DataSource
    or ModelEntity.
    """
    resolved: bool = False
    """
    Marks if references to other entities, e.g. Properties have  been resolved.
    """
    _properties: dict[Locator, p.PropertyValue] = {}
    "Use `properties` instead when accessing them. This is meant for internal generator usage."
    _changed: bool = False
    "Flag to track if the wrapped entity has been changed"
    _deleted: bool = False
    "Flag to track if the wrapped entity has been deleted"
    _function_moves: dict[Path, Path] = {}
    "Pending function destinations and their current source files"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, EntityWrapper):
            return False

        return self.locator == other.locator

    @property
    def has_changed(self) -> bool:
        return self._changed

    @property
    def is_deleted(self) -> bool:
        return self._deleted

    @property
    def properties(self) -> dict[Locator, p.PropertyValue]:
        """
        Additional properties than are dynamically defined within the solution.
        Contains actual properties based on the property references with the
        `entity.properties` attribute.

        Raises
        ------
        PropertiesNotResolvedError
            If the property references within the entity have not been resolved yet.
        """
        if not self.resolved:
            raise errors.PropertiesNotResolvedError(self.locator)

        return self._properties

    def reset(self, locator: Locator, /, *, source_file: Path | None = None) -> None:
        self.locator = locator
        self._properties = {}
        self.resolved = False
        self._changed = False
        self._deleted = False
        self.source_file = source_file or self.source_file
        if locator.entityName is not None:
            self.entity.name = locator.entityName
        if isinstance(self.entity, p.PropertyValue):
            self.entity.property = locator.folders[-1]
        if isinstance(self.entity, f.Folder):
            self.entity.path = "/".join([*locator.folders, self.entity.name])

    def has_property(self, property_name: str, /) -> bool:
        """
        Indicates if this entity has a given property assigned.

        Parameters
        ----------
        propert_name : `str`
            The property name to check if assigned.

        Returns
        -------
        bool
            If true the property name is assigned.
        """
        for pr in self.properties:
            if self.properties[pr].property == property_name:
                return True

        return False

    def update(self, **kwargs: Any) -> None:
        if isinstance(self.entity, (m.ModelEntity, f.Folder)) and "id" in kwargs:
            validate_entity_id(kwargs["id"], locator=str(self.locator))
            if kwargs["id"] != self.entity.id:
                raise errors.Datam8ValidationError(
                    message=f"Entity ID cannot be changed at {self.locator}",
                    details={"id": self.entity.id, "requestedId": kwargs["id"]},
                )
        new_entity = self.entity.model_copy(update=kwargs, deep=True)

        # Extra fields represent user-defined metadata on extensible base entities. The API's
        # full-entity updates include every required model field, so omitted extra fields in that
        # payload mean the user removed them. Keep extras for partial updates.
        extra_fields = new_entity.__pydantic_extra__
        if extra_fields is not None and type(new_entity).model_config.get("extra") == "allow":
            fields = type(new_entity).model_fields
            provided = set(kwargs)
            provided.update(
                name
                for name, field in fields.items()
                if field.alias is not None and field.alias in kwargs
            )
            required = {name for name, field in fields.items() if field.is_required()}
            if required.issubset(provided):
                for name in set(extra_fields) - set(kwargs):
                    extra_fields.pop(name)

        try:
            new_entity = type(new_entity).model_validate(new_entity)
        except ValidationError as err:
            raise utils.create_error(err, status_code=520)

        self.entity = new_entity
        self._changed = True

    def update_references(self, from_: Locator, to_: Locator) -> bool:
        """
        Update references of a specific locator to point to another Locator.

        This will do nothing if one of the provided locators point to the wrapper itself. No error
        will be raised in this case.

        Raises
        ------
        :class:`ValueError`
            if `to_` does not point to an entity or if `from_` and `to_` have different types.
        """
        if from_ == self.locator or to_ == self.locator:
            return False

        if to_.entityName is None:
            raise ValueError(f"Can only update references pointing to entities, not to: {to_}")
        else:
            # just to statisty type checking, as that seems to be lost in the closure/match later
            new_name = to_.entityName

        if from_.entityType != to_.entityType:
            raise ValueError(
                f"Can only update references with a loator of the same type: from {from_} vs to {to_}"
            )

        changed = False
        # check what type of entity was moved/renamed and update this wrapper accordingly
        match b.EntityType(from_.entityType):
            case b.EntityType.PROPERTIES | b.EntityType.PROPERTY_VALUES as t:

                def comparison_(prop: PropertyReference) -> bool:
                    if t == b.EntityType.PROPERTIES:
                        return prop.property == from_.entityName
                    else:
                        # the property name is the last part of the locator path
                        return prop.property == from_.folders[-1] and prop.value == from_.entityName

                def set_(prop: PropertyReference) -> None:
                    if t == b.EntityType.PROPERTIES:
                        prop.property = new_name
                    else:
                        prop.property = to_.folders[-1]
                        prop.value = new_name

                if _update_properties(self.entity, comparison_, set_):
                    changed = True
                    self.resolved = False

            case b.EntityType.ATTRIBUTE_TYPES if isinstance(self.entity, m.ModelEntity):
                for attr in self.entity.attributes:
                    if attr.attributeType == from_.entityName:
                        attr.attributeType = new_name
                        changed = True

            case b.EntityType.DATA_TYPES if isinstance(self.entity, m.ModelEntity):
                for attr in self.entity.attributes:
                    if attr.dataType.type == from_.entityName:
                        attr.dataType.type = new_name
                        changed = True
                for src in self.entity.sources:
                    for map in src.mapping or []:
                        if map.sourceDataType is None:
                            continue
                        if map.sourceDataType.type == from_.entityName:
                            map.sourceDataType.type = new_name
                            changed = True

            case b.EntityType.DATA_SOURCES if isinstance(self.entity, m.ModelEntity):
                for src in self.entity.sources:
                    if isinstance(src, m.ExternalModelSource):
                        if src.dataSource == from_.entityName:
                            src.dataSource = new_name
                            changed = True

            case b.EntityType.DATA_SOURCE_TYPES if isinstance(self.entity, ds.DataSource):
                if self.entity.type == from_.entityName:
                    self.entity.type = new_name
                    changed = True

        self._changed |= changed
        return changed


class IModel(Protocol):
    def resolve_wrapper[T: b.BaseEntityType](
        self, wrapper: EntityWrapper[T], /
    ) -> EntityWrapper[T]: ...
