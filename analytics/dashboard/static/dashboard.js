// Графики дашборда: данные приходят с сервера в <script id="chart-data">, цвета — из CSS-переменных.
(function () {
  const data = JSON.parse(document.getElementById("chart-data").textContent);
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const nf = new Intl.NumberFormat("ru-RU");

  function options(spec) {
    const ink = { muted: css("--text-muted"), secondary: css("--text-secondary"), primary: css("--text-primary") };
    const colors = [css("--series-1"), css("--series-2"), css("--series-3"), css("--series-4"), css("--series-5")];
    const isBar = spec.kind === "bar";
    const many = spec.series.length > 1;
    // выбранный месяц: на линии — крупная точка, у столбцов остальные месяцы бледнее; плюс подписанная линия
    const sel = spec.selected ? spec.labels.indexOf(spec.selected) : -1;
    const surface = css("--surface");
    const series = spec.series.map((s, i) => {
      const color = colors[i % colors.length];
      const data = sel < 0 ? s.data : s.data.map((v, j) => {
        if (isBar) return { value: v, itemStyle: { color, opacity: j === sel ? 1 : 0.45 } };
        return j === sel && v != null
          ? { value: v, symbolSize: 10, itemStyle: { color, borderColor: surface, borderWidth: 2 } }
          : { value: v, symbolSize: 0 };
      });
      return {
        name: s.name,
        type: spec.kind,
        data,
        color,
        barMaxWidth: 24,
        itemStyle: isBar ? { borderRadius: [4, 4, 0, 0] } : undefined,
        lineStyle: isBar ? undefined : { width: 2, cap: "round", join: "round" },
        symbol: "circle",
        symbolSize: 8,
        showSymbol: sel >= 0 && !isBar,
        emphasis: { focus: "none" },
        markLine: i === 0 && sel >= 0 ? {
          silent: true, symbol: "none",
          label: { show: true, position: "insideEndTop", formatter: spec.selected, color: ink.secondary, fontSize: 11 },
          lineStyle: { color: ink.muted, width: 1, type: "dashed" },
          data: [{ xAxis: spec.selected }],
        } : undefined,
      };
    });
    return {
      animation: false,
      grid: { left: 8, right: 16, top: many ? 32 : 12, bottom: 4, containLabel: true },
      legend: many ? { top: 0, left: 0, icon: isBar ? "roundRect" : "path://M0,0 L14,0 L14,2 L0,2 Z", itemWidth: 14, itemHeight: isBar ? 10 : 2,
                       textStyle: { color: ink.secondary } } : undefined,
      tooltip: {
        trigger: "axis",
        axisPointer: { type: isBar ? "shadow" : "line", lineStyle: { color: css("--axis") } },
        backgroundColor: css("--surface"),
        borderColor: css("--border"),
        textStyle: { color: ink.primary },
        valueFormatter: (v) => (v == null ? "—" : nf.format(Math.round(v))),
      },
      xAxis: {
        type: "category", data: spec.labels,
        axisLine: { lineStyle: { color: css("--axis") } }, axisTick: { show: false },
        axisLabel: { color: ink.muted, hideOverlap: true },
      },
      yAxis: {
        type: "value",
        splitLine: { lineStyle: { color: css("--grid"), width: 1 } },
        axisLabel: { color: ink.muted, formatter: (v) => (v >= 10000 ? nf.format(v / 1000) + " тыс." : nf.format(v)) },
      },
      series,
    };
  }

  const charts = [];
  document.querySelectorAll("[data-chart]").forEach((el) => {
    const spec = data[el.dataset.chart];
    if (!spec) return;
    const chart = echarts.init(el, null, { renderer: "svg" });
    chart.setOption(options(spec));
    charts.push([chart, spec]);
  });
  window.addEventListener("resize", () => charts.forEach(([c]) => c.resize()));
  // смена светлой/тёмной темы — перерисовать с новыми цветами
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () =>
    charts.forEach(([c, spec]) => c.setOption(options(spec), true)));
})();
