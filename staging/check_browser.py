"""End-to-end check of the container over loopback HTTPS with fixture accounts."""
import json
import secrets

from playwright.sync_api import expect, sync_playwright

URL = "https://127.0.0.1:8443"


def enter(page, address, password, action):
    page.goto(URL)
    page.locator("#email").fill(address)
    page.locator("#email-password").fill(password)
    page.get_by_role("button", name=action, exact=True).click()
    expect(page.locator("#account-name")).to_have_text(address.split("@", 1)[0])


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        # A fresh CI-only certificate. The independent health/load probes verify its trust chain.
        anna = browser.new_context(ignore_https_errors=True)
        boris = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844})
        first = anna.new_page()
        second = boris.new_page()
        password = secrets.token_urlsafe(24)
        enter(first, "anna@example.test", password, "Зарегистрироваться")
        enter(second, "boris@example.test", password, "Зарегистрироваться")
        expect(first.get_by_role("heading", name="Мой день")).to_be_visible()
        expect(first.locator("#day-tasks")).to_contain_text("Сверить план недели")
        first.locator("#tasks-tab").click()
        second.locator("#tasks-tab").click()
        row = first.locator("#rows tr").first
        row.get_by_role("button").click()
        first.locator("#edit-title").fill("Личное поручение Анны")
        first.locator("#edit-status").select_option("Выполнено")
        first.locator("#editor button[type=submit]").click()
        expect(row).to_contain_text("Личное поручение Анны")
        expect(row).to_contain_text("Выполнено")
        expect(second.locator("#rows")).to_contain_text("Сверить план недели")
        expect(second.locator("#rows")).not_to_contain_text("Личное поручение Анны")
        second.locator("#schedule-tab").click()
        expect(second.locator("#rows")).to_contain_text("Утреннее планирование")
        with second.expect_download() as download:
            second.locator("#export").click()
        data = json.loads(download.value.path().read_text())
        assert [item["title"] for item in data["tasks"]] == ["Сверить план недели"]
        first.locator("#logout").click()
        expect(first.locator("#email-form")).to_be_visible()
        enter(first, "anna@example.test", password, "Войти")
        expect(first.locator("#day-tasks")).to_contain_text("Личное поручение Анны")
        browser.close()
    print("Chromium: email signup and login, desktop/mobile, isolated rows, edit and export PASS")


if __name__ == "__main__":
    main()
