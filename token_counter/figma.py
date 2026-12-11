"""Opt-in Figma scene analysis and collection of local visual inputs.

File workers collect inputs into a temporary directory. Only the main process
loads a vision model, after scanning has completed. Ordinary token totals never
include generated descriptions or a design-complexity multiplier.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
from collections import Counter
from pathlib import Path, PurePosixPath

from . import figma_model
from .core import Options, Source
from .figma_details import image_paints, plan_regions
from .figma_model import LocalVisionModel, cache_root, default_model_path, offline, parse_response
from .figma_model import parse_detail_response

VISION_CACHE_VERSION = "figma-v2"
REPORT_VERSION = "figma-report-v8"
ANALYSIS_VERSION = REPORT_VERSION
JSON_LIMIT = 128 << 20
IMAGE_LIMIT = 64 << 20
PREVIEW_EDGE = 1536
CONTAINER_TYPES = {"DOCUMENT", "CANVAS", "FRAME", "GROUP", "SECTION", "COMPONENT", "COMPONENT_SET", "INSTANCE"}
NODE_TYPES = CONTAINER_TYPES | {"TEXT", "RECTANGLE", "VECTOR", "ELLIPSE", "LINE", "BOOLEAN_OPERATION",
                                "STAR", "REGULAR_POLYGON", "SLICE"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
FIGMA_COLUMNS = ["file", "product", "volume", "complexity", "visual_assessment", "people_count"]
FIGMA_HEADERS = ["Файл", "Продукт и содержимое", "Объём", "Сложность", "Визуальное описание", "Количество людей"]


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_write(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _valid_node(node) -> bool:
    return (isinstance(node, dict) and isinstance(node.get("id"), str) and bool(node["id"])
            and isinstance(node.get("type"), str) and node["type"] in NODE_TYPES)


def _valid_root(node) -> bool:
    if not _valid_node(node):
        return False
    # Containers require a scene tree; drawable exports can be leaves. A schema
    # label alone never turns an arbitrary JSON object into a Figma document.
    if node["type"] in CONTAINER_TYPES:
        return isinstance(node.get("children"), list)
    return "children" not in node or isinstance(node["children"], list)


def documents(data) -> list[dict]:
    """Recognize REST files/node responses, node wrappers, and standalone scene nodes."""
    if not isinstance(data, dict):
        return []
    node = data.get("document", data.get("node", data))
    if _valid_root(node):
        return [node]
    nodes = data.get("nodes")
    if isinstance(nodes, dict):
        roots = {item["document"]["id"]: item["document"] for item in nodes.values() if isinstance(item, dict)
                 and _valid_root(item.get("document"))}
        # REST node responses may contain both an ancestor and its descendant.
        # Keep outer roots so nested layout frames never become extra screens.
        descendants = {child["id"] for root in roots.values()
                       for child, depth, _ in _walk([root]) if depth and isinstance(child.get("id"), str)}
        return [root for identifier, root in roots.items() if identifier not in descendants]
    return []


def _relative(base: str, child: str) -> str:
    """Manifest references stay inside their export directory, including archive paths."""
    child = child.replace("\\", "/")
    parts = PurePosixPath(child).parts
    if not parts or PurePosixPath(child).is_absolute() or any(p in {"..", ""} for p in parts) or ":" in parts[0]:
        raise ValueError("Figma manifest paths must be relative and stay inside the export directory")
    return str(PurePosixPath(base).parent / child)


def capture(src: Source, opts: Options) -> None:
    """Called in scanner workers. No inference and no network; storage is temporary."""
    if not opts.figma_staging:
        return
    if ".fig!/" in src.path.lower():
        # Native exports are parsed/rendered once from the complete local .fig.
        return
    folder = Path(opts.figma_staging)
    key = _digest(src.path.encode("utf-8"))
    metadata = {"source": src.path, "kind": ""}
    if src.ext == ".fig":
        file = folder / (key + ".fig")
        with src.open() as stream, file.open("wb") as target:
            shutil.copyfileobj(stream, target, 1 << 20)
        metadata.update(kind="native", data=file.name)
    elif src.ext == ".json":
        if src.size > JSON_LIMIT:
            if any(part.lower() == "figma" for part in src.path.split("/")):
                metadata.update(kind="unavailable", error="JSON exceeds the 128 MiB Figma analysis limit")
            else:
                return
        else:
            with src.open() as stream:
                try:
                    data = json.load(stream)
                except (ValueError, UnicodeError):
                    return
            roots = documents(data)
            if roots:
                src.figma_json = True
                metadata.update(kind="document", roots=roots,
                                file_key=str(data.get("fileKey", data.get("file_key", ""))),
                                version=str(data.get("version", "")))
            elif isinstance(data, dict) and data.get("figma_export") == 1 and isinstance(data.get("document"), str):
                screens = data.get("screens", {})
                if not isinstance(screens, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                        for k, v in screens.items()):
                    raise ValueError("Figma manifest screens must map node IDs to local image paths")
                metadata.update(kind="manifest", target=_relative(src.path, data["document"]),
                                screens={k: _relative(src.path, v) for k, v in screens.items()},
                                history=_relative(src.path, data["history"]) if data.get("history") else "")
            elif isinstance(data, dict) and isinstance(data.get("versions"), list):
                versions = data["versions"]
                ids = {str(v["user"]["id"]) for v in versions if isinstance(v, dict)
                       and isinstance(v.get("user"), dict) and v["user"].get("id")}
                if not ids:
                    return
                # Names and IDs are discarded immediately. Only an observed count survives.
                metadata.update(kind="history", people_count=len(ids),
                                incomplete=any(not isinstance(v, dict) or not isinstance(v.get("user"), dict)
                                               or not v["user"].get("id") for v in versions))
            else:
                return
    elif src.ext in IMAGE_EXTENSIONS:
        if src.size > IMAGE_LIMIT:
            metadata.update(kind="image", error="Image exceeds the 64 MiB visual-analysis limit")
        else:
            from PIL import Image, ImageOps

            with src.open() as stream, Image.open(stream) as image:
                if image.width * image.height > 40_000_000:
                    metadata.update(kind="image", error="Image exceeds the 40 megapixel visual-analysis limit")
                else:
                    picture = ImageOps.exif_transpose(image)
                    if "A" in picture.getbands() or "transparency" in picture.info:
                        rgba = picture.convert("RGBA")
                        picture = Image.new("RGB", rgba.size, "white")
                        picture.paste(rgba, mask=rgba.getchannel("A"))
                    else:
                        picture = picture.convert("RGB")
                    original_size = list(picture.size)
                    # Preserve every input losslessly, including small PNGs.
                    # The JPEG overview keeps its existing cache fingerprint.
                    full = folder / "full" / (key + ".png")
                    full.parent.mkdir(parents=True, exist_ok=True)
                    picture.save(full)
                    metadata["full_data"] = str(full.relative_to(folder))
                    picture.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE))
                    file = folder / (key + ".jpg")
                    picture.save(file, quality=90)
                    metadata.update(kind="image", data=file.name, checksum=_digest(file.read_bytes()),
                                    original_size=original_size)
    else:
        return
    _json_write(folder / (key + ".entry.json"), metadata)


def _children(node: dict) -> list[dict]:
    children = node.get("children")
    return [child for child in children if isinstance(child, dict)] if isinstance(children, list) else []


def _walk(roots: list[dict]):
    stack = [(node, 0, False) for node in reversed(roots)]
    seen = set()
    while stack:
        node, depth, hidden_parent = stack.pop()
        if not isinstance(node, dict):
            continue
        identifier = node.get("id")
        if identifier in seen and identifier is not None:
            continue
        if identifier is not None:
            seen.add(identifier)
        hidden = hidden_parent or node.get("visible") is False or node.get("opacity") == 0
        yield node, depth, hidden
        stack.extend((child, depth + 1, hidden) for child in reversed(_children(node)))


def screen_nodes(roots: list[dict]) -> list[dict]:
    screens = []
    seen = set()
    stack = list(reversed(roots))
    while stack:
        node = stack.pop()
        if node.get("visible") is False or node.get("opacity") == 0:
            continue
        kind = node.get("type")
        if kind in {"COMPONENT", "COMPONENT_SET"}:
            continue
        if kind in {"FRAME", "INSTANCE"}:
            if node.get("id") not in seen:
                screens.append(node)
                seen.add(node.get("id"))
            # Descendant layout frames are part of this screen, not extra screens.
            continue
        stack.extend(reversed(_children(node)))
    return screens


def scene_metrics(roots: list[dict]) -> tuple[dict, list[dict]]:
    counts: Counter = Counter()
    depth = text_letters = hidden_nodes = image_nodes = 0
    links = set()
    for node, level, hidden in _walk(roots):
        if hidden:
            hidden_nodes += 1
            continue
        kind = node.get("type", "?")
        counts[kind] += 1
        image_nodes += int(image_paints(node))
        depth = max(depth, level)
        if node.get("transitionNodeID"):
            links.add((node.get("id"), node["transitionNodeID"]))
        actions = list(node.get("interactions") or [])
        while actions:
            action = actions.pop()
            if not isinstance(action, dict):
                continue
            target = action.get("destinationId", action.get("destinationID"))
            if target:
                links.add((node.get("id"), target))
            actions.extend(action.get("actions") or [])
            if isinstance(action.get("action"), dict):
                actions.append(action["action"])
        characters = node.get("characters")
        if kind == "TEXT" and isinstance(characters, str):
            text_letters += sum(c.isalpha() for c in characters)
    screens = screen_nodes(roots)
    metrics = {"pages": counts["CANVAS"], "screens": len(screens), "components": counts["COMPONENT"],
               "component_sets": counts["COMPONENT_SET"], "instances": counts["INSTANCE"],
               "visible_nodes": sum(counts.values()), "hidden_nodes": hidden_nodes, "max_depth": depth,
               "prototype_links": len(links), "text_letters": text_letters, "image_nodes": image_nodes,
               "text_nodes": counts["TEXT"],
               "graphic_nodes": sum(counts[kind] for kind in NODE_TYPES - CONTAINER_TYPES - {"TEXT", "SLICE"}),
               "composition": [_composition_features(node) for node in _composition_roots(roots)]}
    return metrics, screens


def _composition_roots(roots: list[dict]):
    stack = list(reversed(roots))
    while stack:
        node = stack.pop()
        if node.get("visible") is False or node.get("opacity") == 0:
            continue
        if node.get("type") in {"DOCUMENT", "CANVAS", "COMPONENT_SET"}:
            stack.extend(reversed(_children(node)))
        else:
            yield node


def _instance_signature(root: dict) -> str:
    content = []
    box = root.get("absoluteBoundingBox") or {}
    for node, depth, hidden in _walk([root]):
        if hidden:
            continue
        properties = {key: node[key] for key in (
            "type", "componentId", "characters", "style", "fills", "strokes", "effects", "layoutMode",
            "fillGeometry", "strokeGeometry", "vectorNetwork", "componentProperties",
        ) if key in node}
        bounds = node.get("absoluteBoundingBox")
        if isinstance(bounds, dict):
            properties["size"] = [bounds.get("width"), bounds.get("height")]
            if depth and all(isinstance(value, (int, float)) for value in (
                    bounds.get("x"), bounds.get("y"), box.get("x"), box.get("y"))):
                properties["offset"] = [round(bounds["x"] - box["x"], 3), round(bounds["y"] - box["y"], 3)]
        content.append((depth, properties))
    return _digest(json.dumps(content, sort_keys=True, ensure_ascii=False).encode())


def _primitive_signature(node: dict) -> str | None:
    if node.get("type") not in {"RECTANGLE", "ELLIPSE", "LINE", "STAR", "REGULAR_POLYGON"}:
        return None
    bounds = node.get("absoluteBoundingBox")
    if not isinstance(bounds, dict) or not all(isinstance(bounds.get(key), (int, float))
                                              for key in ("width", "height")):
        return None
    properties = {key: node[key] for key in (
        "type", "fills", "strokes", "strokeWeight", "strokeAlign", "effects", "cornerRadius",
        "rectangleCornerRadii", "rotation", "arcData", "pointCount", "innerRadius", "opacity",
    ) if key in node}
    properties["size"] = [round(bounds["width"], 3), round(bounds["height"], 3)]
    return _digest(json.dumps(properties, sort_keys=True, ensure_ascii=False).encode())


def _path_commands(node: dict) -> int:
    counts = []
    for key in ("fillGeometry", "strokeGeometry"):
        paths = node.get(key)
        if isinstance(paths, list):
            counts.append(sum(len(re.findall(r"[MmLlHhVvCcSsQqTtAaZz]", path.get("path", "")))
                              for path in paths if isinstance(path, dict) and isinstance(path.get("path"), str)))
    network = node.get("vectorNetwork")
    if isinstance(network, dict) and isinstance(network.get("segments"), list):
        counts.append(len(network["segments"]))
    return max(counts, default=0)


def _composition_features(root: dict) -> dict:
    """Describe one composition, collapsing repeated instances including their children.

    Density bands describe editable arrangement, never effort or artistic skill.
    A long path is evidence only when the export includes its actual geometry.
    """
    features = {"node_id": root.get("id"), "elements": 0, "text_blocks": 0, "distinct_texts": 0,
                "graphic_elements": 0, "image_elements": 0, "image_fills": 0, "vector_elements": 0,
                "vectors_without_paths": 0, "path_commands": 0, "branching_containers": 0,
                "branching_depth": 0, "repeated_instances": 0, "repeated_primitives": 0,
                "unresolved_instances": 0}
    stack = [(root, 0)]
    identifiers = set()
    instances = set()
    primitives = set()
    texts = set()
    while stack:
        node, depth = stack.pop()
        if node.get("visible") is False or node.get("opacity") == 0 or node.get("id") in identifiers:
            continue
        if node.get("id") is not None:
            identifiers.add(node["id"])
        children = [child for child in _children(node)
                    if child.get("visible") is not False and child.get("opacity") != 0]
        kind = node.get("type")
        features["image_fills"] += int(image_paints(node))
        if kind == "INSTANCE":
            signature = _instance_signature(node)
            if signature in instances:
                features["repeated_instances"] += 1
                continue
            instances.add(signature)
            if not children:
                features["unresolved_instances"] += 1
        branching = len(children) > 1
        if branching:
            features["branching_containers"] += 1
            features["branching_depth"] = max(features["branching_depth"], depth + 1)
        stack.extend((child, depth + int(branching)) for child in reversed(children))
        if kind in CONTAINER_TYPES or kind == "SLICE" or children:
            continue
        features["elements"] += 1
        if kind == "TEXT":
            features["text_blocks"] += 1
            characters = node.get("characters")
            if isinstance(characters, str) and characters.strip():
                texts.add(" ".join(characters.split()))
            continue
        features["graphic_elements"] += 1
        if image_paints(node):
            features["image_elements"] += 1
        else:
            signature = _primitive_signature(node)
            if signature is not None:
                if signature in primitives:
                    features["repeated_primitives"] += 1
                primitives.add(signature)
        commands = _path_commands(node)
        features["path_commands"] += commands
        if kind in {"VECTOR", "BOOLEAN_OPERATION"}:
            features["vector_elements"] += 1
            if not commands:
                features["vectors_without_paths"] += 1
    features["distinct_texts"] = len(texts)
    features["rubric"] = "composition-v2"
    return features


def _composition_assessment(features: dict, details=()) -> dict:
    """Versioned points for editable composition; raster assets never imply effort."""
    elements = features["elements"] - features["repeated_primitives"]
    images, vectors = features["image_elements"], features["vector_elements"]
    commands = features["path_commands"]
    missing = (not elements or images == elements
               or vectors == elements and not commands and elements <= 3)
    result = {"node_id": features["node_id"], "score": None, "points": {}}
    if missing:
        return {**result, "reason": "insufficient_editable_content"}
    graphic = max(0, features["graphic_elements"] - images - features["repeated_primitives"])
    graphics = sum(graphic >= threshold for threshold in (4, 12, 40, 120, 360, 1080))
    paths = sum(commands >= threshold for threshold in (10, 40, 160, 640, 2560, 10240))
    texts = sum(features["distinct_texts"] >= threshold for threshold in (3, 6, 12, 24, 48, 96))
    effective = elements - max(0, features["text_blocks"] - features["distinct_texts"])
    nested = int(effective >= 12 and features["branching_containers"] >= 6
                 and features["branching_depth"] >= 3)
    # Only observations of this editable composition can add detail points.
    # A source photograph or a crop of a bitmap is evidence for the visual
    # column, not for the complexity of arranging the editable layers.
    levels = {"low": 0, "medium": 1, "high": 2}
    detail = max((levels[item["level"]] for item in details
                  if item.get("status") == "assessed" and item.get("level") in levels
                  and item.get("node_id") == features["node_id"]
                  and item.get("origin") != "asset" and not features["image_fills"]
                  and any(region.get("kind") == "page" for region in item.get("analyzed_regions", []))), default=0)
    points = {"graphics": graphics, "paths": paths, "arrangement": max(graphics, paths, texts),
              "texts": texts, "nesting": nested, "visible_detail": detail}
    score = min(10, 1 + points["arrangement"] + nested + detail)
    reasons = []
    if graphics:
        reasons.append("много разных графических деталей" if graphics >= 3 else "несколько графических элементов")
    if paths:
        reasons.append("детализированные векторные контуры")
    if texts:
        reasons.append("много отдельных текстовых блоков" if texts >= 3 else "несколько текстовых блоков")
    if nested:
        reasons.append("несколько уровней вложенных блоков")
    if detail:
        reasons.append("детальная графика" if detail == 2 else "различимые мелкие элементы")
    if not reasons:
        reasons.append("простая компоновка, мало разных элементов")
    if features["repeated_instances"] or features["repeated_primitives"]:
        reasons.append("есть повторяющиеся элементы")
    return {**result, "score": score, "points": points, "explanation": "; ".join(reasons[:3])}


def complexity_assessment(metrics: dict, details=()) -> dict:
    assessments = [_composition_assessment(features, details) for features in metrics.get("composition", [])]
    known = [item for item in assessments if item["score"] is not None]
    best = max(known, key=lambda item: item["score"]) if known else None
    text = (f"{best['score']}/10 — {best['explanation']}." if best
            else "Сложность не определена: недостаточно данных о компоновке.")
    return {"rubric": "composition-v2", "score": best["score"] if best else None,
            "basis": "editable_composition", "aggregation": "maximum", "compositions": assessments, "text": text}


def complexity(metrics: dict, details: list[dict] = ()) -> str:
    return complexity_assessment(metrics, details)["text"]


def _quantity(count: int, forms: tuple[str, str, str]) -> str:
    form = forms[2] if 11 <= count % 100 <= 14 else forms[0] if count % 10 == 1 else (
        forms[1] if 2 <= count % 10 <= 4 else forms[2])
    return f"{count} {form}"


def _volume(roots: list[dict], metrics: dict) -> str:
    if not roots:
        return "Содержимое экспорта не прочитано."
    full = any(root.get("type") == "DOCUMENT" for root in roots)
    kind = roots[0].get("type") if len(roots) == 1 else ""
    if kind == "COMPONENT_SET":
        variants = len([child for child in _children(roots[0])
                        if child.get("type") == "COMPONENT" and child.get("visible") is not False])
        content = "Набор вариантов компонента" if not variants else (
            _quantity(variants, ("вариант", "варианта", "вариантов")) + " компонента")
    elif kind in {"COMPONENT", "INSTANCE"}:
        content = "Один компонент" if kind == "COMPONENT" else "Один экземпляр компонента"
    elif kind in NODE_TYPES - CONTAINER_TYPES:
        content = "Текстовый блок" if kind == "TEXT" else "Графический элемент"
    else:
        parts = []
        if metrics["pages"]:
            parts.append(_quantity(metrics["pages"], ("страница", "страницы", "страниц")))
        if metrics["screens"]:
            parts.append(_quantity(metrics["screens"], ("макет", "макета", "макетов")))
        if metrics["text_nodes"]:
            parts.append(_quantity(metrics["text_nodes"], ("текстовый блок", "текстовых блока", "текстовых блоков")))
        if metrics["graphic_nodes"]:
            parts.append(_quantity(metrics["graphic_nodes"], ("графический элемент", "графических элемента",
                                                             "графических элементов")))
        if metrics["components"]:
            parts.append(_quantity(metrics["components"], ("компонент", "компонента", "компонентов")))
        content = ", ".join(parts[:4]) or "Группа элементов"
    return ("Экспорт проекта: " if full else "Фрагмент проекта: ") + content[0].lower() + content[1:] + "."


def _human_text(value: str, limit: int) -> str:
    value = " ".join(value.split()).strip()
    substitutions = ((r"\bтипографика\b", "оформление текста"),
                     (r"\bтипографики\b", "оформления текста"),
                     (r"\bтипографику\b", "оформление текста"),
                     (r"\bИерархия:\s*", "Акценты: "),
                     (r"\bПризнаки:\s*", ""))
    for pattern, replacement in substitutions:
        value = re.sub(pattern, replacement, value, flags=re.IGNORECASE)
    if len(value) > limit:
        shortened = value[:limit + 1]
        sentences = list(re.finditer(r"[.!?](?=\s)", shortened))
        value = shortened[:sentences[-1].end()] if sentences else shortened.rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return value


def _product(descriptions: list[dict]) -> str:
    products = []
    for description in descriptions:
        product = re.sub(r"^(?:(?:Предположение|Предположительно|Вероятно)[:,\s]+)+", "",
                         description["product_type"], flags=re.IGNORECASE).strip(" .")
        if product and product.casefold() not in {"неизвестно", "не определено", "неизвестен"}:
            products.append(_human_text(product, 120))
    products = list({product.casefold(): product for product in products}.values())
    parts = []
    if products:
        product = "; ".join(products)[:240]
        parts.append(product[:1].upper() + product[1:] + ".")
    for description in descriptions[:2]:
        text = _human_text(description["description"], 220)
        if len(products) == 1 and text.casefold().startswith(products[0].casefold() + " "):
            parts = [part for part in parts if part.casefold() != products[0].casefold() + "."]
        if text and not any(text.rstrip(" .").casefold() in part.casefold() for part in parts):
            parts.append(text)
    return " ".join(parts) or "Назначение не определено."


def _detail_evidence(value: str) -> str:
    # Crop indices have no meaning in a six-column table without crop images.
    value = re.sub(r"\bна (?:первом|втором|третьем) (?:фрагменте|изображении)\b",
                   "на просмотренном участке", value, flags=re.IGNORECASE)
    value = re.sub(r"\bна (?:первом|втором|третьем)(?=\s*[—–])",
                   "на другом участке", value, flags=re.IGNORECASE)
    # Keep the observation if the model appends an explanation of its enum.
    value = re.sub(r",\s*(?:но|однако)\b[^.!?]*\b(?:low|medium|high|unknown)\b[^.!?]*(?=[.!?]|$)",
                   "", value, flags=re.IGNORECASE)
    # Known-level evidence keeps the concrete observation. Resolution caveats
    # and comparisons against the next band remain in the original JSON.
    value = re.sub(r",\s*(?:но|однако)\s+(?:без\s+мелких\b|детал\w*\b|"
                   r"нет\s+(?:других\s+)?мелких\s+детал\w*\b)[^.!?]*(?=[.!?]|$)",
                   "", value, flags=re.IGNORECASE)
    value = _human_text(value, 280)
    return value[:1].upper() + value[1:]


def _visual_assessment(descriptions: list[dict], warnings: list[str], coverage: dict,
                       *, failed: bool, model_unavailable: bool, details: list[dict] = ()) -> str:
    assessed = [detail for detail in details if detail.get("level") in {"low", "medium", "high"}]
    # Describe the whole composition. Detail-band evidence describes pixels for
    # the complexity rubric and cannot replace the main content description.
    # Share the cell's space across all analyzed layouts instead of omitting
    # every layout after the second. Full observations remain in JSON.
    limit = min(1000, max(120, 2400 // max(1, len(descriptions))))
    parts = list(dict.fromkeys(
        _human_text(item["visual_assessment"], limit) for item in descriptions))
    parts = [part for part in parts if part]
    originals = [detail for detail in assessed if detail.get("origin") == "asset"]
    if parts and originals:
        best = max(originals, key=lambda detail: {"low": 0, "medium": 1, "high": 2}[detail["level"]])
        evidence = _detail_evidence(best["evidence"])
        if evidence and not any(evidence.casefold() in part.casefold() for part in parts):
            parts.append("Исходная графика: " + evidence)
    if not parts and assessed:
        ranks = {"low": 0, "medium": 1, "high": 2}
        best = max(assessed, key=lambda detail: ranks[detail["level"]])
        evidence = _detail_evidence(best["evidence"])
        if evidence:
            parts.append(("Исходная графика: " if best.get("origin") == "asset" else "") + evidence)
    if descriptions and not parts and not assessed:
        parts.append("Не удалось описать изображение макета.")
    if not descriptions and not assessed:
        if model_unavailable:
            parts.append("Визуальное описание недоступно: локальная модель не готова к работе.")
        elif failed:
            parts.append("Не удалось описать изображение макета.")
        else:
            parts.append("Визуальное описание недоступно: нет изображения макета.")
    elif model_unavailable:
        parts.append("Часть изображений не описана: локальная модель недоступна.")
    elif failed:
        parts.append("Часть изображений не удалось описать.")
    elif coverage.get("analyzed_node_previews") and coverage["analyzed_screens"] < coverage["total_screens"]:
        parts.append("Описано общее изображение; отдельные макеты не рассмотрены.")
    elif coverage["analyzed_screens"] < coverage["total_screens"]:
        parts.append("Описана только часть макетов.")
    warning_text = " ".join(warnings).casefold()
    current_text = " ".join(parts).casefold()
    font_warning = ("fallback font" in warning_text or "font files" in warning_text
                    or "замен" in warning_text and "шрифт" in warning_text)
    if font_warning and not re.search(r"(?:замен|подмен)[^.]*шрифт|шрифт[^.]*(?:замен|подмен)", current_text):
        parts.append("Возможна замена шрифтов; расположение текста может отличаться.")
    if any(phrase in warning_text for phrase in ("partial previews", "image assets could not be read")):
        parts.append("На изображении может не хватать части графики.")
    elif "experimental third-party parser" in warning_text:
        parts.append("Предпросмотр может отличаться от оригинала.")
    sentences = [sentence for part in parts for sentence in re.split(r"(?<=[.!?])\s+", part)]
    return " ".join(dict.fromkeys(sentences))


def _name(value: str) -> str:
    return re.sub(r"[^\w]+", "", value.casefold())


def _associate(source: str, screens: list[dict], images: list[dict], manifest: dict | None) -> list[tuple[dict, dict]]:
    result = []
    for screen in screens:
        identifier = screen["id"]
        explicit = manifest.get("screens", {}).get(identifier) if manifest else None
        if explicit:
            matches = [im for im in images if im["source"] == explicit]
        else:
            # Matching by ID/name is deliberately scoped to the same export directory.
            base = str(PurePosixPath(source).parent)
            aliases = {_name(identifier), _name(screen.get("name", ""))} - {""}
            matches = []
            for im in images:
                path = PurePosixPath(im["source"])
                near = str(path.parent) == base or (str(path.parent.parent) == base and path.parent.name.lower()
                       in {"screens", "screenshots", "frames", "exports", "images"})
                if near and _name(path.stem) in aliases:
                    matches.append(im)
        if len(matches) == 1:
            result.append((screen, matches[0]))
    return result


def _visual_pairs(source: str, roots: list[dict], screens: list[dict], images: list[dict],
                  manifest: dict | None) -> tuple[list[tuple[dict, dict]], list[tuple[dict, dict]]]:
    """Keep whole-export images attached to their root, including non-screen roots.

    Manifest mappings take precedence. Filename matching uses exact stems in
    the same directory or JSON/PNG siblings within one export directory.
    """
    path = PurePosixPath(source)
    export_images = []
    if path.suffix.lower() == ".json":
        for picture in images:
            image = PurePosixPath(picture["source"])
            sibling_png = (path.parent.name.lower() == "json" and image.parent.name.lower() == "png"
                           and image.parent.parent == path.parent.parent and image.suffix.lower() == ".png")
            if image.stem == path.stem and (image.parent == path.parent or sibling_png):
                export_images.append(picture)
    explicit = manifest.get("screens", {}) if manifest else {}
    reserved = {picture["source"] for picture in export_images} - set(explicit.values())
    screen_pairs = _associate(source, screens, [im for im in images if im["source"] not in reserved], manifest)
    previews = [im for im in export_images if im["source"] in reserved]
    if (len(roots) != 1 or roots[0].get("visible") is False or len(previews) != 1
            or roots[0]["id"] in explicit):
        return screen_pairs, []
    root = roots[0]
    if any(screen["id"] == root["id"] for screen in screens):
        # A root FRAME/INSTANCE is itself a screen candidate. Prefer its exact
        # export image to an implicit name/ID alias, without analyzing it twice.
        return [(n, im) for n, im in screen_pairs if n["id"] != root["id"]] + [(root, previews[0])], []
    return screen_pairs, [(root, previews[0])]


def _model_signature(path: Path, device: str) -> str:
    from importlib.metadata import PackageNotFoundError, version

    path = path.expanduser().resolve()
    files = sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns)
                   for p in path.glob("*") if p.is_file()) if path.is_dir() else []
    packages = {}
    for package in ("torch", "torchvision", "transformers", "Pillow"):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = None
    return _digest(json.dumps([str(path.resolve()), device, files, packages]).encode())


def _screen_context(node: dict, *, exported_preview: bool = False) -> dict:
    text_nodes = [n for n, _, hidden in _walk([node])
                  if not hidden and n.get("type") == "TEXT" and isinstance(n.get("characters"), str)]
    styles = []
    seen = set()
    for text_node in text_nodes:
        style = text_node.get("style")
        size = style.get("fontSize") if isinstance(style, dict) else None
        overrides = text_node.get("characterStyleOverrides")
        if (not isinstance(size, (int, float)) or isinstance(size, bool) or not math.isfinite(size)
                or size < 16 or overrides and (not isinstance(overrides, list) or any(overrides))):
            continue
        raw_fills = text_node.get("fills")
        fills = [paint for paint in raw_fills if isinstance(paint, dict)
                 and paint.get("visible") is not False and paint.get("opacity", 1) != 0] \
            if isinstance(raw_fills, list) else []
        if len(fills) != 1 or fills[0].get("type") != "SOLID":
            continue
        color = fills[0].get("color")
        channels = [color.get(c) for c in ("r", "g", "b")] if isinstance(color, dict) else []
        if (len(channels) != 3 or any(not isinstance(c, (int, float)) or isinstance(c, bool)
                                      or not math.isfinite(c) or not 0 <= c <= 1 for c in channels)):
            continue
        if (color.get("a", 1) != 1 or fills[0].get("opacity", 1) != 1
                or text_node.get("opacity", 1) != 1):
            continue
        text = " ".join(text_node["characters"].split())[:100]
        if not text or text in seen:
            continue
        seen.add(text)
        styles.append({"text": text, "font_size": size,
                       "fill": "#" + "".join(f"{round(c * 255):02x}" for c in channels)})
    # Include the opening labels as well as large headings further down a page.
    samples = list({item["text"]: item for item in styles[:4] + sorted(
        styles, key=lambda item: -item["font_size"])[:8]}.values())
    return {"node_id": node["id"], "node_type": node.get("type"),
            "image_scope": "exported_node" if exported_preview else "screen",
            "name": str(node.get("name", ""))[:160],
            "visible_text": "\n".join(n["characters"] for n in text_nodes)[:4000],
            **({"declared_text_styles": samples} if samples else {})}


def _inspect_details(image: Path, node: dict, backend, cache: Path, model_key: str,
                     inference_error: str, *, origin: str = "preview") -> dict | None:
    from PIL import Image, ImageOps

    with Image.open(image) as picture:
        plan = plan_regions(node, ImageOps.exif_transpose(picture).size)
    if origin == "asset":
        plan["origin"] = "asset"
    if not plan["image_nodes"] and not plan["page_regions"]:
        return None
    result = {"node_id": node["id"], "plan": plan}
    if not plan["regions"]:
        return {**result, "status": "too_small" if plan["small_image_regions"] else "out_of_view"}
    signature = ["figma-details", model_key, figma_model.DETAIL_PROMPT_VERSION, plan, _digest(image.read_bytes())]
    key = _digest(json.dumps(signature, sort_keys=True).encode())
    cached = cache / (key + ".json")

    def checked(data):
        response = parse_detail_response(json.dumps(data, ensure_ascii=False))
        regions = data.get("analyzed_regions")
        if (not isinstance(regions, list) or any(region not in plan["regions"] for region in regions)
                or any(region in regions[:index] for index, region in enumerate(regions))
                or response["level"] != "unknown" and not regions):
            raise ValueError("Invalid detail-region evidence")
        return {**response, "analyzed_regions": regions}

    try:
        try:
            response = checked(json.loads(cached.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            response = None
        if response is None:
            if inference_error:
                raise RuntimeError(inference_error)
            with offline():
                response = checked(backend.inspect_details(image, plan))
            try:
                cache.mkdir(parents=True, exist_ok=True)
                _json_write(cached, response)
            except OSError:
                result["cache_warning"] = "Локальный кэш деталей недоступен для записи"
        return {**result, **response, "status": "assessed" if response["level"] != "unknown" else "unknown"}
    except Exception as error:
        return {**result, "status": "failed", "error": str(error).strip()[:300] or type(error).__name__,
                "model_unavailable": isinstance(error, (ImportError, RuntimeError))}


def _original_assets(source: str, refs: list[str], images: list[dict], folder: Path,
                     native_assets: list[dict]) -> list[tuple[str, Path, tuple[int, int]]]:
    """Resolve exact local imageRef matches, including resources inside archives."""
    from PIL import Image, ImageOps

    paths = {item["image_ref"]: Path(item["path"]) for item in native_assets}
    base = PurePosixPath(source).parent
    directories = {base / "images"}
    if base.name.casefold() == "json":
        directories.add(base.parent / "images")
    for ref in refs:
        matches = [item for item in images if not item.get("error")
                   and PurePosixPath(item["source"]).parent in directories
                   and PurePosixPath(item["source"]).stem == ref]
        if len(matches) == 1:
            item = matches[0]
            paths.setdefault(ref, folder / item.get("full_data", item["data"]))
    originals = []
    for ref in refs:
        path = paths.get(ref)
        if path is None:
            continue
        try:
            if path.stat().st_size > IMAGE_LIMIT:
                continue
            with Image.open(path) as picture:
                if picture.width * picture.height > 40_000_000:
                    continue
                picture = ImageOps.exif_transpose(picture)
                width, height = picture.size
                if width * height <= 40_000_000 and min(width, height) >= 48:
                    originals.append((ref, path, (width, height)))
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
    return sorted(originals, key=lambda item: item[2][0] * item[2][1], reverse=True)


def analyze_staged(folder: Path, *, model_path: Path | None = None, device: str = "auto",
                   max_screens: int = 12, cache: Path | None = None, model=None) -> list[dict]:
    """Build one passport per identified export. Model absence is an explicit partial result."""
    if max_screens < 1:
        raise ValueError("max_screens must be positive")
    entries = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.entry.json"))]
    by_source = {item["source"]: item for item in entries}
    images = [item for item in entries if item["kind"] == "image"]
    manifests = {item["target"]: item for item in entries if item["kind"] == "manifest"}
    candidates = [item for item in entries if item["kind"] in {"document", "native", "unavailable"}]
    cache = cache or cache_root() / "figma"
    model_path = (model_path or default_model_path()).expanduser().resolve()
    model_key = _model_signature(model_path, device)
    backend = model or LocalVisionModel(model_path, device)
    reports = []
    seen = set()
    inference_error = ""
    for item in sorted(candidates, key=lambda x: x["source"]):
        source = item["source"]
        roots = item.get("roots", [])
        warnings = []
        native_images = []
        native_assets = []
        if item["kind"] == "native":
            try:
                from .figma_native import render_local

                rendered = render_local(folder / item["data"], folder / (_digest(source.encode()) + "_render"),
                                        max_screens=max_screens)
                roots = documents(rendered["document"])
                warnings.extend(rendered.get("warnings", []))
                native_images = rendered.get("images", [])
                native_assets = rendered.get("assets", [])
            except Exception as error:
                warnings.append(f"Локальное чтение .fig недоступно: {error}")
        if item.get("error"):
            warnings.append(item["error"])
        signature = (item.get("file_key") or str(PurePosixPath(source).parent), item.get("version", ""),
                     _digest(json.dumps(roots, sort_keys=True, ensure_ascii=False).encode()))
        if roots and signature in seen:
            continue
        seen.add(signature)
        metrics, screens = scene_metrics(roots)
        node_pairs = []
        if native_images:
            index = {n["id"]: n for n in screens}
            screen_pairs = [(index[im["node_id"]], {"source": im["path"], "native_path": im["path"]})
                            for im in native_images if im.get("node_id") in index]
        else:
            screen_pairs, node_pairs = _visual_pairs(source, roots, screens, images, manifests.get(source))
        pairs = ([(node, picture, True) for node, picture in node_pairs]
                 + [(node, picture, False) for node, picture in screen_pairs])
        unavailable = [picture for _, picture, _ in pairs if picture.get("error")]
        warnings.extend(picture["error"] for picture in unavailable)
        pairs = [(node, picture, preview) for node, picture, preview in pairs if not picture.get("error")]
        # Spread the sample across the export, rather than looking only at its first screens.
        if len(pairs) > max_screens:
            pairs = [pairs[i * (len(pairs) - 1) // (max_screens - 1)] for i in range(max_screens)] \
                if max_screens > 1 else [pairs[0]]
        descriptions = []
        node_descriptions = []
        detail_descriptions = []
        inspected_assets = set()
        visual_failed = bool(unavailable)
        model_unavailable = False
        for node, picture, exported_preview in pairs:
            full_image = (Path(picture["native_path"]) if picture.get("native_path")
                          else folder / picture.get("full_data", picture["data"]))
            context = _screen_context(node, exported_preview=exported_preview)
            original_size = picture.get("original_size")
            if picture.get("native_path"):
                from PIL import Image

                with Image.open(full_image) as native_picture:
                    original_size = list(native_picture.size)
            if isinstance(original_size, list) and len(original_size) == 2 and all(
                    isinstance(value, int) and value > 0 for value in original_size):
                context["original_image_size"] = original_size
                if max(original_size) > PREVIEW_EDGE:
                    context["visual_regions"] = plan_regions(node, tuple(original_size))["regions"]
                if max(original_size) > PREVIEW_EDGE and max(original_size) / min(original_size) >= 3:
                    limitation = (f"Длинное изображение уменьшено целиком до {PREVIEW_EDGE} пикселей по длинной "
                                  "стороне; мелкий текст и детали могут быть неразличимы.")
                    context["image_limitations"] = limitation
                    warnings.append(limitation)
            cache_signature = [VISION_CACHE_VERSION, model_key, context, _digest(full_image.read_bytes())]
            prompt_version = getattr(figma_model, "VISION_PROMPT_VERSION", None)
            if prompt_version:
                cache_signature.append(prompt_version)
            key = _digest(json.dumps(cache_signature, ensure_ascii=False, sort_keys=True).encode())
            cached = cache / (key + ".json")
            try:
                try:
                    response = parse_response(cached.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    response = None
                if response is None:
                    if inference_error:
                        raise RuntimeError(inference_error)
                    with offline():
                        response = backend.describe(full_image, context)
                    response = parse_response(json.dumps(response, ensure_ascii=False))
                    try:
                        cache.mkdir(parents=True, exist_ok=True)
                        _json_write(cached, response)
                    except OSError:
                        warnings.append("Локальный кэш недоступен для записи; результат анализа сохранён в отчёте")
                if exported_preview:
                    node_descriptions.append({"node_id": node["id"], "node_type": node.get("type"), **response})
                else:
                    descriptions.append({"node_id": node["id"], **response})
            except Exception as error:
                visual_failed = True
                model_unavailable = model_unavailable or isinstance(error, (ImportError, RuntimeError))
                message = str(error).strip()[:300] or type(error).__name__
                label = "Изображение узла" if exported_preview else "Экран"
                warnings.append(f"{label} {node['id']}: {message}")
                if isinstance(error, (ImportError, RuntimeError)):
                    inference_error = message
            try:
                detail = _inspect_details(full_image, node, backend, cache, model_key, inference_error)
            except Exception as error:
                detail = {"node_id": node["id"], "status": "failed", "error": str(error)[:300]}
            if detail:
                detail_descriptions.append(detail)
                if detail.get("error"):
                    warnings.append(f"Детали изображения {node['id']}: {detail['error']}")
                    if detail.get("model_unavailable"):
                        inference_error = detail["error"]
                if detail.get("cache_warning"):
                    warnings.append(detail["cache_warning"])
                refs = detail.get("plan", {}).get("image_refs", [])
                originals = _original_assets(source, refs, images, folder, native_assets)
                # One original resource per preview, at most three per export.
                # Rendering evidence and original-asset evidence stay distinct.
                available = [asset for asset in originals if asset[0] not in inspected_assets]
                if available and len(inspected_assets) < 3 and not inference_error:
                    ref, asset_path, size = available[0]
                    inspected_assets.add(ref)
                    asset_node = {"id": node["id"], "type": "RECTANGLE",
                                  "absoluteBoundingBox": {"x": 0, "y": 0, "width": size[0], "height": size[1]},
                                  "fills": [{"type": "IMAGE", "imageRef": ref}]}
                    asset_detail = _inspect_details(asset_path, asset_node, backend, cache, model_key,
                                                    inference_error, origin="asset")
                    if asset_detail:
                        detail_descriptions.append({**asset_detail, "origin": "asset", "image_ref": ref})
                        if asset_detail.get("error"):
                            warnings.append(f"Исходная графика {node['id']}: {asset_detail['error']}")
                            if asset_detail.get("model_unavailable"):
                                inference_error = asset_detail["error"]
        history = by_source.get(manifests.get(source, {}).get("history", ""), {})
        people_count = history.get("people_count")
        if people_count is not None:
            warnings.append("Количество людей: наблюдаемые авторы сохранённых версий; история может быть неполной")
        if not roots:
            warnings.append("Структура макета не прочитана")
        elif not any(root.get("type") == "DOCUMENT" for root in roots):
            warnings.append("Частичный экспорт узлов: полный объём файла неизвестен")
        coverage = {"total_screens": len(screens), "analyzed_screens": len(descriptions)}
        if node_pairs:
            coverage.update(total_node_previews=len(node_pairs), analyzed_node_previews=len(node_descriptions))
            coverage_text = (f"Визуально проанализировано превью экспортированных узлов: "
                             f"{len(node_descriptions)} из {len(node_pairs)}; "
                             + (f"экранов: {len(descriptions)} из {len(screens)}." if screens
                                else "экранов в экспорте: 0."))
        elif screens:
            coverage_text = f"Визуально проанализировано {len(descriptions)} из {len(screens)} экранов"
        else:
            coverage_text = "Визуальный анализ не выполнен: нет сопоставленных изображений."
        if len(descriptions) < len(screens) or len(node_descriptions) < len(node_pairs):
            warnings.append(coverage_text)
        all_descriptions = node_descriptions + descriptions
        visual = _visual_assessment(all_descriptions, warnings, coverage,
                                    failed=visual_failed, model_unavailable=model_unavailable,
                                    details=detail_descriptions)
        rating = complexity_assessment(metrics, detail_descriptions)
        reports.append({"file": source, "product": _product(all_descriptions),
                        "volume": _volume(roots, metrics),
                        "complexity": rating["text"],
                        "complexity_rating": {key: value for key, value in rating.items() if key != "text"},
                        "visual_assessment": visual,
                        "people_count": people_count, "metrics": metrics, "screens": descriptions,
                        "coverage": coverage,
                        **({"visual_details": detail_descriptions} if detail_descriptions else {}),
                        **({"exported_nodes": node_descriptions} if node_pairs else {}),
                        "warnings": list(dict.fromkeys(warnings)), "analysis_version": ANALYSIS_VERSION,
                        "status": "complete" if roots and screens and len(descriptions) == len(screens)
                                  and not warnings else "partial"})
    return reports
