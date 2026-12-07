"""Fixed SQL quality contract through HTTP, persistence and target generation."""

import json

import pytest
from fastapi.testclient import TestClient
from test_025_model_entity_ids import entity_data as _entity_data
from test_025_model_entity_ids import id_workspace as _id_workspace

from datam8 import factory
from datam8.api.app import create_app


@pytest.fixture
def quality_workspace(tmp_path, monkeypatch):
    return _id_workspace.__wrapped__(tmp_path, monkeypatch)


def check(**patch):
    return {
        "id": "id_required",
        "execution": "enforcement",
        "definition": {"type": "sql", "expression": "Id IS NOT NULL"},
        **patch,
    }


def test_native_json_schema_and_pydantic_roundtrip():
    from pathlib import Path

    from jsonschema import Draft7Validator

    from datam8.errors import Datam8ValidationError
    from datam8_model.quality import Quality, QualityCheck

    schema = json.loads(
        (Path(__file__).parents[1] / "datam8-model/schema/quality.json").read_text()
    )
    validator = Draft7Validator(schema)
    nested = {
        "flag": False,
        "number": 2.5,
        "text": "keep  spaces",
        "list": [None, {"nested": [True, 0]}],
    }
    valid = [
        check(),
        native_check("json", nested),
        native_check("json", {}),
        native_check("yaml", "key: |\n  preserve indentation\n"),
        native_check("text", "  arbitrary check text\n"),
        check(enabled=False, severity="info", onViolation="fail"),
        check(
            execution="monitoring", input={"type": "sql", "query": "SELECT 1", "onEmpty": "no_data"}
        ),
    ]
    invalid = [
        {"id": "missing", "execution": "enforcement"},
        native_check("json", []),
        native_check("json", [None, nested]),
        native_check("json", None),
        native_check("json", "opaque"),
        native_check("yaml", {}),
        native_check("unknown", []),
        check(definition={"type": "sql", "expression": " "}),
        check(execution="monitoring", onViolation="keep"),
        check(input={"type": "sql", "query": "SELECT 1"}),
        check(enabled=1),
        check(function="legacy"),
    ]
    for rule in valid + invalid:
        value = {"checks": [rule]}
        assert validator.is_valid(value) == (rule in valid)
        if rule in valid:
            parsed = Quality.model_validate_json(json.dumps(value))
            assert parsed.model_dump(mode="json", exclude_unset=True) == value
            assert Quality.from_dict(parsed.to_dict()).to_dict() == value
            assert QualityCheck.from_dict(rule).to_dict() == rule
            assert Quality.model_validate(parsed.model_dump()).to_dict() == value
            parsed.checks[0].description = "Updated metadata"
            assert parsed.checks[0].description == "Updated metadata"
            assert parsed.checks[0].execution.value == rule["execution"]
        else:
            with pytest.raises((ValueError, Datam8ValidationError)):
                Quality.model_validate(value)
            with pytest.raises((ValueError, Datam8ValidationError)):
                QualityCheck.model_validate(rule)


def native_check(format_, value, **patch):
    return check(definition={"type": "native", "format": format_, "value": value}, **patch)


def test_native_save_reload_clone_and_unrelated_patch_preserve_values(quality_workspace):
    factory.get_model()
    quality = {
        "checks": [
            check(),
            native_check(
                "json",
                {
                    "check": {
                        "function": "is_unique",
                        "arguments": {
                            "columns": ["Id"],
                            "nulls_distinct": True,
                            "opaque": {"null": None, "list": [False, 2.5, "x"]},
                        },
                    }
                },
                id="unique",
            ),
            native_check(
                "json", {"items": [None, True, 2.5, {"n": 9007199254740993}]}, id="nested"
            ),
            native_check("yaml", "key: |\n  keep whitespace\r\n", id="yaml", enabled=False),
            native_check("text", "  raw text\n", id="text", severity="info", onViolation="keep"),
        ]
    }
    with TestClient(create_app()) as client:
        url = "/entities/modelEntities/Raw/Existing"
        response = client.patch(url, json={"quality": quality})
        assert response.status_code == 200, response.text
        assert response.json()["item"]["entity"]["quality"] == quality
        assert client.post("/model/save").status_code == 204
        assert client.post("/model/reload").status_code == 200
        loaded = client.get("/solution/full")
        assert loaded.status_code == 200, loaded.text
        assert (
            next(
                w["entity"]["quality"]
                for w in loaded.json()["model_entities"]
                if w["entity"]["name"] == "Existing"
            )
            == quality
        )
        assert client.patch(url, json={"description": "Preserve quality"}).status_code == 200
        response = client.put(
            "/entities/clone",
            json={"locator": "modelEntities/Raw/Existing", "newLocator": "modelEntities/Raw/Copy"},
        )
        assert response.status_code == 200, response.text
        assert factory.get_model().modelEntities.get("Raw/Copy").entity.quality.to_dict() == quality
    assert (
        json.loads((quality_workspace.parent / "model/Raw/Existing.json").read_text())["quality"]
        == quality
    )


