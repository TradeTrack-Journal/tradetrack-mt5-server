import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest

from app.collector.storage_compression import allowed_path, candidates, compress_verified


@unittest.skipUnless(os.name == 'nt', 'NTFS native integration')
class CompressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / 'slots/demo-01/bases/Test/history/EURUSD/2025.hcc'
        self.file.parent.mkdir(parents=True)
        self.data = b'quotes-preserved\x00' * 65536
        self.file.write_bytes(self.data)
        os.utime(self.file, (time.time() - 200000,) * 2)

    def test_native_bytes_and_identity_preserved(self):
        before = self.file.stat()
        result = compress_verified(self.file, self.root)
        self.assertEqual(self.file.read_bytes(), self.data)
        self.assertEqual(self.file.stat().st_ino, before.st_ino)
        self.assertEqual(self.file.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(result['sha256'], hashlib.sha256(self.data).hexdigest())
        self.assertLess(result['afterBytes'], result['beforeBytes'])
        self.assertIsNone(compress_verified(self.file, self.root))

    def test_busy_and_recent_are_left_alone(self):
        with self.file.open('rb'):
            with self.assertRaises(OSError):
                compress_verified(self.file, self.root)
        os.utime(self.file, None)
        self.assertEqual(list(candidates(self.root, time.time())), [])
        self.assertIsNone(compress_verified(self.file, self.root))
        self.assertEqual(self.file.read_bytes(), self.data)

    def test_unknown_hardlinks_are_excluded(self):
        os.link(self.file, self.root / 'outside-copy')
        self.assertEqual(list(candidates(self.root, time.time())), [])
        self.assertIsNone(compress_verified(self.file, self.root))

    def test_trade_credentials_unknown_and_escape_paths_forbidden(self):
        for relative in ('slots/demo-01/bases/Test/trades/history.dat',
                         'slots/demo-01/config/accounts.dat',
                         'slots/demo-01/terminal64.exe',
                         'slots/demo-11/bases/Test/history/EURUSD/2025.hcc',
                         'production/agent.json', 'production/current.stdout.log'):
            self.assertFalse(allowed_path(self.root / relative, self.root))
        self.assertFalse(allowed_path(self.root.parent / 'other.hcc', self.root))


if __name__ == '__main__':
    unittest.main()
