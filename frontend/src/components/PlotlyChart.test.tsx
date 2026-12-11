import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import Plotly from "plotly.js-cartesian-dist-min";
import Plotly3D from "plotly.js-strict-dist-min";
import { describe, expect, it, vi } from "vitest";

import {
  chartTitle,
  COLORS,
  escapeChartText,
  PlotlyChart,
  themedLayout,
} from "@/components/PlotlyChart";
import type { Chart } from "@/lib/events";
import { CHART } from "@/test/fakes";

vi.mock("plotly.js-cartesian-dist-min", () => ({
  default: { react: vi.fn(() => Promise.resolve()), purge: vi.fn() },
}));

vi.mock("plotly.js-strict-dist-min", () => ({
  default: {
    react: vi.fn((element: HTMLElement) => {
      element.append(document.createElement("canvas"));
      return Promise.resolve(element);
    }),
    purge: vi.fn(),
  },
}));

const THREE_METRICS: Chart = {
  data: [{ type: "scatter3d", mode: "markers", x: [1, 2], y: [3, 4], z: [5, 6] }],
  layout: {
    title: { text: "Campaign metrics" },
    scene: {
      xaxis: { title: { text: "Spend" } },
      yaxis: { title: { text: "Attributed revenue" } },
      zaxis: { title: { text: "Total revenue" } },
    },
  },
};

describe("PlotlyChart", () => {
  it("draws the chart with Plotly, and removes it when it goes away", async () => {
    const { unmount } = render(<PlotlyChart chart={CHART} />);
    const figure = screen.getByRole("figure", { name: "Revenue by region" });
    expect(within(figure).queryByRole("group", { name: "Chart view" })).toBeNull();
    await vi.waitFor(() => {
      expect(Plotly.react).toHaveBeenCalledWith(
        expect.any(HTMLDivElement),
        CHART.data,
        expect.objectContaining({ colorway: COLORS }),
        expect.objectContaining({ displaylogo: false }),
      );
    });
    unmount();
    await vi.waitFor(() => {
      expect(Plotly.purge).toHaveBeenCalledWith(expect.any(HTMLDivElement));
    });
  });

  it("says so when the chart can't be drawn", async () => {
    vi.mocked(Plotly.react).mockRejectedValueOnce(new Error("bad figure"));
    render(<PlotlyChart chart={CHART} />);
    expect(await screen.findByText("The chart could not be drawn.")).toBeInTheDocument();
  });

  it("projects the third metric in 2D and uses the same measured coordinates in 3D", async () => {
    const user = userEvent.setup();
    render(<PlotlyChart chart={THREE_METRICS} />);
    const two = screen.getByRole("button", { name: "2D", pressed: true });
    await vi.waitFor(() => {
      const call = vi.mocked(Plotly.react).mock.lastCall;
      expect(call?.[1][0]).toHaveProperty("type", "scatter");
      expect(call?.[1][0]).toHaveProperty("marker.color", [5, 6]);
      expect(call?.[2]).toHaveProperty("coloraxis.colorbar.title.text", "Total revenue");
    });
    await user.click(screen.getByRole("button", { name: "3D" }));
    await vi.waitFor(() => {
      const call = vi.mocked(Plotly3D.react).mock.lastCall;
      expect(call?.[1]).toEqual(THREE_METRICS.data);
      expect(call?.[2]).toHaveProperty("scene.zaxis.title.text", "Total revenue");
    });
    await user.click(two);
    expect(two).toHaveAttribute("aria-pressed", "true");
  });

  it("lets the user return to 2D if 3D rendering fails", async () => {
    vi.mocked(Plotly3D.react).mockImplementationOnce((element) => Promise.resolve(element));
    const user = userEvent.setup();
    render(<PlotlyChart chart={THREE_METRICS} />);
    await user.click(screen.getByRole("button", { name: "3D" }));
    expect(await screen.findByText(/3D is unavailable/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "2D" }));
    expect(screen.queryByText(/3D is unavailable/)).toBeNull();
  });
});

/** A chart whose text, from a crafted CSV file, tries to add a link and styles. */
const CRAFTED: Chart = {
  data: [
    {
      type: "bar",
      x: ['<a href="https://evil.example">Sign in again</a>', "R&D"],
      y: [1, 2],
      hovertemplate: '<span style="position:fixed">%{x}</span>',
    },
  ],
  layout: { title: { text: "<b>Revenue</b> by team" } },
};

describe("escapeChartText", () => {
  it("escapes the characters Plotly reads as HTML, in every string", () => {
    const safe = escapeChartText(CRAFTED);
    expect(safe.data[0]).toEqual({
      type: "bar",
      x: ['&lt;a href="https://evil.example"&gt;Sign in again&lt;/a&gt;', "R&amp;D"],
      y: [1, 2],
      hovertemplate: '&lt;span style="position:fixed"&gt;%{x}&lt;/span&gt;',
    });
    expect(safe.layout).toEqual({ title: { text: "&lt;b&gt;Revenue&lt;/b&gt; by team" } });
    // The chart from the agent stays as it was.
    expect(CRAFTED.layout).toEqual({ title: { text: "<b>Revenue</b> by team" } });
  });

  it("refuses something that doesn't copy into a chart", () => {
    const odd: Chart = { data: [], layout: {} };
    Object.defineProperty(odd, "toJSON", { value: () => null });
    expect(() => escapeChartText(odd)).toThrow(TypeError);
  });

  it("is what Plotly draws", async () => {
    render(<PlotlyChart chart={CRAFTED} />);
    expect(screen.getByRole("heading", { name: "<b>Revenue</b> by team" })).toBeInTheDocument();
    await vi.waitFor(() => {
      expect(vi.mocked(Plotly.react).mock.lastCall?.[1]).toEqual(escapeChartText(CRAFTED).data);
    });
  });
});

describe("themedLayout", () => {
  it("keeps the agent's layout and adds the page's colors", () => {
    const layout = themedLayout(CHART.layout, "#111", "#ccc");
    expect(layout.title).toEqual(CHART.layout.title);
    expect(layout.xaxis).toEqual({
      title: { text: "region" },
      gridcolor: "#ccc",
      zerolinecolor: "#ccc",
      automargin: true,
    });
    // An axis the agent didn't set gets the colors too.
    expect(layout.yaxis).toMatchObject({ gridcolor: "#ccc" });
    expect(layout.font).toEqual({ family: "inherit", color: "#111" });
  });
});

describe("chartTitle", () => {
  it("uses the title, or a plain label without one", () => {
    expect(chartTitle(CHART)).toBe("Revenue by region");
    expect(chartTitle({ data: [], layout: { title: { text: "" } } })).toBe("Chart");
    expect(chartTitle({ data: [], layout: {} })).toBe("Chart");
  });
});
