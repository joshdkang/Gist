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
