import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from review.licensing import LicenseError, LicensingStore
from review.report_storage import ReportStore
from discovery.scanner import _walk
from cli.omes import main as omes_main


class LicensingStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "licensing.db"
        self.store = LicensingStore(self.database)
        self.user = self.store.register("owner@example.com", "correct-horse-battery", "device-a")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_signed_session_rejects_tampering(self):
        token = self.store.create_session(self.user)
        self.assertEqual(self.store.read_session(token)["user_id"], self.user["user_id"])
        altered = ("A" if token[0] != "A" else "B") + token[1:]
        self.assertIsNone(self.store.read_session(altered))
        self.store.revoke_sessions(self.user["user_id"])
        self.assertIsNone(self.store.read_session(token))

    def test_device_cannot_claim_a_second_trial(self):
        with self.assertRaisesRegex(LicenseError, "already exists"):
            self.store.register("second@example.com", "correct-horse-battery", "device-a")

    def test_email_verification_token_is_hashed_single_use_and_unlocks_sessions(self):
        user = self.store.register(
            "pending@example.com", "correct-horse-battery", "device-pending",
            email_verified=False,
        )
        self.assertFalse(self.store.authenticate(
            "pending@example.com", "correct-horse-battery"
        )["email_verified"])
        self.assertIsNone(self.store.read_session(self.store.create_session(user)))

        token = self.store.create_email_verification(user["user_id"])
        with self.store._connection() as connection:
            stored_hash = connection.execute(
                "SELECT token_hash FROM email_verification WHERE user_id=?",
                (user["user_id"],),
            ).fetchone()["token_hash"]
        self.assertNotEqual(token, stored_hash)

        verified = self.store.verify_email(token)
        self.assertTrue(verified["email_verified"])
        self.assertIsNotNone(self.store.read_session(self.store.create_session(verified)))
        self.assertIsNone(self.store.verify_email(token))

    def test_trial_reservations_are_atomic_and_count_actual_scans(self):
        self.assertEqual(self.store.trial_status(self.user["user_id"])["databases_remaining"], 2)
        self.store.reserve_trial(self.user["user_id"], "job-one", 2)
        with self.assertRaisesRegex(LicenseError, "0 database"):
            self.store.reserve_trial(self.user["user_id"], "job-two", 1)
        self.store.finish_reservation("job-one", 1)
        self.assertEqual(self.store.trial_status(self.user["user_id"])["databases_remaining"], 1)
        self.store.reserve_trial(self.user["user_id"], "job-three", 1)
        self.store.finish_reservation("job-three", 1)
        self.assertFalse(self.store.trial_status(self.user["user_id"])["can_scan"])

    def test_contract_entitlements_are_audited_and_expire(self):
        expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        granted = self.store.set_entitlement(
            self.user["email"], "grant", "operator@example.com", "Contract ACME-42", expiry,
        )
        self.assertEqual(granted["plan"], "paid")
        status = self.store.trial_status(self.user["user_id"])
        self.assertTrue(status["can_scan"])
        self.assertEqual(status["plan_expires_at"], expiry)
        contracted_user = self.store.authenticate(self.user["email"], "correct-horse-battery")
        active_session = self.store.create_session(contracted_user)
        self.assertIsNotNone(self.store.read_session(active_session))
        with self.store._connection() as connection:
            audit = connection.execute(
                "SELECT action,actor,reason FROM entitlement_audit WHERE user_id=?",
                (self.user["user_id"],),
            ).fetchone()
        self.assertEqual(tuple(audit), ("grant", "operator@example.com", "Contract ACME-42"))

        with self.store._connection() as connection:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            connection.execute(
                "UPDATE account SET plan_expires_at=? WHERE user_id=?",
                (past, self.user["user_id"]),
            )
        self.assertFalse(self.store.trial_status(self.user["user_id"])["can_scan"])
        self.assertIsNone(self.store.read_session(active_session))
        with self.assertRaisesRegex(LicenseError, "contracted plan has expired"):
            self.store.reserve_trial(self.user["user_id"], "expired-contract-job", 1)

        revoked = self.store.set_entitlement(
            self.user["email"], "revoke", "operator@example.com", "Contract ended",
        )
        self.assertEqual(revoked["plan"], "expired")
        self.assertFalse(self.store.trial_status(self.user["user_id"])["can_scan"])

    def test_contract_revocation_invalidates_existing_sessions(self):
        self.store.set_entitlement(
            self.user["email"], "grant", "operator@example.com", "Contract ACME-45",
        )
        active_user = self.store.authenticate(self.user["email"], "correct-horse-battery")
        active_session = self.store.create_session(active_user)
        self.assertIsNotNone(self.store.read_session(active_session))

        self.store.set_entitlement(
            self.user["email"], "revoke", "operator@example.com", "Contract ACME-45 ended",
        )
        self.assertIsNone(self.store.read_session(active_session))
        revoked_user = self.store.authenticate(self.user["email"], "correct-horse-battery")
        self.assertTrue(revoked_user["access_revoked"])
        with self.assertRaisesRegex(LicenseError, "access has been revoked"):
            self.store.reserve_trial(self.user["user_id"], "revoked-contract-job", 1)

    def test_first_production_startup_reverifies_existing_accounts_once(self):
        secret = "production-session-secret-for-tests"
        with patch.dict(os.environ, {
            "OMES_ENV": "production", "OMES_SESSION_SECRET": secret,
        }, clear=False):
            production_store = LicensingStore(self.database)
            pending_user = production_store.authenticate(
                self.user["email"], "correct-horse-battery",
            )
            self.assertFalse(pending_user["email_verified"])
            token = production_store.create_email_verification(pending_user["user_id"])
            verified_user = production_store.verify_email(token)
            self.assertTrue(verified_user["email_verified"])

            restarted_store = LicensingStore(self.database)
            still_verified = restarted_store.authenticate(
                self.user["email"], "correct-horse-battery",
            )
            self.assertTrue(still_verified["email_verified"])

    def test_contract_grant_requires_verified_email(self):
        pending = self.store.register(
            "pending-contract@example.com", "correct-horse-battery", "pending-device",
            email_verified=False,
        )
        with self.assertRaisesRegex(LicenseError, "Email must be verified"):
            self.store.set_entitlement(
                pending["email"], "grant", "operator@example.com", "Contract ACME-43",
            )

    def test_license_cli_grants_entitlement_with_audit_metadata(self):
        with patch.dict(os.environ, {"OMES_LICENSE_DB": str(self.database)}), patch.object(
            sys, "argv", [
                "omes", "license", "grant", "--email", self.user["email"],
                "--actor", "operator@example.com", "--reason", "Contract ACME-44",
            ],
        ):
            self.assertEqual(omes_main(), 0)
        self.assertTrue(self.store.trial_status(self.user["user_id"])["can_scan"])
        with self.store._connection() as connection:
            audit = connection.execute(
                "SELECT actor,reason FROM entitlement_audit WHERE user_id=?",
                (self.user["user_id"],),
            ).fetchone()
        self.assertEqual(tuple(audit), ("operator@example.com", "Contract ACME-44"))

    def test_scan_queue_recovers_interrupted_work(self):
        job_id = "durable-job"
        self.store.enqueue_scan(job_id, self.user["user_id"], ["/shares/agency"], 3)
        first_claim = self.store.claim_scan()
        self.assertEqual(first_claim["job_id"], job_id)
        self.assertEqual(first_claim["attempts"], 1)
        self.assertEqual(self.store.recover_interrupted_scans(), 1)
        recovered_claim = self.store.claim_scan()
        self.assertEqual(recovered_claim["estate_roots"], ["/shares/agency"])
        self.assertEqual(recovered_claim["attempts"], 2)
        self.store.finish_scan(job_id)
        self.assertIsNone(self.store.claim_scan())

    def test_agent_credentials_are_hashed_tenant_scoped_and_revocable(self):
        enrollment = self.store.create_agent(self.user["user_id"], "Finance server")
        self.assertEqual(self.store.authenticate_agent(enrollment["token"])["agent_id"],
                         enrollment["agent_id"])
        with self.store._connection() as connection:
            stored_hash = connection.execute(
                "SELECT token_hash FROM scan_agent WHERE agent_id=?",
                (enrollment["agent_id"],),
            ).fetchone()["token_hash"]
        self.assertNotEqual(stored_hash, enrollment["token"])

        other_user = self.store.register(
            "other-agent@example.com", "correct-horse-battery", "other-agent-device",
        )
        self.assertEqual(self.store.list_agents(other_user["user_id"]), [])
        self.assertFalse(self.store.revoke_agent(other_user["user_id"], enrollment["agent_id"]))
        self.assertTrue(self.store.revoke_agent(self.user["user_id"], enrollment["agent_id"]))
        self.assertIsNone(self.store.authenticate_agent(enrollment["token"]))

    def test_agent_from_one_company_cannot_access_another_accounts_job(self):
        company_a_agent = self.store.create_agent(self.user["user_id"], "Company A server")
        company_b = self.store.register(
            "company-b@example.com", "correct-horse-battery", "company-b-device",
        )
        company_b_agent = self.store.create_agent(company_b["user_id"], "Company B server")
        self.store.update_agent_heartbeat(company_b_agent["agent_id"], [{
            "root_id": "finance", "label": "Finance", "database_count": 1,
        }])
        job_id = "company-b-private-job"
        self.store.reserve_trial(company_b["user_id"], job_id, 1)
        self.store.create_agent_job(
            company_b["user_id"], company_b_agent["agent_id"], job_id, "finance", 1,
        )
        self.store.claim_agent_job(company_b_agent["agent_id"])
        self.store.store_agent_records(company_b_agent["agent_id"], job_id, [
            {"path": "Payroll.accdb", "table_count": 7},
        ])

        self.assertEqual(self.store.get_agent_records(company_a_agent["agent_id"], job_id), [])
        self.assertEqual(self.store.list_agent_jobs(self.user["user_id"]), [])
        with self.assertRaisesRegex(LicenseError, "not active"):
            self.store.store_agent_records(company_a_agent["agent_id"], job_id, [
                {"path": "Injected.accdb"},
            ])

    def test_agent_jobs_lease_roots_and_idempotently_limit_metadata(self):
        enrollment = self.store.create_agent(self.user["user_id"], "Finance server")
        agent_id = enrollment["agent_id"]
        self.store.update_agent_heartbeat(agent_id, [{
            "root_id": "finance", "label": "Finance share", "database_count": 2,
        }])
        job_id = "agent-job-123"
        self.store.reserve_trial(self.user["user_id"], job_id, 2)
        with self.assertRaisesRegex(LicenseError, "not configured"):
            self.store.create_agent_job(
                self.user["user_id"], agent_id, job_id, "hr", 2,
            )

        job = self.store.create_agent_job(
            self.user["user_id"], agent_id, job_id, "finance", 2,
        )
        self.assertEqual(job["status"], "queued")
        claimed = self.store.claim_agent_job(agent_id)
        self.assertEqual(claimed["job_id"], job_id)
        records = [
            {"path": "unit-a/one.accdb", "table_count": 3},
            {"path": "unit-a/two.mdb", "table_count": 1},
            {"path": "unit-a/three.accdb", "table_count": 2},
        ]
        self.assertEqual(self.store.store_agent_records(agent_id, job_id, records[:1]), 1)
        self.assertEqual(self.store.store_agent_records(agent_id, job_id, records[:1]), 1)
        with self.assertRaisesRegex(LicenseError, "reserved job limit"):
            self.store.store_agent_records(agent_id, job_id, records)
        self.assertEqual(len(self.store.get_agent_records(agent_id, job_id)), 1)
        self.assertEqual(self.store.store_agent_records(agent_id, job_id, records[1:2]), 2)
        self.assertEqual(len(self.store.get_agent_records(agent_id, job_id)), 2)
        completed = self.store.finish_agent_job(agent_id, job_id)
        self.assertEqual(completed["status"], "complete")
        self.assertEqual(completed["accepted_count"], 2)

    def test_revoking_agent_settles_only_metadata_already_accepted(self):
        enrollment = self.store.create_agent(self.user["user_id"], "Finance server")
        agent_id = enrollment["agent_id"]
        self.store.update_agent_heartbeat(agent_id, [{
            "root_id": "finance", "label": "Finance share", "database_count": 2,
        }])
        job_id = "agent-revoke-job"
        self.store.reserve_trial(self.user["user_id"], job_id, 2)
        self.store.create_agent_job(self.user["user_id"], agent_id, job_id, "finance", 2)
        self.store.claim_agent_job(agent_id)
        self.store.store_agent_records(agent_id, job_id, [{"path": "Payroll.accdb"}])

        self.assertTrue(self.store.revoke_agent(self.user["user_id"], agent_id))
        status = self.store.trial_status(self.user["user_id"])
        self.assertEqual(status["databases_used"], 1)
        self.assertEqual(status["databases_remaining"], 1)
        self.assertEqual(status["databases_reserved"], 0)
        with self.assertRaisesRegex(LicenseError, "Agent is revoked"):
            self.store.store_agent_records(agent_id, job_id, [{"path": "Late.accdb"}])

    def test_contract_revocation_does_not_reactivate_old_agent_tokens(self):
        enrollment = self.store.create_agent(self.user["user_id"], "Finance server")
        self.store.set_entitlement(
            self.user["email"], "revoke", "operator@example.com", "Contract ended",
        )
        self.assertIsNone(self.store.authenticate_agent(enrollment["token"]))
        self.store.set_entitlement(
            self.user["email"], "grant", "operator@example.com", "Renewed contract",
        )
        self.assertIsNone(self.store.authenticate_agent(enrollment["token"]))

    def test_expired_contract_rejects_agent_token(self):
        enrollment = self.store.create_agent(self.user["user_id"], "Finance server")
        with self.store._connection() as connection:
            expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            connection.execute(
                "UPDATE account SET plan='paid',plan_expires_at=? WHERE user_id=?",
                (expired, self.user["user_id"]),
            )
        self.assertIsNone(self.store.authenticate_agent(enrollment["token"]))

    def test_expired_agent_lease_rejects_late_metadata(self):
        enrollment = self.store.create_agent(self.user["user_id"], "Finance server")
        agent_id = enrollment["agent_id"]
        self.store.update_agent_heartbeat(agent_id, [{
            "root_id": "finance", "label": "Finance share", "database_count": 1,
        }])
        job_id = "agent-expired-lease"
        self.store.reserve_trial(self.user["user_id"], job_id, 1)
        self.store.create_agent_job(self.user["user_id"], agent_id, job_id, "finance", 1)
        self.store.claim_agent_job(agent_id)
        with self.store._connection() as connection:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            connection.execute(
                "UPDATE agent_scan_job SET lease_expires_at=? WHERE job_id=?", (past, job_id),
            )
        with self.assertRaisesRegex(LicenseError, "not active"):
            self.store.store_agent_records(agent_id, job_id, [{"path": "Payroll.accdb"}])

    def test_auth_rate_limits_are_persistent_and_scoped(self):
        self.assertEqual(self.store.consume_auth_rate_limit("login", "user@example.com", 2, 60), 0)
        self.assertEqual(self.store.consume_auth_rate_limit("login", "USER@example.com", 2, 60), 0)
        self.assertGreater(self.store.consume_auth_rate_limit("login", "user@example.com", 2, 60), 0)
        self.assertEqual(self.store.consume_auth_rate_limit("register", "user@example.com", 2, 60), 0)

    def test_production_requires_server_secret(self):
        with patch.dict(os.environ, {"OMES_ENV": "production"}, clear=False):
            os.environ.pop("OMES_SESSION_SECRET", None)
            with self.assertRaisesRegex(RuntimeError, "required"):
                LicensingStore(Path(self.temp_dir.name) / "production.db")

