"""Offline release/CLI regression tests; never read real user configuration."""

from __future__ import annotations

from contextlib import contextmanager
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import URLError
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills/imagegen-api"
GEMINI_SOURCE = ROOT / "providers/gemini"
SPEC = importlib.util.spec_from_file_location("tested_updater", SOURCE / "scripts/update_skill.py")
UPDATER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(UPDATER)
REVISION = "a" * 40
REFS_URL = f"https://github.com/{UPDATER.REPOSITORY}.git/info/refs?service=git-upload-pack"
OLD_CONFIG = b'''# Private configuration (test values only)
[api]
base_url = "https://images.example.invalid/v1"
api_key = "fake-regression-key"

[models]
generate = "gpt-image-2.5-flare"
edit = "gpt-image-2.5-sunburst"

[defaults]
quality = "high"
size = "1024x1024"
output_format = "png"
'''
OLD_GEMINI_CONFIG = b'''# Private Gemini configuration (test values only)
[api]
base_url = "https://gemini.example.invalid/v1beta"
api_key = "fake-gemini-key"

[models]
generate = "gemini-3.1-flash-image"
edit = "gemini-3.1-flash-image"

[defaults]
thinking_level = "high"
image_size = "2K"
aspect_ratio = "16:9"
output_format = "png"
'''


def repo_release():
    manifest = json.loads((SOURCE / "version.json").read_text())
    repo_files = {"skills/imagegen-api/version.json": (SOURCE / "version.json").read_bytes()}
    for provider_spec in manifest["providers"].values():
        for source_path in provider_spec["files"].values():
            repo_files[source_path] = (ROOT / source_path).read_bytes()
    return manifest, repo_files


