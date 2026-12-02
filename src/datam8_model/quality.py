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

from collections.abc import Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_serializer, model_validator


class Execution(Enum):
    ENFORCEMENT = "enforcement"
    MONITORING = "monitoring"


class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class OnViolation(Enum):
    QUARANTINE = "quarantine"
    KEEP = "keep"
    DROP = "drop"
    FAIL = "fail"


class SqlDefinition(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
        revalidate_instances="always",
    )
    type: Literal["sql"]
    expression: Annotated[str, Field(min_length=1, pattern="\\S")]
    dialect: Annotated[str | None, Field(min_length=1, pattern="\\S")] = None

    @model_serializer(mode="wrap")
    def serialize_quality_contract(self, handler: Any) -> dict[str, Any]:
        # Omit absent model fields, but keep opaque nested JSON null values.
        return {
            key: getattr(item, "value", item)
            for key, item in handler(self).items()
            if key in self.model_fields_set and item is not None
        }

    @model_validator(mode="before")
    @classmethod
    def validate_quality_contract(cls, value: Any, info: ValidationInfo) -> Any:
        from datam8.quality import validate_quality_value

        candidate = value
        if isinstance(value, dict) and info.field_name in cls.model_fields:
            candidate = {key: item for key, item in value.items() if item is not None}
            for key in ("execution", "severity", "format", "onEmpty", "onViolation"):
                if key in candidate:
                    candidate[key] = getattr(candidate[key], "value", candidate[key])
        check = {"id": "definition", "execution": "monitoring", "definition": candidate}
        validate_quality_value({"checks": [check]})
        return value

    def to_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_unset=True, mode="json")

    @staticmethod
    def from_dict(obj: Any) -> SqlDefinition:
        return SqlDefinition.model_validate(obj, from_attributes=False)

    @staticmethod
    def from_json_file(path: Path) -> SqlDefinition:
        """Loads ands validates a json file from the given path.

        Parameters
        ----------
        path : Path
          The path to the json to be loaded into the model.

        Returns
        -------
        SqlDefinition
            Instantiated and validated pydantic model

        Raises
        ------
        ValidationError
            If the data in the json file does not much the model constraints.
        """
        with open(path, encoding="utf-8") as file:
            model = SqlDefinition.model_validate_json(file.read())

        return model

    def to_json_file(self, path: Path, mode: str, dump_options: dict[str, Any]) -> None:
        with open(path, mode, encoding="utf-8") as file:
            # write content to disk including a final new line
            file.write(self.model_dump_json(**dump_options) + "\n")


class Format(Enum):
    JSON = "json"
    YAML = "yaml"
    TEXT = "text"


class NativeDefinition(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
        revalidate_instances="always",
    )
    type: Literal["native"]
    format: Format
    value: Mapping[str, Any] | Sequence[Any] | str

    @model_serializer(mode="wrap")
    def serialize_quality_contract(self, handler: Any) -> dict[str, Any]:
        # Omit absent model fields, but keep opaque nested JSON null values.
        return {
            key: getattr(item, "value", item)
            for key, item in handler(self).items()
            if key in self.model_fields_set and item is not None
        }

    @model_validator(mode="before")
    @classmethod
    def validate_quality_contract(cls, value: Any, info: ValidationInfo) -> Any:
        from datam8.quality import validate_quality_value

        candidate = value
        if isinstance(value, dict) and info.field_name in cls.model_fields:
            candidate = {key: item for key, item in value.items() if item is not None}
            for key in ("execution", "severity", "format", "onEmpty", "onViolation"):
                if key in candidate:
                    candidate[key] = getattr(candidate[key], "value", candidate[key])
        check = {"id": "definition", "execution": "monitoring", "definition": candidate}
        validate_quality_value({"checks": [check]})
        return value

    def to_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_unset=True, mode="json")

    @staticmethod
    def from_dict(obj: Any) -> NativeDefinition:
        return NativeDefinition.model_validate(obj, from_attributes=False)

    @staticmethod
    def from_json_file(path: Path) -> NativeDefinition:
        """Loads ands validates a json file from the given path.

        Parameters
        ----------
        path : Path
          The path to the json to be loaded into the model.

        Returns
        -------
        NativeDefinition
            Instantiated and validated pydantic model

        Raises
        ------
        ValidationError
            If the data in the json file does not much the model constraints.
        """
        with open(path, encoding="utf-8") as file:
            model = NativeDefinition.model_validate_json(file.read())

        return model

    def to_json_file(self, path: Path, mode: str, dump_options: dict[str, Any]) -> None:
        with open(path, mode, encoding="utf-8") as file:
            # write content to disk including a final new line
            file.write(self.model_dump_json(**dump_options) + "\n")


class OnEmpty(Enum):
    EVALUATE = "evaluate"
    NO_DATA = "no_data"


