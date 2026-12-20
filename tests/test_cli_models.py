"""Model discovery and configuration without provider calls or role side effects."""

import json

from fastapi.testclient import TestClient

import tests_helper
from agent_kanban_pm.app import app
from agent_kanban_pm.runtime import adapter_loader, model_catalog
from agent_kanban_pm.runtime.model_selection import model_arguments


def test_catalog_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    directory = tmp_path / "cache" / "model-catalog"
    directory.mkdir(parents=True)
    (directory / "snapshot.json").write_text(
        json.dumps(
            {
                "catalog": {
                    "surface": "cc",
                    "config": {
                        "models": [{"id": "visible", "section": "main"}, {"id": "retired", "section": "deprecated"}]
                    },
                }
            }
        )
    )
    for name, lines in [("agy", "--model NAME\ncli-model\\tModel"), ("opencode", "provider/test-model")]:
        path = tmp_path / name
        path.write_text("#!/bin/sh\nprintf '%b' '" + lines + "\\n'\n")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        worker = client.post(
            "/entities/register/agent", json={"name": "Model Test Worker", "entity_type": "agent"}, headers=headers
        ).json()
        assert (
            client.put(
                "/clis/claude/models", headers={"X-Entity-ID": str(worker["id"])}, json={"custom_models": []}
            ).status_code
            == 403
        )
        rows = client.get("/clis/models", headers=headers).json()
        by_name = {r["agent"]: r for r in rows}
        assert "gemini" not in by_name
        assert by_name["claude"]["discovered_models"] == ["visible"]
        assert by_name["opencode"]["available_models"] == ["provider/test-model"]
        assert client.get("/clis/agy/models", headers=headers).json()["available_models"] == ["cli-model"]
        assert client.get("/clis/unknown/models", headers=headers).status_code == 404
        assert client.get("/clis/gemini/models", headers=headers).status_code == 404
        url = "/clis/claude/models"
        response = client.put(url, headers=headers, json={"custom_models": ["custom", "custom"]})
        assert response.status_code == 200, response.text
        assert response.json()["available_models"] == ["visible", "custom"]
        assert client.get(url, headers=headers).json()["custom_models"] == ["custom"]
        for payload in (
            {"custom_models": ["--bad"]},
            {"custom_models": ["fine"], "model_flag": "--unsafe"},
            {"custom_models": ["fine"], "command": "other"},
        ):
            assert client.put(url, headers=headers, json=payload).status_code == 422
        assert client.put(url, headers=headers, json={"custom_models": []}).json()["available_models"] == ["visible"]
        # Exercise a CLI without a bundled adapter regardless of the supported tool list.
        monkeypatch.setattr(
            adapter_loader, "POPULAR_CLI_TOOLS", [*adapter_loader.POPULAR_CLI_TOOLS, ("test-cli", "Test CLI")]
        )
        url = "/clis/test-cli/models"
        assert client.get(url, headers=headers).json()["native_flag"] is None
        assert client.put(url, headers=headers, json={"custom_models": ["foo"]}).status_code == 422
        assert client.put(url, headers=headers, json={"custom_models": ["foo"], "model_flag": "-m"}).status_code == 200
        adapters = model_catalog.cli_adapters()
        assert model_arguments(adapters["test-cli"], "foo") == ["-m", "foo"]
        assert model_arguments(adapters["antigravity"], "cli-model") == ["--model", "cli-model"]
        assert model_arguments(adapters["antigravity"], "antigravity-default") == []
        assert client.put(url, headers=headers, json={"custom_models": []}).status_code == 200
