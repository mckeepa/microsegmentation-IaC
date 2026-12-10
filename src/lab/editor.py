"""Validated, optimistic edits of lab definitions and blueprint files."""

import hashlib
import os
import re
import tempfile
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import urlparse

import yaml
from ruamel.yaml import YAML

from lab import vms
from lab.config import ConfigError, load_config, load_labd_config

LOCK = RLock()
NAME = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")
USER = re.compile(r"^[a-z_][a-z0-9_-]*[$]?$")


class EditConflict(Exception):
    """A definition changed since it was loaded or cannot safely be changed."""


def _name(value: str, kind: str) -> str:
    if len(value) > 63 or not NAME.fullmatch(value):
        raise ConfigError(f"{kind} must be a DNS label of at most 63 lowercase characters")
    return value


def _revision(*contents: str) -> str:
    digest = hashlib.sha256()
    for content in contents:
        raw = content.encode()
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _read(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ConfigError(f"refusing missing or symlinked file: {path}")
    return path.read_text()


def _write(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ConfigError(f"refusing symlinked file: {path}")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _yaml() -> YAML:
    parser = YAML()
    parser.preserve_quotes = True
    parser.width = 100
    return parser


def _dump(parser: YAML, data: Any) -> str:
    output = StringIO()
    parser.dump(data, output)
    return output.getvalue()


def blueprint_names() -> list[str]:
    return sorted(
        p.name
        for p in vms.BLUEPRINTS_DIR.iterdir()
        if p.is_dir()
        and not p.is_symlink()
        and NAME.fullmatch(p.name)
        and (p / "blueprint.yaml").is_file()
        and (p / "user-data.yaml").is_file()
    )


def blueprint(name: str) -> dict[str, Any]:
    folder = vms.BLUEPRINTS_DIR / _name(name, "blueprint name")
    if folder.is_symlink():
        raise ConfigError("refusing symlinked blueprint directory")
    spec_text = _read(folder / "blueprint.yaml")
    template = _read(folder / "user-data.yaml")
    spec = yaml.safe_load(spec_text)
    if not isinstance(spec, dict):
        raise ConfigError(f"{name}: blueprint must be a mapping")
    return {
        "name": name,
        "image_url": spec.get("image_url"),
        "image_sha256": spec.get("image_sha256"),
        "os": spec.get("os"),
        "user": spec.get("user"),
        "user_data_template": template,
        "revision": _revision(spec_text, template),
    }


def save_blueprint(data: dict[str, Any], revision: str | None) -> dict[str, Any]:
    name = _name(data["name"], "blueprint name")
    url = urlparse(data["image_url"])
    if url.scheme != "https" or not url.netloc or url.username or url.password:
        raise ConfigError("image URL must be an HTTPS URL without credentials")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", data["image_sha256"]):
        raise ConfigError("image SHA-256 must contain exactly 64 hexadecimal characters")
    if not data["os"].strip() or not USER.fullmatch(data["user"]):
        raise ConfigError("OS and a valid guest username are required")
    template = data["user_data_template"]
    if not template.startswith("#cloud-config"):
        raise ConfigError("user-data must start with #cloud-config")
    try:
        rendered = template.format(hostname="test-vm", user=data["user"], ssh_public_key="test-key")
        if not isinstance(yaml.safe_load(rendered), dict):
            raise ConfigError("rendered user-data must be a YAML mapping")
    except (ValueError, KeyError, IndexError, yaml.YAMLError) as error:
        raise ConfigError(f"invalid cloud-init template: {error}") from error
    folder = vms.BLUEPRINTS_DIR / name
    with LOCK:
        if folder.is_symlink():
            raise ConfigError("refusing symlinked blueprint directory")
        if revision is None:
            if folder.exists():
                raise EditConflict(f"blueprint {name} already exists")
            spec_text = ""
        else:
            current = blueprint(name)
            if current["revision"] != revision:
                raise EditConflict("blueprint changed since it was loaded; reload before saving")
            spec_text = _read(folder / "blueprint.yaml")
        parser = _yaml()
        spec = parser.load(spec_text) if spec_text else {}
        for key in ("image_url", "image_sha256", "os", "user"):
            spec[key] = data[key]
        updated_spec = _dump(parser, spec)
        if revision is None:
            with tempfile.TemporaryDirectory(prefix=".blueprint-", dir=vms.BLUEPRINTS_DIR) as tmp:
                staging = Path(tmp) / name
                staging.mkdir()
                _write(staging / "blueprint.yaml", updated_spec)
                _write(staging / "user-data.yaml", template)
                staging.rename(folder)
        else:
            original_template = _read(folder / "user-data.yaml")
            _write(folder / "user-data.yaml", template)
            try:
                _write(folder / "blueprint.yaml", updated_spec)
            except (OSError, ConfigError):
                _write(folder / "user-data.yaml", original_template)
                raise
        return blueprint(name)


def definitions() -> dict[str, Any]:
    path = Path(load_labd_config().lab_yaml)
    text = _read(path)
    config = load_config(path)
    return {
        "outer_vm": asdict(config.outer_vm),
        "vms": [asdict(vm) for vm in config.vms],
        "revision": _revision(text),
    }


def save_vm(data: dict[str, Any], revision: str, original_name: str | None) -> dict[str, Any]:
    name = _name(data["name"], "VM name")
    _name(data["segment"], "segment")
    _name(data["blueprint"], "blueprint name")
    if data["blueprint"] not in blueprint_names():
        raise ConfigError("selected blueprint does not exist")
    if (
        not data["ports"]
        or any(
            not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535
            for port in data["ports"]
        )
        or len(set(data["ports"])) != len(data["ports"])
    ):
        raise ConfigError("ports must be unique integers between 1 and 65535")
    if original_name is not None and original_name != name:
        raise ConfigError("renaming a VM is not supported")
    path = Path(load_labd_config().lab_yaml)
    with LOCK:
        text = _read(path)
        if _revision(text) != revision:
            raise EditConflict("lab definition changed since it was loaded; reload before saving")
        load_config(path)
        parser = _yaml()
        raw = parser.load(text)
        if raw.get("vms") is None:
            raw["vms"] = []
        entries = raw["vms"]
        existing = next((entry for entry in entries if entry.get("name") == name), None)
        if original_name is None and existing is not None:
            raise EditConflict(f"VM {name} already exists")
        if original_name is not None and existing is None:
            raise EditConflict(f"VM {name} no longer exists")
        if existing is None:
            existing = {}
            entries.append(existing)
        for key in ("name", "blueprint", "segment", "ports", "run"):
            existing[key] = data[key]
        existing["size"] = data["size"]
        if data.get("rdp") is None:
            existing.pop("rdp", None)
        else:
            existing["rdp"] = data["rdp"]
        output = _dump(parser, raw)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent) as candidate:
            candidate.write(output)
            candidate.flush()
            load_config(Path(candidate.name))
        _write(path, output)
        return definitions()


def save_outer_resources(memory_gib: int, disk_gib: int, revision: str) -> None:
    path = Path(load_labd_config().lab_yaml)
    with LOCK:
        text = _read(path)
        if _revision(text) != revision:
            raise EditConflict("lab definition changed; reload before resizing")
        parser = _yaml()
        raw = parser.load(text)
        raw["outer_vm"]["memory_gib"] = memory_gib
        raw["outer_vm"]["disk_gib"] = disk_gib
        output = _dump(parser, raw)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent) as candidate:
            candidate.write(output)
            candidate.flush()
            load_config(Path(candidate.name))
        _write(path, output)
