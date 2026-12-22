"""Offline owned-primary fixtures. No transport performs live I/O."""
import copy
import unittest

from demo_core import Rejected
from neuroday_google_calendar import OwnedCalendar, ProviderError, SyntheticCalendarTransport


def event(event_id, **changes):
    return {
        "id": event_id, "etag": '"v1"', "status": "confirmed",
        "summary": "Синтетическое событие", "organizer": {"self": True},
        "start": {"dateTime": "2026-12-05T13:00:00+04:00", "timeZone": "Europe/Saratov"},
        "end": {"dateTime": "2026-12-05T14:00:00+04:00", "timeZone": "Europe/Saratov"},
        **changes,
    }


class CalendarFixture:
    def __init__(self):
        self.identity = ("fixture-sub", "fixture-primary", True)
        self.pages = {}
        self.events = {}
        self.list_calls = []
        self.writes = []
        self.patch_race = False

    def primary_identity(self):
        return self.identity

    def list_events(self, calendar, **query):
        self.list_calls.append((calendar, query))
        page = self.pages[(query["sync_token"], query["page_token"])]
        if isinstance(page, Exception):
            raise page
        return copy.deepcopy(page)

    def get_event(self, calendar, event_id):
        if event_id not in self.events:
            raise ProviderError(404)
        return copy.deepcopy(self.events[event_id])

    def insert_event(self, calendar, data, **options):
        self.writes.append(("insert", calendar, copy.deepcopy(data), options))
        if data["id"] in self.events:
            raise ProviderError(409)
        self.events[data["id"]] = event(**{**data, "event_id": data["id"]})
        return copy.deepcopy(self.events[data["id"]])

    def patch_event(self, calendar, event_id, data, **options):
        self.writes.append(("patch", calendar, copy.deepcopy(data), options))
        if self.patch_race or options["if_match"] != self.events[event_id]["etag"]:
            raise ProviderError(412)
        updated = self.events[event_id]
        version = int(updated["etag"].strip('"')[1:]) + 1
        updated.update(data, etag=f'"v{version}"')
        return copy.deepcopy(updated)

    def delete_event(self, calendar, event_id, **options):
        self.writes.append(("delete", calendar, event_id, options))
        if options["if_match"] != self.events[event_id]["etag"]:
            raise ProviderError(412)
        del self.events[event_id]


