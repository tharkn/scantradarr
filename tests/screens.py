"""Look at every screen, at desktop and phone width, whatever you changed: styles are shared, so one change can break another page.

    pip install playwright && playwright install chromium
    python tests/screens.py http://127.0.0.1:8765 /tmp/screens

Prints the screens with console errors or sideways scrolling and writes one picture of each screen, named
desktop-<screen>.png and phone-<screen>.png. To see what changed, run it again on the last release (git archive vX.Y.Z | tar -x -C <folder>,
started on another port with a copy of the data folder) and compare the two folders: screens you did not change must be identical.
It needs a series with a translated file in the library."""

import json
import sys
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

base, out = sys.argv[1].rstrip("/"), sys.argv[2]
library = json.load(urllib.request.urlopen(f"{base}/api/library"))
series = next((s for s in library if any(f["translated"] and not f.get("linked") for f in s["files"])), None)
if not series:
    sys.exit("The library needs a series with a translated file.")
translated = next(f for f in series["files"] if f["translated"] and not f.get("linked"))
quoted = urllib.parse.quote(series["name"], safe="")
SCREENS = [("library", "#/"), ("series", f"#/series/{quoted}"), ("series-glossary", f"#/series/{quoted}/glossary"),
           ("review", f"#/review/{urllib.parse.quote(translated['path'], safe="")}/1"), ("check", "#/check"), ("queue", "#/activity"),
           ("history", "#/activity/history"), ("settings", "#/settings"), ("settings-schedule", "#/settings/schedule"),
           ("settings-glossary", "#/settings/glossary"), ("settings-database", "#/settings/database")]

with sync_playwright() as p:
    browser, problems = p.chromium.launch(), []
    for size, (width, height) in {"desktop": (1200, 800), "phone": (390, 844)}.items():
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: message.type == "error" and errors.append(message.text))
        for name, address in SCREENS:
            errors.clear()
            page.goto(f"{base}/{address}")
            page.reload()
            page.wait_for_timeout(1200)
            if name == "series-glossary" and page.locator("details.shared summary").count():
                page.locator("details.shared summary").click()
            sideways = page.evaluate("document.documentElement.scrollWidth > innerWidth")
            page.screenshot(path=f"{out}/{size}-{name}.png")
            if sideways or errors:
                problems.append(f"{size} {name}: {'sideways scrolling ' if sideways else ''}{errors}")
        page.close()
    browser.close()
print("\n".join(problems) or "No console errors and no sideways scrolling.")
print(f"{len(SCREENS) * 2} screens in {out}")
sys.exit(bool(problems))
