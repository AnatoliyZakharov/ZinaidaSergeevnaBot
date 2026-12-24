"""SQLite Calendar projection regressions with synthetic Calendar pages."""
import json
import tempfile
import unittest
from unittest.mock import patch
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from demo_core import Rejected, Workspace
from demo_workflows import prepare as prepare_workflows, snapshot
from neuroday_calendar_projection import disconnect, items, prepare, refresh
from neuroday_google_calendar import OwnedCalendar, ProviderError
from test_neuroday_google_calendar import CalendarFixture, event


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        prepare_workflows(self.workspace)
        prepare(self.workspace)
        self.transport = CalendarFixture()
        self.subject, self.calendar_id, _ = self.transport.identity
        self.calendar = OwnedCalendar(self.transport, subject=self.subject, calendar_id=self.calendar_id)

    def items(self, account=1, display_timezone="Europe/Saratov", **binding):
        return items(self.workspace, account, display_timezone=display_timezone, **{
            "subject": self.subject, "calendar_id": self.calendar_id, **binding,
        })

    def test_scoped_projection_preserves_local_rows_and_canonical_bounds(self):
        local = [snapshot(self.workspace, account) for account in (1, 2)]
        self.transport.pages[(None, None)] = {
            "items": [
                event("timed"),
                event("day", start={"date": "2026-12-06"}, end={"date": "2026-12-08"}),
                event("foreign", organizer={"self": False}),
            ],
            "nextSyncToken": "first",
        }
        self.assertEqual(refresh(self.workspace, 1, self.calendar), {"events": 2})
        timed, all_day = self.items()
        self.assertEqual(timed["starts_at"], "2026-12-05T13:00")
        self.assertEqual(timed["canonical_start"], "2026-12-05T09:00:00+00:00")
        self.assertTrue(timed["read_only"])
        displayed = self.items(display_timezone="Asia/Tokyo")
        self.assertEqual(displayed[0]["id"], timed["id"])
        self.assertEqual(displayed[0]["starts_at"], "2026-12-05T18:00")
        self.assertEqual(displayed[0]["canonical_start"], timed["canonical_start"])
        self.assertTrue(all_day["all_day"])
        self.assertEqual((all_day["canonical_start"], all_day["canonical_end"]),
                         ("2026-12-06", "2026-12-08"))
        self.assertEqual(displayed[1], all_day)
        self.assertEqual(self.items(account=2), [])
        self.assertEqual(self.items(subject="other"), [])
        self.assertEqual(self.items(calendar_id="other"), [])
        self.assertEqual([snapshot(self.workspace, account) for account in (1, 2)], local)

    def test_incremental_cancellation_and_failed_rebuild_are_atomic(self):
        pages = self.transport.pages
        pages[(None, None)] = {
            "items": [event("old"), event("keep")], "nextSyncToken": "old-token",
        }
        refresh(self.workspace, 1, self.calendar)
        initial = self.items()
        pages[("old-token", None)] = {
            "items": [{"id": "old", "status": "cancelled"}], "nextPageToken": "next",
        }
        pages[("old-token", "next")] = ProviderError(410)
        pages[(None, None)] = {"items": [event("rebuild")], "nextPageToken": "broken"}
        pages[(None, "broken")] = ProviderError(503)
        with self.assertRaises(ProviderError):
            refresh(self.workspace, 1, self.calendar)
        self.assertEqual(self.items(), initial)
        self.assertEqual(self.transport.list_calls[-3][1]["sync_token"], "old-token")
        pages[("old-token", "next")] = {"items": [], "nextSyncToken": "new-token"}
        self.assertEqual(refresh(self.workspace, 1, self.calendar), {"events": 1})
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(len(snapshot(self.workspace, 1)["schedule"]), 2)

    def test_missing_ownership_in_rebuild_and_delta_cannot_erase_the_snapshot(self):
        pages = self.transport.pages
        pages[(None, None)] = {"items": [event("original")], "nextSyncToken": "first"}
        refresh(self.workspace, 1, self.calendar)
        saved = self.items()
        pages[("first", None)] = {
            "items": [event("original", organizer={})], "nextSyncToken": "bad-delta",
        }
        with self.assertRaises(Rejected):
            refresh(self.workspace, 1, self.calendar)
        self.assertEqual(self.items(), saved)
        pages[("first", None)] = ProviderError(410)
        pages[(None, None)] = {
            "items": [event("original", organizer={"self": "false"})], "nextSyncToken": "bad-rebuild",
        }
        with self.assertRaises(Rejected):
            refresh(self.workspace, 1, self.calendar)
        self.assertEqual(self.items(), saved)
        pages[(None, None)] = {"items": [event("original")], "nextSyncToken": "recovered"}
        self.assertEqual(refresh(self.workspace, 1, self.calendar), {"events": 1})
        self.assertEqual(self.items(), saved)

    def test_first_projection_rejects_revoked_guard_after_loading(self):
        self.transport.pages[(None, None)] = {"items": [event("original")], "nextSyncToken": "first"}

        def expired(db):
            self.assertTrue(db.in_transaction)
            self.assertEqual(len(self.transport.list_calls), 1)
            raise Rejected(409, "Сессия истекла.")

        with self.assertRaises(Rejected):
            refresh(self.workspace, 1, self.calendar, guard=expired)
        with self.workspace.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM web_google_calendar_sync").fetchone())
        self.assertEqual(self.items(), [])
        self.assertEqual(refresh(self.workspace, 1, self.calendar), {"events": 1})

    def test_cumulative_limit_rejects_partial_and_accumulated_overflow(self):
        pages = self.transport.pages
        pages[(None, None)] = {"items": [event("a")], "nextSyncToken": "first"}
        refresh(self.workspace, 1, self.calendar)
        saved = self.items()
        with patch("neuroday_google_calendar.MAX_EVENTS", 1):
            pages[("first", None)] = {"items": [event("b")], "nextSyncToken": "overflow"}
            with self.assertRaises(Rejected):
                refresh(self.workspace, 1, self.calendar)
            pages[("first", None)] = {"items": [event("b")], "nextPageToken": "page"}
            pages[("first", "page")] = {"items": [event("b")], "nextSyncToken": "overflow"}
            with self.assertRaises(Rejected):
                refresh(self.workspace, 1, self.calendar)
        self.assertEqual(self.items(), saved)

    def test_wrong_binding_and_losing_sync_cannot_replace_rows(self):
        self.transport.pages[(None, None)] = {"items": [], "nextSyncToken": "one"}
        refresh(self.workspace, 1, self.calendar)
        other = CalendarFixture()
        other.identity = ("other", "other-calendar", True)
        with self.assertRaises(Rejected):
            refresh(self.workspace, 1, OwnedCalendar(other, subject="other", calendar_id="other-calendar"))
        self.assertEqual(other.list_calls, [])

        class ConcurrentCalendar:
            subject, calendar_id = self.subject, self.calendar_id

            def sync(this, previous):
                self.transport.pages[("one", None)] = {"items": [event("stale")], "nextSyncToken": "stale"}
                stale = self.calendar.sync(previous)
                self.transport.pages[("one", None)] = {"items": [event("winner", summary="Свежее")],
                                                       "nextSyncToken": "winner"}
                refresh(self.workspace, 1, self.calendar)
                return stale

        with self.assertRaisesRegex(Rejected, "уже обновились"):
            refresh(self.workspace, 1, ConcurrentCalendar())
        self.assertEqual([item["title"] for item in self.items()], ["Свежее"])


    def test_real_metadata_received_events_guard_and_legacy_mirror(self):
        pages = self.transport.pages
        pages[(None, None)] = {"items": [event("own")], "nextSyncToken": "legacy"}
        refresh(self.workspace, 1, self.calendar)

        real = OwnedCalendar(self.transport, subject=self.subject, calendar_id=self.calendar_id,
                             include_received=True)
        pages[(None, None)] = {
            "items": [
                event("received", organizer={"email": "host@example.test"},
                      attendees=[{"displayName": "Гость"}], location="must-not-persist",
                      description='<a href="https://telemost.yandex.ru/j/342">private-description</a>'),
                event("unsafe", hangoutLink="https://meet.google.com.attacker.test/abc-defg-hij",
                      conferenceData={"entryPoints": [
                          {"entryPointType": "phone", "uri": "https://meet.google.com/abc-defg-hij"},
                          {"entryPointType": "video", "uri": "javascript:alert(1)"},
                      ]}),
                event("video", conferenceData={"entryPoints": [
                    {"entryPointType": "video", "uri": "https://meet.google.com/abc-defg-hij"},
                ]}),
            ],
            "nextSyncToken": "real",
        }
        def view(account=1, **options):
            return items(self.workspace, account, subject=self.subject, calendar_id=self.calendar_id,
                         display_timezone="Europe/Saratov", include_received=True, **options)

        self.assertEqual(refresh(self.workspace, 1, real), {"events": 3})
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(view(account=2), [])
        received = next(row for row in view() if row["organizer"])
        from neuroday_calendar_projection import provider_event_id
        with self.workspace.connect() as db:
            owner_space = self.workspace.actor(db, 1)["space"]
            other_space = self.workspace.actor(db, 2)["space"]
            self.assertEqual(provider_event_id(db, owner_space, self.subject, self.calendar_id, received["id"]), "received")
            self.assertIsNone(provider_event_id(db, other_space, self.subject, self.calendar_id, received["id"]))
        self.assertEqual(received["visibility"], "work")
        self.assertEqual(received["attendees"], "Гость")
        self.assertEqual(received["join_url"], "https://telemost.yandex.ru/j/342")
        self.assertCountEqual([row["join_url"] for row in view()],
                              ["https://telemost.yandex.ru/j/342", "https://meet.google.com/abc-defg-hij", None])
        with self.workspace.connect() as db:
            stored = " ".join(row["payload"] for row in db.execute(
                "SELECT payload FROM web_google_calendar_real_events"))
        self.assertNotIn("private-description", stored)
        self.assertNotIn("must-not-persist", stored)

        def revoked(db):
            self.assertTrue(db.in_transaction)
            raise Rejected(403, "revoked")

        with self.assertRaisesRegex(Rejected, "revoked"):
            view(guard=revoked)
        self.assertEqual(view(guard=lambda db: False), [])
        with self.workspace.connect(write=True) as db:
            disconnect(db, 1)
        self.assertEqual(view(), [])
        self.assertEqual(self.items(), [])
        self.assertEqual(len(snapshot(self.workspace, 1)["schedule"]), 2)


    def test_selective_views_include_exact_overlaps_and_decode_only_window_candidates(self):
        def timed(key, start, end):
            return event(key, summary=key, start={"dateTime": start}, end={"dateTime": end})

        records = [
            timed(f"history-{index}", "2024-01-01T10:00:00Z", "2024-01-01T11:00:00Z")
            for index in range(5349)
        ]
        records += [
            timed("ended", "2026-12-06T19:00:00Z", "2026-12-06T20:00:00Z"),
            timed("overlap", "2026-12-06T19:55:00Z", "2026-12-06T20:05:00Z"),
            timed("upcoming", "2026-12-10T12:00:00Z", "2026-12-10T13:00:00Z"),
            timed("after-week", "2026-12-13T20:00:00Z", "2026-12-13T21:00:00Z"),
            event("span", summary="span", start={"date": "2026-12-06"}, end={"date": "2026-12-08"}),
            event("old-day", summary="old-day", start={"date": "2026-12-06"}, end={"date": "2026-12-07"}),
        ]
        self.transport.pages[(None, None)] = {"items": records, "nextSyncToken": "ready"}
        adapter = OwnedCalendar(self.transport, subject=self.subject, calendar_id=self.calendar_id,
                                include_received=True)
        self.assertEqual(refresh(self.workspace, 1, adapter), {"events": len(records)})

        with patch("neuroday_calendar_projection.json.loads", wraps=json.loads) as decode:
            day = self.items(include_received=True, view="day",
                             now=datetime(2026, 12, 7, 12, tzinfo=timezone.utc))
            self.assertCountEqual([row["title"] for row in day], ["span", "overlap", "upcoming"])
            self.assertLess(decode.call_count, 10)
            decode.reset_mock()
            week = self.items(include_received=True, view="week", week_start=date(2026, 12, 7))
            self.assertCountEqual([row["title"] for row in week], ["span", "overlap", "upcoming"])
            self.assertLess(decode.call_count, 10)
            decode.reset_mock()
            self.assertEqual(self.items(include_received=True, view="none"), [])
            decode.assert_not_called()


if __name__ == "__main__":
    unittest.main()
