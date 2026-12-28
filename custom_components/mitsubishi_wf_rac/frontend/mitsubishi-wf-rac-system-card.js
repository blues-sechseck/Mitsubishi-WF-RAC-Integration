/*
 * Lovelace card for a Mitsubishi WF-RAC system: the outdoor unit on top, its
 * indoor units below, a pipe between them that shows who is being served.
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
  en: { noOutdoor: "No outdoor unit found", outdoorUnit: "Outdoor unit", title: "Title", overview: "Overview", circuit: "Refrigerant circuit", superheat: "Superheat", view: "View", hotGas: "Hot gas", coil: "Coil", outlet: "Outlet", air: "Outdoor air", eev: "EEV", compressor: "Compressor", valve: "4-way valve", enlarge: "Enlarge", close: "Close" },
  de: { noOutdoor: "Keine Außeneinheit gefunden", outdoorUnit: "Außeneinheit", title: "Titel", overview: "Übersicht", circuit: "Kältekreis", superheat: "Überhitzung", view: "Ansicht", hotGas: "Heißgas", coil: "Wärmetauscher", outlet: "Austritt", air: "Außenluft", eev: "EEV", compressor: "Verdichter", valve: "4-Wege", enlarge: "Vergrößern", close: "Schließen" },
  es: { noOutdoor: "No se encontró ninguna unidad exterior", outdoorUnit: "Unidad exterior", title: "Título", overview: "Resumen", circuit: "Circuito frigorífico", superheat: "Sobrecalentamiento", view: "Vista", hotGas: "Gas caliente", coil: "Intercambiador", outlet: "Salida", air: "Aire exterior", eev: "EEV", compressor: "Compresor", valve: "4 vías", enlarge: "Ampliar", close: "Cerrar" },
  fr: { noOutdoor: "Aucune unité extérieure trouvée", outdoorUnit: "Unité extérieure", title: "Titre", overview: "Aperçu", circuit: "Circuit frigorifique", superheat: "Surchauffe", view: "Vue", hotGas: "Gaz chaud", coil: "Échangeur", outlet: "Sortie", air: "Air extérieur", eev: "EEV", compressor: "Compresseur", valve: "4 voies", enlarge: "Agrandir", close: "Fermer" },
  it: { noOutdoor: "Nessuna unità esterna trovata", outdoorUnit: "Unità esterna", title: "Titolo", overview: "Panoramica", circuit: "Circuito frigorifero", superheat: "Surriscaldamento", view: "Vista", hotGas: "Gas caldo", coil: "Scambiatore", outlet: "Uscita", air: "Aria esterna", eev: "EEV", compressor: "Compressore", valve: "4 vie", enlarge: "Ingrandisci", close: "Chiudi" },
  ja: { noOutdoor: "室外機が見つかりません", outdoorUnit: "室外機", title: "タイトル", overview: "概要", circuit: "冷媒回路", superheat: "過熱度", view: "表示", hotGas: "高温ガス", coil: "熱交換器", outlet: "出口", air: "外気", eev: "EEV", compressor: "圧縮機", valve: "四方弁", enlarge: "拡大", close: "閉じる" },
  lt: { noOutdoor: "Lauko blokas nerastas", outdoorUnit: "Lauko blokas", title: "Pavadinimas", overview: "Apžvalga", circuit: "Šaltnešio kontūras", superheat: "Perkaitimas", view: "Rodinys", hotGas: "Karštos dujos", coil: "Šilumokaitis", outlet: "Išėjimas", air: "Lauko oras", eev: "EEV", compressor: "Kompresorius", valve: "4 krypčių", enlarge: "Padidinti", close: "Uždaryti" },
  lv: { noOutdoor: "Ārējā iekārta nav atrasta", outdoorUnit: "Ārējā iekārta", title: "Nosaukums", overview: "Pārskats", circuit: "Dzesēšanas kontūrs", superheat: "Pārkarsējums", view: "Skats", hotGas: "Karstā gāze", coil: "Siltummainis", outlet: "Izeja", air: "Āra gaiss", eev: "EEV", compressor: "Kompresors", valve: "4 virzienu", enlarge: "Palielināt", close: "Aizvērt" },
  nl: { noOutdoor: "Geen buitenunit gevonden", outdoorUnit: "Buitenunit", title: "Titel", overview: "Overzicht", circuit: "Koudemiddelcircuit", superheat: "Oververhitting", view: "Weergave", hotGas: "Heetgas", coil: "Warmtewisselaar", outlet: "Uitlaat", air: "Buitenlucht", eev: "EEV", compressor: "Compressor", valve: "4-wegklep", enlarge: "Vergroten", close: "Sluiten" },
  pl: { noOutdoor: "Nie znaleziono jednostki zewnętrznej", outdoorUnit: "Jednostka zewnętrzna", title: "Tytuł", overview: "Przegląd", circuit: "Obieg czynnika", superheat: "Przegrzanie", view: "Widok", hotGas: "Gorący gaz", coil: "Wymiennik", outlet: "Wylot", air: "Powietrze zewn.", eev: "EEV", compressor: "Sprężarka", valve: "4-drogowy", enlarge: "Powiększ", close: "Zamknij" },
  sv: { noOutdoor: "Ingen utomhusenhet hittades", outdoorUnit: "Utomhusenhet", title: "Rubrik", overview: "Översikt", circuit: "Köldmediekrets", superheat: "Överhettning", view: "Vy", hotGas: "Hetgas", coil: "Värmeväxlare", outlet: "Utlopp", air: "Uteluft", eev: "EEV", compressor: "Kompressor", valve: "4-vägs", enlarge: "Förstora", close: "Stäng" },
  tr: { noOutdoor: "Dış ünite bulunamadı", outdoorUnit: "Dış ünite", title: "Başlık", overview: "Genel bakış", circuit: "Soğutucu devresi", superheat: "Aşırı ısınma", view: "Görünüm", hotGas: "Sıcak gaz", coil: "Eşanjör", outlet: "Çıkış", air: "Dış hava", eev: "EEV", compressor: "Kompresör", valve: "4 yollu", enlarge: "Büyüt", close: "Kapat" },
  "zh-hans": { noOutdoor: "未找到室外机", outdoorUnit: "室外机", title: "标题", overview: "概览", circuit: "制冷回路", superheat: "过热度", view: "视图", hotGas: "热气", coil: "换热器", outlet: "出口", air: "室外空气", eev: "EEV", compressor: "压缩机", valve: "四通阀", enlarge: "放大", close: "关闭" },
  "zh-hant": { noOutdoor: "找不到室外機", outdoorUnit: "室外機", title: "標題", overview: "概覽", circuit: "冷媒迴路", superheat: "過熱度", view: "檢視", hotGas: "熱氣", coil: "熱交換器", outlet: "出口", air: "室外空氣", eev: "EEV", compressor: "壓縮機", valve: "四通閥", enlarge: "放大", close: "關閉" },
};

function strings(hass) {
  const lang = String((hass && hass.locale && hass.locale.language) || "en").toLowerCase();
  return STRINGS[lang] || STRINGS[lang.split("-")[0]] || STRINGS.en;
}

// ---------------------------------------------------------------- registry

function registries(hass) {
  return {
    devices: Object.values((hass && hass.devices) || {}),
    // Hidden entities are kept: hiding only keeps an entity off generated
    // dashboards, and users hide diagnostic sensors that this card shows.
    entities: Object.values((hass && hass.entities) || {}).filter(
      (entry) => entry.platform === DOMAIN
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

// A single-split without an outdoor unit device: the indoor unit carries the
// outdoor readings too, so it can stand for both. Several such units leave
// the choice to the card's configuration.
function findOnlyIndoorDeviceId(hass) {
  const { devices, entities } = registries(hass);
  const indoor = devices.filter((d) => findClimate(entities, d.id));
  return indoor.length === 1 ? indoor[0].id : undefined;
}

// Other integrations link their devices to ours as well, a thermostat that
// wraps the climate entity for example. Only ours are indoor units.
function indoorDevices(devices, entities, outdoorDevice) {
  if (findClimate(entities, outdoorDevice.id)) return [outdoorDevice];
  const ours = new Set(entities.map((entry) => entry.device_id));
  return devices.filter((d) => d.via_device_id === outdoorDevice.id && ours.has(d.id));
}

function deviceName(device) {
  return (device && (device.name_by_user || device.name)) || NONE;
}

// A visible entity wins over a hidden one with the same key.
function pickEntity(matches) {
  const entry = matches.find((e) => !e.hidden) || matches[0];
  return entry ? entry.entity_id : undefined;
}

function findEntity(entities, deviceId, domain, key) {
  return pickEntity(
    entities.filter(
      (e) =>
        e.device_id === deviceId &&
        e.translation_key === key &&
        e.entity_id.startsWith(domain + ".")
    )
  );
}

function findClimate(entities, deviceId) {
  return pickEntity(
    entities.filter((e) => e.device_id === deviceId && e.entity_id.startsWith("climate."))
  );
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

function valueOf(hass, entityId) {
  return { id: entityId || "", t: entityId ? formatState(hass, entityId) : NONE, l: entityLabel(hass, entityId) };
}

function numeric(hass, entityId) {
  const stateObj = entityId && hass.states[entityId];
  if (!usable(stateObj)) return null;
  const number = parseFloat(stateObj.state);
  return Number.isFinite(number) ? number : null;
}

// The readings the refrigerant-circuit view draws. Kept apart from the
// overview model so the overview does not re-render on EEV or coil changes.
function buildCircuit(hass, entities, outdoorId, model, known) {
  const id = (domain, key, deviceId) => findEntity(entities, deviceId || outdoorId, domain, key);
  const format = new Intl.NumberFormat((hass.locale && hass.locale.language) || undefined, {
    maximumFractionDigits: 1,
  });
  const cooling = model.outdoor.direction === "cooling";
  const circuit = {
    running: (numeric(hass, known.frequency) || 0) > 0,
    hz: numeric(hass, known.frequency) || 0,
    outdoor: {
      frequency: valueOf(hass, known.frequency),
      current: valueOf(hass, known.current),
      hotGas: valueOf(hass, id("sensor", "hot_gas_temp")),
      coil: valueOf(hass, id("sensor", "outdoor_coil_temp")),
      air: valueOf(hass, known.temperature),
      defrost: valueOf(hass, known.defrost),
    },
    members: [],
  };
  for (const member of model.members) {
    const deviceId = member.deviceId;
    const position = id("sensor", "eev_position", deviceId);
    const pulses = id("sensor", "eev_pulses", deviceId);
    const eev = position && usable(hass.states[position]) ? position : pulses || position;
    // Position is in percent; raw pulses are taken against the usual full
    // stroke of 500.
    const raw = numeric(hass, eev);
    const opening = raw === null ? null : eev === position ? raw / 100 : raw / 500;
    const coilId = id("sensor", "indoor_coil_temp", deviceId);
    const outletId = id("sensor", "indoor_coil_outlet_temp", deviceId);
    const coilTemp = numeric(hass, coilId);
    const outletTemp = numeric(hass, outletId);
    const superheat =
      cooling && member.demand && coilTemp !== null && outletTemp !== null
        ? { id: outletId, l: strings(hass).superheat, t: `${strings(hass).superheat} ${format.format(outletTemp - coilTemp)} K` }
        : null;
    circuit.members.push({
      eev: valueOf(hass, eev),
      eevLevel: opening !== null ? Math.round(Math.min(Math.max(opening, 0), 1) * 50) / 50 : null,
      coil: valueOf(hass, coilId),
      outlet: valueOf(hass, outletId),
      superheat,
      temps: { id: member.climate, l: member.name, t: `${member.current} \u2192 ${member.target}` },
      fan: {
        id: member.climate,
        l: member.name,
        t: formatAttribute(hass, member.climate, "fan_mode"),
      },
      demandChip: valueOf(hass, member.demandId),
      waitingChip: valueOf(hass, member.waitingId),
    });
  }
  return circuit;
}

function buildModel(hass, config, view) {
  const t = strings(hass);
  const { devices, entities } = registries(hass);
  const outdoorId = config.outdoor_unit || findOutdoorDeviceId(hass) || findOnlyIndoorDeviceId(hass);
  const outdoorDevice = devices.find((d) => d.id === outdoorId);
  const model = { view, title: config.title || "", noOutdoor: t.noOutdoor, outdoor: null, members: [] };
  if (!outdoorDevice) return model;

  const indoor = indoorDevices(devices, entities, outdoorDevice);
  const id = (domain, key) => findEntity(entities, outdoorId, domain, key);
  const frequency = id("sensor", "compressor_frequency");
  const direction = id("sensor", "cool_hot_judge");
  const temperature = id("sensor", "outdoor");
  const current = id("sensor", "operating_current");
  const defrost = id("binary_sensor", "defrost");
  const directionState = direction && hass.states[direction];
  model.outdoor = {
    name: indoor.includes(outdoorDevice) ? t.outdoorUnit : deviceName(outdoorDevice),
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
    defrostId: defrost || "",
  };

  model.members = indoor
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
        fanOnly: Boolean(climateState) && climateState.state === "fan_only",
        current: formatAttribute(hass, climate, "current_temperature"),
        target: formatAttribute(hass, climate, "temperature"),
        demand: isOn(hass, demand),
        demandLabel: entityLabel(hass, demand),
        demandId: demand || "",
        waitingId: waiting || "",
        waiting: isOn(hass, waiting),
        waitingLabel: entityLabel(hass, waiting),
      };
    })
    .sort((a, b) => a.name.localeCompare(b.name));
  const names = trimSharedPrefix(model.members.map((m) => m.name));
  model.members.forEach((member, index) => {
    member.label = names[index];
  });
  if (view === "circuit") model.circuit = buildCircuit(hass, entities, outdoorId, model, { frequency, current, temperature, defrost });
  return model;
}

// ------------------------------------------------------------------ render

const STYLE = `
  :host { display: block; }
  ha-card { padding: 16px; container-type: inline-size; }
  .toolbar { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 12px; }
  .switch { display: inline-flex; }
  .icon-button {
    display: inline-flex; padding: 6px; border: none; border-radius: 50%; cursor: pointer;
    background: transparent; color: var(--secondary-text-color);
  }
  .icon-button:hover { background: color-mix(in srgb, var(--primary-text-color) 8%, transparent); }
  .icon-button:focus-visible { outline: 2px solid var(--primary-color); }
  dialog.zoom {
    width: min(96vw, 1200px); max-width: none; max-height: 94vh; padding: 0; border: none;
    border-radius: var(--ha-card-border-radius, 12px);
    background: var(--ha-card-background, var(--card-background-color, #fff)); color: var(--primary-text-color);
  }
  dialog.zoom:focus, dialog.zoom:focus-visible { outline: none; }
  dialog.zoom::backdrop { background: rgba(0, 0, 0, .55); }
  .zoom-body { padding: 16px 20px 20px; container-type: inline-size; }
  .zoom-body .zoom-title { flex: 1; font-size: 1.2em; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .zoom-body svg.circuit { max-height: calc(94vh - 100px); }
  .switch button {
    font: inherit; font-size: 0.85em; padding: 4px 14px; cursor: pointer;
    background: transparent; color: var(--primary-text-color);
    border: 1px solid var(--primary-color, #03a9f4);
  }
  .switch button:first-child { border-radius: 8px 0 0 8px; }
  .switch button:last-child { border-radius: 0 8px 8px 0; margin-left: -1px; }
  .switch button[aria-pressed="true"] { background: var(--primary-color, #03a9f4); color: var(--text-primary-color, #fff); }
  .circuit {
    display: block; width: 100%; height: auto;
    --heat: var(--state-climate-heat-color, #ff8100);
    --cool: var(--state-climate-cool-color, #2b9af9);
    --liquid: #a08a4a;
    --amber: var(--warning-color, #ffa600);
    --grey: var(--disabled-text-color, #9e9e9e);
  }
  .circuit text { font-size: 14px; fill: var(--primary-text-color); font-family: inherit; }
  .circuit .sub, .circuit .mark { fill: var(--secondary-text-color); }
  .circuit .sub { font-size: 12px; }
  /* Current and target share one line in a 210px box. */
  .circuit .temps { font-size: 12.5px; }
  .circuit text.lab { font-size: 11px; fill: var(--secondary-text-color); }
  .circuit .air { fill: none; stroke: var(--secondary-text-color); stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; }
  .circuit .name { font-weight: 500; }
  /* Only what opens an entity takes the pointer: thin strokes and glyphs
     alone are too small to hit, so each of those carries an area to tap. */
  .circuit * { pointer-events: none; }
  .circuit [data-entity], .circuit [data-entity] * { pointer-events: auto; cursor: pointer; }
  .circuit .hit, .circuit .unit[data-entity] { fill: transparent; }
  .circuit .val:hover text { text-decoration: underline; }
  .circuit .unit { fill: none; stroke: var(--divider-color); stroke-width: 1.5; }
  .circuit .unit.off { opacity: .6; }
  .circuit .unit.serving.heating { stroke: var(--heat); }
  .circuit .unit.serving.cooling { stroke: var(--cool); }
  .circuit .part { fill: var(--ha-card-background, var(--card-background-color, #fff)); stroke: var(--primary-text-color); stroke-width: 1.5; }
  .circuit .vline, .circuit .coil { fill: none; stroke-width: 3; stroke-linecap: round; stroke-linejoin: round; }
  .circuit .coil { stroke-width: 2.5; }
  .circuit .hot { stroke: var(--heat); color: var(--heat); }
  .circuit .cold { stroke: var(--cool); color: var(--cool); }
  .circuit .liq { stroke: var(--liquid); color: var(--liquid); }
  .circuit .neutral { stroke: var(--grey); color: var(--grey); }
  /* A pipe is a dark rim with its colour inside, drawn in layers so that
     joints merge; refrigerant moves along it as beads. */
  .circuit .rim, .circuit .core, .circuit .dots, .circuit .gap {
    fill: none; stroke-linecap: round; stroke-linejoin: round; transition: opacity .5s, stroke .5s;
  }
  .circuit .rim { stroke: color-mix(in srgb, currentColor 55%, #000); stroke-width: 6; }
  .circuit .core { stroke: currentColor; stroke-width: 3.2; }
  .circuit .gap { stroke: var(--ha-card-background, var(--card-background-color, #fff)); stroke-width: 10; stroke-linecap: butt; }
  .circuit .dots { stroke: color-mix(in srgb, currentColor 25%, #fff); stroke-width: 3.2; stroke-dasharray: 0 11; opacity: 0; }
  .circuit .dots.run { opacity: 1; animation: cflow var(--flow-dur, .8s) linear infinite; }
  .circuit .dim { opacity: .35; }
  .circuit .dots:not(.run) { opacity: 0; }
  .circuit .core.wait { stroke: var(--amber); stroke-dasharray: 5 5; }
  .circuit .rim.wait { stroke: color-mix(in srgb, var(--amber) 55%, #000); }
  @keyframes cflow { from { stroke-dashoffset: var(--o, 0px); } to { stroke-dashoffset: calc(var(--o, 0px) - 11px); } }
  .circuit .eevfill { fill: var(--liquid); stroke: none; }
  .circuit .outline { fill: none; stroke: var(--primary-text-color); stroke-width: 1.5; }
  .circuit .piston { fill: color-mix(in srgb, var(--primary-text-color) 15%, transparent); stroke: var(--primary-text-color); stroke-width: 1.5; }
  .circuit .rotor .cam { transform-origin: 0 0; }
  .circuit .rotor.spin .cam { animation: spin var(--rotor-dur, 1.5s) linear infinite; }
  .circuit .cchip { cursor: pointer; }
  .circuit .cchip circle { fill: var(--secondary-background-color, rgba(127,127,127,.25)); }
  .circuit .cchip.demand circle { fill: color-mix(in srgb, var(--heat) 45%, transparent); }
  .circuit.cooling .cchip.demand circle { fill: color-mix(in srgb, var(--cool) 45%, transparent); }
  .circuit .cchip.waiting circle { fill: color-mix(in srgb, var(--amber) 55%, transparent); }
  .circuit .cchip.defrost circle { fill: color-mix(in srgb, var(--cool) 45%, transparent); }
  .circuit .cchip polygon, .circuit .cchip rect { fill: var(--primary-text-color); }
  .circuit .stroke { fill: none; stroke: var(--primary-text-color); stroke-width: 1.5; stroke-linecap: round; }
  .circuit .fan.spin .blades { animation: spin 1.2s linear infinite; }
  .circuit .blades { transform-origin: 0 0; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) {
    .circuit .dots.run, .circuit .fan.spin .blades, .circuit .rotor.spin .cam { animation: none; }
    .circuit .rim, .circuit .core, .circuit .dots { transition: none; }
  }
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

function svgEl(tag, attrs, content) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (content !== undefined) node.textContent = content;
  return node;
}

// Brings `current` in line with `next` in place. Replacing the nodes would
// restart every animation on each update and leave no state to transition
// from; where the structure differs, the subtree is replaced after all.
function morph(current, next) {
  if (current.nodeType !== next.nodeType || current.nodeName !== next.nodeName) {
    current.replaceWith(next);
    return;
  }
  if (current.nodeType === Node.TEXT_NODE) {
    if (current.data !== next.data) current.data = next.data;
    return;
  }
  for (const { name } of [...current.attributes]) {
    if (!next.hasAttribute(name)) current.removeAttribute(name);
  }
  for (const { name, value } of [...next.attributes]) {
    if (current.getAttribute(name) !== value) current.setAttribute(name, value);
  }
  const children = [...next.childNodes];
  if (current.childNodes.length !== children.length) {
    current.replaceChildren(...children);
    return;
  }
  children.forEach((child, index) => morph(current.childNodes[index], child));
}

// A polyline whose right-angle corners are drawn as arcs.
function roundedPath(points, radius) {
  let d = `M${points[0][0]} ${points[0][1]}`;
  for (let i = 1; i < points.length - 1; i += 1) {
    const [px, py] = points[i - 1];
    const [cx, cy] = points[i];
    const [nx, ny] = points[i + 1];
    const into = Math.hypot(cx - px, cy - py);
    const out = Math.hypot(nx - cx, ny - cy);
    const turn = (cx - px) * (ny - cy) - (cy - py) * (nx - cx);
    const r = Math.min(radius, into / 2, out / 2);
    if (!turn || !r) {
      d += ` L${cx} ${cy}`;
      continue;
    }
    const ax = cx - ((cx - px) / into) * r;
    const ay = cy - ((cy - py) / into) * r;
    const bx = cx + ((nx - cx) / out) * r;
    const by = cy + ((ny - cy) / out) * r;
    d += ` L${ax} ${ay} A${r} ${r} 0 0 ${turn > 0 ? 1 : 0} ${bx} ${by}`;
  }
  const [lx, ly] = points[points.length - 1];
  return `${d} L${lx} ${ly}`;
}

// The radius roundedPath gives the corner at points[i].
function cornerRadius(points, i, radius) {
  if (i <= 0 || i >= points.length - 1) return 0;
  const [px, py] = points[i - 1];
  const [cx, cy] = points[i];
  const [nx, ny] = points[i + 1];
  if (!((cx - px) * (ny - cy) - (cy - py) * (nx - cx))) return 0;
  return Math.min(radius, Math.hypot(cx - px, cy - py) / 2, Math.hypot(nx - cx, ny - cy) / 2);
}

// Length along roundedPath(points, radius) up to a point on one of its
// straight stretches, so a piece drawn on top can carry its beads in step.
function lengthTo(points, radius, x, y) {
  let length = 0;
  for (let i = 1; i < points.length; i += 1) {
    const [px, py] = points[i - 1];
    const [cx, cy] = points[i];
    const before = cornerRadius(points, i - 1, radius);
    if (Math.min(px, cx) <= x && x <= Math.max(px, cx) && Math.min(py, cy) <= y && y <= Math.max(py, cy)) {
      return length + Math.hypot(x - px, y - py) - before;
    }
    const after = cornerRadius(points, i, radius);
    // Each corner trades 2r of straight line for a quarter circle.
    length += Math.hypot(cx - px, cy - py) - before - after + (after * Math.PI) / 2;
  }
  return length;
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
    // One listener for the whole card: nodes are updated in place, so a
    // listener on one could outlive the entity it was made for.
    this.shadowRoot.addEventListener("click", (ev) => {
      const target = ev.target.closest && ev.target.closest("[data-entity], [data-view], [data-action]");
      if (!target) {
        // A click on the backdrop lands on the dialog itself.
        if (ev.target === this._zoomDialog) this._zoomDialog.close();
        return;
      }
      if (target.dataset.action === "zoom") {
        this._zoomDialog.showModal();
        this._signature = "";
        this._update();
      } else if (target.dataset.action === "close") {
        this._zoomDialog.close();
      } else if (target.dataset.view) {
        this._view = target.dataset.view;
        this._signature = "";
        this._update();
      } else {
        // The enlarged view is in the top layer and would cover the
        // more-info dialog, so it makes way.
        if (this._zoomDialog && this._zoomDialog.open) this._zoomDialog.close();
        this._moreInfo(target.dataset.entity);
      }
    });
    this._config = {};
    this._signature = "";
  }

  static getConfigElement() {
    return document.createElement(`${CARD_TYPE}-editor`);
  }

  static getStubConfig(hass) {
    const outdoor = findOutdoorDeviceId(hass) || findOnlyIndoorDeviceId(hass);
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
    // The toggle is local; only a changed `view` option resets it.
    if (this._view === undefined || config.view !== (this._config || {}).view) {
      this._view = config.view === "circuit" ? "circuit" : "overview";
    }
    this._config = { ...config };
    this._signature = "";
    if (this._hass) this._update();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  getCardSize() {
    const rows = this._model ? this._model.members.length : 2;
    const base = this._view === "circuit" ? 3 + 3 * Math.max(rows, 1) : 4;
    return base + (this._model && this._model.title ? 1 : 0);
  }

  // The height depends on the member count and the chosen view, so a fixed
  // row count would let the content spill over the next card in a sections view.
  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  _update() {
    const model = buildModel(this._hass, this._config, this._view);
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
      const t = strings(this._hass);
      card.append(
        el(
          "div",
          { class: "toolbar" },
          this._switch(model),
          el("button", { class: "icon-button", type: "button", title: t.enlarge, "aria-label": t.enlarge, "data-action": "zoom" }, icon("mdi:arrow-expand"))
        )
      );
      card.append(model.view === "circuit" ? this._circuit(model) : this._system(model, this._compact));
    }
    const current = this.shadowRoot.querySelector("ha-card");
    if (current) {
      morph(current, card);
    } else {
      // The dialog stays the same node for as long as the card lives:
      // replacing it would close it.
      this._zoomDialog = el("dialog", { class: "zoom" });
      this.shadowRoot.replaceChildren(el("style", { text: STYLE }), card, this._zoomDialog);
    }
    if (this._zoomDialog.open && model.outdoor) this._renderZoom(model);
  }

  // The same view once more, at the size of the screen; never compact.
  _renderZoom(model) {
    const t = strings(this._hass);
    const body = el(
      "div",
      { class: "zoom-body" },
      el(
        "div",
        { class: "toolbar" },
        el("div", { class: "zoom-title", text: model.title || model.outdoor.name }),
        this._switch(model),
        el("button", { class: "icon-button", type: "button", title: t.close, "aria-label": t.close, "data-action": "close" }, icon("mdi:close"))
      ),
      model.view === "circuit" ? this._circuit(model) : this._system(model, false)
    );
    const current = this._zoomDialog.firstElementChild;
    if (current) morph(current, body);
    else this._zoomDialog.append(body);
  }

  _switch(model) {
    const t = strings(this._hass);
    const group = el("div", { class: "switch", role: "group" });
    for (const [view, label] of [["overview", t.overview], ["circuit", t.circuit]]) {
      group.append(el("button", { type: "button", text: label, "aria-pressed": String(model.view === view), "data-view": view }));
    }
    return group;
  }

  _system(model, compact) {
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
      { class: "box outdoor", type: "button", "data-entity": outdoor.moreInfo },
      el("div", { class: "head" }, icon(directionIcon), el("span", { text: outdoor.name })),
      el("div", { class: "sub", text: outdoor.directionText }),
      values
    );
    if (outdoor.defrost) {
      box.append(el("div", { class: "badges" }, chip("defrost", "mdi:snowflake-melt", outdoor.defrostLabel)));
    }
    system.append(box);

    const count = members.length;
    if (!count) return system;
    if (compact) return this._bus(system, members);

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

  // ---------------------------------------------------------- circuit view

  // One SVG in a fixed-width viewBox, so it scales with the card. Pipes are
  // drawn in the direction the refrigerant flows, which is what the dash
  // animation follows.
  _circuit(model) {
    const { outdoor, members, circuit } = model;
    const t = strings(this._hass);
    const count = Math.max(members.length, 1);
    const ROW = 150;
    const TOP = 10;
    const rowY = (i) => TOP + 68 + i * ROW;
    const gasY = (i) => rowY(i) - 22;
    const liqY = (i) => rowY(i) + 22;
    // A multi-split outdoor unit has a gas and a liquid line of its own for
    // each indoor unit, each room's EEV sitting at its port. The headers that
    // feed these lines are inside the outdoor unit, so its box grows with the
    // number of indoor units.
    const LIQUID_OUT = 270;
    const BOX_RIGHT = 292;
    const BOX_BOTTOM = Math.max(285, liqY(count - 1) + 16);
    const height = Math.max(BOX_BOTTOM + 4, TOP + count * ROW);
    const GAS_X = 240;
    const LIQ_X = 254;
    const EEV_X = 273;
    const IN_X = 326;
    const heating = outdoor.direction === "heating";
    const cooling = outdoor.direction === "cooling";
    const running = circuit.running;
    const state = running ? "run" : "idle";
    // Role of each line: the hot gas side is the compressor discharge and,
    // while heating, the gas line to the indoor units; the cold side is the
    // suction. The liquid line keeps its own colour up to the EEV; behind it
    // the refrigerant is cold, on the outdoor side while heating and on the
    // indoor side while cooling.
    const role = (hot) => (heating || cooling ? (hot ? "hot" : "cold") : "neutral");
    const roles = {
      D: role(true),
      S: role(false),
      C: role(cooling),
      E: role(heating),
      LO: heating ? "cold" : cooling ? "liq" : "neutral",
      LI: heating ? "liq" : cooling ? "cold" : "neutral",
    };

    // The beads run faster the harder the compressor works, the rotor too.
    const hz = circuit.hz;
    const clamp = (value, low, high) => Math.min(Math.max(value, low), high);
    const flowDur = hz > 0 ? clamp(24 / hz, 0.25, 1.5).toFixed(2) : "1.50";
    const rotorDur = hz > 0 ? clamp(40 / hz, 0.4, 3).toFixed(2) : "3.00";
    const svg = svgEl("svg", {
      class: `circuit ${outdoor.direction}`,
      viewBox: `0 0 520 ${height}`,
      role: "img",
      style: `--flow-dur: ${flowDur}s; --rotor-dur: ${rotorDur}s`,
    });
    const add = (node) => {
      svg.append(node);
      return node;
    };
    // Pipes go into layers below every part: all rims, then all colours, so
    // joints merge, then the beads, then the bridges where one line crosses
    // another.
    const layers = {};
    for (const name of ["rims", "cores", "beads", "bridges"]) layers[name] = add(svgEl("g", {}));
    const BEND = 8;
    const strokes = (group, d, kind, mode, offset) => {
      group.append(svgEl("path", { class: `rim ${kind} ${mode}`, d }));
      group.append(svgEl("path", { class: `core ${kind} ${mode}`, d }));
      const beads = svgEl("path", { class: `dots ${kind} ${mode}`, d });
      if (offset) beads.setAttribute("style", `--o: ${offset.toFixed(1)}px`);
      return beads;
    };
    // `bridges` are points on a horizontal stretch where it passes over a
    // vertical line.
    const pipe = (points, kind, mode, reverse, bridges) => {
      const pts = reverse ? [...points].reverse() : points;
      const d = roundedPath(pts, BEND);
      layers.rims.append(svgEl("path", { class: `rim ${kind} ${mode}`, d }));
      layers.cores.append(svgEl("path", { class: `core ${kind} ${mode}`, d }));
      layers.beads.append(svgEl("path", { class: `dots ${kind} ${mode}`, d }));
      for (const [x, y] of bridges || []) {
        const index = pts.findIndex((p, i) => i > 0 && p[1] === y && pts[i - 1][1] === y && Math.min(p[0], pts[i - 1][0]) <= x && x <= Math.max(p[0], pts[i - 1][0]));
        if (index < 0) continue;
        const sign = Math.sign(pts[index][0] - pts[index - 1][0]);
        const from = [x - 8 * sign, y];
        const piece = `M${from[0]} ${y} L${x + 8 * sign} ${y}`;
        const group = svgEl("g", {});
        group.append(svgEl("path", { class: "gap", d: piece }));
        group.append(strokes(group, piece, kind, mode, lengthTo(pts, BEND, from[0], y) % 11));
        layers.bridges.append(group);
      }
    };
    const text = (x, y, content, extra) => svgEl("text", { x, y, ...(extra || {}) }, content);
    // A reading with its name above it; tapping opens the entity behind it.
    const value = (x, y, v, anchor, label, extra) => {
      const group = svgEl("g", { class: "val" });
      group.append(svgEl("title", {}, v.l));
      const common = { "text-anchor": anchor || "start" };
      if (v.id) {
        group.setAttribute("data-entity", v.id);
        // Text cannot be measured before it is shown; this estimate errs wide.
        const width = Math.max(label ? label.length * 6.6 : 0, String(v.t).length * 8.6) + 10;
        const left = anchor === "middle" ? x - width / 2 : anchor === "end" ? x - width + 5 : x - 5;
        const top = label ? y - 28 : y - 16;
        group.append(svgEl("rect", { class: "hit", x: left, y: top, width, height: y + 6 - top }));
      }
      if (label) group.append(text(x, y - 14, label, { ...common, class: "lab" }));
      group.append(text(x, y, v.t, { ...common, ...(extra || {}) }));
      add(group);
    };
    const chipAt = (x, y, kind, v) => {
      const group = svgEl("g", { class: `cchip ${kind}`, transform: `translate(${x} ${y})` });
      group.append(svgEl("title", {}, v.l), svgEl("circle", { r: 9 }));
      if (kind === "waiting") {
        group.append(svgEl("rect", { x: -4, y: -5, width: 3, height: 10 }), svgEl("rect", { x: 1, y: -5, width: 3, height: 10 }));
      } else if (kind === "demand") {
        group.append(svgEl("polygon", { points: "1,-6 -4,1 0,1 -1,6 4,-1 0,-1" }));
      } else {
        group.append(svgEl("path", { class: "stroke", d: "M0 -5 V5 M-4.3 -2.5 L4.3 2.5 M-4.3 2.5 L4.3 -2.5" }));
      }
      if (v.id) group.setAttribute("data-entity", v.id);
      add(group);
    };
    const coil = (cx, top, bottom, kind) => {
      const step = (bottom - top) / 8;
      let d = `M${cx} ${top}`;
      for (let i = 1; i < 8; i += 1) d += ` L${cx + (i % 2 ? -7 : 7)} ${top + step * i}`;
      add(svgEl("path", { class: `coil ${kind}`, d: `${d} L${cx} ${bottom}` }));
    };
    // A header feeds one branch per indoor unit from feedY. A stretch of it
    // only carries refrigerant while a branch beyond it is being served.
    const header = (x, feedY, branches, kind, reverse) => {
      const sides = [
        branches.filter((b) => b.y < feedY).sort((a, b) => b.y - a.y),
        branches.filter((b) => b.y > feedY).sort((a, b) => a.y - b.y),
      ];
      for (const side of sides) {
        let from = feedY;
        side.forEach((branch, k) => {
          const served = side.slice(k).some((b) => b.mode === "run");
          pipe([[x, from], [x, branch.y]], kind, served ? "run" : running ? "dim" : "idle", reverse);
          from = branch.y;
        });
      }
    };
    const shorten = (name) => (name.length > 16 ? `${name.slice(0, 15)}…` : name);

    // Outdoor unit.
    const COIL_X = 36;
    const VALVE_X = 148;
    // Like the overview: the unit itself opens its main reading.
    const outdoorBox = add(svgEl("rect", { class: "unit", x: 4, y: 4, width: BOX_RIGHT - 4, height: BOX_BOTTOM - 4, rx: 10 }));
    if (outdoor.moreInfo) outdoorBox.setAttribute("data-entity", outdoor.moreInfo);
    const title = text(12, 18, shorten(outdoor.name), { class: "name" });
    title.append(svgEl("title", {}, outdoor.name));
    add(title);
    if (outdoor.defrost) chipAt(BOX_RIGHT - 14, 16, "defrost", circuit.outdoor.defrost);

    // Lines first, so the parts sit on top of them.
    const portC = VALVE_X - 8;
    const portE = VALVE_X + 8;
    pipe([[portE, 187 - 20], [portE, 71]], roles.D, state, false);
    pipe([[portC, 71], [portC, 187 - 20]], roles.S, state, false);
    pipe([[portC, 41], [portC, 24], [COIL_X, 24], [COIL_X, 40]], roles.C, state, heating);
    pipe([[portE, 41], [portE, 24], [GAS_X, 24]], roles.E, state, cooling);
    // The liquid line from the outdoor coil passes over the gas header if
    // that reaches down past it.
    const overGas = gasY(count - 1) > LIQUID_OUT ? [[GAS_X, LIQUID_OUT]] : [];
    pipe([[COIL_X, 130], [COIL_X, LIQUID_OUT], [LIQ_X, LIQUID_OUT]], roles.LO, state, heating, overGas);
    const memberMode = (member) => (member.waiting ? "wait" : running ? (member.demand ? "run" : "dim") : "idle");
    header(GAS_X, 24, members.map((m, i) => ({ y: gasY(i), mode: memberMode(m) })), roles.E, cooling);
    header(LIQ_X, LIQUID_OUT, members.map((m, i) => ({ y: liqY(i), mode: memberMode(m) })), roles.LO, heating);

    coil(COIL_X, 40, 130, heating ? "cold" : cooling ? "hot" : "neutral");
    // Air arrows on the outside of the coil.
    for (const y of [62, 85, 108]) add(svgEl("path", { class: "air", d: `M8 ${y} H22 M18 ${y - 4} L22 ${y} L18 ${y + 4}` }));
    // Valve: the inner lines show which way it is switched.
    add(svgEl("rect", { class: "part", x: VALVE_X - 15, y: 41, width: 30, height: 30, rx: 3 }));
    if (cooling) {
      add(svgEl("path", { class: `vline ${roles.D} idle`, d: `M${portE} 71 L${portC} 41` }));
      add(svgEl("path", { class: `vline ${roles.S} idle`, d: `M${portC} 71 L${portE} 41` }));
    } else if (heating) {
      add(svgEl("path", { class: `vline ${roles.D} idle`, d: `M${portE} 71 V41` }));
      add(svgEl("path", { class: `vline ${roles.S} idle`, d: `M${portC} 71 V41` }));
    }
    add(text(VALVE_X + 24, 60, t.valve, { class: "lab" }));
    // A rolling-piston compressor: the piston circles the shaft.
    const rotor = add(svgEl("g", { class: `rotor${running ? " spin" : ""}`, transform: `translate(${VALVE_X} 185)` }));
    if (circuit.outdoor.frequency.id) rotor.setAttribute("data-entity", circuit.outdoor.frequency.id);
    rotor.append(svgEl("circle", { class: "part", r: 20 }));
    const cam = svgEl("g", { class: "cam" });
    cam.append(svgEl("circle", { class: "piston", cx: 5, r: 11 }), svgEl("circle", { class: "stroke", r: 1.5 }));
    rotor.append(cam);

    value(VALVE_X + 16, 124, circuit.outdoor.hotGas, "start", t.hotGas);
    value(COIL_X + 14, 90, circuit.outdoor.coil, "start", t.coil);
    value(COIL_X + 12, 176, circuit.outdoor.air, "start", t.air);
    value(VALVE_X, 238, circuit.outdoor.frequency, "middle", t.compressor);
    value(VALVE_X, 254, circuit.outdoor.current, "middle");

    // Indoor units.
    members.forEach((member, i) => {
      const cy = rowY(i);
      const data = circuit.members[i];
      const mode = memberMode(member);
      const serving = member.demand && !member.off;
      const box = add(svgEl("rect", { class: `unit${serving ? ` serving ${outdoor.direction}` : ""}${member.off ? " off" : ""}`, x: 308, y: cy - 68, width: 210, height: 136, rx: 10 }));
      if (member.climate) box.setAttribute("data-entity", member.climate);
      const name = text(316, cy - 52, shorten(member.label), { class: "name" });
      name.append(svgEl("title", {}, member.name));
      add(name);

      // A gas line passes over the liquid header where that runs past it.
      const liquidSpan = [Math.min(liqY(0), LIQUID_OUT), Math.max(liqY(count - 1), LIQUID_OUT)];
      const overLiquid = gasY(i) > liquidSpan[0] && gasY(i) < liquidSpan[1] ? [[LIQ_X, gasY(i)]] : [];
      pipe([[GAS_X, gasY(i)], [IN_X, gasY(i)]], roles.E, mode, cooling, overLiquid);
      pipe([[LIQ_X, liqY(i)], [EEV_X, liqY(i)]], roles.LO, mode, heating);
      pipe([[EEV_X, liqY(i)], [IN_X, liqY(i)]], roles.LI, mode, heating);
      // The coil runs from the gas line's end to the liquid line's end.
      coil(IN_X, gasY(i), liqY(i), heating ? "hot" : cooling ? "cold" : "neutral");
      const ex = EEV_X;
      const ey = liqY(i);
      const diamond = `${ex},${ey - 9} ${ex + 9},${ey} ${ex},${ey + 9} ${ex - 9},${ey}`;
      const valve = add(svgEl("g", {}));
      if (data.eev.id) valve.setAttribute("data-entity", data.eev.id);
      valve.append(svgEl("polygon", { class: "part", points: diamond }));
      // Filled from the bottom as far as the valve is open.
      if (data.eevLevel) {
        const top = ey + 9 - 18 * data.eevLevel;
        const half = 9 - Math.abs(top - ey);
        const corners = top < ey ? ` ${ex + 9},${ey} ${ex},${ey + 9} ${ex - 9},${ey}` : ` ${ex},${ey + 9}`;
        valve.append(svgEl("polygon", { class: "eevfill", points: `${ex - half},${top} ${ex + half},${top}${corners}` }));
      }
      valve.append(svgEl("polygon", { class: "outline", points: diamond }));
      value(ex, liqY(i) - 14, data.eev, "middle", t.eev);

      value(IN_X + 14, cy - 14, data.outlet, "start", t.outlet);
      value(IN_X + 14, cy + 12, data.coil, "start", t.coil);
      if (data.superheat) value(316, cy + 54, data.superheat, "start", "", { class: "sub" });

      const fan = svgEl("g", { class: `fan${serving || member.fanOnly ? " spin" : ""}`, transform: `translate(464 ${cy + 4})` });
      if (member.climate) fan.setAttribute("data-entity", member.climate);
      fan.append(svgEl("circle", { class: "part", r: 15 }));
      const blades = svgEl("g", { class: "blades" });
      blades.append(svgEl("path", { class: "stroke", d: "M0 0 V-11 M0 0 L9.5 5.5 M0 0 L-9.5 5.5" }));
      fan.append(blades);
      add(fan);
      value(464, cy - 24, data.temps, "middle", "", { class: "temps" });
      value(464, cy + 36, data.fan, "middle", "", { class: "sub" });

      if (member.demand) chipAt(506, cy - 54, "demand", data.demandChip);
      if (member.waiting) chipAt(486, cy - 54, "waiting", data.waitingChip);
    });
    return svg;
  }

  _indoorBox(member) {
    const serving = member.demand && !member.off;
    const unit = el(
      "button",
      { class: `box${serving ? " serving" : ""}${member.off ? " off" : ""}`, type: "button", title: member.name, "data-entity": member.climate },
      el("div", { class: "name", text: member.label }),
      el("div", { class: "sub", text: member.mode }),
      el("div", { class: "temps" }, el("span", { text: member.current }), el("span", { text: `→ ${member.target}` }))
    );
    const chips = el("div", { class: "badges" });
    if (member.demand) chips.append(chip("demand", "mdi:flash", member.demandLabel));
    if (member.waiting) chips.append(chip("waiting", "mdi:timer-sand", member.waitingLabel));
    if (chips.childElementCount) unit.append(chips);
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
      {
        name: "view",
        selector: {
          select: {
            mode: "dropdown",
            options: [
              { value: "overview", label: t.overview },
              { value: "circuit", label: t.circuit },
            ],
          },
        },
      },
    ];
    const labels = { outdoor_unit: t.outdoorUnit, title: t.title, view: t.view };
    this._form.computeLabel = (schema) => labels[schema.name];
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
