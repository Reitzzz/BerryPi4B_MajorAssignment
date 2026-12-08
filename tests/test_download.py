from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import FileResponse

from blackbox.accounts import Accounts, ROLES, create_accounts
from blackbox.dashboard import COOKIE, download_evidence
from blackbox.evidence import SCHEMA
from blackbox.storage import trip_path


class EvidenceDownloadTest(unittest.TestCase):
    def test_session_release_state_and_offline_compatibility(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, BLACKBOX_DATA_DIR=directory):
            data_dir = Path(directory)
            passwords = {actor: uuid4().hex for actor in ROLES}
            create_accounts(data_dir, passwords)
            accounts = Accounts.load(data_dir)
            valid = accounts.login("visitor", passwords["visitor"])
            with patch("blackbox.accounts.time", return_value=0):
                expired = accounts.login("visitor", passwords["visitor"])
            trip_id = f"TR-{uuid4().hex}"
            path = trip_path(data_dir, trip_id)
            path.parent.mkdir(parents=True)

            def response(token, ident=trip_id):
                headers = [(b"cookie", f"{COOKIE}={token}".encode())] if token else []
                return download_evidence(Request({"type": "http", "headers": headers,
                                                  "path_params": {"trip_id": ident}}))

            for token in (None, expired, "invalid"):
                self.assertEqual(response(token).status_code, 401)
            self.assertEqual(response(valid, "../other").status_code, 404)
            self.assertEqual(response(valid).status_code, 404)
            archive = path.parent / "evidence.zip"
            archive.touch()
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO trip(id,name) VALUES (?,?)", (trip_id, "历史行程"))
            self.assertIsInstance(response(valid), FileResponse)
            with closing(sqlite3.connect(path)) as db:
                db.execute("ALTER TABLE trip ADD COLUMN status TEXT")
                for status in ("RUNNING", "INTERRUPTED", "COMPLETED"):
                    db.execute("UPDATE trip SET status=?", (status,))
                    db.commit()
                    result = response(valid)
                    self.assertEqual(result.status_code, 200 if status == "COMPLETED" else 404)
            self.assertEqual(result.path, archive)
            self.assertIn("no-store", result.headers["cache-control"])

    def test_unreadable_accounts_file_reports_service_unavailable(self):
        # 账号文件缺失或损坏不是鉴权结论，下载路由要给出可重试的状态而不是 500。
        with TemporaryDirectory() as directory, patch.dict(os.environ, BLACKBOX_DATA_DIR=directory):
            request = Request({"type": "http", "headers": [], "path_params": {"trip_id": "TR-x"}})
            with patch("blackbox.dashboard.load_accounts", side_effect=ValueError("账号文件损坏")):
                self.assertEqual(download_evidence(request).status_code, 503)
            with patch("blackbox.dashboard.load_accounts", side_effect=OSError("不可读")):
                self.assertEqual(download_evidence(request).status_code, 503)
