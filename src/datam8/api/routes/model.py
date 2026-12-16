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

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from datam8 import config, errors, factory, generate, model, opts

from .responses import Response204NoContent

model_router = APIRouter(prefix="/model", tags=["model"])


class GenerateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    target: str | None = None
    clean_output: Annotated[bool | None, Field(alias="cleanOutput")] = None
    payloads: list[str] | None = None


class GenerateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    target: str | None
    output_path: Annotated[str | None, Field(alias="outputPath")] = None
    message: str | None = None


@model_router.post("/generate")
async def generator_run(body: GenerateBody | None = None) -> GenerateResponse:
    """Execute generator synchronously."""

    # The API server is long-lived; decorators in target modules would otherwise
    # re-register payloads on subsequent runs and fail with "already registered".
    generate.payload_functions.clear()

    target = body.target if body is not None else None
    payloads = body.payloads if body is not None else None
    clean_output = body.clean_output if body is not None else None

    output_path = generate.generate_output(
        factory.get_model(),
        target=target or opts.default_target,
        payloads=payloads or [],
        clean_output=clean_output or False,
        generate_all=False,
    )

    response = GenerateResponse(
        target=target or opts.default_target,
        output_path=output_path.as_posix(),
    )

    return response


class SaveBody(BaseModel):
    locator: str | None = None


@model_router.post("/save")
async def model_save(body: SaveBody | None = None) -> Response:
    factory.get_model().save(body.locator if body is not None else None)
    return Response204NoContent()


class SchemaPatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    locator: str
    patch: dict[str, Any]
    expected_id: Annotated[int | None, Field(alias="expectedId", gt=0, strict=True)] = None


class SchemaPatchBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: Annotated[list[SchemaPatchItem], Field(min_length=1)]


@model_router.post("/patch-batch", status_code=204)
async def model_patch_batch(body: SchemaPatchBatch) -> Response:
    """Apply schema-refresh patches and persist them as one journaled save."""
    try:
        factory.get_model().patch_schema_entities(
            [(item.locator, item.patch, item.expected_id) for item in body.items]
        )
    except HTTPException as error:
        # Legacy entity PATCH uses 520 for model validation. Keep that endpoint's
        # response unchanged, but give this batch API the standard error envelope.
        if error.status_code != 520:
            raise
        raise errors.Datam8ValidationError(
            message="Invalid model metadata in schema patch.", details={"errors": error.detail}
        ) from error
    return Response204NoContent()


class RealoadResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    reloaded_at: Annotated[datetime, Field(alias="reloadedAt")]


@model_router.post("/reload")
async def model_reload(force: bool = False) -> RealoadResponse:
    pending_changes, pending_deletions = factory.get_model().get_unsaved_entities()
    if (len(pending_changes) > 0 or len(pending_deletions) > 0) and not force:
        pending = len(pending_changes) + len(pending_deletions)
        raise HTTPException(
            status_code=409, detail=f"Pending changes ({pending}) - save model or use force"
        )

    factory._model = await factory.load_model(config.solution_path)
    response = RealoadResponse(reloaded_at=datetime.now(UTC))

    return response


class UnsavedResponse(BaseModel):
    count: int
    changed: list[model.Locator]
    deleted: list[model.Locator]


@model_router.get("/unsaved")
async def get_unsaved() -> UnsavedResponse:
    changed, deleted = factory.get_model().get_unsaved_entities()
    response = UnsavedResponse(
        count=len(changed) + len(deleted),
        changed=changed,
        deleted=deleted,
    )
    return response
