// Unit tests for the GivEnergy dashboard strategy (classic mode). Mirrors the
// structural-parity discipline of tests/test_dashboard.py on the JS side, and
// guards the registry-resolution behaviour that fixes the dangling-ids bug.

const path = require("path");
const { makeHass } = require("./mock-hass");

// Require once, before any customElements stub exists, so the module's
// browser-registration branch is skipped and only the Node exports are taken.
const GE = require(
  path.join(__dirname, "..", "..", "custom_components", "givenergy_local", "www", "ge-strategy.js")
);

// --- helpers ----------------------------------------------------------------

async function withCards(names, fn) {
  const reg = new Set(names);
  global.customElements = { get: (n) => (reg.has(n) ? class {} : undefined) };
  try {
    return await fn();
  } finally {
    delete global.customElements;
  }
}

function collectRefs(node, out) {
  out = out || [];
  if (Array.isArray(node)) {
    node.forEach((n) => collectRefs(n, out));
  } else if (node && typeof node === "object") {
    for (const k of Object.keys(node)) {
      const v = node[k];
      if ((k === "entity" || k === "state_of_charge") && typeof v === "string") out.push(v);
      else collectRefs(v, out);
    }
  }
  return out;
}

function hasNullEntity(node) {
  if (Array.isArray(node)) return node.some(hasNullEntity);
  if (node && typeof node === "object") {
    if ("entity" in node && node.entity === null) return true;
    return Object.keys(node).some((k) => hasNullEntity(node[k]));
  }
  return false;
}

async function regSet(hass) {
  const ents = await hass.callWS({ type: "config/entity_registry/list" });
  return new Set(ents.filter((e) => e.platform === "givenergy_local").map((e) => e.entity_id));
}

const titles = (dash) => dash.views.map((v) => v.title);
const healthCards = (dash) => view(dash, "Battery Health").sections[0].cards;
const heatmapOf = (dash) => healthCards(dash).find((c) => c.type === "custom:ge-cell-heatmap");
const healthRefs = (dash) => collectRefs(view(dash, "Battery Health"));
const view = (dash, title) => dash.views.find((v) => v.title === title);
const card = (v, pred) => (v.cards || []).find(pred);
const byTitle = (t) => (c) => c.title === t;

// --- tests ------------------------------------------------------------------

