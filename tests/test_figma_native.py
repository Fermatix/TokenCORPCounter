"""Offline native adapter regression tests; never download test assets/packages."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from token_counter import figma_native as native


def frame(identifier="1:2", kind="FRAME", children=None):
    return {"id": identifier, "type": kind, "name": "Screen", "children": children or [],
            "absoluteBoundingBox": {"x": 0, "y": 0, "width": 120, "height": 80},
            "fills": [{"type": "SOLID", "color": {"r": 1, "g": 0, "b": 0, "a": 1}}]}


def envelope(nodes=None):
    return {"document": {"id": "0:0", "type": "DOCUMENT", "children": [
        {"id": "0:1", "type": "CANVAS", "name": "Page", "children": nodes or [frame()]}]}}


NODE = shutil.which("node")
TOOL = native.TOOL_DIR / "render.mjs"
INSTALLED = (native.TOOL_DIR / "node_modules" / "@grida" / "refig" / "package.json").is_file()


class _TemporaryInput(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="figma тест ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.input = self.root / "документ.json"
        self.input.write_text(json.dumps(envelope()), encoding="utf-8")
        self.output = self.root / "превью"

class AdapterTest(_TemporaryInput):
    def fake_setup(self):
        tool = self.root / "tool"
        manifest = tool / "node_modules" / "@grida" / "refig" / "package.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"version":"0.0.7"}', encoding="utf-8")
        (tool / "render.mjs").write_text("", encoding="utf-8")
        self.enterContext(mock.patch.object(native, "TOOL_DIR", tool))
        self.enterContext(mock.patch.object(native.shutil, "which", return_value="node"))

    def test_bad_arguments_and_missing_input(self):
        for limit in [-1, True, 1.5]:
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                native.render_local(self.input, self.output, max_screens=limit)
        for selection in ["1:2", [""], [None]]:
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                native.render_local(self.input, self.output, node_ids=selection)
        with self.assertRaises(FileNotFoundError):
            native.render_local(self.root / "missing.fig", self.output)
        with self.assertRaises(FileNotFoundError):
            native.render_local(self.root, self.output)
        other = self.root / "design.svg"
        other.write_text("<svg/>")
        with self.assertRaises(ValueError):
            native.render_local(other, self.output)

    def test_missing_node_and_dependencies_explain_setup(self):
        with mock.patch.object(native.shutil, "which", return_value=None):
            with self.assertRaisesRegex(native.FigmaSetupError, "Node.js"):
                native.render_local(self.input, self.output)
        with mock.patch.object(native, "TOOL_DIR", self.root), \
                mock.patch.object(native.shutil, "which", return_value="node"):
            with self.assertRaisesRegex(native.FigmaSetupError, "npm ci.*ignore-scripts"):
                native.render_local(self.input, self.output)

    def test_only_protocol_file_is_result_and_environment_is_clean(self):
        self.fake_setup()
        def execute(command, **kwargs):
            self.assertIs(kwargs["shell"], False)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(kwargs["timeout"], native.NODE_TIMEOUT_SECONDS)
            self.assertNotIn("NODE_OPTIONS", kwargs["env"])
            self.assertNotIn("NODE_PATH", kwargs["env"])
            self.assertNotIn("API_TOKEN", kwargs["env"])
            request = json.loads(kwargs["input"])
            self.assertEqual(Path(request["input_path"]), self.input.resolve())
            result = {"document": envelope(), "images": [], "warnings": [],
                      "renderer_version": native.RENDERER_VERSION}
            Path(request["result_path"]).write_text(json.dumps(result), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="SECRET HUMAN diagnostic")
        with mock.patch.dict(os.environ, {"NODE_OPTIONS": "--require unsafe", "NODE_PATH": "unsafe",
                                          "API_TOKEN": "secret"}), \
                mock.patch.object(native.subprocess, "run", side_effect=execute):
            result = native.render_local(self.input, self.output)
        self.assertNotIn("SECRET HUMAN", json.dumps(result))

    def test_timeout_and_unstructured_logs_are_not_exposed(self):
        self.fake_setup()
        with mock.patch.object(native.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                "SECRET HUMAN", 120, output="PRIVATE LOG")):
            with self.assertRaisesRegex(native.FigmaNativeError, "timeout") as caught:
                native.render_local(self.input, self.output)
            self.assertNotIn("SECRET", str(caught.exception))
        with mock.patch.object(native.subprocess, "run", return_value=SimpleNamespace(
                returncode=1, stdout="SECRET HUMAN", stderr="PRIVATE LOG")):
            with self.assertRaisesRegex(native.FigmaNativeError, "valid result") as caught:
                native.render_local(self.input, self.output)
            self.assertNotIn("SECRET", str(caught.exception))

    def test_protocol_rejects_outside_images_and_sanitizes_errors(self):
        self.output.mkdir()
        outside = self.root / "outside.png"
        outside.write_bytes(b"not important")
        result = {"document": envelope(), "images": [{"node_id": "1:2", "path": str(outside)}],
                  "warnings": [], "renderer_version": native.RENDERER_VERSION}
        with self.assertRaisesRegex(native.FigmaNativeError, "image path"):
            native._validate_result(result, self.output.resolve(), 1)
        with self.assertRaises(native.FigmaNativeError) as caught:
            native._validate_result({"error": {"code": "FIG_PARSE", "message": "SECRET HUMAN"}},
                                    self.output.resolve(), 1)
        self.assertNotIn("SECRET", str(caught.exception))


class AssetProtocolTest(_TemporaryInput):
    def setUp(self):
        super().setUp()
        self.output.mkdir()
        self.output = self.output.resolve()
        screen = self.output / "screen.png"
        screen.write_bytes(b"screen bytes are validated by the caller")
        self.asset = self.output / "original.bin"
        self.asset.write_bytes(b"original bytes are validated by the caller")
        self.result = {"document": envelope(), "images": [{"node_id": "1:2", "path": str(screen)}],
                       "assets": [{"image_ref": "ref", "path": str(self.asset)}],
                       "warnings": [], "renderer_version": native.RENDERER_VERSION}

    def validate(self):
        return native._validate_result(self.result, self.output, 1)

    def test_assets_and_older_bridge_are_accepted(self):
        self.assertEqual(self.validate()["assets"], self.result["assets"])
        self.result.pop("assets")
        self.assertEqual(self.validate()["assets"], [])
        self.result["images"] = []
        self.assertEqual(native._validate_result(self.result, self.output, 0)["assets"], [])

    def test_metadata_duplicates_and_list_bound_are_rejected(self):
        item = self.result["assets"][0]
        invalid = [None, {}, "assets", [None], [{}], [{"image_ref": "ref"}],
                   [{"image_ref": None, "path": str(self.asset)}],
                   [{"image_ref": 1, "path": str(self.asset)}],
                   [{"image_ref": " ", "path": str(self.asset)}],
                   [{"image_ref": "ref", "path": None}], [item, item],
                   [{"image_ref": str(i), "path": str(self.asset)} for i in range(13)]]
        for value in invalid:
            with self.subTest(value=value):
                self.result["assets"] = value
                with self.assertRaisesRegex(native.FigmaNativeError, "asset metadata"):
                    self.validate()
        self.result["assets"] = [{"image_ref": str(i), "path": str(self.asset)} for i in range(12)]
        self.assertEqual(len(self.validate()["assets"]), 12)

    def test_paths_must_exist_and_resolve_strictly_inside_output(self):
        outside = self.root / "outside.bin"
        outside.write_bytes(b"outside")
        sibling = self.root / (self.output.name + "-sibling")
        sibling.mkdir()
        (sibling / "asset.bin").write_bytes(b"outside sibling")
        link = self.output / "symlink.bin"
        link.symlink_to(outside)
        invalid = [outside, sibling / "asset.bin", link, self.output / "missing.bin",
                   self.output, Path("relative.bin"), str(self.asset) + "\0",
                   self.output / ".." / outside.name]
        for value in invalid:
            with self.subTest(value=str(value)):
                self.result["assets"][0]["path"] = str(value)
                with self.assertRaisesRegex(native.FigmaNativeError, "asset path"):
                    self.validate()

    def test_asset_size_boundary_and_parse_only(self):
        for size in [0, 64 * 1024 * 1024 + 1]:
            with self.subTest(size=size):
                with self.asset.open("wb") as handle:
                    handle.truncate(size)
                with self.assertRaisesRegex(native.FigmaNativeError, "asset path"):
                    self.validate()
        with self.asset.open("wb") as handle:
            handle.truncate(64 * 1024 * 1024)
        self.assertEqual(len(self.validate()["assets"]), 1)
        self.result["images"] = []
        with self.assertRaisesRegex(native.FigmaNativeError, "asset metadata"):
            native._validate_result(self.result, self.output, 0)


@unittest.skipUnless(NODE and TOOL.is_file(), "Node bridge unavailable")
class NodeGuardTest(unittest.TestCase):
    def run_js(self, body):
        result = subprocess.run([NODE, "--no-addons", "--input-type=module", "-"],
                                input=body, encoding="utf-8", capture_output=True,
                                timeout=30, check=True, env=native._environment())
        return json.loads(result.stdout)

    def test_all_network_transports_and_process_escapes_are_blocked(self):
        body = "import {installOfflineGuard} from " + json.dumps(TOOL.as_uri()) + ";\n" + r"""
