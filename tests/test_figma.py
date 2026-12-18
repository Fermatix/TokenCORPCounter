import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from token_counter import figma
from token_counter.cli import _parse_args, main
from token_counter.core import Options, Row, Source
from token_counter.figma_model import offline, parse_response
from token_counter.report import write_report
from token_counter.scanner import scan


def node(identifier, kind, **properties):
    return {"id": identifier, "type": kind, **properties}


def export():
    return {"document": node("0:0", "DOCUMENT", children=[node("0:1", "CANVAS", children=[
        node("1:1", "FRAME", name="Dashboard", children=[
            node("2:1", "FRAME", name="Nested layout", children=[
                node("3:1", "TEXT", characters="Revenue dashboard")]),
            node("2:2", "RECTANGLE", transitionNodeID="1:2", interactions=[
                {"actions": [{"type": "NODE", "destinationId": "1:2"}]}])]),
        node("1:2", "FRAME", name="Settings", children=[]),
        node("1:3", "COMPONENT", name="Button", children=[node("2:3", "FRAME", children=[])]),
        node("1:4", "FRAME", visible=False, children=[node("2:4", "TEXT", characters="Hidden")]),
    ])])}


class FakeModel:
    def __init__(self):
        self.calls = []
        self.contexts = []

    def describe(self, image, context):
        self.calls.append(context["node_id"])
        self.contexts.append(context)
        if context.get("image_scope") == "exported_node":
            return {"description": "Изображение макета", "product_type": "Предположительно набор элементов",
                    "visual_assessment": "Заметная иерархия; оценка видимого изображения макета"}
        return {"description": "Экран показателей", "product_type": "Предположительно аналитический сервис",
                "visual_assessment": "Заметная иерархия заголовков; оценка только видимого экрана"}


