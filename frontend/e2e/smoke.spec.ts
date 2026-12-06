import { expect, test, type Page } from "@playwright/test";

// Seeded demo data (make seed / dev_server): customer owns SB0000000000, MU0000000000 is the mule.
const CUSTOMER = { email: "customer@sentinel.demo", password: "Sentinel@123" };
const ANALYST = { email: "analyst@sentinel.demo", password: "Sentinel@123" };
const SENDER = "SB0000000000";

async function login(page: Page, who: { email: string; password: string }) {
  await page.goto("/login");
  await page.getByLabel("Email or mobile number").fill(who.email);
  await page.getByLabel("Password").fill(who.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL(/\/(check|queue|dashboard)/);
}

async function pay(page: Page, amount: string, receiver: string) {
  await page.goto("/check");
  await page.getByLabel("Amount (Rs.)").fill(amount);
  await page.getByLabel("Sender account no.").fill(SENDER);
  await page.getByLabel("Receiver account no.").fill(receiver);
  const started = Date.now();
  await page.getByTestId("submit").click();
  await page.waitForURL(/\/result\//);
  await expect(page.getByTestId("decision")).toBeVisible();
  return Date.now() - started;
}

test("normal payment: /check -> /result approved, executed, explained", async ({ page }) => {
  await login(page, CUSTOMER);
  const elapsed = await pay(page, "850", "MR0000000001");
  expect(elapsed).toBeLessThan(5_000); // decision budget (end-to-end incl. browser)
  await expect(page.getByTestId("decision")).toHaveAttribute("data-decision", "APPROVE");
  await expect(page.getByTestId("status")).toHaveText(/COMPLETED/, { timeout: 15_000 }); // write-behind finished
  await expect(page.getByTestId("explanation")).toContainText(/risk score/i);
  await expect(page.getByTestId("latency-total")).toBeVisible();
});

test("validation errors are shown before anything is sent", async ({ page }) => {
  await login(page, CUSTOMER);
  await page.goto("/check");
  await page.getByLabel("Amount (Rs.)").fill("-5");
  await page.getByLabel("Sender account no.").fill(SENDER);
  await page.getByLabel("Receiver account no.").fill(SENDER);
  await page.getByTestId("submit").click();
  await expect(page.getByText("Amount must be greater than 0")).toBeVisible();
  await expect(page.getByText("Receiver must differ from sender")).toBeVisible();
  await expect(page).toHaveURL(/\/check$/);
});

test("payment to the seeded mule is flagged and the analyst sees the ring", async ({ page, browser }) => {
  await login(page, CUSTOMER);
  await pay(page, "2500", "MU0000000000");
  await expect(page.getByTestId("decision")).toHaveAttribute("data-decision", /REVIEW|STEP_UP/);
  await expect(page.getByTestId("agent-network")).toContainText(/hop|fan-in|pass-through/);

  const ctx = await browser.newContext();
  const analyst = await ctx.newPage();
  await login(analyst, ANALYST);
  await analyst.goto("/queue");
  await analyst.getByRole("row").filter({ hasText: "MU0000000000" }).first().click();
  await analyst.waitForURL(/\/cases\//);
  await expect(analyst.getByTestId("network-graph")).toBeVisible();
  await expect(analyst.getByTestId("agent-network")).toBeVisible();
  await ctx.close();
});

test("customers cannot open analyst pages", async ({ page }) => {
  await login(page, CUSTOMER);
  await page.goto("/queue");
  await expect(page.getByText("Not allowed")).toBeVisible();
});

test("login works with the registered mobile number", async ({ page }) => {
  await login(page, { email: "9876500001", password: CUSTOMER.password });
  await expect(page).toHaveURL(/\/check/);
});

test("receiver account shows the 12-character format and counts digits", async ({ page }) => {
  await login(page, CUSTOMER);
  await page.getByLabel("Receiver account no.").fill("mr00000");
  await expect(page.getByTestId("receiver-count")).toHaveText("7/12");
  await expect(page.getByLabel("Receiver account no.")).toHaveValue("MR00000");
});

test("bank staff cannot open the payment form", async ({ page }) => {
  await login(page, ANALYST);
  await page.goto("/check");
  await expect(page.getByText("Not allowed")).toBeVisible();
});

test("landing page: customer can open an account without login, staff sees sign-in and request access", async ({
  page,
}) => {
  await page.goto("/");
  await page.getByTestId("portal-customer").click();
  await expect(page.getByTestId("customer-open")).toBeVisible();
  await expect(page.getByTestId("customer-send")).toBeVisible();
  await page.getByTestId("customer-open").click();
  await expect(page).toHaveURL(/\/register/);
  await expect(page.getByRole("heading", { name: "Open a bank account" })).toBeVisible();
  await page.goto("/");
  await page.getByTestId("portal-staff").click();
  await expect(page.getByTestId("staff-signin")).toBeVisible();
  await expect(page.getByTestId("staff-request")).toBeVisible();
});

test("a customer cannot sign in through the staff portal", async ({ page }) => {
  await page.goto("/login?as=staff");
  await page.getByLabel("Email or mobile number").fill(CUSTOMER.email);
  await page.getByLabel("Password").fill(CUSTOMER.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText("This is the bank-staff portal")).toBeVisible();
});
