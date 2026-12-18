"""Offline regressions for Figma sampling, detail failures and PNG limits.

Run: .venv/bin/python -m unittest discover -s tests
    -p test_figma_detail_regressions.py -v
"""

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from token_counter import figma, figma_details, figma_model, figma_native
from token_counter.core import Options, Source


def frame(identifier, size=(512, 512), image_paint=False):
    return {
        "id": identifier, "type": "FRAME", "name": identifier, "children": [],
        "absoluteBoundingBox": {"x": 0, "y": 0, "width": size[0], "height": size[1]},
        "fills": ([{"type": "IMAGE", "imageRef": "local-checkerboard"}] if image_paint else
                  [{"type": "SOLID", "color": {"r": 1, "g": 0, "b": 0, "a": 1}}]),
    }


def checkerboard():
    pixels = bytes(255 * ((x // 4 + y // 4) % 2)
                   for y in range(512) for x in range(512))
    return Image.frombytes("L", (512, 512), pixels).convert("RGB")


def png(picture):
    stream = io.BytesIO()
    picture.save(stream, format="PNG")
    return stream.getvalue()


def overview(identifier):
    return {"description": f"Макет {identifier}", "product_type": "Сервис",
            "visual_assessment": f"Общий вид {identifier}: видны крупные блоки."}


class OfflineRegressionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(figma_model.offline())
        self.enterContext(mock.patch.object(
            figma_model.LocalVisionModel, "load",
            side_effect=AssertionError("Real model loading is forbidden in regression tests")))
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="figma-regressions-"))
        self.root = Path(temporary)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.cache = self.root / "cache"

    def collect(self, name, data, *, declared_size=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        source = Source(name, Path(name).name,
                        len(raw) if declared_size is None else declared_size, data=raw)
        figma.capture(source, Options(figma=True, figma_staging=str(self.staging)))

    def analyze(self, backend, **kwargs):
        return figma.analyze_staged(
            self.staging, model=backend, model_path=self.root / "missing-model",
            cache=self.cache, **kwargs)

    def collect_export(self, identifier, picture):
        self.collect(f"project/JSON/{identifier}.json",
                     {"node": frame(identifier, image_paint=True)})
        self.collect(f"project/PNG/{identifier}.png", picture)


class FigmaDetailRegressionTest(OfflineRegressionTest):
    def test_failed_images_do_not_consume_sample_budget_before_good_middle_screen(self):
        identifiers = ("first-error", "good", "last-error")
        self.collect("project/design.json", {"document": {
            "id": "document", "type": "DOCUMENT", "children": [{
                "id": "page", "type": "CANVAS",
                "children": [frame(identifier) for identifier in identifiers]}]}})
        self.collect("project/manifest.json", {
            "figma_export": 1, "document": "design.json",
            "screens": {identifier: f"screens/{identifier}.png" for identifier in identifiers}})
        for identifier in (identifiers[0], identifiers[2]):
            # Exercise capture's real error metadata without allocating 64 MiB.
            self.collect(f"project/screens/{identifier}.png", b"",
                         declared_size=figma.IMAGE_LIMIT + 1)
        self.collect("project/screens/good.png", png(checkerboard()))
        backend = mock.Mock(spec=["describe", "inspect_details"])
        backend.describe.return_value = overview("good")
        backend.inspect_details.side_effect = AssertionError("No detail regions in this fixture")

        [report] = self.analyze(backend, max_screens=2)

        backend.describe.assert_called_once()
        self.assertEqual(backend.describe.call_args.args[1]["node_id"], "good")
        backend.inspect_details.assert_not_called()
        self.assertEqual(report["coverage"], {"total_screens": 3, "analyzed_screens": 1})
        self.assertEqual(report["screens"], [{"node_id": "good", **overview("good")}])
        self.assertEqual(report["status"], "partial")
        self.assertTrue(any("64 MiB" in warning for warning in report["warnings"]))

    def test_four_pixel_checkerboard_is_not_discarded_as_uniform(self):
        source = checkerboard()
        self.assertEqual(source.size, (512, 512))
        self.assertEqual(source.getextrema(), ((0, 255),) * 3)
        # A small probe loses all contrast; source extrema must decide eligibility.
        probe = source.copy()
        probe.thumbnail((32, 32))
        self.assertTrue(all(high - low < 8 for low, high in probe.getextrema()))
        region = {"kind": "image", "node_id": "checkerboard", "box": [0, 0, 512, 512]}

        crops = list(figma_details.region_images(source, {"regions": [region]}))

        self.assertEqual(len(crops), 1)
        selected, crop = crops[0]
        self.assertEqual(selected, region)
        self.assertEqual(crop.size, source.size)
        self.assertEqual(crop.tobytes(), source.tobytes())

    def test_unavailable_details_stop_inference_across_exports_and_keep_overview_cache(self):
        identifiers = ("alpha", "beta", "gamma")
        picture = png(checkerboard())
        for identifier in identifiers:
            self.collect_export(identifier, picture)
        warm_backend = mock.Mock(spec=["describe", "inspect_details"])
        warm_backend.describe.side_effect = lambda image, context: overview(context["node_id"])
        # A transient parse failure leaves only the successful overview responses cached.
        warm_backend.inspect_details.side_effect = ValueError("Detail fixture has no cached response")
        initial = self.analyze(warm_backend)
        self.assertEqual(warm_backend.describe.call_count, len(identifiers))
        self.assertEqual(warm_backend.inspect_details.call_count, len(identifiers))
        cached_overviews = {path.name: path.read_bytes() for path in self.cache.glob("*.json")}
        self.assertEqual(len(cached_overviews), len(identifiers))
        self.assertTrue(all("description" in json.loads(raw) for raw in cached_overviews.values()))

        # This final export lacks an overview cache, so it must also avoid inference
        # after the first detail request discovers that the shared model is unavailable.
        self.collect_export("zeta-uncached", picture)
        backend = mock.Mock(spec=["describe", "inspect_details"])
        backend.describe.side_effect = AssertionError("Unavailable model must not be called for overview")
        backend.inspect_details.side_effect = RuntimeError("unavailable")

        reports = self.analyze(backend)

        backend.inspect_details.assert_called_once()
        backend.describe.assert_not_called()
        self.assertEqual(len(reports), len(identifiers) + 1)
        by_file = {report["file"]: report for report in reports}
        for previous in initial:
            with self.subTest(export=previous["file"]):
                report = by_file[previous["file"]]
                self.assertEqual(report["screens"], previous["screens"])
                self.assertEqual(report["coverage"], {"total_screens": 1, "analyzed_screens": 1})
                self.assertEqual(report["product"], previous["product"])
                self.assertIn(previous["screens"][0]["visual_assessment"], report["visual_assessment"])
        for report in reports:
            with self.subTest(details=report["file"]):
                [detail] = report["visual_details"]
                self.assertEqual(detail["status"], "failed")
                self.assertEqual(detail["error"], "unavailable")
                self.assertTrue(detail["plan"]["regions"])
                self.assertTrue(any("unavailable" in warning for warning in report["warnings"]))
        uncached = by_file["project/JSON/zeta-uncached.json"]
        self.assertEqual(uncached["screens"], [])
        self.assertEqual(uncached["coverage"], {"total_screens": 1, "analyzed_screens": 0})
        self.assertEqual({path.name: path.read_bytes() for path in self.cache.glob("*.json")},
                         cached_overviews)


NODE = shutil.which("node")
NATIVE_INSTALLED = (figma_native.TOOL_DIR / "node_modules" / "@grida" / "refig" / "package.json").is_file()


@unittest.skipUnless(NODE and NATIVE_INSTALLED,
                     "Install Node.js and pinned Figma npm dependencies for native rendering")
class NativePngRoundingRegressionTest(OfflineRegressionTest):
    def test_4000_by_4001_png_stays_within_pixel_and_edge_limits_after_rounding(self):
        input_path = self.root / "rounding.json"
        input_path.write_text(json.dumps({"document": {
            "id": "document", "type": "DOCUMENT", "children": [{
                "id": "page", "type": "CANVAS",
                "children": [frame("rounding", size=(4000, 4001))]}]}}), encoding="utf-8")

        result = figma_native.render_local(input_path, self.root / "rendered", max_screens=1)

        self.assertEqual([item["node_id"] for item in result["images"]], ["rounding"])
        with Image.open(result["images"][0]["path"]) as picture:
            self.assertEqual(picture.format, "PNG")
            self.assertGreater(min(picture.size), 0)
            self.assertLessEqual(max(picture.size), 4096)
            self.assertLessEqual(picture.width * picture.height, 8_388_608)
            self.assertEqual(picture.getpixel((0, 0))[:3], (255, 0, 0))


if __name__ == "__main__":
    unittest.main()
