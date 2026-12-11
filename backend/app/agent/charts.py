"""Build Plotly charts as plain JSON ({data, layout}).

We build the JSON ourselves instead of using the plotly Python package: the
format is simple, and the frontend renders it with plotly.js.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, Required, TypedDict

import pandas as pd

from app.datastore import records
from app.invariants import require

type ChartType = Literal["bar", "line", "scatter", "pie", "histogram", "box"]

CHART_TYPES: Final = ("bar", "line", "scatter", "pie", "histogram", "box")
MAX_SERIES: Final = 25  # more lines or bar groups than this is unreadable
SCATTER_3D_AXES: Final = 3


class ChartError(ValueError):
    """The chart request does not fit the data. The message tells the model why."""


class Title(TypedDict):
    """A Plotly title."""

    text: str


class Axis(TypedDict):
    """A Plotly axis."""

    title: Title


class Scene(TypedDict):
    """Labeled axes for Plotly's three-dimensional scene."""

    xaxis: Axis
    yaxis: Axis
    zaxis: Axis


class Marker(TypedDict):
    """Display size and opacity for a scatter point."""

    size: int
    opacity: float


class Trace(TypedDict, total=False):
    """One series of a Plotly chart."""

    type: Required[str]
    name: str
    mode: str
    x: list[object]
    y: list[object]
    z: list[object]
    marker: Marker
    labels: list[object]
    values: list[object]


class Layout(TypedDict, total=False):
    """Plotly layout: titles and axes."""

    title: Required[Title]
    xaxis: Axis
    yaxis: Axis
    scene: Scene
    barmode: str


class Chart(TypedDict):
    """A complete Plotly figure."""

    data: list[Trace]
    layout: Layout


@dataclass(frozen=True, slots=True)
class ChartRequest:
    """The data columns and chart type. `z` enables three-dimensional scatter."""

    chart_type: ChartType
    x: str
    y: str
    color: str
    title: str
    z: str = ""

    def __post_init__(self) -> None:
        if not self.x:
            raise ChartError("`x` must name a column of the query result.")
        if not self.y and self.chart_type != "histogram":
            raise ChartError(f"A {self.chart_type} chart needs `y`, the column with the values.")
        if self.z and self.chart_type != "scatter":
            raise ChartError("Use a third axis only for scatter charts.")
        if self.z and len({self.x, self.y, self.z}) != SCATTER_3D_AXES:
            raise ChartError("Three-dimensional scatter needs three distinct columns.")

    def needed_columns(self) -> list[str]:
        """The columns this chart reads from the query result."""
        y = "" if self.chart_type == "histogram" else self.y
        return [c for c in (self.x, y, self.color, self.z) if c]


def parse_chart_type(value: str) -> ChartType:
    """Check a chart type from the model.

    Raises:
        ChartError: If `value` is not a supported chart type.
    """
    match value:
        case "bar" | "line" | "scatter" | "pie" | "histogram" | "box":
            return value
        case _:
            raise ChartError(f"Unknown chart type {value!r}. Use one of: {', '.join(CHART_TYPES)}.")


def build_plotly_spec(df: pd.DataFrame, request: ChartRequest) -> Chart:
    """Turn a query result into a Plotly figure.

    Raises:
        ChartError: If there are too many series or invalid three-dimensional coordinates.
    """
    columns = [str(c) for c in df.columns]
    missing = [c for c in request.needed_columns() if c not in columns]
    require(not missing, f"columns must be checked before charting: {missing}")
    rows = records(_dates_as_text(df))
    if request.z:
        _validate_scatter_axes(request, rows, columns)
    color = columns.index(request.color) if request.color else None
    traces = [_trace(request, name, group, columns) for name, group in _split_series(rows, color)]
    return Chart(data=traces, layout=_layout(request))


