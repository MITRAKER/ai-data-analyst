(() => {
  "use strict";

  const data = window.DEMO_DATA;
  const element = (id) => document.getElementById(id);
  if (!data || !Array.isArray(data.rows)) {
    element("answer-copy").textContent = "The saved replay could not be loaded. Try refreshing the page.";
    return;
  }

  const currency = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
  const replayButtons = [element("missing-button"), element("complete-button")];
  const modeButtons = [element("mode-2d"), element("mode-3d")];
  const plot = element("campaign-chart");
  const chartStatus = element("chart-status");
  const plotlyInstances = new Map();
  const scales = [
    [0, "#7770bb"],
    [0.34, "#a286df"],
    [0.69, "#e8a397"],
    [1, "#ffe3a3"],
  ];
  let activePlotly;
  let activeMode;
  let chartBusy = false;

  function showAnswerText(container, savedText) {
    const fragment = document.createDocumentFragment();
    const pieces = savedText.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/g);
    for (const piece of pieces) {
      if (piece.startsWith("`")) {
        const code = document.createElement("code");
        code.textContent = piece.slice(1, -1);
        fragment.append(code);
      } else if (piece.startsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = piece.slice(2, -2);
        fragment.append(strong);
      } else {
        fragment.append(piece);
      }
    }
    container.replaceChildren(fragment);
  }

  function showReplay(complete) {
    const saved = complete ? data.complete : data.missing;
    replayButtons[0].setAttribute("aria-pressed", String(!complete));
    replayButtons[1].setAttribute("aria-pressed", String(complete));
    element("answer-heading").textContent = complete ? "Gemini result" : "Gemini clarification";
    element("sql-calls").textContent = `${saved.sqlCalls} SQL ${saved.sqlCalls === 1 ? "call" : "calls"}`;
    showAnswerText(element("answer-copy"), saved.answer);
    element("metrics").hidden = !complete;
    element("sql-panel").hidden = !complete;
    element("sql-panel").open = false;
  }

  function showSourceRows() {
    const fragment = document.createDocumentFragment();
    for (const row of data.rows) {
      const tr = document.createElement("tr");
      const values = [row.id, row.category, currency.format(row.adSpend), currency.format(row.attributedRevenue), currency.format(row.salesRevenue)];
      for (const value of values) {
        const cell = document.createElement("td");
        cell.textContent = value;
        tr.append(cell);
      }
      fragment.append(tr);
    }
    element("chart-rows").replaceChildren(fragment);
  }

  function loadPlotly(mode) {
    if (plotlyInstances.has(mode)) return plotlyInstances.get(mode);
    const source = mode === "3D" ? "plotly-strict.min.js" : "plotly-cartesian.min.js";
    const script = document.createElement("script");
    const loading = new Promise((resolve, reject) => {
      script.src = source;
      script.onload = () => {
        if (typeof window.Plotly?.newPlot === "function") resolve(window.Plotly);
        else reject(new Error("The chart library did not initialize."));
      };
      script.onerror = () => reject(new Error(`Failed to load ${source}.`));
      document.head.append(script);
    });
    plotlyInstances.set(mode, loading);
    return loading;
  }

  function getTraces(threeD) {
    const categories = [...new Set(data.rows.map((row) => row.category))];
    return categories.map((category, index) => {
      const rows = data.rows.filter((row) => row.category === category);
      const x = rows.map((row) => row.adSpend);
      const y = rows.map((row) => row.attributedRevenue);
      const sales = rows.map((row) => row.salesRevenue);
      const common = {
        name: category,
        mode: "markers",
        x,
        y,
        customdata: rows.map((row) => [row.id, row.category, row.salesRevenue]),
        hovertemplate: "%{customdata[0]} · %{customdata[1]}<br>Ad spend: $%{x:,.2f}<br>Attributed revenue: $%{y:,.2f}<br>Total sales revenue: $%{customdata[2]:,.2f}<extra></extra>",
      };
      const marker = { size: threeD ? 6 : 11, symbol: index ? "diamond" : "circle", color: sales, line: { color: "#201920", width: 1.1 } };
      if (threeD) {
        return { ...common, type: "scatter3d", z: sales, marker: { ...marker, colorscale: scales, cmin: salesFloor, cmax: salesCeiling, showscale: false } };
      }
      return { ...common, type: "scatter", marker: { ...marker, coloraxis: "coloraxis" } };
    });
  }

  const salesValues = data.rows.map((row) => row.salesRevenue);
  const salesFloor = Math.min(...salesValues);
  const salesCeiling = Math.max(...salesValues);

  function getLayout(threeD) {
    const axis = (title) => ({ title: { text: title, font: { size: 13 } }, tickprefix: "$", gridcolor: "#584a4c", zerolinecolor: "#706062", tickfont: { size: 11 } });
    const base = {
      paper_bgcolor: "transparent",
      plot_bgcolor: "transparent",
      font: { family: "system-ui, sans-serif", color: "#f6ede6", size: 12 },
      hoverlabel: { bgcolor: "#241f24", bordercolor: "#8b7468", font: { color: "#f9efe5" } },
      legend: { orientation: "h", x: 0, xanchor: "left", y: -0.09, yanchor: "top" },
      autosize: true,
      uirevision: threeD ? "3D" : "2D",
    };
    if (threeD) {
      return {
        ...base,
        margin: { t: 8, r: 3, b: 30, l: 3 },
        scene: {
          xaxis: { ...axis("Ad spend"), backgroundcolor: "#2c2528" },
          yaxis: { ...axis("Attributed revenue"), backgroundcolor: "#2c2528" },
          zaxis: { ...axis("Total sales revenue"), backgroundcolor: "#2c2528" },
          aspectmode: "cube",
          camera: { eye: { x: 1.55, y: 1.5, z: 1.1 } },
        },
      };
    }
    return {
      ...base,
      margin: { t: 18, r: 17, b: 67, l: 60 },
      xaxis: { ...axis("Ad spend"), automargin: true },
      yaxis: { ...axis("Attributed revenue"), automargin: true },
      coloraxis: {
        colorscale: scales,
        cmin: salesFloor,
        cmax: salesCeiling,
        colorbar: { title: { text: "Total sales", font: { size: 11 } }, tickprefix: "$", tickfont: { size: 10 }, thickness: 10, len: 0.78, x: 1.02, outlinewidth: 0 },
      },
    };
  }

  async function showChart(mode) {
    if (chartBusy || mode === activeMode) return;
    chartBusy = true;
    modeButtons.forEach((button) => button.setAttribute("aria-disabled", "true"));
    plot.setAttribute("aria-busy", "true");
    chartStatus.hidden = false;
    chartStatus.textContent = `Loading ${mode} chart…`;
    const previousMode = activeMode;
    let engine;
    try {
      engine = await loadPlotly(mode);
      if (activePlotly) activePlotly.purge(plot);
      activeMode = undefined;
      const threeD = mode === "3D";
      await engine.newPlot(plot, getTraces(threeD), getLayout(threeD), {
        responsive: true,
        displaylogo: false,
        scrollZoom: false,
        modeBarButtonsToRemove: ["select2d", "lasso2d"],
      });
      if (threeD && !plot.querySelector("canvas")) throw new Error("WebGL is unavailable.");
      activeMode = mode;
      activePlotly = engine;
      modeButtons[0].setAttribute("aria-pressed", String(!threeD));
      modeButtons[1].setAttribute("aria-pressed", String(threeD));
      element("chart-explanation").textContent = threeD
        ? "Drag to rotate. The third axis shows total sales revenue for the same 12 records."
        : "Ad spend and attributed revenue are plotted on the axes. Color shows total sales revenue.";
      chartStatus.hidden = true;
    } catch {
      plotlyInstances.delete(mode);
      if (!activeMode && engine) engine.purge(plot);
      if (!activeMode && previousMode === "2D" && mode === "3D") {
        activePlotly = undefined;
        chartBusy = false;
        await showChart("2D");
      }
      chartStatus.hidden = false;
      chartStatus.textContent = mode === "3D"
        ? "3D is unavailable in this browser. The same records are available in 2D and in the source table."
        : "The 2D chart could not be drawn. The source records are still available below.";
    } finally {
      chartBusy = false;
      modeButtons.forEach((button) => button.removeAttribute("aria-disabled"));
      plot.removeAttribute("aria-busy");
    }
  }

  element("replay-question").textContent = data.question;
  element("spend-metric").textContent = currency.format(data.complete.result.adSpend);
  element("attributed-metric").textContent = currency.format(data.complete.result.attributedRevenue);
  element("roas-metric").textContent = `${data.complete.result.roas.toFixed(6)}×`;
  element("saved-sql").textContent = data.complete.sql;
  element("failure-copy").textContent = `The earlier run reported ${data.failure.reportedRoas.toFixed(6)}×. ${data.failure.explanation}`;
  if (data.failure.sql) {
    element("failure-sql").textContent = data.failure.sql;
    element("failure-sql-panel").hidden = false;
  }
  element("chart-context").textContent = `Synthetic data · ${data.rows.length} records`;
  replayButtons[0].addEventListener("click", () => showReplay(false));
  replayButtons[1].addEventListener("click", () => showReplay(true));
  modeButtons[0].addEventListener("click", () => void showChart("2D"));
  modeButtons[1].addEventListener("click", () => void showChart("3D"));

  showReplay(false);
  showSourceRows();
  void showChart("2D");
})();
