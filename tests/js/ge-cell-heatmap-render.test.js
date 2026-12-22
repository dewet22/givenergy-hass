// Render-level test for custom:ge-cell-heatmap. The strategy now hands it
// registry-resolved `rows` (so 24-cell AIO/HV modules and module-named entity
// ids work); the older `batteries: [serial]` form must keep working for
// hand-written dashboards. The element is only defined when `customElements`
// exists, so the stub goes in BEFORE requiring the module, as in
// ge-flow-render.test.js.
const path = require("path");

const registry = new Map();
global.HTMLElement = class HTMLElement {};
global.customElements = {
  get: (name) => registry.get(name),
  define: (name, cls) => registry.set(name, cls),
};
global.window = global.window || {};

require(path.join(__dirname, "..", "..", "custom_components", "givenergy_local", "www", "ge-strategy.js"));

function render(config, states) {
  const El = customElements.get("ge-cell-heatmap");
  const el = new El();
  el.setConfig(config);
  el.hass = { states };
  return el.innerHTML;
}

const headerCells = (html) => (html.match(/<thead>(.*?)<\/thead>/s)[1].match(/<th>\d+<\/th>/g) || []).length;

describe("ge-cell-heatmap", () => {
  it("renders a 24-cell module beside a 16-cell pack from resolved rows", () => {
    const states = {};
    const mod = [];
    for (let n = 1; n <= 24; n++) {
      const eid = `sensor.loft_givenergy_hv_battery_module_bmu1_cell_${n}_voltage`;
      states[eid] = { state: n === 24 ? "3.350" : "3.300" };
      mod.push(eid);
    }
    const pack = [];
    for (let n = 1; n <= 16; n++) {
      const eid = `sensor.givenergy_battery_bat1_cell_${n}_voltage`;
      states[eid] = { state: "3.310" };
      pack.push(eid);
    }
    const html = render({ type: "custom:ge-cell-heatmap", rows: [
      { name: "BMU1", cells: mod },
      { name: "BAT1", cells: pack },
    ] }, states);
    expect(headerCells(html)).toBe(24);
    expect(html).toContain('title="3.350 V"');
    expect(html).toContain("1 = BMU1");
    expect(html).not.toContain("no data");
  });

  it("keeps the hand-written batteries form on LV naming", () => {
    const states = {};
    for (let n = 1; n <= 16; n++) {
      states[`sensor.givenergy_battery_bat1_cell_${n}_voltage`] = { state: "3.300" };
    }
    const html = render({ type: "custom:ge-cell-heatmap", batteries: ["BAT1"] }, states);
    expect(headerCells(html)).toBe(16);
    expect(html).not.toContain("no data");
  });

  it("re-renders when only a row label changes", () => {
    const states = { "sensor.c1": { state: "3.300" } };
    const El = customElements.get("ge-cell-heatmap");
    const el = new El();
    el.setConfig({ rows: [{ name: "MOD1", label: "B1", cells: ["sensor.c1"] }] });
    el.hass = { states };
    el.setConfig({ rows: [{ name: "MOD1", label: "B2", cells: ["sensor.c1"] }] });
    el.hass = { states };
    expect(el.innerHTML).toContain("B2 = MOD1");
  });

  it("requires rows or batteries", () => {
    const El = customElements.get("ge-cell-heatmap");
    expect(() => new El().setConfig({ type: "custom:ge-cell-heatmap" })).toThrow(/rows/);
  });
});