def test_native_json_root_array_is_rejected_on_write_and_reload(quality_workspace):
    factory.get_model()
    quality = {"checks": [native_check("json", [{"columns": ["Id"]}])]}
    with TestClient(create_app()) as client:
        response = client.patch("/entities/modelEntities/Raw/Existing", json={"quality": quality})
        assert response.status_code == 400, response.text
        assert response.json()["details"]["field"] == "quality.checks.id_required.definition.value"
        assert "Native JSON must be an object at the root" in response.json()["message"]

        model_file = quality_workspace.parent / "model/Raw/Existing.json"
        entity = json.loads(model_file.read_text(encoding="utf-8"))
        entity["quality"] = quality
        contents = json.dumps(entity).encode("utf-8")
        model_file.write_bytes(contents)
        response = client.post("/model/reload")
        assert response.status_code == 400, response.text
        assert "Native JSON must be an object at the root" in response.json()["message"]
        assert model_file.read_bytes() == contents
        assert factory.get_model().modelEntities.get("Raw/Existing").entity.quality is None


def test_fixed_quality_validation_is_atomic_before_coercion(quality_workspace):
    model = factory.get_model()
    quality = {"checks": [check()], "maxFailureRatePct": 5}
    url = "/entities/modelEntities/Raw/Existing"
    with TestClient(create_app()) as client:
        assert client.patch(url, json={"quality": quality}).status_code == 200
        for bad in [
            {"checks": [check(), check()]},
            {"checks": [check(definition={"type": "sql", "expression": "  "})]},
            {"checks": [check(definition={})]},
            {"checks": [check(function="is_not_null")]},
            {"checks": [check(arguments={})]},
            {
                "checks": [
                    {
                        "id": "native",
                        "execution": "enforcement",
                        "function": "is_not_null",
                        "arguments": [],
                    }
                ]
            },
            {"checks": [check(severity="warn")]},
            {"checks": [check(severity=None)]},
            {"checks": [check(execution="unknown")]},
            {"checks": [check(sql="SELECT 1")]},
            {"checks": [check(onEmpty="evaluate")]},
            {"checks": [], "settings": {}},
            {"checks": [], "maxFailureRatePct": -1},
            {"checks": [], "maxFailureRatePct": True},
            {"checks": [], "maxFailureRatePct": "5"},
            {"checks": [], "maxFailureRatePct": None},
            {"checks": [], "references": {"ref": {"entityId": True}}},
            {"checks": [], "references": {"ref": {"entityId": "1"}}},
            {"checks": [], "references": {"ref": {"entityId": 1, "table": "x"}}},
        ]:
            response = client.patch(url, json={"quality": bad})
            assert response.status_code == 400, (bad, response.text)
            assert response.json()["code"] == "validation_error"
            assert (
                model.modelEntities.get("Raw/Existing").entity.quality.model_dump(
                    mode="json", exclude_unset=True
                )
                == quality
            )
        assert client.post("/model/save").status_code == 204
        assert client.post("/model/reload").status_code == 200
    assert (
        json.loads((quality_workspace.parent / "model/Raw/Existing.json").read_text())["quality"]
        == quality
    )


def test_generation_preflight_keeps_previous_output(quality_workspace):
    from datam8 import generate
    from datam8.errors import Datam8ValidationError
    from datam8_model.solution import GeneratorTarget

    model = factory.get_model()
    wrapper = model.modelEntities.get("Raw/Existing")
    wrapper.update(quality={"checks": [check()]})
    object.__setattr__(
        wrapper.entity.quality,
        "checks",
        [*wrapper.entity.quality.checks, *wrapper.entity.quality.checks],
    )
    model.solution.generatorTargets.append(
        GeneratorTarget(name="docs", sourcePath="generate/docs", outputPath="output/docs")
    )
    output = quality_workspace.parent / "output/docs/keep.txt"
    output.parent.mkdir(parents=True)
    output.write_text("existing")
    with pytest.raises(Datam8ValidationError):
        generate.generate_output(
            model, target="docs", payloads=[], generate_all=False, clean_output=True
        )
    assert output.read_text() == "existing"


def test_create_clone_and_unrelated_updates_preserve_optional_fields(quality_workspace):
    model = factory.get_model()
    with TestClient(create_app()) as client:
        payload = _entity_data("New")
        payload["quality"] = {"checks": [check()]}
        response = client.put("/entities/modelEntities/Raw/New", json=payload)
        assert response.status_code == 200, response.text
        response = client.put(
            "/entities/clone",
            json={"locator": "modelEntities/Raw/New", "newLocator": "modelEntities/Raw/Copy"},
        )
        assert response.status_code == 200, response.text
        assert (
            model.modelEntities.get("Raw/Copy").entity.quality.checks[0].definition.expression
            == "Id IS NOT NULL"
        )
        attributes = payload["attributes"]
        attributes[0]["dateDeleted"] = "2026-01-02T00:00:00Z"
        response = client.patch("/entities/modelEntities/Raw/New", json={"attributes": attributes})
        assert response.status_code == 200, response.text
        assert (
            model.modelEntities.get("Raw/New").entity.quality.model_dump(
                mode="json", exclude_unset=True
            )
            == payload["quality"]
        )