describe("classic dashboard structure", () => {
  it("emits the six classic views for an inverter + battery plant", async () => {
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2"], acCoupled: true });
    const dash = await GE.generateDashboard({ mode: "classic" }, hass);
    expect(titles(dash)).toEqual([
      "Overview",
      "Energy",
      "Batteries",
      "Battery Health",
      "Controls",
      "Diagnostics",
    ]);
  });

  it("omits Batteries and Battery Health when there are no batteries", async () => {
    const hass = makeHass({ batterySerials: [] });
    const dash = await GE.generateDashboard({}, hass);
    expect(titles(dash)).toEqual(["Overview", "Energy", "Controls", "Diagnostics"]);
  });

  it("renders an HV plant's stacks in Batteries instead of a blank view (#310)", async () => {
    const hass = makeHass({
      batterySerials: [],
      hvStacks: [{ address: "0x70", modules: ["BMU1", "BMU2", "BMU3"] }],
    });
    const dash = await GE.generateDashboard({}, hass);
    const v = view(dash, "Batteries");
    expect(v).toBeTruthy();
    // The stack plus its three modules, which link to the stack, not the inverter.
    expect(v.sections.length).toBe(4);
    const refs = collectRefs(v);
    expect(refs.some((r) => r.endsWith("_battery_soh"))).toBe(true);
    expect(refs.some((r) => r.includes("bmu2") && r.endsWith("_cell_voltage_delta"))).toBe(true);
    expect(refs.some((r) => r.endsWith("_number_of_cycles"))).toBe(true);
    expect(hasNullEntity(v)).toBe(false);
    // Battery Health is LV-only (cell heatmap/series); unchanged for HV.
    expect(view(dash, "Battery Health")).toBeUndefined();
  });

  it("keeps module layout when AIO module cell sensors are on (#310)", async () => {
    const hass = makeHass({ batterySerials: [], aioModules: ["MOD1"], moduleCells: true });
    const dash = await GE.generateDashboard({}, hass);
    const v = view(dash, "Batteries");
    expect(v.sections.length).toBe(1);
    expect(v.sections[0].cards[0].title).toBe("Module MOD1");
    expect(hasNullEntity(v)).toBe(false);
    // A 24-cell AIO module gets a full heatmap row and all 24 voltage series.
    const hm = heatmapOf(dash);
    expect(hm.rows.map((r) => r.name)).toEqual(["MOD1"]);
    expect(hm.rows[0].cells.length).toBe(24);
    expect(hm.rows[0].cells[23]).toMatch(/_v_cell_24$/);
    const charted = await withCards(["apexcharts-card"], () => GE.generateDashboard({}, hass));
    expect(healthRefs(charted).some((r) => r.endsWith("_v_cell_24"))).toBe(true);
    expect(healthRefs(charted).some((r) => r.endsWith("_cell_temperature_max"))).toBe(true);
  });

  it("keeps HV modules when their per-cell sensors are on (#310)", async () => {
    const hass = makeHass({
      batterySerials: [],
      hvStacks: [{ address: "0x70", modules: ["BMU1", "BMU2", "BMU3"] }],
      moduleCells: true,
    });
    const dash = await GE.generateDashboard({}, hass);
    expect(view(dash, "Batteries").sections.length).toBe(4);
    // HV modules reach Battery Health through their stack, with all 24 cells.
    const hm = heatmapOf(dash);
    expect(hm.rows.map((r) => r.name)).toEqual(["BMU1", "BMU2", "BMU3"]);
    expect(hm.rows.every((r) => r.cells.length === 24)).toBe(true);
    const charted = await withCards(["apexcharts-card"], () => GE.generateDashboard({}, hass));
    expect(healthRefs(charted).some((r) => r.includes("bmu3") && r.endsWith("_v_cell_24"))).toBe(true);
  });

  it("never borrows another plant's HV stack for a batteryless pinned inverter (#310)", async () => {
    const hass = makeHass({
      inverterSerial: "INV123",
      batterySerials: [],
      hvStacks: [{ address: "0x70", modules: ["BMU1"] }],
      extraInverterSerial: "INV999",
    });
    const dash = await GE.generateDashboard({ serial: "INV999" }, hass);
    expect(view(dash, "Batteries")).toBeUndefined();
    expect(collectRefs(dash).some((r) => r.includes("inv123") || r.includes("bmu1"))).toBe(false);
  });

  it("drops a Batteries section whose readings are all disabled (#310)", async () => {
    const hass = makeHass({
      batterySerials: [],
      aioModules: ["MOD1"],
      moduleCells: true,
      disabledKeys: [
        "cell_voltage_min", "cell_voltage_max", "cell_voltage_delta",
        "cell_temperature_min", "cell_temperature_max",
      ],
    });
    const dash = await GE.generateDashboard({}, hass);
    expect(view(dash, "Batteries")).toBeUndefined();
    // Its cell voltages are still enabled, so Battery Health still has data.
    expect(view(dash, "Battery Health")).toBeTruthy();
  });

  it("renders an AIO plant's modules in Batteries with cell sensors off (#310)", async () => {
    const hass = makeHass({ batterySerials: [], aioModules: ["MOD1", "MOD2"] });
    const dash = await GE.generateDashboard({}, hass);
    const v = view(dash, "Batteries");
    expect(v.sections.length).toBe(2);
    const refs = collectRefs(v);
    expect(refs.some((r) => r.endsWith("_cell_voltage_delta"))).toBe(true);
    expect(hasNullEntity(v)).toBe(false);
  });

  it("renders one Batteries section per pack", async () => {
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2", "BAT3"] });
    const dash = await GE.generateDashboard({}, hass);
    expect(view(dash, "Batteries").sections.length).toBe(3);
  });
});

describe("Battery Health temperature units", () => {
  const chartOf = async (hass) => {
    const dash = await withCards(["apexcharts-card"], () => GE.generateDashboard({}, hass));
    return healthCards(dash).find((c) => c.type === "custom:apexcharts-card" && c.yaxis.some((y) => y.id === "temp"));
  };
  const tempAxis = (chart) => chart.yaxis.find((y) => y.id === "temp");

  it("keeps the Celsius axis on a metric install", async () => {
    const chart = await chartOf(makeHass({ batterySerials: ["BAT1"] }));
    expect(tempAxis(chart)).toMatchObject({ min: 3, max: 52 });
    expect(chart.header.title).toContain("degC");
  });

  it("states the axis, filter and warn labels in Fahrenheit on an imperial install", async () => {
    const chart = await chartOf(makeHass({ batterySerials: ["BAT1"], tempUnit: "°F" }));
    // Same linear map, so 45 degC still lines up with the 3.50 V warn line.
    expect(tempAxis(chart).min).toBeCloseTo(37.4);
    expect(tempAxis(chart).max).toBeCloseTo(125.6);
    expect(chart.header.title).toContain("degF");
    const labels = chart.apex_config.annotations.yaxis.map((x) => x.label && x.label.text).filter(Boolean);
    expect(labels).toEqual(["warn - 3.50 V / 113 degF", "warn - 3.00 V / 50 degF"]);
    // A normal 77 degF reading survives the filter.
    const temp = chart.series.find((s) => s.yaxis_id === "temp");
    expect(new Function("x", temp.transform)("77")).toBe(77);
  });

  it("follows a temperature entity's own unit over the install default", async () => {
    const hass0 = makeHass({ batterySerials: ["BAT1"] });
    const chart0 = await chartOf(hass0);
    const eid = chart0.series.find((s) => s.yaxis_id === "temp").entity;
    const chart = await chartOf(makeHass({ batterySerials: ["BAT1"], entityUnits: { [eid]: "°F" } }));
    expect(tempAxis(chart).max).toBeCloseTo(125.6);
  });
});

