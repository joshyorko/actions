/* eslint-disable import/no-extraneous-dependencies */
import { expect, test, type Page } from "@playwright/test";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { readFileSync, mkdirSync, writeFileSync, existsSync } from "node:fs";
import { request as httpRequest } from "node:http";
import { connect } from "node:net";
import { join, relative, resolve } from "node:path";

const root = process.cwd();
const output = join(
  root,
  process.env.PRODUCT_EVIDENCE_OUTPUT_DIR || "reports/product-evidence",
);
const sourceSha = execFileSync("git", ["rev-parse", "HEAD"], {
  encoding: "utf8",
}).trim();
const runtimeSha = createHash("sha256")
  .update(readFileSync(join(root, "dist/index.html")))
  .digest("hex");
const canvasArtifactSha = createHash("sha256")
  .update(readFileSync(join(root, "dist-canvas/artifact-manifest.json")))
  .update("\n")
  .update(readFileSync(join(root, "dist-canvas/sbom.json")))
  .digest("hex");
const records: Array<Record<string, unknown>> = [];
const runtimeOrigin = "http://127.0.0.1:4175";
type Body = string | Buffer | readonly (string | Buffer)[];

const boundedHttpRequest = (
  path: string,
  headers: Record<string, string>,
  body: Body = "",
  chunked = false,
) =>
  new Promise<{ status: number; body: string }>((resolveProbe, reject) => {
    let settled = false;
    const finish = (callback: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      callback();
    };
    const client = httpRequest(
      {
        host: "127.0.0.1",
        port: 4175,
        path,
        method: "GET",
        headers,
      },
      (response) => {
        const chunks: Buffer[] = [];
        response.on("data", (chunk: Buffer) => chunks.push(chunk));
        response.on("end", () =>
          finish(() =>
            resolveProbe({
              status: response.statusCode || 0,
              body: Buffer.concat(chunks).toString(),
            }),
          ),
        );
      },
    );
    const timer = setTimeout(() => {
      client.destroy();
      finish(() => reject(new Error(`HTTP body probe timed out: ${path}`)));
    }, 900);
    client.once("error", (error) => finish(() => reject(error)));
    if (chunked) {
      for (const chunk of Array.isArray(body) ? body : [body])
        client.write(chunk);
      client.end();
    } else {
      client.end(body as string | Buffer);
    }
  });

const boundedRawRequest = (raw: string) =>
  new Promise<string>((resolveProbe, reject) => {
    let settled = false;
    let response = "";
    const socket = connect(4175, "127.0.0.1");
    const finish = (callback: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      socket.destroy();
      callback();
    };
    const timer = setTimeout(() => {
      finish(() => reject(new Error("Raw body probe timed out")));
    }, 900);
    socket.once("connect", () => socket.end(raw));
    socket.on("data", (chunk) => {
      response += chunk.toString();
    });
    socket.once("close", () => finish(() => resolveProbe(response)));
    socket.once("error", (error) => finish(() => reject(error)));
  });

const responseDetail = (body: string) => JSON.parse(body).detail as string;
const rawStatus = (response: string) =>
  Number(response.match(/^HTTP\/1\.1 (\d+)/)?.[1] || 0);