installOfflineGuard();
installOfflineGuard();
const http = await import('node:http');
const https = await import('node:https');
const net = await import('node:net');
const tls = await import('node:tls');
const http2 = await import('node:http2');
const dns = (await import('node:dns')).default;
const dgram = await import('node:dgram');
const cp = await import('node:child_process');
const workers = await import('node:worker_threads');
const cases = [
 ['fetch', () => fetch('https://example.com')],
 ['http', () => http.get('http://127.0.0.1:9')],
 ['https', () => https.request('https://127.0.0.1:9')],
 ['socket', () => new net.Socket().connect(9, '127.0.0.1')],
 ['net', () => net.createConnection(9, '127.0.0.1')],
 ['tls', () => tls.connect(9, '127.0.0.1')],
 ['http2', () => http2.connect('https://127.0.0.1:9')],
 ['udp', () => dgram.createSocket('udp4')],
 ['exec', () => cp.exec('invalid-command')],
 ['spawn', () => cp.spawn('invalid-command')],
 ['worker', () => new workers.Worker('invalid-worker')],
 ['websocket', () => new WebSocket('ws://127.0.0.1:9')],
];
for (const target of [dns, dns.promises, new dns.Resolver(), new dns.promises.Resolver()]) {
 for (const name of Object.getOwnPropertyNames(Object.getPrototypeOf(target)).concat(Object.keys(target))) {
  if (/^(?:lookup|resolve|reverse)/.test(name) && typeof target[name] === 'function') {
   cases.push([`dns-${name}`, () => target[name]('example.com', () => {})]);
  }
 }
}
const result = [];
for (const [name, run] of cases) {
 try { await run(); result.push([name, 'UNBLOCKED']); }
 catch (error) { result.push([name, error.code]); }
}
console.log(JSON.stringify(result));
"""
        checks = self.run_js(body)
        self.assertGreater(len(checks), 30)
        self.assertTrue(all(code == "OFFLINE_NETWORK_BLOCKED" for _, code in checks), checks)

    def test_selection_stops_at_frames_instances_and_components(self):
        document = envelope([
            frame("outer", children=[frame("nested"), frame("nested-instance", "INSTANCE")]),
            frame("component", "COMPONENT", [frame("component-child")]),
            frame("variants", "COMPONENT_SET", [frame("variant-child")]),
            {"id": "section", "type": "SECTION", "children": [frame("section-frame")]},
            frame("instance", "INSTANCE", [frame("instance-child")]),
            {"id": "hidden", "type": "SECTION", "visible": False, "children": [frame("hidden-child")]},
        ])
        body = "import {selectScreens} from " + json.dumps(TOOL.as_uri()) + ";\n"
        body += "const document = " + json.dumps(document) + ";\n"
        body += "console.log(JSON.stringify([selectScreens(document),selectScreens(document,['instance','nested','outer','instance'])]));"
        all_screens, selected = self.run_js(body)
        self.assertEqual([n["id"] for n in all_screens["candidates"]], ["outer", "section-frame", "instance"])
        self.assertEqual([n["id"] for n in selected["candidates"]], ["instance", "outer"])
        self.assertEqual(selected["rejected"], 1)

    def test_asset_export_stops_at_cap_and_skips_missing_or_oversized(self):
        with tempfile.TemporaryDirectory() as output:
            body = "import {exportAssets,installOfflineGuard} from " + json.dumps(TOOL.as_uri()) + ";\n"
            body += "installOfflineGuard();\nconst output = " + json.dumps(output) + ";\n"
            body += r"""
