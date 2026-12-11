"use client";

import { useEffect, useRef, useState } from "react";

import { isChart, type Chart } from "@/lib/events";
import { isObject, type JsonObject } from "@/lib/json";

import styles from "./PlotlyChart.module.css";

/** Report series colors with enough separation on charcoal. */
export const COLORS = ["#ecca80", "#9bd2b9", "#b9ade5", "#f29e85", "#9ec9ed", "#ded4ac"];

const CONFIG = {
  responsive: true,
  displaylogo: false,
  modeBarButtonsToRemove: ["select2d", "lasso2d"],
};

/** The chart's title, for screen readers. */
export function chartTitle(chart: Chart): string {
  const { title } = chart.layout;
  return isObject(title) && typeof title.text === "string" && title.text !== ""
    ? title.text
    : "Chart";
}

/**
 * A copy of the chart in which no text can become a link or styled text.
 *
 * Plotly reads a few HTML tags in every text it draws: `<a href=...>` becomes
 * a link that can be clicked, and `<span style=...>` can set any CSS. A
 * chart's text comes from the agent and from the cells of a CSV file, so a
 * crafted file could put a fake "sign in again" link on the page. So every
 * "&", "<" and ">" in every string is escaped. Plotly turns "&lt;" back into
 * "<" when it draws the text, so the chart still reads the same.
 */
export function escapeChartText(chart: Chart): Chart {
  const escape = (_key: string, value: unknown): unknown =>
    typeof value === "string"
      ? value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
      : value;
  const copy: unknown = JSON.parse(JSON.stringify(chart, escape));
  if (!isChart(copy)) {
    throw new TypeError("The chart could not be copied.");
  }
  return copy;
}

/** The agent's layout, with colors that match the report card. */
export function themedLayout(layout: JsonObject, text: string, grid: string): JsonObject {
  const axis = (value: unknown) => ({
    ...(isObject(value) ? value : {}),
    gridcolor: grid,
    zerolinecolor: grid,
  });
  const { scene } = layout;
  return {
    ...layout,
    ...(isObject(scene)
      ? {
          scene: {
            ...scene,
            xaxis: axis(scene.xaxis),
            yaxis: axis(scene.yaxis),
            zaxis: axis(scene.zaxis),
          },
        }
      : {
          xaxis: { ...axis(layout.xaxis), automargin: true },
          yaxis: { ...axis(layout.yaxis), automargin: true },
        }),
    font: { family: "inherit", color: text },
    colorway: COLORS,
    paper_bgcolor: "rgba(0,0,0,0)",
    plot_bgcolor: "rgba(0,0,0,0)",
    margin: { t: 24, r: 16, b: 48, l: 52 },
    autosize: true,
  };
}

/** Keep the same observations in 2D and encode the third measured axis with color. */
function projectTo2D(chart: Chart): Chart {
  const { scene, ...layout } = chart.layout;
  if (!isObject(scene)) {
    return chart;
  }
  const { xaxis, yaxis, zaxis } = scene;
  const colorTitle =
    isObject(zaxis) && isObject(zaxis.title) ? zaxis.title : { text: "Third metric" };
  const data = chart.data.map((trace, index) => {
    const { z, marker, ...point } = trace;
    return {
      ...point,
      type: "scatter",
      customdata: z,
      hovertemplate: "%{x}, %{y} · %{customdata}",
      marker: {
        ...(isObject(marker) ? marker : {}),
        size: 8,
        color: z,
        coloraxis: "coloraxis",
        symbol: index,
        line: { width: 0.8, color: "#eadfd3" },
      },
    };
  });
  return {
    data,
    layout: {
      ...layout,
      xaxis,
      yaxis,
      coloraxis: {
        colorscale: "Viridis",
        colorbar: { title: colorTitle, thickness: 10, len: 0.8 },
      },
    },
  };
}

type ChartMode = "2D" | "3D";

function loadPlotly(mode: ChartMode) {
  // The strict 3D bundle works with the production script policy and is only loaded on demand.
  return mode === "3D"
    ? import("plotly.js-strict-dist-min")
    : import("plotly.js-cartesian-dist-min");
}

/** A chart from the agent, drawn by Plotly in the browser. */
export function PlotlyChart({ chart }: { chart: Chart }) {
  const [mode, setMode] = useState<ChartMode>("2D");
  const hasDepth = chart.data.length > 0 && chart.data.every((trace) => trace.type === "scatter3d");
  const view = hasDepth ? mode : "2D";
  const title = chartTitle(chart);

  return (
    <figure className={styles.card} aria-label={title}>
      <figcaption className={styles.header}>
        <h3>{title}</h3>
        {hasDepth && (
          <div className={styles.modes} role="group" aria-label="Chart view">
            {(["2D", "3D"] as const).map((choice) => (
              <button
                key={choice}
                type="button"
                aria-pressed={view === choice}
                onClick={() => {
                  setMode(choice);
                }}
              >
                {choice}
              </button>
            ))}
          </div>
        )}
      </figcaption>
      <PlotCanvas key={view} chart={chart} mode={view} project={hasDepth && view === "2D"} />
    </figure>
  );
}

function PlotCanvas({ chart, mode, project }: { chart: Chart; mode: ChartMode; project: boolean }) {
  const box = useRef<HTMLDivElement>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const element = box.current;
    if (!element) {
      return;
    }
    let active = true;
    let purge: ((element: HTMLElement) => void) | undefined;
    void loadPlotly(mode)
      .then(async ({ default: Plotly }) => {
        if (!active) {
          return;
        }
        const style = getComputedStyle(element);
        const safe = escapeChartText(project ? projectTo2D(chart) : chart);
        const layout = themedLayout(
          safe.layout,
          style.getPropertyValue("--plot-text").trim(),
          style.getPropertyValue("--plot-grid").trim(),
        );
        delete layout.title;
        purge = Plotly.purge;
        await Plotly.react(element, safe.data, layout, CONFIG);
        // Plotly handles some WebGL failures internally without rejecting the draw.
        if (mode === "3D" && element.querySelector("canvas") === null) {
          throw new Error("The 3D chart has no WebGL canvas.");
        }
      })
      .catch(() => {
        purge?.(element);
        purge = undefined;
        if (active) {
          setFailed(true);
        }
      });
    return () => {
      active = false;
      purge?.(element);
    };
  }, [chart, mode, project]);

  if (failed) {
    return (
      <p className={styles.error} role="status">
        {mode === "3D"
          ? "3D is unavailable in this browser. Choose 2D to view the data."
          : "The chart could not be drawn."}
      </p>
    );
  }
  return <div ref={box} className={styles.plot} />;
}
