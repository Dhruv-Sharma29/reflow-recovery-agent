/**
 * Layout regression checks.
 *
 * Measures the rendered page rather than trusting the CSS, because the two
 * faults this file was written for were both invisible in source: an `auto`
 * margin quietly defeating the top bar's `space-between`, and a header action
 * aligned to the top of a heading *block* instead of the heading's baseline.
 *
 * Runs with or without a backend. Anything that needs live data asserts only
 * when that element actually rendered, so the suite stays honest instead of
 * passing because a component was absent.
 */

import { expect, test } from "@playwright/test";

/** Widths that matter: desktop, laptop, tablet, and the narrowest phone. */
const WIDTHS = [1440, 1280, 1024, 820, 640, 390];

test.describe("layout", () => {
  for (const width of WIDTHS) {
    test(`the page never scrolls sideways at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await page.goto("/");
      await page.waitForTimeout(400);

      const { scrollW, clientW, offenders } = await page.evaluate(() => {
        const de = document.documentElement;
        const offenders: string[] = [];
        document.querySelectorAll("*").forEach((el) => {
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.right > de.clientWidth + 1) {
            const cls = (el.className || "").toString().split(" ")[0];
            offenders.push(`${el.tagName.toLowerCase()}.${cls}`);
          }
        });
        return { scrollW: de.scrollWidth, clientW: de.clientWidth, offenders };
      });

      expect(offenders, `elements past the right edge: ${offenders.join(", ")}`)
        .toEqual([]);
      expect(scrollW).toBeLessThanOrEqual(clientW + 1);
    });
  }

  test("top bar items share one vertical centre", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");
    await page.waitForTimeout(600);

    const centres = await page.evaluate(() =>
      [".ai-pill", ".ticker", ".topbar__controls"]
        .map((sel) => {
          const el = document.querySelector(sel);
          if (!el) return null;
          const r = el.getBoundingClientRect();
          return { sel, centre: r.top + r.height / 2 };
        })
        .filter(Boolean),
    );

    expect(centres.length).toBeGreaterThan(1);
    const first = centres[0]!.centre;
    for (const item of centres) {
      // Sub-pixel drift is fine; anything more reads as misaligned.
      expect(Math.abs(item!.centre - first), item!.sel).toBeLessThanOrEqual(1);
    }
  });

  test("status reads left, actions sit flush right", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");
    await page.waitForTimeout(800);

    const m = await page.evaluate(() => {
      const pill = document.querySelector(".ai-pill");
      const ticker = document.querySelector(".ticker");
      const controls = document.querySelector(".topbar__controls");
      const bar = document.querySelector(".masthead");
      if (!pill || !ticker || !controls || !bar) return null;
      const pad = parseFloat(getComputedStyle(bar).paddingRight);
      return {
        statusGap: ticker.getBoundingClientRect().left - pill.getBoundingClientRect().right,
        rightSlack:
          bar.getBoundingClientRect().right - pad - controls.getBoundingClientRect().right,
      };
    });

    test.skip(m === null, "ticker needs a backend to render");
    // The two status items read as one group, not stranded apart.
    expect(m!.statusGap).toBeLessThan(48);
    // Actions end exactly at the masthead's padding edge.
    expect(Math.abs(m!.rightSlack)).toBeLessThanOrEqual(1);
  });

  test("the hero's actions stay inside the statement", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");
    await page.waitForTimeout(600);

    const m = await page.evaluate(() => {
      const box = document.querySelector(".statement");
      const btn = document.querySelector('[data-testid="open-guided-demo"]');
      if (!box || !btn) return null;
      const a = box.getBoundingClientRect();
      const b = btn.getBoundingClientRect();
      return { inside: b.right <= a.right + 1 && b.bottom <= a.bottom + 1 };
    });

    expect(m).not.toBeNull();
    expect(m!.inside).toBe(true);
  });

  test("KPI tiles form one even row", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");
    await page.waitForTimeout(600);

    const tiles = await page.evaluate(() => {
      const row = document.querySelector(".kpi-row");
      if (!row) return null;
      return Array.from(row.children).map((c) => {
        const r = c.getBoundingClientRect();
        return { top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) };
      });
    });

    expect(tiles).not.toBeNull();
    const [first, ...rest] = tiles!;
    for (const tile of rest) {
      expect(tile.top).toBe(first.top);
      expect(Math.abs(tile.w - first.w)).toBeLessThanOrEqual(1);
      expect(Math.abs(tile.h - first.h)).toBeLessThanOrEqual(1);
    }
  });
});