describe("cell heatmap rows", () => {
  it("gives LV packs registry-resolved 16-cell rows, area prefix included", async () => {
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2"], areaPrefix: "loft_" });
    const dash = await GE.generateDashboard({}, hass);
    const hm = heatmapOf(dash);
    expect(hm.rows.map((r) => r.name)).toEqual(["BAT1", "BAT2"]);
    expect(hm.rows[0].cells.length).toBe(16);
    expect(hm.rows[0].cells[0]).toBe("sensor.loft_ge_bat1_v_cell_01");
  });

  it("omits the heatmap when no pack has cell voltages (per-cell sensors off)", async () => {
    const cellKeys = Array.from({ length: 16 }, (_, i) => "v_cell_" + String(i + 1).padStart(2, "0"));
    const hass = makeHass({ batterySerials: ["BAT1"], omitKeys: cellKeys });
    const dash = await GE.generateDashboard({}, hass);
    expect(heatmapOf(dash)).toBeUndefined();
  });

  it("labels heatmap rows with the same pack tags as the charts", async () => {
    const cellKeys = Array.from({ length: 16 }, (_, i) => "v_cell_" + String(i + 1).padStart(2, "0"));
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2"] });
    // BAT1's cells disabled: its heatmap row drops, but BAT2 keeps tag B2.
    const ents = await hass.callWS({ type: "config/entity_registry/list" });
    ents.forEach((e) => {
      if (e.unique_id.startsWith("BAT1_") && cellKeys.some((k) => e.unique_id.endsWith("_" + k))) {
        e.disabled_by = "user";
      }
    });
    const dash = await GE.generateDashboard({}, hass);
    expect(heatmapOf(dash).rows.map((r) => [r.label, r.name])).toEqual([["B2", "BAT2"]]);
  });

  it("ignores implausible cell readings, as the voltage chart does", () => {
    const states = { "sensor.c1": { state: "3.300" }, "sensor.c2": { state: "0" } };
    const model = GE.heatmapModel([{ name: "M", cells: ["sensor.c1", "sensor.c2"] }], (e) => states[e]);
    expect(model.rows[0].vals).toEqual([3.3, null]);
  });

  it("models rows of different lengths against live states", () => {
    const states = {
      "sensor.a1": { state: "3.301" },
      "sensor.a2": { state: "unavailable" },
      "sensor.b24": { state: "3.299" },
    };
    const model = GE.heatmapModel(
      [
        { name: "A", cells: ["sensor.a1", "sensor.a2"] },
        { name: "B", cells: Array.from({ length: 23 }, () => null).concat(["sensor.b24"]) },
      ],
      (eid) => states[eid] || null
    );
    expect(model.nCells).toBe(24);
    expect(model.rows[0].vals).toEqual([3.301, null]);
    expect(model.rows[1].vals.length).toBe(24);
    expect(model.rows[1].vals[23]).toBe(3.299);
  });
});

describe("registry resolution", () => {
  it("resolves every entity from the registry and survives the loft_ area prefix", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], acCoupled: true, areaPrefix: "loft_" });
    const dash = await GE.generateDashboard({}, hass);
    const refs = collectRefs(dash);
    const registry = await regSet(hass);

    expect(refs.length).toBeGreaterThan(50);
    for (const r of refs) {
      expect(registry.has(r)).toBe(true); // came from the registry, not constructed
      expect(r).toContain("loft_"); // proves the current (area-prefixed) id was read
    }
  });

  it("ignores entities from other integrations", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"] });
    const dash = await GE.generateDashboard({}, hass);
    expect(collectRefs(dash)).not.toContain("sensor.kitchen_temperature");
  });

  it("omits a missing entity gracefully instead of leaving a dangling row", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], omitKeys: ["p_backup", "t_charger"] });
    const dash = await GE.generateDashboard({}, hass);
    expect(hasNullEntity(dash)).toBe(false);

    const diag = view(dash, "Diagnostics");
    const names = (c) => (c.entities || []).map((e) => e.name);
    expect(names(card(diag, byTitle("Electrical")))).not.toContain("Backup Power");
    expect(names(card(diag, byTitle("Temperatures")))).not.toContain("Charger");
  });
});

