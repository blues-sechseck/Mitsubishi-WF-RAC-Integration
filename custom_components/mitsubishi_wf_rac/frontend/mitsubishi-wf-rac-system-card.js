/*
 * Lovelace card for a Mitsubishi WF-RAC multi-split: the outdoor unit on top,
 * its indoor units below, a pipe between them that shows who is being served.
 *
 * Plain ES module, no build step. Everything is read from the entity and
 * device registries the frontend already has (hass.devices, hass.entities),
 * so the card needs no entity ids in its configuration.
 */

const DOMAIN = "mitsubishi_wf_rac";
const CARD_TYPE = "mitsubishi-wf-rac-system-card";
const NONE = "–";
const MIN_BOX_WIDTH = 130;

// Own strings are kept to the few the frontend cannot supply; everything
// else is the integration's entity names and HA's state formatting.
const STRINGS = {
  en: { noOutdoor: "No outdoor unit found", outdoorUnit: "Outdoor unit", title: "Title" },
  de: { noOutdoor: "Keine Außeneinheit gefunden", outdoorUnit: "Außeneinheit", title: "Titel" },
  es: { noOutdoor: "No se encontró ninguna unidad exterior", outdoorUnit: "Unidad exterior", title: "Título" },
  fr: { noOutdoor: "Aucune unité extérieure trouvée", outdoorUnit: "Unité extérieure", title: "Titre" },
  it: { noOutdoor: "Nessuna unità esterna trovata", outdoorUnit: "Unità esterna", title: "Titolo" },
  ja: { noOutdoor: "室外機が見つかりません", outdoorUnit: "室外機", title: "タイトル" },
  lt: { noOutdoor: "Lauko blokas nerastas", outdoorUnit: "Lauko blokas", title: "Pavadinimas" },
  lv: { noOutdoor: "Ārējā iekārta nav atrasta", outdoorUnit: "Ārējā iekārta", title: "Nosaukums" },
  nl: { noOutdoor: "Geen buitenunit gevonden", outdoorUnit: "Buitenunit", title: "Titel" },
  pl: { noOutdoor: "Nie znaleziono jednostki zewnętrznej", outdoorUnit: "Jednostka zewnętrzna", title: "Tytuł" },
  sv: { noOutdoor: "Ingen utomhusenhet hittades", outdoorUnit: "Utomhusenhet", title: "Rubrik" },
  tr: { noOutdoor: "Dış ünite bulunamadı", outdoorUnit: "Dış ünite", title: "Başlık" },
  "zh-hans": { noOutdoor: "未找到室外机", outdoorUnit: "室外机", title: "标题" },
  "zh-hant": { noOutdoor: "找不到室外機", outdoorUnit: "室外機", title: "標題" },
};

function strings(hass) {
  const lang = String((hass && hass.locale && hass.locale.language) || "en").toLowerCase();
  return STRINGS[lang] || STRINGS[lang.split("-")[0]] || STRINGS.en;
}

// ---------------------------------------------------------------- registry

function registries(hass) {
  return {
    devices: Object.values((hass && hass.devices) || {}),
    entities: Object.values((hass && hass.entities) || {}).filter(
      (entry) => entry.platform === DOMAIN && !entry.hidden
    ),
  };
}

// The outdoor unit is the device of this integration that other devices of
// the integration point to with via_device_id. Indoor units carry the same
// sensors (they mirror the outdoor readings), so entities alone cannot tell.
function findOutdoorDeviceId(hass) {
  const { devices, entities } = registries(hass);
  const ours = new Set(entities.map((entry) => entry.device_id).filter(Boolean));
  const parents = new Set(
    devices.filter((d) => ours.has(d.id) && d.via_device_id).map((d) => d.via_device_id)
  );
  const outdoor = devices.find((d) => ours.has(d.id) && parents.has(d.id));
  return outdoor ? outdoor.id : undefined;
}

function deviceName(device) {
  return (device && (device.name_by_user || device.name)) || NONE;
}

function findEntity(entities, deviceId, domain, key) {
  const entry = entities.find(
    (e) =>
      e.device_id === deviceId &&
      e.translation_key === key &&
      e.entity_id.startsWith(domain + ".")
  );
  return entry ? entry.entity_id : undefined;
}

function findClimate(entities, deviceId) {
  const entry = entities.find(
    (e) => e.device_id === deviceId && e.entity_id.startsWith("climate.")
  );
  return entry ? entry.entity_id : undefined;
}

