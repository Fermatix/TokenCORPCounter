"""Prepare optional Figma tools before local, network-blocked inference."""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from .figma_model import default_model_path

ROOT = Path(__file__).resolve().parents[1]
MODEL_ID = "Qwen/Qwen3-VL-4B-Instruct"
# Keep these bounds in sync with requirements-figma.txt. No heavy imports here.
DEPENDENCIES = (
    ("torch", (2, 6), None),
    ("torchvision", (0, 21), None),
    ("transformers", (4, 57), (5,)),
    ("huggingface-hub", (0, 34), (1,)),
)


class FigmaSetupError(RuntimeError):
    pass


def missing_dependencies() -> list[str]:
    missing = []
    for package, minimum, maximum in DEPENDENCIES:
        try:
            version = importlib.metadata.version(package)
            parts = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", version)
            release = tuple(int(part or 0) for part in parts.groups()) if parts else ()
            module = package.replace("-", "_")
            if not release or release < minimum or (maximum and release >= maximum) or not importlib.util.find_spec(module):
                missing.append(package)
        except (importlib.metadata.PackageNotFoundError, ImportError, ValueError):
            missing.append(package)
    return missing


def _json_file(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path.name}")
    return data


def _has_content(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return bool(stream.read(1))
    except OSError:
        return False


def _complete_weights(path: Path) -> bool:
    """Check safetensors length from its header without loading GB of weights."""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            length = struct.unpack("<Q", stream.read(8))[0]
            if not 0 < length <= min(size - 8, 32 << 20):
                return False
            header = json.loads(stream.read(length))
        offsets = [entry["data_offsets"] for name, entry in header.items() if name != "__metadata__"]
        return bool(offsets) and all(0 <= start <= end for start, end in offsets) and (
            max(end for _, end in offsets) + length + 8 == size)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, struct.error):
        return False


def model_problems(path: Path) -> list[str]:
    """Detect missing or interrupted downloads, including individual shards."""
    problems = []
    for name in ("config.json", "preprocessor_config.json", "tokenizer_config.json"):
        try:
            _json_file(path / name)
        except (OSError, ValueError):
            problems.append(name)
    fast_tokenizer = path / "tokenizer.json"
    if fast_tokenizer.is_file():
        try:
            if not isinstance(_json_file(fast_tokenizer).get("model"), dict):
                raise ValueError("Invalid tokenizer model")
        except (OSError, ValueError):
            problems.append(fast_tokenizer.name)
    elif _has_content(path / "tokenizer.model"):
        pass
    elif (path / "vocab.json").is_file():
        try:
            if not _json_file(path / "vocab.json"):
                raise ValueError("Empty vocabulary")
        except (OSError, ValueError):
            problems.append("vocab.json")
        if not _has_content(path / "merges.txt"):
            problems.append("merges.txt")
    else:
        problems.append("tokenizer.json")
    index = path / "model.safetensors.index.json"
    if index.is_file():
        try:
            mapping = _json_file(index)["weight_map"]
            if not isinstance(mapping, dict) or not mapping:
                raise ValueError("Empty weight map")
            names = set(mapping.values())
            if any(not isinstance(name, str) or Path(name).name != name or "\\" in name for name in names):
                raise ValueError("Unsafe shard path")
        except (OSError, ValueError, TypeError, KeyError):
            problems.append(index.name)
            names = set()
    else:
        names = {"model.safetensors"}
    problems.extend(sorted(name for name in names if not _complete_weights(path / name)))
    return problems


