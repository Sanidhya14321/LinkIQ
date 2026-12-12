// The guide and the connection picker share the product's familiar source names.
export const SOURCES = [
  ["postgresql", "PostgreSQL", "Connect with a read-only database URL. Pick the tables your team can ask about and check the joins LinkIQ uses."],
  ["googlesheets", "Google Sheets", "Import a sheet from a public link and refresh it when the spreadsheet changes. This requires a PostgreSQL dataset store."],
  ["graphql", "GraphQL", "Connect a GraphQL endpoint over HTTPS. Choose the operations your team can use and review their inputs."],
  ["sqlite", "SQLite", "Upload a .sqlite or .db file. LinkIQ reads a separate copy and shows the SQL behind each answer."],
  ["duckdb", "DuckDB", "Upload a DuckDB file or a set of Parquet files. Ask questions across tables and check how LinkIQ joined them."],
  ["modelcontextprotocol", "MCP", "Connect a remote MCP server over HTTPS. Choose which tools to share and review calls that could change data."],
];

// A pair of contour plots from interpolated Bézier curves. The centre is reserved for the copy.
export function contours(only) {
  const draw = (knots, side) => {
    if (only && side!==only) return "";
    const paths = Array.from({length: 44}, (_, i) => {
      const t = i / 43;
      const path = knots[0].map((n,j) => Math.round(n + t*(knots[1][j]-n)));
      return `<path d="M${path.slice(0,2).join(" ")} C${path.slice(2).join(" ")}"/>`;
    }).join("");
    return `<svg class="contours ${side}" viewBox="0 0 600 540" preserveAspectRatio="none" aria-hidden="true">
      <g fill="none" stroke="currentColor" stroke-width=".85">${paths}</g></svg>`;
  };
  return draw([
    [-20,80, 125,80, 144,332, 325,332, 470,332, 472,468, 625,468],
    [-20,490, 165,490, 215,170, 367,304, 494,416, 460,573, 625,573]
  ],"west") + draw([
    [-10,152, 164,152, 173,334, 321,316, 453,300, 529,464, 630,446],
    [-10,520, 221,520, 120,116, 347,300, 450,383, 479,565, 630,531]
  ],"east");
}

// The weekly chart, bar charts and source table are all derived from the same sales rows.
export function trend(totals, money) {
  const ceiling = 10000;
  const points = totals.map(([week,amount],i) => ({
    week, value: money(amount), x: i * 1000 / (totals.length - 1), y: 200 * (1 - amount/ceiling),
  }));
  // Horizontal tangents at local extrema prevent a smoothed line from inventing peaks.
  const slope = points.map(({y}, i) => {
    const before = points[i-1]?.y, after = points[i+1]?.y;
    if (i === 0) return after-y;
    if (i === points.length-1) return y-before;
    const d = y-before, next = after-y;
    return d*next <= 0 ? 0 : 2*d*next/(d+next);
  });
  let path = `M0 ${points[0].y}`;
  for (let i = 1; i < points.length; i++) {
    const a = points[i-1], b = points[i], dx = (b.x-a.x)/3;
    path += ` C${a.x+dx} ${a.y+slope[i-1]/3} ${b.x-dx} ${b.y-slope[i]/3} ${b.x} ${b.y}`;
  }
  return `<div class="revenue-plot" role="group" aria-label="Weekly revenue. Choose a point for its value.">
    ${[10000,7500,5000,2500,0].map((n,i)=>`<div class="gridline" style="top:${25*i}%"><span>${money(n)}</span></div>`).join("")}
    <svg viewBox="0 0 1000 200" preserveAspectRatio="none" aria-hidden="true">
      <defs><linearGradient id="tint" x1="0" y1="0" x2="0" y2="1">
        <stop stop-color="currentColor" stop-opacity=".23"/><stop offset="100%" stop-color="currentColor" stop-opacity=".015"/>
      </linearGradient></defs>
      <path d="${path} L1000 200H0Z" fill="url(#tint)"/>
      <path d="${path}" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" vector-effect="non-scaling-stroke"/>
    </svg>
    ${points.map(({week, x, y, value})=>`<button type="button" class="week-point" style="left:${x/10}%;--y:${y/2}%" aria-label="Week ${week}, ${value}" aria-pressed="false">
      <span class="tick"><span>Week </span>${week}</span><span class="week-detail" aria-hidden="true">${value}</span></button>`).join("")}
  </div>`;
}