const capture = async (
  page: Page,
  route: string,
  state: string,
  theme: "light" | "dark",
  viewport: { width: number; height: number },
) => {
  await page.setViewportSize(viewport);
  await page.addInitScript((value) => {
    localStorage.setItem("view-settings", JSON.stringify({ theme: value }));
  }, theme);
  await page.goto(route, { waitUntil: "domcontentloaded" });
  await expect(page).toHaveURL(new RegExp(`${route.replaceAll("/", "\\/")}$`));
  const expected =
    state === "loaded"
      ? route === "/actions"
        ? "Action Packages"
        : route === "/runs"
          ? "Run History"
          : "Run #"
      : state === "empty"
        ? "No actions available yet"
        : state === "loading"
          ? "Loading actions..."
          : "Unable to load action packages";
  await expect(page.locator("body")).toContainText(expected);
  if (state === "loaded" && route === "/actions") {
    const catalog = page.getByRole("region", { name: "Native MCP catalog" });
    await expect(catalog).toContainText("fixture-catalog-v1");
    await expect(catalog).toContainText("Direct tool only");
  }
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.keyboard.press("Tab");
  await page.evaluate(async () => {
    await document.fonts.ready;
    const finite = document.getAnimations().filter(animation =>
      animation.playState === "running" && Number.isFinite(animation.effect?.getComputedTiming().endTime)
    );
    await Promise.allSettled(finite.map(animation => animation.finished));
    await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  });
  const screenshot = `${route.slice(1).replaceAll("/", "-")}-${state}-${theme}-${viewport.width}x${viewport.height}.png`;
  const screenshotPath = join(output, screenshot);
  await page.screenshot({
    path: screenshotPath,
    animations: "disabled",
    caret: "hide",
    fullPage: true,
  });
  records.push({
    schema: 1,
    source_sha: sourceSha,
    artifact_sha256: runtimeSha,
    canvas_artifact_sha256: canvasArtifactSha,
    route,
    viewport,
    theme,
    fixture: "runtime-product-evidence-v1",
    state,
    claim: `Runtime ${route} rendered fixture-backed ${state} data`,
    screenshot,
    screenshot_sha256: createHash("sha256")
      .update(readFileSync(screenshotPath))
      .digest("hex"),
    browser: "chromium",
    os: process.platform,
    node: process.version,
    font_stack: "system-ui, sans-serif",
  });
};

