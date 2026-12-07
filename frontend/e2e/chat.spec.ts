import { expect, type Locator, type Page, type Route, test } from "@playwright/test";

import { needsAccount, sampleEntityPath } from "./helpers";

/**
 * The chat window against a scripted answer: the API's chat endpoints are replaced in the browser, so
 * the test costs nothing and doesn't depend on what the model writes. The rest of the page (the
 * entity, sign-in) is the real app.
 */

const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-headers": "authorization, content-type",
  "access-control-allow-methods": "GET, POST, PUT, DELETE",
};

function sse(events: [string, object][]): string {
  return events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join("");
}

const CITED = {
  id: 501,
  title: "Long wait",
  snippet: "We waited an hour for a table even with a reservation.",
  rating: 2,
  review_date: "2021-06-01T00:00:00Z",
};

/**
 * Handles what the stub shouldn't answer itself: the page's own address (/entities/11/chat is the
 * frontend's page as well as the API's endpoint) goes through, and CORS preflights are allowed.
 * True when the request is dealt with.
 */
async function passOn(route: Route): Promise<boolean> {
  const request = route.request();
  if (request.resourceType() !== "fetch" && request.method() !== "OPTIONS") {
    await route.fallback();
    return true;
  }
  if (request.method() !== "OPTIONS") return false;
  await route.fulfill({ status: 204, headers: CORS });
  return true;
}

/** Opens the chat window from its button in the corner, and returns the window. */
async function openChat(page: Page): Promise<Locator> {
  await page.getByRole("button", { name: "Ask about these reviews" }).click();
  const window = page.getByRole("region", { name: /^Ask about / });
  await expect(window).toBeVisible();
  return window;
}

