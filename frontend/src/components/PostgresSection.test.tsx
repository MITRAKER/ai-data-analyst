import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { describe, expect, it, vi } from "vitest";

import { AnalystApp } from "@/components/AnalystApp";
import { countOf, importSummary } from "@/hooks/usePostgres";
import { json, later, NO_POSTGRES, serve, type Handler } from "@/test/fakes";

const READY = { ready: true, detail: "" };

/** Postgres set up with POSTGRES_TABLES, as the API sends it. */
const SETTINGS = {
  configured: true,
  detail: "",
  tls: "verified",
  tables: ["public.orders", "public.customers"],
  schemas: ["public"],
  last_import: null,
};

const NOTE = "Snapshot of the Postgres table public.orders, taken 2026-12-05 08:30 UTC, 3 rows.";

const IMPORT = {
  taken_at: "2026-12-05T08:30:00+00:00",
  tables: [
    { name: "pg_customers", source: "public.customers", row_count: 2, note: "" },
    { name: "pg_orders", source: "public.orders", row_count: 3, note: NOTE },
  ],
  removed: [],
};

const ORDERS = {
  name: "pg_orders",
  row_count: 3,
  columns: [{ name: "id", type: "BIGINT" }],
  sample: [[1], [2], [3]],
  note: NOTE,
};

const SALES = {
  name: "sales",
  row_count: 2000,
  columns: [{ name: "region", type: "VARCHAR" }],
  sample: [["West"]],
};

/**
 * A server with these datasets, which a test may change, and Postgres set up
 * with `settings`.
 */
function withPostgres(
  names: string[],
  routes: Record<string, Handler> = {},
  settings: Record<string, unknown> = SETTINGS,
) {
  return serve({
    "GET /api/datasets": () => json({ datasets: names }),
    "GET /api/agent/status": () => json(READY),
    "GET /api/postgres": () => json(settings),
    "GET /api/datasets/sales": () => json(SALES),
    "GET /api/datasets/pg_orders": () => json(ORDERS),
    ...routes,
  });
}

function section() {
  return screen.getByRole("region", { name: "Postgres" });
}