const calls = [];
const refs = ['missing', 'oversized', ...Array.from({length: 1000}, (_, i) => `ref-${i}`)];
const screen = {fills: refs.map(imageRef => ({type: 'IMAGE', imageRef}))};
const warnings = [];
const assets = exportAssets([screen], ref => {
  calls.push(ref);
  if (ref === 'missing') return undefined;
  if (ref === 'oversized') return new Uint8Array(64 * 1024 * 1024 + 1);
  return new Uint8Array([1, 2, 3]);
}, output, warnings);
console.log(JSON.stringify({assets, calls, warnings}));
"""
            result = self.run_js(body)
            self.assertEqual(len(result["assets"]), 12)
            self.assertEqual(result["calls"], ["missing", "oversized"] + [f"ref-{i}" for i in range(12)])
            self.assertEqual(len(list(Path(output).iterdir())), 12)
            self.assertTrue(any("64 MiB" in warning for warning in result["warnings"]))
            self.assertTrue(any("limited to 12" in warning for warning in result["warnings"]))

    def test_asset_paints_are_visible_deduplicated_and_use_safe_names(self):
        with tempfile.TemporaryDirectory() as output:
            body = "import {exportAssets,installOfflineGuard} from " + json.dumps(TOOL.as_uri()) + ";\n"
            body += "installOfflineGuard();\nconst output = " + json.dumps(output) + ";\n"
            body += r"""
