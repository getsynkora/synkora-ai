"""Load-test targets are SSRF-checked, generated k6 JS escapes all values, docker runs are isolated."""

import json
import os
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.config.settings import settings
from src.schemas.load_testing import CreateLoadTestRequest, UpdateLoadTestRequest
from src.services.load_testing.k6_executor import K6Executor
from src.services.load_testing.k6_generator import K6ScriptGenerator

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:5001/x", "http://localhost/x", "http://169.254.169.254/", "file:///etc/passwd", "gopher://x"],
)
def test_schema_rejects_unsafe_targets(url):
    with pytest.raises(ValidationError):
        CreateLoadTestRequest(name="t", target_url=url)
    with pytest.raises(ValidationError):
        UpdateLoadTestRequest(target_url=url)


def test_schema_accepts_public_target():
    assert CreateLoadTestRequest(name="t", target_url="https://api.openai.com/v1/chat/completions").target_url
    assert UpdateLoadTestRequest(target_url=None).target_url is None


def _load_test(url):
    lt = MagicMock()
    lt.target_url = url
    lt.target_type = "openai_compatible"
    lt.get_auth_config.return_value = {}
    lt.load_config = {"executor": "ramping-vus", "max_vus": 20, "think_time_min_ms": 1}
    lt.request_config = {}
    return lt


def test_generator_json_encodes_interpolated_values():
    url = "https://api.example.com/v1';import('http://x');//"
    with patch("src.services.security.url_validator.resolve_hostname", return_value=["93.184.216.34"]):
        script = K6ScriptGenerator(_load_test(url), []).generate()
    assert f"const TARGET_URL = {json.dumps(url)};" in script
    assert 'executor: "ramping-vus"' in script
    assert "maxVUs: 20" in script


@pytest.mark.parametrize(
    "load_config",
    [
        {"executor": "ramping-vus'};require('x');//"},
        {"max_vus": "1;evil()"},
        {"think_time_min_ms": "1"},
        {"stages": [{"duration": "30s'};evil()//", "target": 1}]},
    ],
)
def test_generator_refuses_load_config_that_is_not_plain_values(load_config):
    lt = _load_test("https://api.example.com/v1")
    lt.load_config = load_config
    with patch("src.services.security.url_validator.resolve_hostname", return_value=["93.184.216.34"]):
        with pytest.raises(ValueError):
            K6ScriptGenerator(lt, []).generate()


def test_generator_rejects_private_target_at_runtime():
    with patch("src.services.security.url_validator.resolve_hostname", return_value=["10.0.0.5"]):
        with pytest.raises(ValueError):
            K6ScriptGenerator(_load_test("https://internal.example/x"), []).generate()


@pytest.mark.asyncio
@pytest.mark.parametrize("host_network", [False, True])
async def test_docker_run_isolated(monkeypatch, host_network):
    monkeypatch.setattr(settings, "load_test_k6_host_network", host_network, raising=False)
    seen = {}

    async def fake_exec(*cmd, **kw):
        seen["cmd"] = list(cmd)
        mount = cmd[cmd.index("-v") + 1]
        seen["dir"] = mount.split(":")[0]
        seen["files"] = os.listdir(seen["dir"])
        proc = MagicMock()

        async def _empty():
            if False:
                yield b""

        proc.stdout = _empty()
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        return proc

    with patch("asyncio.create_subprocess_exec", fake_exec):
        await K6Executor(uuid4(), "export default function(){}").execute_docker()

    cmd = seen["cmd"]
    assert cmd[cmd.index("-v") + 1].endswith(":/scripts:ro")
    assert seen["files"] == ["script.js"]
    assert ("host" in cmd) is host_network
    assert not os.path.exists(seen["dir"])
