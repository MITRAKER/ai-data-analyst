import { writeFileSync } from "node:fs";
import path from "node:path";

import type { Locator, Page } from "@playwright/test";

import { expect, test } from "../e2e/fixtures";
import { Recording } from "./recording";

/**
 * The demo for the README: upload the sample data, ask a question, watch the
 * agent work, and open its steps. scripts/record-demo.sh runs it, and turns
 * the recording into a GIF.
 *
 * It is a browser test, so it also checks that the demo went as planned: the
 * agent answered (no error, no withheld answer), every chart was drawn, and
 * the page logged no error. Otherwise it fails, and there is no GIF.
 */

/** The question, unless DEMO_QUESTION gives another. */
const QUESTION = "Which region's revenue fell the most from Q3 to Q4? Show it in a chart.";

/** A question that fits in the box on the screen (the API takes 3 to 2,000 characters). */
const QUESTION_CHARS = { min: 3, max: 200 };

/** Pauses that give a viewer time to read, in milliseconds. */
const PAUSE = { short: 1_000, long: 3_000 };

/** Milliseconds between two key presses, as a quick typist types. */
const TYPING_DELAY_MS = 35;

/**
 * The agent's work plays in about this many seconds, but never more than
 * MAX_SPEED times faster than it happened.
 */
const WORK_SECONDS = 12;
const MAX_SPEED = 4;

/** How long the agent may take: its own limit is 45 seconds a question. */
const ANSWER_TIMEOUT_MS = 3 * 60_000;

/** The cursor, without the name of each action at the top of the page. */
const ACTIONS = { cursor: "pointer", style: { title: "display: none" } } as const;

test("the agent answers a question", async ({ page }, testInfo) => {
  const frontend = path.dirname(testInfo.project.testDir);
  const output = process.env.DEMO_OUTPUT ?? path.join(frontend, "..", "artifacts", "demo");
  const question = questionToAsk(process.env.DEMO_QUESTION ?? "");

  await openApp(page);
  const recording = await Recording.start(page, output);
  await page.screencast.showActions(ACTIONS);
  await page.waitForTimeout(PAUSE.short);
  await uploadSample(page, path.join(frontend, "..", "data", "sample_sales.csv"));

  const { turn, sent, done } = await ask(page, question);
  const seconds = (done - sent) / 1000;
  const speed = Math.min(MAX_SPEED, Math.max(1, seconds / WORK_SECONDS));
  recording.speedUp(sent, done, speed);
  await expectAnswer(turn);
  const answer = await turn.locator("[aria-live]").innerText();
  await page.waitForTimeout(PAUSE.long);

  await showSteps(page, turn);
  await recording.stop(page);
  writeFileSync(path.join(output, "answer.md"), summary(question, answer, seconds, speed));
});

/** The question to ask: `asked` on one line, or QUESTION if `asked` is empty. */
function questionToAsk(asked: string): string {
  // One line: the Enter key of a line break would send the question too early.
  const line = asked.replace(/\s+/g, " ").trim();
  const question = line === "" ? QUESTION : line;
  const { min, max } = QUESTION_CHARS;
  const fits = question.length >= min && question.length <= max;
  expect(fits, `The question must have ${String(min)} to ${String(max)} characters.`).toBe(true);
  return question;
}

/** Open the app, and check that the agent can answer before the recording starts. */
async function openApp(page: Page): Promise<void> {
  const response = await page.request.get("/api/agent/status");
  const status: unknown = await response.json();
  expect(status, "The agent can't answer questions: see its detail below.").toEqual({
    ready: true,
    detail: "",
  });
  await page.goto("/");
  // The datasets have arrived: the page asks for data, or for a question.
  await expect(
    page.getByRole("heading", { name: /^(Start with some data|Ask a question)$/ }),
  ).toBeVisible();
}

/** Click the visible CSV/TSV upload label before setting the sample file. */
async function uploadSample(page: Page, file: string): Promise<void> {
  const [chooser] = await Promise.all([
    page.waitForEvent("filechooser"),
    page.getByText("Upload CSV / TSV", { exact: true }).click(),
  ]);
  await chooser.setFiles(file);
  await expect(page.getByRole("region", { name: "Details of sample_sales" })).toBeVisible();
  await page.waitForTimeout(PAUSE.long);
}

/**
 * Type the question, send it, and wait until the agent is done with it.
 *
 * @returns the question's part of the page, and when it was sent and done (from Date.now()).
 */
async function ask(
  page: Page,
  question: string,
): Promise<{ turn: Locator; sent: number; done: number }> {
  const box = page.getByRole("textbox", { name: "Your question" });
  await box.click();
  await box.pressSequentially(question, { delay: TYPING_DELAY_MS });
  await page.waitForTimeout(PAUSE.short);
  await box.press("Enter");
  const sent = Date.now();
  const turns = page.getByRole("list", { name: "Questions and answers" }).locator(":scope > li");
  const turn = turns.last();
  await expect(turn).toHaveAttribute("data-status", /^(answered|failed|stopped)$/, {
    timeout: ANSWER_TIMEOUT_MS,
  });
  return { turn, sent, done: Date.now() };
}

/** The agent answered, and Plotly drew every chart. */
async function expectAnswer(turn: Locator): Promise<void> {
  const status = await turn.getAttribute("data-status");
  expect(status, `The agent did not answer:\n${await turn.innerText()}`).toBe("answered");
  for (const chart of await turn.getByRole("figure").all()) {
    await expect(chart.locator(".main-svg").first()).toBeVisible();
  }
}

/** Open the agent's steps, show them, and end on the answer and its charts. */
async function showSteps(page: Page, turn: Locator): Promise<void> {
  const steps = turn.getByText(/^Show the (step|\d+ steps) the agent took$/);
  await steps.click();
  await steps.evaluate((element) => {
    element.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  await page.waitForTimeout(PAUSE.long);
  await turn.evaluate((element) => {
    element.scrollIntoView({ behavior: "smooth", block: "end" });
  });
  await page.waitForTimeout(PAUSE.long);
}

/** What the run's summary shows: the question, the answer, and the timing. */
function summary(question: string, answer: string, seconds: number, speed: number): string {
  const quote = (text: string) =>
    text
      .trim()
      .split("\n")
      .map((line) => `> ${line}`)
      .join("\n");
  const pace =
    speed > 1 ? `plays that part ${speed.toFixed(1)} times faster` : "plays it at its real speed";
  return [
    "### The demo",
    "",
    "**Question**",
    "",
    quote(question),
    "",
    "**Answer**",
    "",
    quote(answer),
    "",
    `The agent took ${seconds.toFixed(0)} seconds. The GIF ${pace}.`,
    "",
  ].join("\n");
}
