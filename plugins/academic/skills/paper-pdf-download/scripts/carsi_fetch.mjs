// Stage 2: download PDFs in Ego Lite with the user's CARSI session.
// fetch_papers.py replaces the CONFIG placeholder below with JSON and runs this file via `ego-browser nodejs`.
// Events are appended to `${tmpDir}/events.jsonl`, one JSON object per line.
// After task.handOff(), any browser call outside waitForControl() makes the runtime stop this
// process and swallow its stdout, so events go to a file and a timeout ends the script at once.

const CONFIG = __CONFIG__;
const { items, tmpDir, humanTimeoutMs, delayMs, spaceName } = CONFIG;
const { appendFileSync } = await import("node:fs");

const CHALLENGE_TITLE = /请稍候|just a moment|attention required|安全验证|security check|are you a robot/i;
const CHALLENGE_TEXT = /are you a robot|verify you are (a )?human|complete the (security|captcha)|captcha challenge|人机验证|安全验证|请完成验证|滑动验证/i;
const CHALLENGE_SELECTOR = [
  "#challenge-form",
  "#cf-challenge-running",
  "#challenge-error-text",
  'iframe[src*="recaptcha/api2/bframe"]',
  'iframe[src*="hcaptcha.com/captcha"]',
  "#px-captcha",
  ".geetest_holder",
].join(",");

const USER_CONTROL = /Control of this task space is with the user/;

class HumanTimeout extends Error {}

function emit(obj) {
  appendFileSync(`${tmpDir}/events.jsonl`, JSON.stringify(obj) + "\n");
}

