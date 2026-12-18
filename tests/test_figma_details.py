"""Offline regressions for bounded inspection of exported Figma pixels.

Run only this module: .venv/bin/python -m unittest discover -s tests
    -p test_figma_details.py -v
"""

import copy
import csv
import io
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

from token_counter import figma, figma_details, figma_model
from token_counter.core import Options, Row, Source
from token_counter.figma_details import image_paints, plan_regions, region_images
from token_counter.figma_model import LocalVisionModel, parse_detail_response
from token_counter.report import write_report
from token_counter.scanner import scan


def box(x, y, width, height):
    return {"x": x, "y": y, "width": width, "height": height}


def node(identifier, kind="RECTANGLE", bounds=None, **properties):
    result = {"id": identifier, "type": kind, **properties}
    if bounds is not None:
        result["absoluteBoundingBox"] = bounds
    return result


def bitmap(identifier, bounds, **properties):
    return node(identifier, bounds=bounds,
                fills=[{"type": "IMAGE", "imageRef": "same-anonymous-ref"}], **properties)


def patterned(size):
    """Small deterministic RGB fixture with visible bands and fine pixel detail."""
    picture = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(picture)
    colors = ((20, 40, 190), (230, 160, 30), (40, 180, 90))
    for y in range(0, size[1], 24):
        draw.rectangle((0, y, size[0] - 1, y + 11), fill=colors[(y // 24) % 3])
    draw.line((7, 0, 7, size[1] - 1), fill="black", width=1)
    return picture


def png(picture):
    stream = io.BytesIO()
    picture.save(stream, format="PNG")
    return stream.getvalue()


class OfflineTest(unittest.TestCase):
    def setUp(self):
        # Also guards capture, report generation and calls outside inference.
        self.enterContext(figma_model.offline())
        self.temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temporary)


class RegionPlanTest(OfflineTest):
    def test_absolute_render_bounds_map_nonzero_origin_and_export_scale(self):
        root = node("root", "FRAME", box(100, 200, 400, 200),
                    absoluteRenderBounds=box(80, 180, 440, 240), children=[
                        bitmap("image", box(110, 210, 100, 80))])
        plan = plan_regions(root, (880, 480))
        self.assertEqual(plan["source_size"], [880, 480])
        self.assertEqual(plan["regions"], [
            {"kind": "image", "node_id": "image", "box": [60, 60, 260, 220]}])
        self.assertEqual(plan_regions(copy.deepcopy(root), (880, 480)), plan)
        self.assertEqual(json.loads(json.dumps(plan)), plan)

    def test_bounding_box_fallback_and_fractional_coordinates_cover_edge_pixels(self):
        root = node("root", "FRAME", box(-100, -50, 200, 100),
                    absoluteRenderBounds=box(-100, -50, 200, 300), children=[
                        bitmap("image", box(-89.5, -39.5, 80.25, 60.25))])
        [region] = plan_regions(root, (400, 200))["regions"]
        self.assertEqual(region["box"], [21, 21, 182, 142])

    def test_nested_clipping_hidden_and_opacity_zero_subtrees(self):
        root = node("root", "FRAME", box(100, 200, 400, 400), children=[
            node("clip", "FRAME", box(150, 250, 150, 150), clipsContent=True, children=[
                bitmap("partial", box(100, 200, 200, 200)),
                bitmap("outside", box(310, 260, 100, 100))]),
            node("overflow", "FRAME", box(150, 250, 80, 80), clipsContent=False,
                 children=[bitmap("unclipped", box(350, 450, 100, 100))]),
            node("hidden", "GROUP", visible=False, children=[
                bitmap("hidden-child", box(100, 200, 100, 100))]),
            node("transparent", "GROUP", opacity=0, children=[
                bitmap("transparent-child", box(100, 200, 100, 100))]),
            bitmap("hidden-leaf", box(100, 200, 100, 100), visible=False),
            bitmap("transparent-leaf", box(100, 200, 100, 100), opacity=0),
        ])
        plan = plan_regions(root, (400, 400))
        by_id = {region["node_id"]: region["box"] for region in plan["regions"]}
        self.assertEqual(by_id, {"partial": [50, 50, 200, 200],
                                 "unclipped": [250, 250, 350, 350]})
        self.assertEqual(plan["image_nodes"], 3)
        self.assertEqual(plan["unmapped_image_regions"], 0)

    def test_image_paints_on_containers_are_in_plan_and_scene_metrics(self):
        for kind in ("FRAME", "GROUP", "COMPONENT", "COMPONENT_SET", "INSTANCE"):
            for field in ("fills", "strokes", "background"):
                with self.subTest(kind=kind, field=field):
                    root = node("root", kind, box(0, 0, 160, 160), children=[],
                                **{field: [{"type": "IMAGE"}]})
                    self.assertTrue(image_paints(root))
                    plan = plan_regions(root, (160, 160))
                    self.assertEqual(plan["image_nodes"], 1)
                    self.assertEqual(plan["regions"][0]["node_id"], "root")
                    metrics, _ = figma.scene_metrics([root])
                    self.assertEqual(metrics["image_nodes"], 1)

    def test_hidden_and_malformed_paints_do_not_count_as_visible_images(self):
        for value in (None, {}, "IMAGE", [], [None, "IMAGE", {}],
                      [{"type": "SOLID"}], [{"type": "IMAGE", "visible": False}],
                      [{"type": "IMAGE", "opacity": 0}]):
            with self.subTest(value=value):
                self.assertFalse(image_paints({"fills": value, "strokes": None}))
        self.assertTrue(image_paints({"fills": [{"type": "IMAGE", "opacity": 0.1}]}))

    def test_small_and_outside_images_do_not_fall_back_to_whole_preview(self):
        root = node("root", "FRAME", box(0, 0, 300, 300), children=[
            bitmap("tiny", box(0, 0, 20, 20)),
            bitmap("outside", box(500, 500, 100, 100))])
        plan = plan_regions(root, (300, 300))
        self.assertEqual(plan["regions"], [])
        self.assertEqual(plan["small_image_regions"], 1)
        self.assertEqual(plan["unmapped_image_regions"], 0)

    def test_unreliable_geometry_uses_visible_preview_without_invented_coordinates(self):
        for bounds in (None, {}, box(0, 0, 0, 100), box(0, 0, -1, 100),
                       box(True, 0, 100, 100), box(float("nan"), 0, 100, 100),
                       box(0, 0, float("inf"), 100), box(0, 0, 100, 300)):
            with self.subTest(bounds=bounds):
                root = bitmap("image", bounds)
                plan = plan_regions(root, (160, 160))
                self.assertEqual(plan["unmapped_image_regions"], 1)
                self.assertEqual(plan["regions"], [{"kind": "preview", "box": [0, 0, 160, 160]}])

    def test_containment_merges_regions_but_anonymous_refs_do_not_merge_separate_pictures(self):
        root = node("root", "FRAME", box(0, 0, 600, 400), children=[
            bitmap("large", box(0, 0, 300, 300)),
            bitmap("inside", box(50, 50, 100, 100)),
            bitmap("separate", box(400, 0, 100, 100))])
        plan = plan_regions(root, (600, 400))
        self.assertEqual(plan["image_nodes"], 3)
        self.assertEqual(plan["image_regions"], 2)
        self.assertEqual({r["node_id"] for r in plan["regions"]}, {"large", "separate"})

    def test_overlap_below_ninety_percent_retains_distinct_regions(self):
        root = node("root", "FRAME", box(0, 0, 400, 400), children=[
            bitmap("first", box(0, 0, 300, 300)),
            bitmap("second", box(36, 0, 300, 300))])
        self.assertEqual(plan_regions(root, (400, 400))["image_regions"], 2)

    def test_long_pages_select_at_most_three_regions_spread_across_both_orientations(self):
        for size in ((240, 3000), (3000, 240)):
            with self.subTest(size=size):
                root = node("root", "FRAME", box(0, 0, *size), children=[])
                plan = plan_regions(root, size)
                regions = plan["regions"]
                self.assertEqual(len(regions), 3)
                self.assertGreater(plan["page_regions"], len(regions))
                axis = 1 if size[1] > size[0] else 0
                self.assertEqual(regions[0]["box"][axis], 0)
                self.assertEqual(regions[-1]["box"][axis + 2], max(size))
                self.assertGreater(regions[1]["box"][axis], regions[0]["box"][axis])
                self.assertLess(regions[1]["box"][axis], regions[-1]["box"][axis])
                for region in regions:
                    x0, y0, x1, y1 = region["box"]
                    self.assertTrue(0 <= x0 < x1 <= size[0])
                    self.assertTrue(0 <= y0 < y1 <= size[1])

    def test_long_page_reserves_budget_for_image_and_page_fragments(self):
        root = node("root", "FRAME", box(0, 0, 240, 3000), children=[
            bitmap(str(index), box(10, index * 400 + 20, 120, 120)) for index in range(6)])
        plan = plan_regions(root, (240, 3000))
        self.assertEqual(len(plan["regions"]), 3)
        self.assertEqual(plan["selected_image_regions"], 1)
        self.assertEqual(plan["selected_page_regions"], 2)
        self.assertEqual([r["kind"] for r in plan["regions"]], ["image", "page", "page"])


class CropAndModelTest(OfflineTest):
    def test_long_page_crops_are_exact_original_pixels(self):
        source = patterned((240, 3000))
        plan = plan_regions(node("root", "FRAME", children=[]), source.size)
        crops = list(region_images(source, plan))
        self.assertEqual(len(crops), 3)
        for region, crop in crops:
            expected = source.crop(region["box"])
            self.assertEqual(crop.size, expected.size)
            self.assertEqual(crop.tobytes(), expected.tobytes())

    def test_crops_shrink_large_regions_and_preserve_small_pixels_without_upscaling(self):
        for size in ((1800, 1200), (80, 60), (8, 80)):
            with self.subTest(size=size):
                source = patterned(size)
                plan = {"regions": [{"kind": "preview", "box": [0, 0, *size]}]}
                [(_, crop)] = list(region_images(source, plan))
                self.assertLessEqual(max(crop.size), figma_details.DETAIL_EDGE)
                if min(size) >= 32 and max(size) <= figma_details.DETAIL_EDGE:
                    self.assertEqual(crop.size, size)
                    self.assertEqual(crop.tobytes(), source.tobytes())
                elif min(size) < 32:
                    self.assertEqual(crop.size, (32, 80))
                    self.assertEqual(crop.crop((12, 0, 20, 80)).tobytes(), source.tobytes())
                else:
                    self.assertEqual(crop.size, (1536, 1024))

    def test_uniform_or_fully_transparent_crops_are_unknown_without_loading_model(self):
        for color in ("white", (25, 80, 180), (0, 0, 0)):
            with self.subTest(color=color):
                self._assert_unknown_without_load(Image.new("RGB", (160, 160), color))
        transparent = patterned((160, 160)).convert("RGBA")
        transparent.putalpha(0)
        self._assert_unknown_without_load(transparent)

    def _assert_unknown_without_load(self, picture):
        image = self.root / "uniform.png"
        image.write_bytes(png(picture))
        plan = {"regions": [{"kind": "preview", "box": [0, 0, *picture.size]}]}
        backend = LocalVisionModel(self.root / "missing-model")
        with mock.patch.object(backend, "load", side_effect=AssertionError("weights must stay unloaded")) as load, \
                mock.patch.object(backend, "_generate", side_effect=AssertionError("no inference")) as generate:
            result = backend.inspect_details(image, plan)
        self.assertEqual(result["level"], "unknown")
        self.assertTrue(result["evidence"])
        self.assertEqual(result["analyzed_regions"], [])
        load.assert_not_called()
        generate.assert_not_called()

    def test_only_visible_crops_reach_one_generation_and_become_region_evidence(self):
        source = Image.new("RGB", (320, 160), "white")
        source.paste(patterned((160, 160)), (160, 0))
        path = self.root / "mixed.png"
        path.write_bytes(png(source))
        hidden = {"kind": "image", "node_id": "masked", "box": [0, 0, 160, 160]}
        visible = {"kind": "image", "node_id": "visible", "box": [160, 0, 320, 160]}
        backend = LocalVisionModel(self.root / "missing-model")
        answer = json.dumps({"level": "high", "evidence": " Видны тонкие контуры. ",
                             "people_count": 99, "names": ["Invented Author"]})
        with mock.patch.object(backend, "load") as load, \
                mock.patch.object(backend, "_generate", return_value=answer) as generate:
            result = backend.inspect_details(path, {"regions": [hidden, visible]})
        load.assert_called_once_with()
        generate.assert_called_once()
        pictures, instruction, token_limit = generate.call_args.args
        self.assertEqual(len(pictures), 1)
        self.assertEqual(pictures[0].tobytes(), source.crop(visible["box"]).tobytes())
        self.assertIsInstance(instruction, str)
        self.assertLessEqual(token_limit, 300)
        self.assertEqual(result, {"level": "high", "evidence": "Видны тонкие контуры.",
                                  "analyzed_regions": [visible]})


class DetailParserTest(OfflineTest):
    def test_valid_levels_fences_and_only_approved_fields_survive(self):
        for level in ("low", "medium", "high", "unknown"):
            with self.subTest(level=level):
                data = {"level": level, "evidence": "  Различимы контуры.  ", "people": 42,
                        "people_count": 99, "names": ["Invented Author"], "authors": ["Fake"]}
                self.assertEqual(parse_detail_response("```json\n" + json.dumps(data) + "\n```"),
                                 {"level": level, "evidence": "Различимы контуры."})
        self.assertEqual(len(parse_detail_response(json.dumps({
            "level": "high", "evidence": "я" * 1000}))["evidence"]), 800)
        self.assertEqual(parse_detail_response('{"level":"unknown","evidence":"  "}'),
                         {"level": "unknown", "evidence": ""})

    def test_malformed_levels_and_evidence_are_rejected(self):
        for level in (None, True, 0, 3.5, [], {}, "HIGH", " high ", "very_high", "", "низкая"):
            with self.subTest(level=level), self.assertRaises(ValueError):
                parse_detail_response(json.dumps({"level": level, "evidence": "Visible."}))
        for evidence in (None, True, 1, [], {}, "", " \n\t "):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                parse_detail_response(json.dumps({"level": "high", "evidence": evidence}))
        for data in ({"evidence": "Visible."}, {"level": "low"}, {"level": "unknown"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                parse_detail_response(json.dumps(data))

    def test_missing_json_and_invalid_json_fail_explicitly(self):
        for text in ("", "not JSON", "[]", "null", "{broken}", '{"level":"high",}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_detail_response(text)


class FakeBackend:
    """Records real staged images; never imports a model or its weights."""

    def __init__(self):
        self.overview_calls = []
        self.detail_calls = []

    def describe(self, image, context):
        with Image.open(image) as picture:
            self.overview_calls.append((Path(image), picture.size, copy.deepcopy(context)))
        return {"description": "Макет сервиса", "product_type": "Сервис",
                "visual_assessment": "Жёлтая кнопка с чёрной надписью расположена внизу белой панели."}

    def inspect_details(self, image, plan):
        with Image.open(image) as picture:
            crops = list(region_images(picture.convert("RGB"), plan))
            self.detail_calls.append({"path": Path(image), "size": picture.size,
                                      "plan": copy.deepcopy(plan),
                                      "crops": [(copy.deepcopy(r), p.copy()) for r, p in crops]})
        return {"level": "high" if crops else "unknown", "evidence": "Видны тонкие цветные контуры.",
                "analyzed_regions": [r for r, _ in crops],
                "people_count": 99, "people": ["Fake Person"], "names": ["Fake Name"]}


class DetailIntegrationTest(OfflineTest):
    def setUp(self):
        super().setUp()
        # A regression that accidentally falls back to the real backend fails early.
        self.enterContext(mock.patch.object(LocalVisionModel, "load",
                                            side_effect=AssertionError("no weights in regression tests")))
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.cache = self.root / "cache"
        self.backend = FakeBackend()
        self.scene = node("root", "FRAME", box(0, 0, 240, 3000), name="Long page", children=[
            bitmap("hero", box(20, 100, 160, 160))])
        self.original = patterned((240, 3000))
        self.collect("project/JSON/design.json", {"node": self.scene})
        self.collect("project/PNG/design.png", png(self.original))

    def collect(self, name, data):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        source = Source(name, Path(name).name, len(raw), data=raw)
        figma.capture(source, Options(figma=True, figma_staging=str(self.staging)))

    def analyze(self):
        [report] = figma.analyze_staged(self.staging, model=self.backend,
                                      model_path=self.root / "missing-model", cache=self.cache)
        return report

    def image_entry(self):
        return next(data for path in self.staging.glob("*.entry.json")
                    if (data := json.loads(path.read_text()))["kind"] == "image")

    def test_capture_preserves_full_pixels_and_details_are_nested_in_report(self):
        metadata = self.image_entry()
        full = self.staging / metadata["full_data"]
        overview = self.staging / metadata["data"]
        with Image.open(full) as source:
            self.assertEqual(source.size, self.original.size)
            self.assertEqual(source.tobytes(), self.original.tobytes())
        with Image.open(overview) as source:
            self.assertEqual(max(source.size), 1536)
        report = self.analyze()
        [detail] = report["visual_details"]
        [call] = self.backend.detail_calls
        self.assertEqual(call["path"], full)
        self.assertEqual(call["size"], self.original.size)
        self.assertEqual(self.backend.overview_calls[0][0], full)
        self.assertEqual(self.backend.overview_calls[0][1], self.original.size)
        self.assertEqual(self.backend.overview_calls[0][2]["visual_regions"], call["plan"]["regions"])
        self.assertEqual(detail["plan"], call["plan"])
        self.assertEqual(detail["plan"]["source_size"], [240, 3000])
        self.assertEqual(detail["status"], "assessed")
        self.assertEqual(detail["level"], "high")
        self.assertEqual(detail["evidence"], "Видны тонкие цветные контуры.")
        self.assertEqual(detail["analyzed_regions"], [r for r, _ in call["crops"]])
        self.assertTrue(0 < len(detail["analyzed_regions"]) <= 3)
        for region, crop in call["crops"]:
            self.assertEqual(crop.tobytes(), self.original.crop(region["box"]).tobytes())
        self.assertEqual(report["coverage"], {"total_screens": 1, "analyzed_screens": 1})
        self.assertIsNone(report["people_count"])
        for field in ("level", "evidence", "analyzed_regions", "plan"):
            self.assertNotIn(field, report)
        for field in ("people", "people_count", "names"):
            self.assertNotIn(field, detail)
        self.assertNotIn("тонкие цветные контуры", report["visual_assessment"])
        self.assertEqual(report["visual_assessment"], report["screens"][0]["visual_assessment"])
        self.assertIn("Жёлтая кнопка", report["visual_assessment"])

    def test_repeat_analysis_reuses_both_caches_without_additional_overview_calls(self):
        original = self.analyze()
        self.assertEqual(self.analyze(), original)
        self.assertEqual(len(self.backend.overview_calls), 1)
        self.assertEqual(len(self.backend.detail_calls), 1)

    def test_full_pixel_change_invalidates_visual_and_detail_caches(self):
        original = self.analyze()
        metadata = self.image_entry()
        overview_bytes = (self.staging / metadata["data"]).read_bytes()
        full = self.staging / metadata["full_data"]
        with Image.open(full) as source:
            changed = source.copy()
        changed.putpixel((30, 120), (255, 0, 255))
        changed.save(full)
        updated = self.analyze()
        self.assertEqual(updated["visual_details"][0]["plan"], original["visual_details"][0]["plan"])
        self.assertEqual((self.staging / metadata["data"]).read_bytes(), overview_bytes)
        self.assertEqual(len(self.backend.overview_calls), 2)
        self.assertEqual(len(self.backend.detail_calls), 2)
        self.analyze()
        self.assertEqual(len(self.backend.detail_calls), 2)

    def test_image_geometry_change_invalidates_visual_and_detail_plans(self):
        original = self.analyze()
        self.scene["children"][0]["absoluteBoundingBox"]["y"] = 500
        self.collect("project/JSON/design.json", {"node": self.scene})
        updated = self.analyze()
        self.assertNotEqual(updated["visual_details"][0]["plan"]["regions"],
                            original["visual_details"][0]["plan"]["regions"])
        self.assertEqual(len(self.backend.overview_calls), 2)
        self.assertEqual(len(self.backend.detail_calls), 2)

    def test_plan_version_invalidates_only_detail_cache(self):
        original = self.analyze()
        with mock.patch.object(figma_details, "PLAN_VERSION", "regression-new-plan"):
            updated = self.analyze()
            self.assertEqual(self.analyze(), updated)
        self.assertNotEqual(updated["visual_details"][0]["plan"]["version"],
                            original["visual_details"][0]["plan"]["version"])
        self.assertEqual(len(self.backend.overview_calls), 1)
        self.assertEqual(len(self.backend.detail_calls), 2)

    def test_detail_prompt_version_invalidates_only_detail_cache(self):
        original = self.analyze()
        with mock.patch.object(figma_model, "DETAIL_PROMPT_VERSION", "regression-new-prompt"):
            self.assertEqual(self.analyze(), original)
            self.analyze()
        self.assertEqual(len(self.backend.overview_calls), 1)
        self.assertEqual(len(self.backend.detail_calls), 2)

    def test_malformed_or_foreign_cached_evidence_is_recomputed_without_overview(self):
        expected = self.analyze()
        [cached] = [path for path in self.cache.glob("*.json")
                    if "level" in json.loads(path.read_text())]
        good = json.loads(cached.read_text())
        invalid = ["not JSON", json.dumps({**good, "level": "HIGH"}),
                   json.dumps({**good, "analyzed_regions": []}),
                   json.dumps({**good, "analyzed_regions": "all"}),
                   json.dumps({**good, "analyzed_regions": [{"kind": "page", "box": [0, 0, 2, 2]}]})]
        for count, value in enumerate(invalid, 2):
            with self.subTest(value=value):
                cached.write_text(value, encoding="utf-8")
                self.assertEqual(self.analyze(), expected)
                self.assertEqual(len(self.backend.detail_calls), count)
                self.assertEqual(len(self.backend.overview_calls), 1)

    def test_detail_failure_preserves_overview_and_retries_only_detail(self):
        with mock.patch.object(self.backend, "inspect_details", side_effect=ValueError("bad detail JSON")):
            report = self.analyze()
        [detail] = report["visual_details"]
        self.assertEqual(detail["status"], "failed")
        self.assertIn("bad detail JSON", detail["error"])
        self.assertIn("plan", detail)
        self.assertEqual(report["coverage"]["analyzed_screens"], 1)
        self.assertEqual(self.analyze()["visual_details"][0]["status"], "assessed")
        self.assertEqual(len(self.backend.overview_calls), 1)
        self.assertEqual(len(self.backend.detail_calls), 1)

    def test_generated_details_do_not_change_tokens_or_standard_six_columns(self):
        from openpyxl import load_workbook

        reports = [self.analyze()]
        rows = [Row("notes.txt", "text", "txt", "text", 20, text_tokens=15, clean_text_tokens=9),
                Row("picture.png", "image", "png", "image", 30, images=1,
                    image_tokens=765, is_attachment=True)]
        baseline = self.root / "baseline.json"
        write_report(copy.deepcopy(rows), baseline, False)
        for suffix in ("json", "csv", "xlsx", "md"):
            write_report(copy.deepcopy(rows), self.root / ("report." + suffix), False, figma=reports)
        payload = json.loads((self.root / "report.json").read_text())
        self.assertEqual(payload.pop("figma"), reports)
        self.assertEqual(payload, json.loads(baseline.read_text()))
        self.assertEqual(payload["total"]["dirty_with_attachments"], 780)
        self.assertEqual(payload["total"]["clean_with_attachments"], 774)
        columns = ["file", "product", "volume", "complexity", "visual_assessment", "people_count"]
        self.assertEqual(figma.FIGMA_COLUMNS, columns)
        with (self.root / "report.figma.csv").open(encoding="utf-8-sig", newline="") as stream:
            data = list(csv.reader(stream))
        self.assertEqual(data[0], columns)
        self.assertTrue(all(len(row) == 6 for row in data))
        book = load_workbook(self.root / "report.xlsx", read_only=True)
        try:
            table = list(book["figma"].values)
            self.assertEqual(table[0], ("Файл", "Продукт и содержимое", "Объём", "Сложность",
                                        "Визуальное описание", "Количество людей"))
            self.assertTrue(all(len(row) == 6 for row in table))
        finally:
            book.close()
        markdown = (self.root / "report.md").read_text().split("## Figma\n", 1)[1]
        self.assertTrue(all(line.count("|") == 7 for line in markdown.splitlines() if line.startswith("|")))

    def test_capturing_detail_pixels_does_not_change_scanned_image_tokens(self):
        raw = png(self.original)
        def source():
            return Source("project/PNG/design.png", "design.png", len(raw), data=raw)
        [ordinary] = scan(source(), Options())
        [enabled] = scan(source(), Options(figma=True, figma_staging=str(self.staging)))
        self.assertFalse(ordinary.error)
        self.assertGreater(ordinary.image_tokens, 0)
        self.assertEqual(asdict(ordinary), asdict(enabled))
        before = asdict(enabled)
        self.analyze()
        self.assertEqual(asdict(enabled), before)


if __name__ == "__main__":
    unittest.main()
