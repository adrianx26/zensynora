from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_published_compose_services_bind_to_loopback_by_default():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    assert compose["services"]["zensynora"]["ports"] == [
        "${ZENSYNORA_BIND_ADDRESS:-127.0.0.1}:${ZENSYNORA_PORT:-8000}:8000",
        "${ZENSYNORA_BIND_ADDRESS:-127.0.0.1}:${ZENSYNORA_WEBHOOK_PORT:-8080}:8080",
    ]
    assert compose["services"]["redis"]["ports"] == [
        "${REDIS_BIND_ADDRESS:-127.0.0.1}:${REDIS_PORT:-6379}:6379"
    ]
    assert compose["services"]["ollama"]["ports"] == [
        "${OLLAMA_BIND_ADDRESS:-127.0.0.1}:${OLLAMA_PORT:-11434}:11434"
    ]


def test_remote_application_bind_setting_is_documented():
    guide = (ROOT / "docs" / "backends_guide.md").read_text(encoding="utf-8")
    assert "ZENSYNORA_BIND_ADDRESS=0.0.0.0" in guide
