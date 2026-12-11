"""Offline .fig / Figma REST JSON adapter backed by a separately installed Node tool.

Developer setup (once, with network access)::

    npm ci --prefix tools/figma --ignore-scripts --no-audit --no-fund

Analysis never installs dependencies or downloads fonts/assets. ``document`` in
the result is a REST response envelope (``{"document": DOCUMENT, ...}``). Image
paths are absolute. Local REST assets live in ``images/`` and ``fonts/`` beside
the JSON file; a directory containing ``document.json`` is also accepted.
``assets`` contains unchanged local IMAGE paint resources for successful screen
renders, keyed by ``image_ref``; file signatures/decoding are the caller's job.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parents[1] / "tools" / "figma"
NODE_TIMEOUT_SECONDS = 120
MAX_ASSETS = 12
MAX_ASSET_BYTES = 64 * 1024 * 1024
RENDERER_VERSION = "@grida/refig@0.0.7"
SETUP_COMMAND = "npm ci --prefix tools/figma --ignore-scripts --no-audit --no-fund"


class FigmaNativeError(RuntimeError):
    """The local file could not be decoded or the renderer failed."""


class FigmaSetupError(FigmaNativeError):
    """The optional local renderer has not been installed correctly."""


_ERRORS = {
    "INVALID_REQUEST": "Invalid request for the local Figma renderer.",
    "INVALID_JSON": "Invalid Figma JSON; expected a local REST file or document tree.",
    "FIG_PARSE": (
        "The proprietary .fig file could not be decoded by @grida/refig 0.0.7. "
        "It may be damaged or use an unsupported Figma format; export REST JSON or PNG screens."
    ),
    "NO_PAGES": "The Figma file contains no readable pages.",
    "INPUT_READ": "The local Figma input or one of its local resources could not be read.",
    "OUTPUT_WRITE": "The local Figma renderer could not write its output directory.",
    "OFFLINE_NETWORK_BLOCKED": "The Figma renderer attempted network access; the offline guard blocked it.",
    "RENDER_FAILED": "The local Figma renderer failed; diagnostic logs were excluded from the result.",
}


def _environment() -> dict[str, str]:
    """Keep OS essentials; never inherit Node preload code or credentials."""
    allowed = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "LANG", "TZ",
    }
    return {key: value for key, value in os.environ.items()
            if key.upper() in allowed or key.upper().startswith("LC_")}


def _validate_result(result: Any, output_dir: Path, max_screens: int) -> dict:
    # Only the protocol file is data: arbitrary stdout/stderr is never parsed,
    # included in warnings, or attached to exceptions sent to the report/model.
    if not isinstance(result, dict):
        raise FigmaNativeError("The local Figma renderer returned an invalid result.")
    if "error" in result:
        error = result["error"]
        code = error.get("code") if isinstance(error, dict) else None
        if code in {"SETUP", "UNSUPPORTED_NODE"}:
            raise FigmaSetupError(
                f"The local Figma renderer requires Node.js 22+ and its pinned dependencies. Run: {SETUP_COMMAND}"
            )
        raise FigmaNativeError(_ERRORS.get(code, _ERRORS["RENDER_FAILED"]))
    document = result.get("document")
    images = result.get("images")
    warnings = result.get("warnings")
    if not (isinstance(document, dict)
            and isinstance(document.get("document"), dict)
            and document["document"].get("type") == "DOCUMENT"
            and isinstance(document["document"].get("children"), list)
            and isinstance(images, list) and len(images) <= max_screens
            and isinstance(warnings, list) and all(isinstance(item, str) for item in warnings)
            and result.get("renderer_version") == RENDERER_VERSION):
        raise FigmaNativeError("The local Figma renderer returned an invalid result.")
    checked_images = []
    seen = set()
    for item in images:
        if (not isinstance(item, dict) or not isinstance(item.get("node_id"), str)
                or not isinstance(item.get("path"), str) or item["node_id"] in seen):
            raise FigmaNativeError("The local Figma renderer returned invalid image metadata.")
        image_path = Path(item["path"]).resolve()
        if (not image_path.is_relative_to(output_dir) or not image_path.is_file()
                or image_path.suffix.lower() != ".png"):
            raise FigmaNativeError("The local Figma renderer returned an invalid image path.")
        seen.add(item["node_id"])
        checked_images.append({"node_id": item["node_id"], "path": str(image_path)})
    # Older bridges omit assets. Originals are separate from screen PNGs and
    # need no extension: the parent validates raster signatures with Pillow.
    assets = result.get("assets", [])
    if (not isinstance(assets, list) or len(assets) > MAX_ASSETS
            or (assets and not checked_images)):
        raise FigmaNativeError("The local Figma renderer returned invalid asset metadata.")
    checked_assets = []
    seen_refs = set()
    asset_root = output_dir.resolve()
    for item in assets:
        if (not isinstance(item, dict) or not isinstance(item.get("image_ref"), str)
                or not item["image_ref"].strip() or item["image_ref"] in seen_refs
                or not isinstance(item.get("path"), str)):
            raise FigmaNativeError("The local Figma renderer returned invalid asset metadata.")
        try:
            asset_path = Path(item["path"])
            absolute = asset_path.is_absolute()
            asset_path = asset_path.resolve()
            valid = (absolute and asset_path != asset_root and asset_path.is_relative_to(asset_root)
                     and asset_path.is_file() and 0 < asset_path.stat().st_size <= MAX_ASSET_BYTES)
        except (OSError, ValueError, RuntimeError):
            valid = False
        if not valid:
            raise FigmaNativeError("The local Figma renderer returned an invalid asset path.")
        seen_refs.add(item["image_ref"])
        checked_assets.append({"image_ref": item["image_ref"], "path": str(asset_path)})
    return {"document": document, "images": checked_images, "assets": checked_assets, "warnings": warnings,
            "renderer_version": RENDERER_VERSION}


def render_local(
    input_path: Path,
    output_dir: Path,
    max_screens: int = 12,
    node_ids: list[str] | None = None,
) -> dict:
    """Parse locally and render at most ``max_screens`` top frames/instances.

    SECTION/GROUP containers are traversed. Frames/instances nested inside a
    frame, component or instance are excluded, even when requested explicitly.
    ``max_screens=0`` parses without loading the WASM renderer. Missing resources
    and partial renders are reported in ``warnings``. Invalid input/setup raises
    a ``FigmaNativeError`` (or its ``FigmaSetupError`` subclass).

    ``assets`` is a list of ``{"image_ref": str, "path": absolute_local_path}``
    for visible IMAGE paints in successfully rendered screens, including their
    descendants. Up to 12 unique refs are exported, each at most 64 MiB, as raw
    original bytes under hashed filenames inside ``output_dir``. Missing assets
    are skipped. This list is empty for parse-only calls and older bridges.
    """
    if isinstance(max_screens, bool) or not isinstance(max_screens, int) or max_screens < 0:
        raise ValueError("max_screens must be a non-negative integer")
    if node_ids is not None and (not isinstance(node_ids, list)
                                 or any(not isinstance(node_id, str) or not node_id.strip()
                                        for node_id in node_ids)):
        raise ValueError("node_ids must be a list of non-empty strings or None")
    input_path = Path(input_path).expanduser().resolve()
    if not input_path.exists():
        raise FileNotFoundError("The local Figma input does not exist.")
    if input_path.is_dir():
        input_path = input_path / "document.json"
        if not input_path.is_file():
            raise FileNotFoundError("The local Figma directory must contain document.json.")
    if not input_path.is_file() or input_path.suffix.lower() not in {".fig", ".json"}:
        raise ValueError("The local Figma input must be a .fig or .json file")
    node = shutil.which("node")
    if not node:
        raise FigmaSetupError("Node.js 22+ is required for local Figma rendering.")
    script = TOOL_DIR / "render.mjs"
    manifest = TOOL_DIR / "node_modules" / "@grida" / "refig" / "package.json"
    try:
        installed = json.loads(manifest.read_text(encoding="utf-8"))
        ready = installed.get("version") == "0.0.7" and script.is_file()
    except (OSError, ValueError, AttributeError):
        ready = False
    if not ready:
        raise FigmaSetupError(f"The local Figma renderer is not installed. Run: {SETUP_COMMAND}")
    output_dir = Path(output_dir).expanduser().resolve()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="token-counter-figma-") as temporary:
            result_path = Path(temporary) / "result.json"
            request = {"input_path": str(input_path), "output_dir": str(output_dir),
                       "max_screens": max_screens, "node_ids": node_ids,
                       "result_path": str(result_path)}
            completed = subprocess.run(
                [node, "--no-addons", str(script)], input=json.dumps(request, ensure_ascii=False),
                encoding="utf-8", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=NODE_TIMEOUT_SECONDS, shell=False, env=_environment(), cwd=str(TOOL_DIR),
            )
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise FigmaNativeError(
                    "The local Figma renderer exited without a valid result; logs were excluded."
                ) from None
            if completed.returncode and not (isinstance(result, dict) and "error" in result):
                raise FigmaNativeError(_ERRORS["RENDER_FAILED"])
            return _validate_result(result, output_dir, max_screens)
    except subprocess.TimeoutExpired:
        raise FigmaNativeError(
            f"The local Figma renderer exceeded its {NODE_TIMEOUT_SECONDS} second timeout."
        ) from None
    except OSError:
        raise FigmaNativeError("The local Figma renderer could not start or write its output.") from None
