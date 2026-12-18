import contextlib
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from token_counter import cli, figma_setup as setup
from token_counter.figma_model import default_model_path, offline


def write_model(folder, *, sharded=False):
    folder.mkdir(parents=True, exist_ok=True)
    for name in ('config.json', 'preprocessor_config.json', 'tokenizer_config.json', 'tokenizer.json'):
        (folder / name).write_text('{"model":{}}' if name == 'tokenizer.json' else '{}', encoding='utf-8')
    names = ['model-00001-of-00002.safetensors', 'model-00002-of-00002.safetensors'] if sharded else ['model.safetensors']
    for name in names:
        header = json.dumps({'weight': {'dtype': 'F32', 'shape': [4], 'data_offsets': [0, 16]}}).encode()
        (folder / name).write_bytes(struct.pack('<Q', len(header)) + header + bytes(16))
    if sharded:
        (folder / 'model.safetensors.index.json').write_text(
            json.dumps({'weight_map': {str(i): name for i, name in enumerate(names)}}), encoding='utf-8')


class ModelReadinessTest(unittest.TestCase):
    def test_config_alone_is_not_an_installed_model(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / 'config.json').write_text('{}')
            self.assertIn('model.safetensors', setup.model_problems(folder))
            self.assertIn('tokenizer.json', setup.model_problems(folder))

    def test_all_shards_must_exist_and_match_their_declared_length(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_model(folder, sharded=True)
            self.assertEqual(setup.model_problems(folder), [])
            shard = folder / 'model-00002-of-00002.safetensors'
            shard.write_bytes(shard.read_bytes()[:-1])
            self.assertEqual(setup.model_problems(folder), [shard.name])
            shard.unlink()
            self.assertEqual(setup.model_problems(folder), [shard.name])

    def test_corrupt_index_is_not_a_ready_model(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_model(folder)
            (folder / 'model.safetensors.index.json').write_text('{"weight_map":{}}')
            self.assertIn('model.safetensors.index.json', setup.model_problems(folder))

    def test_empty_model_environment_uses_cache_instead_of_current_directory(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {
                'TOKEN_COUNTER_FIGMA_MODEL': '', 'TOKEN_COUNTER_CACHE_DIR': temp}):
            self.assertEqual(default_model_path(), Path(temp) / 'models' / 'figma')

    def test_truncated_tokenizer_is_not_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_model(folder)
            (folder / 'tokenizer.json').write_text('{"model":')
            self.assertEqual(setup.model_problems(folder), ['tokenizer.json'])

    def test_bpe_vocabulary_requires_merges(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_model(folder)
            (folder / 'tokenizer.json').unlink()
            (folder / 'vocab.json').write_text('{"word":1}')
            self.assertEqual(setup.model_problems(folder), ['merges.txt'])
            (folder / 'merges.txt').write_text('#version: 0.2\na b')
            self.assertEqual(setup.model_problems(folder), [])

    def test_dependency_versions_are_checked_without_loading_torch(self):
        versions = {'torch': '2.6.0+cpu', 'torchvision': '0.21.0', 'transformers': '5.0.0', 'huggingface-hub': '0.36.2'}
        with mock.patch.object(setup.importlib.metadata, 'version', side_effect=versions.__getitem__), \
             mock.patch.object(setup.importlib.util, 'find_spec', return_value=object()):
            self.assertEqual(setup.missing_dependencies(), ['transformers'])


class AutomaticPreparationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = (Path(self.temp.name) / 'model cache with spaces').resolve()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ, {'TOKEN_COUNTER_FIGMA_MODEL': ''}))
        self.stack.enter_context(mock.patch.object(setup, 'default_model_path', return_value=self.folder))
        self.native = self.stack.enter_context(mock.patch.object(setup, 'prepare_native'))
        self.deps = self.stack.enter_context(mock.patch.object(setup, 'missing_dependencies', return_value=[]))
        self.run = self.stack.enter_context(mock.patch.object(setup, '_run'))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def test_ready_installation_needs_no_pip_or_download_and_works_offline(self):
        write_model(self.folder)
        with offline():
            self.assertEqual(setup.prepare_figma(), self.folder)
        self.run.assert_not_called()

    def test_first_flag_downloads_once_and_reuses_the_model(self):
        self.run.side_effect = lambda *args: write_model(self.folder, sharded=True)
        setup.prepare_figma()
        setup.prepare_figma()
        self.assertEqual(self.run.call_count, 1)
        arguments = self.run.call_args.args
        self.assertEqual(arguments[:2], (sys.executable, '-c'))
        self.assertEqual(arguments[-1], str(self.folder))

    def test_missing_dependencies_are_installed_in_current_interpreter(self):
        write_model(self.folder)
        self.deps.side_effect = [['torch'], []]
        setup.prepare_figma()
        self.assertEqual(self.run.call_args.args[:5], (sys.executable, '-m', 'pip', 'install', '-r'))
        self.assertEqual(self.run.call_count, 1)

    def test_custom_path_is_never_filled_with_default_weights_automatically(self):
        with self.assertRaisesRegex(setup.FigmaSetupError, 'Локальная модель неполна'):
            setup.prepare_figma(self.folder)
        self.run.assert_not_called()

    def test_environment_model_override_also_preserves_custom_choice(self):
        with mock.patch.dict(os.environ, {'TOKEN_COUNTER_FIGMA_MODEL': str(self.folder)}):
            with self.assertRaisesRegex(setup.FigmaSetupError, 'Локальная модель неполна'):
                setup.prepare_figma()
        self.run.assert_not_called()

    def test_explicit_setup_can_download_to_a_chosen_directory(self):
        self.run.side_effect = lambda *args: write_model(self.folder)
        setup.prepare_figma(self.folder, download=True)
        self.assertEqual(self.run.call_count, 1)

    def test_incomplete_download_is_reported_as_incomplete(self):
        with self.assertRaisesRegex(setup.FigmaSetupError, 'Скачивание модели не завершено'):
            setup.prepare_figma()

    def test_filesystem_failure_is_reported_as_preparation_error(self):
        with mock.patch.object(setup, 'model_problems', side_effect=PermissionError('model directory denied')):
            with self.assertRaisesRegex(setup.FigmaSetupError, 'Нет доступа'):
                setup.prepare_figma()
        self.run.assert_not_called()

    def test_preparation_failure_does_not_claim_success(self):
        self.run.side_effect = setup.FigmaSetupError('download interrupted')
        with self.assertRaisesRegex(setup.FigmaSetupError, 'download interrupted'):
            setup.prepare_figma()
        self.native.assert_not_called()


class PreparationCommandTest(unittest.TestCase):
    def test_command_is_an_argument_list_with_telemetry_disabled(self):
        executable = r'C:\Program Files\Python\python.exe'
        with mock.patch.object(setup.subprocess, 'run') as run:
            setup._run(executable, '-m', 'pip', 'install', '-r', 'requirements with spaces.txt')
        args, kwargs = run.call_args
        self.assertEqual(args[0], [executable, '-m', 'pip', 'install', '-r', 'requirements with spaces.txt'])
        self.assertTrue(kwargs['check'])
        self.assertNotIn('shell', kwargs)
        self.assertEqual(kwargs['env']['HF_HUB_DISABLE_TELEMETRY'], '1')
        self.assertEqual(kwargs['env']['HF_HUB_DISABLE_IMPLICIT_TOKEN'], '1')

    def test_failed_install_has_an_actionable_retry_message(self):
        with mock.patch.object(setup.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['pip'])):
            with self.assertRaisesRegex(setup.FigmaSetupError, 'повторите запуск с --figma'):
                setup._run('python', '-m', 'pip')

    def test_download_only_fetches_public_weights_and_repairs_a_truncated_shard(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_model(folder, sharded=True)
            shard = folder / 'model-00002-of-00002.safetensors'
            shard.write_bytes(shard.read_bytes()[:-3])
            hub = mock.Mock()
            hub.hf_hub_download.side_effect = lambda *args, **kwargs: write_model(folder, sharded=True)
            with mock.patch.dict(sys.modules, {'huggingface_hub': hub}):
                setup.download_model(folder)
            hub.hf_hub_download.assert_called_once_with(setup.MODEL_ID, filename=shard.name,
                                                       local_dir=str(folder), force_download=True, token=False)
            self.assertEqual(hub.snapshot_download.call_args.args, (setup.MODEL_ID,))
            self.assertFalse(hub.snapshot_download.call_args.kwargs['token'])
            self.assertEqual(setup.model_problems(folder), [])

    def test_partial_native_installation_is_repaired_and_ready_installation_is_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tool = root / 'tools' / 'figma'
            manifest = tool / 'node_modules' / '@grida' / 'refig' / 'package.json'
            manifest.parent.mkdir(parents=True)
            manifest.write_text('{"version":"0.0.7","dependencies":{"@grida/canvas-wasm":"1.0"}}')
            (tool / 'package.json').write_text('{"dependencies":{"@grida/refig":"0.0.7"}}')
            (tool / 'render.mjs').write_text('// adapter')
            with mock.patch.object(setup, 'ROOT', root), \
                 mock.patch.object(setup.shutil, 'which', side_effect=lambda name: name), \
                 mock.patch.object(setup.subprocess, 'run', return_value=mock.Mock(stdout='v22.1.0')), \
                 mock.patch.object(setup, '_run') as install, contextlib.redirect_stderr(io.StringIO()):
                setup.prepare_native()
                install.assert_called_once()
                renderer = manifest.parent / 'dist' / 'index.mjs'
                renderer.parent.mkdir()
                renderer.write_text('export const ready = true;')
                canvas = tool / 'node_modules' / '@grida' / 'canvas-wasm'
                (canvas / 'dist').mkdir(parents=True)
                (canvas / 'package.json').write_text('{"version":"1.0"}')
                for name in ('grida_canvas_wasm.wasm', 'grida-canvas-wasm.js', 'index.js'):
                    (canvas / 'dist' / name).write_bytes(b'ready')
                install.reset_mock()
                with offline():
                    setup.prepare_native()
                install.assert_not_called()

    def test_explicit_setup_resolves_model_directory_in_callers_directory(self):
        from tools import setup as commands
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            fake_python = root / 'python'
            fake_python.touch()
            previous = Path.cwd()
            try:
                os.chdir(root)
                with mock.patch.object(commands, 'PYTHON', fake_python), \
                     mock.patch.object(commands, 'run') as run, \
                     mock.patch.object(sys, 'argv', ['setup.py', 'figma', '--model-dir', 'weights']):
                    self.assertEqual(commands.main(), 0)
                self.assertEqual(run.call_args.args[-1], str(root / 'weights'))
            finally:
                os.chdir(previous)

    def test_native_install_handles_windows_command_paths(self):
        npm, node = r'C:\Program Files\nodejs\npm.cmd', r'C:\Program Files\nodejs\node.exe'
        with mock.patch.object(setup.shutil, 'which', side_effect=[npm, node]), \
             mock.patch.object(setup.subprocess, 'run', return_value=mock.Mock(stdout='v22.1.0\n')), \
             mock.patch.object(setup, '_run') as run, contextlib.redirect_stderr(io.StringIO()):
            setup.prepare_native(required=True)
        self.assertEqual(run.call_args.args[:2], (npm, 'ci'))
        self.assertIn('--ignore-scripts', run.call_args.args)


class CliPreparationTest(unittest.TestCase):
    def test_normal_count_does_not_prepare_optional_tools(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(cli.tokens, 'encoding'), \
             mock.patch.object(cli, '_run', return_value=0), mock.patch.object(setup, 'prepare_figma') as prepare:
            self.assertEqual(cli.main(['--path', temp, '--no-languages']), 0)
        prepare.assert_not_called()

    def test_figma_prepares_before_scanning(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(cli.tokens, 'encoding'), \
             mock.patch.object(setup, 'prepare_figma', side_effect=lambda path: calls.append('prepare')), \
             mock.patch.object(cli, '_run', side_effect=lambda *args: calls.append('scan') or 0):
            self.assertEqual(cli.main(['--path', temp, '--no-languages', '--figma']), 0)
        self.assertEqual(calls, ['prepare', 'scan'])

    def test_prepared_absolute_model_path_is_forwarded_to_analysis(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(cli.tokens, 'encoding'), \
             mock.patch.object(setup, 'prepare_figma', return_value=Path(temp) / 'model'), \
             mock.patch.object(cli, '_run', return_value=0) as scan:
            self.assertEqual(cli.main(['--path', temp, '--no-languages', '--figma']), 0)
            self.assertEqual(scan.call_args.args[0].figma_model, Path(temp) / 'model')

    def test_failed_preparation_preserves_token_report(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(cli.tokens, 'encoding'), \
             mock.patch.object(setup, 'prepare_figma', side_effect=setup.FigmaSetupError('network unavailable')), \
             mock.patch.object(cli, '_run', return_value=0) as scan, contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(cli.main(['--path', temp, '--no-languages', '--figma']), 0)
        scan.assert_called_once()
        self.assertIn('network unavailable', log.getvalue())
        self.assertIn('отмечен в отчёте', log.getvalue())


if __name__ == '__main__':
    unittest.main()