describe("strategy options", () => {
  it("honours max_power_kw on the Overview 24h chart", async () => {
    await withCards(["power-flow-card-plus", "apexcharts-card"], async () => {
      const hass = makeHass({ batterySerials: ["BAT1"] });
      const dash = await GE.generateDashboard({ max_power_kw: 7 }, hass);
      const chart = card(
        view(dash, "Overview"),
        (c) => c.type === "custom:apexcharts-card"
      );
      expect(chart.yaxis[0]).toEqual({ min: -7000, max: 7000 });
    });
  });

  it("defaults the chart envelope to +/-10 kW", async () => {
    await withCards(["apexcharts-card"], async () => {
      const hass = makeHass({});
      const dash = await GE.generateDashboard({}, hass);
      const chart = card(view(dash, "Overview"), (c) => c.type === "custom:apexcharts-card");
      expect(chart.yaxis[0]).toEqual({ min: -10000, max: 10000 });
    });
  });

  it("selects the pinned serial among multiple plants", async () => {
    const hass = makeHass({ inverterSerial: "INV123", extraInverterSerial: "INV999" });
    const dash = await GE.generateDashboard({ serial: "INV999" }, hass);
    const refs = collectRefs(dash);
    expect(refs.some((r) => r.includes("inv999"))).toBe(true);
    expect(refs.some((r) => r.includes("inv123"))).toBe(false);
  });

  it("defaults to the first plant (sorted) when no serial is pinned", async () => {
    const hass = makeHass({ inverterSerial: "INV123", extraInverterSerial: "INV999" });
    const dash = await GE.generateDashboard({}, hass);
    const refs = collectRefs(dash);
    expect(refs.some((r) => r.includes("inv123"))).toBe(true);
    expect(refs.some((r) => r.includes("inv999"))).toBe(false);
  });
});

describe("feature detection", () => {
  it("falls back to a markdown placeholder when power-flow / apexcharts are absent", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"] });
    const dash = await GE.generateDashboard({}, hass); // no customElements stub
    const overview = view(dash, "Overview");
    expect(overview.cards[0].type).toBe("markdown");
    expect(overview.cards[0].content).toContain("power-flow-card-plus");
  });

  it("uses the real cards when registered", async () => {
    await withCards(["power-flow-card-plus", "apexcharts-card"], async () => {
      const hass = makeHass({ batterySerials: ["BAT1"] });
      const dash = await GE.generateDashboard({}, hass);
      const overview = view(dash, "Overview");
      expect(overview.cards[0].type).toBe("custom:power-flow-card-plus");
      expect(card(overview, (c) => c.type === "custom:apexcharts-card")).toBeTruthy();
    });
  });

  it("inverts the grid sign for power-flow-card-plus (grid_power is +ve=export) (#212)", async () => {
    await withCards(["power-flow-card-plus"], async () => {
      const hass = makeHass({ batterySerials: ["BAT1"] });
      const dash = await GE.generateDashboard({}, hass);
      const overview = view(dash, "Overview");
      const flow = card(overview, (c) => c.type === "custom:power-flow-card-plus");
      // The card defaults to +ve=import; grid_power is +ve=export, so without the
      // invert the grid bubble shows import as export and throws off the home flow.
      expect(flow.entities.grid.invert_state).toBe(true);
    });
  });

  it("shows AC-coupled and Smart Load cards only when those entities exist", async () => {
    const plain = await GE.generateDashboard({}, makeHass({ smartLoad: false }));
    const controls = view(plain, "Controls");
    expect(card(controls, byTitle("AC-Coupled"))).toBeUndefined();
    expect(card(controls, byTitle("Smart Load"))).toBeUndefined();

    const full = await GE.generateDashboard({}, makeHass({ acCoupled: true, smartLoad: true }));
    const controls2 = view(full, "Controls");
    expect(card(controls2, byTitle("AC-Coupled"))).toBeTruthy();
    expect(card(controls2, byTitle("Smart Load"))).toBeTruthy();
  });

  it("shows the rate pair without the AC-config block (three-phase, Gateway)", async () => {
    const dash = await GE.generateDashboard({}, makeHass({ ratePairOnly: true }));
    const controls = view(dash, "Controls");
    expect(card(controls, byTitle("AC-Coupled"))).toBeUndefined();
    const rate = card(controls, byTitle("Inverter Power Rate"));
    expect(rate.entities.map((r) => r.name)).toEqual(["AC Charge Limit", "AC Discharge Limit"]);
  });
});

