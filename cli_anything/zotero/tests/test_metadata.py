import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from cli_anything.zotero.tests._helpers import create_sample_environment
from cli_anything.zotero.zotero_cli import cli


class MetadataTests(unittest.TestCase):
    @patch('cli_anything.zotero.zotero_cli.current_session', side_effect=AssertionError)
    @patch('cli_anything.zotero.zotero_cli.current_runtime', side_effect=AssertionError)
    def test_explicit_snapshot_only(self, runtime, session):
        with tempfile.TemporaryDirectory() as tmp:
            data = create_sample_environment(Path(tmp) / 'sample #1')['data_dir']
            command = ['--json', '--data-dir', str(data), 'item', 'metadata', 'Sample']
            runner = CliRunner()
            result = runner.invoke(cli, command + ['--limit', '1'])
            self.assertEqual(result.exit_code, 0, result.output)
            row, = json.loads(result.output)
            self.assertEqual(row['title'], 'Sample Title')
            self.assertEqual(set(row), {'key', 'typeName', 'title', 'DOI', 'date'})
            self.assertNotEqual(runner.invoke(cli, command[3:]).exit_code, 0)
            (data / 'zotero.sqlite-wal').touch()
            self.assertNotEqual(runner.invoke(cli, command).exit_code, 0)
