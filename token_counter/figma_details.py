"""Bounded, local inspection of pixels in exported Figma previews.

Regions are areas of the rendered design, including masks and overlays, not
reconstructed imageRef assets. No remote asset is needed or requested.
"""

from __future__ import annotations

import math

MAX_REGIONS = 3
DETAIL_EDGE = 1536
PLAN_VERSION = "figma-regions-v3"


def image_paints(node: dict) -> bool:
    return any(isinstance(paint, dict) and paint.get("type") == "IMAGE"
               and paint.get("visible") is not False and paint.get("opacity", 1) != 0
               for key in ("fills", "strokes", "background")
               for paint in (node[key] if isinstance(node.get(key), list) else []))


def image_refs(node: dict) -> set[str]:
    return {paint["imageRef"] for key in ("fills", "strokes", "background")
            for paint in (node[key] if isinstance(node.get(key), list) else [])
            if isinstance(paint, dict) and paint.get("type") == "IMAGE"
            and paint.get("visible") is not False and paint.get("opacity", 1) != 0
            and isinstance(paint.get("imageRef"), str) and paint["imageRef"]}


def _box(value) -> tuple[float, float, float, float] | None:
    if not isinstance(value, dict):
        return None
    numbers = [value.get(key) for key in ("x", "y", "width", "height")]
    if not all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) for n in numbers):
        return None
    x, y, width, height = numbers
    return (x, y, x + width, y + height) if width > 0 and height > 0 else None


def _intersect(a, b):
    box = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return box if box[2] > box[0] and box[3] > box[1] else None


def _area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def _spread(items: list, count: int) -> list:
    if count <= 0:
        return []
    if len(items) <= count:
        return items
    return [items[i * (len(items) - 1) // (count - 1)] for i in range(count)] if count > 1 else items[:1]


def _tiles(region: dict) -> list[dict]:
    """Split large areas into native-pixel tiles instead of shrinking detail."""
    x0, y0, x1, y1 = region["box"]
    width, height = x1 - x0, y1 - y0
    columns, rows = math.ceil(width / DETAIL_EDGE), math.ceil(height / DETAIL_EDGE)
    tiles = []
    for row in range(rows):
        y = y0 + round(row * max(0, height - DETAIL_EDGE) / max(1, rows - 1))
        for column in range(columns):
            x = x0 + round(column * max(0, width - DETAIL_EDGE) / max(1, columns - 1))
            tiles.append({**region, "box": [x, y, min(x1, x + DETAIL_EDGE), min(y1, y + DETAIL_EDGE)]})
    return tiles


def plan_regions(node: dict, size: tuple[int, int]) -> dict:
    """Select up to three areas, retaining exact selection limits for JSON.

    Coordinate mapping is used only when export bounds match the preview's
    aspect ratio (within pixel rounding). Clipped and hidden descendants are
    excluded. A small preview is never upscaled to manufacture detail.
    """
    width, height = size
    aspect = width / height
    choices = []
    for key in ("absoluteRenderBounds", "absoluteBoundingBox"):
        box = _box(node.get(key))
        if box:
            error = abs(((box[2] - box[0]) / (box[3] - box[1])) / aspect - 1)
            if error <= 0.02 + 2 / min(size):
                choices.append((error, box))
    bounds = min(choices, key=lambda item: item[0])[1] if choices else None
    images = []
    refs = set()
    image_nodes = small = unmapped = 0
    stack = [(node, bounds)]
    seen = set()
    while stack:
        current, clip = stack.pop()
        if (not isinstance(current, dict) or current.get("visible") is False
                or current.get("opacity") == 0 or current.get("id") in seen):
            continue
        if current.get("id") is not None:
            seen.add(current["id"])
        box = _box(current.get("absoluteBoundingBox"))
        if image_paints(current):
            image_nodes += 1
            intersection = _intersect(box, clip) if box and clip else None
            if not bounds or not box or intersection:
                refs.update(image_refs(current))
            if not box or not bounds:
                unmapped += 1
            elif intersection:
                sx = width / (bounds[2] - bounds[0])
                sy = height / (bounds[3] - bounds[1])
                pixels = [max(0, math.floor((intersection[0] - bounds[0]) * sx)),
                          max(0, math.floor((intersection[1] - bounds[1]) * sy)),
                          min(width, math.ceil((intersection[2] - bounds[0]) * sx)),
                          min(height, math.ceil((intersection[3] - bounds[1]) * sy))]
                if min(pixels[2] - pixels[0], pixels[3] - pixels[1]) < 48 or _area(pixels) < 4096:
                    small += 1
                else:
                    images.append({"kind": "image", "node_id": current.get("id"), "box": pixels})
        child_clip = clip
        if current.get("clipsContent") and box and clip:
            child_clip = _intersect(box, clip)
            if not child_clip:
                continue
        children = current.get("children")
        if isinstance(children, list):
            stack.extend((child, child_clip) for child in reversed(children))

    # Overlapping paints often describe one visible picture through several
    # masks. Keep a single region; anonymised imageRef hashes cannot dedupe it.
    unique = []
    for region in sorted(images, key=lambda r: _area(r["box"]), reverse=True):
        if not any((overlap := _intersect(region["box"], other["box"]))
                   and _area(overlap) / min(_area(region["box"]), _area(other["box"])) >= 0.9
                   for other in unique):
            unique.append(region)
    pages = []
    if max(size) > 1536:
        vertical = height >= width
        length, short = (height, width) if vertical else (width, height)
        edge = min(DETAIL_EDGE, max(768, round(short * 1.25)))
        count = math.ceil(length / edge)
        for index in range(count):
            start = round(index * (length - min(edge, length)) / max(1, count - 1))
            box = [0, start, width, min(height, start + edge)] if vertical else [
                start, 0, min(width, start + edge), height]
            pages.extend(_tiles({"kind": "page", "box": box}))
    image_tiles = [tile for region in unique for tile in _tiles(region)]
    selected_images = _spread(image_tiles, 1 if pages else MAX_REGIONS)
    selected_pages = _spread(pages, MAX_REGIONS - len(selected_images))
    regions = selected_images + selected_pages
    # Missing geometry can still be inspected as a whole rendered preview.
    if image_nodes and unmapped and not regions:
        regions = _spread(_tiles({"kind": "preview", "box": [0, 0, width, height]}), MAX_REGIONS)
    return {"version": PLAN_VERSION, "source_size": list(size), "regions": regions,
            "image_refs": sorted(refs),
            "image_nodes": image_nodes, "image_regions": len(unique), "image_tiles": len(image_tiles),
            "small_image_regions": small,
            "unmapped_image_regions": unmapped, "page_regions": len(pages),
            "selected_image_regions": len(selected_images), "selected_page_regions": len(selected_pages)}


def region_images(source, plan: dict):
    """Yield at most three pixel crops; resize down and pad, never upscale."""
    from PIL import Image

    for region in plan["regions"]:
        picture = source.crop(region["box"])
        # A blank/masked export cannot support a visual-detail claim.
        # Inspect the source pixels: downsampling can average a fine grid or
        # texture to solid gray and incorrectly discard its real detail.
        extrema = picture.getextrema()
        if max(high - low for low, high in extrema) < 8:
            continue
        picture.thumbnail((DETAIL_EDGE, DETAIL_EDGE))
        if min(picture.size) < 32:
            canvas = Image.new("RGB", (max(32, picture.width), max(32, picture.height)), "white")
            canvas.paste(picture, ((canvas.width - picture.width) // 2, (canvas.height - picture.height) // 2))
            picture = canvas
        yield region, picture