class OwnedCalendarTest(unittest.TestCase):
    def setUp(self):
        self.transport = CalendarFixture()
        self.calendar = OwnedCalendar(self.transport, subject="fixture-sub",
                                      calendar_id="fixture-primary")

    def test_paginated_sync_normalizes_anchors_timezone_and_owned_events(self):
        self.transport.pages[(None, None)] = {
            "items": [
                event("one", recurringEventId="series", originalStartTime={
                    "dateTime": "2026-12-05T12:00:00+04:00",
                }),
                event("foreign", organizer={"self": False}),
            ], "nextPageToken": "page",
        }
        self.transport.pages[(None, "page")] = {
            "items": [event("all", start={"date": "2026-12-05"}, end={"date": "2026-12-07"})],
            "nextSyncToken": "checkpoint",
        }
        first = self.calendar.sync()
        self.assertEqual([x.id for x in first.events], ["all", "one"])
        all_day, timed = first.events
        self.assertTrue(all_day.all_day)
        self.assertEqual((all_day.start, all_day.end), ("2026-12-05", "2026-12-07"))
        self.assertEqual((timed.start, timed.time_zone, timed.recurring_id, timed.original_start),
                         ("2026-12-05T09:00:00+00:00", "Europe/Saratov", "series",
                          "2026-12-05T08:00:00+00:00"))
        self.assertTrue(all(calendar == "primary" and query["single_events"] and query["show_deleted"]
                            for calendar, query in self.transport.list_calls))
        self.transport.pages[("checkpoint", None)] = {
            "items": [{"id": "one", "status": "cancelled"}, event("new")], "nextSyncToken": "again",
        }
        second = self.calendar.sync(first)
        self.assertEqual([x.id for x in second.events], ["all", "new"])
        self.assertEqual(second.cursor, "again")

    def test_failed_page_or_expired_cursor_cannot_partially_replace_state(self):
        pages = self.transport.pages
        pages[(None, None)] = {"items": [event("old")], "nextSyncToken": "old-token"}
        initial = self.calendar.sync()
        pages[("old-token", None)] = {"items": [event("new")], "nextPageToken": "next"}
        pages[("old-token", "next")] = ProviderError(503)
        with self.assertRaises(ProviderError):
            self.calendar.sync(initial)
        self.assertEqual([x.id for x in initial.events], ["old"])
        pages[("old-token", "next")] = ProviderError(410)
        pages[(None, None)] = {"items": [event("rebuilt")], "nextSyncToken": "full-token"}
        rebuilt = self.calendar.sync(initial)
        self.assertEqual([x.id for x in rebuilt.events], ["rebuilt"])
        self.assertEqual(rebuilt.cursor, "full-token")
        other = OwnedCalendar(self.transport, subject="other", calendar_id="other-primary")
        self.transport.identity = ("other", "other-primary", True)
        with self.assertRaisesRegex(Rejected, "другому календарю"):
            other.sync(rebuilt)

    def test_mutations_require_binding_confirmation_etag_and_isolate_replay(self):
        dates = {"start": {"dateTime": "2026-12-05T11:00:00+03:00"},
                 "end": {"dateTime": "2026-12-05T12:00:00+03:00"}}
        operation = "synthetic_create_001"
        with self.assertRaises(Rejected):
            self.calendar.create(operation, title="Проверка", **dates)
        self.assertFalse(self.transport.writes)
        created = self.calendar.create(operation, title="Проверка", confirmed=True, **dates)
        again = self.calendar.create(operation, title="Проверка", confirmed=True, **dates)
        self.assertEqual(again, created)
        self.assertEqual(len(self.transport.events), 1)
        with self.assertRaises(Rejected):
            self.calendar.create(operation, title="Другое", confirmed=True, **dates)
        self.assertEqual(len(self.transport.writes), 1)
        self.transport.events["foreign"] = event("foreign", organizer={"self": False})
        written = len(self.transport.writes)
        with self.assertRaises(Rejected):
            self.calendar.cancel("foreign", '"v1"', confirmed=True)
        with self.assertRaises(Rejected):
            self.calendar.update(created.id, '"old"', title="Замена", confirmed=True, **dates)
        self.transport.events["wildcard"] = event("wildcard", etag="*")
        with self.assertRaises(Rejected):
            self.calendar.cancel("wildcard", "*", confirmed=True)
        self.transport.identity = ("other", "fixture-primary", True)
        with self.assertRaises(Rejected):
            self.calendar.cancel(created.id, created.version, confirmed=True)
        self.assertEqual(len(self.transport.writes), written)
        self.transport.identity = ("fixture-sub", "fixture-primary", True)
        updated = self.calendar.update(created.id, created.version, title="Уточнение", confirmed=True, **dates)
        self.assertEqual(updated.title, "Уточнение")
        self.calendar.cancel(created.id, updated.version, confirmed=True)
        self.assertNotIn(created.id, self.transport.events)
        self.assertTrue(all(calendar == "primary" and options.get("send_updates") == "none"
                            for _, calendar, _, options in self.transport.writes))

    def test_telemost_preserves_description_deduplicates_and_refuses_races(self):
        self.transport.events["one"] = event("one", description="План встречи")
        link = "https://telemost.yandex.ru/j/1234"
        updated = self.calendar.attach_telemost("one", '"v1"', link, confirmed=True)
        self.assertEqual(set(self.transport.writes[-1][2]), {"description"})
        stored = self.transport.events["one"]["description"]
        self.assertTrue(stored.startswith("План встречи\n\n"))
        self.assertEqual(self.calendar.attach_telemost("one", updated.version, link, confirmed=True), updated)
        with self.assertRaises(Rejected):
            self.calendar.attach_telemost("one", updated.version,
                                          "https://telemost.yandex.ru/j/12345", confirmed=True)
        with self.assertRaises(Rejected):
            self.calendar.attach_telemost("one", updated.version, link + "?x=y", confirmed=True)
        self.assertEqual(len(self.transport.writes), 1)
        self.transport.events["two"] = event("two", description="Ручная правка")
        self.transport.patch_race = True
        with self.assertRaises(ProviderError):
            self.calendar.attach_telemost("two", '"v1"', link, confirmed=True)
        self.assertEqual(self.transport.events["two"]["description"], "Ручная правка")
        self.assertEqual(len(self.transport.writes), 2)

    def test_telemost_receipt_blocks_uncertain_creation_and_reuses_confirmed_link(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from demo_core import Workspace
        from neuroday_telemost import prepare, reconcile

        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "fixture.sqlite")
            workspace.initialize(allow_fixtures=True)
            prepare(workspace)
            self.transport.events["meeting"] = event("meeting")
            callback = Mock(side_effect=TimeoutError)
            def run():
                return reconcile(workspace, 1, self.calendar, "meeting",
                                 create_conference=callback, guard=lambda db: None)
            with self.assertRaises(TimeoutError):
                run()
            workspace = Workspace(workspace.path)
            self.assertEqual(run(), "uncertain_create")
            callback.assert_called_once()

            self.transport.events["other"] = event("other", description="Описание")
            create = Mock(return_value="https://telemost.yandex.ru/j/1234")
            def attach():
                return reconcile(workspace, 1, self.calendar, "other",
                                 create_conference=create, guard=lambda db: None)
            self.transport.patch_race = True
            with self.assertRaises(ProviderError):
                attach()
            self.transport.patch_race = False
            self.assertEqual(attach(), "attached")
            self.assertEqual(attach(), "already_has_link")
            create.assert_called_once()
            self.assertTrue(self.transport.events["other"]["description"].startswith("Описание"))

    def test_automatic_telemost_pass_checks_owned_window_and_existing_links(self):
        from datetime import datetime
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from demo_core import Workspace
        from neuroday_telemost import prepare, process_upcoming

        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "fixture.sqlite")
            workspace.initialize(allow_fixtures=True)
            prepare(workspace)
            meetings = {
                "free": event("free"),
                "manual": event("manual", location="https://meet.google.com/abc-defg-hij"),
                "foreign": event("foreign", organizer={"self": False}),
                "old": event("old", start={"dateTime": "2026-12-01T10:00:00Z"},
                             end={"dateTime": "2026-12-01T11:00:00Z"}),
            }
            self.transport.events.update(meetings)
            self.transport.pages[(None, None)] = {"items": list(meetings.values()), "nextSyncToken": "first"}
            create = Mock(return_value="https://telemost.yandex.ru/j/1234")
            result = process_upcoming(workspace, 1, self.calendar, create_conference=create,
                                      guard=lambda db: None, now=datetime.fromisoformat("2026-12-05T00:00:00Z"))
            self.assertEqual(result, {"attached": 1, "already_has_link": 1})
            create.assert_called_once()
            self.assertEqual(len(self.transport.writes), 1)
            self.assertEqual(self.transport.writes[0][-1]["send_updates"], "none")

    def test_synthetic_invitations_require_confirmation_and_do_not_repeat(self):
        target = "fixture-event"
        self.transport.events[target] = event(target)
        arguments = (target, '"v1"', ["guest@example.test", "Guest@example.test"])
        with self.assertRaises(Rejected):
            self.calendar.invite_fixture(*arguments, confirmed=True)
        self.transport.fixture_notifications = True
        with self.assertRaises(Rejected):
            self.calendar.invite_fixture(*arguments)
        with self.assertRaises(Rejected):
            self.calendar.invite_fixture(target, '"v1"', ["guest@example.com"], confirmed=True)
        self.assertEqual(self.transport.writes, [])
        self.calendar.invite_fixture(*arguments, confirmed=True)
        self.calendar.invite_fixture(*arguments, confirmed=True)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertEqual(self.transport.writes[0][2], {"attendees": [{"email": "guest@example.test"}]})
        self.assertEqual(self.transport.writes[0][3]["send_updates"], "all")
        self.transport.events[target]["attendees"].append({"email": "existing@example.com"})
        with self.assertRaises(Rejected):
            self.calendar.invite_fixture(target, '"v2"', ["another@example.test"], confirmed=True)
        self.assertEqual(len(self.transport.writes), 1)