class ReportStoreTests(unittest.TestCase):
    def test_production_requires_s3_and_kms(self):
        with patch.dict(os.environ, {"OMES_ENV": "production", "OMES_REPORT_BACKEND": "local"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "required in production"):
                ReportStore()
        with patch.dict(os.environ, {
            "OMES_ENV": "production",
            "OMES_REPORT_BACKEND": "s3",
            "OMES_REPORT_BUCKET": "private-test-bucket",
        }, clear=False):
            os.environ.pop("OMES_REPORT_KMS_KEY_ARN", None)
            with self.assertRaisesRegex(RuntimeError, "KMS_KEY_ARN"):
                ReportStore()

    def test_local_reports_are_isolated_by_user(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            (source / "report.html").write_text("<h1>private</h1>", encoding="utf-8")
            (source / "inventory.json").write_text("[]", encoding="utf-8")
            store = ReportStore()
            store.local_root = Path(temp_dir) / "stored"
            user_id = "user-123"
            job_id = "job-456"
            store.save_job(user_id, job_id, source)
            self.assertEqual(store.list_jobs(user_id)[0]["job_id"], job_id)
            self.assertEqual(store.read(user_id, job_id, "report.html"), b"<h1>private</h1>")
            self.assertEqual(store.list_jobs("other-user"), [])
            self.assertIsNone(store.read("other-user", job_id, "report.html"))
            with self.assertRaises(ValueError):
                store.read(user_id, job_id, "../../licensing.db")


class ScannerPathTests(unittest.TestCase):
    def test_symlinked_access_file_is_not_scanned_by_default(self):
        class FakeSymlink:
            def __init__(self, path):
                self.path = str(path)

            def is_dir(self, follow_symlinks=False):
                return False

            def is_symlink(self):
                return True

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            entry = FakeSymlink(root / "outside.accdb")
            with patch("os.scandir", return_value=[entry]):
                self.assertEqual(list(_walk(root)), [])
            with patch("os.scandir", return_value=[entry]):
                self.assertEqual(list(_walk(root, follow_symlinks=True)), [Path(entry.path)])


if __name__ == "__main__":
    unittest.main()