describe("EMS plant", () => {
  it("emits telemetry views plus the EMS controls/diagnostics set", async () => {
    const hass = makeHass({ ems: true });
    const dash = await GE.generateDashboard({}, hass);
    expect(titles(dash)).toEqual(["Overview", "Energy", "EMS Controls", "Diagnostics"]);

    const plant = card(view(dash, "EMS Controls"), byTitle("Plant"));
    const refs = collectRefs(plant);
    expect(refs.some((r) => r.endsWith("ems_plant_enable"))).toBe(true);
  });

  it("surfaces the controller's PV/grid/battery and the EMS load on the Overview", async () => {
    await withCards(["power-flow-card-plus"], async () => {
      const hass = makeHass({ ems: true });
      const dash = await GE.generateDashboard({}, hass);
      const overview = view(dash, "Overview");

      const flow = card(overview, (c) => c.type === "custom:power-flow-card-plus");
      const refs = collectRefs(flow);
      expect(refs.some((r) => r.endsWith("_p_pv"))).toBe(true);
      expect(refs.some((r) => r.endsWith("_grid_power"))).toBe(true);
      expect(refs.some((r) => r.endsWith("_p_battery"))).toBe(true);
      // Load uses the EMS aggregate (p_load_demand is gated off on the controller).
      expect(refs.some((r) => r.endsWith("_ems_calc_load_power"))).toBe(true);

      const emsPlant = card(overview, byTitle("EMS Plant"));
      expect(emsPlant).toBeTruthy();
      expect(collectRefs(emsPlant).some((r) => r.endsWith("_ems_grid_meter_power"))).toBe(true);
    });
  });
});

describe("EMS target selection", () => {
  it("prefers the EMS controller over a lower-sorting plain inverter", async () => {
    const hass = makeHass({ ems: true, inverterSerial: "ZZZ999", extraInverterSerial: "AAA111" });
    const plant = await GE.buildPlant(hass, {});
    expect(plant.target.isEms).toBe(true);
    expect(plant.target.serial).toBe("ZZZ999");
  });

  it("still honours an explicit serial pin to a plain inverter on an EMS plant", async () => {
    const hass = makeHass({ ems: true, inverterSerial: "ZZZ999", extraInverterSerial: "AAA111" });
    const plant = await GE.buildPlant(hass, { serial: "AAA111" });
    expect(plant.target.serial).toBe("AAA111");
    expect(plant.target.isEms).toBe(false);
  });
});

describe("no GivEnergy plant", () => {
  it("returns a friendly notice rather than throwing", async () => {
    const empty = {
      callWS: (msg) =>
        Promise.resolve(msg.type === "config/entity_registry/list" ? [] : []),
    };
    const dash = await GE.generateDashboard({}, empty);
    expect(dash.views[0].cards[0].type).toBe("markdown");
    expect(dash.views[0].cards[0].content).toContain("No GivEnergy plant");
  });
});

describe("multi-plant safety", () => {
  it("does not borrow another plant's batteries when the target has none", async () => {
    // INV123 has no batteries; INV999 owns BAT9 via via_device. With no serial
    // pin the target is INV123 (sorted first) - its battery match is genuinely
    // empty and must stay empty rather than showing INV999's pack.
    const hass = makeHass({
      inverterSerial: "INV123",
      batterySerials: [],
      extraInverterSerial: "INV999",
      extraBatterySerials: ["BAT9"],
    });
    const dash = await GE.generateDashboard({}, hass);
    expect(titles(dash)).not.toContain("Battery Health");
    expect(collectRefs(dash).some((r) => r.includes("bat9"))).toBe(false);
  });

  it("shows the no-plant notice (naming the serial) for an unmatched pin", async () => {
    // A typo'd / stale serial pin must NOT silently fall back to another plant,
    // or the Maintenance buttons would target the wrong inverter.
    const hass = makeHass({ inverterSerial: "INV123", extraInverterSerial: "INV999" });
    const dash = await GE.generateDashboard({ serial: "NOPE404" }, hass);
    expect(dash.views[0].cards[0].type).toBe("markdown");
    expect(dash.views[0].cards[0].content).toContain("NOPE404");
    expect(collectRefs(dash).some((r) => r.includes("inv123") || r.includes("inv999"))).toBe(false);
  });

  it("still classifies an inverter when its marker entity is disabled", async () => {
    // Disabling p_pv (the inverter marker) must not make the whole device
    // vanish - classification uses the full key set, not just enabled entities.
    const hass = makeHass({ batterySerials: ["BAT1"], disabledKeys: ["p_pv"] });
    const dash = await GE.generateDashboard({}, hass);
    expect(titles(dash)).toContain("Overview"); // inverter did not disappear
    // ...but the disabled entity itself is never rendered.
    expect(collectRefs(dash).some((r) => r.endsWith("_p_pv"))).toBe(false);
  });
});