test.beforeEach(async ({ context, page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  page.on("pageerror", (error) => {
    throw error;
  });
  page.on("console", (message) => {
    if (
      message.type() === "error" &&
      !message.text().includes("status of 500")
    ) {
      throw new Error(`Unexpected browser console error: ${message.text()}`);
    }
  });
  page.on("requestfailed", (request) => {
    throw new Error(`Unexpected failed request: ${request.url()}`);
  });
  page.on("request", (request) => {
    const requestUrl = new URL(request.url());
    if (requestUrl.hostname !== "127.0.0.1" || requestUrl.port !== "4175") {
      throw new Error(
        `Unexpected external request: ${request.method()} ${request.url()}`,
      );
    }
  });
  page.on("response", (response) => {
    if (response.status() === 404) {
      throw new Error(`Unexpected local 404: ${response.url()}`);
    }
  });
  await context.addCookies([
    { name: "product-evidence", value: "ready", url: runtimeOrigin },
  ]);
  await page.addInitScript(() => {
    class StableWebSocket {
      onopen: (() => void) | null = null;
      onclose: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor() {
        queueMicrotask(() => this.onopen?.());
      }
      send() {}
      close() {
        this.onclose?.();
      }
    }
    Object.defineProperty(window, "WebSocket", { value: StableWebSocket });
  });
});

test("captures the loading product state", async ({ context, page }) => {
  await context.clearCookies();
  await context.addCookies([
    {
      name: "product-evidence",
      value: "loading",
      url: runtimeOrigin,
    },
  ]);
  await capture(page, "/actions", "loading", "dark", {
    width: 1440,
    height: 900,
  });
  page.removeAllListeners("requestfailed");
  await page.close();
});

test("rejects drifted Runtime and legacy client requests", async ({
  request,
}) => {
  const actionPackages = await (
    await request.get("/api/actionPackages")
  ).json();
  expect(actionPackages).toEqual(
    expect.arrayContaining([
      expect.objectContaining({
        id: expect.any(String),
        name: expect.any(String),
        version: expect.any(String),
        actions: expect.arrayContaining([
          expect.objectContaining({
            id: expect.any(String),
            name: expect.any(String),
          }),
        ]),
      }),
    ]),
  );
  const runtimeRuns = await (await request.get("/api/runs")).json();
  for (const [endpoint, data] of [
    ["search", { query: "sum", package: "other", limit: 50 }],
    ["describe", { names: ["sum"], revision: "stale" }],
  ] as const) {
    const denied = await request.post(`/api/catalog/v1/${endpoint}`, { data });
    expect(denied.status()).toBe(400);
  }
  expect(runtimeRuns).toEqual(
    expect.arrayContaining([
      expect.objectContaining({
        id: expect.any(String),
        status: expect.any(Number),
        run_type: expect.any(String),
      }),
    ]),
  );
  const summaryResponse = await request.get("/api/runs/summary?limit=200");
  expect(summaryResponse.status()).toBe(200);
  const runSummaries = await summaryResponse.json();
  expect(JSON.stringify(runSummaries).length).toBeLessThan(20_000);
  expect(runSummaries).toEqual(
    expect.arrayContaining([
      expect.objectContaining({
        id: expect.any(String),
        status: expect.any(Number),
        run_type: expect.any(String),
      }),
    ]),
  );
  for (const summary of runSummaries) {
    expect(summary).not.toHaveProperty("inputs");
    expect(summary).not.toHaveProperty("result");
    expect(summary).not.toHaveProperty("error_message");
    expect(summary).not.toHaveProperty("relative_artifacts_dir");
  }
  const artifacts = await (
    await request.get("/api/runs/run-passed/artifacts")
  ).json();
  expect(artifacts).toEqual(
    expect.arrayContaining([
      expect.objectContaining({
        name: expect.any(String),
        size_in_bytes: expect.any(Number),
      }),
    ]),
  );
  const artifactText = await (
    await request.get(
      "/api/runs/run-failed/artifacts/text-content?artifact_names=__action_server_output.txt",
    )
  ).json();
  expect(artifactText).toEqual({
    "__action_server_output.txt": expect.any(String),
  });
  for (const response of [
    await request.get("/api/runs/run-unknown/artifacts"),
    await request.get("/api/runs/run-unknown"),
    await request.get("/api/analytics/unknown-resource"),
  ]) {
    expect(response.status()).toBe(404);
    expect((await response.json()).detail).toContain(
      "Unsupported fixture request",
    );
  }
  for (const response of [
    await request.get("/api/runs?unexpected=1"),
    await request.post("/api/actionPackages"),
    await request.get("/api/runs/run-passed/artifacts/text-content"),
    await request.get("/api/runs/run-passed/artifacts/result.json"),
    await request.get("/api/runs/run-unknown/artifacts/binary-content?artifact_name=result.json"),
    await request.get("/api/runs/run-passed/artifacts/binary-content?artifact_name=missing"),
    await request.get("/api/runs/run-passed/artifacts/binary-content?artifact_name=result.json&download=1"),
  ]) {
    expect(response.status()).toBe(404);
    expect((await response.json()).detail).toContain(
      "Unsupported fixture request",
    );
  }
  expect(
    await boundedHttpRequest("/config", { "Content-Length": "0" }),
  ).toMatchObject({ status: 200 });
  for (const probe of [
    await boundedHttpRequest("/config", { "Content-Length": "1" }, "x"),
    await boundedHttpRequest("/api/runs", { "Content-Length": "1" }, "x"),
    await boundedHttpRequest(
      "/config",
      { "Transfer-Encoding": "chunked" },
      "x",
      true,
    ),
    await boundedHttpRequest(
      "/not-a-real-static-route.js",
      { "Content-Length": "1" },
      "x",
    ),
  ]) {
    expect(probe.status).toBe(400);
    expect(responseDetail(probe.body)).toContain("empty request body");
  }
  const oversized = await boundedHttpRequest(
    "/config",
    { "Content-Length": String(65 * 1024) },
    Buffer.alloc(65 * 1024, 97),
  );
  expect(oversized.status).toBe(413);
  expect(responseDetail(oversized.body)).toContain("64 KiB");
  const streamedOverflow = await boundedHttpRequest(
    "/config",
    { "Transfer-Encoding": "chunked" },
    [Buffer.alloc(64 * 1024, 98), "x"],
    true,
  );
  expect(streamedOverflow.status).toBe(413);
  expect(responseDetail(streamedOverflow.body)).toContain("64 KiB");
  for (const raw of [
    "GET /config HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: nope\r\nConnection: close\r\n\r\n",
    "GET /config HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -1\r\nConnection: close\r\n\r\n",
    "GET /config HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1\r\nContent-Length: 2\r\nConnection: close\r\n\r\nx",
  ]) {
    const response = await boundedRawRequest(raw);
    expect(rawStatus(response)).toBe(400);
    expect(response).toContain("Content-Length");
  }
  const aborted = await boundedRawRequest(
    "GET /config HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\nx",
  );
  expect(rawStatus(aborted)).toBe(400);
  expect(aborted).toContain("request body was aborted");
});

test("collapsed navigation keeps accessible labels and keyboard focus", async ({
  page,
}) => {
  await page.addInitScript(() => {
    localStorage.setItem("sidebar-collapsed", "true");
  });
  await page.goto(`${runtimeOrigin}/actions`, { waitUntil: "domcontentloaded" });
  await expect(page).toHaveURL(`${runtimeOrigin}/actions`);

  const navigation = page.getByRole("navigation", {
    name: "Runtime navigation",
  });
  await expect(
    navigation.getByRole("link", { name: "Actions" }),
  ).toBeVisible();
  await expect(
    navigation.getByRole("link", { name: "Overview" }),
  ).toBeVisible();
  await expect(
    navigation.getByRole("link", { name: "Work Items" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Expand sidebar" }),
  ).toBeVisible();
  await expect(navigation.getByRole("link", { name: "Actions" })).toHaveAttribute(
    "aria-current",
    "page",
  );

  const expand = page.getByRole("button", { name: "Expand sidebar" });
  await expand.focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("button", { name: "Collapse sidebar" }),
  ).toBeFocused();
  await expect(
    navigation.getByRole("link", { name: "Actions" }),
  ).toBeVisible();
});

test("navigation stays legible and marks nested Run routes across widths", async ({ page }) => {
  for (const [width, theme, route] of [
    [320, "light", "/logs/run-failed"],
    [768, "dark", "/artifacts/run-passed"],
    [1440, "light", "/runs"],
  ] as const) {
    await page.setViewportSize({ width, height: 920 });
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: theme });
    await page.goto(route);
    await page.evaluate(value => {
      localStorage.setItem("view-settings", JSON.stringify({ theme: value }));
    }, theme);
    await page.reload();
    const open = page.getByRole("button", { name: "Open menu" });
    if (await open.isVisible()) await open.press("Enter");
    const nav = page.getByRole("navigation", { name: "Runtime navigation" });
    const runs = nav.getByRole("link", { name: "Runs", exact: true });
    await expect(runs).toHaveAttribute("aria-current", "page");
    await expect(nav.locator('[aria-current="page"]')).toHaveCount(1);
    for (const name of ["Overview", "Runs", "Actions", "Robots", "Work Items", "Schedules", "Analytics"]) {
      const link = nav.getByRole("link", { name, exact: true });
      await link.focus();
      await expect(link).toBeFocused();
      await expect(link).toBeInViewport();
    }
    await page.addScriptTag({ path: join(root, "node_modules/axe-core/axe.min.js") });
    const issues = await nav.evaluate(async node => {
      const { axe } = window as Window & { axe: typeof import("axe-core") };
      const result = await axe.run(node as HTMLElement, {
        runOnly: { type: "rule", values: ["color-contrast", "link-name", "aria-valid-attr-value"] },
      });
      return result.violations.map(({ id, nodes }) => [id, nodes.map(n => n.target)]);
    });
    expect(issues).toEqual([]);
    await page.emulateMedia({ reducedMotion: "reduce", forcedColors: "active" });
    await runs.focus();
    await expect(runs).toBeFocused();
    await expect(runs).toBeInViewport();
    await page.emulateMedia({ forcedColors: "none" });
  }
});