class SyntheticCalendarTransportTest(unittest.TestCase):
    def setUp(self):
        self.transport, self.calendar = self.calendar_for("fixture-user")
        self.dates = {"start": {"dateTime": "2026-12-05T11:00:00+03:00"},
                      "end": {"dateTime": "2026-12-05T12:00:00+03:00"}}

    @staticmethod
    def calendar_for(subject):
        binding = {"subject": subject, "calendar_id": "fixture-primary"}
        transport = SyntheticCalendarTransport(**binding)
        return transport, OwnedCalendar(transport, **binding)

    def test_create_update_invite_and_cancel_project_through_cursor(self):
        empty = self.calendar.sync()
        create = {"operation_id": "synthetic_create_001", "title": "Событие", **self.dates, "confirmed": True}
        event = self.calendar.create(**create)
        self.assertEqual(self.calendar.create(**create), event)
        current = self.calendar.sync(empty)
        self.assertEqual(current.events, (event,))
        edited = self.calendar.update(event.id, event.version, title="Правка", confirmed=True, **self.dates)
        with self.assertRaises(Rejected):
            self.calendar.cancel(event.id, event.version, confirmed=True)
        self.assertEqual(self.calendar.sync(current).events, (edited,))
        args = (event.id, edited.version, ["guest@example.test"])
        invited = self.calendar.invite_fixture(*args, confirmed=True)
        self.assertEqual(self.calendar.invite_fixture(*args, confirmed=True), invited)
        self.assertEqual(self.transport.notification_count, 1)
        with self.assertRaises(Rejected):
            self.calendar.invite_fixture(event.id, invited.version, ["guest@example.com"], confirmed=True)
        self.assertEqual(self.transport.notification_count, 1)

        other = self.calendar.create(**{**create, "operation_id": "synthetic_create_002"})
        before_cancel = self.calendar.sync(current)
        self.calendar.cancel(other.id, other.version, confirmed=True)
        self.assertEqual(self.calendar.sync(before_cancel).events, (invited,))
        with self.assertRaises(Rejected):
            self.calendar.create(**{**create, "operation_id": "synthetic_create_002"})

    def test_cursor_survives_retry_and_cannot_reuse_old_epoch(self):
        create = {"operation_id": "synthetic_create_001", "title": "Событие", **self.dates, "confirmed": True}
        committed = self.transport.insert_event

        def lose_response(*args, **kwargs):
            committed(*args, **kwargs)
            raise ProviderError(502)

        self.transport.insert_event = lose_response
        with self.assertRaises(ProviderError):
            self.calendar.create(**create)
        original = self.calendar.create(**create)
        before_restart = self.calendar.sync()
        _, restarted = self.calendar_for("fixture-user")
        replacement = restarted.create(**{**create, "operation_id": "synthetic_create_002"})
        self.assertEqual(restarted.sync(before_restart).events, (replacement,))
        _, other = self.calendar_for("other-fixture-user")
        with self.assertRaises(ProviderError):
            other.owned_event(original.id)
        self.assertNotEqual(other.create(**create).id, original.id)


if __name__ == "__main__":
    unittest.main()
