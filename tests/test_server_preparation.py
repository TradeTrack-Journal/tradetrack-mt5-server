from pathlib import Path
from contextlib import nullcontext
from hashlib import sha256
import tempfile
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app.collector.server_builder import validate_builder
from app.collector.server_preparation import ServerPreparation
from app.collector.windows_inventory import InventoryError
from scripts.supervise_production import configured_builders


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.builder = self.root / '6231' / 'server-builder' / 'terminal64.exe'
        self.builder.parent.joinpath('config').mkdir(parents=True)
        self.data = b'verified-public-catalogue'
        self.builder.parent.joinpath('config/servers.dat').write_bytes(self.data)
        self.preparation = object.__new__(ServerPreparation)
        self.preparation.builder = self.builder
        self.preparation.builders = [self.builder]
        self.preparation.native = MagicMock()
        self.preparation.native.find_process.return_value = (123, 'identity')
        self.preparation.native.process_identity.return_value = 'identity'
        self.preparation.native.terminal_build.return_value = 6231
        self.preparation.native.inventory_lock.side_effect = lambda _: nullcontext()
        self.preparation.native.search.return_value = {'state': 'PRESENT'}
        self.names = ['Keep-Manual', 'Example-Demo']
        self.preparation.native.visible_servers.return_value = self.names
        self.preparation.retry_at = {}
        self.worker = self.make_worker('demo-01', 6231)

    def make_worker(self, name, build):
        native = MagicMock()
        native.terminal_build.return_value = build
        return SimpleNamespace(client=MagicMock(), windows=native,
            slot={'id': name, 'executablePath': str(self.root / 'slots' / name / 'terminal64.exe')},
            inspected_at=time.monotonic(), catalog_hash='old-hash',
            inventory=SimpleNamespace(last_snapshots={name: {
                'serverNames': ['Keep-Manual'], 'status': 'STARTING',
                'verificationMethod': 'login_dialog', 'processIdentity': 'identity', 'catalogHash': 'old-hash'}},
                sessions={name: {'generation': 'generation', 'processIdentity': 'identity'}}))

    def requests(self, company='Example Ltd'):
        self.worker.client.call.return_value = {'preparationRequests': [{'company': company, 'serverName': 'Example-Demo'}]}

    def test_rejects_collection_slot_as_builder(self):
        with self.assertRaisesRegex(InventoryError, 'DEDICATED_BUILDER_REQUIRED'):
            validate_builder('slots/demo-01/terminal64.exe', 'Example', 'Example-Demo')

    def test_rejects_control_characters(self):
        with self.assertRaisesRegex(InventoryError, 'INVALID_DISCOVERY_REQUEST'):
            validate_builder(self.builder, 'Example\nInjected', 'Example-Demo')

    def test_supervisor_passes_both_configured_builders(self):
        other = self.root / '6246' / 'server-builder' / 'terminal64.exe'
        (self.root / 'server-builders.json').write_text(json.dumps([str(self.builder), str(other)]))
        self.assertEqual(configured_builders(self.root), [str(self.builder.resolve()), str(other.resolve())])
        (self.root / 'server-builders.json').write_text(json.dumps(['slots/demo-01/terminal64.exe']))
        with self.assertRaisesRegex(RuntimeError, 'INVALID_BUILDER_CONFIG'):
            configured_builders(self.root)

    def test_failed_inventory_is_unknown_and_cannot_trigger_discovery(self):
        self.worker.inventory.last_snapshots['demo-01']['status'] = 'ERROR'
        self.assertIsNone(self.preparation.once([self.worker]))
        self.worker.client.call.assert_not_called()

    def test_no_discovery_when_every_idle_slot_has_server(self):
        self.requests()
        self.worker.inventory.last_snapshots['demo-01']['serverNames'].append('Example-Demo')
        self.assertIsNone(self.preparation.once([self.worker]))
        self.preparation.native.search.assert_not_called()

    def test_not_found_is_retried_and_never_installs_or_cancels_connections(self):
        self.requests()
        self.preparation.native.search.return_value = {'state': 'SERVER_NOT_FOUND'}
        with patch('app.collector.catalogue_sync.install_catalogue') as install:
            self.assertEqual(self.preparation.once([self.worker])['state'], 'SERVER_NOT_FOUND')
            self.assertIsNone(self.preparation.once([self.worker]))
        install.assert_not_called()
        self.worker.client.call.assert_called_with('/config')
        self.assertEqual(self.preparation.native.search.call_count, 2)

    def test_startup_is_not_cached_as_a_five_minute_failure(self):
        self.requests()
        self.preparation.native.search.side_effect = InventoryError('DISCOVERY_UI_BUSY_0_0')
        self.assertEqual(self.preparation.once([self.worker])['state'], 'BUILDER_STARTING')
        self.assertEqual(self.preparation.once([self.worker])['state'], 'BUILDER_STARTING')
        self.assertEqual(self.preparation.native.search.call_count, 2)

    def test_manual_servers_cannot_be_removed(self):
        self.requests()
        self.preparation.native.visible_servers.return_value = ['Example-Demo']
        with patch('app.collector.catalogue_sync.install_catalogue') as install:
            with self.assertRaisesRegex(InventoryError, 'BUILDER_CATALOG_INCOMPLETE'):
                self.preparation.once([self.worker])
        install.assert_not_called()

    def test_one_verified_same_build_slot_uses_common_fenced_installer(self):
        self.requests()
        second = self.make_worker('demo-02', 6231)
        with patch('app.collector.catalogue_sync.install_catalogue', return_value={'state': 'PENDING'}) as install:
            result = self.preparation.once([self.worker, second])
        self.assertEqual(result['serverName'], 'Example-Demo')
        install.assert_called_once_with(self.worker, self.data, set(self.names), 6231)

    def test_changed_public_catalogue_cannot_be_installed(self):
        self.requests()
        with patch('app.collector.server_preparation.catalogue_fingerprint', return_value='wrong-hash'), \
                patch('app.collector.catalogue_sync.install_catalogue') as install:
            with self.assertRaisesRegex(InventoryError, 'CATALOGUE_CHANGED'):
                self.preparation.once([self.worker])
        install.assert_not_called()

    def test_mixed_builds_get_separate_builders_and_no_cross_build_install(self):
        self.requests()
        other = self.root / '6246' / 'server-builder' / 'terminal64.exe'
        other.parent.joinpath('config').mkdir(parents=True)
        other.parent.joinpath('config/servers.dat').write_bytes(self.data)
        self.preparation.builders.append(other)
        self.preparation.native.terminal_build.side_effect = lambda exe: 6246 if '6246' in exe else 6231
        second = self.make_worker('demo-02', 6246)
        with patch('app.collector.catalogue_sync.install_catalogue', return_value={'state': 'PENDING'}) as install:
            self.preparation.once([self.worker, second])
            self.worker.inventory.last_snapshots['demo-01']['serverNames'].append('Example-Demo')
            self.preparation.once([self.worker, second])
        self.assertEqual([call.args[3] for call in install.call_args_list], [6231, 6246])
        self.assertIs(install.call_args_list[1].args[0], second)


if __name__ == '__main__':
    unittest.main()
