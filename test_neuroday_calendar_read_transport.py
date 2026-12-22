"""Verify HTTPS contract and OwnedCalendar integration without opening a socket."""
import json
import unittest
from urllib.parse import parse_qs, urlsplit

from demo_core import Rejected
from neuroday_calendar_read_transport import (
    EVENTS, HOST, MAX_BODY, CalendarReadTransport, CalendarWriteTransport, HttpsCalendarClient, VerifiedPrimary,
)
from neuroday_google_calendar import OwnedCalendar, ProviderError
from test_neuroday_google_calendar import event


class Response:
    def __init__(self, status, value=None, *, content_type="application/json"):
        self.status = status
        self.body = json.dumps(value).encode()
        self.content_type = content_type
        self.reads = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def getheader(self, name, default):
        return self.content_type if name == "Content-Type" else default

    def read(self, size):
        self.reads.append(size)
        return self.body[:size]


class CalendarConnection:
    def __init__(self, host, timeout, response):
        self.host = host
        self.timeout = timeout
        self.response = response
        self.call = None
        self.closed = False

    def request(self, method, target, headers, body=None):
        self.call = method, target, headers
        self.request_body = body

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class CalendarReadTransportTest(unittest.TestCase):
    def setUp(self):
        self.resolved = []
        self.connections = []
        self.responses = []
        self.credential = VerifiedPrimary("sub", "primary", "synthetic-token", owns_primary=True)

    def resolve(self):
        self.resolved.append(True)
        return self.credential

    def connect(self, host, timeout):
        connection = CalendarConnection(host, timeout, self.responses.pop(0))
        self.connections.append(connection)
        return connection

    def transport(self, enabled=True):
        return CalendarReadTransport(self.resolve, subject="sub", calendar_id="primary",
                                     enabled=enabled,
                                     client=HttpsCalendarClient(connection_factory=self.connect))

    def test_owned_calendar_writer_requires_event_approval_and_never_notifies(self):
        reader = self.transport()
        writer = CalendarWriteTransport(reader, approved=True, guard=lambda: None,
                                        event_allowed=lambda verb, event_id: event_id == "allowed",
                                        connection_factory=self.connect)
        calendar = OwnedCalendar(writer, subject="sub", calendar_id="primary")
        self.responses = [Response(200, event("allowed")), Response(412, {"error": "private"})]
        changes = {"title": "Сдвиг", "start": event("allowed")["start"], "end": event("allowed")["end"]}
        with self.assertRaises(ProviderError) as error:
            calendar.update("allowed", '"v1"', confirmed=True, **changes)
        self.assertEqual(error.exception.status, 412)
        call = self.connections[-1]
        method, target, headers = call.call
        self.assertEqual((method, target, headers["If-Match"]), ("PATCH", EVENTS + "/allowed?sendUpdates=none", '"v1"'))
        self.assertEqual(json.loads(call.request_body)["summary"], "Сдвиг")
        self.assertNotIn("private", str(error.exception))
        for target, updates in (("foreign", "none"), ("allowed", "all")):
            with self.assertRaises(Rejected):
                writer.delete_event("primary", target, if_match='"v1"', send_updates=updates)
        self.assertEqual(len(self.connections), 2)
        with self.assertRaises(Rejected):
            CalendarWriteTransport(reader).get_event("primary", "allowed")

    def test_paged_primary_sync_only_fetches_supported_fields_with_fixed_host(self):
        self.responses = [
            Response(200, {"accessRole": "owner", "items": [event("own")], "nextPageToken": "p&q=#"}),
            Response(200, {"accessRole": "owner", "items": [event("foreign", organizer={"self": False})],
                           "nextSyncToken": "next"}),
            Response(200, {"accessRole": "owner", "items": [], "nextSyncToken": "final"}),
        ]
        calendar = OwnedCalendar(self.transport(), subject="sub", calendar_id="primary")
        original = calendar.sync()
        final = calendar.sync(original)
        self.assertEqual([x.id for x in final.events], ["own"])
        self.assertEqual(final.cursor, "final")
        expected = [{}, {"pageToken": ["p&q=#"]}, {"syncToken": ["next"]}]
        for connection, pagination in zip(self.connections, expected):
            self.assertTrue(connection.closed)
            self.assertEqual(connection.host, HOST)
            method, target, headers = connection.call
            self.assertEqual(method, "GET")
            parts = urlsplit(target)
            self.assertEqual((parts.path, parts.netloc), (EVENTS, ""))
            params = parse_qs(parts.query)
            self.assertEqual(params["singleEvents"], ["true"])
            self.assertEqual(params["showDeleted"], ["true"])
            self.assertIn("description", params["fields"][0])
            self.assertIn("attendees(displayName,email)", params["fields"][0])
            self.assertNotIn("attachments", params["fields"][0])
            self.assertEqual({k: v for k, v in params.items() if k.endswith("Token")}, pagination)
            self.assertEqual(headers["Authorization"], "Bearer synthetic-token")
        self.assertEqual(self.resolved, [True])
        self.assertNotIn("synthetic-token", repr(self.credential))

    def test_disabled_wrong_subject_owner_and_mutations_fail_before_request(self):
        with self.assertRaises(Rejected):
            self.transport(enabled=False).primary_identity()
        self.assertEqual(self.resolved, [])
        transport = self.transport()
        for value in (VerifiedPrimary("other", "primary", "test", True),
                      VerifiedPrimary("sub", "other", "test", True),
                      VerifiedPrimary("sub", "primary", "test", False),
                      VerifiedPrimary("sub", "primary", "token\r\nX-Evil: value", True)):
            self.credential = value
            with self.assertRaises(Rejected):
                transport.list_events("primary", sync_token=None, page_token=None,
                                      single_events=True, show_deleted=True)
        for write in (transport.insert_event, transport.patch_event, transport.delete_event):
            with self.assertRaises(Rejected):
                write("primary", "item")
        for calendar, item in (("shared", "safe"), ("primary", "../safe"), ("primary", "safe?x=1")):
            with self.assertRaises(Rejected):
                transport.get_event(calendar, item)
        self.assertEqual(self.connections, [])

    def test_410_rebuild_redirect_and_response_size_are_safe(self):
        redirect = Response(307)
        large = Response(200)
        large.body = b" " * (MAX_BODY + 1)
        self.responses = [
            Response(200, {"accessRole": "owner", "items": [event("old")], "nextSyncToken": "old"}),
            Response(410, {"error": "Provider-private body"}),
            Response(200, {"accessRole": "owner", "items": [event("new")], "nextSyncToken": "new"}),
            redirect, large,
            Response(200, {"accessRole": "writer", "items": []}),
        ]
        transport = self.transport()
        calendar = OwnedCalendar(transport, subject="sub", calendar_id="primary")
        self.assertEqual([x.id for x in calendar.sync(calendar.sync()).events], ["new"])
        with self.assertRaises(ProviderError) as error:
            transport.get_event("primary", "item")
        self.assertEqual(error.exception.status, 502)
        self.assertEqual(redirect.reads, [])
        with self.assertRaises(ProviderError):
            transport.get_event("primary", "item")
        self.assertEqual(large.reads, [MAX_BODY + 1])
        with self.assertRaises(Rejected):
            calendar.sync()
        self.assertEqual(len(self.connections), 6)


if __name__ == "__main__":
    unittest.main()