test("mobile navigation routes to a supported page and returns focus", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${runtimeOrigin}/actions`, { waitUntil: "domcontentloaded" });
  const menu = page.getByRole("button", { name: "Open menu" });
  await menu.click();
  await expect(page.getByRole("button", { name: "Close menu" })).toHaveAttribute(
    "aria-expanded",
    "true",
  );

  const navigation = page.getByRole("navigation", {
    name: "Runtime navigation",
  });
  await navigation.getByRole("link", { name: "Runs" }).click();
  await expect(page).toHaveURL(`${runtimeOrigin}/runs`);
  const closedMenu = page.getByRole("button", { name: "Open menu" });
  await expect(closedMenu).toHaveAttribute("aria-expanded", "false");
  await expect(closedMenu).toBeFocused();
  await expect(
    page.getByRole("heading", { name: "Run History" }),
  ).toBeVisible();
});

test("admin Canvas guidance identifies the MCP host and not a browser route", async ({
  page,
}) => {
  await page.goto(`${runtimeOrigin}/actions`, { waitUntil: "domcontentloaded" });
  const navigation = page.getByRole("navigation", {
    name: "Runtime navigation",
  });
  await navigation
    .getByRole("button", { name: "Canvas and Data access" })
    .click();
  await expect(navigation).toContainText("MCP Apps-compatible host");
  await expect(navigation).toContainText("ui://action-canvas/v1/canvas.html");
  await expect(navigation).toContainText("not a browser URL");
  await expect(navigation.getByRole("link", { name: /Canvas/i })).toHaveCount(0);
});

test.afterAll(() => {
  records.sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
  if (records.length !== 7)
    throw new Error(
      `Product-evidence manifest requires exactly seven records; got ${records.length}`,
    );
  for (const record of records) {
    const screenshot = String(record.screenshot);
    if (
      screenshot !== relative(output, resolve(output, screenshot)) ||
      screenshot.includes("..")
    )
      throw new Error(
        `Manifest screenshot path is not a relative child: ${screenshot}`,
      );
    const screenshotPath = join(output, screenshot);
    if (!existsSync(screenshotPath))
      throw new Error(`Missing screenshot: ${screenshot}`);
    const hash = createHash("sha256")
      .update(readFileSync(screenshotPath))
      .digest("hex");
    if (hash !== record.screenshot_sha256)
      throw new Error(`Screenshot hash mismatch: ${screenshot}`);
    for (const key of [
      "source_sha",
      "artifact_sha256",
      "canvas_artifact_sha256",
      "route",
      "viewport",
      "theme",
      "state",
      "fixture",
      "claim",
      "browser",
      "os",
      "node",
      "font_stack",
    ])
      if (!(key in record))
        throw new Error(`Incomplete manifest record: ${key}`);
  }
  mkdirSync(output, { recursive: true });
  writeFileSync(
    join(output, `${sourceSha}.json`),
    `${JSON.stringify({ schema: 1, source_sha: sourceSha, artifact_sha256: runtimeSha, canvas_artifact_sha256: canvasArtifactSha, fixture: "runtime-product-evidence-v1", records }, null, 2)}\n`,
  );
});

test("captures loaded desktop and mobile product routes", async ({
  page,
  request,
}) => {
  await capture(page, "/actions", "loaded", "dark", {
    width: 1440,
    height: 900,
  });
  await capture(page, "/runs", "loaded", "light", { width: 1440, height: 900 });
  await capture(page, "/logs/run-failed", "loaded", "dark", {
    width: 390,
    height: 844,
  });
  await capture(page, "/artifacts/run-passed", "loaded", "light", {
    width: 390,
    height: 844,
  });
  const artifactLink = page.getByRole("link", { name: "Download" }).first();
  const url = "/api/runs/run-passed/artifacts/binary-content?artifact_name=result.json";
  await expect(artifactLink).toHaveAttribute("href", url);
  const [download, response] = await Promise.all([
    page.waitForEvent("download"),
    request.get(url),
    artifactLink.click({ noWaitAfter: true }),
  ]);
  expect(download.suggestedFilename()).toBe("result.json");
  expect(response.status()).toBe(200);
  expect(response.headers()["content-type"]).toBe("application/json");
  expect(await response.json()).toEqual({ result: 5 });
  const nested = page.getByRole("link", { name: "Download nested/trace.txt" });
  await expect(nested).toHaveAttribute(
    "href",
    "/api/runs/run-passed/artifacts/binary-content?artifact_name=nested%2Ftrace.txt",
  );
  const [trace] = await Promise.all([
    page.waitForEvent("download"),
    nested.click({ noWaitAfter: true }),
  ]);
  expect(trace.suggestedFilename()).toBe("trace.txt");
});

for (const theme of ["light", "dark"] as const) {
  test(`Analytics filters, axes, legends and tooltips follow the ${theme} theme`, async ({ page }) => {
    await page.addInitScript(value => {
      localStorage.setItem("view-settings", JSON.stringify({ theme: value }));
    }, theme);
    await page.goto("/analytics?days=7");
    const charts = page.locator(".recharts-wrapper");
    await expect(charts).toHaveCount(2);
    const text = await page.getByRole("heading", { name: "Analytics", exact: true })
      .evaluate(node => getComputedStyle(node).color);
    const surface = await page.locator("body").evaluate(node => getComputedStyle(node).backgroundColor);
    const muted = await page.getByText(/Run counts use the visible Runtime history/)
      .evaluate(node => getComputedStyle(node).color);
    for (const label of ["UTC calendar days", "Daily status"]) {
      const filter = page.getByLabel(label);
      await expect(filter).toHaveCSS("background-color", surface);
      await expect(filter).toHaveCSS("color", text);
      await expect(filter).toHaveCSS("color-scheme", theme);
    }
    for (const chart of await charts.all()) {
      for (const axis of ["xAxis", "yAxis"]) {
        await expect(chart.locator(`.${axis} .recharts-cartesian-axis-tick-value`).first()).toHaveCSS("fill", muted);
      }
      await expect(chart.getByText("Passed", { exact: true }).first()).toHaveCSS("color", text);
      await chart.locator("svg.recharts-surface").first().hover();
      const tooltip = chart.locator(".recharts-default-tooltip");
      await expect(tooltip).toBeVisible();
      await expect(tooltip.locator(".recharts-tooltip-label")).toHaveCSS("color", text);
      await expect(tooltip.locator(".recharts-tooltip-item").first()).toHaveCSS("color", text);
    }
  });
}

test("restores Analytics filters and opens the exact UTC failure", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/analytics?days=7&status=failed");
  await expect(page.getByLabel("UTC calendar days")).toHaveValue("7");
  await expect(page.getByLabel("Daily status")).toHaveValue("failed");
  await page.getByText("Daily counts table (UTC)").click();
  const table = page.locator("details table");
  await expect(table.getByRole("columnheader")).toHaveText(["Date", "Failed"]);
  await expect(table.locator("tbody tr")).toHaveCount(7);
  const selected = table.getByRole("row").filter({ hasText: "2026-01-03" });
  await selected.getByRole("link", { name: "1" }).click();
  await expect(page).toHaveURL(`${runtimeOrigin}/runs?day=2026-01-03&status=failed`);
  await expect(page.getByLabel("UTC day")).toHaveValue("2026-01-03");
  await expect(page.getByLabel("Status")).toHaveValue("failed");
  await expect(page.locator("tbody tr")).toHaveCount(1);
  await expect(page.locator("tbody tr").first()).toContainText("run-failed");
  const search = page.getByPlaceholder("Filter by name or run id");
  await search.fill("unmatched");
  await expect(page.getByText("No runs match these filters.")).toBeVisible();
  await search.fill("run-failed");
  await expect(page.locator("tbody tr").first()).toContainText("run-failed");
  await page.goBack();
  await expect(page.getByLabel("Daily status")).toHaveValue("failed");
  await page.getByLabel("UTC calendar days").selectOption("1");
  await expect(page).toHaveURL(`${runtimeOrigin}/analytics?days=1&status=failed`);
  await expect(page.locator("details table tbody tr")).toHaveCount(1);
});

test("keeps Analytics controls during empty, failed and refreshing states", async ({ context, page }) => {
  const mode = (value: string) => context.addCookies([
    { name: "product-evidence", value, url: runtimeOrigin },
  ]);
  await mode("empty");
  await page.goto("/analytics?days=7&status=running");
  await expect(page.getByText("No analytics data yet")).toBeVisible();
  await expect(page.getByLabel("Daily status")).toHaveValue("running");
  await mode("error");
  await page.reload();
  await expect(page.getByRole("button", { name: "Retry daily counts" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry action metrics" })).toBeVisible();
  await mode("ready");
  await page.getByRole("button", { name: "Retry daily counts" }).click();
  await expect(page.locator("details table tbody tr")).toHaveCount(7);
  await expect(page.getByRole("button", { name: "Retry summary metrics" })).toBeVisible();
});

test("preserves available Overview triage when one data source fails", async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 1024 });
  await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "light" });
  await page.route("**/api/actionPackages", route => route.fulfill({ status: 500 }));
  await page.goto("/overview");
  await expect(page.getByText("Action packages unavailable.")).toBeVisible();
  const failure = page.getByRole("link", { name: "Investigate failed Run #103" });
  await expect(failure).toHaveAttribute("href", "/logs/run-failed");
  await expect(page.getByLabel("Last Run update")).toBeVisible();
  await failure.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(`${runtimeOrigin}/logs/run-failed`);
  await page.unroute("**/api/actionPackages");
  await page.route("**/api/runs/summary?*", route => route.fulfill({ status: 500 }));
  await page.goto("/overview");
  await expect(page.getByText("Run History unavailable.")).toBeVisible();
  await expect(page.getByText("Available action packages")).toBeVisible();
  await expect(page.getByText("No runs in the loaded history")).toHaveCount(0);
  await expect(failure).toHaveCount(0);
  const counts = page.getByRole("group", { name: "All-time Run status" });
  const failed = counts.getByRole("link", { name: /^Failed [1-9]/ });
  await expect(failed).toHaveAttribute("href", "/runs?status=failed");
  await page.unroute("**/api/runs/summary?*");
  await failed.click();
  await expect(page).toHaveURL(`${runtimeOrigin}/runs?status=failed`);
});

test("finds named local queues when the Runtime default is empty", async ({ page }) => {
  const queues = Array.from({ length: 654 }, (_, index) => ({
    queue_name: `batch-${String(index).padStart(3, "0")}-score`,
    total: index === 653 ? 512 : 2,
  }));
  await page.route("**/api/work-items**", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    expect(request.method()).toBe("GET");
    if (url.pathname === "/api/work-items/queues") {
      return route.fulfill({ json: { queues, next_after: null } });
    }
    const queue = url.searchParams.get("queue_name") ?? "default";
    const total = queues.find((row) => row.queue_name === queue)?.total ?? 0;
    if (url.pathname === "/api/work-items/stats") {
      return route.fulfill({ json: {
        queue_name: queue, pending: total, in_progress: 0, done: 0, failed: 0, total,
      } });
    }
    expect(url.pathname).toBe("/api/work-items");
    const items = total ? [{
      id: "fixture-item", state: "PENDING", queue_name: queue, files: [], payload: {},
      created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    }] : [];
    return route.fulfill({ json: { items, total: items.length } });
  });
  await page.goto("/work-items");
  const selector = page.getByRole("combobox", { name: "Queue", exact: true });
  await expect(selector.locator("option")).toHaveCount(655);
  await expect(page.getByText("No work items yet")).toHaveCount(0);
  await page.getByRole("button", { name: "batch-653-score (512)" }).click();
  await expect(selector).toHaveValue("batch-653-score");
  await expect(page.getByText(/batch-653-score: 512 items/)).toBeVisible();
  await selector.selectOption("");
  await expect(page.getByText("No work items in this queue")).toBeVisible();
});

test("separates scheduled times, recorded attempts and keyboard intervention", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "dark" });
  let enabled = true;
  const changes: string[] = [];
  await page.route("**/api/schedules**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() === "GET" && url.pathname === "/api/schedules/timezones") {
      return route.fulfill({ json: { timezones: ["UTC", "Europe/Helsinki"] } });
    }
    if (request.method() === "GET" && url.pathname === "/api/schedules") {
      return route.fulfill({ json: { total: 1, schedules: [{
        id: "daily", name: "Daily", action_name: "Prepare", enabled,
        schedule_type: "cron", cron_expression: "0 9 * * *", timezone: "Europe/Helsinki",
        created_at: "2026-01-01T00:00:00Z", next_run_at: enabled ? "2026-01-04T07:00:00Z" : null,
      }] } });
    }
    if (request.method() === "GET" && url.pathname === "/api/schedules/daily/executions") {
      expect(url.searchParams.get("limit")).toBe("1");
      return route.fulfill({ json: [{
        status: "failed", actual_start_time: "2026-01-03T07:01:00Z",
        run_id: "run-failed", error_message: "Fixture task failed", error_code: "task-failed",
      }] });
    }
    if (request.method() === "POST" && url.pathname === "/api/schedules/daily/disable") {
      changes.push("disable");
      enabled = false;
      return route.fulfill({ json: { id: "daily", status: "disabled" } });
    }
    throw new Error(`Unexpected schedule operation ${request.method()} ${url.pathname}`);
  });
  await page.goto("/schedules");
  const row = page.getByRole("row").filter({ hasText: "Daily" });
  await expect(row).toContainText("Times shown in Europe/Helsinki");
  await expect(row).toContainText("Fixture task failed");
  await expect(row.getByRole("link", { name: "View Run logs" })).toHaveAttribute("href", "/logs/run-failed");
  await expect(row.locator("time").first()).toHaveAttribute("datetime", "2026-01-04T07:00:00Z");
  await expect(row.locator("time").last()).toHaveAttribute("datetime", "2026-01-03T07:01:00Z");
  const disable = row.getByRole("button", { name: "Disable Daily" });
  await disable.focus();
  page.once("dialog", dialog => dialog.dismiss());
  await page.keyboard.press("Enter");
  await expect(disable).toBeFocused();
  expect(changes).toEqual([]);
  page.once("dialog", dialog => dialog.accept());
  await page.keyboard.press("Enter");
  await expect(row.getByRole("button", { name: "Enable Daily" })).toBeVisible();
  await expect(row).toContainText("No next planned");
  await expect(row).toContainText("Fixture task failed");
  expect(changes).toEqual(["disable"]);
});

test("captures empty and API error product states", async ({
  context,
  page,
}) => {
  await context.clearCookies();
  await context.addCookies([
    { name: "product-evidence", value: "empty", url: runtimeOrigin },
  ]);
  await capture(page, "/actions", "empty", "light", {
    width: 1440,
    height: 900,
  });
  await context.clearCookies();
  await context.addCookies([
    { name: "product-evidence", value: "error", url: runtimeOrigin },
  ]);
  await capture(page, "/actions", "error", "dark", {
    width: 1440,
    height: 900,
  });
});