const paint = imageRef => ({type: 'IMAGE', imageRef});
const screens = [{
  fills: [paint('../escape.png'), paint('../escape.png'),
    {...paint('hidden-paint'), visible: false}, {type: 'SOLID', imageRef: 'not-an-image'}],
  strokes: [paint('stroke')], background: [paint('background')],
  children: [
    {type: 'TEXT', styleOverrideTable: {1: {fills: [paint('text')]}}},
    {visible: false, children: [{fills: [paint('hidden-descendant')]}]},
  ],
}];
const calls = [];
const warnings = [];
const assets = exportAssets(screens, ref => {
  calls.push(ref);
  return new Uint8Array([0, 255, 13, 10]);
}, output, warnings);
console.log(JSON.stringify({assets, calls, warnings}));
"""
            result = self.run_js(body)
            self.assertEqual(result["calls"], ["../escape.png", "stroke", "background", "text"])
            self.assertEqual(result["warnings"], [])
            for asset in result["assets"]:
                location = Path(asset["path"])
                self.assertEqual(location.parent, Path(output))
                self.assertRegex(location.name, r"^asset-[0-9a-f]{64}\.bin$")
                self.assertEqual(location.read_bytes(), bytes([0, 255, 13, 10]))


@unittest.skipUnless(NODE and INSTALLED, "Install pinned Figma npm dependencies for renderer smoke tests")
class RendererSmokeTest(_TemporaryInput):
    def write(self, data):
        self.input.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_real_rest_png_pixels_and_unicode_paths(self):
        from PIL import Image

        rectangle = {"id": "1:3", "type": "RECTANGLE", "name": "Square",
                     "absoluteBoundingBox": {"x": 20, "y": 20, "width": 20, "height": 20},
                     "fills": [{"type": "SOLID", "color": {"r": 0, "g": 1, "b": 0, "a": 1}}]}
        self.write(envelope([frame(children=[rectangle])]))
        result = native.render_local(self.input, self.output)
        self.assertEqual([item["node_id"] for item in result["images"]], ["1:2"])
        self.assertEqual(result["warnings"], [])
        with Image.open(result["images"][0]["path"]) as image:
            self.assertEqual(image.size, (120, 80))
            self.assertEqual(image.getpixel((1, 1))[:3], (255, 0, 0))
            self.assertEqual(image.getpixel((25, 25))[:3], (0, 255, 0))

    def test_actual_png_size_cap_and_selected_screen_limit(self):
        from PIL import Image

        big = frame("big")
        big["absoluteBoundingBox"].update(width=8192, height=4096)
        self.write(envelope([frame("first"), big, frame("instance", "INSTANCE")]))
        result = native.render_local(self.input, self.output, max_screens=1, node_ids=["big", "first", "big"])
        self.assertEqual([item["node_id"] for item in result["images"]], ["big"])
        self.assertTrue(any("limited" in warning for warning in result["warnings"]))
        with Image.open(result["images"][0]["path"]) as image:
            self.assertEqual(image.size, (4096, 2048))
        square = frame("square")
        square["absoluteBoundingBox"].update(width=8192, height=8192)
        self.write(envelope([square]))
        [picture] = native.render_local(self.input, self.output, max_screens=1)["images"]
        with Image.open(picture["path"]) as image:
            self.assertLessEqual(max(image.size), 4096)
            self.assertLessEqual(image.width * image.height, 8388608)
        self.write(envelope([frame("first"), big, frame("instance", "INSTANCE")]))
        spread = native.render_local(self.input, self.output, max_screens=2)
        self.assertEqual([item["node_id"] for item in spread["images"]], ["first", "instance"])

    def test_real_top_instance_and_successful_coverage_after_failure(self):
        empty = frame("empty")
        empty.pop("fills")
        self.write(envelope([empty, frame("instance", "INSTANCE"), frame("next")]))
        result = native.render_local(self.input, self.output, max_screens=1)
        self.assertEqual([item["node_id"] for item in result["images"]], ["instance"])
        self.assertTrue(any("could not be rendered" in warning for warning in result["warnings"]))

    def test_missing_images_are_partial_and_local_assets_really_render(self):
        from PIL import Image

        screen = frame()
        screen["fills"] = [{"type": "IMAGE", "imageRef": "abcd", "scaleMode": "FILL"}]
        self.write(envelope([screen]))
        partial = native.render_local(self.input, self.output)
        self.assertEqual(partial["assets"], [])
        self.assertTrue(any("partial previews" in warning for warning in partial["warnings"]))
        (self.root / "images").mkdir()
        original = self.root / "images" / "abcd.png"
        Image.new("RGB", (5000, 32), (0, 0, 255)).save(original)
        result = native.render_local(self.input, self.output)
        self.assertEqual(result["warnings"], [])
        [asset] = result["assets"]
        self.assertEqual(asset["image_ref"], "abcd")
        self.assertEqual(Path(asset["path"]).read_bytes(), original.read_bytes())
        self.assertEqual(Path(asset["path"]).name,
                         "asset-" + hashlib.sha256(b"abcd").hexdigest() + ".bin")
        with Image.open(asset["path"]) as image:
            self.assertEqual(image.size, (5000, 32))
            image.load()
        with Image.open(result["images"][0]["path"]) as image:
            self.assertEqual(image.getpixel((30, 30))[:3], (0, 0, 255))
        parse_output = self.output / "parse-only"
        parsed = native.render_local(self.input, parse_output, max_screens=0)
        self.assertEqual(parsed["assets"], [])
        self.assertEqual(list(parse_output.iterdir()), [])

    def test_assets_belong_only_to_successfully_rendered_selected_screens(self):
        from PIL import Image

        def image_paint(ref, **kwargs):
            return {"type": "IMAGE", "imageRef": ref, "scaleMode": "FILL", **kwargs}

        def image_frame(identifier, ref, **kwargs):
            node = frame(identifier)
            node["fills"] = [image_paint(ref)]
            node.update(kwargs)
            return node

        (self.root / "images").mkdir()
        refs = ["chosen", "unselected", "hidden-node", "hidden-paint", "failed"]
        for ref in refs:
            Image.new("RGB", (300, 200), (20, 50, 180)).save(self.root / "images" / (ref + ".jpg"))
        chosen = image_frame("chosen-screen", "chosen", children=[
            image_frame("duplicate-ref", "chosen"),
            image_frame("hidden", "hidden-node", visible=False),
        ])
        chosen["fills"].append(image_paint("hidden-paint", visible=False))
        chosen["fills"].append({"type": "SOLID", "imageRef": "unselected",
                                "color": {"r": 1, "g": 0, "b": 0}})
        self.write(envelope([image_frame("unselected-screen", "unselected"), chosen]))
        result = native.render_local(self.input, self.output, max_screens=1, node_ids=["chosen-screen"])
        self.assertEqual([item["node_id"] for item in result["images"]], ["chosen-screen"])
        self.assertEqual([item["image_ref"] for item in result["assets"]], ["chosen"])
        original = self.root / "images" / "chosen.jpg"
        self.assertEqual(Path(result["assets"][0]["path"]).read_bytes(), original.read_bytes())
        with Image.open(result["assets"][0]["path"]) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (300, 200))
            image.load()
        # A whitespace id is selected but fails the renderer's id validation.
        self.write(envelope([image_frame(" ", "failed"), chosen]))
        fallback_output = self.output / "fallback"
        fallback = native.render_local(self.input, fallback_output, max_screens=1)
        self.assertEqual([item["node_id"] for item in fallback["images"]], ["chosen-screen"])
        self.assertEqual([item["image_ref"] for item in fallback["assets"]], ["chosen"])
        self.assertEqual(len(list(fallback_output.glob("asset-*"))), 1)
        self.assertTrue(any("could not be rendered" in warning for warning in fallback["warnings"]))

    def test_oversized_local_asset_is_not_read_or_exported(self):
        screen = frame()
        screen["fills"].append({"type": "IMAGE", "imageRef": "huge", "scaleMode": "FILL"})
        self.write(envelope([screen]))
        (self.root / "images").mkdir()
        with (self.root / "images" / "huge.png").open("wb") as handle:
            handle.truncate(64 * 1024 * 1024 + 1)
        result = native.render_local(self.input, self.output)
        self.assertEqual(result["assets"], [])
        self.assertTrue(any("64 MiB" in warning for warning in result["warnings"]))
        self.assertTrue(any("partial previews" in warning for warning in result["warnings"]))

    def test_fonts_stay_offline_and_people_metadata_is_discarded(self):
        text = {"id": "text", "type": "TEXT", "characters": "Hello",
                "absoluteBoundingBox": {"x": 4, "y": 4, "width": 60, "height": 20},
                "style": {"fontFamily": "Inter", "fontSize": 16, "fontWeight": 400},
                "fills": [{"type": "SOLID", "color": {"r": 0, "g": 0, "b": 0}}]}
        data = envelope([frame(children=[text])])
        data["lastEditedBy"] = {"id": "private-id", "name": "SECRET HUMAN"}
        data["document"]["user"] = {"name": "SECRET HUMAN"}
        self.write(data)
        result = native.render_local(self.input, self.output)
        self.assertEqual(len(result["images"]), 1)
        self.assertTrue(any("fallback" in warning for warning in result["warnings"]))
        self.assertFalse(any("offline guard blocked" in warning for warning in result["warnings"]))
        self.assertNotIn("SECRET HUMAN", json.dumps(result))

    def test_parse_only_and_corrupt_inputs(self):
        result = native.render_local(self.input, self.output, max_screens=0)
        self.assertEqual(result["images"], [])
        self.assertEqual(result["assets"], [])
        self.assertEqual(result["document"]["document"]["type"], "DOCUMENT")
        self.input.write_text('{"SECRET HUMAN":', encoding="utf-8")
        with self.assertRaisesRegex(native.FigmaNativeError, "Invalid Figma JSON"):
            native.render_local(self.input, self.output)
        broken = self.root / "broken.fig"
        broken.write_bytes(b"corrupt proprietary data SECRET HUMAN")
        with self.assertRaisesRegex(native.FigmaNativeError, "proprietary") as caught:
            native.render_local(broken, self.output)
        self.assertNotIn("SECRET", str(caught.exception))

    def test_public_native_fixture_when_available(self):
        # Upstream gridaco/grida fixtures/test-fig/L0/frame.fig, SHA256:
        # bf0687512d9a4a7733c319df81785d3c89033301a6fa943d762d7f278f70b293
        fixture = Path(os.environ.get("TOKEN_COUNTER_FIGMA_TEST_FIXTURE", "/tmp/token-counter-public-frame.fig"))
        if not fixture.is_file():
            self.skipTest("Optional public .fig fixture is not available locally")
        result = native.render_local(fixture, self.output, max_screens=2)
        self.assertGreater(len(result["document"]["document"]["children"]), 0)
        self.assertGreater(len(result["images"]), 0)
        self.assertLessEqual(len(result["images"]), 2)
        for item in result["images"]:
            self.assertEqual(Path(item["path"]).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_embedded_native_original_from_local_fixture_when_available(self):
        from PIL import Image

        fixture = Path(os.environ.get("TOKEN_COUNTER_FIGMA_NATIVE_FIXTURE", "/tmp/token-counter-native-input.fig"))
        if not fixture.is_file():
            self.skipTest("Optional local native .fig fixture is unavailable")
        original = io.BytesIO()
        Image.new("RGB", (5000, 32), (0, 0, 255)).save(original, format="PNG")
        raw = original.getvalue()
        archive = self.root / "embedded.fig"
        # This local fixture is raw Kiwi with no images. Wrap it in a real
        # native archive and attach an IMAGE paint to its decoded frame below.
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.write(fixture, "canvas.fig")
            zipped.writestr("images/../original.png", raw)
            zipped.writestr("images/unreferenced", raw)
        self.output.mkdir()
        body = "import {exportAssets,installOfflineGuard} from " + json.dumps(TOOL.as_uri()) + ";\n"
        body += "installOfflineGuard();\n"
        body += "const {FigmaDocument,FigmaRenderer} = await import(" + json.dumps(
            (native.TOOL_DIR / "node_modules/@grida/refig/dist/index.mjs").as_uri()) + ");\n"
        body += "const doc = FigmaDocument.fromFile(" + json.dumps(str(archive)) + ");\n"
        body += "const output = " + json.dumps(str(self.output)) + ";\n"
        body += r"""
