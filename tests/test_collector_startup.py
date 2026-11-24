from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from blackbox.collector import main


class CollectorStartupTest(unittest.TestCase):
    def test_missing_or_invalid_accounts_has_short_startup_error(self):
        with TemporaryDirectory(prefix="bb-accounts-") as directory:
            path = Path(directory) / "accounts.json"
            argv = ["collector", "--data-dir", directory]
            malformed = json.dumps({"key": "00" * 32, "users": []})
            for content, message in ((None, "尚未初始化演示账号"), (malformed, "账号配置格式无效")):
                with self.subTest(message=message):
                    if content is not None:
                        path.write_text(content, encoding="utf-8")
                    output = StringIO()
                    with (patch("sys.argv", argv), patch("blackbox.collector.os", SimpleNamespace(name="posix")),
                          redirect_stderr(output), self.assertRaises(SystemExit) as error):
                        main()
                    self.assertEqual(error.exception.code, 1)
                    self.assertIn(message, output.getvalue())
                    self.assertNotIn("Traceback", output.getvalue())
