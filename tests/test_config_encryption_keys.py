import pytest


def test_env_key_has_same_priority_for_load_and_creation(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    from myclaw import config_encryption as encryption

    env_key = Fernet.generate_key().decode()
    stored_key = Fernet.generate_key().decode()
    key_file = tmp_path / ".myclaw" / ".config_key"
    key_file.parent.mkdir()
    key_file.write_text(stored_key, encoding="utf-8")
    monkeypatch.setattr(encryption, "KEY_FILE", key_file)
    monkeypatch.setattr(encryption, "_get_keyring_password", lambda: stored_key)
    monkeypatch.setenv("ZENSYNORA_CONFIG_KEY", env_key)

    assert encryption._load_key() == env_key
    assert encryption._get_or_create_key() == env_key


def test_invalid_env_key_is_validated_then_falls_back_to_stored_key(monkeypatch):
    from cryptography.fernet import Fernet
    from myclaw import config_encryption as encryption

    stored_key = Fernet.generate_key().decode()
    monkeypatch.setenv("ZENSYNORA_CONFIG_KEY", "not-a-fernet-key")
    monkeypatch.setattr(encryption, "_get_keyring_password", lambda: stored_key)

    assert encryption._load_key() == stored_key
    assert encryption._get_or_create_key() == stored_key


def test_invalid_key_file_is_not_replaced(monkeypatch, tmp_path):
    from myclaw import config_encryption as encryption

    key_file = tmp_path / ".myclaw" / ".config_key"
    key_file.parent.mkdir()
    key_file.write_text("corrupt", encoding="utf-8")
    monkeypatch.setattr(encryption, "KEY_FILE", key_file)
    monkeypatch.setattr(encryption, "_get_keyring_password", lambda: None)
    monkeypatch.delenv("ZENSYNORA_CONFIG_KEY", raising=False)

    with pytest.raises(ValueError, match="contains an invalid key"):
        encryption._load_key()
    with pytest.raises(ValueError, match="contains an invalid key"):
        encryption._get_or_create_key()
    assert key_file.read_text(encoding="utf-8") == "corrupt"


@pytest.mark.parametrize("source", ["environment", "keyring", "file"])
def test_prefixed_keys_support_encryption_and_decryption(monkeypatch, tmp_path, source):
    from cryptography.fernet import Fernet
    from myclaw import config_encryption as encryption

    key = Fernet.generate_key().decode()
    key_file = tmp_path / ".config_key"
    monkeypatch.setattr(encryption, "KEY_FILE", key_file)
    monkeypatch.setattr(encryption, "_get_keyring_password", lambda: None)
    monkeypatch.delenv("ZENSYNORA_CONFIG_KEY", raising=False)
    if source == "environment":
        monkeypatch.setenv("ZENSYNORA_CONFIG_KEY", f"base64:{key}")
    elif source == "keyring":
        monkeypatch.setattr(encryption, "_get_keyring_password", lambda: f"base64:{key}")
    else:
        key_file.write_text(f"base64:{key}", encoding="utf-8")
    config = tmp_path / "config.json"
    config.write_text('{"secret": "preserved"}', encoding="utf-8")

    encryption.encrypt_config(config)

    assert encryption._load_key() == key
    assert encryption.is_encrypted(config)
    assert encryption.load_encrypted_or_plain(config) == {"secret": "preserved"}
    encrypted = config.read_text(encoding="utf-8")
    encryption.encrypt_config(config)
    assert config.read_text(encoding="utf-8") == encrypted
    encryption.decrypt_config(config)
    assert config.read_text(encoding="utf-8") == '{"secret": "preserved"}'