describe("registry read failure", () => {
  it("returns a friendly notice instead of crashing the render", async () => {
    const failing = { callWS: () => Promise.reject(new Error("disconnected")) };
    const dash = await GE.generateDashboard({}, failing);
    expect(dash.views[0].cards[0].type).toBe("markdown");
    expect(dash.views[0].cards[0].content).toContain("Could not read the entity registry");
  });
});

describe("flow mode", () => {
  const flowCard = (dash) => view(dash, "Flow").cards[0];

  it("leads with a panel Flow view, then the full classic view set", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], acCoupled: true });
    const dash = await GE.generateDashboard({ mode: "flow" }, hass);
    expect(titles(dash)).toEqual([
      "Flow",
      "Overview",
      "Energy",
      "Batteries",
      "Battery Health",
      "Controls",
      "Diagnostics",
    ]);
    const flow = view(dash, "Flow");
    expect(flow.panel).toBe(true);
    expect(flow.cards.length).toBe(1);
    expect(flow.cards[0].type).toBe("custom:givenergy-flow");
  });

  it("resolves every flow slot from the registry and survives the loft_ prefix", async () => {
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2"], areaPrefix: "loft_" });
    const dash = await GE.generateDashboard({ mode: "flow" }, hass);
    const c = flowCard(dash);
    const registry = await regSet(hass);

    const slots = [c.solar, c.grid, c.load, c.battery_power, c.battery_soc]
      .concat(c.solar_strings || [])
      .concat(Object.values(c.totals || {}))
      .concat((c.packs || []).map((p) => p.soc));

    expect(slots.length).toBeGreaterThan(10);
    for (const eid of slots) {
      expect(registry.has(eid)).toBe(true); // resolved, not constructed
      expect(eid).toContain("loft_"); // current area-prefixed id was read
    }
    expect((c.packs || []).map((p) => p.name)).toEqual(["BAT1", "BAT2"]);
  });

  it("omits a slot whose entity is missing rather than emitting null", async () => {
    // Omit non-marker flow slots (p_pv is the inverter classify marker, so it
    // must stay for the plant to resolve at all).
    const hass = makeHass({ batterySerials: ["BAT1"], omitKeys: ["p_load_demand", "e_grid_out_day"] });
    const c = flowCard(await GE.generateDashboard({ mode: "flow" }, hass));
    expect(c.load).toBeUndefined();
    expect(c.totals.export_today).toBeUndefined();
    expect(c.solar).toBeTruthy(); // unaffected slots still present
    expect(c.totals.pv_today).toBeTruthy();
    expect(hasNullEntity(c)).toBe(false);
  });

  it("adds kiosk-mode hints only when kiosk-mode is registered", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"] });
    const without = await GE.generateDashboard({ mode: "flow" }, hass);
    expect(view(without, "Flow").kiosk_mode).toBeUndefined();

    await withCards(["kiosk-mode"], async () => {
      const hass2 = makeHass({ batterySerials: ["BAT1"] });
      const withKiosk = await GE.generateDashboard({ mode: "flow" }, hass2);
      expect(view(withKiosk, "Flow").kiosk_mode).toEqual({
        hide_header: true,
        hide_sidebar: true,
      });
    });
  });

  it("falls back to classic for an unknown mode", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"] });
    const dash = await GE.generateDashboard({ mode: "nonsense" }, hass);
    expect(titles(dash)[0]).toBe("Overview");
    expect(view(dash, "Flow")).toBeUndefined();
  });

  it("renders the Flow panel on an EMS plant, with the load node on the EMS aggregate", async () => {
    // The controller carries real PV/grid/battery telemetry (#206); the load
    // node uses ems_calc_load_power since p_load_demand is gated off there.
    const hass = makeHass({ ems: true });
    const dash = await GE.generateDashboard({ mode: "flow" }, hass);
    expect(titles(dash)).toEqual(["Flow", "Overview", "Energy", "EMS Controls", "Diagnostics"]);
    const flow = view(dash, "Flow").cards[0];
    expect(flow.type).toBe("custom:givenergy-flow");
    expect(flow.load).toMatch(/_ems_calc_load_power$/);
    expect(flow.load).not.toMatch(/_p_load_demand$/);
  });

  it("wires the Flow load node to p_load_demand on a plain (non-EMS) plant", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"] });
    const flow = view(await GE.generateDashboard({ mode: "flow" }, hass), "Flow").cards[0];
    expect(flow.load).toMatch(/_p_load_demand$/);
  });
});

