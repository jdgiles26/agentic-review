"""Browser end-to-end tests for the review console.

Run against a built UI and a live API (see scripts/e2e.sh):

    E2E_UI_URL=http://localhost:3100 pytest tests/e2e

Skipped unless E2E_UI_URL is set and Playwright is installed (`pip install -e ".[e2e]"`).
Set PLAYWRIGHT_CHROMIUM_EXECUTABLE to use an already-installed Chromium.
"""

from __future__ import annotations

import os
import re

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")
expect = playwright_api.expect

UI = os.getenv("E2E_UI_URL")
pytestmark = pytest.mark.skipif(not UI, reason="E2E_UI_URL not set")

SAMPLE_FINDING = "Secret logged"


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(UI)
    expect(page.get_by_text("agents ready")).to_be_visible(timeout=15_000)
    yield page
    page.close()
    assert not errors, errors


def _run_sample(page):
    page.get_by_role("tab", name="Paste diff").click()
    page.get_by_role("button", name="Load sample").click()
    page.get_by_role("button", name="Run review").click()
    expect(page.get_by_text(SAMPLE_FINDING).first).to_be_visible(timeout=15_000)


def test_health_pill(page):
    expect(page.get_by_role("heading", name="Review Console")).to_be_visible()
    expect(page.get_by_text("offline heuristics")).to_be_visible()


def test_tabs_follow_aria_pattern(page):
    diff_tab = page.get_by_role("tab", name="Paste diff")
    gh_tab = page.get_by_role("tab", name="GitHub PR")
    expect(diff_tab).to_have_attribute("aria-selected", "true")
    panel_id = diff_tab.get_attribute("aria-controls")
    expect(page.locator(f"#{panel_id}")).to_have_attribute("role", "tabpanel")
    expect(gh_tab).to_have_attribute("tabindex", "-1")
    diff_tab.focus()
    page.keyboard.press("ArrowRight")
    expect(gh_tab).to_be_focused()
    expect(gh_tab).to_have_attribute("aria-selected", "true")
    page.keyboard.press("Home")
    expect(diff_tab).to_be_focused()
    page.keyboard.press("ArrowLeft")  # wraps
    expect(gh_tab).to_be_focused()
    page.keyboard.press("End")
    expect(gh_tab).to_be_focused()


def test_sample_review_and_severity_filter(page):
    _run_sample(page)
    expect(page.get_by_text("src/auth.py:13")).to_be_visible()
    expect(page.get_by_text("% confidence").first).to_be_visible()
    expect(page.get_by_role("group", name="Agents involved").get_by_text("security_specialist")).to_be_visible()
    page.get_by_role("button", name=re.compile(r"^high \d+$")).click()
    expect(page.locator(".sev").filter(has_text=re.compile("^(medium|low|info)$"))).to_have_count(0)
    page.get_by_role("button", name=re.compile(r"^all \d+$")).click()


def test_github_mode_layout_and_error(page):
    page.get_by_role("tab", name="GitHub PR").click()
    expect(page.get_by_text("not configured on this API")).to_be_visible()
    expect(page.get_by_role("button", name="Fetch PR and review")).to_be_disabled()
    panel = page.locator("section.panel").first.bounding_box()
    for label in ("Owner", "Repo", "PR #"):
        box = page.get_by_label(label).bounding_box()
        assert box["x"] + box["width"] <= panel["x"] + panel["width"], f"{label} input overflows panel"
    bg = page.get_by_label("Owner").evaluate("e => getComputedStyle(e).backgroundColor")
    assert bg == "rgb(11, 13, 18)", f"Owner input is unstyled ({bg})"
    page.get_by_label("Owner").fill("acme")
    page.get_by_label("Repo").fill("widgets")
    page.get_by_label("PR #").fill("7")
    page.get_by_role("button", name="Fetch PR and review").click()
    expect(page.locator(".banner.bad")).to_contain_text("GITHUB_TOKEN not configured", timeout=10_000)


def test_load_diff_from_file(page, tmp_path):
    patch = tmp_path / "change.patch"
    patch.write_text("--- a/app.py\n+++ b/app.py\n@@ -0,0 +1 @@\n+result = eval(user_input)\n")
    page.get_by_label("Load diff from file").set_input_files(str(patch))
    expect(page.get_by_label("Unified diff")).to_have_value(re.compile(r"eval\(user_input\)"))
    page.get_by_role("button", name="Run review").click()
    expect(page.get_by_text("Dynamic code execution")).to_be_visible(timeout=15_000)


def test_recent_reviews_reopen_a_past_review(page, browser):
    _run_sample(page)
    history = page.get_by_role("region", name="Recent reviews")
    expect(history.get_by_role("button").first).to_be_visible(timeout=10_000)

    fresh = browser.new_page(viewport={"width": 1280, "height": 900})
    fresh.goto(UI)
    recent = fresh.get_by_role("region", name="Recent reviews")
    expect(recent.get_by_role("button").first).to_be_visible(timeout=15_000)
    recent.get_by_role("button").first.click()
    expect(fresh.get_by_text(SAMPLE_FINDING).first).to_be_visible(timeout=10_000)
    fresh.close()


def test_phone_layout(browser):
    mobile = browser.new_page(viewport={"width": 390, "height": 844})
    mobile.goto(UI)
    expect(mobile.get_by_role("heading", name="Review Console")).to_be_visible()
    overflow = mobile.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, f"horizontal overflow on mobile: {overflow}px"
    title = mobile.get_by_role("heading", name="Review Console").bounding_box()
    assert title["height"] < 60, f"title wraps ({title['height']}px)"
    mobile.close()
