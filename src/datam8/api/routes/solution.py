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

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from datam8 import config, factory, model, solution, utils
from datam8.errors import Datam8ValidationError
from datam8.operations import update_solution_file
from datam8_model import base as b
from datam8_model import solution as s

solution_router = APIRouter(prefix="/solution")


class CreateSolutionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    save_dir: Path = Field(alias="saveDir")
    solution_name: str = Field(alias="solutionName", min_length=1)
    settings: dict[str, Any] = Field(default_factory=dict)


@solution_router.post("/new-project")
async def create_solution(body: CreateSolutionBody) -> dict[str, str]:
    name = body.solution_name.strip()
    if not body.save_dir.is_absolute():
        raise Datam8ValidationError(message="saveDir must be an absolute path")
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\0" in name:
        raise Datam8ValidationError(message="solutionName must be a valid directory name")

    save_dir = body.save_dir.resolve()
    if save_dir.exists() and (not save_dir.is_dir() or any(save_dir.iterdir())):
        raise Datam8ValidationError(message="Solution creation needs an empty directory")
    solution_path = save_dir / f"{name}.dm8s"
    solution.init_solution(solution_path, body.settings)
    return {"solutionPath": str(solution_path)}


@solution_router.get("", response_model=s.Solution)
async def get_solution() -> JSONResponse:
    return JSONResponse(factory.get_model().solution_settings)


@solution_router.patch("", response_model=s.Solution)
async def update_solution(body: dict[str, Any]) -> JSONResponse:
    model_ = factory.get_model()
    changed, deleted = model_.get_unsaved_entities()
    if changed or deleted:
        raise HTTPException(status_code=409, detail="Save or discard pending model changes first")

    factory._model = await update_solution_file(config.solution_path, body, loaded_model=model_)
    factory._plugin_manager = None
    return JSONResponse(factory.get_model().solution_settings)


class EmptyBaseCollection(BaseModel):
    entity_type: str = Field(alias="entityType")
    source_file: str = Field(alias="sourceFile")


class DumpSolutionResponse(BaseModel):
    solution: s.Solution
    base_entities: list[model.EntityWrapperVariant]
    empty_base_collections: list[EmptyBaseCollection]
    model_entities: list[model.EntityWrapperVariant]
    folder_entities: list[model.EntityWrapperVariant]


@solution_router.get("/full", response_model=DumpSolutionResponse)
async def get_full_solution() -> JSONResponse:
    model = factory.get_model()
    base_entities, model_entities, folder_entities = [], [], []

    for wrapper in model.get_entity_iterator():
        match wrapper.locator.entityType:
            case b.EntityType.FOLDERS.value:
                folder_entities.append(wrapper)
            case b.EntityType.MODEL_ENTITIES.value:
                model_entities.append(wrapper)
            case _:
                base_entities.append(wrapper)

    empty_base_collections = []
    base_root, _ = model.model_roots
    if base_root.is_dir():
        for source_file in base_root.rglob("*.json"):
            collection = b.BaseEntities.from_json_file(source_file).root
            data = collection.model_dump(mode="json", by_alias=True, exclude_none=True)
            entity_type = data.get("type")
            if not isinstance(entity_type, str):
                continue
            values = data.get(entity_type)
            if isinstance(values, list) and not values:
                empty_base_collections.append(
                    EmptyBaseCollection(
                        entityType=entity_type,
                        sourceFile=utils.relative_path(source_file, model.solution_root).as_posix(),
                    )
                )

    response = DumpSolutionResponse(
        solution=model.solution,
        base_entities=base_entities,
        empty_base_collections=empty_base_collections,
        model_entities=model_entities,
        folder_entities=folder_entities,
    )
    data = response.model_dump(mode="json", by_alias=True)
    data["solution"] = model.solution_settings
    return JSONResponse(data)
