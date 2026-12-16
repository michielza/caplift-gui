"""Regression test for Windows builds with no standard streams."""
import sys
import types
import unittest
from unittest.mock import patch

import main as entry_point


class WindowedStartupTests(unittest.TestCase):
    def test_startup_dependency_can_write_to_missing_streams(self):
        fake_config = types.ModuleType("caplift_ui.config")
        fake_config.load_config = lambda **kwargs: object()
        fake_app = types.ModuleType("caplift_ui.ui.app")

        class App:
            def __init__(self, config, startup_warnings):
                sys.stdout.write("startup output")
                sys.stderr.write("startup warning")

            def mainloop(self):
                pass

        fake_app.App = App
        with patch.dict(sys.modules, {fake_config.__name__: fake_config, fake_app.__name__: fake_app}):
            with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
                with patch.object(entry_point, "_fatal", side_effect=AssertionError("startup failed")):
                    try:
                        self.assertEqual(entry_point.main(), 0)
                    finally:
                        for stream in (sys.stdout, sys.stderr):
                            if stream is not None:
                                stream.close()