def _dates_as_text(df: pd.DataFrame) -> pd.DataFrame:
    """Format dates as '2025-01-31', or with the time of day if any value has one."""
    frame = df.copy()
    for col in frame.columns:
        if not pd.api.types.is_datetime64_any_dtype(frame[col]):
            continue
        dates = frame[col].dropna()
        has_time = bool((dates != dates.dt.normalize()).any())
        frame[col] = frame[col].dt.strftime("%Y-%m-%dT%H:%M:%S" if has_time else "%Y-%m-%d")
    return frame


def _split_series(
    rows: list[list[object]], color: int | None
) -> list[tuple[str | None, list[list[object]]]]:
    """Group rows by the color column, in the order the values first appear."""
    if color is None:
        return [(None, rows)]
    groups: dict[str, list[list[object]]] = {}
    for row in rows:
        key = "(missing)" if row[color] is None else str(row[color])
        groups.setdefault(key, []).append(row)
    if len(groups) > MAX_SERIES:
        raise ChartError(
            f"The color column has {len(groups)} different values; a chart can show at most "
            f"{MAX_SERIES} series. Use a column with fewer values, or no color."
        )
    return list(groups.items())


def _trace(
    request: ChartRequest, name: str | None, rows: list[list[object]], columns: list[str]
) -> Trace:
    """Build one Plotly trace for one series."""
    trace = _shape(request, rows, columns)
    if name is not None:
        trace["name"] = name
    return trace


def _shape(request: ChartRequest, rows: list[list[object]], columns: list[str]) -> Trace:
    """The data part of a trace, in the shape its chart type needs."""
    x = _column(rows, columns, request.x)
    kind = request.chart_type
    match kind:
        case "histogram":
            return Trace(type="histogram", x=x)
        case "pie":
            return Trace(type="pie", labels=x, values=_column(rows, columns, request.y))
        case "bar" | "box":
            return Trace(type=kind, x=x, y=_column(rows, columns, request.y))
        case "line":
            y = _column(rows, columns, request.y)
            return Trace(type="scatter", mode="lines+markers", x=x, y=y)
        case "scatter":
            y = _column(rows, columns, request.y)
            if request.z:
                return Trace(
                    type="scatter3d",
                    mode="markers",
                    x=x,
                    y=y,
                    z=_column(rows, columns, request.z),
                    marker=Marker(size=5, opacity=0.8),
                )
            return Trace(type="scatter", mode="markers", x=x, y=y)


def _validate_scatter_axes(
    request: ChartRequest, rows: list[list[object]], columns: list[str]
) -> None:
    """Check the same JSON-safe coordinates that the browser will plot."""
    for axis in (request.x, request.y, request.z):
        values = _column(rows, columns, axis)
        # Non-finite values and missing data arrive as None after JSON serialization.
        if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in values):
            raise ChartError(
                f"Three-dimensional scatter needs numeric values for {axis!r}. "
                "Select a numeric measure and filter missing values in SQL."
            )
        if len(set(values)) <= 1:
            raise ChartError(
                f"The values of {axis!r} must vary for three-dimensional scatter. "
                "Use two dimensions when a third measure adds no information."
            )


def _column(rows: list[list[object]], columns: list[str], name: str) -> list[object]:
    """All values of one column."""
    require(name in columns, f"column {name!r} must be checked before charting")
    index = columns.index(name)
    return [row[index] for row in rows]


def _layout(request: ChartRequest) -> Layout:
    """Titles and axis labels for the chart."""
    layout = Layout(title=Title(text=request.title))
    if request.z:
        layout["scene"] = Scene(
            xaxis=Axis(title=Title(text=request.x)),
            yaxis=Axis(title=Title(text=request.y)),
            zaxis=Axis(title=Title(text=request.z)),
        )
    elif request.chart_type != "pie":
        layout["xaxis"] = Axis(title=Title(text=request.x))
        layout["yaxis"] = Axis(title=Title(text=request.y or "count"))
    if request.chart_type == "bar" and request.color:
        layout["barmode"] = "group"
    return layout
