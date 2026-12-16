import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from datam8 import config, factory
from datam8.api.app import create_app
from datam8.model.model import EntityFileRef


@pytest.fixture
def batch_solution(tmp_path, monkeypatch):
    solution = tmp_path / "Batch.dm8s"
    solution.write_text(
        json.dumps(
            {
                "schemaVersion": "2.0.0",
                "basePath": "Base",
                "modelPath": "Model",
                "pluginsPath": "Plugins",
                "generatorTargets": [
                    {"name": "test", "sourcePath": "Generate", "outputPath": "Output"}
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "Base").mkdir()
    (tmp_path / "Base" / "Zones.json").write_text(
        json.dumps(
            {
                "type": "zones",
                "zones": [{"name": "Core", "targetName": "core", "displayName": "Core"}],
            }
        ),
        encoding="utf-8",
    )
    group = tmp_path / "Model" / "Core"
    group.mkdir(parents=True)
    for identifier, name in enumerate(("First", "Second"), start=1):
        (group / f"{name}.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "id": identifier,
                    "description": "Original",
                    "attributes": [
                        {
                            "name": "Id",
                            "ordinalNumber": 1,
                            "attributeType": "ID",
                            "dataType": {"type": "int", "nullable": False},
                            "dateAdded": "2026-01-01T00:00:00Z",
                        }
                    ],
                    "sources": [],
                    "transformations": [],
                    "relationships": [],
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.setattr(config, "solution_path", solution)
    monkeypatch.setattr(config, "solution_folder_path", tmp_path)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(config, "mode", config.RunMode.API)
    monkeypatch.setattr(factory, "_model", None)
    model = factory.create_model(solution)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield model, group, client


def _item(name, expected_id, /, **patch):
    return {
        "locator": f"modelEntities/Core/{name}",
        "expectedId": expected_id,
        "patch": patch,
    }


def _snapshot(group: Path):
    return {path.name: path.read_bytes() for path in group.glob("*.json")}


def _request(client, *items):
    return client.post("/model/patch-batch", json={"items": items})


def test_batch_persists_multiple_updates_once(batch_solution, monkeypatch):
    model, group, client = batch_solution
    save = type(model).save
    saves = []

    def spy(self, *args, **kwargs):
        saves.append(self)
        return save(self, *args, **kwargs)

    monkeypatch.setattr(type(model), "save", spy)
    response = _request(
        client, _item("First", 1, description=None), _item("Second", 2, description="Refreshed")
    )
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert len(saves) == 1
    assert json.loads((group / "First.json").read_bytes()).get("description") is None
    assert json.loads((group / "Second.json").read_bytes())["description"] == "Refreshed"
    assert model.get_unsaved_entities() == ([], [])


@pytest.mark.parametrize(
    ("second", "status"),
    [
        (_item("Second", 2, attributes=[]), 400),
        (_item("Second", 200, description="Refreshed"), 409),
        (_item("Missing", 3, description="Refreshed"), 404),
        (_item("Second", 2, transformations=[]), 400),
        (_item("Second", 2, name="Renamed"), 400),
        (_item("First.json", 1, description="Duplicate locator"), 400),
    ],
)
def test_invalid_batch_rolls_back_model_and_files(batch_solution, second, status):
    model, group, client = batch_solution
    before = _snapshot(group)
    response = _request(client, _item("First", 1, description="Refreshed"), second)
    assert response.status_code == status, response.text
    assert response.json()["code"] in {"not_found", "conflict", "validation_error"}
    assert _snapshot(group) == before
    assert model.get_unsaved_entities() == ([], [])
    assert model.modelEntities.get_by_id(1).entity.description == "Original"


def test_reject_batch_without_committing_existing_pending_changes(batch_solution):
    model, group, client = batch_solution
    before = _snapshot(group)
    model.modelEntities.get_by_id(2).update(description="pending change")
    response = _request(client, _item("First", 1, description="Refreshed"))
    assert response.status_code == 409, response.text
    assert _snapshot(group) == before
    assert model.modelEntities.get_by_id(2).has_changed
    assert model.modelEntities.get_by_id(2).entity.description == "pending change"


def test_reject_batch_after_external_change(batch_solution):
    model, group, client = batch_solution
    separate_edit = group / "Second.json"
    separate_edit.write_bytes(separate_edit.read_bytes() + b"\n")
    before = _snapshot(group)
    response = _request(
        client,
        _item("First", 1, description="Refreshed"),
        _item("Second", 2, description="Changed"),
    )
    assert response.status_code == 409, response.text
    assert _snapshot(group) == before
    assert model.get_unsaved_entities() == ([], [])


def test_failed_disk_write_restores_both_entities_and_allows_retry(batch_solution, monkeypatch):
    model, group, client = batch_solution
    before = _snapshot(group)
    fingerprinted = model._fingerprints.copy()
    update = EntityFileRef.update

    def fail_after_write(self, **kwargs):
        result = update(self, **kwargs)
        if self.file_path.name == "Second.json":
            raise OSError("simulated failure after writing the second entity")
        return result

    items = [_item("First", 1, description="Refreshed"), _item("Second", 2, description="Changed")]
    with monkeypatch.context() as patch:
        patch.setattr(EntityFileRef, "update", fail_after_write)
        response = _request(client, *items)
        assert response.status_code == 500, response.text

    assert _snapshot(group) == before
    assert model._fingerprints == fingerprinted
    assert model.get_unsaved_entities() == ([], [])
    assert _request(client, *items).status_code == 204


def test_unknown_property_does_not_change_live_resolution_or_disk(batch_solution):
    model, group, client = batch_solution
    wrapper = model.modelEntities.get_by_id(2)
    original_properties = wrapper.properties
    before = _snapshot(group)
    response = _request(
        client,
        _item("First", 1, description="Refreshed"),
        _item("Second", 2, properties=[{"property": "missing", "value": "missing"}]),
    )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "validation_error"
    assert _snapshot(group) == before
    assert wrapper.properties is original_properties
    assert model.get_unsaved_entities() == ([], [])
