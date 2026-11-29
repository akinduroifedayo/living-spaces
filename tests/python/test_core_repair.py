from tests.python.test_core_store import CoreCase
from living_spaces_core import db, grants, projects, records


class EntryStatusRepairTests(CoreCase):
    def test_reopening_legacy_head_repairs_status_without_touching_history_or_records(self):
        note = self.put()
        self.write({"index.html": None})
        history = projects.list_revisions(self.sid)
        ready = self.create("Ready")["id"]
        archived = projects.create_space("Archived", files={"draft.txt": "Draft"}, owner="Demo Hermes", author="user")["id"]
        with db.write() as conn:
            conn.execute("UPDATE spaces SET status='archived' WHERE id=?", (archived,))
            conn.execute("UPDATE spaces SET status='active' WHERE id=?", (self.sid,))
        db._initialized.discard(str(db.db_path()))
        self.assertEqual({row["id"]: row["status"] for row in projects.list_spaces()},
                         {self.sid: "building", ready: "active", archived: "archived"})
        self.assertEqual(projects.list_revisions(self.sid), history)
        self.assertEqual(records.get(self.sid, "papers", "paper"), note)


class UpkeepLinkMigrationTests(CoreCase):
    def test_opening_a_legacy_database_links_schedules_and_drops_refresh_grants(self):
        with db.write() as conn:
            conn.execute("CREATE TABLE schedules(space TEXT PRIMARY KEY, status TEXT, cadence TEXT, timezone TEXT, cron_job_id TEXT)")
            conn.execute("INSERT INTO schedules VALUES(?,'paused','0 7 * * *','UTC','demo-job')", (self.sid,))
            conn.execute("INSERT INTO grants(space,capability,status) VALUES(?,'refresh','granted')", (self.sid,))
        for _ in range(2):
            db._initialized.discard(str(db.db_path()))
            with db.read() as conn:
                self.assertEqual([tuple(row) for row in conn.execute("SELECT space,cron_job_id,kind FROM upkeep_links")],
                                 [(self.sid, "demo-job", "feed")])
                self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='schedules'").fetchone())
        self.assertNotIn("refresh", [row["capability"] for row in grants.list_grants(self.sid)])
        self.error("invalid", grants.request, self.sid, "refresh", scope={}, purpose="", actor="agent:demo")
        self.error("not_found", grants.decide, self.sid, "refresh", "grant")