try { doc.listFontFamilies(); } catch { if (!doc._figFile) throw new Error('parse failed'); }
const screen = doc._figFile.pages.flatMap(page => page.rootNodes).find(node => node.type === 'FRAME');
screen.fills = [{type: 'IMAGE', imageRef: '../original.png', scaleMode: 'FILL'}];
screen.children = [];
const renderer = new FigmaRenderer(doc, {loadFigmaDefaultFonts: false, useEmbeddedFonts: true});
try {
  const png = await renderer.render(screen.id, {format: 'png', width: 120, height: 80});
  if (!Buffer.from(png.data).subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex'))) {
    throw new Error('native screen did not render');
  }
  const warnings = [];
  const assets = exportAssets([screen], ref => doc._figFile.zip_files[`images/${ref}`], output, warnings);
  console.log(JSON.stringify({assets, warnings}));
} finally { renderer.dispose(); }
"""
        completed = subprocess.run([NODE, "--no-addons", "--input-type=module", "-"],
                                   input=body, encoding="utf-8", capture_output=True,
                                   timeout=60, check=True, env=native._environment())
        result = json.loads(completed.stdout)
        self.assertEqual(result["warnings"], [])
        [asset] = result["assets"]
        self.assertEqual(asset["image_ref"], "../original.png")
        exported = Path(asset["path"])
        self.assertTrue(exported.is_relative_to(self.output))
        self.assertEqual(exported.name, "asset-" + hashlib.sha256(b"../original.png").hexdigest() + ".bin")
        self.assertEqual(exported.read_bytes(), raw)
        self.assertEqual(len(list(self.output.iterdir())), 1)
        with Image.open(exported) as image:
            self.assertEqual(image.size, (5000, 32))
            image.load()


if __name__ == "__main__":
    unittest.main()
