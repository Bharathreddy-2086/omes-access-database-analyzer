import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))
_API_IMPORT_DIR = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {
    "OMES_DATA_DIR": str(Path(_API_IMPORT_DIR.name) / "data"),
    "OMES_LICENSE_DB": str(Path(_API_IMPORT_DIR.name) / "licensing.db"),
    "OMES_REPORT_DIR": str(Path(_API_IMPORT_DIR.name) / "reports"),
}):
    from review import api

from review.licensing import LicensingStore
from review.report_storage import ReportStore


class AgentAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = LicensingStore(Path(self.temp_dir.name) / "licensing.db")
        self.store_patch = patch.object(api, "licensing", self.store)
        self.store_patch.start()
        self.reports = ReportStore()
        self.reports.local_root = Path(self.temp_dir.name) / "reports"
        self.report_patch = patch.object(api, "report_store", self.reports)
        self.report_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.addCleanup(self.report_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)
        self.user = self.store.register(
            "agent-owner@example.com", "correct-horse-battery", "agent-owner-device",
        )

    @staticmethod
    def request(path="/api/agents", method="POST", headers=None, body=b""):
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return Request({
            "type": "http", "method": method, "path": path,
            "headers": headers or [], "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8080), "scheme": "https", "query_string": b"",
        }, receive)

    def test_agent_scan_is_tenant_bound_path_safe_and_stores_metadata_only(self):
        account_request = self.request()
        account_request.state.user = self.user
        enrollment = api.enroll_agent(
            api.AgentEnrollment(name="Finance server"), account_request, Response(),
        )
        token = enrollment["token"]
        authorization = [(b"authorization", f"Bearer {token}".encode("ascii"))]
        roots = [api.AgentRoot(root_id="finance", label="Finance share", database_count=2)]

        heartbeat = api.agent_poll(api.AgentPoll(roots=roots), self.request(
            path="/api/agent/poll", headers=authorization,
        ))
        self.assertIsNone(heartbeat["job"])

        scan = api.create_agent_scan(
            enrollment["agent_id"], api.AgentScanRequest(root_id="finance"), account_request,
        )
        claimed = api.agent_poll(api.AgentPoll(roots=roots), self.request(
            path="/api/agent/poll", headers=authorization,
        ))["job"]
        self.assertEqual(claimed["job_id"], scan["job_id"])

        records = [
            {
                "path": "Finance/Payroll.accdb", "absolute_path": "C:\\Secret\\Payroll.accdb",
                "read_error": "C:\\Secret\\Payroll.accdb was locked", "agency": "Finance",
                "vba_summary": "Module C:\\Secret\\Payroll.bas", "readable": True,
                "table_count": 4, "tables": [{"name": "Employees", "rows": 12}],
            },
            {
                "path": "Finance/Costs.mdb", "absolute_path": "\\\\fileserver\\secret\\Costs.mdb",
                "agency": "Finance", "readable": True, "table_count": 2,
            },
        ]
        body = json.dumps({"records": records}).encode("utf-8")
        headers = authorization + [(b"content-length", str(len(body)).encode("ascii"))]
        uploaded = asyncio.run(api.agent_upload_records(
            scan["job_id"], self.request(
                path=f"/api/agent/jobs/{scan['job_id']}/records", headers=headers, body=body,
            ),
        ))
        self.assertEqual(uploaded["accepted_count"], 2)

        result = api.agent_finish_job(
            scan["job_id"], api.AgentJobFinish(status="complete"),
            self.request(path=f"/api/agent/jobs/{scan['job_id']}/finish", headers=authorization),
        )
        self.assertEqual(result["databases_scanned"], 2)
        report_json = self.reports.read(self.user["user_id"], scan["job_id"], "inventory.json")
        saved_records = json.loads(report_json.decode("utf-8"))
        serialized = json.dumps(saved_records)
        self.assertNotIn("C:\\Secret", serialized)
        self.assertNotIn("fileserver", serialized)
        self.assertNotIn("absolute_path", serialized)
        self.assertEqual(self.reports.list_jobs(self.user["user_id"])[0]["job_id"], scan["job_id"])
        self.assertEqual(self.reports.list_jobs("another-tenant"), [])

    def test_agent_cannot_submit_absolute_or_traversal_paths(self):
        for path in ("C:\\Windows\\system.accdb", "../Payroll.accdb", "//host/share/file.accdb"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                api._sanitize_agent_record({"path": path})

    def test_invalid_or_revoked_agent_tokens_are_rejected(self):
        bad_request = self.request(
            path="/api/agent/poll", headers=[(b"authorization", b"Bearer not-a-real-token")],
        )
        with self.assertRaises(HTTPException) as error:
            api.agent_poll(api.AgentPoll(), bad_request)
        self.assertEqual(error.exception.status_code, 401)

        account_request = self.request()
        account_request.state.user = self.user
        enrollment = api.enroll_agent(
            api.AgentEnrollment(name="Old agent"), account_request, Response(),
        )
        self.store.revoke_agent(self.user["user_id"], enrollment["agent_id"])
        revoked_request = self.request(
            path="/api/agent/poll",
            headers=[(b"authorization", f"Bearer {enrollment['token']}".encode("ascii"))],
        )
        with self.assertRaises(HTTPException) as revoked_error:
            api.agent_poll(api.AgentPoll(), revoked_request)
        self.assertEqual(revoked_error.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
