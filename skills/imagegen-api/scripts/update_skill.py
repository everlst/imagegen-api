#!/usr/bin/env python3
"""Install/update ImageGen API and migrate model settings. Python 3.11+, stdlib only."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
import tomllib
from urllib.error import URLError
from urllib.request import Request, urlopen
import uuid
import zipfile

REPOSITORY = "everlst/imagegen-api"
SKILL_PATH = "skills/imagegen-api"
STATE_FILE = ".update-state.json"
MAX_DOWNLOAD = 32 * 1024 * 1024
DEFAULT_PROVIDER = "openai"
PROVIDER_MODEL_PATTERNS = {
    "openai": r"gpt-image-[\w.\-]+",
    "gemini": r"gemini-[\w.\-]+",
}
SUPPORTED_PROVIDERS = tuple(PROVIDER_MODEL_PATTERNS.keys())
GEMINI_DEFAULT_4K_MIGRATION = "gemini_default_image_size_4k"
PROVIDER_MIGRATIONS = {
    "openai": (),
    "gemini": (GEMINI_DEFAULT_4K_MIGRATION,),
}


class UpdateError(Exception):
    pass


def _version(value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise UpdateError("Invalid skill version; expected major.minor.patch.")
    return tuple(map(int, value.split(".")))


def normalize_provider(value: str) -> str:
    if not isinstance(value, str):
        raise UpdateError(f"Unsupported provider. Choose one of: {', '.join(SUPPORTED_PROVIDERS)}.")
    normalized = value.strip().lower()
    if normalized not in PROVIDER_MODEL_PATTERNS:
        raise UpdateError(f"Unsupported provider '{value}'. Choose one of: {', '.join(SUPPORTED_PROVIDERS)}.")
    return normalized


def _validate_models(models: object, provider: str) -> None:
    pattern = PROVIDER_MODEL_PATTERNS[provider]
    if not isinstance(models, dict) or set(models) != {"generate", "edit"} or any(
        not isinstance(model, str) or not re.fullmatch(pattern, model)
        for model in models.values()
    ):
        raise UpdateError(f"Release manifest must specify valid {provider} generation and edit models.")


def _validate_managed_names(names: object) -> None:
    if not isinstance(names, list) or len(names) != len(set(names)):
        raise UpdateError("Invalid managed file list.")
    required = {"SKILL.md", "config.example.toml", "scripts/image_gen.py", "scripts/update_skill.py"}
    if not required.issubset(names):
        raise UpdateError("Release is missing required skill files.")
    for name in names:
        if not isinstance(name, str):
            raise UpdateError("Release contains an invalid managed file path.")
        path = PurePosixPath(name)
        if (
            path.is_absolute() or ".." in path.parts or "\\" in name
            or str(path) != name or name in {STATE_FILE, "config.local.toml", "version.json"}
            or not (name in {".gitignore", "SKILL.md", "config.example.toml", "requirements.txt"}
                    or path.parts[0] in {"scripts", "references", "agents", "assets"})
        ):
            raise UpdateError("Release contains an invalid managed file path.")


def _validate_source_path(source_path: object, provider: str) -> None:
    if not isinstance(source_path, str):
        raise UpdateError("Release contains an invalid provider source path.")
    path = PurePosixPath(source_path)
    allowed_prefixes = (f"{SKILL_PATH}/", f"providers/{provider}/")
    if (
        path.is_absolute() or ".." in path.parts or "\\" in source_path
        or str(path) != source_path
        or not source_path.startswith(allowed_prefixes)
    ):
        raise UpdateError("Release contains an invalid provider source path.")


def validate_manifest(value: dict) -> dict:
    if not isinstance(value, dict) or value.get("schema") != 1 or value.get("name") != "imagegen-api":
        raise UpdateError("Unsupported imagegen-api release manifest.")
    _version(value.get("version"))
    provider = value.get("provider")
    if provider is not None:
        provider = normalize_provider(provider)
    _validate_models(value.get("models", {}), provider or DEFAULT_PROVIDER)
    _validate_managed_names(value.get("files"))
    providers = value.get("providers")
    if providers is not None:
        if not isinstance(providers, dict) or not providers:
            raise UpdateError("Release providers definition is invalid.")
        for provider_name, provider_spec in providers.items():
            normalized_name = normalize_provider(provider_name)
            if normalized_name != provider_name or not isinstance(provider_spec, dict):
                raise UpdateError("Release provider entry is invalid.")
            _validate_models(provider_spec.get("models", {}), normalized_name)
            file_map = provider_spec.get("files")
            if not isinstance(file_map, dict):
                raise UpdateError("Release provider files must map target paths to repository paths.")
            _validate_managed_names(list(file_map.keys()))
            for source_path in file_map.values():
                _validate_source_path(source_path, normalized_name)
        if "openai" in providers:
            if providers["openai"]["models"] != value["models"]:
                raise UpdateError("Release manifest top-level models must match providers.openai.models.")
            if set(providers["openai"]["files"].keys()) != set(value["files"]):
                raise UpdateError("Release manifest top-level files must match providers.openai.files.")
    return value


def _infer_provider_from_models(models: dict) -> str | None:
    values = [value for value in models.values() if isinstance(value, str) and value]
    if not values:
        return None
    for provider_name, pattern in PROVIDER_MODEL_PATTERNS.items():
        if all(re.fullmatch(pattern, value) for value in values):
            return provider_name
    return None


def detect_installed_provider(destination: Path) -> str | None:
    state_path = destination / STATE_FILE
    if state_path.exists() and not state_path.is_symlink():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            provider = state.get("provider")
            if provider in PROVIDER_MODEL_PATTERNS:
                return provider
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    version_path = destination / "version.json"
    if version_path.exists() and not version_path.is_symlink():
        try:
            manifest = json.loads(version_path.read_text(encoding="utf-8"))
            provider = manifest.get("provider")
            if provider in PROVIDER_MODEL_PATTERNS:
                return provider
            if isinstance(manifest.get("models"), dict):
                inferred = _infer_provider_from_models(manifest["models"])
                if inferred:
                    return inferred
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    config_path = destination / "config.local.toml"
    if config_path.exists() and not config_path.is_symlink():
        try:
            parsed_config = tomllib.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(parsed_config.get("models"), dict):
                inferred = _infer_provider_from_models(parsed_config["models"])
                if inferred:
                    return inferred
            defaults = parsed_config.get("defaults")
            if isinstance(defaults, dict):
                if any(key in defaults for key in ("thinking_level", "image_size", "aspect_ratio")):
                    return "gemini"
                if any(key in defaults for key in ("quality", "size")):
                    return "openai"
        except (OSError, ValueError, TypeError):
            pass
    if (destination / "SKILL.md").exists():
        return DEFAULT_PROVIDER
    return None


def _read_manifest(path: Path) -> dict:
    try:
        return validate_manifest(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise UpdateError(f"Cannot read release manifest at {path}.") from exc


def _download(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "imagegen-api-updater"})
    try:
        with urlopen(request, timeout=15) as response:
            payload = response.read(MAX_DOWNLOAD + 1)
    except (URLError, OSError) as exc:
        raise UpdateError(f"Cannot check/download {REPOSITORY}: {exc}. No image request was sent.") from exc
    if len(payload) > MAX_DOWNLOAD:
        raise UpdateError("Update download exceeds the size limit.")
    return payload


def latest_revision() -> str:
    # Git's read-only ref advertisement needs neither a Git executable nor a REST API token.
    advertisement = _download(f"https://github.com/{REPOSITORY}.git/info/refs?service=git-upload-pack")
    packets = []
    offset = 0
    while offset < len(advertisement):
        header = advertisement[offset:offset + 4]
        if not re.fullmatch(rb"[0-9a-fA-F]{4}", header):
            raise UpdateError("GitHub returned an invalid Git ref advertisement.")
        length = int(header, 16)
        if length == 0:
            packets.append(b"")
            offset += 4
        elif length >= 4 and offset + length <= len(advertisement):
            packets.append(advertisement[offset + 4:offset + length])
            offset += length
        else:
            raise UpdateError("GitHub returned a truncated Git ref advertisement.")
    if len(packets) < 4 or packets[:2] != [b"# service=git-upload-pack\n", b""] or packets[-1] != b"":
        raise UpdateError("GitHub returned an invalid Git service response.")
    for packet in packets[2:-1]:
        reference = packet.split(b"\x00", 1)[0].rstrip(b"\n")
        match = re.fullmatch(rb"([0-9a-f]{40}) refs/heads/main", reference)
        if match:
            return match.group(1).decode("ascii")
    raise UpdateError("GitHub did not advertise a valid main branch revision.")


def download_release(revision: str, provider: str = DEFAULT_PROVIDER) -> tuple[dict, dict[str, bytes]]:
    provider = normalize_provider(provider)
    payload = _download(f"https://codeload.github.com/{REPOSITORY}/zip/{revision}")
    repo_prefix = f"imagegen-api-{revision}/"
    skill_prefix = f"{repo_prefix}{SKILL_PATH}/"
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            def read_archive_entry(entry_path: str) -> bytes:
                info = archive.getinfo(entry_path)
                if stat.S_ISLNK(info.external_attr >> 16) or info.file_size > MAX_DOWNLOAD:
                    raise UpdateError("Release contains an invalid file.")
                return archive.read(info)

            manifest_bytes = read_archive_entry(skill_prefix + "version.json")
            manifest = validate_manifest(json.loads(manifest_bytes))
            providers = manifest.get("providers")
            if providers is not None:
                if provider not in providers:
                    raise UpdateError(f"Release {manifest['version']} does not include provider '{provider}'.")
                provider_spec = providers[provider]
                file_map = provider_spec["files"]
                files = {
                    target_name: read_archive_entry(repo_prefix + source_path)
                    for target_name, source_path in file_map.items()
                }
                resolved_manifest = {
                    "schema": manifest["schema"],
                    "name": manifest["name"],
                    "version": manifest["version"],
                    "provider": provider,
                    "models": dict(provider_spec["models"]),
                    "files": list(file_map.keys()),
                }
            else:
                if provider != DEFAULT_PROVIDER:
                    raise UpdateError(f"Release {manifest['version']} does not support provider '{provider}'.")
                files = {name: read_archive_entry(skill_prefix + name) for name in manifest["files"]}
                resolved_manifest = {
                    "schema": manifest["schema"],
                    "name": manifest["name"],
                    "version": manifest["version"],
                    "provider": DEFAULT_PROVIDER,
                    "models": dict(manifest["models"]),
                    "files": list(manifest["files"]),
                }
            validate_manifest(resolved_manifest)
            files["version.json"] = (json.dumps(resolved_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if sum(map(len, files.values())) > MAX_DOWNLOAD:
                raise UpdateError("Unpacked release exceeds the size limit.")
            return resolved_manifest, files
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise UpdateError("Downloaded release is incomplete or invalid; installed files were not changed.") from exc


def _replace_toml_table(
    text: str,
    before: dict,
    section: str,
    updated: dict[str, str],
    newline: str,
) -> str:
    table = f"[{section}]" + newline + newline.join(
        f"{json.dumps(key)} = {json.dumps(value, ensure_ascii=False)}" for key, value in updated.items()
    ) + newline + newline
    header = re.search(rf"(?m)^[ \t]*\[{re.escape(section)}\][ \t]*(?:#[^\r\n]*)?\r?$", text)
    if header:
        next_header = re.search(r"(?m)^[ \t]*\[", text[header.end():])
        end = header.end() + next_header.start() if next_header else len(text)
        return text[:header.start()] + table + text[end:]
    if section not in before:
        return text.rstrip("\r\n") + newline + newline + table
    raise ValueError()


def _update_section_values(
    text: str,
    before: dict,
    section: str,
    changes: dict[str, str],
    updated_section: dict[str, str],
    newline: str,
) -> str:
    header = re.search(rf"(?m)^[ \t]*\[{re.escape(section)}\][ \t]*(?:#[^\r\n]*)?\r?$", text)
    if not header:
        return _replace_toml_table(text, before, section, updated_section, newline)
    next_header = re.search(r"(?m)^[ \t]*\[", text[header.end():])
    end = header.end() + next_header.start() if next_header else len(text)
    body = text[header.end():end]
    for key, value in changes.items():
        pattern = re.compile(
            rf'(?m)^([ \t]*(?:{re.escape(key)}|"{re.escape(key)}")[ \t]*=[ \t]*)(?:"[^"\r\n]*"|\'[^\'\r\n]*\')([ \t]*(?:#[^\r\n]*)?)(\r?)$'
        )
        encoded = json.dumps(value, ensure_ascii=False)
        body, count = pattern.subn(lambda match: f"{match.group(1)}{encoded}{match.group(2)}{match.group(3)}", body)
        if count != 1:
            return _replace_toml_table(text, before, section, updated_section, newline)
    return text[:header.end()] + body + text[end:]


def migrate_config(
    original: bytes,
    models: dict[str, str],
    default_upgrades: dict[str, tuple[str, str]] | None = None,
) -> bytes:
    """Update [models] and optional one-time [defaults] upgrades while retaining credentials and other text."""
    try:
        text = original.decode("utf-8")
        before = tomllib.loads(text)
        previous = before.get("models", {})
        if not isinstance(previous, dict):
            raise ValueError()
        models_need_update = not all(previous.get(key) == value for key, value in models.items())
        previous_defaults = before.get("defaults", {})
        if not isinstance(previous_defaults, dict):
            raise ValueError()
        default_changes: dict[str, str] = {}
        if default_upgrades:
            for key, (old_value, new_value) in default_upgrades.items():
                current_value = previous_defaults.get(key)
                if isinstance(current_value, str) and current_value.strip().upper() == old_value.upper():
                    if current_value != new_value:
                        default_changes[key] = new_value
        if not models_need_update and not default_changes:
            return original
        newline = "\r\n" if "\r\n" in text else "\n"
        candidate = text
        expected = dict(before)
        if models_need_update:
            updated_models = dict(previous, **models)
            if any(not isinstance(value, str) for value in updated_models.values()):
                raise ValueError()
            candidate = _replace_toml_table(candidate, before, "models", updated_models, newline)
            expected["models"] = updated_models
        if default_changes:
            updated_defaults = dict(previous_defaults, **default_changes)
            if any(not isinstance(value, str) for value in updated_defaults.values()):
                raise ValueError()
            candidate = _update_section_values(candidate, before, "defaults", default_changes, updated_defaults, newline)
            expected["defaults"] = updated_defaults
        if tomllib.loads(candidate) != expected:
            raise ValueError()
        return candidate.encode("utf-8")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise UpdateError("Cannot safely migrate config.local.toml; use a standard [models] table. Original configuration retained.") from exc


def _atomic_write(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".imagegen-update-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def _lock(destination: Path):
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock = destination.parent / f".{destination.name}.update.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise UpdateError(f"An update lock exists: {lock}. Wait for the other updater; remove it only if that process has stopped.") from exc
    os.close(fd)
    try:
        yield
    finally:
        lock.unlink()


def _managed_path(destination: Path, name: str) -> Path:
    path = destination / name
    for component in [path, *path.parents]:
        if component == destination:
            break
        if component.is_symlink():
            raise UpdateError(f"Managed path is a symlink: {path}. No update applied.")
    return path


def _previous_managed_names(destination: Path) -> set[str]:
    names: set[str] = set()
    version_path = destination / "version.json"
    if version_path.exists() and not version_path.is_symlink():
        try:
            installed = _read_manifest(version_path)
            names.update(installed["files"])
        except UpdateError:
            pass
    state_path = destination / STATE_FILE
    if state_path.exists() and not state_path.is_symlink():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            hashes = state.get("hashes")
            if isinstance(hashes, dict):
                names.update(
                    name for name in hashes.keys()
                    if isinstance(name, str) and name not in {"version.json", STATE_FILE, "config.local.toml"}
                )
        except (OSError, ValueError, TypeError):
            pass
    return names


def _previous_migrations(destination: Path) -> set[str]:
    state_path = destination / STATE_FILE
    if state_path.exists() and not state_path.is_symlink():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            migrations = state.get("migrations")
            if isinstance(migrations, list):
                return {item for item in migrations if isinstance(item, str)}
        except (OSError, ValueError, TypeError):
            pass
    return set()


def apply_release(
    destination: Path,
    manifest: dict,
    files: dict[str, bytes],
    revision: str,
    config_path: Path | None = None,
    *,
    previous_provider: str | None = None,
) -> dict:
    """Caller holds the update lock. Back up before writes and roll back a failed apply."""
    target_provider = normalize_provider(manifest.get("provider", DEFAULT_PROVIDER))
    if previous_provider is None:
        previous_provider = detect_installed_provider(destination)
    provider_switched = previous_provider is not None and previous_provider != target_provider
    if (destination / "version.json").exists():
        installed = _read_manifest(destination / "version.json")
        if _version(manifest["version"]) < _version(installed["version"]):
            raise UpdateError("Remote release is older than the installed version; refusing a downgrade.")
    planned = {_managed_path(destination, name): data for name, data in files.items()}
    previous_names = _previous_managed_names(destination)
    obsolete_names = previous_names - set(files.keys())
    removals = [
        _managed_path(destination, name)
        for name in sorted(obsolete_names)
        if (destination / name).exists()
    ]
    local_config = destination / "config.local.toml"
    if local_config.is_symlink():
        raise UpdateError(f"Configuration is a symlink: {local_config}. Specify its resolved path explicitly.")
    configs = {local_config}
    external_config = None
    if config_path:
        resolved_external = config_path.expanduser().resolve()
        if resolved_external != local_config:
            if resolved_external.is_symlink():
                raise UpdateError(f"Configuration is a symlink: {resolved_external}. Specify its resolved path explicitly.")
            if provider_switched:
                raise UpdateError("Cannot migrate an external --config file while switching providers; configure a separate file for the new provider.")
            external_config = resolved_external
            configs.add(external_config)
    if provider_switched:
        planned[local_config] = files["config.example.toml"]
        gemini_default_4k_needed = False
        recorded_migrations = sorted(PROVIDER_MIGRATIONS[target_provider])
    else:
        previous_migrations = _previous_migrations(destination)
        gemini_default_4k_needed = (
            target_provider == "gemini" and GEMINI_DEFAULT_4K_MIGRATION not in previous_migrations
        )
        local_upgrades = {"image_size": ("1K", "4K")} if gemini_default_4k_needed and local_config.exists() else None
        original_local = local_config.read_bytes() if local_config.exists() else files["config.example.toml"]
        planned[local_config] = migrate_config(original_local, manifest["models"], default_upgrades=local_upgrades)
        recorded_migrations = sorted(previous_migrations | set(PROVIDER_MIGRATIONS[target_provider]))
    if external_config is not None:
        original_external = external_config.read_bytes() if external_config.exists() else files["config.example.toml"]
        external_upgrades = {"image_size": ("1K", "4K")} if gemini_default_4k_needed and external_config.exists() else None
        planned[external_config] = migrate_config(original_external, manifest["models"], default_upgrades=external_upgrades)
    state_path = _managed_path(destination, STATE_FILE)
    state = {
        "version": manifest["version"],
        "provider": target_provider,
        "revision": revision,
        "hashes": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }
    if recorded_migrations:
        state["migrations"] = recorded_migrations
    planned[state_path] = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode()
    changes = {path: data for path, data in planned.items() if not path.exists() or path.read_bytes() != data}
    affected_paths = list(changes.keys()) + removals
    previous = {
        path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.exists() else None
        for path in affected_paths
    }
    backup = None
    if any(path != state_path and value is not None for path, value in previous.items()):
        folder = destination.parent / f".{destination.name}-backups"
        folder.mkdir(mode=0o700, exist_ok=True)
        backup = folder / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.zip"
        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, value in previous.items():
                if value is not None:
                    label = str(path.relative_to(destination)) if path.is_relative_to(destination) else "external-config.toml"
                    archive.writestr(label, value[0])
    written = []
    removed = []
    try:
        for path, data in changes.items():
            mode = previous[path][1] if previous[path] else (0o600 if path in configs or path == state_path else 0o644)
            _atomic_write(path, data, mode)
            written.append(path)
        for path in removals:
            path.unlink()
            removed.append(path)
    except OSError as exc:
        for path in reversed(removed):
            if previous[path] is not None:
                _atomic_write(path, *previous[path])
        for path in reversed(written):
            if previous[path] is None:
                path.unlink()
            else:
                _atomic_write(path, *previous[path])
        raise UpdateError(f"Update failed and prior files were restored. Backup: {backup}") from exc
    return {
        "version": manifest["version"],
        "provider": target_provider,
        "models": manifest["models"],
        "revision": revision,
        "destination": str(destination),
        "changed": any(path != state_path for path in changes) or bool(removed),
        "provider_switched": provider_switched,
        "previous_provider": previous_provider if provider_switched else None,
        "config_reset": provider_switched and previous.get(local_config) is not None,
        "backup": str(backup) if backup else None,
        "automatic_updates": True,
    }


def update(destination: Path, config_path: Path | None = None, provider: str | None = None) -> dict:
    destination = destination.expanduser().resolve()
    with _lock(destination):
        previous_provider = detect_installed_provider(destination)
        target_provider = normalize_provider(provider) if provider is not None else (previous_provider or DEFAULT_PROVIDER)
        revision = latest_revision()
        files = None
        try:
            state = json.loads((destination / STATE_FILE).read_text(encoding="utf-8"))
            manifest = _read_manifest(destination / "version.json")
            names = [*manifest["files"], "version.json"]
            if (
                state["revision"] == revision
                and state.get("provider") == target_provider
                and manifest.get("provider") == target_provider
                and "providers" not in manifest
                and set(state["hashes"]) == set(names)
            ):
                candidate = {name: _managed_path(destination, name).read_bytes() for name in names}
                if all(hashlib.sha256(data).hexdigest() == state["hashes"][name] for name, data in candidate.items()):
                    files = candidate
        except (OSError, ValueError, KeyError, TypeError, UpdateError):
            pass
        if files is None:
            manifest, files = download_release(revision, target_provider)
        return apply_release(
            destination,
            manifest,
            files,
            revision,
            config_path,
            previous_provider=previous_provider,
        )


def install_destination() -> Path:
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    candidates = [codex_home / "skills/imagegen-api", Path.home() / ".agents/skills/imagegen-api"]
    existing = list(dict.fromkeys(path.resolve() for path in candidates if path.exists()))
    if len(existing) > 1:
        raise UpdateError("Multiple installations found; choose the active skill with --dest: " + ", ".join(map(str, existing)))
    return existing[0] if existing else candidates[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "update"])
    parser.add_argument("--dest", type=Path, help="Exact skill directory (existing installations are updated in place)")
    parser.add_argument("--config", type=Path, help="Also migrate a separately selected configuration")
    parser.add_argument(
        "--provider",
        type=str.lower,
        choices=list(SUPPORTED_PROVIDERS),
        help="Model provider route to install or switch to (openai or gemini)",
    )
    args = parser.parse_args()
    destination = args.dest or (install_destination() if args.command == "install" else Path(__file__).resolve().parents[1])
    if args.command == "update" and not (destination / "SKILL.md").exists():
        raise UpdateError("Cannot locate the installed skill. Use install or pass --dest.")
    result = update(destination, args.config, args.provider)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (UpdateError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