test.describe("chat", () => {
  needsAccount();

  test("streams an answer, drops planning text, numbers citations and takes feedback", async ({ page }) => {
    const feedback: unknown[] = [];
    await page.route(/\/entities\/\d+\/chat$/, async (route) => {
      if (await passOn(route)) return;
      if (route.request().method() === "GET") {
        await route.fulfill({ status: 200, headers: CORS, contentType: "application/json", body: "null" });
        return;
      }
      await route.fulfill({
        status: 200,
        headers: CORS,
        contentType: "text/event-stream",
        body: sse([
          ["conversation", { id: 1 }],
          ["text", { delta: "Let me look at the reviews." }],
          ["discard", {}],
          ["tool", { name: "theme_reviews", label: "Reading reviews" }],
          ["text", { delta: "The biggest complaint is **waiting** [r:501]." }],
          ["done", { message_id: 2, content: "The biggest complaint is **waiting** [r:501].", citations: [CITED] }],
        ]),
      });
    });
    await page.route(/\/chat\/messages\/2\/feedback$/, async (route) => {
      if (await passOn(route)) return;
      const body = route.request().postDataJSON() as { rating: string | null; comment: string | null };
      feedback.push(body);
      await route.fulfill({
        status: 200,
        headers: CORS,
        contentType: "application/json",
        body: JSON.stringify({ message_id: 2, feedback: body.rating, feedback_comment: body.comment }),
      });
    });

    await sampleEntityPath(page);
    const window = await openChat(page);
    await window.getByRole("button", { name: "What are the biggest complaints?" }).click();

    const answer = window.getByRole("listitem").filter({ hasText: "The biggest complaint is" });
    await expect(answer).toBeVisible();
    await expect(window.getByText("Let me look at the reviews.")).toHaveCount(0);
    await expect(answer.locator("strong", { hasText: "waiting" })).toBeVisible();

    // A citation opens the cited reviews, without leaving the page.
    const url = page.url();
    await answer.getByRole("button", { name: "Cited review 1" }).click();
    await expect(answer.getByText(CITED.snippet)).toBeVisible();
    expect(page.url()).toBe(url);

    // Copied as plain text, with the cited review as a footnote.
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await answer.getByRole("button", { name: "Copy" }).click();
    await expect(answer.getByRole("button", { name: "Copied" })).toBeVisible();
    const copied = (await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n");
    expect(copied).toBe(
      `The biggest complaint is waiting [1].\n\nReviews cited:\n[1] ${CITED.title}. ${CITED.snippet} (Rated 2, Jun 1, 2021)`,
    );

    // A cited review opens on All reviews, with the conversation still there.
    await answer.getByRole("link", { name: "Open review" }).click();
    await page.waitForURL(/\/reviews\?review=501$/);
    await expect(page.getByText("One review", { exact: true })).toBeVisible();
    await expect(answer).toBeVisible();

    await answer.getByRole("button", { name: "Bad answer" }).click();
    const comment = answer.getByRole("textbox", { name: "What was wrong with this answer" });
    const commentBox = await comment.boundingBox();
    const sendBox = await answer.getByRole("button", { name: "Send" }).boundingBox();
    expect(sendBox?.height).toBe(commentBox?.height);
    await comment.fill("Too vague");
    await answer.getByRole("button", { name: "Send" }).click();
    await expect(answer.getByRole("button", { name: "Bad answer" })).toHaveAttribute("aria-pressed", "true");
    expect(feedback).toEqual([
      { rating: "down", comment: null },
      { rating: "down", comment: "Too vague" },
    ]);

    // Closing hides the window; reopening shows the same conversation.
    await window.getByRole("button", { name: "Close the chat" }).click();
    await expect(window).toBeHidden();
    await page.getByRole("button", { name: "Ask about these reviews" }).click();
    await expect(answer).toBeVisible();

    // A new conversation brings the starters back.
    await expect(window.getByRole("button", { name: "What are the biggest complaints?" })).toHaveCount(0);
    await window.getByRole("button", { name: "New conversation" }).click();
    await expect(window.getByRole("button", { name: "What are the biggest complaints?" })).toBeVisible();
  });

  test("a question carries what is on screen", async ({ page }) => {
    const asked: { page: Record<string, unknown> }[] = [];
    await page.route(/\/entities\/\d+\/chat$/, async (route) => {
      if (await passOn(route)) return;
      if (route.request().method() === "POST") asked.push(route.request().postDataJSON());
      await route.fulfill({ status: 200, headers: CORS, contentType: "application/json", body: "null" });
    });
    const entityPath = await sampleEntityPath(page);
    await page.locator('main a[href*="/themes/"]').first().click();
    await page.waitForURL(/\/themes\/\d+/);
    const themeId = Number(/\/themes\/(\d+)/.exec(page.url())![1]);
    // The sentiment chosen on a theme's page isn't in the URL.
    await page.getByRole("group", { name: "Filter by sentiment" }).getByRole("button", { name: /^Negative/ }).click();
    const window = await openChat(page);
    const box = window.getByRole("textbox", { name: "Your question" });
    await box.fill("Why are these so negative?");
    await box.press("Enter");
    await expect.poll(() => asked.length).toBe(1);
    expect(asked[0].page).toEqual({ view: "theme", themes: [{ id: themeId, sentiments: ["negative"] }] });

    // With an item chosen, the sentiment chips are about the item, and go with it.
    await page.getByRole("button", { name: "Close the chat" }).click();
    await page.getByRole("region", { name: "Items" }).getByRole("button").first().click();
    await page.getByRole("group", { name: "Filter by sentiment" }).getByRole("button", { name: /^Positive/ }).click();
    await (await openChat(page)).getByRole("textbox", { name: "Your question" }).fill("Why do they like it?");
    await page.keyboard.press("Enter");
    await expect.poll(() => asked.length).toBe(2);
    const sent = asked[1].page as { themes: unknown; items: { id: number; sentiments: string[] }[] };
    expect(sent.themes).toEqual([{ id: themeId, sentiments: [] }]);
    expect(sent.items).toHaveLength(1);
    expect(sent.items[0].sentiments).toEqual(["positive"]);

    await page.goto(`${entityPath}/reviews?q=wait`);
    await expect(page.getByRole("heading", { name: /reviews?$/ }).first()).toBeVisible();
    await (await openChat(page)).getByRole("textbox", { name: "Your question" }).fill("And these?");
    await page.keyboard.press("Enter");
    await expect.poll(() => asked.length).toBe(3);
    expect(asked[2].page).toEqual({ view: "reviews", themes: [], match: "any", q: "wait", search_mode: "words" });
  });

  test("a limit reached keeps the question to ask again", async ({ page }) => {
    await page.route(/\/entities\/\d+\/chat$/, async (route) => {
      if (await passOn(route)) return;
      if (route.request().method() === "GET") {
        await route.fulfill({ status: 200, headers: CORS, contentType: "application/json", body: "null" });
        return;
      }
      await route.fulfill({
        status: 429,
        headers: CORS,
        contentType: "application/json",
        body: JSON.stringify({ detail: "You've asked 10 questions in the last 24 hours." }),
      });
    });
    await sampleEntityPath(page);
    const window = await openChat(page);
    const box = window.getByRole("textbox", { name: "Your question" });
    await box.fill("Is the parking any good?");
    await box.press("Enter");
    await expect(window.getByRole("alert").filter({ hasText: "10 questions" })).toBeVisible();
    await expect(box).toHaveValue("Is the parking any good?");
  });
});
