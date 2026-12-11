import { expect, expectAccessible, openApp, test } from "./fixtures";

test("imports a table from Postgres, and shows where its rows come from", async ({ page }) => {
  await openApp(page);
  const postgres = page.getByRole("region", { name: "Postgres" });
  await expect(postgres.getByText("TLS, certificate checked")).toBeHidden();
  await postgres.getByText("Details", { exact: true }).click();
  await expect(postgres).toContainText("TLS, certificate checked");
  await expect(postgres).toContainText("Tables: public.orders");
  // The tests share the fake API, and run at the same time: another one may
  // have imported the table already. The button then says Refresh.
  await postgres.getByRole("button", { name: /^(Import|Refresh)$/ }).click();
  await expect(postgres).toContainText("Imported 1 table.");
  await expect(postgres).toContainText(/Last import: \d{4}-\d\d-\d\d \d\d:\d\d UTC, 1 table\./);
  await expect(postgres.getByRole("button", { name: "Refresh" })).toBeDisabled();

  await page.getByRole("button", { name: "pg_orders Postgres" }).click();
  const details = page.getByRole("region", { name: "Details of pg_orders" });
  await expect(details).toContainText("Snapshot of the Postgres table public.orders, taken");
  await expect(details.getByRole("cell", { name: "Ada" })).toBeVisible();
  await expectAccessible(page);
});

test("warns about a connection that isn't encrypted, readably in both modes", async ({ page }) => {
  // Only this test: the API says that POSTGRES_URL has sslmode=disable.
  await page.route("**/api/postgres", (route) =>
    route.fulfill({
      json: {
        configured: true,
        detail: "",
        tls: "off",
        tables: [],
        schemas: ["public"],
        last_import: null,
      },
    }),
  );
  await openApp(page);
  const postgres = page.getByRole("region", { name: "Postgres" });
  await expect(postgres).toContainText("No TLS: the connection isn't encrypted");
  await postgres.getByText("Details", { exact: true }).click();
  await expect(postgres).toContainText("Tables: the tables of trusted owners in public");
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "dark" });
  await expectAccessible(page);
});
