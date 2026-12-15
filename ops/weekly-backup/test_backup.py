import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import backup

class Response(io.BytesIO):
    def __init__(self, code, headers=None, data=b""):
        super().__init__(data)
        self.code = code
        self.headers = headers or {}

class BackupTests(unittest.TestCase):
    def test_opt_in_required(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "BACKUP_NOT_ENABLED"):
                backup.main()

    def test_database_url_is_parsed_without_cli_secrets(self):
        with patch.dict(os.environ, {"PGHOST": "wrong", "PGSERVICE": "wrong"}, clear=True):
            env = backup.database_env("postgresql://postgres:p%40ss@postgres.railway.internal:5432/railway?sslmode=require")
        self.assertEqual(env["PGHOST"], "postgres.railway.internal")
        self.assertEqual(env["PGPASSWORD"], "p@ss")
        self.assertEqual(env["PGDATABASE"], "railway")
        self.assertEqual(env["PGSSLMODE"], "require")
        self.assertNotIn("PGSERVICE", env)
        for bad in ("http://host/db", "postgresql://u:p@host/db?options=bad",
                    "postgresql://u:p@host/db?sslmode=invalid"):
            with self.assertRaises(RuntimeError):
                backup.database_env(bad)

    def test_oauth_failure_is_stage_specific(self):
        with patch.dict(os.environ, {"GOOGLE_CLIENT_ID":"ci-client","GOOGLE_CLIENT_SECRET":"ci-secret"}, clear=True):
            with patch.object(backup, "connected_refresh_token", return_value="ci-token"), patch.object(backup, "request", side_effect=RuntimeError("HTTP_400")):
                with self.assertRaisesRegex(RuntimeError, "OAUTH_HTTP_400"):
                    backup.get_token()

    def test_unresolved_reference_is_rejected(self):
        with patch.dict(os.environ, {"GOOGLE_CLIENT_ID":"${{service.GOOGLE_CLIENT_ID}}"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "MISSING_OR_UNRESOLVED_GOOGLE_CLIENT_ID"):
                backup.required("GOOGLE_CLIENT_ID")

    def test_upload_endpoint(self):
        valid = "https://www.googleapis.com/upload/drive/v3/files?upload_id=abc"
        self.assertEqual(backup.validate_session(valid), valid)
        for bad in ["http://www.googleapis.com/upload", "https://evil.example/upload",
                    "https://www.googleapis.com.evil.example/upload",
                    "https://user@www.googleapis.com/upload"]:
            with self.assertRaises(RuntimeError):
                backup.validate_session(bad)

    def test_sha(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "archive.age"
            p.write_bytes(b"hello")
            self.assertEqual(backup.sha256(p), hashlib.sha256(b"hello").hexdigest())

    def test_upload_chunks_and_ranges(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "archive.age"
            p.write_bytes(b"abcdefghij")
            responses = [
                Response(200, {"Location": "https://www.googleapis.com/upload?upload_id=test"}),
                Response(308, {"Range": "bytes=0-3"}),
                Response(308, {"Range": "bytes=0-7"}),
                Response(200, data=b'{"id":"abc"}'),
            ]
            with patch.object(backup, "CHUNK", 4), patch.object(backup, "request", side_effect=responses) as req:
                self.assertEqual(backup.upload(p, "folder", "token", backup.sha256(p)), "abc")
                self.assertEqual([call.args[2]["Content-Range"] for call in req.call_args_list[1:]],
                                 ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"])

    def test_wrong_offset_fails(self):
        with self.assertRaisesRegex(RuntimeError, "UPLOAD_OFFSET_MISMATCH"):
            backup.verify_resume({"Range": "bytes=0-2"}, 3)

    def test_probe_does_not_dump_database(self):
        env = {"WEEKLY_BACKUP_ENABLED":"true","BACKUP_MODE":"PROBE","BACKUP_AGE_RECIPIENT":"age1test","DATABASE_URL":"postgresql://u:p@host/db"}
        with patch.dict(os.environ,env,clear=True), patch.object(backup,"get_token",return_value="token"), patch.object(backup,"provision_folder",return_value="folder"), patch.object(backup,"probe") as probe, patch.object(backup,"make_dump") as dump:
            backup.main()
            probe.assert_called_once_with("folder","token","age1test")
            dump.assert_not_called()

    def test_private_folder_gate(self):
        good = {"id":"folder","mimeType":"application/vnd.google-apps.folder","trashed":False,"shared":False,"capabilities":{"canAddChildren":True}}
        for shared in (False,True):
            data=dict(good,shared=shared)
            with patch.object(backup,"request",return_value=Response(200,data=json.dumps(data).encode())):
                if shared:
                    with self.assertRaisesRegex(RuntimeError,"BACKUP_FOLDER_NOT_PRIVATE_WRITABLE"):
                        backup.private_folder("folder","token")
                else:
                    self.assertEqual(backup.private_folder("folder","token"),"folder")

    def test_readback_detects_corruption(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "archive.age"
            p.write_bytes(b"hello")
            meta = {"id": "abc", "name": p.name, "size": "5", "parents": ["folder"], "trashed": False, "shared": False}
            for payload in (b"hello", b"wrong"):
                responses = [Response(200, data=json.dumps(meta).encode()), Response(200, data=payload)]
                with patch.object(backup, "request", side_effect=responses):
                    if payload == b"hello":
                        self.assertEqual(backup.verify("abc", p, "folder", "token", backup.sha256(p)), 5)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "DRIVE_READBACK_MISMATCH"):
                            backup.verify("abc", p, "folder", "token", backup.sha256(p))

if __name__ == "__main__":
    unittest.main()