def _run(*arguments: str) -> None:
    env = dict(os.environ, HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
               DO_NOT_TRACK="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    try:
        subprocess.run(list(arguments), cwd=ROOT, env=env, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise FigmaSetupError("Не удалось подготовить Figma. Проверьте доступ к интернету и свободное место, "
                              "затем повторите запуск с --figma. Для отдельной подготовки: make setup-figma.") from error


def download_model(path: Path) -> None:
    """Download public weights only; called in a separate preparation process."""
    from huggingface_hub import hf_hub_download, snapshot_download

    # A truncated final file can still have Hub metadata marking it as cached.
    # Repair that file explicitly; missing shards keep the normal resumable path.
    for _ in range(2):
        damaged = [name for name in model_problems(path) if (path / name).is_file()]
        if not damaged:
            break
        for name in damaged:
            hf_hub_download(MODEL_ID, filename=name, local_dir=str(path), force_download=True, token=False)
    snapshot_download(MODEL_ID, local_dir=str(path), token=False,
                      allow_patterns=["*.json", "*.safetensors", "*.txt", "*.model", "*.jinja", "*.tiktoken"])


def prepare_native(*, required: bool = False) -> None:
    folder = ROOT / "tools" / "figma"
    manifest = folder / "node_modules" / "@grida" / "refig" / "package.json"
    try:
        expected = _json_file(folder / "package.json")["dependencies"]["@grida/refig"]
        installed = _json_file(manifest)
        renderer = manifest.parent / "dist" / "index.mjs"
        canvas = folder / "node_modules" / "@grida" / "canvas-wasm"
        canvas_version = installed["dependencies"]["@grida/canvas-wasm"]
        files = [folder / "render.mjs", renderer, canvas / "dist" / "grida_canvas_wasm.wasm",
                 canvas / "dist" / "grida-canvas-wasm.js", canvas / "dist" / "index.js"]
        if renderer.is_file():
            imports = re.findall(r'from\s+[\'"]([.]/[^\'"]+)[\'"]', renderer.read_text(encoding="utf-8"))
            files.extend(renderer.parent / name for name in imports)
        ready = (installed.get("version") == expected
                 and _json_file(canvas / "package.json").get("version") == canvas_version
                 and all(_has_content(file) for file in files))
    except (OSError, ValueError, KeyError, TypeError):
        ready = False
    if ready and not required:
        return
    npm, node = shutil.which("npm"), shutil.which("node")
    if not npm or not node:
        message = "Для чтения .fig нужен Node.js 22+; установите его и повторите --figma. JSON и PNG уже поддерживаются."
        if required:
            raise FigmaSetupError(message)
        print(f"Figma: {message}", file=sys.stderr, flush=True)
        return
    try:
        version = subprocess.run([node, "--version"], capture_output=True, text=True, check=True).stdout.strip()
        if int(version.lstrip("v").split(".")[0]) < 22:
            raise ValueError("Node.js too old")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        if required:
            raise FigmaSetupError("Для чтения .fig нужен Node.js 22+.") from error
        print("Figma: для чтения .fig обновите Node.js до версии 22+.", file=sys.stderr, flush=True)
        return
    print("Figma: устанавливаю локальный обработчик .fig…", file=sys.stderr, flush=True)
    try:
        _run(npm, "ci", "--prefix", str(ROOT / "tools" / "figma"), "--ignore-scripts", "--no-audit", "--no-fund")
    except FigmaSetupError:
        if required:
            raise
        print("Figma: не удалось установить обработчик .fig; JSON и PNG доступны. Повторите --figma для установки .fig.",
              file=sys.stderr, flush=True)


def _prepare_figma(model_path: Path | None = None, *, download: bool = False) -> Path:
    """Install missing tools in this interpreter; ready installations do no I/O over the network.

    Automatic downloads target the standard cache only. An explicit local path
    (including TOKEN_COUNTER_FIGMA_MODEL) is never populated with default weights,
    unless the explicit setup command passes download=True.
    """
    path = (model_path or default_model_path()).expanduser().resolve()
    custom = model_path is not None or bool(os.environ.get("TOKEN_COUNTER_FIGMA_MODEL"))
    problems = model_problems(path)
    if problems and custom and not download:
        raise FigmaSetupError(f"Локальная модель неполна: {path} ({', '.join(problems[:5])}). "
                              "Укажите готовую модель через --figma-model или уберите свой путь для автоматического скачивания.")
    missing = missing_dependencies()
    if missing:
        print(f"Figma: устанавливаю зависимости ({', '.join(missing)}). Нужен интернет; файлы макетов не отправляются.",
              file=sys.stderr, flush=True)
        _run(sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements-figma.txt"))
        importlib.invalidate_caches()
        if missing_dependencies():
            raise FigmaSetupError("Зависимости Figma установлены не полностью. Повторите запуск с --figma.")
    if problems:
        print(f"Figma: скачиваю {MODEL_ID} (около 8,3 ГиБ) в {path}. Это нужно один раз; файлы макетов не отправляются.",
              file=sys.stderr, flush=True)
        # A fresh process avoids cached Hub offline flags and imports from before pip installation.
        _run(sys.executable, "-c", "import sys; from pathlib import Path; "
             "from token_counter.figma_setup import download_model; download_model(Path(sys.argv[1]))", str(path))
        remaining = model_problems(path)
        if remaining:
            raise FigmaSetupError("Скачивание модели не завершено: " + ", ".join(remaining[:5]) +
                                  ". Повторите запуск с --figma; готовые части будут использованы повторно.")
    prepare_native()
    return path


def prepare_figma(model_path: Path | None = None, *, download: bool = False) -> Path:
    """Prepare first-use tools, preserving the ordinary count on filesystem errors."""
    try:
        return _prepare_figma(model_path, download=download)
    except OSError as error:
        raise FigmaSetupError(f"Нет доступа к локальным файлам Figma: {error}. "
                              "Проверьте права на каталог модели и повторите --figma.") from error
