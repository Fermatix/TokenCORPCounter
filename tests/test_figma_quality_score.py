"""Lossless Figma input, original resource matching and rating invariants."""

import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PIL import Image, ImageDraw

from token_counter import figma, figma_details
from token_counter.core import Options, Source
from token_counter.figma_model import offline


def scene(count=1, **properties):
    return {'id': 'root', 'type': 'FRAME', 'children': [
        {'id': f'item-{i}', 'type': 'TEXT', 'characters': f'Unique content {i}'}
        for i in range(count)], **properties}


def pattern(size):
    picture = Image.new('RGB', size, 'white')
    draw = ImageDraw.Draw(picture)
    for x in range(0, size[0], 5):
        draw.line((x, 0, x, size[1] - 1), fill=(x % 255, 30, 190))
    return picture


def png(picture):
    stream = io.BytesIO()
    picture.save(stream, format='PNG')
    return stream.getvalue()


class QualityTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.staging = self.root / 'staging'
        self.staging.mkdir()
        self.options = Options(figma=True, figma_staging=str(self.staging))

    def collect(self, name, data):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        figma.capture(Source(name, Path(name).name, len(raw), data=raw), self.options)

    def test_small_png_original_pixels_survive_jpeg_overview(self):
        picture = pattern((301, 179))
        self.collect('project/PNG/design.png', png(picture))
        [entry] = [json.loads(p.read_text()) for p in self.staging.glob('*.entry.json')]
        with Image.open(self.staging / entry['full_data']) as original:
            self.assertEqual(original.size, picture.size)
            self.assertEqual(original.tobytes(), picture.tobytes())
        with Image.open(self.staging / entry['data']) as overview:
            self.assertEqual(overview.format, 'JPEG')
            self.assertNotEqual(overview.tobytes(), picture.tobytes())

    def test_large_planned_tiles_keep_native_pixels(self):
        picture = pattern((2500, 3200))
        root = scene(0, absoluteBoundingBox={'x': 0, 'y': 0, 'width': 2500, 'height': 3200},
                     fills=[{'type': 'IMAGE', 'imageRef': 'bitmap'}])
        plan = figma_details.plan_regions(root, picture.size)
        self.assertEqual(len(plan['regions']), 3)
        for region, crop in figma_details.region_images(picture, plan):
            self.assertLessEqual(max(crop.size), 1536)
            self.assertEqual(crop.tobytes(), picture.crop(region['box']).tobytes())

    def test_original_refs_match_exactly_and_only_in_export_images_directory(self):
        self.collect('project/JSON/design.json', {'node': scene()})
        for name, size in [('project/images/hash.png', (640, 480)),
                           ('other/images/hash.png', (1920, 1080))]:
            self.collect(name, png(pattern(size)))
        images = [json.loads(p.read_text()) for p in self.staging.glob('*.entry.json')
                  if json.loads(p.read_text())['kind'] == 'image']
        matches = figma._original_assets('project/JSON/design.json', ['hash'], images, self.staging, [])
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][2], (640, 480))
        self.collect('project/images/hash.jpg', png(pattern((160, 160))))
        images = [json.loads(p.read_text()) for p in self.staging.glob('*.entry.json')
                  if json.loads(p.read_text())['kind'] == 'image']
        self.assertEqual(figma._original_assets('project/JSON/design.json', ['hash'], images, self.staging, []), [])

    def test_source_resource_reaches_backend_at_its_own_resolution(self):
        ref = 'source-hash'
        root = scene(1, absoluteBoundingBox={'x': 0, 'y': 0, 'width': 320, 'height': 160},
                     fills=[{'type': 'IMAGE', 'imageRef': ref}])
        self.collect('project/JSON/design.json', {'node': root})
        self.collect('project/PNG/design.png', png(pattern((320, 160))))
        self.collect(f'project/images/{ref}.png', png(pattern((2000, 1000))))
        backend = mock.Mock()
        backend.describe.return_value = {'description': 'Макет', 'product_type': 'Баннер',
                                         'visual_assessment': 'Виден заголовок.'}
        def details(path, plan):
            return {'level': 'high', 'evidence': 'Видны мелкие цветные полосы.',
                    'analyzed_regions': plan['regions']}
        backend.inspect_details.side_effect = details
        [report] = figma.analyze_staged(self.staging, model=backend,
                                      model_path=self.root / 'none', cache=self.root / 'cache')
        self.assertEqual(backend.inspect_details.call_count, 2)
        original_calls = [call for call in backend.inspect_details.call_args_list
                          if call.args[1].get('origin') == 'asset']
        self.assertEqual(len(original_calls), 1)
        self.assertEqual(original_calls[0].args[1]['source_size'], [2000, 1000])
        with Image.open(original_calls[0].args[0]) as picture:
            self.assertEqual(picture.size, (2000, 1000))
        self.assertTrue(any(detail.get('origin') == 'asset' for detail in report['visual_details']))
        # Original quality never fabricates extra editable layers or a complexity bonus.
        baseline, _ = figma.scene_metrics([root])
        self.assertEqual(report['complexity_rating']['score'], figma.complexity_assessment(baseline)['score'])
        backend.inspect_details.reset_mock()
        figma.analyze_staged(self.staging, model=backend,
                             model_path=self.root / 'none', cache=self.root / 'cache')
        backend.inspect_details.assert_not_called()


