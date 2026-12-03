import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import bridge
import bridge_snapshot
from agent_bridge import server, snapshot, store


class DataDirectoryTests(unittest.TestCase):
    def test_cli_defaults_require_an_existing_database(self):
        with tempfile.TemporaryDirectory() as temp:
            install = Path(temp).resolve()
            with patch.object(store, "__file__", str(install / "agent_bridge" / "store.py")):
                for main, args in [(bridge.main, []), (bridge_snapshot.main, ["verify", "example"])]:
                    with self.subTest(main=main.__module__), patch.object(sys, "argv", ["bridge", *args]):
                        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
                            main()
                        self.assertEqual(exit.exception.code, 2)
                self.assertFalse((install / "data").exists())
                existing = install / "data"
                store.Store(existing)
                explicit = install / "chosen"
                for args, expected in [([], existing), (["--data-dir", str(explicit)], explicit)]:
                    with patch.object(sys, "argv", ["bridge", *args]), patch.object(server, "Bridge") as start:
                        with patch.object(server, "build_server"):
                            bridge.main()
                        start.assert_called_once_with(expected, source_roots=None)
                    with patch.object(sys, "argv", ["snapshot", *args, "verify", "example"]):
                        with patch.object(snapshot, "verify", return_value={}) as verify:
                            with contextlib.redirect_stdout(io.StringIO()):
                                bridge_snapshot.main()
                            verify.assert_called_once_with(expected, "example")