class FigmaTest(unittest.TestCase):
    def test_structure_counts_screens_not_nested_layouts_or_components(self):
        metrics, screens = figma.scene_metrics(figma.documents(export()))
        self.assertEqual([s["id"] for s in screens], ["1:1", "1:2"])
        self.assertEqual(metrics["pages"], 1)
        self.assertEqual(metrics["components"], 1)
        self.assertEqual(metrics["hidden_nodes"], 2)
        self.assertEqual(metrics["prototype_links"], 1)  # legacy and modern fields describe the same edge

    def test_schema_recognition_rejects_regular_json_and_accepts_rest_nodes(self):
        self.assertFalse(figma.documents({"type": "FRAME", "text": "not a scene"}))
        data = {"nodes": {"1:2": {"document": node("1:2", "FRAME", children=[])}}}
        self.assertEqual(figma.documents(data)[0]["id"], "1:2")

    def test_overlapping_rest_nodes_do_not_inflate_screens(self):
        nested = node("2:1", "FRAME", children=[])
        outer = node("1:1", "FRAME", children=[nested])
        response = {"nodes": {"2:1": {"document": nested}, "1:1": {"document": outer}}}
        metrics, screens = figma.scene_metrics(figma.documents(response))
        self.assertEqual([screen["id"] for screen in screens], ["1:1"])
        self.assertEqual(metrics["visible_nodes"], 2)
        self.assertEqual(figma.documents(node("1:3", "INSTANCE", children=[]))[0]["id"], "1:3")

    def test_node_wrappers_and_standalone_drawables_require_a_valid_scene_root(self):
        for kind in ("COMPONENT_SET", "COMPONENT", "GROUP", "FRAME", "VECTOR", "STAR", "REGULAR_POLYGON"):
            root = node("1:1", kind, **({"children": []} if kind in figma.CONTAINER_TYPES else {}))
            with self.subTest(kind=kind):
                self.assertEqual(figma.documents({"schema": "Figma REST API node, anonymised", "node": root}), [root])
                self.assertEqual(figma.documents(root), [root])
                self.assertEqual(figma.documents({"document": root}), [root])
                self.assertEqual(figma.documents({"nodes": {"1:1": {"document": root}}}), [root])
        for invalid in ({"type": "FRAME", "children": []}, node("", "FRAME", children=[]),
                        node("1:1", "FRAME"), node("1:1", "FRAME", children={}),
                        node("1:1", "unknown", children=[]), node("1:1", [], children=[])):
            with self.subTest(invalid=invalid):
                self.assertFalse(figma.documents({"schema": "Figma REST API node", "node": invalid}))

    def test_null_optional_text_and_child_fields_do_not_break_metrics(self):
        root = node("1:1", "FRAME", children=[node("2:1", "TEXT", characters=None, children=None),
                                             node("2:2", "TEXT", characters="Revenue 123")])
        metrics, screens = figma.scene_metrics([root])
        self.assertEqual(metrics["visible_nodes"], 3)
        self.assertEqual(metrics["text_letters"], 7)
        self.assertEqual([screen["id"] for screen in screens], ["1:1"])

    def test_complex_single_frame_is_distinguished_from_a_trivial_shape(self):
        sections = [node(f"section:{section}", "FRAME", children=[
            node(f"text:{section}:{item}", "TEXT", characters=f"Section {section}, value {item}")
            for item in range(10)]) for section in range(10)]
        detailed, _ = figma.scene_metrics([node("1:1", "FRAME", children=sections)])
        simple, _ = figma.scene_metrics([node("1:1", "FRAME", children=[node("2:1", "RECTANGLE")])])
        self.assertEqual(detailed["screens"], simple["screens"])
        self.assertGreaterEqual(figma.complexity_assessment(detailed)["score"], 6)
        self.assertIn("текстовых блоков", figma.complexity(detailed))
        self.assertTrue(figma.complexity(simple).startswith("1/10 — "))
        simple["prototype_links"] = 999
        self.assertTrue(figma.complexity(simple).startswith("1/10 — "))
        self.assertNotIn("Экранов", figma.complexity(detailed))
        self.assertNotIn("эвристика", figma.complexity(detailed))

    def test_repeated_instances_keep_first_contents_and_meaningful_overrides(self):
        instances = [node(f"instance:{index}", "INSTANCE", componentId="button", children=[
            node(f"label:{index}", "TEXT", characters="Save"), node(f"shape:{index}", "RECTANGLE")])
            for index in range(100)]
        metrics, _ = figma.scene_metrics([node("root", "FRAME", children=instances)])
        [features] = metrics["composition"]
        self.assertEqual(metrics["instances"], 100)
        self.assertEqual(features["repeated_instances"], 99)
        self.assertEqual(features["elements"], 2)
        self.assertTrue(figma.complexity(metrics).startswith("1/10 — "))
        instances[-1]["children"][0]["characters"] = "Cancel"
        changed, _ = figma.scene_metrics([node("root", "FRAME", children=instances)])
        self.assertEqual(changed["composition"][0]["distinct_texts"], 2)
        large, _ = figma.scene_metrics([node("root", "FRAME", children=[
            node("illustration", "INSTANCE", componentId="art", children=[
                node(f"part:{index}", "VECTOR") for index in range(100)])])])
        self.assertGreaterEqual(figma.complexity_assessment(large)["score"], 4)
        self.assertEqual(large["composition"][0]["vector_elements"], 100)

    def test_identical_decorative_primitives_are_recognized_without_instances(self):
        stripes = [node(f"stripe:{index}", "RECTANGLE", absoluteBoundingBox={
            "x": index * 10, "y": 0, "width": 5, "height": 200}, fills=[{"type": "SOLID"}])
            for index in range(100)]
        metrics, _ = figma.scene_metrics([node("root", "FRAME", children=stripes)])
        self.assertEqual(metrics["composition"][0]["repeated_primitives"], 99)
        self.assertEqual(metrics["composition"][0]["elements"], 100)
        self.assertTrue(figma.complexity(metrics).startswith("1/10 — "))
        self.assertIn("повторяющиеся", figma.complexity(metrics))

    def test_bitmap_and_missing_vector_paths_do_not_imply_easy_artwork(self):
        bitmap = node("image", "RECTANGLE", fills=[{"type": "IMAGE", "imageRef": "000000"}])
        for scene in (bitmap, node("art", "VECTOR"), node("root", "FRAME", children=[bitmap]),
                      node("missing", "INSTANCE", componentId="external", children=[])):
            with self.subTest(scene=scene["id"]):
                metrics, _ = figma.scene_metrics([scene])
                self.assertIn("не определена", figma.complexity(metrics))
                self.assertNotIn("небольшая", figma.complexity(metrics))
        metrics, _ = figma.scene_metrics([node("root", "FRAME", children=[
            bitmap, node("caption", "TEXT", characters="Title")])])
        self.assertNotIn("нужно подходящее изображение макета", figma.complexity(metrics))
        self.assertIsNotNone(figma.complexity_assessment(metrics)["score"])

    def test_observed_vector_geometry_can_reveal_detail_without_screens(self):
        path = "M0 0 " + " ".join(f"L{index} {index % 2}" for index in range(200)) + " Z"
        metrics, _ = figma.scene_metrics([node("art", "VECTOR", fillGeometry=[{"path": path}],
                                             strokeGeometry=[{"path": path}])])
        self.assertEqual(metrics["screens"], 0)
        self.assertEqual(metrics["composition"][0]["path_commands"], 202)
        self.assertGreaterEqual(figma.complexity_assessment(metrics)["score"], 3)
        self.assertIn("векторные контуры", figma.complexity(metrics))
        self.assertNotIn("контуры не переданы", figma.complexity(metrics))

    def test_many_simple_screens_do_not_inflate_individual_composition(self):
        roots = figma.documents({"document": node("doc", "DOCUMENT", children=[
            node("page", "CANVAS", children=[node(f"frame:{index}", "FRAME", children=[
                node(f"shape:{index}", "RECTANGLE")]) for index in range(100)])])})
        metrics, _ = figma.scene_metrics(roots)
        self.assertEqual(metrics["screens"], 100)
        self.assertTrue(figma.complexity(metrics).startswith("1/10 — "))
        self.assertNotIn("наиболее насыщенной части", figma.complexity(metrics))

    def test_manifest_paths_cannot_escape_export(self):
        for path in ("../secret.png", "/secret.png", "C:\\secret.png", "https://example.com/image.png"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                figma._relative("project/manifest.json", path)

    def collect(self, root, name, data):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        source = Source(name, Path(name).name, len(raw), data=raw)
        figma.capture(source, Options(figma=True, figma_staging=str(root)))
        return source

    def png(self, color="white"):
        from PIL import Image

        image = io.BytesIO()
        Image.new("RGB", (100, 100), color).save(image, format="PNG")
        return image.getvalue()

    def test_capture_composites_alpha_on_white_and_keeps_opaque_fills(self):
        from PIL import Image

        picture = Image.new("RGBA", (96, 32), (0, 0, 0, 0))
        picture.paste((255, 0, 0, 128), (32, 0, 64, 32))
        picture.paste((40, 60, 80, 255), (64, 0, 96, 32))
        image = io.BytesIO()
        picture.save(image, format="PNG")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.collect(root, "project/PNG/design-004.png", image.getvalue())
            [entry] = root.glob("*.entry.json")
            metadata = json.loads(entry.read_text())
            with Image.open(root / metadata["data"]) as captured:
                for x, expected in ((16, (255, 255, 255)), (48, (255, 127, 127)), (80, (40, 60, 80))):
                    with self.subTest(x=x):
                        actual = captured.getpixel((x, 16))
                        self.assertTrue(all(abs(a - b) <= 3 for a, b in zip(actual, expected)), (actual, expected))

    def test_long_thumbnail_limitations_are_in_context_and_existing_visual_column(self):
        from PIL import Image

        for size in ((40, 2000), (100, 200)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.collect(root, "project/JSON/design.json", {"node": node("1:1", "FRAME", children=[])})
                picture = io.BytesIO()
                Image.new("RGB", size, "white").save(picture, format="PNG")
                self.collect(root, "project/PNG/design.png", picture.getvalue())
                backend = FakeModel()
                [report] = figma.analyze_staged(root, cache=root / "cache", model=backend)
                self.assertEqual(backend.contexts[0]["original_image_size"], list(size))
                if size[1] > 1536:
                    self.assertIn("мелкий текст и детали", backend.contexts[0]["image_limitations"])
                    self.assertNotIn("уменьшено целиком", report["visual_assessment"])
                    [captured_path] = root.glob("*.jpg")
                    with Image.open(captured_path) as captured:
                        self.assertEqual(captured.height, 1536)
                        self.assertLess(captured.width, size[0])
                else:
                    self.assertNotIn("image_limitations", backend.contexts[0])
                    self.assertNotIn("уменьшено целиком", report["visual_assessment"])
                self.assertEqual(report["coverage"], {"total_screens": 1, "analyzed_screens": 1})

    def test_torchvision_version_changes_invalidate_model_fingerprint(self):
        versions = {"torch": "1", "torchvision": "2", "transformers": "3", "Pillow": "4"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch("importlib.metadata.version", side_effect=versions.get):
            before = figma._model_signature(Path(tmp), "cpu")
            versions["torchvision"] = "5"
            self.assertNotEqual(figma._model_signature(Path(tmp), "cpu"), before)

    def test_sibling_export_pairing_requires_exact_stem_and_same_export_directory(self):
        source = "bundle.zip!/Figma Samples/Project A/JSON/design-004.json"
        root = node("1:1", "COMPONENT_SET", children=[])
        wrong = [{"source": path} for path in (
            "bundle.zip!/Figma Samples/Project B/PNG/design-004.png",
            "other.zip!/Figma Samples/Project A/PNG/design-004.png",
            "bundle.zip!/Figma Samples/Project A/PNG/design_004.png",
            "bundle.zip!/Figma Samples/Project A/PNG/Design-004.png",
            "bundle.zip!/Figma Samples/Project A/PNG/nested/design-004.png",
            "bundle.zip!/Figma Samples/PNG/design-004.png",
        )]
        self.assertEqual(figma._visual_pairs(source, [root], [], wrong, None), ([], []))
        expected = {"source": "bundle.zip!/Figma Samples/Project A/PNG/design-004.png"}
        self.assertEqual(figma._visual_pairs(source, [root], [], wrong + [expected], None), ([], [(root, expected)]))
        # Two exact candidates are ambiguous, never a reason to guess.
        duplicate = {"source": "bundle.zip!/Figma Samples/Project A/JSON/design-004.png"}
        self.assertEqual(figma._visual_pairs(source, [root], [], [expected, duplicate], None), ([], []))

    def test_component_group_and_drawable_previews_do_not_create_screens_or_people(self):
        for kind in ("COMPONENT_SET", "COMPONENT", "GROUP", "VECTOR"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                properties = {} if kind == "VECTOR" else {"children": [
                    node("2:1", "FRAME" if kind.startswith("COMPONENT") else "RECTANGLE", children=[])]}
                scene = node("1:1", kind, **properties)
                source = self.collect(root, "bundle.zip!/Project/JSON/design-004.json", {
                    "schema": "Figma REST API node (GET /v1/files/:key/nodes), anonymised", "node": scene,
                    "comments": [{"user": {"id": "comment-author", "name": "COMMENT_AUTHOR_NAME"}}]})
                self.collect(root, "bundle.zip!/Project/PNG/design-004.png", self.png())
                backend = FakeModel()
                [report] = figma.analyze_staged(root, cache=root / "cache", model=backend)
                self.assertTrue(source.figma_json)
                self.assertEqual(backend.calls, ["1:1"])
                self.assertEqual(backend.contexts[0]["node_type"], kind)
                self.assertEqual(backend.contexts[0]["image_scope"], "exported_node")
                self.assertEqual(report["metrics"]["screens"], 0)
                self.assertEqual(report["screens"], [])
                self.assertEqual(report["exported_nodes"][0]["node_id"], "1:1")
                self.assertEqual(report["coverage"], {"total_screens": 0, "analyzed_screens": 0,
                                                     "total_node_previews": 1, "analyzed_node_previews": 1})
                self.assertIsNone(report["people_count"])
                contents = "".join(p.read_text() for p in root.glob("*.entry.json")) + json.dumps(report)
                self.assertNotIn("COMMENT_AUTHOR", contents)
                self.assertIn("изображения макета", report["visual_assessment"])
                self.assertNotIn("1 из 1", report["visual_assessment"])
                self.assertNotIn("экранов", report["volume"])
                self.assertNotIn("Страниц: 0", report["volume"])
                self.assertNotIn("Частичный экспорт", report["visual_assessment"])
                self.assertEqual(report["volume"].count("Фрагмент проекта"), 1)
                self.assertTrue(any("полный объём файла неизвестен" in w for w in report["warnings"]))
                self.assertEqual(report["status"], "partial")

    def test_frame_export_preview_counts_as_one_actual_screen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.collect(root, "bundle.zip!/Project/JSON/design-004.json", {
                "node": node("1:1", "FRAME", name="Different display name", children=[
                    node("2:1", "FRAME", children=[])])})
            self.collect(root, "bundle.zip!/Project/PNG/design-004.png", self.png())
            backend = FakeModel()
            [report] = figma.analyze_staged(root, cache=root / "cache", model=backend)
            self.assertEqual(backend.calls, ["1:1"])
            self.assertEqual(backend.contexts[0]["image_scope"], "screen")
            self.assertEqual(report["metrics"]["screens"], 1)
            self.assertEqual(report["coverage"], {"total_screens": 1, "analyzed_screens": 1})
            self.assertNotIn("exported_nodes", report)

    def test_whole_group_preview_is_never_assigned_to_a_descendant_screen(self):
        for directory in ("project", "bundle.zip!/project/JSON"):
            with self.subTest(directory=directory), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.collect(root, directory + "/design-004.json", {"node": node("1:1", "GROUP", children=[
                    node("2:1", "FRAME", name="design-004", children=[]),
                    node("2:2", "FRAME", name="Other screen", children=[])])})
                image_directory = directory.replace("/JSON", "/PNG")
                self.collect(root, image_directory + "/design-004.png", self.png())
                backend = FakeModel()
                [report] = figma.analyze_staged(root, cache=root / "cache", model=backend)
                self.assertEqual(backend.calls, ["1:1"])
                self.assertEqual(report["metrics"]["screens"], 2)
                self.assertEqual(report["coverage"], {"total_screens": 2, "analyzed_screens": 0,
                                                     "total_node_previews": 1, "analyzed_node_previews": 1})
                self.assertIn("Описано общее изображение", report["visual_assessment"])
                self.assertNotIn("из 2", report["visual_assessment"])

    def test_explicit_manifest_and_existing_id_aliases_keep_precedence(self):
        root = node("1:1", "GROUP", children=[node("2:1", "FRAME", name="First", children=[]),
                                               node("2:2", "FRAME", name="Second", children=[])])
        screens = figma.screen_nodes([root])
        whole = {"source": "project/design.png"}
        by_id = {"source": "project/screens/2-2.png"}
        manifest = {"screens": {"2:1": whole["source"]}}
        screen_pairs, node_pairs = figma._visual_pairs("project/design.json", [root], screens,
                                                      [whole, by_id], manifest)
        self.assertEqual(screen_pairs, [(screens[0], whole), (screens[1], by_id)])
        self.assertEqual(node_pairs, [])
        # An explicit missing root image does not silently fall back to another image.
        root = node("1:1", "FRAME", children=[])
        self.assertEqual(figma._visual_pairs("project/design.json", [root], [root], [whole],
                                            {"screens": {"1:1": "project/missing.png"}}), ([], []))

    def test_missing_model_reports_failed_node_preview_as_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.collect(root, "project/JSON/design.json", {"node": node("1:1", "COMPONENT", children=[])})
            self.collect(root, "project/PNG/design.png", self.png())
            [report] = figma.analyze_staged(root, model_path=root / "missing", cache=root / "cache")
            self.assertEqual(report["coverage"], {"total_screens": 0, "analyzed_screens": 0,
                                                 "total_node_previews": 1, "analyzed_node_previews": 0})
            self.assertIn("локальная модель не готова", report["visual_assessment"])
            self.assertNotIn("1:1", report["visual_assessment"])
            self.assertTrue(any("Изображение узла 1:1:" in warning for warning in report["warnings"]))
            self.assertEqual(report["status"], "partial")

    def fixture(self, root):
        from PIL import Image

        image = io.BytesIO()
        Image.new("RGB", (100, 100), "white").save(image, format="PNG")
        self.collect(root, "project/design.json", export())
        self.collect(root, "project/screens/screen.png", image.getvalue())
        self.collect(root, "project/versions.json", {"versions": [
            {"user": {"id": "1", "handle": "PERSON_NAME_ONE"}},
            {"user": {"id": "1", "handle": "PERSON_NAME_ONE"}},
            {"user": {"id": "2", "handle": "PERSON_NAME_TWO"}}]})
        self.collect(root, "project/manifest.json", {"figma_export": 1, "document": "design.json",
                     "screens": {"1:1": "screens/screen.png"}, "history": "versions.json"})

    def test_hybrid_analysis_cache_people_count_and_report_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            backend = FakeModel()
            result = figma.analyze_staged(root, cache=root / "cache", model=backend)
            again = figma.analyze_staged(root, cache=root / "cache", model=backend)
            self.assertEqual(result, again)
            self.assertEqual(backend.calls, ["1:1"])
            self.assertEqual(result[0]["people_count"], 2)
            self.assertEqual(result[0]["coverage"], {"total_screens": 2, "analyzed_screens": 1})
            self.assertEqual(result[0]["status"], "partial")
            contents = "".join(p.read_text() for p in root.glob("*.entry.json")) + json.dumps(result)
            self.assertNotIn("PERSON_NAME", contents)

    def test_report_versions_reuse_old_cache_and_prompt_versions_require_new_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            backend = FakeModel()
            with mock.patch.object(figma.figma_model, "VISION_PROMPT_VERSION", None, create=True):
                [original] = figma.analyze_staged(root, cache=root / "cache", model=backend)
                [image] = (root / "full").glob("*.png")
                old_signature = ["figma-v2", figma._model_signature(figma.default_model_path(), "auto"),
                                 backend.contexts[0], figma._digest(image.read_bytes())]
                old_key = figma._digest(json.dumps(old_signature, ensure_ascii=False, sort_keys=True).encode())
                self.assertTrue((root / "cache" / (old_key + ".json")).is_file())
                with mock.patch.object(figma, "ANALYSIS_VERSION", "presentation-only-change"):
                    [reformatted] = figma.analyze_staged(root, cache=root / "cache", model=backend)
                self.assertEqual(original["screens"], reformatted["screens"])
                self.assertEqual(backend.calls, ["1:1"])
            with mock.patch.object(figma.figma_model, "VISION_PROMPT_VERSION", "new-prompt", create=True):
                figma.analyze_staged(root, cache=root / "cache", model=backend)
            self.assertEqual(backend.calls, ["1:1", "1:1"])
            self.assertEqual(len(list((root / "cache").glob("*.json"))), 2)

    def test_tilde_model_path_is_normalized_and_replacement_invalidates_cache(self):
        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".figma-model-test-") as tmp:
            root = Path(tmp)
            self.fixture(root)
            model_path = root / "vision"
            model_path.mkdir()
            config = model_path / "config.json"
            config.write_text("{}", encoding="utf-8")
            tilde_path = Path("~") / model_path.relative_to(Path.home())
            backend = FakeModel()
            with mock.patch.object(figma, "LocalVisionModel", return_value=backend) as factory:
                figma.analyze_staged(root, model_path=tilde_path, cache=root / "cache")
                factory.assert_called_once_with(model_path.resolve(), "auto")
            original = figma._model_signature(tilde_path, "auto")
            self.assertEqual(original, figma._model_signature(model_path, "auto"))
            figma.analyze_staged(root, model_path=model_path, cache=root / "cache", model=backend)
            self.assertEqual(backend.calls, ["1:1"])
            config.write_text('{"model_type":"replacement"}', encoding="utf-8")
            self.assertNotEqual(original, figma._model_signature(tilde_path, "auto"))
            figma.analyze_staged(root, model_path=tilde_path, cache=root / "cache", model=backend)
            self.assertEqual(backend.calls, ["1:1", "1:1"])

    def test_component_volume_and_human_columns_do_not_repeat_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scene = node("root", "COMPONENT_SET", children=[
                node(f"variant:{index}", "COMPONENT", children=[node(f"shape:{index}", "RECTANGLE")])
                for index in range(3)])
            self.collect(root, "project/JSON/design.json", {"node": scene})
            self.collect(root, "project/PNG/design.png", self.png())
            [report] = figma.analyze_staged(root, cache=root / "cache", model=FakeModel())
            self.assertEqual(report["volume"], "Фрагмент проекта: 3 варианта компонента.")
            human = " ".join(str(report[key]) for key in figma.FIGMA_COLUMNS)
            self.assertEqual(human.count("Фрагмент проекта"), 1)
            for diagnostic in ("экранов: 0", "из 1", "Частичный экспорт", "эвристика", "узлов"):
                self.assertNotIn(diagnostic, human)
            self.assertEqual(report["metrics"]["screens"], 0)
            self.assertEqual(report["coverage"]["analyzed_node_previews"], 1)
            self.assertTrue(any("Частичный экспорт" in warning for warning in report["warnings"]))

    def test_native_font_and_partial_image_caveats_have_plain_wording(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.collect(root, "project/native.fig", b"local native fixture")
            image = root / "native.png"
            image.write_bytes(self.png())
            diagnostics = ["2 font families have no local font files; embedded fallback fonts may change text layout.",
                           "1 rendered screens are incomplete: IMAGE fills lack local image assets. "
                           "These are partial previews, not full renders."]
            rendered = {"document": export(), "images": [{"node_id": "1:1", "path": str(image)}],
                        "warnings": diagnostics}
            backend = mock.Mock()
            backend.describe.return_value = {"product_type": "Сервис", "description": "Макет сервиса",
                                             "visual_assessment": "Читаемый шрифт и заметные заголовки."}
            with mock.patch("token_counter.figma_native.render_local", return_value=rendered):
                [report] = figma.analyze_staged(root, cache=root / "cache", model=backend)
            self.assertIn("Возможна замена шрифтов", report["visual_assessment"])
            self.assertIn("может не хватать части графики", report["visual_assessment"])
            self.assertIn("только часть макетов", report["visual_assessment"])
            self.assertNotIn("IMAGE", report["visual_assessment"])
            self.assertNotIn("fallback", report["visual_assessment"])
            for diagnostic in diagnostics:
                self.assertIn(diagnostic, report["warnings"])

    def test_model_response_error_is_explicit_without_spilling_diagnostics_into_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            backend = mock.Mock()
            backend.describe.side_effect = ValueError("Internal invalid response details")
            [report] = figma.analyze_staged(root, cache=root / "cache", model=backend)
            self.assertIn("Не удалось описать изображение", report["visual_assessment"])
            self.assertNotIn("Internal", report["visual_assessment"])
            self.assertTrue(any("Internal invalid response details" in warning for warning in report["warnings"]))
            self.assertEqual(report["status"], "partial")

    def test_missing_model_produces_explicit_partial_report_without_network(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(socket, "create_connection",
                                                                    side_effect=AssertionError("network")):
            root = Path(tmp)
            self.fixture(root)
            [report] = figma.analyze_staged(root, model_path=root / "missing", cache=root / "cache")
            self.assertEqual(report["coverage"]["analyzed_screens"], 0)
            self.assertEqual(report["status"], "partial")
            self.assertIn("локальная модель не готова", report["visual_assessment"])
            self.assertNotIn("model is missing", report["visual_assessment"])
            self.assertTrue(any("Local Figma model" in warning for warning in report["warnings"]))

    def test_bad_cache_is_recomputed_and_readonly_cache_does_not_discard_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            backend = FakeModel()
            expected = figma.analyze_staged(root, cache=root / "cache", model=backend)
            [entry] = (root / "cache").glob("*.json")
            entry.write_text("broken JSON", encoding="utf-8")
            actual = figma.analyze_staged(root, cache=root / "cache", model=backend)
            self.assertEqual(actual, expected)
            self.assertEqual(backend.calls, ["1:1", "1:1"])
            not_directory = root / "unwritable-cache"
            not_directory.write_text("file", encoding="utf-8")
            [report] = figma.analyze_staged(root, cache=not_directory, model=backend)
            self.assertEqual(report["coverage"]["analyzed_screens"], 1)
            self.assertTrue(any("кэш" in warning for warning in report["warnings"]))

    def test_ordinary_images_are_not_classified_as_figma_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.collect(root, "notes.json", {"text": "A normal document"})
            self.assertEqual(figma.analyze_staged(root), [])

    def test_opt_in_changes_only_figma_clean_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = json.dumps(export()).encode()
            [ordinary] = scan(Source("design.json", "design.json", len(raw), data=raw), Options())
            [enabled] = scan(Source("design.json", "design.json", len(raw), data=raw),
                             Options(figma=True, figma_staging=tmp))
            self.assertEqual(ordinary.text_tokens, enabled.text_tokens)
            self.assertLess(enabled.clean_text_tokens, ordinary.clean_text_tokens)

    def test_report_has_six_figma_columns_and_no_names_or_extra_tokens(self):
        from openpyxl import load_workbook

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            reports = figma.analyze_staged(root, cache=root / "cache", model=FakeModel())
            rows = [Row("archive.zip!/project/docs/a.txt", "text", "txt", "text", 12, text_tokens=5)]
            for suffix in ("json", "xlsx", "csv", "md"):
                write_report(rows, root / ("report." + suffix), False, figma=reports)
            payload = json.loads((root / "report.json").read_text())
            self.assertEqual(payload["total"]["dirty_with_attachments"], 5)
            self.assertEqual(len(payload["files"]), 1)
            self.assertEqual(payload["figma"][0]["people_count"], 2)
            book = load_workbook(root / "report.xlsx", read_only=True)
            data = list(book["figma"].values)
            self.assertEqual(len(data[0]), 6)
            self.assertEqual(data[0][-1], "Количество людей")
            self.assertEqual(data[1][-1], 2)
            self.assertEqual(list(book["files"].values)[1][0], "archive.zip!/project/docs/a.txt")
            book.close()
            self.assertTrue((root / "report.figma.csv").is_file())

    def test_default_report_does_not_add_figma(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            write_report([], out, False)
            self.assertNotIn("figma", json.loads(out.read_text()))

    def test_cli_flags_and_empty_path(self):
        for args in (["--path", ""], ["--path", ".", "--figma-max-screens", "0", "--figma"],
                     ["--path", ".", "--figma", "--languages-only"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                _parse_args(args)

    def test_cpu_backend_and_windows_paths_can_be_selected(self):
        args = _parse_args(["--path", "C:\\designs", "--figma", "--figma-device", "cpu"])
        self.assertEqual(args.figma_device, "cpu")

    def test_offline_guard_blocks_connections(self):
        with offline(), self.assertRaisesRegex(RuntimeError, "Network access is disabled"):
            socket.create_connection(("example.com", 443))
        with offline(), self.assertRaisesRegex(RuntimeError, "Network access is disabled"):
            socket.getaddrinfo("example.com", 443)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender, offline(), \
                self.assertRaisesRegex(RuntimeError, "Network access is disabled"):
            sender.sendto(b"data", ("127.0.0.1", 9))

    def test_model_cannot_add_people_estimates(self):
        result = parse_response('{"description":"d","product_type":"p","visual_assessment":"v",'
                                '"people_count":4,"names":["Alice"]}')
        self.assertEqual(set(result), {"description", "product_type", "visual_assessment"})


if __name__ == "__main__":
    unittest.main()