// ------------------------------------------------------------------- model
//
// The model is plain data with the values already formatted. Comparing its
// JSON between hass updates is what keeps the card from re-rendering on
// every state change elsewhere in HA.

const UNKNOWN_STATES = ["unavailable", "unknown", "none"];

function usable(stateObj) {
  return Boolean(stateObj) && !UNKNOWN_STATES.includes(stateObj.state);
}

function formatState(hass, entityId) {
  const stateObj = entityId && hass.states[entityId];
  if (!usable(stateObj)) return NONE;
  return typeof hass.formatEntityState === "function"
    ? hass.formatEntityState(stateObj)
    : stateObj.state;
}

function formatAttribute(hass, entityId, attribute) {
  const stateObj = entityId && hass.states[entityId];
  if (!stateObj || stateObj.attributes[attribute] == null) return NONE;
  return typeof hass.formatEntityAttributeValue === "function"
    ? String(hass.formatEntityAttributeValue(stateObj, attribute))
    : String(stateObj.attributes[attribute]);
}

function isOn(hass, entityId) {
  const stateObj = entityId && hass.states[entityId];
  return Boolean(stateObj) && stateObj.state === "on";
}

// The name to show for a badge or tooltip: the entity's own name, which the
// frontend has already translated, then the friendly name.
function entityLabel(hass, entityId) {
  if (!entityId) return "";
  const entry = hass.entities && hass.entities[entityId];
  const stateObj = hass.states[entityId];
  return (
    (entry && entry.name) ||
    (stateObj && stateObj.attributes.friendly_name) ||
    entityId
  );
}

// "Klima Schlafzimmer" and "Klima Wohnzimmer" read better as the room alone:
// drop a leading word every name shares, but only if every name keeps
// something after it.
function trimSharedPrefix(names) {
  if (names.length < 2) return names;
  const first = (name) => name.split(/\s+/)[0];
  const word = first(names[0]);
  const shared = names.every((name) => first(name) === word && name.slice(word.length).trim());
  return shared ? names.map((name) => name.slice(word.length).trim()) : names;
}

function buildModel(hass, config) {
  const t = strings(hass);
  const { devices, entities } = registries(hass);
  const outdoorId = config.outdoor_unit || findOutdoorDeviceId(hass);
  const outdoorDevice = devices.find((d) => d.id === outdoorId);
  const model = { title: config.title || "", noOutdoor: t.noOutdoor, outdoor: null, members: [] };
  if (!outdoorDevice) return model;

  const id = (domain, key) => findEntity(entities, outdoorId, domain, key);
  const frequency = id("sensor", "compressor_frequency");
  const direction = id("sensor", "cool_hot_judge");
  const temperature = id("sensor", "outdoor");
  const current = id("sensor", "operating_current");
  const defrost = id("binary_sensor", "defrost");
  const directionState = direction && hass.states[direction];
  model.outdoor = {
    name: deviceName(outdoorDevice),
    direction:
      directionState && ["heating", "cooling"].includes(directionState.state)
        ? directionState.state
        : "unknown",
    directionText: formatState(hass, direction),
    frequency: formatState(hass, frequency),
    temperature: formatState(hass, temperature),
    current: current ? formatState(hass, current) : "",
    defrost: isOn(hass, defrost),
    defrostLabel: entityLabel(hass, defrost),
    frequencyLabel: entityLabel(hass, frequency),
    temperatureLabel: entityLabel(hass, temperature),
    currentLabel: entityLabel(hass, current),
    moreInfo: frequency || direction || temperature || "",
  };

  model.members = devices
    .filter((d) => d.via_device_id === outdoorId)
    .map((device) => {
      const climate = findClimate(entities, device.id);
      const demand = findEntity(entities, device.id, "binary_sensor", "compressor");
      const waiting = findEntity(entities, device.id, "binary_sensor", "waiting_for_outdoor_unit");
      const climateState = climate && hass.states[climate];
      return {
        deviceId: device.id,
        name: deviceName(device),
        climate: climate || "",
        mode: formatState(hass, climate),
        off: Boolean(climateState) && climateState.state === "off",
        current: formatAttribute(hass, climate, "current_temperature"),
        target: formatAttribute(hass, climate, "temperature"),
        demand: isOn(hass, demand),
        demandLabel: entityLabel(hass, demand),
        waiting: isOn(hass, waiting),
        waitingLabel: entityLabel(hass, waiting),
      };
    })
    .sort((a, b) => a.name.localeCompare(b.name));
  const names = trimSharedPrefix(model.members.map((m) => m.name));
  model.members.forEach((member, index) => {
    member.label = names[index];
  });
  return model;
}