class SqlInput(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
        revalidate_instances="always",
    )
    type: Literal["sql"]
    query: Annotated[str, Field(min_length=1, pattern="\\S")]
    onEmpty: OnEmpty | None = OnEmpty.EVALUATE

    @model_serializer(mode="wrap")
    def serialize_quality_contract(self, handler: Any) -> dict[str, Any]:
        # Omit absent model fields, but keep opaque nested JSON null values.
        return {
            key: getattr(item, "value", item)
            for key, item in handler(self).items()
            if key in self.model_fields_set and item is not None
        }

    @model_validator(mode="before")
    @classmethod
    def validate_quality_contract(cls, value: Any, info: ValidationInfo) -> Any:
        from datam8.quality import validate_quality_value

        candidate = value
        if isinstance(value, dict) and info.field_name in cls.model_fields:
            candidate = {key: item for key, item in value.items() if item is not None}
            for key in ("execution", "severity", "format", "onEmpty", "onViolation"):
                if key in candidate:
                    candidate[key] = getattr(candidate[key], "value", candidate[key])
        check = {
            "id": "input",
            "execution": "monitoring",
            "definition": {"type": "sql", "expression": "TRUE"},
            "input": candidate,
        }
        validate_quality_value({"checks": [check]})
        return value

    def to_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_unset=True, mode="json")

    @staticmethod
    def from_dict(obj: Any) -> SqlInput:
        return SqlInput.model_validate(obj, from_attributes=False)

    @staticmethod
    def from_json_file(path: Path) -> SqlInput:
        """Loads ands validates a json file from the given path.

        Parameters
        ----------
        path : Path
          The path to the json to be loaded into the model.

        Returns
        -------
        SqlInput
            Instantiated and validated pydantic model

        Raises
        ------
        ValidationError
            If the data in the json file does not much the model constraints.
        """
        with open(path, encoding="utf-8") as file:
            model = SqlInput.model_validate_json(file.read())

        return model

    def to_json_file(self, path: Path, mode: str, dump_options: dict[str, Any]) -> None:
        with open(path, mode, encoding="utf-8") as file:
            # write content to disk including a final new line
            file.write(self.model_dump_json(**dump_options) + "\n")


class QualityCheck(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
        revalidate_instances="always",
    )
    id: Annotated[str, Field(pattern="^[A-Za-z][A-Za-z0-9_]*$")]
    description: str | None = None
    enabled: bool | None = True
    execution: Execution
    severity: Severity | None = Severity.ERROR
    onViolation: OnViolation | None = None
    definition: SqlDefinition | NativeDefinition
    input: SqlInput | None = None

    @model_serializer(mode="wrap")
    def serialize_quality_contract(self, handler: Any) -> dict[str, Any]:
        # Omit absent model fields, but keep opaque nested JSON null values.
        return {
            key: getattr(item, "value", item)
            for key, item in handler(self).items()
            if key in self.model_fields_set and item is not None
        }

    @model_validator(mode="before")
    @classmethod
    def validate_quality_contract(cls, value: Any, info: ValidationInfo) -> Any:
        from datam8.quality import validate_quality_value

        candidate = value
        if isinstance(value, dict) and info.field_name in cls.model_fields:
            candidate = {key: item for key, item in value.items() if item is not None}
            for key in ("execution", "severity", "format", "onEmpty", "onViolation"):
                if key in candidate:
                    candidate[key] = getattr(candidate[key], "value", candidate[key])
        check = candidate
        validate_quality_value({"checks": [check]})
        return value

    def to_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_unset=True, mode="json")

    @staticmethod
    def from_dict(obj: Any) -> QualityCheck:
        return QualityCheck.model_validate(obj, from_attributes=False)

    @staticmethod
    def from_json_file(path: Path) -> QualityCheck:
        """Loads ands validates a json file from the given path.

        Parameters
        ----------
        path : Path
          The path to the json to be loaded into the model.

        Returns
        -------
        QualityCheck
            Instantiated and validated pydantic model

        Raises
        ------
        ValidationError
            If the data in the json file does not much the model constraints.
        """
        with open(path, encoding="utf-8") as file:
            model = QualityCheck.model_validate_json(file.read())

        return model

    def to_json_file(self, path: Path, mode: str, dump_options: dict[str, Any]) -> None:
        with open(path, mode, encoding="utf-8") as file:
            # write content to disk including a final new line
            file.write(self.model_dump_json(**dump_options) + "\n")


class Quality(BaseModel):
    """
    Declarative quality checks. The generation target selects the execution adapter.
    """

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
        revalidate_instances="never",
    )
    maxFailureRatePct: Annotated[float | None, Field(ge=0.0, le=100.0)] = None
    checks: Sequence[QualityCheck]

    @model_serializer(mode="wrap")
    def serialize_quality_contract(self, handler: Any) -> dict[str, Any]:
        # Omit absent model fields, but keep opaque nested JSON null values.
        return {
            key: getattr(item, "value", item)
            for key, item in handler(self).items()
            if key in self.model_fields_set and item is not None
        }

    @model_validator(mode="before")
    @classmethod
    def validate_quality_contract(cls, value: Any, info: ValidationInfo) -> Any:
        # Validate raw JSON before Pydantic can coerce numbers or discard nulls.
        from datam8.quality import validate_quality_value

        if isinstance(value, dict) and info.field_name in cls.model_fields:
            # Assignment includes defaults, whereas raw JSON must reject explicit nulls.
            value = {key: item for key, item in value.items() if item is not None}
        return validate_quality_value(value)

    def to_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_unset=True, mode="json")

    @staticmethod
    def from_dict(obj: Any) -> Quality:
        return Quality.model_validate(obj, from_attributes=False)

    @staticmethod
    def from_json_file(path: Path) -> Quality:
        """Loads ands validates a json file from the given path.

        Parameters
        ----------
        path : Path
          The path to the json to be loaded into the model.

        Returns
        -------
        Quality
            Instantiated and validated pydantic model

        Raises
        ------
        ValidationError
            If the data in the json file does not much the model constraints.
        """
        with open(path, encoding="utf-8") as file:
            model = Quality.model_validate_json(file.read())

        return model

    def to_json_file(self, path: Path, mode: str, dump_options: dict[str, Any]) -> None:
        with open(path, mode, encoding="utf-8") as file:
            # write content to disk including a final new line
            file.write(self.model_dump_json(**dump_options) + "\n")