describe("glance mode", () => {
  const glanceCard = (dash) => view(dash, "Glance").cards[0];

  it("leads with a panel Glance view, then the full classic view set", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], acCoupled: true });
    const dash = await GE.generateDashboard({ mode: "glance" }, hass);
    expect(titles(dash)).toEqual([
      "Glance",
      "Overview",
      "Energy",
      "Batteries",
      "Battery Health",
      "Controls",
      "Diagnostics",
    ]);
    const gl = view(dash, "Glance");
    expect(gl.panel).toBe(true);
    expect(gl.cards.length).toBe(1);
    expect(gl.cards[0].type).toBe("custom:givenergy-glance");
  });

  it("resolves every glance slot from the registry and survives the loft_ prefix", async () => {
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2"], areaPrefix: "loft_" });
    const dash = await GE.generateDashboard({ mode: "glance" }, hass);
    const c = glanceCard(dash);
    const registry = await regSet(hass);

    const slots = [c.solar, c.grid, c.battery_power, c.battery_soc]
      .concat(c.solar_strings || [])
      .concat(Object.values(c.totals || {}))
      .concat((c.packs || []).map((p) => p.soc));

    expect(slots.length).toBeGreaterThan(8);
    for (const eid of slots) {
      expect(registry.has(eid)).toBe(true);
      expect(eid).toContain("loft_");
    }
    expect((c.packs || []).map((p) => p.name)).toEqual(["BAT1", "BAT2"]);
  });

  it("omits totals whose entities are missing rather than emitting null", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], omitKeys: ["e_grid_out_day", "e_grid_in_day"] });
    const c = glanceCard(await GE.generateDashboard({ mode: "glance" }, hass));
    expect(c.totals.export_today).toBeUndefined();
    expect(c.totals.import_today).toBeUndefined();
    expect(c.totals.pv_today).toBeTruthy();
    expect(hasNullEntity(c)).toBe(false);
  });

  it("renders the Glance panel on an EMS plant", async () => {
    const hass = makeHass({ ems: true });
    const dash = await GE.generateDashboard({ mode: "glance" }, hass);
    expect(titles(dash)).toEqual(["Glance", "Overview", "Energy", "EMS Controls", "Diagnostics"]);
    const gl = view(dash, "Glance").cards[0];
    expect(gl.type).toBe("custom:givenergy-glance");
  });
});

describe("all mode", () => {
  it("leads with Glance then Flow then Analyst then the full classic view set", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], acCoupled: true });
    const dash = await GE.generateDashboard({ mode: "all" }, hass);
    expect(titles(dash)).toEqual([
      "Glance",
      "Flow",
      "Analyst",
      "Overview",
      "Energy",
      "Batteries",
      "Battery Health",
      "Controls",
      "Diagnostics",
    ]);
    expect(view(dash, "Glance").cards[0].type).toBe("custom:givenergy-glance");
    expect(view(dash, "Flow").cards[0].type).toBe("custom:givenergy-flow");
    expect(view(dash, "Analyst").cards[0].type).toBe("custom:givenergy-analyst");
  });

  it("restores Glance + Flow on an EMS plant but holds Analyst back", async () => {
    // Analyst's energy ledger needs daily battery/house figures the controller
    // doesn't surface (#52), so it stays on its classic fallback on EMS.
    const hass = makeHass({ ems: true });
    const dash = await GE.generateDashboard({ mode: "all" }, hass);
    expect(titles(dash)).toEqual([
      "Glance",
      "Flow",
      "Overview",
      "Energy",
      "EMS Controls",
      "Diagnostics",
    ]);
    expect(view(dash, "Analyst")).toBeUndefined();
  });
});

