"""Publish a separately verified synthetic migration candidate without touching the starting DB."""
from pathlib import Path
from tempfile import TemporaryDirectory

from demo_core import Rejected, Workspace
import neuroday_google_tasks
from staging import migrate_legacy_contacts, migrate_legacy_google_tasks, migrate_legacy_protocol_tasks
from staging import schedule_utc_dry_run
from staging.backup import copy_workspace


def publish_fixture_candidate(source: Workspace, destination, steps):
    """Run explicit offline migration steps on a private candidate, then atomically publish it.

    A failed step discards the candidate. A successful result never replaces an
    existing destination. No rollback operation changes the input SQLite.
    """
    source.require_fixture_writes()
    destination = Path(destination).absolute()
    with TemporaryDirectory(prefix=".neuroday-migration-", dir=destination.parent) as temp:
        candidate = Workspace(Path(temp) / "workspace.sqlite")
        copy_workspace(source.path, candidate.path, restore=True)
        candidate.require_fixture_writes()
        results = [step(candidate) for step in steps]
        copy_workspace(candidate.path, destination, restore=True)
    return results


def rehearse_legacy_workspace(source, destination, legacy, bindings, google_subjects, protocol_targets,
                              *, historical_zones=None):
    """Apply the supported legacy sources as a single offline rehearsal."""
    source.require_fixture_writes()
    if google_subjects.keys() - bindings.keys():
        raise Rejected(400, "Для Google-аккаунта требуется сопоставление владельца.")
    bindings = dict(bindings)
    protocol_targets = dict(protocol_targets)
    google_bindings = {owner: (bindings[owner], subject) for owner, subject in google_subjects.items()}
    contacts = migrate_legacy_contacts.plan(legacy, bindings)
    google = migrate_legacy_google_tasks.plan(legacy, google_bindings)
    incoming = migrate_legacy_protocol_tasks.plan(legacy, bindings, protocol_targets)
    if len({report["source_sha256"] for report in (contacts, google, incoming)}) != 1:
        raise Rejected(409, "Исходная копия изменилась во время подготовки плана.")
    if contacts["issues"] or any(report["issues"].keys() - {"other_sources"} for report in (google, incoming)):
        raise Rejected(409, "В плане есть неподтверждённые записи.")
    if (google["issues"].get("other_sources", 0) != incoming["planned"]
            or incoming["issues"].get("other_sources", 0) != google["planned"]):
        raise Rejected(409, "В источнике есть типы задач без сценария переноса.")

    schedule = None
    if historical_zones is not None:
        historical_zones = dict(historical_zones)
        schedule = schedule_utc_dry_run.plan(source.path, historical_zones)
        if schedule["blocked"]:
            raise Rejected(409, "Историческим встречам требуется ручное сопоставление времени.")

    def apply(candidate):
        neuroday_google_tasks.prepare(candidate)
        report = {
            "contacts": migrate_legacy_contacts.apply_fixture(candidate, legacy, bindings, contacts["fingerprint"]),
            "googleTasks": migrate_legacy_google_tasks.apply_fixture(
                candidate, legacy, google_bindings, google["fingerprint"],
            ),
            "incomingTasks": migrate_legacy_protocol_tasks.apply_fixture(
                candidate, legacy, bindings, protocol_targets, incoming["fingerprint"],
            ),
        }
        if schedule is not None:
            report["historicalSchedule"] = schedule_utc_dry_run.apply_fixture(
                candidate, historical_zones, schedule["source_fingerprint"],
            )
        return report

    result, = publish_fixture_candidate(source, destination, [apply])
    return result
