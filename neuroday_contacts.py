"""Tenant-scoped address book commands shared by the Neuroday workspace."""

from datetime import date
import re
import unicodedata

from demo_core import Rejected

FIELDS = ("first_name", "last_name", "email", "phone", "telegram")
LIMITS = dict(zip(FIELDS, (120, 120, 254, 64, 120)))
PUBLIC_COLUMNS = "id, version, first_name, last_name, email, phone, telegram, birth_day, birth_month, birth_year, category"
PROFILE = {"birth_day", "birth_month", "birth_year", "category"}
EMAIL = re.compile(
    r"[a-zA-Z0-9!#$%&'*+\-/=?^_`{|}~]+(?:\.[a-zA-Z0-9!#$%&'*+\-/=?^_`{|}~]+)*"
    r"@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
)


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            space INTEGER NOT NULL REFERENCES spaces(id),
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            telegram TEXT NOT NULL,
            name_key TEXT NOT NULL,
            first_key TEXT NOT NULL,
            last_key TEXT NOT NULL,
            email_key TEXT NOT NULL,
            search_key TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1)""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(web_contacts)")}
        for column, definition in (
            ("birth_day", "INTEGER"), ("birth_month", "INTEGER"), ("birth_year", "INTEGER"),
            ("category", "TEXT NOT NULL DEFAULT 'personal'"),
        ):
            if column not in columns:
                db.execute(f"ALTER TABLE web_contacts ADD COLUMN {column} {definition}")
        db.execute("""CREATE INDEX IF NOT EXISTS web_contacts_space_name
            ON web_contacts(space, name_key, id)""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_birthday_greetings (
            contact INTEGER PRIMARY KEY REFERENCES web_contacts(id) ON DELETE CASCADE,
            day TEXT NOT NULL)""")


def birthdays(workspace, account):
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        return [dict(row) for row in db.execute("""SELECT c.id,first_name,last_name,
            birth_day,birth_month,category AS visibility,g.day AS greeted
            FROM web_contacts c LEFT JOIN web_birthday_greetings g ON g.contact=c.id
            WHERE c.space=? AND c.birth_day IS NOT NULL AND c.birth_month IS NOT NULL
            ORDER BY name_key,c.id""", (space,))]


def set_greeting(workspace, account, contact_id, day, greeted):
    try:
        occurrence = date.fromisoformat(day)
        if occurrence.isoformat() != day or type(greeted) is not bool:
            raise ValueError
    except (ValueError, TypeError):
        raise Rejected(400, "Укажите дату и отметку поздравления.") from None
    with workspace.connect(write=True) as db:
        space = workspace.actor(db, account)["space"]
        contact = db.execute("SELECT birth_day,birth_month FROM web_contacts WHERE space=? AND id=?",
                             (space, contact_id)).fetchone()
        if contact is None:
            raise Rejected(404, "Контакт не найден.")
        if (occurrence.day, occurrence.month) != tuple(contact):
            raise Rejected(409, "Дата рождения контакта изменилась.")
        if greeted:
            db.execute("INSERT INTO web_birthday_greetings VALUES (?,?) ON CONFLICT(contact) DO UPDATE SET day=excluded.day",
                       (contact_id, day))
        else:
            db.execute("DELETE FROM web_birthday_greetings WHERE contact=? AND day=?", (contact_id, day))


def _key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise Rejected(400, "Проверьте заполнение полей контакта.")
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in value):
        raise Rejected(400, "Проверьте заполнение полей контакта.")
    return value.strip()


def _contact_fields(payload):
    if not isinstance(payload, dict) or payload.keys() - LIMITS.keys():
        raise Rejected(400, "Неизвестное поле контакта.")
    first, last, email, phone, telegram = (
        _text(payload.get(field, ""), LIMITS[field]) for field in FIELDS
    )
    if not first:
        raise Rejected(400, "Введите имя контакта.")
    if not EMAIL.fullmatch(email) or len(email.partition("@")[0]) > 64:
        raise Rejected(400, "Введите корректный email контакта.")
    full_name = _key(f"{first} {last}")
    search = _key(" ".join((first, last, email, phone, telegram)))
    return (first, last, email, phone, telegram, full_name, _key(first), _key(last), _key(email), search)


