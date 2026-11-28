import json
import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from agent.worker import AgentClient, AgentError, _transport_record, count_access_files, load_config


class AgentWorkerTests(unittest.TestCase):
    def test_config_uses_local_roots_and_validates_unique_root_ids(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "Access"
            root.mkdir()
            config_path = Path(temp_dir) / "agent.json"
            config_path.write_text(json.dumps({
                "server_url": "https://omes.example.com",
                "agent_id": "agent-123",
                "token": "a" * 48,
                "roots": [{"root_id": "finance", "label": "Finance", "path": str(root)}],
            }), encoding="utf-8")
            config = load_config(config_path)
        self.assertEqual(config["roots"][0]["root_id"], "finance")
        self.assertEqual(config["roots"][0]["path"], root)

    def test_config_rejects_plain_http_remote_server(self):
        with self.assertRaisesRegex(AgentError, "HTTPS"):
            AgentClient("http://omes.example.com", "agent-123", "a" * 48)
        self.assertIsNotNone(AgentClient("http://127.0.0.1:8080", "agent-123", "a" * 48))

    def test_access_count_and_transport_payload_exclude_host_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "one.accdb").write_bytes(b"not uploaded")
            (root / "two.MDB").write_bytes(b"not uploaded")
            (root / "notes.txt").write_text("ignored", encoding="utf-8")
            self.assertEqual(count_access_files(root), 2)

        record = _transport_record({
            "path": "Finance\\Payroll.accdb",
            "absolute_path": "C:\\CustomerShare\\Finance\\Payroll.accdb",
            "read_error": "C:\\CustomerShare\\Finance\\Payroll.accdb is locked",
            "file_name": "Payroll.accdb",
            "table_count": 4,
            "vba_summary": "Found module at C:\\CustomerShare\\Finance\\Module.bas",
            "tables": [{"name": "Employees", "rows": 42,
                        "linked_db_path": "\\\\server\\finance\\Other.accdb"}],
        })
        self.assertEqual(record["path"], "Finance/Payroll.accdb")
        self.assertNotIn("absolute_path", record)
        self.assertNotIn("read_error", record)
        self.assertNotIn("CustomerShare", json.dumps(record))
        self.assertNotIn("server", json.dumps(record))
        self.assertNotIn("linked_db_path", json.dumps(record))
        self.assertNotIn("CustomerShare", json.dumps(record))

    def test_transport_refuses_absolute_and_parent_paths(self):
        for path in ("C:\\Finance\\Payroll.accdb", "../Payroll.accdb", "//host/share/db.accdb"):
            with self.subTest(path=path), self.assertRaisesRegex(AgentError, "unsafe path"):
                _transport_record({"path": path})

    def test_large_nested_metadata_is_marked_as_truncated(self):
        record = _transport_record({
            "path": "Finance/large.accdb",
            "tables": [{"name": f"Table{index}"} for index in range(150)],
        })
        self.assertEqual(len(record["tables"]), 100)
        self.assertTrue(record["metadata_truncated"])


if __name__ == "__main__":
    unittest.main()