describe("the Postgres section", () => {
  it("says how to set Postgres up, when POSTGRES_URL is not set", async () => {
    const settings = later();
    withPostgres([], { "GET /api/postgres": settings.respond });
    render(<AnalystApp />);
    expect(within(section()).getByText("Checking…")).toBeInTheDocument();
    await settings.answer(0, json(NO_POSTGRES));
    expect(
      within(section()).getByText(
        "POSTGRES_URL is not set. To import tables from your own database, see .env.example.",
      ),
    ).toBeInTheDocument();
    expect(within(section()).queryByRole("button")).toBeNull();
  });

  it("keeps the raw Postgres settings inside Details", async () => {
    withPostgres([]);
    render(<AnalystApp />);
    expect(await within(section()).findByText("Ready to import.")).toBeVisible();
    expect(within(section()).getByText("TLS, certificate checked")).not.toBeVisible();
    expect(
      within(section()).getByText("Tables: public.orders, public.customers"),
    ).not.toBeVisible();
    await userEvent.setup().click(within(section()).getByText("Details"));
    expect(within(section()).getByText("TLS, certificate checked")).toBeVisible();
    expect(within(section()).getByText("Tables: public.orders, public.customers")).toBeVisible();
    expect(within(section()).getByRole("button", { name: "Import" })).toBeEnabled();
  });

  it.each([
    ["unverified", "TLS, but the certificate isn't checked"],
    ["off", "No TLS: the connection isn't encrypted"],
  ])("warns when TLS is %s", async (tls, warning) => {
    withPostgres([], {}, { ...SETTINGS, tls });
    render(<AnalystApp />);
    expect(await within(section()).findByText(warning)).toBeVisible();
  });

  it("names the schemas, when the tables aren't listed", async () => {
    withPostgres([], {}, { ...SETTINGS, tables: [], schemas: ["public", "shop"] });
    render(<AnalystApp />);
    await userEvent.setup().click(await within(section()).findByText("Details"));
    expect(
      within(section()).getByText("Tables: the tables of trusted owners in public, shop"),
    ).toBeVisible();
  });

  it("imports the tables, and lists their snapshots", async () => {
    const names = ["sales"];
    const imports = later();
    const fetch = withPostgres(names, { "POST /api/postgres/import": imports.respond });
    render(<AnalystApp />);
    const user = userEvent.setup();
    await user.click(await within(section()).findByRole("button", { name: "Import" }));
    expect(within(section()).getByText("Importing…")).toBeVisible();
    expect(within(section()).getByRole("button", { name: "Import" })).toBeDisabled();

    names.push("pg_customers", "pg_orders");
    await imports.answer(0, json(IMPORT));
    expect(within(section()).getByText("Imported 2 tables.")).toBeVisible();
    // The list shows the snapshots, marked as coming from Postgres.
    const orders = await screen.findByRole("button", { name: "pg_orders Postgres" });
    expect(screen.getByRole("button", { name: "sales" })).toBeInTheDocument();
    expect(within(section()).getByRole("button", { name: "Refresh" })).toBeDisabled();
    expect(
      within(section()).getByText("Last import: 2026-12-05 08:30 UTC, 2 tables."),
    ).not.toBeVisible();
    await user.click(within(section()).getByText("Details"));
    expect(
      within(section()).getByText("Last import: 2026-12-05 08:30 UTC, 2 tables."),
    ).toBeVisible();
    expect(within(section()).getByRole("button", { name: "Remove snapshots" })).toBeEnabled();
    // The import sends nothing: the server knows which tables to import.
    const sent = fetch.mock.calls.find(([url]) => url === "/api/postgres/import");
    expect(sent?.[1]).toEqual({ method: "POST" });

    // A snapshot's details say where its rows come from.
    await user.click(orders);
    const details = await screen.findByRole("region", { name: "Details of pg_orders" });
    expect(within(details).getByText(NOTE)).toBeVisible();
  });

  it.each([
    [502, "Postgres refused the login of POSTGRES_URL."],
    [409, "There is already a dataset with that name."],
  ])(
    "shows why an import failed (%s), and clears the error after a successful retry",
    async (status, detail) => {
      let attempts = 0;
      withPostgres([], {
        "POST /api/postgres/import": () => {
          attempts += 1;
          return attempts === 1
            ? json({ detail }, status)
            : json({ ...IMPORT, tables: IMPORT.tables.slice(1), removed: ["pg_old"] });
        },
      });
      render(<AnalystApp />);
      const user = userEvent.setup();
      await user.click(await within(section()).findByRole("button", { name: "Import" }));
      expect(await within(section()).findByRole("alert")).toHaveTextContent(detail);

      await user.click(within(section()).getByRole("button", { name: "Import" }));
      expect(
        await within(section()).findByText("Imported 1 table. Removed 1 older snapshot."),
      ).toBeVisible();
      expect(within(section()).queryByRole("alert")).toBeNull();
    },
  );

  it.each([
    [200, "", "Imported 2 tables.", 15_000],
    [
      409,
      "An import just ended. Try again in 4 seconds.",
      "Import will be available shortly.",
      4_500,
    ],
    [
      409,
      "An import is already running. Try again when it has finished.",
      "Another import is in progress.",
      2_000,
    ],
  ])(
    "waits before refreshing again after a %s response (%s)",
    async (status, detail, notice, wait) => {
      withPostgres(["pg_orders"], {
        "POST /api/postgres/import": () => json(status === 200 ? IMPORT : { detail }, status),
      });
      render(<AnalystApp />);
      const refresh = await within(section()).findByRole("button", { name: "Refresh" });
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      try {
        await act(async () => {
          fireEvent.click(refresh);
          await vi.advanceTimersByTimeAsync(0);
        });
        expect(within(section()).getByText(notice)).toBeVisible();
        expect(within(section()).queryByRole("alert")).toBeNull();
        await act(() => vi.advanceTimersByTimeAsync(wait - 1));
        expect(refresh).toBeDisabled();
        await act(() => vi.advanceTimersByTimeAsync(1));
        expect(refresh).toBeEnabled();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("removes the snapshots, and keeps the uploaded datasets", async () => {
    const names = ["pg_orders", "sales"];
    const removals = later();
    withPostgres(names, { "DELETE /api/postgres/snapshots": removals.respond });
    render(<AnalystApp />);
    const user = userEvent.setup();
    await user.click(await within(section()).findByText("Details"));
    await user.click(within(section()).getByRole("button", { name: "Remove snapshots" }));
    expect(within(section()).getByText("Removing the snapshots…")).toBeVisible();
    expect(within(section()).getByRole("button", { name: "Refresh" })).toBeDisabled();

    names.splice(0, 1);
    await removals.answer(0, json({ removed: ["pg_orders"] }));
    expect(within(section()).getByText("Removed 1 snapshot.")).toBeVisible();
    // The list is loaded again: no snapshots are left to refresh or remove.
    expect(await within(section()).findByRole("button", { name: "Import" })).toBeEnabled();
    expect(within(section()).queryByRole("button", { name: "Remove snapshots" })).toBeNull();
    expect(screen.queryByRole("button", { name: "pg_orders Postgres" })).toBeNull();
    expect(screen.getByRole("button", { name: "sales" })).toBeInTheDocument();
  });

  it("says quietly when the settings can't be loaded", async () => {
    withPostgres(["sales"], {
      "GET /api/postgres": () => json({ detail: "Not Found" }, 404),
    });
    render(<AnalystApp />);
    expect(
      await within(section()).findByText("Can't check the settings. Not Found"),
    ).toBeInTheDocument();
    expect(within(section()).queryByRole("alert")).toBeNull();
    expect(within(section()).queryByRole("button")).toBeNull();
  });
});

describe("after an import or a removal", () => {
  it("closes the snapshot that is open: it may hold other rows now", async () => {
    withPostgres(["pg_orders", "sales"], { "POST /api/postgres/import": () => json(IMPORT) });
    render(<AnalystApp />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "pg_orders Postgres" }));
    await screen.findByRole("region", { name: "Details of pg_orders" });
    await user.click(within(section()).getByRole("button", { name: "Refresh" }));
    await within(section()).findByText("Imported 2 tables.");
    expect(screen.queryByRole("region", { name: "Details of pg_orders" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "pg_orders Postgres", pressed: false }),
    ).toBeVisible();
  });

  it("keeps an uploaded dataset open", async () => {
    withPostgres(["pg_orders", "sales"], {
      "DELETE /api/postgres/snapshots": () => json({ removed: ["pg_orders"] }),
    });
    render(<AnalystApp />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "sales" }));
    await screen.findByRole("region", { name: "Details of sales" });
    await user.click(await within(section()).findByText("Details"));
    await user.click(within(section()).getByRole("button", { name: "Remove snapshots" }));
    await within(section()).findByText("Removed 1 snapshot.");
    expect(screen.getByRole("region", { name: "Details of sales" })).toBeVisible();
  });

  it("ignores the late answer to a click on a snapshot", async () => {
    const orders = later();
    withPostgres(["pg_orders"], {
      "GET /api/datasets/pg_orders": orders.respond,
      "POST /api/postgres/import": () => json(IMPORT),
    });
    render(<AnalystApp />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "pg_orders Postgres" }));
    await user.click(within(section()).getByRole("button", { name: "Refresh" }));
    await within(section()).findByText("Imported 2 tables.");
    await orders.answer(0, json(ORDERS));
    expect(screen.queryByRole("region", { name: "Details of pg_orders" })).toBeNull();
  });

  it("shows why the list of datasets couldn't be loaded again", async () => {
    let lists = 0;
    withPostgres([], {
      "GET /api/datasets": () => {
        lists += 1;
        return lists === 1
          ? json({ datasets: [] })
          : json({ detail: "The analysis server is not reachable. Is it running?" }, 502);
      },
      "POST /api/postgres/import": () => json(IMPORT),
    });
    render(<AnalystApp />);
    const user = userEvent.setup();
    await user.click(await within(section()).findByRole("button", { name: "Import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not reachable");
  });
});