// ------------------------------------------------------------------ render

const STYLE = `
  :host { display: block; }
  ha-card { padding: 16px; container-type: inline-size; }
  .title { font-size: 1.2em; font-weight: 500; padding-bottom: 12px; color: var(--primary-text-color); }
  .empty { color: var(--secondary-text-color); padding: 8px 0; }
  .system {
    --heat: var(--state-climate-heat-color, #ff8100);
    --cool: var(--state-climate-cool-color, #2b9af9);
    --amber: var(--warning-color, #ffa600);
    --flow: var(--secondary-text-color);
    --box: var(--ha-card-background, var(--card-background-color, #fff));
  }
  .system.heating { --flow: var(--heat); }
  .system.cooling { --flow: var(--cool); }
  button.box {
    font: inherit; color: var(--primary-text-color); text-align: center; cursor: pointer;
    background: var(--box); border: 1px solid var(--divider-color); border-radius: 12px;
    padding: 10px 8px; min-width: 0; display: flex; flex-direction: column; align-items: center; gap: 4px;
  }
  button.box:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .outdoor { margin: 0 auto; width: min(100%, 320px); box-sizing: border-box; }
  .heating .outdoor { border-color: var(--heat); background: color-mix(in srgb, var(--heat) 12%, var(--box)); }
  .cooling .outdoor { border-color: var(--cool); background: color-mix(in srgb, var(--cool) 12%, var(--box)); }
  .head { display: flex; align-items: center; gap: 6px; font-weight: 500; max-width: 100%; }
  .head span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .heating .outdoor .head ha-icon { color: var(--heat); }
  .cooling .outdoor .head ha-icon { color: var(--cool); }
  .values { display: flex; flex-wrap: wrap; justify-content: center; gap: 2px 12px; font-size: 0.95em; }
  .big { font-size: 1.3em; font-weight: 500; }
  .sub { color: var(--secondary-text-color); font-size: 0.85em; }
  .badges { display: flex; flex-wrap: wrap; justify-content: center; gap: 4px; }
  .chip {
    display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px;
    border-radius: 50%; flex: none; color: var(--primary-text-color);
    background: var(--secondary-background-color, rgba(127,127,127,.15));
  }
  .chip ha-icon { --mdc-icon-size: 14px; }
  .chip.demand { background: color-mix(in srgb, var(--flow) 30%, transparent); }
  .chip.waiting { background: color-mix(in srgb, var(--amber) 35%, transparent); }
  .chip.defrost { background: color-mix(in srgb, var(--cool) 30%, transparent); }
  .pipes { display: block; width: 100%; height: 44px; }
  .pipe { fill: none; vector-effect: non-scaling-stroke; stroke-linecap: round; }
  .pipe.idle { stroke: var(--divider-color); stroke-width: 2; }
  .pipe.off { stroke: var(--disabled-text-color, #9e9e9e); stroke-width: 1; opacity: .6; }
  .pipe.waiting { stroke: var(--amber); stroke-width: 2.5; stroke-dasharray: 6 6; }
  .pipe.flow { stroke: var(--flow); stroke-width: 4; stroke-dasharray: 8 8; animation: flow 0.8s linear infinite; }
  @keyframes flow { to { stroke-dashoffset: -16; } }
  @media (prefers-reduced-motion: reduce) { .pipe.flow { animation: none; } }
  .indoor { display: grid; gap: 8px; }
  .indoor .name { font-weight: 500; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  button.box.serving { border-color: var(--flow); }
  button.box.off { opacity: .7; }
  .temps { font-size: 1.05em; display: flex; flex-wrap: wrap; justify-content: center; column-gap: 4px; }
  .temps span, .values span, .sub { white-space: nowrap; }
  /* Compact layout: one full-width row per indoor unit, a trunk down the left. */
  .bus .outdoor { width: 100%; }
  /* The trunk and branches are plain boxes so they follow the real row heights. */
  .rows { position: relative; display: flex; flex-direction: column; gap: 8px; margin-top: 12px; padding-left: 20px; }
  .row { position: relative; --gap: 8px; }
  .row:first-child { --gap: 12px; }
  .seg { position: absolute; left: -12px; width: 2px; background: var(--flow); opacity: .5; }
  .seg.up { top: calc(-1 * var(--gap)); height: calc(50% + var(--gap)); }
  .seg.down { top: 50%; height: 50%; }
  .branch { position: absolute; left: -12px; width: 12px; top: calc(50% - 1px); height: 2px; }
  .branch.idle { background: var(--divider-color); }
  .branch.off { background: var(--disabled-text-color, #9e9e9e); height: 1px; top: 50%; opacity: .6; }
  .branch.waiting { background: repeating-linear-gradient(90deg, var(--amber) 0 4px, transparent 4px 7px); }
  .branch.flow {
    height: 4px; top: calc(50% - 2px);
    background: repeating-linear-gradient(90deg, var(--flow) 0 5px, transparent 5px 10px);
    background-size: 10px 100%; animation: branch-flow 0.8s linear infinite;
  }
  @keyframes branch-flow { to { background-position-x: 10px; } }
  @media (prefers-reduced-motion: reduce) { .branch.flow { animation: none; } }
  .bus button.box { flex-direction: row; flex-wrap: wrap; justify-content: space-between; text-align: left; width: 100%; gap: 2px 10px; }
  .bus .name { flex: 1 1 80px; }
  .bus .badges { flex: none; }
  @container (max-width: 420px) {
    .indoor .name, .temps { font-size: 0.85em; }
    button.box { padding: 8px 4px; }
  }
`;

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children) if (child) node.append(child);
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

