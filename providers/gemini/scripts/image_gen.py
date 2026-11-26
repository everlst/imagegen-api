#!/usr/bin/env python3
"""Image API CLI for Gemini Nano Banana 2.1 over native generateContent.

Uses a private, explicit Gemini API base URL and key from config.local.toml,
defaulting to gemini-nano-banana-2.1 with thinking_level=high and image_size=4K.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
import time
import tomllib
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

SKILL_ROOT = Path(__file__).resolve().parents[1]
RELEASE = json.loads((SKILL_ROOT / "version.json").read_text(encoding="utf-8"))
DEFAULT_MODEL = RELEASE["models"]["generate"]
DEFAULT_EDIT_MODEL = RELEASE["models"]["edit"]
DEFAULT_THINKING_LEVEL = "high"
DEFAULT_IMAGE_SIZE = "4K"
DEFAULT_ASPECT_RATIO = "auto"
DEFAULT_OUTPUT_FORMAT = "png"
DEFAULT_CONCURRENCY = 5
DEFAULT_TIMEOUT = 300.0
DEFAULT_DOWNSCALE_SUFFIX = "-web"
DEFAULT_OUTPUT_PATH = "output/imagegen/output.png"
DEFAULT_CONFIG_PATH = SKILL_ROOT / "config.local.toml"
ACTIVE_CONFIG: Dict[str, Any] = {}

CURRENT_MODELS = set(RELEASE["models"].values())
ALLOWED_THINKING_LEVELS = {"minimal", "medium", "high"}
ALLOWED_IMAGE_SIZES = {"1K", "2K", "4K"}
ALLOWED_ASPECT_RATIOS = {
    "auto",
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
}
SUPPORTED_INPUT_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MIME_TO_FORMAT = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/webp": "webp",
}
MAX_REFERENCE_IMAGES = 14
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_BATCH_JOBS = 500
TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}


class _GeminiAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _die(message: str, code: int = 1) -> None:
    print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(code)


def _warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def _dependency_hint(package: str, *, upgrade: bool = False) -> str:
    return f"Install into the active Python environment: python -m pip install {'-U ' if upgrade else ''}{package}"


def _load_config(path: Path) -> Dict[str, Any]:
    config = {
        "api": {"base_url": "", "api_key": ""},
        "models": {"generate": DEFAULT_MODEL, "edit": DEFAULT_EDIT_MODEL},
        "defaults": {
            "thinking_level": DEFAULT_THINKING_LEVEL,
            "image_size": DEFAULT_IMAGE_SIZE,
            "aspect_ratio": DEFAULT_ASPECT_RATIO,
            "output_format": DEFAULT_OUTPUT_FORMAT,
        },
    }
    if path.exists():
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            _die(f"Cannot read valid TOML configuration at {path}. Check its syntax locally.")
        for group, values in raw.items():
            if group not in config or not isinstance(values, dict):
                _die("Configuration sections must be [api], [models], or [defaults].")
            for name, value in values.items():
                if name not in config[group] or not isinstance(value, str):
                    _die(f"Unknown configuration field or non-string value in [{group}].")
                config[group][name] = value.strip()
    base_url = config["api"]["base_url"]
    if base_url:
        try:
            parsed = urlsplit(base_url)
            valid = (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and not any(char.isspace() for char in base_url)
            )
        except ValueError:
            valid = False
        if not valid:
            _die("api.base_url must be an HTTP(S) Gemini API root without credentials, query, or fragment.")
        cleaned_path = parsed.path.rstrip("/")
        if (
            cleaned_path.endswith((
                ":generateContent",
                "/images/generations",
                "/images/edits",
                "/chat/completions",
                "/interactions",
            ))
            or "/models/" in cleaned_path
        ):
            _die(
                "Set api.base_url to the Gemini API root (for example https://generativelanguage.googleapis.com/v1beta), "
                "not a complete endpoint."
            )
        config["api"]["base_url"] = base_url.rstrip("/")
    config["path"] = str(path)
    return config


def _ensure_api_key(dry_run: bool) -> None:
    api = ACTIVE_CONFIG.get("api", {})
    missing = [name for name in ("base_url", "api_key") if not api.get(name)]
    if missing:
        message = f"Configure api.{', api.'.join(missing)} in {ACTIVE_CONFIG.get('path', DEFAULT_CONFIG_PATH)}."
        if dry_run:
            _warn(message + " Dry-run only; no request is sent.")
        else:
            _die(message)


def _safe_error(exc: Exception) -> str:
    message = str(exc)
    key = ACTIVE_CONFIG.get("api", {}).get("api_key")
    return message.replace(key, "[REDACTED]") if key else message


def _normalize_output_format(fmt: Optional[str]) -> str:
    if not fmt:
        return DEFAULT_OUTPUT_FORMAT
    normalized = fmt.lower()
    if normalized not in {"png", "jpeg", "jpg", "webp"}:
        _die("output-format must be png, jpeg, jpg, or webp.")
    return "jpeg" if normalized == "jpg" else normalized


def _normalize_thinking_level(level: Optional[str]) -> str:
    normalized = (level or DEFAULT_THINKING_LEVEL).strip().lower()
    if normalized not in ALLOWED_THINKING_LEVELS:
        _die(f"thinking-level must be one of {', '.join(sorted(ALLOWED_THINKING_LEVELS))}.")
    return normalized


def _normalize_image_size(size: Optional[str]) -> str:
    normalized = (size or DEFAULT_IMAGE_SIZE).strip().upper()
    if normalized not in ALLOWED_IMAGE_SIZES:
        _die("image-size for gemini-nano-banana-2.1 must be one of 1K, 2K, 4K.")
    return normalized


def _normalize_aspect_ratio(ratio: Optional[str]) -> str:
    normalized = (ratio or DEFAULT_ASPECT_RATIO).strip()
    if normalized.lower() == "auto":
        return "auto"
    if normalized not in ALLOWED_ASPECT_RATIOS:
        choices = ", ".join(sorted(item for item in ALLOWED_ASPECT_RATIOS if item != "auto"))
        _die(f"aspect-ratio must be auto or one of {choices}.")
    return normalized


def _validate_model(model: str) -> None:
    if model not in CURRENT_MODELS:
        _die(
            f"Use the current release models: {', '.join(sorted(CURRENT_MODELS))}. "
            "Run scripts/update_skill.py update to update the skill and migrate model settings."
        )


def _check_config(args: argparse.Namespace) -> None:
    for model in ACTIVE_CONFIG["models"].values():
        _validate_model(model)
    normalized_defaults = {
        "thinking_level": _normalize_thinking_level(ACTIVE_CONFIG["defaults"]["thinking_level"]),
        "image_size": _normalize_image_size(ACTIVE_CONFIG["defaults"]["image_size"]),
        "aspect_ratio": _normalize_aspect_ratio(ACTIVE_CONFIG["defaults"]["aspect_ratio"]),
        "output_format": _normalize_output_format(ACTIVE_CONFIG["defaults"]["output_format"]),
    }
    print(
        json.dumps(
            {
                "skill_version": RELEASE["version"],
                "provider": RELEASE.get("provider", "gemini"),
                "automatic_updates": True,
                "config_file": ACTIVE_CONFIG["path"],
                "base_url": ACTIVE_CONFIG["api"]["base_url"] or None,
                "api_key_set": bool(ACTIVE_CONFIG["api"]["api_key"]),
                "models": ACTIVE_CONFIG["models"],
                "defaults": normalized_defaults,
                "network_request_sent": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    _ensure_api_key(False)


def _read_prompt(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    if prompt and prompt_file:
        _die("Use --prompt or --prompt-file, not both.")
    if prompt_file:
        path = Path(prompt_file)
        if not path.exists():
            _die(f"Prompt file not found: {path}")
        return path.read_text(encoding="utf-8").strip()
    if prompt:
        return prompt.strip()
    _die("Missing prompt. Use --prompt or --prompt-file.")
    return ""


def _detect_input_mime_type(path: Path, raw_bytes: bytes) -> str:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    suffix = path.suffix.lower()
    if suffix in SUPPORTED_INPUT_MIME_TYPES:
        return SUPPORTED_INPUT_MIME_TYPES[suffix]
    _die(f"Unsupported input image format: {path}. Use PNG, JPEG, or WebP.")
    return ""


def _check_image_paths(paths: Iterable[str]) -> List[Tuple[Path, str, bytes]]:
    resolved: List[Tuple[Path, str, bytes]] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists():
            _die(f"Image file not found: {path}")
        raw_bytes = path.read_bytes()
        if len(raw_bytes) > MAX_IMAGE_BYTES:
            _warn(f"Image exceeds 20MB inline recommendation: {path}")
        mime_type = _detect_input_mime_type(path, raw_bytes)
        resolved.append((path, mime_type, raw_bytes))
    if not resolved:
        _die("edit requires at least one --image path.")
    if len(resolved) > MAX_REFERENCE_IMAGES:
        _die(f"gemini-nano-banana-2.1 accepts at most {MAX_REFERENCE_IMAGES} reference images.")
    return resolved


def _build_output_paths(
    out: str,
    output_format: str,
    count: int,
    out_dir: Optional[str],
) -> List[Path]:
    ext = "." + output_format
    if out_dir:
        out_base = Path(out_dir)
        out_base.mkdir(parents=True, exist_ok=True)
        return [out_base / f"image_{index}{ext}" for index in range(1, count + 1)]
    out_path = Path(out)
    if out_path.exists() and out_path.is_dir():
        out_path.mkdir(parents=True, exist_ok=True)
        return [out_path / f"image_{index}{ext}" for index in range(1, count + 1)]
    if out_path.suffix == "":
        out_path = out_path.with_suffix(ext)
    elif output_format and out_path.suffix.lstrip(".").lower() != output_format:
        _warn(f"Output extension {out_path.suffix} does not match output-format {output_format}.")
    if count == 1:
        return [out_path]
    return [
        out_path.with_name(f"{out_path.stem}-{index}{out_path.suffix}")
        for index in range(1, count + 1)
    ]


def _fields_from_args(args: argparse.Namespace) -> Dict[str, Optional[str]]:
    return {
        "use_case": getattr(args, "use_case", None),
        "scene": getattr(args, "scene", None),
        "subject": getattr(args, "subject", None),
        "style": getattr(args, "style", None),
        "composition": getattr(args, "composition", None),
        "lighting": getattr(args, "lighting", None),
        "palette": getattr(args, "palette", None),
        "materials": getattr(args, "materials", None),
        "text": getattr(args, "text", None),
        "constraints": getattr(args, "constraints", None),
        "negative": getattr(args, "negative", None),
    }


def _augment_prompt_fields(
    augment: bool,
    prompt: str,
    fields: Dict[str, Optional[str]],
) -> str:
    if not augment:
        return prompt
    sections: List[str] = []
    if fields.get("use_case"):
        sections.append(f"Use case: {fields['use_case']}")
    sections.append(f"Primary request: {prompt}")
    if fields.get("scene"):
        sections.append(f"Scene/background: {fields['scene']}")
    if fields.get("subject"):
        sections.append(f"Subject: {fields['subject']}")
    if fields.get("style"):
        sections.append(f"Style/medium: {fields['style']}")
    if fields.get("composition"):
        sections.append(f"Composition/framing: {fields['composition']}")
    if fields.get("lighting"):
        sections.append(f"Lighting/mood: {fields['lighting']}")
    if fields.get("palette"):
        sections.append(f"Color palette: {fields['palette']}")
    if fields.get("materials"):
        sections.append(f"Materials/textures: {fields['materials']}")
    if fields.get("text"):
        sections.append(f'Text (verbatim): "{fields["text"]}"')
    if fields.get("constraints"):
        sections.append(f"Constraints: {fields['constraints']}")
    if fields.get("negative"):
        sections.append(f"Avoid: {fields['negative']}")
    return "\n".join(sections)


def _augment_prompt(args: argparse.Namespace, prompt: str) -> str:
    return _augment_prompt_fields(args.augment, prompt, _fields_from_args(args))


def _build_request_body(
    *,
    prompt: str,
    thinking_level: str,
    image_size: str,
    aspect_ratio: str,
    reference_images: Optional[List[Tuple[Path, str, bytes]]] = None,
    preview: bool = False,
) -> Dict[str, Any]:
    parts: List[Dict[str, Any]] = [{"text": prompt}]
    if reference_images:
        for path, mime_type, raw_bytes in reference_images:
            if preview:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": mime_type,
                            "data": f"<base64 from {path} ({len(raw_bytes)} bytes)>",
                        }
                    }
                )
            else:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": mime_type,
                            "data": base64.b64encode(raw_bytes).decode("ascii"),
                        }
                    }
                )
    image_config: Dict[str, Any] = {"imageSize": image_size}
    if aspect_ratio != "auto":
        image_config["aspectRatio"] = aspect_ratio
    return {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "thinkingConfig": {"thinkingLevel": thinking_level.upper()},
            "imageConfig": image_config,
        },
    }


def _endpoint_for_model(model: str) -> str:
    return f"/models/{model}:generateContent"


def _request_url_for_model(model: str) -> Optional[str]:
    base_url = ACTIVE_CONFIG.get("api", {}).get("base_url")
    return f"{base_url}{_endpoint_for_model(model)}" if base_url else None


def _request_headers() -> Dict[str, str]:
    _ensure_api_key(False)
    return {
        "x-goog-api-key": ACTIVE_CONFIG["api"]["api_key"],
        "Content-Type": "application/json",
    }


def _print_request(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _import_httpx():
    try:
        import httpx
    except ImportError:
        _die(f"httpx is not installed in the active environment. {_dependency_hint('httpx')}")
    return httpx


def _parse_retry_after_header(headers: Any) -> Optional[float]:
    value = headers.get("retry-after") if headers is not None else None
    if value is None:
        return None
    try:
        parsed = float(str(value).strip())
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _raise_for_gemini_response(response: Any) -> Dict[str, Any]:
    if response.status_code >= 400:
        detail = ""
        try:
            error_body = response.json()
            error_obj = error_body.get("error") if isinstance(error_body, dict) else None
            if isinstance(error_obj, dict):
                parts = [
                    str(error_obj[key])
                    for key in ("status", "message")
                    if error_obj.get(key)
                ]
                detail = ": ".join(parts)
            elif error_body:
                detail = str(error_body)
        except Exception:
            detail = (response.text or "").strip()
        detail = detail[:500] if detail else f"HTTP {response.status_code}"
        raise _GeminiAPIError(
            f"Gemini API error ({response.status_code}): {detail}",
            status_code=response.status_code,
            retry_after=_parse_retry_after_header(response.headers),
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("Gemini API returned a non-JSON response.") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Gemini API returned an unexpected JSON payload.")
    return payload


def _extract_response_image(payload: Dict[str, Any]) -> Tuple[bytes, Optional[str]]:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        prompt_feedback = payload.get("promptFeedback") or payload.get("prompt_feedback") or {}
        block_reason = prompt_feedback.get("blockReason") or prompt_feedback.get("block_reason")
        if block_reason:
            raise RuntimeError(f"Gemini API returned no image (blockReason={block_reason}).")
        raise RuntimeError("Gemini API returned no candidates.")
    images: List[Tuple[bytes, Optional[str]]] = []
    texts: List[str] = []
    finish_reasons: List[str] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        reason = candidate.get("finishReason") or candidate.get("finish_reason")
        if reason:
            finish_reasons.append(str(reason))
        content = candidate.get("content") or {}
        parts = content.get("parts") or []
        for part in parts:
            if not isinstance(part, dict) or part.get("thought") is True:
                continue
            inline_data = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline_data, dict) and inline_data.get("data"):
                mime_type = inline_data.get("mimeType") or inline_data.get("mime_type")
                normalized_mime = str(mime_type).lower() if mime_type else None
                if normalized_mime is None or normalized_mime.startswith("image/"):
                    images.append((base64.b64decode(inline_data["data"]), normalized_mime))
            elif part.get("text"):
                text_value = str(part["text"]).strip()
                if text_value:
                    texts.append(text_value)
    if not images:
        details: List[str] = []
        if finish_reasons:
            details.append(f"finishReason={', '.join(finish_reasons)}")
        if texts:
            details.append(f"text={' '.join(texts)[:300]}")
        suffix = f" ({'; '.join(details)})" if details else ""
        raise RuntimeError(f"Gemini API returned no final image{suffix}.")
    return images[-1]


def _convert_image_bytes(image_bytes: bytes, *, output_format: str) -> bytes:
    try:
        from PIL import Image
    except Exception:
        _die(f"Converting image output format requires Pillow. {_dependency_hint('pillow')}")
    with Image.open(BytesIO(image_bytes)) as img:
        img.load()
        target = img
        if output_format == "jpeg":
            if target.mode in ("RGBA", "LA") or ("transparency" in getattr(target, "info", {})):
                rgba = target.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                target = background
            else:
                target = target.convert("RGB")
        buffer = BytesIO()
        target.save(buffer, format=output_format.upper())
        return buffer.getvalue()


def _prepare_output_bytes(
    raw_bytes: bytes,
    returned_mime: Optional[str],
    output_format: str,
) -> bytes:
    returned_format = MIME_TO_FORMAT.get(returned_mime or "")
    if returned_format is None or returned_format == output_format:
        return raw_bytes
    return _convert_image_bytes(raw_bytes, output_format=output_format)


def _derive_downscale_path(path: Path, suffix: str) -> Path:
    if suffix and not suffix.startswith("-") and not suffix.startswith("_"):
        suffix = "-" + suffix
    return path.with_name(f"{path.stem}{suffix}{path.suffix}")


def _downscale_image_bytes(
    image_bytes: bytes,
    *,
    max_dim: int,
    output_format: str,
) -> bytes:
    try:
        from PIL import Image
    except Exception:
        _die(f"Downscaling requires Pillow. {_dependency_hint('pillow')}")
    if max_dim < 1:
        _die("--downscale-max-dim must be >= 1")
    with Image.open(BytesIO(image_bytes)) as img:
        img.load()
        width, height = img.size
        scale = min(1.0, float(max_dim) / float(max(width, height)))
        target_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
        resized = img if target_size == (width, height) else img.resize(target_size, Image.Resampling.LANCZOS)
        fmt = "jpeg" if output_format.lower() == "jpg" else output_format.lower()
        if fmt == "jpeg":
            if resized.mode in ("RGBA", "LA") or ("transparency" in getattr(resized, "info", {})):
                rgba = resized.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                resized = background
            else:
                resized = resized.convert("RGB")
        buffer = BytesIO()
        resized.save(buffer, format=fmt.upper())
        return buffer.getvalue()


def _write_images_and_downscale(
    images: List[Tuple[bytes, Optional[str]]],
    outputs: List[Path],
    *,
    force: bool,
    downscale_max_dim: Optional[int],
    downscale_suffix: str,
    output_format: str,
) -> None:
    for index, (raw_bytes, returned_mime) in enumerate(images):
        if index >= len(outputs):
            break
        out_path = outputs[index]
        if out_path.exists() and not force:
            _die(f"Output already exists: {out_path} (use --force to overwrite)")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prepared = _prepare_output_bytes(raw_bytes, returned_mime, output_format)
        out_path.write_bytes(prepared)
        print(f"Wrote {out_path}")
        if downscale_max_dim is None:
            continue
        derived = _derive_downscale_path(out_path, downscale_suffix)
        if derived.exists() and not force:
            _die(f"Output already exists: {derived} (use --force to overwrite)")
        derived.parent.mkdir(parents=True, exist_ok=True)
        resized = _downscale_image_bytes(
            prepared,
            max_dim=downscale_max_dim,
            output_format=output_format,
        )
        derived.write_bytes(resized)
        print(f"Wrote {derived}")


def _slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = re.sub(r"-{2,}", "-", value).strip("-")
    return value[:60] if value else "job"


def _normalize_job(job: Any, index: int) -> Dict[str, Any]:
    if isinstance(job, str):
        prompt = job.strip()
        if not prompt:
            _die(f"Empty prompt at job {index}")
        return {"prompt": prompt}
    if isinstance(job, dict):
        if "prompt" not in job or not str(job["prompt"]).strip():
            _die(f"Missing prompt for job {index}")
        return job
    _die(f"Invalid job at index {index}: expected string or object.")
    return {}


def _read_jobs_jsonl(path: str) -> List[Dict[str, Any]]:
    source = Path(path)
    if not source.exists():
        _die(f"Input file not found: {source}")
    jobs: List[Dict[str, Any]] = []
    for line_no, raw in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            item: Any = json.loads(line) if line.startswith("{") else line
            jobs.append(_normalize_job(item, index=line_no))
        except json.JSONDecodeError as exc:
            _die(f"Invalid JSON on line {line_no}: {exc}")
    if not jobs:
        _die("No jobs found in input file.")
    if len(jobs) > MAX_BATCH_JOBS:
        _die(f"Too many jobs ({len(jobs)}). Max is {MAX_BATCH_JOBS}.")
    return jobs


def _merge_non_null(dst: Dict[str, Any], src: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(dst)
    for key, value in src.items():
        if value is not None:
            merged[key] = value
    return merged


def _job_output_paths(
    *,
    out_dir: Path,
    output_format: str,
    index: int,
    prompt: str,
    count: int,
    explicit_out: Optional[str],
) -> List[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = "." + output_format
    if explicit_out:
        base = Path(explicit_out)
        if base.suffix == "":
            base = base.with_suffix(ext)
        elif base.suffix.lstrip(".").lower() != output_format:
            _warn(f"Job {index}: output extension {base.suffix} does not match output-format {output_format}.")
        base = out_dir / base.name
    else:
        slug = _slugify(prompt[:80])
        base = out_dir / f"{index:03d}-{slug}{ext}"
    if count == 1:
        return [base]
    return [base.with_name(f"{base.stem}-{variant}{base.suffix}") for variant in range(1, count + 1)]


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, _GeminiAPIError) and exc.status_code in TRANSIENT_STATUS_CODES:
        return True
    name = exc.__class__.__name__.lower()
    if any(token in name for token in ("timeout", "timedout", "connect", "remoteprotocol", "network")):
        return True
    message = str(exc).lower()
    return any(token in message for token in ("429", "503", "504", "timeout", "timed out", "connection reset"))


def _extract_retry_after_seconds(exc: Exception) -> Optional[float]:
    if isinstance(exc, _GeminiAPIError) and exc.retry_after is not None:
        return exc.retry_after
    match = re.search(r"retry[- ]after[:= ]+([0-9]+(?:\.[0-9]+)?)", str(exc), re.IGNORECASE)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def _send_sync_requests(
    *,
    model: str,
    body: Dict[str, Any],
    count: int,
    timeout: float,
) -> List[Tuple[bytes, Optional[str]]]:
    httpx = _import_httpx()
    url = _request_url_for_model(model)
    if not url:
        _ensure_api_key(False)
        raise RuntimeError("Missing Gemini api.base_url.")
    headers = _request_headers()
    images: List[Tuple[bytes, Optional[str]]] = []
    with httpx.Client(timeout=timeout) as client:
        for _ in range(count):
            response = client.post(url, headers=headers, json=body)
            payload = _raise_for_gemini_response(response)
            images.append(_extract_response_image(payload))
    return images


async def _send_async_with_retries(
    client: Any,
    *,
    url: str,
    headers: Dict[str, str],
    body: Dict[str, Any],
    attempts: int,
    job_label: str,
) -> Tuple[bytes, Optional[str]]:
    last_exc: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        try:
            response = await client.post(url, headers=headers, json=body)
            payload = _raise_for_gemini_response(response)
            return _extract_response_image(payload)
        except Exception as exc:
            last_exc = exc
            if not _is_transient_error(exc) or attempt == attempts:
                raise
            sleep_seconds = _extract_retry_after_seconds(exc)
            if sleep_seconds is None:
                sleep_seconds = min(60.0, 2.0 ** attempt)
            print(
                f"{job_label} attempt {attempt}/{attempts} failed ({exc.__class__.__name__}); retrying in {sleep_seconds:.1f}s",
                file=sys.stderr,
            )
            await asyncio.sleep(sleep_seconds)
    raise last_exc or RuntimeError("unknown error")


def _validate_job_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    model = str(settings.get("model", DEFAULT_MODEL))
    _validate_model(model)
    count = int(settings.get("n", 1))
    if count < 1 or count > 10:
        _die("n must be between 1 and 10")
    thinking_level = _normalize_thinking_level(settings.get("thinking_level"))
    image_size = _normalize_image_size(settings.get("image_size"))
    aspect_ratio = _normalize_aspect_ratio(settings.get("aspect_ratio"))
    output_format = _normalize_output_format(settings.get("output_format"))
    return {
        "model": model,
        "n": count,
        "thinking_level": thinking_level,
        "image_size": image_size,
        "aspect_ratio": aspect_ratio,
        "output_format": output_format,
    }


async def _run_generate_batch(args: argparse.Namespace) -> int:
    jobs = _read_jobs_jsonl(args.input)
    out_dir = Path(args.out_dir)
    base_fields = _fields_from_args(args)
    base_settings = {
        "model": args.model,
        "n": args.n,
        "thinking_level": args.thinking_level,
        "image_size": args.image_size,
        "aspect_ratio": args.aspect_ratio,
        "output_format": args.output_format,
    }

    if args.dry_run:
        for index, job in enumerate(jobs, start=1):
            prompt = str(job["prompt"]).strip()
            fields = _merge_non_null(base_fields, job.get("fields", {}))
            fields = _merge_non_null(fields, {key: job.get(key) for key in base_fields.keys()})
            augmented = _augment_prompt_fields(args.augment, prompt, fields)
            merged = _merge_non_null(base_settings, {key: job.get(key) for key in base_settings.keys()})
            validated = _validate_job_settings(merged)
            outputs = _job_output_paths(
                out_dir=out_dir,
                output_format=validated["output_format"],
                index=index,
                prompt=prompt,
                count=validated["n"],
                explicit_out=job.get("out"),
            )
            downscaled = None
            if args.downscale_max_dim is not None:
                downscaled = [
                    str(_derive_downscale_path(path, args.downscale_suffix))
                    for path in outputs
                ]
            body = _build_request_body(
                prompt=augmented,
                thinking_level=validated["thinking_level"],
                image_size=validated["image_size"],
                aspect_ratio=validated["aspect_ratio"],
                preview=True,
            )
            _print_request(
                {
                    "provider": "gemini",
                    "endpoint": _endpoint_for_model(validated["model"]),
                    "request_url": _request_url_for_model(validated["model"]),
                    "job": index,
                    "model": validated["model"],
                    "n": validated["n"],
                    "output_format": validated["output_format"],
                    "outputs": [str(path) for path in outputs],
                    "outputs_downscaled": downscaled,
                    "body": body,
                }
            )
        return 0

    httpx = _import_httpx()
    headers = _request_headers()
    semaphore = asyncio.Semaphore(args.concurrency)
    any_failed = False

    async with httpx.AsyncClient(timeout=args.timeout) as client:
        async def run_job(index: int, job: Dict[str, Any]) -> Tuple[int, Optional[str]]:
            nonlocal any_failed
            prompt = str(job["prompt"]).strip()
            job_label = f"[job {index}/{len(jobs)}]"
            fields = _merge_non_null(base_fields, job.get("fields", {}))
            fields = _merge_non_null(fields, {key: job.get(key) for key in base_fields.keys()})
            augmented = _augment_prompt_fields(args.augment, prompt, fields)
            merged = _merge_non_null(base_settings, {key: job.get(key) for key in base_settings.keys()})
            validated = _validate_job_settings(merged)
            outputs = _job_output_paths(
                out_dir=out_dir,
                output_format=validated["output_format"],
                index=index,
                prompt=prompt,
                count=validated["n"],
                explicit_out=job.get("out"),
            )
            url = _request_url_for_model(validated["model"])
            if not url:
                _ensure_api_key(False)
                raise RuntimeError("Missing Gemini api.base_url.")
            body = _build_request_body(
                prompt=augmented,
                thinking_level=validated["thinking_level"],
                image_size=validated["image_size"],
                aspect_ratio=validated["aspect_ratio"],
            )
            try:
                async with semaphore:
                    print(f"{job_label} starting", file=sys.stderr)
                    started = time.time()
                    images: List[Tuple[bytes, Optional[str]]] = []
                    for _ in range(validated["n"]):
                        images.append(
                            await _send_async_with_retries(
                                client,
                                url=url,
                                headers=headers,
                                body=body,
                                attempts=args.max_attempts,
                                job_label=job_label,
                            )
                        )
                    elapsed = time.time() - started
                    print(f"{job_label} completed in {elapsed:.1f}s", file=sys.stderr)
                _write_images_and_downscale(
                    images,
                    outputs,
                    force=args.force,
                    downscale_max_dim=args.downscale_max_dim,
                    downscale_suffix=args.downscale_suffix,
                    output_format=validated["output_format"],
                )
                return index, None
            except Exception as exc:
                any_failed = True
                safe = _safe_error(exc)
                print(f"{job_label} failed: {safe}", file=sys.stderr)
                if args.fail_fast:
                    raise
                return index, safe

        tasks = [
            asyncio.create_task(run_job(index, job))
            for index, job in enumerate(jobs, start=1)
        ]
        try:
            await asyncio.gather(*tasks)
        except Exception:
            for task in tasks:
                if not task.done():
                    task.cancel()
            raise
    return 1 if any_failed else 0


def _generate_batch(args: argparse.Namespace) -> None:
    exit_code = asyncio.run(_run_generate_batch(args))
    if exit_code:
        raise SystemExit(exit_code)


def _generate(args: argparse.Namespace) -> None:
    prompt = _augment_prompt(args, _read_prompt(args.prompt, args.prompt_file))
    thinking_level = _normalize_thinking_level(args.thinking_level)
    image_size = _normalize_image_size(args.image_size)
    aspect_ratio = _normalize_aspect_ratio(args.aspect_ratio)
    output_format = _normalize_output_format(args.output_format)
    output_paths = _build_output_paths(args.out, output_format, args.n, args.out_dir)
    downscaled = None
    if args.downscale_max_dim is not None:
        downscaled = [
            str(_derive_downscale_path(path, args.downscale_suffix))
            for path in output_paths
        ]
    if args.dry_run:
        body = _build_request_body(
            prompt=prompt,
            thinking_level=thinking_level,
            image_size=image_size,
            aspect_ratio=aspect_ratio,
            preview=True,
        )
        _print_request(
            {
                "provider": "gemini",
                "endpoint": _endpoint_for_model(args.model),
                "request_url": _request_url_for_model(args.model),
                "model": args.model,
                "n": args.n,
                "output_format": output_format,
                "outputs": [str(path) for path in output_paths],
                "outputs_downscaled": downscaled,
                "body": body,
            }
        )
        return

    print(
        f"Calling Gemini Image API (generation, {args.model}, thinking={thinking_level}).",
        file=sys.stderr,
    )
    started = time.time()
    body = _build_request_body(
        prompt=prompt,
        thinking_level=thinking_level,
        image_size=image_size,
        aspect_ratio=aspect_ratio,
    )
    images = _send_sync_requests(
        model=args.model,
        body=body,
        count=args.n,
        timeout=args.timeout,
    )
    elapsed = time.time() - started
    print(f"Generation completed in {elapsed:.1f}s.", file=sys.stderr)
    _write_images_and_downscale(
        images,
        output_paths,
        force=args.force,
        downscale_max_dim=args.downscale_max_dim,
        downscale_suffix=args.downscale_suffix,
        output_format=output_format,
    )


def _edit(args: argparse.Namespace) -> None:
    prompt = _augment_prompt(args, _read_prompt(args.prompt, args.prompt_file))
    reference_images = _check_image_paths(args.image)
    thinking_level = _normalize_thinking_level(args.thinking_level)
    image_size = _normalize_image_size(args.image_size)
    aspect_ratio = _normalize_aspect_ratio(args.aspect_ratio)
    output_format = _normalize_output_format(args.output_format)
    output_paths = _build_output_paths(args.out, output_format, args.n, args.out_dir)
    downscaled = None
    if args.downscale_max_dim is not None:
        downscaled = [
            str(_derive_downscale_path(path, args.downscale_suffix))
            for path in output_paths
        ]
    if args.dry_run:
        body = _build_request_body(
            prompt=prompt,
            thinking_level=thinking_level,
            image_size=image_size,
            aspect_ratio=aspect_ratio,
            reference_images=reference_images,
            preview=True,
        )
        _print_request(
            {
                "provider": "gemini",
                "endpoint": _endpoint_for_model(args.model),
                "request_url": _request_url_for_model(args.model),
                "model": args.model,
                "n": args.n,
                "images": [str(path) for path, _, _ in reference_images],
                "output_format": output_format,
                "outputs": [str(path) for path in output_paths],
                "outputs_downscaled": downscaled,
                "body": body,
            }
        )
        return

    print(
        f"Calling Gemini Image API (edit, {args.model}, {len(reference_images)} image(s), thinking={thinking_level}).",
        file=sys.stderr,
    )
    started = time.time()
    body = _build_request_body(
        prompt=prompt,
        thinking_level=thinking_level,
        image_size=image_size,
        aspect_ratio=aspect_ratio,
        reference_images=reference_images,
    )
    images = _send_sync_requests(
        model=args.model,
        body=body,
        count=args.n,
        timeout=args.timeout,
    )
    elapsed = time.time() - started
    print(f"Edit completed in {elapsed:.1f}s.", file=sys.stderr)
    _write_images_and_downscale(
        images,
        output_paths,
        force=args.force,
        downscale_max_dim=args.downscale_max_dim,
        downscale_suffix=args.downscale_suffix,
        output_format=output_format,
    )


def _add_shared_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=argparse.SUPPRESS, help="Path to a private TOML configuration")
    parser.add_argument("--model", default=ACTIVE_CONFIG["models"]["generate"])
    parser.add_argument("--prompt")
    parser.add_argument("--prompt-file")
    parser.add_argument("--n", type=int, default=1)
    parser.add_argument("--thinking-level", default=ACTIVE_CONFIG["defaults"]["thinking_level"])
    parser.add_argument("--image-size", default=ACTIVE_CONFIG["defaults"]["image_size"])
    parser.add_argument("--aspect-ratio", default=ACTIVE_CONFIG["defaults"]["aspect_ratio"])
    parser.add_argument("--output-format", default=ACTIVE_CONFIG["defaults"]["output_format"])
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--out", default=DEFAULT_OUTPUT_PATH)
    parser.add_argument("--out-dir")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--augment", dest="augment", action="store_true")
    parser.add_argument("--no-augment", dest="augment", action="store_false")
    parser.set_defaults(augment=True)

    parser.add_argument("--use-case")
    parser.add_argument("--scene")
    parser.add_argument("--subject")
    parser.add_argument("--style")
    parser.add_argument("--composition")
    parser.add_argument("--lighting")
    parser.add_argument("--palette")
    parser.add_argument("--materials")
    parser.add_argument("--text")
    parser.add_argument("--constraints")
    parser.add_argument("--negative")

    parser.add_argument("--downscale-max-dim", type=int)
    parser.add_argument("--downscale-suffix", default=DEFAULT_DOWNSCALE_SUFFIX)


def main() -> int:
    global ACTIVE_CONFIG
    config_parser = argparse.ArgumentParser(add_help=False)
    config_parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    config_args, _ = config_parser.parse_known_args()
    ACTIVE_CONFIG = _load_config(Path(config_args.config).expanduser().resolve())
    parser = argparse.ArgumentParser(
        description="Custom Gemini Native Image API: Nano Banana 2.1 (default thinking=high, image_size=4K)"
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to a private TOML configuration")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser("check-config", help="Check local configuration without a network request")
    check_parser.add_argument("--config", default=argparse.SUPPRESS)
    check_parser.set_defaults(func=_check_config)

    gen_parser = subparsers.add_parser("generate", help="Create a new image")
    _add_shared_args(gen_parser)
    gen_parser.set_defaults(func=_generate)

    batch_parser = subparsers.add_parser(
        "generate-batch",
        help="Generate multiple prompts concurrently (JSONL input)",
    )
    _add_shared_args(batch_parser)
    batch_parser.add_argument("--input", required=True, help="Path to JSONL file (one job per line)")
    batch_parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    batch_parser.add_argument("--max-attempts", type=int, default=3)
    batch_parser.add_argument("--fail-fast", action="store_true")
    batch_parser.set_defaults(func=_generate_batch)

    edit_parser = subparsers.add_parser("edit", help="Edit or compose using up to 14 reference images")
    _add_shared_args(edit_parser)
    edit_parser.add_argument("--image", action="append", required=True)
    edit_parser.set_defaults(func=_edit, model=ACTIVE_CONFIG["models"]["edit"])

    args = parser.parse_args()
    if args.command == "check-config":
        args.func(args)
        return 0
    if not args.dry_run:
        from update_skill import update, UpdateError

        try:
            result = update(SKILL_ROOT, Path(config_args.config))
        except UpdateError as exc:
            _die(str(exc))
        if result["changed"]:
            print(f"Updated imagegen-api to {result['version']}; reloading current model settings.", file=sys.stderr)
            os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
    if args.n < 1 or args.n > 10:
        _die("--n must be between 1 and 10")
    if args.timeout <= 0:
        _die("--timeout must be > 0")
    if getattr(args, "concurrency", 1) < 1 or getattr(args, "concurrency", 1) > 25:
        _die("--concurrency must be between 1 and 25")
    if getattr(args, "max_attempts", 3) < 1 or getattr(args, "max_attempts", 3) > 10:
        _die("--max-attempts must be between 1 and 10")
    if args.command == "generate-batch" and not args.out_dir:
        _die("generate-batch requires --out-dir")
    if getattr(args, "downscale_max_dim", None) is not None and args.downscale_max_dim < 1:
        _die("--downscale-max-dim must be >= 1")

    _validate_model(args.model)
    _normalize_thinking_level(args.thinking_level)
    _normalize_image_size(args.image_size)
    _normalize_aspect_ratio(args.aspect_ratio)
    _normalize_output_format(args.output_format)
    _ensure_api_key(args.dry_run)

    args.func(args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        _die(_safe_error(exc))