class ScoreTest(unittest.TestCase):
    def score(self, root, details=()):
        metrics, _ = figma.scene_metrics([root])
        return figma.complexity_assessment(metrics, details)

    def test_score_prefix_and_order_for_more_distinct_content(self):
        ratings = [self.score(scene(count)) for count in (1, 6, 24, 100)]
        self.assertEqual([r['score'] for r in ratings], sorted({r['score'] for r in ratings}))
        for rating in ratings:
            self.assertTrue(rating['text'].startswith(f"{rating['score']}/10 — "))
            self.assertTrue(1 <= rating['score'] <= 10)
            self.assertNotIn('наиболее насыщенной', rating['text'])

    def test_more_screens_and_same_labels_do_not_raise_score(self):
        simple = self.score(scene(1))
        repeated = scene(100)
        for item in repeated['children']:
            item['characters'] = 'Same label'
        self.assertEqual(simple['score'], self.score(repeated)['score'])
        screens = []
        for index in range(50):
            screen = scene(1)
            screen['id'] = f'frame-{index}'
            screen['children'][0]['id'] = f'text-{index}'
            screens.append(screen)
        document = {'id': 'document', 'type': 'DOCUMENT', 'children': screens}
        self.assertEqual(simple['score'], self.score(document)['score'])

    def test_bitmap_detail_does_not_make_simple_banner_structurally_complex(self):
        root = scene(1, fills=[{'type': 'IMAGE', 'imageRef': 'photo'}])
        baseline = self.score(root)
        detail = {'status': 'assessed', 'node_id': 'root', 'level': 'high', 'evidence': 'Много деталей.',
                  'analyzed_regions': [{'kind': 'page'}]}
        self.assertEqual(baseline['score'], self.score(root, [detail])['score'])
        detail['origin'] = 'asset'
        self.assertEqual(baseline['score'], self.score(root, [detail])['score'])

    def test_only_matching_editable_composition_gets_visible_detail_points(self):
        root = scene(24)
        baseline = self.score(root)
        detail = {'status': 'assessed', 'node_id': 'root', 'level': 'high',
                  'analyzed_regions': [{'kind': 'page'}]}
        self.assertEqual(self.score(root, [detail])['score'], baseline['score'] + 2)
        detail['node_id'] = 'another-composition'
        self.assertEqual(self.score(root, [detail])['score'], baseline['score'])

    def test_unknown_stays_unscored_and_raster_status_is_only_diagnostic(self):
        flattened = {'id': 'root', 'type': 'RECTANGLE', 'fills': [{'type': 'IMAGE'}]}
        self.assertIsNone(self.score(flattened)['score'])
        metrics, _ = figma.scene_metrics([scene(6)])
        for status in ('too_small', 'out_of_view', 'unknown', 'failed'):
            result = figma.complexity(metrics, [{'status': status}])
            self.assertEqual(result, figma.complexity(metrics))
        observations = [{'visual_assessment': 'Заголовок выделен крупным шрифтом.'}]
        text = figma._visual_assessment(observations, [], {'analyzed_screens': 1, 'total_screens': 1},
                    failed=False, model_unavailable=False,
                    details=[{'status': 'too_small', 'evidence': 'Растровые элементы слишком мелкие.'}])
        self.assertEqual(text, observations[0]['visual_assessment'])

    def test_observation_keeps_visible_facts_without_resolution_asides(self):
        for aside in ('но без мелких деталей', 'но детали фасада не различимы',
                      'но деталей внутри них не видно', 'но нет других мелких деталей'):
            self.assertEqual(figma._detail_evidence('Видны линии и узоры, ' + aside + '.'),
                             'Видны линии и узоры.')
        observation = 'Видны контуры мебели и полосатая обивка кресла.'
        self.assertEqual(figma._detail_evidence(observation), observation)


if __name__ == '__main__':
    unittest.main()