def expected_installed(manifest, repo_files, provider="openai"):
    provider_spec = manifest["providers"][provider]
    resolved_manifest = {
        "schema": manifest["schema"],
        "name": manifest["name"],
        "version": manifest["version"],
        "provider": provider,
        "models": dict(provider_spec["models"]),
        "files": list(provider_spec["files"].keys()),
    }
    installed_files = {
        target_name: repo_files[source_path]
        for target_name, source_path in provider_spec["files"].items()
    }
    installed_files["version.json"] = (
        json.dumps(resolved_manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    return resolved_manifest, installed_files


def archive_bytes(repo_files, revision=REVISION):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for repo_path, data in repo_files.items():
            archive.writestr(f"imagegen-api-{revision}/{repo_path}", data)
    return stream.getvalue()


def git_advertisement(revision=REVISION, branch="main"):
    """Git smart HTTP v0 advertisement, including exact hexadecimal packet sizes."""
    def packet(payload):
        return f"{len(payload) + 4:04x}".encode() + payload
    return (
        packet(b"# service=git-upload-pack\n") + b"0000"
        + packet(f"{revision} HEAD\0multi_ack thin-pack side-band side-band-64k ofs-delta symref=HEAD:refs/heads/{branch} agent=git/test\n".encode())
        + packet(f"{'c' * 40} refs/heads/another-branch\n".encode())
        + packet(f"{revision} refs/heads/{branch}\n".encode()) + b"0000"
    )


def snapshot(directory):
    return {str(p.relative_to(directory)): (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in directory.rglob("*") if p.is_file()}


class UpdateSkillTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "work").mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="update-regression-", dir=ROOT / "work")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.destination = self.root / "skills/imagegen-api"
        self.manifest, self.repo_files = repo_release()
        self.openai_manifest, self.files = expected_installed(self.manifest, self.repo_files, "openai")
        self.gemini_manifest, self.gemini_files = expected_installed(self.manifest, self.repo_files, "gemini")

    @contextmanager
    def remote(self, files=None, failure=None, revision=REVISION, refs=None):
        payload = archive_bytes(self.repo_files if files is None else files, revision)
        def response(request, timeout):
            if failure:
                raise URLError(failure)
            url = request.full_url
            if url == REFS_URL:
                return io.BytesIO(git_advertisement(revision) if refs is None else refs)
            if url == f"https://codeload.github.com/{UPDATER.REPOSITORY}/zip/{revision}":
                return io.BytesIO(payload)
            raise AssertionError(f"Unexpected network request: {url}")
        with patch.object(UPDATER, "urlopen", side_effect=response) as mocked:
            yield mocked

    def legacy_install(self):
        self.destination.mkdir(parents=True)
        (self.destination / "SKILL.md").write_text("old installed skill")
        (self.destination / "scripts").mkdir()
        (self.destination / "scripts/image_gen.py").write_text("# legacy script")
        (self.destination / "config.local.toml").write_bytes(OLD_CONFIG)
        (self.destination / "config.local.toml").chmod(0o600)
        (self.destination / "personal-notes.txt").write_text("preserve personal notes")
        (self.destination / "scripts/user-helper.py").write_text("# preserve user helper")

    def assert_config(self, path):
        before = tomllib.loads(OLD_CONFIG.decode())
        after = tomllib.loads(path.read_text())
        self.assertEqual(after, dict(before, models=self.manifest["models"]))
        self.assertIn(b"# Private configuration (test values only)", path.read_bytes())

    def test_fresh_install_creates_current_release_and_private_config(self):
        with self.remote():
            result = UPDATER.update(self.destination)
        self.assertTrue(result["changed"])
        self.assertEqual(result["provider"], "openai")
        self.assertFalse(result["provider_switched"])
        for name, data in self.files.items():
            self.assertEqual((self.destination / name).read_bytes(), data)
        config = self.destination / "config.local.toml"
        self.assertEqual(tomllib.loads(config.read_text())["models"], self.manifest["models"])
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(result["backup"])

    def test_fresh_gemini_install_creates_nano_banana_release_and_high_thinking_config(self):
        with self.remote():
            result = UPDATER.update(self.destination, provider="gemini")
        self.assertTrue(result["changed"])
        self.assertEqual(result["provider"], "gemini")
        self.assertFalse(result["provider_switched"])
        self.assertFalse(result["config_reset"])
        for name, data in self.gemini_files.items():
            self.assertEqual((self.destination / name).read_bytes(), data)
        config = self.destination / "config.local.toml"
        parsed = tomllib.loads(config.read_text())
        self.assertEqual(parsed["models"], {
            "generate": "gemini-nano-banana-2.1",
            "edit": "gemini-nano-banana-2.1",
        })
        self.assertEqual(parsed["defaults"], {
            "thinking_level": "high",
            "image_size": "4K",
            "aspect_ratio": "auto",
            "output_format": "png",
        })
        state = json.loads((self.destination / UPDATER.STATE_FILE).read_text())
        self.assertEqual(state["migrations"], [UPDATER.GEMINI_DEFAULT_4K_MIGRATION])
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(result["backup"])

    def test_switching_providers_backs_up_and_replaces_files_and_config_both_ways(self):
        self.legacy_install()
        with self.remote():
            to_gemini = UPDATER.update(self.destination, provider="gemini")
        self.assertTrue(to_gemini["changed"])
        self.assertTrue(to_gemini["provider_switched"])
        self.assertEqual(to_gemini["previous_provider"], "openai")
        self.assertEqual(to_gemini["provider"], "gemini")
        self.assertTrue(to_gemini["config_reset"])
        for name, data in self.gemini_files.items():
            self.assertEqual((self.destination / name).read_bytes(), data)
        self.assertEqual((self.destination / "personal-notes.txt").read_text(), "preserve personal notes")
        self.assertEqual((self.destination / "scripts/user-helper.py").read_text(), "# preserve user helper")
        gemini_cfg = tomllib.loads((self.destination / "config.local.toml").read_text())
        self.assertEqual(gemini_cfg["api"], {"base_url": "", "api_key": ""})
        self.assertEqual(gemini_cfg["models"]["generate"], "gemini-nano-banana-2.1")
        self.assertEqual(gemini_cfg["defaults"]["thinking_level"], "high")
        with zipfile.ZipFile(to_gemini["backup"]) as archive:
            self.assertEqual(archive.read("config.local.toml"), OLD_CONFIG)
            self.assertEqual(archive.read("SKILL.md"), b"old installed skill")

        (self.destination / "config.local.toml").write_bytes(
            UPDATER.migrate_config(OLD_GEMINI_CONFIG, self.gemini_manifest["models"])
        )
        with self.remote() as network:
            stay_gemini = UPDATER.update(self.destination)
        self.assertFalse(stay_gemini["changed"])
        self.assertEqual(stay_gemini["provider"], "gemini")
        self.assertFalse(stay_gemini["provider_switched"])
        self.assertEqual(network.call_count, 1)

        with self.remote():
            to_openai = UPDATER.update(self.destination, provider="openai")
        self.assertTrue(to_openai["changed"])
        self.assertTrue(to_openai["provider_switched"])
        self.assertEqual(to_openai["previous_provider"], "gemini")
        self.assertEqual(to_openai["provider"], "openai")
        self.assertTrue(to_openai["config_reset"])
        for name, data in self.files.items():
            self.assertEqual((self.destination / name).read_bytes(), data)
        openai_cfg = tomllib.loads((self.destination / "config.local.toml").read_text())
        self.assertEqual(openai_cfg["api"], {"base_url": "", "api_key": ""})
        self.assertEqual(openai_cfg["models"], self.manifest["models"])
        self.assertEqual(openai_cfg["defaults"]["quality"], "max")
        with zipfile.ZipFile(to_openai["backup"]) as archive:
            self.assertIn(b"fake-gemini-key", archive.read("config.local.toml"))
            self.assertEqual(archive.read("SKILL.md"), self.gemini_files["SKILL.md"])

    def test_provider_switch_rejects_external_config_and_leaves_files_unchanged(self):
        with self.remote():
            UPDATER.update(self.destination, provider="openai")
        external = self.root / "external-openai.toml"
        external.write_bytes(OLD_CONFIG)
        before = snapshot(self.destination)
        with self.remote(), self.assertRaises(UPDATER.UpdateError):
            UPDATER.update(self.destination, external, provider="gemini")
        self.assertEqual(snapshot(self.destination), before)
        self.assertEqual(external.read_bytes(), OLD_CONFIG)

    def test_v111_manifest_compatibility_and_upgrade_normalization(self):
        import re

        raw_manifest = json.loads((SOURCE / "version.json").read_text())
        self.assertEqual(raw_manifest["schema"], 1)
        self.assertEqual(raw_manifest["name"], "imagegen-api")
        self.assertTrue(re.fullmatch(r"\d+\.\d+\.\d+", raw_manifest["version"]))
        self.assertEqual(set(raw_manifest["models"]), {"generate", "edit"})
        for model_name in raw_manifest["models"].values():
            self.assertTrue(re.fullmatch(r"gpt-image-[\w.\-]+", model_name))
        self.assertTrue(
            {"SKILL.md", "config.example.toml", "scripts/image_gen.py", "scripts/update_skill.py"}
            .issubset(raw_manifest["files"])
        )
        self.copy_current_with_old_config()
        (self.destination / "config.local.toml").write_bytes(
            UPDATER.migrate_config(OLD_CONFIG, self.manifest["models"])
        )
        legacy_state = {
            "version": raw_manifest["version"],
            "revision": REVISION,
            "hashes": {name: "0" * 64 for name in [*raw_manifest["files"], "version.json"]},
        }
        (self.destination / UPDATER.STATE_FILE).write_text(json.dumps(legacy_state))
        process, events = self.cli("generate")
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("reloading", process.stderr)
        images = [entry for entry in events if entry["kind"] == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["model"], self.manifest["models"]["generate"])
        installed_manifest = json.loads((self.destination / "version.json").read_text())
        self.assertEqual(installed_manifest["provider"], "openai")
        self.assertNotIn("providers", installed_manifest)
        installed_state = json.loads((self.destination / UPDATER.STATE_FILE).read_text())
        self.assertEqual(installed_state["provider"], "openai")

    def test_versionless_legacy_install_updates_models_and_preserves_user_files(self):
        self.legacy_install()
        with self.remote():
            result = UPDATER.update(self.destination)
        self.assert_config(self.destination / "config.local.toml")
        self.assertEqual((self.destination / "personal-notes.txt").read_text(), "preserve personal notes")
        self.assertEqual((self.destination / "scripts/user-helper.py").read_text(), "# preserve user helper")
        self.assertEqual((self.destination / "scripts/image_gen.py").read_bytes(), self.files["scripts/image_gen.py"])
        backup = Path(result["backup"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(backup) as archive:
            self.assertEqual(archive.read("config.local.toml"), OLD_CONFIG)
            self.assertEqual(archive.read("SKILL.md"), b"old installed skill")

    def test_repeat_install_is_idempotent_and_uses_verified_local_archive(self):
        self.legacy_install()
        with self.remote():
            UPDATER.update(self.destination)
        before = snapshot(self.destination)
        with self.remote() as network:
            result = UPDATER.update(self.destination)
        self.assertFalse(result["changed"])
        self.assertIsNone(result["backup"])
        self.assertEqual(snapshot(self.destination), before)
        self.assertEqual(network.call_count, 1)

    def test_changed_managed_file_is_repaired_on_repeat_install(self):
        with self.remote():
            UPDATER.update(self.destination)
        (self.destination / "SKILL.md").write_text("corrupt managed file")
        with self.remote() as network:
            result = UPDATER.update(self.destination)
        self.assertTrue(result["changed"])
        self.assertEqual(network.call_count, 2)
        self.assertEqual((self.destination / "SKILL.md").read_bytes(), self.files["SKILL.md"])

    def test_explicit_external_config_is_migrated_alongside_local_config(self):
        self.legacy_install()
        external = self.root / "selected-config.toml"
        external.write_bytes(OLD_CONFIG)
        with self.remote():
            UPDATER.update(self.destination, external)
        self.assert_config(external)
        self.assert_config(self.destination / "config.local.toml")

    def test_config_migration_retains_crlf_and_adds_missing_models(self):
        crlf = OLD_CONFIG.replace(b"\n", b"\r\n")
        migrated = UPDATER.migrate_config(crlf, self.manifest["models"])
        self.assertNotIn(b"\n", migrated.replace(b"\r\n", b""))
        before = tomllib.loads(OLD_CONFIG.decode())
        self.assertEqual(tomllib.loads(migrated.decode()), dict(before, models=self.manifest["models"]))
        no_models = b'[api]\nbase_url = "https://example.invalid"\napi_key = "fake"\n'
        result = UPDATER.migrate_config(no_models, self.manifest["models"])
        self.assertEqual(tomllib.loads(result.decode())["api"], tomllib.loads(no_models.decode())["api"])
        self.assertEqual(tomllib.loads(result.decode())["models"], self.manifest["models"])

    def test_network_failure_does_not_change_existing_files(self):
        self.legacy_install()
        before = snapshot(self.destination)
        with self.remote(failure="offline"), self.assertRaises(UPDATER.UpdateError):
            UPDATER.update(self.destination)
        self.assertEqual(snapshot(self.destination), before)

    def test_invalid_git_advertisement_does_not_change_existing_files(self):
        self.legacy_install()
        before = snapshot(self.destination)
        responses = {
            "not-git": b"<html>upstream error</html>",
            "missing-main": git_advertisement(branch="other"),
            "invalid-sha": git_advertisement(revision="z" * 40),
            "missing-packet-framing": f"{REVISION} refs/heads/main\n".encode(),
            "invalid-packet-length": git_advertisement().replace(b"001e# service=git-upload-pack", b"0005# service=git-upload-pack"),
            "truncated-packet": git_advertisement()[:-8],
            "missing-final-flush": git_advertisement()[:-4],
            "html-with-reference": b"<html>" + f"{REVISION} refs/heads/main\n".encode() + b"</html>",
        }
        for name, response in responses.items():
            with self.subTest(response=name):
                with self.remote(refs=response) as network, self.assertRaises(UPDATER.UpdateError):
                    UPDATER.update(self.destination)
                self.assertEqual(network.call_count, 1)
                self.assertEqual(snapshot(self.destination), before)

    def test_incomplete_archive_does_not_change_existing_files(self):
        self.legacy_install()
        before = snapshot(self.destination)
        broken = dict(self.repo_files)
        del broken["skills/imagegen-api/scripts/image_gen.py"]
        with self.remote(files=broken), self.assertRaises(UPDATER.UpdateError):
            UPDATER.update(self.destination)
        self.assertEqual(snapshot(self.destination), before)

    def test_invalid_local_config_aborts_before_changing_release_files(self):
        self.legacy_install()
        (self.destination / "config.local.toml").write_text("not valid TOML")
        before = snapshot(self.destination)
        with self.remote(), self.assertRaises(UPDATER.UpdateError):
            UPDATER.update(self.destination)
        self.assertEqual(snapshot(self.destination), before)

    def test_write_failure_rolls_back_all_prior_writes(self):
        self.legacy_install()
        before = snapshot(self.destination)
        real_write = UPDATER._atomic_write
        calls = 0
        def fail_once(path, content, mode):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("simulated disk write failure")
            real_write(path, content, mode)
        with self.remote(), patch.object(UPDATER, "_atomic_write", side_effect=fail_once):
            with self.assertRaises(UPDATER.UpdateError):
                UPDATER.update(self.destination)
        self.assertEqual(snapshot(self.destination), before)
        self.assertFalse((self.destination.parent / ".imagegen-api.update.lock").exists())

    def test_downgrade_is_rejected_without_changes(self):
        with self.remote():
            UPDATER.update(self.destination)
        current = copy.deepcopy(self.manifest)
        current["version"] = "999.0.0"
        (self.destination / "version.json").write_text(json.dumps(current))
        before = snapshot(self.destination)
        with self.remote(), self.assertRaises(UPDATER.UpdateError):
            UPDATER.update(self.destination)
        self.assertEqual(snapshot(self.destination), before)

    def cli_environment(self, fail=False, files=None, revision=REVISION, refs=None):
        """sitecustomize survives execv; sockets are blocked even if mocks regress."""
        support = self.root / "fake-modules"
        support.mkdir(exist_ok=True)
        fixture = self.root / "release.zip"
        fixture.write_bytes(archive_bytes(self.repo_files if files is None else files, revision))
        refs_fixture = self.root / "git-refs.bin"
        refs_fixture.write_bytes(git_advertisement(revision) if refs is None else refs)
        event_file = self.root / "events.jsonl"
        (support / "sitecustomize.py").write_text(textwrap.dedent('''
            import base64, io, json, os, socket, sys, types, urllib.request
            from pathlib import Path
            from urllib.error import URLError
            def event(value):
                with open(os.environ["REGRESSION_EVENTS"], "a") as stream:
                    stream.write(json.dumps(value) + "\\n")
            def blocked(*args, **kwargs):
                raise AssertionError("Real network is disabled in regression tests")
            socket.socket.connect = blocked
            socket.create_connection = blocked
            def urlopen(request, timeout):
                earlier = Path(os.environ["REGRESSION_EVENTS"])
                update_count = sum(json.loads(line)["kind"] == "update" for line in earlier.read_text().splitlines()) if earlier.exists() else 0
                event({"kind": "update", "url": request.full_url})
                if os.environ.get("REGRESSION_OFFLINE") == "1" or update_count >= int(os.environ.get("REGRESSION_FAIL_AFTER", "999")):
                    raise URLError("simulated offline")
                if request.full_url == os.environ["REGRESSION_REFS_URL"]:
                    return io.BytesIO(Path(os.environ["REGRESSION_REFS"]).read_bytes())
                if request.full_url.endswith("/zip/" + os.environ["REGRESSION_REVISION"]):
                    return io.BytesIO(Path(os.environ["REGRESSION_ARCHIVE"]).read_bytes())
                raise AssertionError("Unexpected URL: " + request.full_url)
            urllib.request.urlopen = urlopen
            def result(operation, kwargs):
                event({"kind": "image", "operation": operation,
                       "model": kwargs["model"], "quality": kwargs["quality"], "size": kwargs["size"],
                       "output_format": kwargs["output_format"]})
                return types.SimpleNamespace(data=[types.SimpleNamespace(
                    b64_json=base64.b64encode(b"offline mock image").decode(), url=None)])
            class Images:
                def generate(self, **kwargs): return result("generate", kwargs)
                def edit(self, **kwargs): return result("edit", kwargs)
            class AsyncImages:
                async def generate(self, **kwargs): return result("generate-batch", kwargs)
            class OpenAI:
                def __init__(self, **kwargs):
                    assert kwargs["base_url"] == "https://images.example.invalid/v1"
                    assert kwargs["api_key"] == "fake-regression-key"
                    self.images = Images()
            class AsyncOpenAI(OpenAI):
                def __init__(self, **kwargs):
                    super().__init__(**kwargs)
                    self.images = AsyncImages()
            sys.modules["openai"] = types.SimpleNamespace(OpenAI=OpenAI, AsyncOpenAI=AsyncOpenAI)

            class FakeResponse:
                def __init__(self, status_code, payload, headers=None):
                    self.status_code = status_code
                    self._payload = payload
                    self.headers = headers or {}
                    self.text = json.dumps(payload)
                def json(self):
                    return self._payload

            def gemini_post(url, headers=None, json=None):
                assert headers["x-goog-api-key"] == "fake-gemini-key"
                assert headers["Content-Type"] == "application/json"
                event({"kind": "gemini", "url": url, "body": json})
                if os.environ.get("REGRESSION_GEMINI_MODE") == "blocked":
                    return FakeResponse(200, {
                        "candidates": [{"finishReason": "IMAGE_SAFETY", "content": {"parts": [{"text": "blocked"}]}}]
                    })
                if os.environ.get("REGRESSION_GEMINI_MODE") == "convert_jpeg":
                    from PIL import Image
                    buf = io.BytesIO()
                    Image.new("RGB", (4, 4), (20, 120, 200)).save(buf, format="JPEG")
                    final_data = base64.b64encode(buf.getvalue()).decode("ascii")
                    final_mime = "image/jpeg"
                else:
                    final_data = base64.b64encode(b"offline gemini final image").decode("ascii")
                    final_mime = "image/png"
                thought_data = base64.b64encode(b"interim thought sketch").decode("ascii")
                return FakeResponse(200, {
                    "candidates": [{
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "planning layout"},
                                {"thought": True, "inlineData": {"mimeType": "image/png", "data": thought_data}},
                                {"inlineData": {"mimeType": final_mime, "data": final_data}},
                            ]
                        }
                    }]
                })

            class FakeClient:
                def __init__(self, timeout=None):
                    self.timeout = timeout
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def post(self, url, headers=None, json=None):
                    return gemini_post(url, headers=headers, json=json)

            class FakeAsyncClient:
                def __init__(self, timeout=None):
                    self.timeout = timeout
                async def __aenter__(self): return self
                async def __aexit__(self, *args): return False
                async def post(self, url, headers=None, json=None):
                    return gemini_post(url, headers=headers, json=json)

            sys.modules["httpx"] = types.SimpleNamespace(Client=FakeClient, AsyncClient=FakeAsyncClient)
        '''))
        env = dict(os.environ, PYTHONPATH=str(support), PYTHONDONTWRITEBYTECODE="1",
                   REGRESSION_ARCHIVE=str(fixture), REGRESSION_EVENTS=str(event_file),
                   REGRESSION_REVISION=revision,
                   REGRESSION_REFS=str(refs_fixture), REGRESSION_REFS_URL=REFS_URL,
                   REGRESSION_OFFLINE="1" if fail else "0")
        return env, event_file

    def cli(self, command, fail=False, flags=(), fail_after=None, files=None, revision=REVISION, refs=None):
        env, event_file = self.cli_environment(fail, files, revision, refs)
        if fail_after is not None:
            env["REGRESSION_FAIL_AFTER"] = str(fail_after)
        output = self.root / f"result-{command}.png"
        args = [sys.executable, str(self.destination / "scripts/image_gen.py"), command]
        if command == "generate-batch":
            jobs = self.root / "jobs.jsonl"
            jobs.write_text('{"prompt": "test prompt"}\n')
            args += ["--input", str(jobs), "--out-dir", str(self.root / "batch")]
        elif command != "check-config":
            args += ["--prompt", "test prompt", "--out", str(output)]
            if command == "edit":
                reference = self.root / "reference.png"
                reference.write_bytes(b"offline mock input")
                args += ["--image", str(reference)]
        process = subprocess.run(args + list(flags), cwd=self.root, env=env,
                                 capture_output=True, text=True, timeout=30)
        events = [json.loads(line) for line in event_file.read_text().splitlines()] if event_file.exists() else []
        return process, events

    def copy_current_with_old_config(self):
        shutil.copytree(SOURCE, self.destination, ignore=shutil.ignore_patterns("config.local.toml", "__pycache__"))
        (self.destination / "config.local.toml").write_bytes(OLD_CONFIG)

    def test_actual_cli_updates_and_reexecutes_before_generate_edit_and_batch(self):
        for command, model_key in [("generate", "generate"), ("edit", "edit"), ("generate-batch", "generate")]:
            with self.subTest(command=command):
                if self.destination.exists():
                    shutil.rmtree(self.destination)
                event_file = self.root / "events.jsonl"
                event_file.unlink(missing_ok=True)
                self.copy_current_with_old_config()
                older_manifest = copy.deepcopy(self.manifest)
                older_manifest.pop("providers", None)
                older_manifest["version"] = "1.0.0"
                older_manifest["models"] = tomllib.loads(OLD_CONFIG.decode())["models"]
                (self.destination / "version.json").write_text(json.dumps(older_manifest))
                process, events = self.cli(command)
                self.assertEqual(process.returncode, 0, process.stderr)
                images = [entry for entry in events if entry["kind"] == "image"]
                self.assertEqual(len(images), 1, events)
                self.assertEqual(images[0]["model"], self.manifest["models"][model_key])
                self.assertEqual(images[0]["quality"], "high")
                self.assertEqual(images[0]["size"], "1024x1024")
                self.assertEqual(events[-1]["kind"], "image")
                self.assertGreaterEqual(len([event for event in events if event["kind"] == "update"]), 3)
                self.assertIn("reloading", process.stderr)
                self.assert_config(self.destination / "config.local.toml")

    def test_actual_cli_update_failure_never_calls_image_endpoint(self):
        self.copy_current_with_old_config()
        before = snapshot(self.destination)
        for command in ("generate", "edit", "generate-batch"):
            with self.subTest(command=command):
                process, events = self.cli(command, fail=True)
                self.assertNotEqual(process.returncode, 0)
                self.assertIn("simulated offline", process.stderr)
                self.assertFalse(any(entry["kind"] == "image" for entry in events))
                self.assertEqual(snapshot(self.destination), before)

    def test_actual_cli_invalid_git_advertisement_never_calls_image_endpoint(self):
        self.copy_current_with_old_config()
        before = snapshot(self.destination)
        for invalid_refs in (git_advertisement(branch="other"), b"<html>upstream error</html>", git_advertisement()[:-8]):
            for command in ("generate", "edit", "generate-batch"):
                with self.subTest(command=command, refs=invalid_refs[:20]):
                    (self.root / "events.jsonl").unlink(missing_ok=True)
                    process, events = self.cli(command, refs=invalid_refs)
                    self.assertNotEqual(process.returncode, 0)
                    self.assertEqual(events, [{"kind": "update", "url": REFS_URL}])
                    self.assertEqual(snapshot(self.destination), before)

    def test_update_check_failure_after_reexec_still_blocks_image_request(self):
        self.copy_current_with_old_config()
        process, events = self.cli("generate", fail_after=2)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("reloading", process.stderr)
        self.assertIn("simulated offline", process.stderr)
        self.assertEqual(len(events), 3)
        self.assertTrue(all(event["kind"] == "update" for event in events))
        self.assert_config(self.destination / "config.local.toml")

    def test_explicit_legacy_model_and_removed_fidelity_option_never_request_images(self):
        self.copy_current_with_old_config()
        for flags in [("--model", "gpt-image-2.5-flare"), ("--input-fidelity", "high")]:
            with self.subTest(flags=flags):
                process, events = self.cli("edit", flags=flags)
                self.assertNotEqual(process.returncode, 0)
                self.assertFalse(any(event["kind"] == "image" for event in events))

    def test_check_config_and_dry_run_do_not_use_network_or_update(self):
        self.copy_current_with_old_config()
        (self.destination / "config.local.toml").write_bytes(
            UPDATER.migrate_config(OLD_CONFIG, self.manifest["models"]))
        before = snapshot(self.destination)
        for command, flags in [("check-config", ()), ("generate", ("--dry-run",))]:
            with self.subTest(command=command):
                process, events = self.cli(command, fail=True, flags=flags)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(events, [])
                self.assertEqual(snapshot(self.destination), before)

    def test_install_command_handles_fresh_legacy_and_repeated_install(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if self.destination.exists():
                    shutil.rmtree(self.destination)
                if legacy:
                    self.legacy_install()
                env, _ = self.cli_environment()
                args = [sys.executable, str(SOURCE / "scripts/update_skill.py"),
                        "install", "--dest", str(self.destination)]
                process = subprocess.run(args, cwd=self.root, env=env,
                                         capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertTrue(json.loads(process.stdout)["changed"])
                if legacy:
                    self.assert_config(self.destination / "config.local.toml")
                before = snapshot(self.destination)
                process = subprocess.run(args, cwd=self.root, env=env,
                                         capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertFalse(json.loads(process.stdout)["changed"])
                self.assertEqual(snapshot(self.destination), before)

    def test_future_release_reloads_changed_code_and_models_then_remains_idempotent(self):
        """Two actual releases, different SHAs, and observable new Python code."""
        initial_version = self.manifest["version"]
        next_revision = "b" * 40
        next_manifest = copy.deepcopy(self.manifest)
        next_models = {
            "generate": "gpt-image-test-next-flare",
            "edit": "gpt-image-test-next-sunburst",
        }
        next_manifest.update(version="1.3.0", models=next_models)
        next_manifest["providers"]["openai"]["models"] = dict(next_models)
        next_files = dict(self.repo_files)
        next_files["skills/imagegen-api/version.json"] = json.dumps(next_manifest).encode()
        next_files["skills/imagegen-api/config.example.toml"] = UPDATER.migrate_config(
            next_files["skills/imagegen-api/config.example.toml"], next_models)
        marker = "REGRESSION: running simulated release 1.3.0 code"
        anchor = b"    global ACTIVE_CONFIG\n"
        self.assertEqual(next_files["skills/imagegen-api/scripts/image_gen.py"].count(anchor), 1)
        next_files["skills/imagegen-api/scripts/image_gen.py"] = next_files["skills/imagegen-api/scripts/image_gen.py"].replace(
            anchor, anchor + f"    print({marker!r}, file=sys.stderr)\n".encode())
        backup_directory = self.destination.parent / ".imagegen-api-backups"
        event_file = self.root / "events.jsonl"

        for command, model_key in [("generate", "generate"), ("edit", "edit"), ("generate-batch", "generate")]:
            with self.subTest(command=command):
                if self.destination.exists():
                    shutil.rmtree(self.destination)
                event_file.unlink(missing_ok=True)
                env, _ = self.cli_environment()
                installed = subprocess.run(
                    [sys.executable, str(SOURCE / "scripts/update_skill.py"),
                     "install", "--dest", str(self.destination)],
                    cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(installed.returncode, 0, installed.stderr)
                self.assertEqual(json.loads(installed.stdout)["version"], initial_version)
                self.assertEqual(json.loads((self.destination / UPDATER.STATE_FILE).read_text())["revision"], REVISION)
                config_path = self.destination / "config.local.toml"
                initial_config = UPDATER.migrate_config(OLD_CONFIG, self.manifest["models"])
                config_path.write_bytes(initial_config)
                before_config = tomllib.loads(initial_config.decode())
                before_backups = set(backup_directory.glob("*.zip"))
                event_file.unlink()

                process, events = self.cli(command, files=next_files, revision=next_revision)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(process.stderr.count(marker), 1, process.stderr)
                self.assertIn("Updated imagegen-api to 1.3.0; reloading", process.stderr)
                updates = [event["url"] for event in events if event["kind"] == "update"]
                self.assertEqual(updates, [
                    REFS_URL,
                    f"https://codeload.github.com/{UPDATER.REPOSITORY}/zip/{next_revision}",
                    REFS_URL,
                ])
                images = [event for event in events if event["kind"] == "image"]
                self.assertEqual(images, [{
                    "kind": "image", "operation": command,
                    "model": next_manifest["models"][model_key],
                    "quality": "high", "size": "1024x1024", "output_format": "png",
                }])
                self.assertEqual(events[-1]["kind"], "image")
                self.assertEqual(tomllib.loads(config_path.read_text()),
                                 dict(before_config, models=next_manifest["models"]))
                self.assertEqual((self.destination / "scripts/image_gen.py").read_bytes(),
                                 next_files["skills/imagegen-api/scripts/image_gen.py"])
                state = json.loads((self.destination / UPDATER.STATE_FILE).read_text())
                self.assertEqual((state["version"], state["revision"]), ("1.3.0", next_revision))
                new_backups = set(backup_directory.glob("*.zip")) - before_backups
                self.assertEqual(len(new_backups), 1)
                with zipfile.ZipFile(next(iter(new_backups))) as archive:
                    self.assertEqual(archive.read("config.local.toml"), initial_config)
                    self.assertEqual(archive.read("scripts/image_gen.py"), self.files["scripts/image_gen.py"])

                after_snapshot = snapshot(self.destination)
                after_times = {str(path.relative_to(self.destination)): path.stat().st_mtime_ns
                               for path in self.destination.rglob("*") if path.is_file()}
                after_backups = snapshot(backup_directory)
                event_file.unlink()
                repeated, events = self.cli(command, flags=("--force",), files=next_files, revision=next_revision)
                self.assertEqual(repeated.returncode, 0, repeated.stderr)
                self.assertEqual(repeated.stderr.count(marker), 1, repeated.stderr)
                self.assertNotIn("reloading", repeated.stderr)
                self.assertEqual([event for event in events if event["kind"] == "update"], [{
                    "kind": "update", "url": REFS_URL,
                }])
                self.assertEqual([event for event in events if event["kind"] == "image"], images)
                self.assertEqual(snapshot(self.destination), after_snapshot)
                self.assertEqual({str(path.relative_to(self.destination)): path.stat().st_mtime_ns
                                  for path in self.destination.rglob("*") if path.is_file()}, after_times)
                self.assertEqual(snapshot(backup_directory), after_backups)

    def test_gemini_cli_check_config_dry_run_and_validation(self):
        env, _ = self.cli_environment()
        installed = subprocess.run(
            [sys.executable, str(SOURCE / "scripts/update_skill.py"),
             "install", "--provider", "gemini", "--dest", str(self.destination)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(json.loads(installed.stdout)["provider"], "gemini")
        migrated = UPDATER.migrate_config(OLD_GEMINI_CONFIG, self.gemini_manifest["models"])
        (self.destination / "config.local.toml").write_bytes(migrated)
        before = snapshot(self.destination)
        (self.root / "events.jsonl").unlink(missing_ok=True)

        check_proc, events = self.cli("check-config", fail=True)
        self.assertEqual(check_proc.returncode, 0, check_proc.stderr)
        self.assertEqual(events, [])
        check_payload = json.loads(check_proc.stdout)
        self.assertEqual(check_payload["provider"], "gemini")
        self.assertEqual(check_payload["models"]["generate"], "gemini-nano-banana-2.1")
        self.assertEqual(check_payload["defaults"]["thinking_level"], "high")
        self.assertEqual(check_payload["defaults"]["image_size"], "2K")
        self.assertEqual(check_payload["defaults"]["aspect_ratio"], "16:9")

        dry_proc, events = self.cli("generate", fail=True, flags=("--dry-run",))
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
        self.assertEqual(events, [])
        dry_payload = json.loads(dry_proc.stdout)
        self.assertEqual(
            dry_payload["request_url"],
            "https://gemini.example.invalid/v1beta/models/gemini-nano-banana-2.1:generateContent",
        )
        self.assertEqual(dry_payload["body"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
        self.assertEqual(dry_payload["body"]["generationConfig"]["imageConfig"], {
            "imageSize": "2K",
            "aspectRatio": "16:9",
        })

        auto_proc, _ = self.cli("generate", fail=True, flags=("--dry-run", "--aspect-ratio", "auto"))
        self.assertEqual(auto_proc.returncode, 0, auto_proc.stderr)
        self.assertEqual(
            json.loads(auto_proc.stdout)["body"]["generationConfig"]["imageConfig"],
            {"imageSize": "2K"},
        )

        for bad_flags in [
            ("--thinking-level", "xhigh"),
            ("--image-size", "512"),
            ("--aspect-ratio", "7:3"),
            ("--model", "gpt-image-2.6-flare"),
        ]:
            with self.subTest(bad_flags=bad_flags):
                bad_proc, events = self.cli("generate", fail=True, flags=("--dry-run", *bad_flags))
                self.assertNotEqual(bad_proc.returncode, 0)
                self.assertEqual(events, [])
        self.assertEqual(snapshot(self.destination), before)

    def test_gemini_cli_generate_edit_batch_skips_thought_images_and_converts_format(self):
        env, _ = self.cli_environment()
        installed = subprocess.run(
            [sys.executable, str(SOURCE / "scripts/update_skill.py"),
             "install", "--provider", "gemini", "--dest", str(self.destination)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        (self.destination / "config.local.toml").write_bytes(
            UPDATER.migrate_config(OLD_GEMINI_CONFIG, self.gemini_manifest["models"])
        )
        for command in ("generate", "edit", "generate-batch"):
            with self.subTest(command=command):
                (self.root / "events.jsonl").unlink(missing_ok=True)
                process, events = self.cli(command, flags=("--force",))
                self.assertEqual(process.returncode, 0, process.stderr)
                gemini_events = [entry for entry in events if entry["kind"] == "gemini"]
                self.assertEqual(len(gemini_events), 1, events)
                self.assertEqual(
                    gemini_events[0]["url"],
                    "https://gemini.example.invalid/v1beta/models/gemini-nano-banana-2.1:generateContent",
                )
                gen_cfg = gemini_events[0]["body"]["generationConfig"]
                self.assertEqual(gen_cfg["thinkingConfig"]["thinkingLevel"], "HIGH")
                self.assertEqual(gen_cfg["imageConfig"], {"imageSize": "2K", "aspectRatio": "16:9"})
                if command == "edit":
                    parts = gemini_events[0]["body"]["contents"][0]["parts"]
                    self.assertEqual(len(parts), 2)
                    self.assertEqual(parts[1]["inlineData"]["mimeType"], "image/png")
                    self.assertEqual((self.root / "result-edit.png").read_bytes(), b"offline gemini final image")
                elif command == "generate":
                    self.assertEqual((self.root / "result-generate.png").read_bytes(), b"offline gemini final image")
                else:
                    batch_files = list((self.root / "batch").glob("*.png"))
                    self.assertEqual(len(batch_files), 1)
                    self.assertEqual(batch_files[0].read_bytes(), b"offline gemini final image")

        convert_env, _ = self.cli_environment()
        convert_env["REGRESSION_GEMINI_MODE"] = "convert_jpeg"
        converted_out = self.root / "converted.png"
        convert_proc = subprocess.run(
            [
                sys.executable,
                str(self.destination / "scripts/image_gen.py"),
                "generate",
                "--prompt",
                "test convert",
                "--output-format",
                "png",
                "--out",
                str(converted_out),
            ],
            cwd=self.root,
            env=convert_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(convert_proc.returncode, 0, convert_proc.stderr)
        self.assertTrue(converted_out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

        blocked_env, _ = self.cli_environment()
        blocked_env["REGRESSION_GEMINI_MODE"] = "blocked"
        blocked_proc = subprocess.run(
            [
                sys.executable,
                str(self.destination / "scripts/image_gen.py"),
                "generate",
                "--prompt",
                "blocked test",
                "--out",
                str(self.root / "blocked.png"),
            ],
            cwd=self.root,
            env=blocked_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(blocked_proc.returncode, 0)
        self.assertIn("IMAGE_SAFETY", blocked_proc.stderr)

    def test_gemini_future_release_updates_and_preserves_gemini_provider(self):
        env, _ = self.cli_environment()
        installed = subprocess.run(
            [sys.executable, str(SOURCE / "scripts/update_skill.py"),
             "install", "--provider", "gemini", "--dest", str(self.destination)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        initial_cfg = UPDATER.migrate_config(OLD_GEMINI_CONFIG, self.gemini_manifest["models"])
        (self.destination / "config.local.toml").write_bytes(initial_cfg)

        next_revision = "d" * 40
        next_manifest = copy.deepcopy(self.manifest)
        next_gemini_models = {
            "generate": "gemini-nano-banana-2.2",
            "edit": "gemini-nano-banana-2.2",
        }
        next_manifest["version"] = "1.3.0"
        next_manifest["providers"]["gemini"]["models"] = dict(next_gemini_models)
        next_files = dict(self.repo_files)
        next_files["skills/imagegen-api/version.json"] = json.dumps(next_manifest).encode()
        next_files["providers/gemini/config.example.toml"] = UPDATER.migrate_config(
            next_files["providers/gemini/config.example.toml"], next_gemini_models)
        marker = "REGRESSION: gemini release 1.3.0 code"
        anchor = b"    global ACTIVE_CONFIG\n"
        next_files["providers/gemini/scripts/image_gen.py"] = next_files["providers/gemini/scripts/image_gen.py"].replace(
            anchor, anchor + f"    print({marker!r}, file=sys.stderr)\n".encode())

        (self.root / "events.jsonl").unlink(missing_ok=True)
        process, events = self.cli("generate", files=next_files, revision=next_revision)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stderr.count(marker), 1, process.stderr)
        self.assertIn("Updated imagegen-api to 1.3.0; reloading", process.stderr)
        gemini_events = [entry for entry in events if entry["kind"] == "gemini"]
        self.assertEqual(len(gemini_events), 1)
        self.assertEqual(
            gemini_events[0]["url"],
            "https://gemini.example.invalid/v1beta/models/gemini-nano-banana-2.2:generateContent",
        )
        migrated_cfg = tomllib.loads((self.destination / "config.local.toml").read_text())
        self.assertEqual(migrated_cfg["models"], next_gemini_models)
        self.assertEqual(migrated_cfg["api"]["api_key"], "fake-gemini-key")
        self.assertEqual(migrated_cfg["defaults"]["thinking_level"], "high")
        state = json.loads((self.destination / UPDATER.STATE_FILE).read_text())
        self.assertEqual((state["version"], state["provider"], state["revision"]), ("1.3.0", "gemini", next_revision))

    def test_gemini_edit_rejects_more_than_14_reference_images_and_unsupported_format(self):
        env, _ = self.cli_environment()
        subprocess.run(
            [sys.executable, str(SOURCE / "scripts/update_skill.py"),
             "install", "--provider", "gemini", "--dest", str(self.destination)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=30, check=True)
        (self.destination / "config.local.toml").write_bytes(
            UPDATER.migrate_config(OLD_GEMINI_CONFIG, self.gemini_manifest["models"])
        )
        extra_flags = []
        for index in range(14):
            ref = self.root / f"ref-{index}.png"
            ref.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            extra_flags.extend(["--image", str(ref)])
        too_many, _ = self.cli("edit", fail=True, flags=("--dry-run", *extra_flags))
        self.assertNotEqual(too_many.returncode, 0)
        self.assertIn("14", too_many.stderr)

        bmp_path = self.root / "bad.bmp"
        bmp_path.write_bytes(b"BMfakebmp")
        bmp_proc = subprocess.run(
            [
                sys.executable,
                str(self.destination / "scripts/image_gen.py"),
                "edit",
                "--image",
                str(bmp_path),
                "--prompt",
                "edit bmp",
                "--dry-run",
            ],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(bmp_proc.returncode, 0)
        self.assertIn("Unsupported input image format", bmp_proc.stderr)

    def test_provider_switch_removes_obsolete_managed_file_and_rolls_back_on_error(self):
        with self.remote():
            UPDATER.update(self.destination, provider="openai")
        obsolete = self.destination / "references/obsolete-managed.md"
        obsolete.write_text("old managed note")
        state_path = self.destination / UPDATER.STATE_FILE
        state = json.loads(state_path.read_text())
        state["hashes"]["references/obsolete-managed.md"] = "0" * 64
        state_path.write_text(json.dumps(state))
        before = snapshot(self.destination)

        real_write = UPDATER._atomic_write
        calls = 0

        def fail_midway(path, content, mode):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("simulated switch failure")
            real_write(path, content, mode)

        with self.remote(), patch.object(UPDATER, "_atomic_write", side_effect=fail_midway):
            with self.assertRaises(UPDATER.UpdateError):
                UPDATER.update(self.destination, provider="gemini")
        self.assertEqual(snapshot(self.destination), before)

        with self.remote():
            switched = UPDATER.update(self.destination, provider="gemini")
        self.assertTrue(switched["provider_switched"])
        self.assertFalse(obsolete.exists())
        with zipfile.ZipFile(switched["backup"]) as archive:
            self.assertEqual(archive.read("references/obsolete-managed.md"), b"old managed note")

    def test_gemini_120_default_1k_migrates_once_to_4k_and_respects_custom_sizes(self):
        with self.remote():
            UPDATER.update(self.destination, provider="gemini")
        v120_config = (
            "# Private Gemini 1.2.0 config\r\n"
            "[api]\r\n"
            'base_url = "https://gemini.example.invalid/v1beta"\r\n'
            'api_key = "fake-gemini-key"\r\n'
            "\r\n"
            "[models]\r\n"
            'generate = "gemini-nano-banana-2.1"\r\n'
            'edit = "gemini-nano-banana-2.1"\r\n'
            "\r\n"
            "[defaults]\r\n"
            'thinking_level = "high"\r\n'
            'image_size = "1K" # default from 1.2.0\r\n'
            'aspect_ratio = "auto"\r\n'
            'output_format = "png"\r\n'
        ).encode("utf-8")
        v120_manifest = dict(self.gemini_manifest, version="1.2.0")
        (self.destination / "version.json").write_text(json.dumps(v120_manifest, indent=2) + "\n")
        (self.destination / "config.local.toml").write_bytes(v120_config)
        state_path = self.destination / UPDATER.STATE_FILE
        v120_state = {
            "version": "1.2.0",
            "provider": "gemini",
            "revision": "0" * 40,
            "hashes": {name: "0" * 64 for name in [*v120_manifest["files"], "version.json"]},
        }
        state_path.write_text(json.dumps(v120_state, indent=2))

        with self.remote():
            upgraded = UPDATER.update(self.destination)
        self.assertTrue(upgraded["changed"])
        self.assertEqual(upgraded["provider"], "gemini")
        upgraded_raw = (self.destination / "config.local.toml").read_bytes()
        self.assertIn(b"\r\n", upgraded_raw)
        self.assertIn(b"# default from 1.2.0", upgraded_raw)
        upgraded_cfg = tomllib.loads(upgraded_raw.decode("utf-8"))
        self.assertEqual(upgraded_cfg["api"]["api_key"], "fake-gemini-key")
        self.assertEqual(upgraded_cfg["defaults"]["image_size"], "4K")
        self.assertEqual(
            json.loads(state_path.read_text())["migrations"],
            [UPDATER.GEMINI_DEFAULT_4K_MIGRATION],
        )
        with zipfile.ZipFile(upgraded["backup"]) as archive:
            self.assertEqual(archive.read("config.local.toml"), v120_config)

        user_1k_config = upgraded_raw.replace(b'image_size = "4K"', b'image_size = "1K"')
        (self.destination / "config.local.toml").write_bytes(user_1k_config)
        next_revision = "c" * 40
        next_manifest = copy.deepcopy(self.manifest)
        next_manifest["version"] = "1.3.0"
        next_files = dict(self.repo_files)
        next_files["skills/imagegen-api/version.json"] = json.dumps(next_manifest).encode()
        with self.remote(files=next_files, revision=next_revision):
            future_res = UPDATER.update(self.destination)
        self.assertTrue(future_res["changed"])
        self.assertEqual(
            tomllib.loads((self.destination / "config.local.toml").read_text())["defaults"]["image_size"],
            "1K",
        )

    def test_gemini_120_custom_2k_is_preserved_and_two_stage_reexec_migrates_1k_without_redownload(self):
        env, _ = self.cli_environment()
        subprocess.run(
            [sys.executable, str(SOURCE / "scripts/update_skill.py"),
             "install", "--provider", "gemini", "--dest", str(self.destination)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=30, check=True)

        state_path = self.destination / UPDATER.STATE_FILE
        state_without_migrations = json.loads(state_path.read_text())
        state_without_migrations.pop("migrations", None)
        state_path.write_text(json.dumps(state_without_migrations, indent=2, sort_keys=True) + "\n")
        custom_2k = UPDATER.migrate_config(OLD_GEMINI_CONFIG, self.gemini_manifest["models"])
        (self.destination / "config.local.toml").write_bytes(custom_2k)
        with self.remote() as network:
            kept = UPDATER.update(self.destination)
        self.assertFalse(kept["changed"])
        self.assertIsNone(kept["backup"])
        self.assertEqual(network.call_count, 1)
        self.assertEqual(
            tomllib.loads((self.destination / "config.local.toml").read_text())["defaults"]["image_size"],
            "2K",
        )
        self.assertEqual(
            json.loads(state_path.read_text())["migrations"],
            [UPDATER.GEMINI_DEFAULT_4K_MIGRATION],
        )

        state_path.write_text(json.dumps(state_without_migrations, indent=2, sort_keys=True) + "\n")
        config_1k = custom_2k.replace(b'image_size = "2K"', b'image_size = "1K"')
        (self.destination / "config.local.toml").write_bytes(config_1k)
        (self.root / "events.jsonl").unlink(missing_ok=True)
        process, events = self.cli("generate", flags=("--force",))
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("reloading", process.stderr)
        zip_downloads = [entry for entry in events if entry["kind"] == "update" and "/zip/" in entry["url"]]
        self.assertEqual(zip_downloads, [], events)
        gemini_events = [entry for entry in events if entry["kind"] == "gemini"]
        self.assertEqual(len(gemini_events), 1, events)
        self.assertEqual(
            gemini_events[0]["body"]["generationConfig"]["imageConfig"],
            {"imageSize": "4K", "aspectRatio": "16:9"},
        )
        self.assertEqual(
            tomllib.loads((self.destination / "config.local.toml").read_text())["defaults"]["image_size"],
            "4K",
        )


if __name__ == "__main__":
    unittest.main()
