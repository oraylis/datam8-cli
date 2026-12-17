import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from datam8 import config, factory
from datam8.api.app import create_app
from datam8.errors import Datam8Error
from datam8.model import Locator
from datam8.model.model import EntityFileRef


@pytest.fixture
def rename_solution(tmp_path, monkeypatch):
    solution_path = tmp_path / "Rename.dm8s"
    solution_path.write_text(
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
    (tmp_path / "Model").mkdir()
    monkeypatch.setattr(config, "solution_path", solution_path)
    monkeypatch.setattr(config, "solution_folder_path", tmp_path)
    monkeypatch.setattr(config, "lazy", True)
    return solution_path


@pytest.mark.parametrize("custom_path", [False, True], ids=["standard", "custom"])
@pytest.mark.parametrize(
    "entity_type, fields",
    [
        ("properties", {"displayName": "Original"}),
        ("propertyValues", {"property": "write_mode"}),
        ("zones", {"displayName": "Original", "targetName": "original"}),
        ("dataTypes", {"targets": {}}),
        (
            "dataSourceTypes",
            {
                "dataTypeMapping": [{"sourceType": "int", "targetType": "int"}],
                "connectionProperties": [{"name": "host", "type": "string", "required": True}],
                "authModes": [],
            },
        ),
        ("dataProducts", {"dataModules": [{"name": "Module"}]}),
        ("dataModules", {}),
        ("attributeTypes", {"displayName": "Original", "defaultType": "int"}),
        ("dataSources", {"type": "test", "extendedProperties": {}}),
    ],
)
def test_base_rename_preserves_source_file(rename_solution, entity_type, fields, custom_path):
    base_path = rename_solution.parent / "Base"
    filename = f"{entity_type[0].upper()}{entity_type[1:]}.json"
    source = base_path / "Definitions" / "Custom.json" if custom_path else base_path / filename
    source.parent.mkdir(exist_ok=True)
    peer = {"name": "Untouched", **fields}
    source.write_text(
        json.dumps({"type": entity_type, entity_type: [{"name": "Original", **fields}, peer]}),
        encoding="utf-8",
    )
    model = asyncio.run(factory.load_model(rename_solution))
    prefix = f"{entity_type}/write_mode" if entity_type == "propertyValues" else entity_type
    original = Locator.from_path(f"{prefix}/Original")
    renamed_locator = Locator.from_path(f"{prefix}/Renamed")

    renamed = model.rename_entity(original, "Renamed")

    assert renamed.source_file == source
    # Multiple edits before the next save must still replace the original row.
    renamed = model.rename_entity(renamed_locator, "Final")
    renamed_locator = Locator.from_path(f"{prefix}/Final")
    model.save()
    assert json.loads(source.read_text())[entity_type] == [{"name": "Final", **fields}, peer]
    assert list(base_path.rglob("*.json")) == [source]
    assert original not in model[entity_type]
    assert set(model._model_files[source].locators) == {
        renamed_locator,
        Locator.from_path(f"{prefix}/Untouched"),
    }
    assert model._model_files[source].renamed_locators == {}
    assert model.get_unsaved_entities() == ([], [])

    # Reusing the old name must work after saving, without stale rename bookkeeping.
    model.rename_entity(renamed_locator, "Original")
    model.save()
    reloaded = asyncio.run(factory.load_model(rename_solution))
    assert reloaded[entity_type][original].source_file == source
    assert renamed_locator not in reloaded[entity_type]
    assert len(reloaded[entity_type]) == 2


@pytest.mark.parametrize("custom_path", [False, True], ids=["standard", "custom"])
@pytest.mark.parametrize(
    "target_property, target_name",
    [("write_mode", "Renamed"), ("destination", "Default"), ("destination", "Renamed")],
    ids=["rename", "change-property", "change-property-and-name"],
)
def test_property_value_change_api_preserves_other_properties(
    rename_solution, monkeypatch, custom_path, target_property, target_name
):
    base_path = rename_solution.parent / "Base"
    source = (
        base_path / "Definitions" / "Custom.json"
        if custom_path
        else base_path / "PropertyValues.json"
    )
    source.parent.mkdir(exist_ok=True)
    peers = [
        {"property": "other", "name": "Default"},
        {"property": "other", "name": "Renamed"},
        {"property": "write_mode", "name": "Existing"},
    ]
    source.write_text(
        json.dumps(
            {
                "type": "propertyValues",
                "propertyValues": [{"property": "write_mode", "name": "Default"}, *peers],
            }
        ),
        encoding="utf-8",
    )
    entity_path = rename_solution.parent / "Model" / "Customer.json"
    entity_path.write_text(
        json.dumps(
            {
                "id": 1,
                "name": "Customer",
                "attributes": [
                    {
                        "ordinalNumber": 1,
                        "name": "Id",
                        "attributeType": "ID",
                        "dataType": {"type": "int", "nullable": False},
                        "history": "SCD0",
                        "dateAdded": "2026-01-01T00:00:00Z",
                    }
                ],
                "sources": [],
                "transformations": [],
                "relationships": [],
                "properties": [{"property": "write_mode", "value": "Default"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(factory, "_model", asyncio.run(factory.load_model(rename_solution)))
    client = TestClient(create_app())

    for old_property, old_name, new_property, new_name in [
        ("write_mode", "Default", target_property, target_name),
        (target_property, target_name, "write_mode", "Default"),
    ]:
        old_locator = f"propertyValues/{old_property}/{old_name}"
        new_locator = f"propertyValues/{new_property}/{new_name}"
        response = client.post(
            "/entities/rename" if old_property == new_property else "/entities/move-single",
            json={
                "from": old_locator,
                "to": new_name if old_property == new_property else new_locator,
            },
        )
        assert response.status_code == 200, response.text
        assert factory.get_model().propertyValues[new_locator].entity.property == new_property
        assert factory.get_model().propertyValues[new_locator].source_file == source
        assert client.post("/model/save").status_code == 204
        assert json.loads(source.read_text())["propertyValues"] == [
            {"property": new_property, "name": new_name},
            *peers,
        ]
        assert json.loads(entity_path.read_text())["properties"] == [
            {"property": new_property, "value": new_name}
        ]
        assert client.post("/model/reload").status_code == 200
        assert factory.get_model().propertyValues[new_locator].entity.property == new_property
        assert not factory.get_model().has_locator(old_locator)
        assert factory.get_model().get_unsaved_entities() == ([], [])

    # A normal update must also distinguish equal value names across properties.
    response = client.patch(
        "/entities/propertyValues/write_mode/Default", json={"displayName": "Updated"}
    )
    assert response.status_code == 200
    assert client.post("/model/save").status_code == 204
    rows = json.loads(source.read_text())["propertyValues"]
    assert rows[0]["displayName"] == "Updated"
    assert rows[1:] == peers
    assert list(base_path.rglob("*.json")) == [source]


def test_property_value_update_modes_preserve_and_remove_extra_fields(
    rename_solution, monkeypatch
):
    source = rename_solution.parent / "Base" / "PropertyValues.json"
    source.write_text(
        json.dumps(
            {
                "type": "propertyValues",
                "propertyValues": [
                    {
                        "property": "write_mode",
                        "name": "Default",
                        "displayName": "Original",
                        "attr_1": "keep-unless-deleted",
                        "attr_2": "keep-unless-replaced",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(factory, "_model", asyncio.run(factory.load_model(rename_solution)))
    client = TestClient(create_app())
    locator = "/entities/propertyValues/write_mode/Default"
    required_fields = {
        "property": "write_mode",
        "name": "Default",
        "displayName": "Updated",
        "default": False,
        "properties": [],
    }

    # Even though this partial PATCH includes every required model field, omitted dynamic fields
    # remain unchanged unless the caller explicitly requests their replacement or deletion.
    response = client.patch(locator, json=required_fields)
    assert response.status_code == 200, response.text
    entity = response.json()["item"]["entity"]
    assert entity["attr_1"] == "keep-unless-deleted"
    assert entity["attr_2"] == "keep-unless-replaced"

    response = client.patch(
        locator,
        params=[("deleteExtraFields", "attr_1")],
        json=required_fields,
    )
    assert response.status_code == 200, response.text
    entity = response.json()["item"]["entity"]
    assert "attr_1" not in entity
    assert entity["attr_2"] == "keep-unless-replaced"

    response = client.patch(
        locator,
        params={"replaceExtraFields": "true"},
        json=required_fields,
    )
    assert response.status_code == 200, response.text
    entity = response.json()["item"]["entity"]
    assert "attr_1" not in entity
    assert "attr_2" not in entity

    assert client.post("/model/save").status_code == 204
    saved = json.loads(source.read_text(encoding="utf-8"))["propertyValues"][0]
    assert saved["name"] == "Default"
    assert saved["property"] == "write_mode"
    assert saved["displayName"] == "Updated"
    assert "attr_1" not in saved
    assert "attr_2" not in saved


def test_renaming_property_moves_its_values_and_updates_references(rename_solution):
    base_path = rename_solution.parent / "Base"
    (base_path / "Properties.json").write_text(
        json.dumps(
            {
                "type": "properties",
                "properties": [
                    {"name": "Tier", "displayName": "Tier"},
                    {"name": "Category", "displayName": "Category"},
                ],
            }
        ),
        encoding="utf-8",
    )
    values_file = base_path / "PropertyValues.json"
    values_file.write_text(
        json.dumps(
            {
                "type": "propertyValues",
                "propertyValues": [
                    {"property": "Tier", "name": "Silver"},
                    {"property": "Tier", "name": "Gold"},
                    {"property": "Category", "name": "Retail"},
                ],
            }
        ),
        encoding="utf-8",
    )
    entity_file = rename_solution.parent / "Model" / "Customer.json"
    entity_file.write_text(
        json.dumps(
            {
                "id": 1,
                "name": "Customer",
                "attributes": [
                    {
                        "ordinalNumber": 1,
                        "name": "Id",
                        "attributeType": "ID",
                        "dataType": {"type": "int", "nullable": False},
                        "history": "SCD0",
                        "dateAdded": "2026-01-01T00:00:00Z",
                    }
                ],
                "properties": [{"property": "Tier", "value": "Silver"}],
                "sources": [],
                "transformations": [],
                "relationships": [],
            }
        ),
        encoding="utf-8",
    )
    model = asyncio.run(factory.load_model(rename_solution))

    model.rename_entity("properties/Tier", "Classification")
    assert model.propertyValues["Classification/Silver"].entity.property == "Classification"
    assert model.propertyValues["Classification/Gold"].entity.property == "Classification"
    assert model.propertyValues["Tier/Silver"].is_deleted
    assert model.modelEntities.get_all()[0].entity.properties[0].property == "Classification"

    model.save()
    assert json.loads(values_file.read_text(encoding="utf-8"))["propertyValues"] == [
        {"property": "Classification", "name": "Silver"},
        {"property": "Classification", "name": "Gold"},
        {"property": "Category", "name": "Retail"},
    ]
    assert json.loads(entity_file.read_text(encoding="utf-8"))["properties"] == [
        {"property": "Classification", "value": "Silver"}
    ]

    reloaded = asyncio.run(factory.load_model(rename_solution))
    assert reloaded.propertyValues["Classification/Silver"].entity.property == "Classification"
    assert not reloaded.has_locator("propertyValues/Tier/Silver")
    assert reloaded.modelEntities.get_all()[0].entity.properties[0].property == "Classification"


@pytest.mark.parametrize("referenced_first", [True, False])
def test_rename_property_updates_nested_references_in_either_order(
    rename_solution, referenced_first
):
    base = rename_solution.parent / "Base"
    (base / "Properties.json").write_text(
        json.dumps({"type": "properties", "properties": [{"name": "Tier", "displayName": "Tier"}]}),
        encoding="utf-8",
    )
    silver = {"property": "Tier", "name": "Silver"}
    gold = {
        "property": "Tier",
        "name": "Gold",
        "properties": [{"property": "Tier", "value": "Silver"}],
    }
    values = [silver, gold] if referenced_first else [gold, silver]
    (base / "PropertyValues.json").write_text(
        json.dumps({"type": "propertyValues", "propertyValues": values}), encoding="utf-8"
    )
    model = asyncio.run(factory.load_model(rename_solution))
    model.rename_entity("properties/Tier", "Classification")
    model.save()

    reloaded = asyncio.run(factory.load_model(rename_solution))
    reloaded.resolve()
    renamed = reloaded.propertyValues["Classification/Gold"]
    assert renamed.entity.properties[0].property == "Classification"
    assert reloaded.propertyValues["Classification/Silver"].locator in renamed.properties


def test_base_move_to_different_folder_still_changes_source(rename_solution):
    source = rename_solution.parent / "Base" / "Custom.json"
    source.write_text(
        json.dumps({"type": "dataTypes", "dataTypes": [{"name": "Text", "targets": {}}]}),
        encoding="utf-8",
    )
    model = asyncio.run(factory.load_model(rename_solution))

    moved = model.move_entity(
        Locator.from_path("dataTypes/Text"), Locator.from_path("dataTypes/Archive/Text")
    )
    model.save()

    target = source.parent / "Archive" / "DataTypes.json"
    assert moved.source_file == target
    assert target.is_file()
    assert not source.exists()


class InterruptedSave(BaseException):
    """Simulate interruption without running the normal write-error rollback."""


def test_stale_base_file_conflicts_even_when_editing_different_rows(rename_solution):
    base = rename_solution.parent / "Base/Properties.json"
    base.write_text(
        json.dumps(
            {
                "type": "properties",
                "properties": [{"name": name, "displayName": name} for name in ("First", "Second")],
            }
        ),
        encoding="utf-8",
    )
    first = asyncio.run(factory.load_model(rename_solution))
    stale = asyncio.run(factory.load_model(rename_solution))
    first.rename_entity("properties/First", "NewFirst")
    first.save()
    before = base.read_bytes()
    stale.rename_entity("properties/Second", "NewSecond")
    with pytest.raises(Datam8Error) as error:
        stale.save()
    assert error.value.code == "conflict"
    assert error.value.details["files"] == [str(base)]
    assert base.read_bytes() == before
    assert stale.properties["NewSecond"].has_changed


@pytest.mark.parametrize("filename", ["Properties.json", "Custom/Nested/Properties.json"])
def test_delete_last_collection_keeps_empty_base_collection(rename_solution, filename):
    parent = rename_solution.parent
    root = parent / "Solution"
    root.mkdir()
    descriptor = rename_solution.rename(root / rename_solution.name)
    base = parent / "Base"
    data = json.loads(descriptor.read_bytes())
    descriptor.write_text(
        json.dumps({**data, "basePath": base.as_posix(), "modelPath": "../Model"}),
        encoding="utf-8",
    )
    collection = base / filename
    collection.parent.mkdir(parents=True, exist_ok=True)
    collection.write_text(
        json.dumps({"type": "properties", "properties": [{"name": "Mode", "displayName": "Mode"}]}),
        encoding="utf-8",
    )
    (collection.parent / "Empty/Nested").mkdir(parents=True)
    (parent / "Outside/Empty").mkdir(parents=True)
    model = asyncio.run(factory.load_model(descriptor))

    model.delete_entities("properties/Mode")
    model.save()

    assert base.is_dir()
    assert json.loads(collection.read_text(encoding="utf-8")) == {
        "type": "properties",
        "properties": [],
    }
    assert (parent / "Outside/Empty").is_dir()


@pytest.mark.parametrize("event", ["new", "changed", "removed"])
def test_base_rename_conflicts_after_other_model_changes_reference_set(rename_solution, event):
    root = rename_solution.parent
    prop = root / "Base/Properties.json"
    prop.write_text(
        json.dumps(
            {
                "type": "properties",
                "properties": [{"name": "Mode", "displayName": "Mode"}],
            }
        )
    )
    (root / "Base/PropertyValues.json").write_text(
        json.dumps(
            {
                "type": "propertyValues",
                "propertyValues": [{"property": "Mode", "name": "Original"}],
            }
        )
    )
    new_entity = {
        "id": 1,
        "name": "Customer",
        "sources": [],
        "transformations": [],
        "relationships": [],
        "attributes": [
            {
                "ordinalNumber": 1,
                "name": "Id",
                "attributeType": "ID",
                "dataType": {"type": "int", "nullable": False},
                "dateAdded": "2026-01-01T00:00:00Z",
            }
        ],
    }
    (root / "Base/Zones.json").write_text(
        json.dumps(
            {
                "type": "zones",
                "zones": [{"name": "Core", "targetName": "core", "displayName": "Core"}],
            }
        )
    )
    entity = root / "Model/Core/Customer.json"
    entity.parent.mkdir()
    if event != "new":
        entity.write_text(json.dumps(new_entity))
    first = asyncio.run(factory.load_model(rename_solution))
    stale = asyncio.run(factory.load_model(rename_solution))
    properties = [{"property": "Mode", "value": "Original"}]
    if event == "new":
        first.add_entity("modelEntities/Core/Customer", {**new_entity, "properties": properties})
    elif event == "changed":
        first.modelEntities["Core/Customer"].update(properties=properties)
    else:
        first.delete_entities("modelEntities/Core/Customer")
    first.save()
    before = {path: path.read_bytes() for path in root.rglob("*.json")}
    stale.rename_entity("properties/Mode", "Renamed")
    with pytest.raises(Datam8Error) as error:
        stale.save()
    assert error.value.code == "conflict"
    assert error.value.details["files"] == [str(entity)]
    assert stale.properties["Renamed"].has_changed
    assert {path: path.read_bytes() for path in root.rglob("*.json")} == before


@pytest.mark.parametrize("failure", [OSError, InterruptedSave], ids=["write-error", "interrupted"])
def test_model_save_restores_files_after_partial_rename(rename_solution, monkeypatch, failure):
    root = rename_solution.parent
    source = root / "Base/PropertyValues.json"
    source.write_text(
        json.dumps(
            {
                "type": "propertyValues",
                "propertyValues": [{"property": "mode", "name": "Original"}],
            }
        ),
        encoding="utf-8",
    )
    reference = root / "Model/Customer.json"
    reference.write_text(
        json.dumps(
            {
                "id": 1,
                "name": "Customer",
                "sources": [],
                "transformations": [],
                "attributes": [
                    {
                        "ordinalNumber": 1,
                        "name": "Id",
                        "attributeType": "ID",
                        "dataType": {"type": "int", "nullable": False},
                        "dateAdded": "2026-01-01T00:00:00Z",
                    }
                ],
                "relationships": [],
                "properties": [{"property": "mode", "value": "Original"}],
            }
        ),
        encoding="utf-8",
    )
    originals = {path: path.read_bytes() for path in (source, reference)}
    model = asyncio.run(factory.load_model(rename_solution))
    model.rename_entity("propertyValues/mode/Original", "Renamed")
    pending = model.get_unsaved_entities()
    update = EntityFileRef.update
    writes = []

    def fail_second_write(self, *, wrappers, deleted=()):
        if wrappers:
            if writes:
                raise failure("second file failed")
            writes.append(self.file_path)
        return update(self, wrappers=wrappers, deleted=deleted)

    with monkeypatch.context() as patch:
        patch.setattr(EntityFileRef, "update", fail_second_write)
        with pytest.raises(failure, match="second file failed"):
            model.save()
    assert len(writes) == 1
    assert model.get_unsaved_entities() == pending

    if failure is InterruptedSave:
        first = writes[0]
        assert first.read_bytes() != originals[first]
        model = asyncio.run(factory.load_model(rename_solution))
        assert model.has_locator("propertyValues/mode/Original")
        model.rename_entity("propertyValues/mode/Original", "Renamed")
    assert all(path.read_bytes() == contents for path, contents in originals.items())
    model.save()
    assert json.loads(source.read_bytes())["propertyValues"][0]["name"] == "Renamed"
    assert json.loads(reference.read_bytes())["properties"][0]["value"] == "Renamed"


def test_full_solution_uses_loaded_empty_collections(rename_solution, monkeypatch):
    path = rename_solution.parent / "Base/Custom.json"
    empty = {"type": "properties", "properties": []}
    path.write_text(json.dumps(empty), encoding="utf-8")
    monkeypatch.setattr(factory, "_model", asyncio.run(factory.load_model(rename_solution)))
    client = TestClient(create_app())
    expected = [{"entityType": "properties", "sourceFile": "Base/Custom.json"}]

    def collections():
        response = client.get("/solution/full")
        assert response.status_code == 200, response.text
        return response.json()["empty_base_collections"]

    assert collections() == expected
    model = factory.get_model()
    model.add_entity("properties/Mode", {"displayName": "Mode"}, source_file="Base/Custom.json")
    assert collections() == []
    model.save()
    assert collections() == []
    saved = path.read_bytes()
    path.write_text(json.dumps(empty), encoding="utf-8")
    assert collections() == []
    path.write_text("{", encoding="utf-8")
    assert collections() == []
    path.write_bytes(saved)
    model.delete_entities("properties/Mode")
    model.save()
    assert collections() == expected
    assert client.post("/model/reload").status_code == 200
    assert collections() == expected
    path.write_bytes(saved)
    assert collections() == expected
    assert client.post("/model/reload").status_code == 200
    assert collections() == []


def test_property_value_patch_preserves_option_names(rename_solution, monkeypatch):
    path = rename_solution.parent / "Base/PropertyValues.json"
    row = {"property": "mode", "name": "Default", "owner": "keep"}
    path.write_text(
        json.dumps({"type": "propertyValues", "propertyValues": [row]}), encoding="utf-8"
    )
    monkeypatch.setattr(factory, "_model", asyncio.run(factory.load_model(rename_solution)))
    client = TestClient(create_app())
    patch = {"delete_extra_fields": ["owner"], "replace_extra_fields": "custom"}
    response = client.patch("/entities/propertyValues/mode/Default", json=patch)
    assert response.status_code == 200, response.text
    assert client.post("/model/save").status_code == 204
    assert json.loads(path.read_bytes())["propertyValues"] == [{**row, **patch}]