def test_sql_is_opaque_to_core_and_all_checks_can_be_deleted(quality_workspace):
    factory.get_model()
    url = "/entities/modelEntities/Raw/Existing"
    with TestClient(create_app()) as client:
        for expression in [
            "Id IS NULL OR COUNT(*) OVER (PARTITION BY Id) = 1",
            "invalid SQL is a target concern",
        ]:
            for execution in ["enforcement", "monitoring"]:
                quality = {
                    "checks": [
                        check(
                            definition={"type": "sql", "expression": expression},
                            execution=execution,
                        )
                    ]
                }
                assert client.patch(url, json={"quality": quality}).status_code == 200
                assert client.post("/model/save").status_code == 204
                assert client.post("/model/reload").status_code == 200
                assert (
                    json.loads((quality_workspace.parent / "model/Raw/Existing.json").read_text())[
                        "quality"
                    ]
                    == quality
                )
        quality = {
            "checks": [
                check(
                    execution="monitoring",
                    definition={"type": "sql", "expression": "contact_email IS NOT NULL"},
                    input={
                        "type": "sql",
                        "query": "SELECT Id, Email AS contact_email FROM {target} WHERE IsActive = true",
                        "onEmpty": "no_data",
                    },
                )
            ],
        }
        assert client.patch(url, json={"quality": quality}).status_code == 200
        assert client.patch(url, json={"quality": {"checks": []}}).status_code == 200
        assert client.post("/model/save").status_code == 204
        assert client.post("/model/reload").status_code == 200
        assert factory.get_model().modelEntities.get("Raw/Existing").entity.quality.checks == []


def test_two_targets_interpret_the_same_sql_model_without_dqx_in_core(quality_workspace):
    from datam8_model.solution import GeneratorTarget

    model = factory.get_model()
    for name, prefix in [("engine_a", "ASSERT "), ("engine_b", "EXPECT ")]:
        directory = quality_workspace.parent / "generate" / name
        (directory / "__modules").mkdir(parents=True)
        (directory / (name + ".jinja2")).write_text("{{ data }}")
        (directory / "__modules/payload.py").write_text(
            "from pathlib import Path\nfrom datam8.generate import BasePayload,register_payload\n"
            f'@register_payload("{name}.jinja2")\ndef payload(model,cache):\n'
            " expression=model.modelEntities.get('Raw/Existing').entity.quality.checks[0].definition.expression\n"
            f" return [BasePayload(data={prefix!r}+expression,output_path=Path('result.txt'))]\n"
        )
        model.solution.generatorTargets.append(
            GeneratorTarget(name=name, sourcePath=f"generate/{name}", outputPath=f"output/{name}")
        )
    with TestClient(create_app()) as client:
        assert (
            client.patch(
                "/entities/modelEntities/Raw/Existing", json={"quality": {"checks": [check()]}}
            ).status_code
            == 200
        )
        for name, prefix in [("engine_a", "ASSERT "), ("engine_b", "EXPECT ")]:
            response = client.post("/model/generate", json={"target": name, "cleanOutput": True})
            assert response.status_code == 200, response.text
            assert (
                quality_workspace.parent / f"output/{name}/result.txt"
            ).read_text().strip() == prefix + "Id IS NOT NULL"


def test_target_capability_error_reaches_generation_api(quality_workspace):
    from datam8_model.solution import GeneratorTarget

    model = factory.get_model()
    model.modelEntities.get("Raw/Existing").update(
        quality={"checks": [native_check("yaml", "key: value")]}
    )
    source = quality_workspace.parent / "generate" / "example"
    (source / "__modules").mkdir(parents=True)
    (source / "__modules/payload.py").write_text(
        "from datam8.errors import Datam8ValidationError\n"
        "from datam8.generate import register_payload\n"
        '@register_payload("target.jinja2")\ndef example(model, cache):\n'
        ' raise Datam8ValidationError(message="Example requires JSON", '
        'details={"checkId": "id_required", "field": "definition"})\n'
    )
    model.solution.generatorTargets.append(
        GeneratorTarget(name="example", sourcePath="generate/example", outputPath="output/example")
    )
    with TestClient(create_app()) as client:
        response = client.post("/model/generate", json={"target": "example"})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "validation_error"
    assert response.json()["message"] == "Example requires JSON"
    assert response.json()["details"]["checkId"] == "id_required"
