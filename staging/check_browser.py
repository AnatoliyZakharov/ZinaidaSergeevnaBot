"""End-to-end check of the container over loopback HTTPS with fixture accounts."""
import json
import subprocess
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

URL = "https://127.0.0.1:8443"
STAGING = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "--env-file", "runtime/.env", "-f", "compose.yml"]


def telegram(actor, command):
    subprocess.run(
        [*COMPOSE, "exec", "-T", "workspace", "python", "-m", "saas_demo", "telegram",
         "--db", "/data/workspace.sqlite", "--actor", str(actor), "--text", command],
        cwd=STAGING, stdout=subprocess.DEVNULL, check=True,
    )


def login(page, actor, name):
    page.goto(URL)
    page.locator("#actor").select_option(str(actor))
    page.locator("#start-link").click()
    code = page.locator("#command-value")
    expect(code).to_contain_text("/web_link")
    telegram(actor, code.inner_text().strip())
    page.locator("#finish-link").click()
    expect(page.locator("#account-name")).to_have_text(name)


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        # A fresh CI-only certificate. The independent health/load probes verify its trust chain.
        anna = browser.new_context(ignore_https_errors=True)
        boris = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844})
        first = anna.new_page()
        second = boris.new_page()
        login(first, 1, "Анна")
        login(second, 2, "Борис")
        expect(first.locator("#rows")).to_contain_text("Анна")
        expect(first.locator("#rows")).not_to_contain_text("Борис")
        expect(second.locator("#rows")).to_contain_text("Борис")
        expect(second.locator("#rows")).not_to_contain_text("Анна")
        row = first.locator("#rows tr").first
        row.get_by_role("button").click()
        first.locator("#edit-status").select_option("Выполнено")
        first.locator("#editor button[type=submit]").click()
        expect(row).to_contain_text("Выполнено")
        telegram(1, "/task_status 102 1 Выполнено")
        first.reload()
        expect(first.locator("#rows tr").nth(1)).to_contain_text("Выполнено")
        second.locator("#schedule-tab").click()
        expect(second.locator("#rows")).to_contain_text("Утреннее планирование")
        with second.expect_download() as download:
            second.locator("#export").click()
        data = json.loads(download.value.path().read_text())
        assert all(item["id"] // 100 == 2 for rows in data.values() for item in rows)
        browser.close()
    print("Chromium: desktop and mobile, link, scoped rows, edit, shared command, export PASS")


if __name__ == "__main__":
    main()
