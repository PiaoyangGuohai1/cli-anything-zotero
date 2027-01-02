import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from cli_anything.zotero.tests._helpers import create_sample_environment
from cli_anything.zotero.utils import zotero_sqlite
from cli_anything.zotero.zotero_cli import cli


def _populate_item_date(sqlite_path: Path, item_id: int, date_value: str) -> None:
    conn = sqlite3.connect(sqlite_path)
    try:
        conn.execute("INSERT INTO fields VALUES (99, 'date', 0)")
        conn.execute("INSERT INTO itemDataValues VALUES (99, ?)", (date_value,))
        conn.execute("INSERT INTO itemData VALUES (?, 99, 99)", (item_id,))
        conn.commit()
    finally:
        conn.close()


def _resolve_alias_command(alias: str) -> list[str]:
    found = shutil.which(alias)
    if found:
        return [found]
    scripts_dir = Path(sysconfig.get_path("scripts"))
    for candidate in (scripts_dir / f"{alias}.exe", scripts_dir / alias):
        if candidate.exists():
            return [str(candidate)]
    raise AssertionError(f"Registered CLI alias executable not found: {alias}")


class MetadataTests(unittest.TestCase):
    @patch('cli_anything.zotero.zotero_cli.current_bridge', side_effect=AssertionError)
    @patch('cli_anything.zotero.zotero_cli.current_session', side_effect=AssertionError)
    @patch('cli_anything.zotero.zotero_cli.current_runtime', side_effect=AssertionError)
    def test_explicit_snapshot_only_and_exact_five_fields(self, runtime, session, bridge):
        with tempfile.TemporaryDirectory() as tmp:
            env = create_sample_environment(Path(tmp) / 'sample #1')
            data = env['data_dir']
            _populate_item_date(env['sqlite_path'], 1, '2026-01-15')
            state_dir = Path(tmp) / 'untouched-session-state'
            command = ['--json', '--data-dir', str(data), 'item', 'metadata', 'Sample']
            runner = CliRunner()
            with patch.dict(os.environ, {'CLI_ANYTHING_ZOTERO_STATE_DIR': str(state_dir)}, clear=False):
                real_connect = sqlite3.connect
                with patch('cli_anything.zotero.utils.zotero_sqlite.sqlite3.connect', wraps=real_connect) as connect_spy:
                    result = runner.invoke(cli, command + ['--limit', '10'])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertFalse(state_dir.exists(), 'item metadata must not create or touch session state')
            self.assertEqual(connect_spy.call_count, 1, 'standalone snapshot metadata query should open SQLite once')
            rows = json.loads(result.output)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(set(row.keys()), {'key', 'typeName', 'title', 'DOI', 'date'})
            self.assertEqual(
                row,
                {
                    'key': 'REG12345',
                    'typeName': 'journalArticle',
                    'title': 'Sample Title',
                    'DOI': '10.1000/sample',
                    'date': '2026-01-15',
                },
            )
            # Without --data-dir fails cleanly without falling back to active profile/session
            self.assertNotEqual(runner.invoke(cli, command[3:]).exit_code, 0)

    @patch('cli_anything.zotero.zotero_cli.current_session', side_effect=AssertionError)
    @patch('cli_anything.zotero.zotero_cli.current_runtime', side_effect=AssertionError)
    def test_rejects_wal_and_journal_sidecars(self, runtime, session):
        with tempfile.TemporaryDirectory() as tmp:
            data = create_sample_environment(Path(tmp) / 'sidecar-check')['data_dir']
            command = ['--json', '--data-dir', str(data), 'item', 'metadata', 'Sample']
            runner = CliRunner()

            wal = data / 'zotero.sqlite-wal'
            wal.touch()
            res_wal = runner.invoke(cli, command)
            self.assertNotEqual(res_wal.exit_code, 0)
            self.assertIn('without journals', res_wal.output)
            wal.unlink()

            journal = data / 'zotero.sqlite-journal'
            journal.touch()
            res_journal = runner.invoke(cli, command)
            self.assertNotEqual(res_journal.exit_code, 0)
            self.assertIn('without journals', res_journal.output)
            journal.unlink()

            if os.name != 'nt':
                journal.symlink_to(Path(tmp) / 'nonexistent-journal')
                res_journal_link = runner.invoke(cli, command)
                self.assertNotEqual(res_journal_link.exit_code, 0)
                journal.unlink()

    @unittest.skipIf(os.name == 'nt', 'POSIX symlinks')
    @patch('cli_anything.zotero.zotero_cli.current_session', side_effect=AssertionError)
    @patch('cli_anything.zotero.zotero_cli.current_runtime', side_effect=AssertionError)
    def test_rejects_db_and_parent_directory_symlinks(self, runtime, session):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_data = create_sample_environment(base / 'real')['data_dir']
            runner = CliRunner()

            # Parent directory symlink
            linked_dir = base / 'linked-data-dir'
            linked_dir.symlink_to(real_data)
            res_dir_link = runner.invoke(
                cli,
                ['--json', '--data-dir', str(linked_dir), 'item', 'metadata', 'Sample'],
            )
            self.assertNotEqual(res_dir_link.exit_code, 0)
            self.assertIn('standalone SQLite snapshot', res_dir_link.output)

            # Database file symlink inside a real directory
            db_link_dir = base / 'dir-with-db-symlink'
            db_link_dir.mkdir()
            (db_link_dir / 'zotero.sqlite').symlink_to(real_data / 'zotero.sqlite')
            res_db_link = runner.invoke(
                cli,
                ['--json', '--data-dir', str(db_link_dir), 'item', 'metadata', 'Sample'],
            )
            self.assertNotEqual(res_db_link.exit_code, 0)
            self.assertIn('standalone SQLite snapshot', res_db_link.output)

    def test_both_registered_cli_aliases_work_without_session(self):
        eps = {
            ep.name: ep.value
            for ep in importlib.metadata.entry_points(group='console_scripts')
            if ep.name in {'cli-anything-zotero', 'zotero-cli'}
        }
        self.assertEqual(
            eps,
            {
                'cli-anything-zotero': 'cli_anything.zotero.zotero_cli:entrypoint',
                'zotero-cli': 'cli_anything.zotero.zotero_cli:entrypoint',
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            env_paths = create_sample_environment(Path(tmp) / 'alias-snap')
            _populate_item_date(env_paths['sqlite_path'], 1, '2026-02-01')
            data = env_paths['data_dir']
            for alias in ('cli-anything-zotero', 'zotero-cli'):
                state_dir = Path(tmp) / f'state-{alias}'
                sub_env = os.environ.copy()
                sub_env['CLI_ANYTHING_ZOTERO_STATE_DIR'] = str(state_dir)
                sub_env.pop('ZOTERO_DATA_DIR', None)
                sub_env.pop('ZOTERO_PROFILE_DIR', None)
                cmd = _resolve_alias_command(alias) + [
                    '--json',
                    '--data-dir',
                    str(data),
                    'item',
                    'metadata',
                    '--limit',
                    '5',
                    '--',
                    'Sample',
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, env=sub_env)
                self.assertEqual(proc.returncode, 0, f'{alias} failed: {proc.stderr or proc.stdout}')
                self.assertFalse(state_dir.exists(), f'{alias} must not create session state dir')
                rows = json.loads(proc.stdout)
                self.assertEqual(
                    rows,
                    [
                        {
                            'key': 'REG12345',
                            'typeName': 'journalArticle',
                            'title': 'Sample Title',
                            'DOI': '10.1000/sample',
                            'date': '2026-02-01',
                        }
                    ],
                )