describe("analyst mode", () => {
  const analystCard = (dash) => view(dash, "Analyst").cards[0];

  it("leads with a non-panel Analyst view with givenergy-analyst, apexcharts placeholder, and heatmaps", async () => {
    const hass = makeHass({ batterySerials: ["BAT1", "BAT2"], acCoupled: true });
    const dash = await GE.generateDashboard({ mode: "analyst" }, hass);
    expect(titles(dash)).toEqual([
      "Analyst",
      "Overview",
      "Energy",
      "Batteries",
      "Battery Health",
      "Controls",
      "Diagnostics",
    ]);
    const av = view(dash, "Analyst");
    expect(av.panel).toBeUndefined(); // non-panel
    expect(av.cards[0].type).toBe("custom:givenergy-analyst");
    // apexcharts not registered -> placeholder
    expect(av.cards[1].type).toBe("markdown");
    expect(av.cards[1].content).toContain("apexcharts-card");
    // one heatmap per battery pack
    expect(av.cards[2].type).toBe("custom:ge-cell-heatmap");
    expect(av.cards[3].type).toBe("custom:ge-cell-heatmap");
  });

  it("resolves all analyst entity slots from the registry and survives the loft_ prefix", async () => {
    const hass = makeHass({ batterySerials: ["BAT1"], areaPrefix: "loft_" });
    const dash = await GE.generateDashboard({ mode: "analyst" }, hass);
    const c = analystCard(dash);
    const registry = await regSet(hass);

    const liveSlots = [c.solar, c.grid, c.load, c.battery_power, c.battery_soc]
      .concat(c.solar_strings || [])
      .filter(Boolean);
    const totalSlots = Object.values(c.totals || {});
    const diagSlots  = Object.values(c.diag   || {});
    const allSlots   = liveSlots.concat(totalSlots).concat(diagSlots);

    expect(liveSlots.length).toBeGreaterThan(4);
    expect(totalSlots.length).toBe(6); // all 6 energy totals
    expect(diagSlots.length).toBeGreaterThan(4);

    for (const eid of allSlots) {
      expect(registry.has(eid)).toBe(true);
      expect(eid).toContain("loft_");
    }
    expect(hasNullEntity(c)).toBe(false);
  });

  it("omits missing totals and diag entities gracefully rather than emitting null", async () => {
    const hass = makeHass({
      batterySerials: ["BAT1"],
      omitKeys: ["e_grid_out_day", "e_grid_in_day", "consecutive_failures"],
    });
    const c = analystCard(await GE.generateDashboard({ mode: "analyst" }, hass));
    expect(c.totals.export_today).toBeUndefined();
    expect(c.totals.import_today).toBeUndefined();
    expect(c.totals.pv_today).toBeTruthy();
    expect(c.diag.consecutive_failures).toBeUndefined();
    expect(c.diag.t_inverter_heatsink).toBeTruthy();
    expect(hasNullEntity(c)).toBe(false);
  });

  it("falls back to the classic EMS view set (no Analyst view) for an EMS plant", async () => {
    const hass = makeHass({ ems: true });
    const dash = await GE.generateDashboard({ mode: "analyst" }, hass);
    expect(titles(dash)).toEqual(["Overview", "Energy", "EMS Controls", "Diagnostics"]);
    expect(view(dash, "Analyst")).toBeUndefined();
  });
});

// The cold-load custom-card race (#255): the apexcharts / power-flow HACS modules
// can still be registering when the strategy runs, so a synchronous haveCard()
// check would wrongly emit the "not installed" placeholder. ensureCards() gives an
// undefined-but-registering card a bounded chance to define first.
describe("cold-load custom-card race (#255)", () => {
  afterEach(() => {
    delete global.customElements;
  });

  it("waits for a slow-to-register card instead of showing the placeholder", async () => {
    const defined = new Set();
    const resolvers = [];
    global.customElements = {
      get: (n) => (defined.has(n) ? class {} : undefined),
      whenDefined: (n) =>
        new Promise((resolve) => {
          resolvers.push(() => {
            defined.add(n);
            resolve();
          });
        }),
    };
    const hass = makeHass({ batterySerials: ["BAT1"], acCoupled: true });
    // ensureCards registers its whenDefined waiters synchronously as generate()
    // starts; let a microtask pass, then "register" the HACS cards late.
    const p = GE.generateDashboard({ mode: "classic" }, hass);
    await Promise.resolve();
    resolvers.forEach((fn) => fn());
    const dash = await p;
    const flat = JSON.stringify(dash);
    expect(flat).not.toContain("is not installed");
    expect(flat).toContain("custom:apexcharts-card");
    expect(flat).toContain("custom:power-flow-card-plus");
  });

  it("offers the Generate Predbat Config action on both standard and EMS diagnostics", async () => {
    const std = await GE.generateDashboard({ mode: "classic" }, makeHass({ batterySerials: ["BAT1"] }));
    expect(JSON.stringify(std)).toContain("givenergy_local.generate_predbat_config");
    const ems = await GE.generateDashboard({ mode: "classic" }, makeHass({ ems: true }));
    expect(JSON.stringify(ems)).toContain("givenergy_local.generate_predbat_config");
  });

  it("still falls back to the placeholder for a genuinely absent card (bounded wait)", async () => {
    vi.useFakeTimers();
    try {
      // whenDefined never resolves; only the bounded timer lets generate() finish.
      global.customElements = {
        get: () => undefined,
        whenDefined: () => new Promise(() => {}),
      };
      const hass = makeHass({ batterySerials: ["BAT1"], acCoupled: true });
      const p = GE.generateDashboard({ mode: "classic" }, hass);
      await vi.advanceTimersByTimeAsync(2000);
      const dash = await p;
      expect(JSON.stringify(dash)).toContain("is not installed");
    } finally {
      vi.useRealTimers();
    }
  });
});