function icon(name) {
  return el("ha-icon", { icon: name });
}

// Icon-only: the entity's name is the tooltip, so a long translated name
// cannot push the chip out of its box.
function chip(kind, iconName, label) {
  return el("span", { class: `chip ${kind}`, title: label, "aria-label": label }, icon(iconName));
}

function pipeClass(member) {
  if (member.off) return "off";
  if (member.waiting) return "waiting";
  if (member.demand) return "flow";
  return "idle";
}

class MitsubishiWfRacSystemCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._signature = "";
  }

  static getConfigElement() {
    return document.createElement(`${CARD_TYPE}-editor`);
  }

  static getStubConfig(hass) {
    const outdoor = findOutdoorDeviceId(hass);
    return outdoor ? { outdoor_unit: outdoor } : {};
  }

  connectedCallback() {
    // Width, not a container query: the layout changes structure, so the
    // choice has to be made in script. Only a change of layout re-renders,
    // and the compact layout changes height, never width, so it cannot
    // trigger itself.
    this._observer = new ResizeObserver(() => this._measure());
    this._observer.observe(this);
  }

  disconnectedCallback() {
    if (this._observer) this._observer.disconnect();
    this._observer = null;
  }

  _measure() {
    const count = this._model ? this._model.members.length : 0;
    const width = this.getBoundingClientRect().width;
    // Card padding (2 x 16) and the 8px gaps between boxes come off first.
    const perBox = (width - 32 - 8 * (count - 1)) / Math.max(count, 1);
    const compact = width > 0 && count > 1 && perBox < MIN_BOX_WIDTH;
    if (compact === Boolean(this._compact)) return;
    this._compact = compact;
    this._signature = "";
    if (this._hass) this._update();
  }

  setConfig(config) {
    this._config = { ...config };
    this._signature = "";
    if (this._hass) this._update();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  getCardSize() {
    return 2 + 2 + (this._model && this._model.title ? 1 : 0);
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: 4, min_rows: 3 };
  }

  _update() {
    const model = buildModel(this._hass, this._config);
    this._model = model;
    const signature = JSON.stringify(model);
    if (signature === this._signature) return;
    this._signature = signature;
    this._render(model);
    this._measure();
  }

  _moreInfo(entityId) {
    if (!entityId) return;
    this.dispatchEvent(
      new CustomEvent("hass-more-info", { bubbles: true, composed: true, detail: { entityId } })
    );
  }

  _render(model) {
    const card = el("ha-card");
    if (model.title) card.append(el("div", { class: "title", text: model.title }));
    if (!model.outdoor) {
      card.append(el("div", { class: "empty", text: model.noOutdoor }));
    } else {
      card.append(this._system(model));
    }
    this.shadowRoot.replaceChildren(el("style", { text: STYLE }), card);
  }

  _system(model) {
    const { outdoor, members } = model;
    const system = el("div", { class: `system ${outdoor.direction}` });

    const directionIcon =
      outdoor.direction === "heating" ? "mdi:fire" : outdoor.direction === "cooling" ? "mdi:snowflake" : "mdi:air-conditioner";
    const values = el("div", { class: "values" });
    values.append(el("span", { class: "big", title: outdoor.frequencyLabel, text: outdoor.frequency }));
    values.append(el("span", { title: outdoor.temperatureLabel, text: outdoor.temperature }));
    if (outdoor.current) values.append(el("span", { title: outdoor.currentLabel, text: outdoor.current }));
    const box = el(
      "button",
      { class: "box outdoor", type: "button" },
      el("div", { class: "head" }, icon(directionIcon), el("span", { text: outdoor.name })),
      el("div", { class: "sub", text: outdoor.directionText }),
      values
    );
    if (outdoor.defrost) {
      box.append(el("div", { class: "badges" }, chip("defrost", "mdi:snowflake-melt", outdoor.defrostLabel)));
    }
    box.addEventListener("click", () => this._moreInfo(outdoor.moreInfo));
    system.append(box);

    const count = members.length;
    if (!count) return system;
    if (this._compact) return this._bus(system, members);

    // Equal columns, so the centre of column i is (i + 0.5) / count of the
    // width: the pipes can be drawn in a stretched viewBox without measuring.
    const svg = svgEl("svg", { class: "pipes", viewBox: "0 0 100 100", preserveAspectRatio: "none", "aria-hidden": "true" });
    members.forEach((member, index) => {
      const x = ((index + 0.5) / count) * 100;
      svg.append(svgEl("path", { class: `pipe ${pipeClass(member)}`, d: `M50 0 C50 55 ${x} 45 ${x} 100` }));
    });
    system.append(svg);

    const row = el("div", { class: "indoor" });
    row.style.gridTemplateColumns = `repeat(${count}, minmax(0, 1fr))`;
    for (const member of members) row.append(this._indoorBox(member));
    system.append(row);
    return system;
  }

  _indoorBox(member) {
    const serving = member.demand && !member.off;
    const unit = el(
      "button",
      { class: `box${serving ? " serving" : ""}${member.off ? " off" : ""}`, type: "button", title: member.name },
      el("div", { class: "name", text: member.label }),
      el("div", { class: "sub", text: member.mode }),
      el("div", { class: "temps" }, el("span", { text: member.current }), el("span", { text: `→ ${member.target}` }))
    );
    const chips = el("div", { class: "badges" });
    if (member.demand) chips.append(chip("demand", "mdi:flash", member.demandLabel));
    if (member.waiting) chips.append(chip("waiting", "mdi:timer-sand", member.waitingLabel));
    if (chips.childElementCount) unit.append(chips);
    unit.addEventListener("click", () => this._moreInfo(member.climate));
    return unit;
  }

  // Narrow card, many indoor units: one row per unit, hung on a trunk that
  // runs down the left from the outdoor unit.
  _bus(system, members) {
    system.classList.add("bus");
    const rows = el("div", { class: "rows" });
    members.forEach((member, index) => {
      const row = el("div", { class: "row" }, el("div", { class: "seg up" }));
      if (index < members.length - 1) row.append(el("div", { class: "seg down" }));
      row.append(el("div", { class: `branch ${pipeClass(member)}` }), this._indoorBox(member));
      rows.append(row);
    });
    system.append(rows);
    return system;
  }
}

