import http.client
import json
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

from token_counter import figma
from token_counter.figma_model import LocalVisionModel, offline


class VisualDescriptionTest(unittest.TestCase):
    def test_text_context_keeps_declared_color_and_skips_mixed_hidden_and_invalid_styles(self):
        def text(identifier, **extra):
            return {'id': identifier, 'type': 'TEXT', 'characters': identifier,
                    'style': {'fontSize': 32},
                    'fills': [{'type': 'SOLID', 'color': {'r': 1, 'g': 1, 'b': 1}}], **extra}
        root = {'id': 'root', 'type': 'FRAME', 'children': [
            text('Заголовок'), text('hidden', visible=False), text('invalid', fills=None),
            text('mixed', characterStyleOverrides=[0, 1]),
            text('transparent', opacity=0.5), text('bad-size', style={'fontSize': float('nan')})]}
        styles = figma._screen_context(root)['declared_text_styles']
        self.assertEqual(styles, [{'text': 'Заголовок', 'font_size': 32, 'fill': '#ffffff'}])

    def test_full_overview_and_native_pixel_crops_reach_same_inference(self):
        with tempfile.TemporaryDirectory() as tmp, offline():
            root = Path(tmp)
            image = root / 'layout.png'
            picture = Image.new('RGB', (240, 3000), 'white')
            draw = ImageDraw.Draw(picture)
            for y in range(0, 3000, 20):
                draw.line((0, y, 239, y), fill='red')
            picture.save(image)
            regions = [{'kind': 'page', 'box': [0, y, 240, y + 768]} for y in (0, 1000, 2232)]
            backend = LocalVisionModel(root / 'missing-model')
            response = {'product_type': 'Лендинг', 'description': 'Страница продукта.',
                        'visual_assessment': 'Внизу белой панели расположена красная кнопка.'}
            with mock.patch.object(backend, 'load'), \
                    mock.patch.object(backend, '_generate', return_value=json.dumps(response)) as generate:
                self.assertEqual(backend.describe(image, {'visual_regions': regions}), response)
            pictures = generate.call_args.args[0]
            self.assertEqual(len(pictures), 4)
            self.assertEqual(max(pictures[0].size), 1536)
            for crop, region in zip(pictures[1:], regions):
                self.assertEqual(crop.size, (240, 768))
                self.assertEqual(crop.tobytes(), picture.crop(region['box']).tobytes())
            self.assertEqual(generate.call_args.kwargs['pixel_size'],
                             {'shortest_edge': 1024, 'longest_edge': 1536 * 1536})

    def test_product_label_is_direct_and_unknown_does_not_hide_description(self):
        for label in ('иллюстрация', 'Вероятно, иллюстрация', 'Предположительно иллюстрация'):
            self.assertEqual(figma._product([{'product_type': label, 'description': 'Рука с часами.'}]),
                             'Иллюстрация. Рука с часами.')
        self.assertEqual(figma._product([{'product_type': 'неизвестно', 'description': 'Группа элементов.'}]),
                         'Группа элементов.')
        self.assertEqual(figma._product([
            {'product_type': 'Лендинг', 'description': 'Лендинг сервиса доставки.'},
            {'product_type': 'лендинг', 'description': 'Лендинг с формой заказа.'}]),
            'Лендинг сервиса доставки. Лендинг с формой заказа.')

    def test_crop_evidence_is_fallback_when_description_is_unavailable(self):
        details = [{'level': 'high', 'evidence': 'Тонкие контуры лепестков.', 'origin': 'asset'}]
        coverage = {'total_screens': 1, 'analyzed_screens': 0}
        text = figma._visual_assessment([], [], coverage, failed=True, model_unavailable=False, details=details)
        self.assertIn('Исходная графика: Тонкие контуры лепестков.', text)

    def test_description_includes_third_layout_when_all_layouts_were_analyzed(self):
        observations = [
            {'visual_assessment': 'Слева расположен список папок с синими иконками.'},
            {'visual_assessment': 'В центре таблица заказов с зелёными отметками статуса.'},
            {'visual_assessment': 'Внизу карточка товара с фотографией красного стула.'},
        ]
        text = figma._visual_assessment(
            observations, [], {'total_screens': 3, 'analyzed_screens': 3},
            failed=False, model_unavailable=False)
        self.assertEqual(text, ' '.join(item['visual_assessment'] for item in observations))


class OfflineGuardTest(unittest.TestCase):
    def test_existing_connected_socket_cannot_send_and_is_restored(self):
        sender, receiver = socket.socketpair()
        try:
            with offline():
                for method, args in ((sender.send, (b'private',)), (sender.sendall, (b'private',))):
                    with self.subTest(method=method.__name__), self.assertRaisesRegex(RuntimeError, 'Network access'):
                        method(*args)
            sender.sendall(b'local')
            self.assertEqual(receiver.recv(5), b'local')
        finally:
            sender.close()
            receiver.close()

    def test_preimported_hub_settings_are_offline_and_restored(self):
        constants = types.ModuleType('huggingface_hub.constants')
        constants.HF_HUB_OFFLINE = False
        constants.HF_HUB_DISABLE_TELEMETRY = False
        hub = types.ModuleType('transformers.utils.hub')
        hub._is_offline_mode = False
        with mock.patch.dict(sys.modules, {'huggingface_hub.constants': constants, 'transformers.utils.hub': hub}):
            with offline():
                self.assertTrue(constants.HF_HUB_OFFLINE)
                self.assertTrue(constants.HF_HUB_DISABLE_TELEMETRY)
                self.assertTrue(hub._is_offline_mode)
            self.assertFalse(constants.HF_HUB_OFFLINE)
            self.assertFalse(constants.HF_HUB_DISABLE_TELEMETRY)
            self.assertFalse(hub._is_offline_mode)

    def test_existing_http_transport_is_blocked_before_request(self):
        connection = http.client.HTTPConnection('localhost')
        with offline(), self.assertRaisesRegex(RuntimeError, 'Network access'):
            connection.request('POST', '/private', body=b'private')


if __name__ == '__main__':
    unittest.main()
