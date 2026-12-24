from pathlib import Path
import tempfile
import unittest

from demo_core import Rejected, Workspace
import neuroday_contacts as contacts


class ContactsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Workspace(Path(temp.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        contacts.prepare(self.workspace)

    def add(self, account=1, **values):
        return contacts.create_contact(self.workspace, account, {
            "first_name": "Алёна", "last_name": "Иванова", "email": "alena@example.test", **values,
        })

    def test_clash_detected_without_losing_edits_or_reusing_identity(self):
        original = self.add(phone="+7 000 000-00-00", telegram="@test_contact")
        changes = {field: original[field] for field in contacts.FIELDS}
        changes["last_name"] = "Тестовая"
        edited = contacts.update_contact(self.workspace, 1, original["id"], 1, changes)
        self.assertEqual(edited["id"], original["id"])
        self.assertEqual(edited["version"], 2)
        with self.assertRaises(Rejected) as rejected:
            contacts.update_contact(self.workspace, 1, original["id"], 1, changes)
        self.assertEqual(rejected.exception.status, 409)
        with self.assertRaises(Rejected) as rejected:
            contacts.delete_contact(self.workspace, 1, original["id"], 1)
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(contacts.list_contacts(self.workspace, 1), [edited])
        contacts.delete_contact(self.workspace, 1, original["id"], 2)
        later = self.add()
        self.assertGreater(later["id"], original["id"])

    def test_tenant_scope_and_idempotent_prepare(self):
        original = self.add()
        other = self.add(2, email="second@example.test")
        contacts.prepare(self.workspace)
        self.assertEqual(contacts.list_contacts(self.workspace, 1), [original])
        self.assertEqual(contacts.list_contacts(self.workspace, 2), [other])
        with self.assertRaises(Rejected) as rejected:
            contacts.update_contact(self.workspace, 2, original["id"], 1, {
                "first_name": "Чужой", "email": "other@example.test",
            })
        self.assertEqual(rejected.exception.status, 404)
        with self.assertRaises(Rejected) as rejected:
            contacts.delete_contact(self.workspace, 2, original["id"], 1)
        self.assertEqual(rejected.exception.status, 404)

    def test_search_and_resolution_use_scoped_canonical_full_name(self):
        original = self.add(telegram="@alena_example")
        self.add(2, last_name="Петрова", email="second@example.test")
        self.assertEqual(contacts.list_contacts(self.workspace, 1, "ИВАНОВА алЁна"), [original])
        self.assertEqual(contacts.list_contacts(self.workspace, 1, "@ALENA_EXAMPLE"), [original])
        self.assertEqual(contacts.list_contacts(self.workspace, 1, "%"), [])
        self.assertEqual(contacts.list_contacts(self.workspace, 1, "' OR 1=1 --"), [])
        self.assertEqual(contacts.resolve_contact(self.workspace, 1, "АЛЁНА"), original)
        self.assertIsNone(contacts.resolve_contact(self.workspace, 1, "ПЕТРОВА"))
        self.add(last_name="Сидорова", email="distinct@example.test")
        with self.assertRaises(Rejected) as rejected:
            contacts.resolve_contact(self.workspace, 1, "Алёна")
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(contacts.resolve_contact(self.workspace, 1, "алёна иванова"), original)
        self.assertIsNone(contacts.resolve_contact(self.workspace, 1, "алё"))

    def test_invalid_payloads_do_not_create_contacts(self):
        for values in ({"first_name": "\nИмя"}, {"first_name": "  "}, {"email": "bad@"},
                       {"email": "name@example.test\r\nBcc: x@example.test"},
                       {"phone": 42}, {"space": 2}):
            with self.subTest(fields=tuple(values)), self.assertRaises(Rejected):
                self.add(**values)
        self.assertEqual(contacts.list_contacts(self.workspace, 1), [])

    def test_optional_birth_year_and_category_survive_legacy_edit(self):
        contact = self.add(birth_day=29, birth_month=2, category="work")
        changes = {field: contact[field] for field in contacts.FIELDS}
        edited = contacts.update_contact(self.workspace, 1, contact["id"], 1, changes)
        self.assertEqual((edited["birth_day"], edited["birth_month"], edited["birth_year"], edited["category"]),
                         (29, 2, None, "work"))
        with self.assertRaises(Rejected):
            contacts.update_contact(self.workspace, 1, contact["id"], 2, {**changes, "birth_year": 2025})
        self.assertEqual(contacts.list_contacts(self.workspace, 1), [edited])
        self.assertEqual(contacts.list_contacts(self.workspace, 2), [])

    def test_birthday_projection_and_greetings_are_scoped(self):
        contact = self.add(birth_day=29, birth_month=2, birth_year=2000, category="work")
        projected, = contacts.birthdays(self.workspace, 1)
        self.assertNotIn("birth_year", projected)
        self.assertNotIn("email", projected)
        self.assertEqual(contacts.birthdays(self.workspace, 2), [])
        with self.assertRaises(Rejected):
            contacts.set_greeting(self.workspace, 2, contact["id"], "2028-02-29", True)
        contacts.set_greeting(self.workspace, 1, contact["id"], "2028-02-29", True)
        self.assertEqual(contacts.birthdays(self.workspace, 1)[0]["greeted"], "2028-02-29")
        contacts.set_greeting(self.workspace, 1, contact["id"], "2028-02-29", False)
        self.assertIsNone(contacts.birthdays(self.workspace, 1)[0]["greeted"])