// ------------------------------------------------------------------ editor

class MitsubishiWfRacSystemCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _render() {
    if (!this._hass || !this._config) return;
    if (!this._form) {
      this._form = document.createElement("ha-form");
      this._form.addEventListener("value-changed", (ev) => {
        this.dispatchEvent(
          new CustomEvent("config-changed", {
            bubbles: true,
            composed: true,
            detail: { config: { ...ev.detail.value, type: `custom:${CARD_TYPE}` } },
          })
        );
      });
      this.append(this._form);
    }
    const t = strings(this._hass);
    this._form.hass = this._hass;
    this._form.data = this._config;
    this._form.schema = [
      { name: "outdoor_unit", selector: { device: { integration: DOMAIN } } },
      { name: "title", selector: { text: {} } },
    ];
    this._form.computeLabel = (schema) =>
      schema.name === "outdoor_unit" ? t.outdoorUnit : t.title;
  }
}

if (!customElements.get(CARD_TYPE)) {
  customElements.define(CARD_TYPE, MitsubishiWfRacSystemCard);
  customElements.define(`${CARD_TYPE}-editor`, MitsubishiWfRacSystemCardEditor);
}

window.customCards = window.customCards || [];
window.customCards.push({
  type: CARD_TYPE,
  name: "Mitsubishi WF-RAC system",
  description: "An outdoor unit with its indoor units and which of them the compressor is serving.",
  preview: true,
});