// React's strict mode runs each effect twice. The answer to the first request
// for the settings must then be ignored.
describe("in strict mode, a late answer to the first request for the settings", () => {
  it.each([
    ["other settings", json(NO_POSTGRES)],
    ["an error", json({ detail: "Old news." }, 500)],
  ])("is ignored, when it is %s", async (_, late) => {
    const settings = later();
    withPostgres([], { "GET /api/postgres": settings.respond });
    render(
      <StrictMode>
        <AnalystApp />
      </StrictMode>,
    );
    await vi.waitFor(() => {
      expect(settings.count()).toBe(2);
    });
    await settings.answer(1, json(SETTINGS));
    expect(within(section()).getByText("Ready to import.")).toBeVisible();
    await settings.answer(0, late);
    expect(within(section()).getByText("Ready to import.")).toBeVisible();
    expect(within(section()).queryByText(/Old news|POSTGRES_URL/)).toBeNull();
  });
});

describe("the sentences", () => {
  it("count one thing, or many", () => {
    expect(countOf(1, "table")).toBe("1 table");
    expect(countOf(0, "table")).toBe("0 tables");
    expect(countOf(12_345, "row")).toBe("12,345 rows");
  });

  it("say what an import did", () => {
    const result = { takenAt: "", tables: [], removed: [] };
    expect(importSummary(result)).toBe("Imported 0 tables.");
    expect(importSummary({ ...result, removed: ["pg_a", "pg_b"] })).toBe(
      "Imported 0 tables. Removed 2 older snapshots.",
    );
  });
});