def list_contacts(workspace, account, query=""):
    terms = _key(_text(query, 120)).split()
    # Only predefined clauses are interpolated. User values are SQL parameters.
    conditions = " AND instr(search_key, ?) > 0" * len(terms)
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        return [dict(row) for row in db.execute(f"""SELECT {PUBLIC_COLUMNS} FROM web_contacts
            WHERE space=?{conditions} ORDER BY name_key, id""", (space, *terms))]


def resolve_contact(workspace, account, name):
    """Resolve exact contact names only. Ask the caller to disambiguate any tie."""
    key = _key(_text(name, 254))
    if not key:
        return None
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        rows = db.execute(f"""SELECT {PUBLIC_COLUMNS} FROM web_contacts WHERE space=?
            AND (name_key=? OR first_key=? OR last_key=? OR email_key=?) LIMIT 2""",
                          (space, key, key, key, key)).fetchall()
        if len(rows) > 1:
            raise Rejected(409, "Найдено несколько контактов. Уточните имя или email.")
        return dict(rows[0]) if rows else None


def _split_profile(payload):
    if not isinstance(payload, dict):
        raise Rejected(400, "Проверьте заполнение полей контакта.")
    return ({key: value for key, value in payload.items() if key not in PROFILE},
            {key: value for key, value in payload.items() if key in PROFILE})


def _save_profile(db, contact, profile):
    values = {**contact, **profile}
    day, month, year = (values[key] for key in ("birth_day", "birth_month", "birth_year"))
    if any(value is not None and type(value) is not int for value in (day, month, year)):
        raise Rejected(400, "Укажите корректную дату рождения.")
    if any(value is not None for value in (day, month, year)):
        try:
            date(2000 if year is None else year, month, day)
        except (ValueError, TypeError):
            raise Rejected(400, "Укажите корректные день и месяц рождения.") from None
    if values["category"] not in ("personal", "work"):
        raise Rejected(400, "Укажите категорию контакта.")
    return dict(db.execute(f"""UPDATE web_contacts SET birth_day=?,birth_month=?,birth_year=?,category=?
        WHERE id=? RETURNING {PUBLIC_COLUMNS}""",
                           (day, month, year, values["category"], contact["id"])).fetchone())


def create_contact(workspace, account, payload):
    fields, profile = _split_profile(payload)
    fields = _contact_fields(fields)
    with workspace.connect(write=True) as db:
        space = workspace.actor(db, account)["space"]
        contact = insert_contact(db, space, fields)
        return _save_profile(db, contact, profile) if profile else contact


def insert_contact(db, space, fields):
    result = db.execute(f"""INSERT INTO web_contacts(space, first_name, last_name, email,
        phone, telegram, name_key, first_key, last_key, email_key, search_key)
        VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING {PUBLIC_COLUMNS}""", (space, *fields))
    return dict(result.fetchone())

def _require_current(db, space, contact_id, version):
    if (type(contact_id) is not int or not 1 <= contact_id < 2**63
            or type(version) is not int or not 1 <= version < 2**63 - 1):
        raise Rejected(400, "Укажите допустимый контакт и его версию.")
    row = db.execute("SELECT version FROM web_contacts WHERE space=? AND id=?",
                     (space, contact_id)).fetchone()
    if row is None:
        raise Rejected(404, "Контакт не найден.")
    if row["version"] != version:
        raise Rejected(409, "Контакт изменился. Обновите данные перед сохранением.")


def update_contact(workspace, account, contact_id, version, payload):
    fields, profile = _split_profile(payload)
    fields = _contact_fields(fields)
    with workspace.connect(write=True) as db:
        space = workspace.actor(db, account)["space"]
        _require_current(db, space, contact_id, version)
        result = db.execute(f"""UPDATE web_contacts SET first_name=?, last_name=?, email=?, phone=?,
            telegram=?, name_key=?, first_key=?, last_key=?, email_key=?, search_key=?, version=version+1
            WHERE space=? AND id=? AND version=? RETURNING {PUBLIC_COLUMNS}""",
                            (*fields, space, contact_id, version))
        contact = dict(result.fetchone())
        return _save_profile(db, contact, profile) if profile else contact


def delete_contact(workspace, account, contact_id, version):
    with workspace.connect(write=True) as db:
        space = workspace.actor(db, account)["space"]
        _require_current(db, space, contact_id, version)
        db.execute("DELETE FROM web_contacts WHERE space=? AND id=? AND version=?", (space, contact_id, version))