async function pageState(page) {
  return page.evaluate(
    ({ selector }) => {
      const body = document.body ? document.body.innerText : "";
      const meta = (name) =>
        [...document.querySelectorAll(`meta[name="${name}"]`)].map((m) => m.content).filter(Boolean);
      const pdfLinks = [...document.querySelectorAll("a[href]")]
        .filter((a) => /\.pdf(\?|$)|\/pdf(ft|direct)?(\/|\?)|\/doi\/(e?pdf|pdfdirect)\//i.test(a.href))
        .map((a) => a.href);
      return {
        url: location.href,
        title: document.title,
        contentType: document.contentType,
        hasChallengeNode: !!document.querySelector(selector),
        shortBody: body.length < 4000 ? body.slice(0, 1500) : "",
        pdfMeta: meta("citation_pdf_url")[0] || null,
        pdfLinks: [...new Set(pdfLinks)].slice(0, 5),
        author: meta("citation_author")[0] || meta("dc.creator")[0] || null,
        date: meta("citation_publication_date")[0] || meta("citation_date")[0] || meta("dc.date")[0] || null,
      };
    },
    { selector: CHALLENGE_SELECTOR },
  );
}

function isChallenge(state) {
  return (
    state.hasChallengeNode ||
    CHALLENGE_TITLE.test(state.title || "") ||
    (state.shortBody && CHALLENGE_TEXT.test(state.shortBody))
  );
}

// Wait briefly: some challenges pass by themselves in a real browser.
async function settle(page, ms = 12000) {
  const t0 = Date.now();
  let state = await pageState(page);
  while (isChallenge(state) && Date.now() - t0 < ms) {
    await page.waitForTimeout(2000);
    state = await pageState(page);
  }
  return state;
}

// Give the window to the user and block until they return control.
async function askHuman(ctx, doi, reason) {
  const state = await pageState(ctx.page).catch(() => ({}));
  await ctx.page.cdp("Page.bringToFront").catch(() => {});
  emit({ event: "human_needed", doi, reason, url: state.url || null, taskSpaceId: ctx.task.spaceId });
  await ctx.task.handOff();
  try {
    await ctx.task.waitForControl({ interval: 2000, timeout: humanTimeoutMs });
  } catch (error) {
    throw new HumanTimeout(String(error && error.message));
  }
  emit({ event: "human_done", doi, reason });
  // Continue on the tab the user left active; it may be a new one.
  const active = (await ctx.task.tabs()).find((tab) => tab.active);
  if (active) ctx.page = active.label ? ctx.task.page(active.label) : await ctx.task.adopt(active.page);
}

async function savePdfFromCurrentPage(page, target) {
  const state = await pageState(page);
  if (!/pdf/i.test(state.contentType || "")) return false;
  const res = await page.fetch(state.url, { saveAs: target, timeout: 120000 });
  return res.ok;
}

// Try in-page fetch first, then navigate to the PDF URL and catch a download or viewer.
async function tryDownload(page, pdfUrl, target) {
  try {
    const res = await page.fetch(pdfUrl, { saveAs: target, timeout: 120000 });
    if (res.ok && /pdf/i.test(res.headers?.["content-type"] || "")) return "fetch";
  } catch {
    // CORS or network error: fall through to navigation.
  }
  const downloadPromise = page.waitForEvent("download", { timeout: 30000 }).catch(() => null);
  let navError = null;
  try {
    await page.goto(pdfUrl, { timeout: 60000, waitUntil: "load" });
  } catch (error) {
    navError = error;
  }
  if (!navError) {
    const state = await settle(page, 3000);
    if (await savePdfFromCurrentPage(page, target).catch(() => false)) return "viewer";
    if (isChallenge(state)) return "challenge";
  }
  const download = await downloadPromise;
  if (download) {
    await download.saveAs(target);
    return "download";
  }
  return null;
}

async function fetchOne(ctx, item) {
  const { doi, tmpName } = item;
  const target = `${tmpDir}/${tmpName}`;
  const done = (landing, method) =>
    emit({
      event: "result", doi, status: "downloaded", method, path: target,
      landingUrl: landing.url, author: landing.author, date: landing.date,
    });
  let humanRounds = 0;
  for (;;) {
    try {
      await ctx.page.goto(`https://doi.org/${doi}`, { timeout: 60000, waitUntil: "domcontentloaded" });
    } catch (error) {
      if (!USER_CONTROL.test(String(error.message)) || humanRounds >= 3) {
        return emit({ event: "result", doi, status: "navigation_failed", error: String(error.message) });
      }
      // The user took over the window in the browser: wait for them to hand it back.
      humanRounds += 1;
      emit({ event: "human_needed", doi, reason: "user_control", url: null, taskSpaceId: ctx.task.spaceId });
      try {
        await ctx.task.waitForControl({ interval: 2000, timeout: humanTimeoutMs });
      } catch (waitError) {
        throw new HumanTimeout(String(waitError && waitError.message));
      }
      continue;
    }
    const landing = await settle(ctx.page);
    let reason = "captcha";
    if (!isChallenge(landing)) {
      const candidates = [...new Set([landing.pdfMeta, ...landing.pdfLinks].filter(Boolean))].slice(0, 3);
      let method = null;
      for (const pdfUrl of candidates) {
        method = await tryDownload(ctx.page, pdfUrl, target);
        if (method && method !== "challenge") return done(landing, method);
      }
      // A challenge on the PDF route, or no entitlement yet: pass it or log in via CARSI.
      reason = method === "challenge" ? "captcha" : "carsi_login";
    }
    if (humanRounds >= 3) {
      return emit({ event: "result", doi, status: "failed", reason, url: landing.url });
    }
    humanRounds += 1;
    await askHuman(ctx, doi, reason);
    // The user may have opened the PDF; save it when it is on screen.
    if (await savePdfFromCurrentPage(ctx.page, target).catch(() => false)) return done(landing, "user_page");
  }
}

// Reuse the single space of this skill; a rerun after a handoff timeout continues in it.
async function openSpace() {
  const entry = (await listTaskSpaces()).find((s) => s.name === spaceName);
  if (!entry) return taskSpace(spaceName);
  if (entry.ownership === "user") return claimTaskSpace(entry.id);
  if (entry.ownership === "agentDelegatedToUser") return takeOverTaskSpace(entry.id);
  return taskSpace(entry.id);
}

const task = await openSpace();
const managed = await task.pages();
const page = managed[0] ?? ((await task.tabs())[0] ? await task.adopt((await task.tabs())[0].page) : await task.newPage());
const ctx = { task, page };
emit({ event: "space", taskSpaceId: task.spaceId });
for (const [index, item] of items.entries()) {
  try {
    if (index > 0) await ctx.page.waitForTimeout(delayMs);
    await fetchOne(ctx, item);
  } catch (error) {
    if (error instanceof HumanTimeout) {
      // Control stays with the user; touching the browser now would hard-stop the process.
      for (const rest of items.slice(index)) {
        emit({ event: "result", doi: rest.doi, status: rest === item ? "human_timeout" : "not_attempted" });
      }
      emit({ event: "done", handedOff: true, taskSpaceId: ctx.task.spaceId });
      process.exit(0);
    }
    emit({ event: "result", doi: item.doi, status: "error", error: String(error && error.message) });
  }
}
try {
  await ctx.task.finish({ keep: [] });
} catch (error) {
  emit({ event: "finish_failed", error: String(error && error.message) });
}
emit({ event: "done", handedOff: false });
