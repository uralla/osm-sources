import hashlib
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import sources as s
inspect_real = s.inspect


def md(data):
    return hashlib.md5(data).hexdigest()


def inspect(path, expected=None):
    data = path.read_bytes()
    if expected and md(data) != expected:
        raise s.IntegrityError("md5","MD5")
    return dict(md5=md(data), stat=s.fingerprint(path), size=len(data),
                timestamp="2026-12-07T01:00:02Z")


class Cache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pin = self.root / "build"
        self.seed = self.root / "garmin"
        self.seed.write_bytes(b"old")
        self.pause = self.enterContext(patch.object(s,"sleep"))
        self.inspect = self.enterContext(patch.object(s, "inspect", side_effect=inspect))
        self.remote = self.enterContext(patch.object(s, "remote", return_value=md(b"new")))
        self.download = self.enterContext(patch.object(s, "download", side_effect=self.fetch))

    def fetch(self, url, path):
        time.sleep(0.03)
        path.write_bytes(b"new")

    def test_import_offline_and_compare(self):
        s.ensure(self.root, s.RU, seed=self.seed, import_only=True)
        self.remote.assert_not_called()
        self.remote.return_value = md(b"old")
        s.ensure(self.root, s.RU, self.pin)
        self.download.assert_not_called()
        self.assertTrue(self.pin.samefile(self.seed))

    def test_two_projects_one_download(self):
        def run(url):
            return s.ensure(self.root, url)
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(run, [s.RU, s.BASE+"russia/russia-latest.osm.pbf"]))
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.remote.call_count, 3)
        self.assertEqual({r["action"] for r in rows}, {"reused", "downloaded"})

    def test_prior_pin_independent(self):
        s.ensure(self.root, s.RU, self.pin, self.seed, import_only=True)
        s.ensure(self.root, s.RU, self.seed)
        self.assertEqual(self.pin.read_bytes(), b"old")
        self.assertEqual(self.seed.read_bytes(), b"new")

    def test_corrupt_download(self):
        self.remote.return_value = md(b"other")
        with self.assertRaises(ValueError):
            s.ensure(self.root, s.RU, self.pin, self.seed)
        self.assertEqual([c.args[0] for c in self.pause.call_args_list],[300,900,1800])
        self.assertFalse(self.pin.exists())
        self.assertEqual((self.root / "input" / self.name()).read_bytes(), b"old")
        self.assertFalse(list((self.root / "tmp").iterdir()))

    def name(self):
        return "russia-latest.osm.pbf"

    def test_offline(self):
        self.remote.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            s.ensure(self.root, s.RU, self.pin, self.seed)
        self.assertEqual(self.seed.read_bytes(), b"old")
        self.assertEqual(s.read(self.root / "metadata/russia.status")["action"], "error")

    def test_invalid_url(self):
        for url in ["https://example.com/a", s.BASE+"../x-latest.osm.pbf"]:
            with self.assertRaises(ValueError):
                s.canonical(url)

    def test_change_during_download(self):
        self.remote.side_effect = [md(b"old1"), md(b"new"), md(b"new"), md(b"new")]
        def check(delay):
            event = s.read(self.root/"metadata/russia.status")
            self.assertEqual((event["action"],event["reason"],delay),("retry","changed",300))
            self.assertGreater(event["retry_at"],time.time())
            self.assertEqual((self.root/"input"/self.name()).read_bytes(),b"old")
            self.assertFalse(list((self.root/"tmp").iterdir()))
        self.pause.side_effect = check
        s.ensure(self.root,s.RU,self.pin,self.seed)
        self.assertEqual(self.pin.read_bytes(),b"new")
        event = s.read(self.root/"metadata/russia.status")
        self.assertEqual(event["attempt"],2)
        self.assertNotIn("retry_at",event)
        self.assertNotIn("reason",event)

    def test_network_and_permanent(self):
        self.remote.side_effect = [TimeoutError(),s.HTTPError(s.RU,503,"busy",{},None),
                                   md(b"new"),md(b"new")]
        s.ensure(self.root,s.RU)
        self.assertEqual(self.pause.call_count,2)
        self.pause.reset_mock()
        self.remote.side_effect = s.HTTPError(s.RU,404,"missing",{},None)
        with self.assertRaises(s.HTTPError):
            s.ensure(self.root,s.RU)
        self.pause.assert_not_called()

    def test_truncated_before_inspection(self):
        with patch.object(s.subprocess,"check_output") as run:
            with self.assertRaises(s.IntegrityError):
                inspect_real(self.seed,md(b"new"))
            run.assert_not_called()
