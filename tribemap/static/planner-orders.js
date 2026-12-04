/* Orders for the selected unit and plan. */
const PlannerOrders = (() => {
  const sections = ["Activities", "Transfers", "Skills", "Auto-GM", "GM Actions", "Review"];
  const outcomes = {
    "Hunting": "Provisions",
    "Furrier": "Furs, skins and provisions",
    "Herding": "Animals",
    "Fishing": "Provisions",
    "Woodwork · Clubs": "Use wood from the forest",
    "Woodwork · Wagons": "10 workers and 6 starting logs per wagon",
    "Forestry": "Logs for future turns",
    "Mining · Salt": "Salt",
    "Curing": "Skins",
    "Tanning": "Skins",
  };
  const simpleActivities = {
    "HUNTING|PROVS|NONE": "Hunting", "FISHING|PROVS|NONE": "Fishing",
    "FURRIER|FURRIER|NONE": "Furrier", "HERDING|ANIMALS|NONE": "Herding",
    "WOODWORK|CLUB|FOREST": "Woodwork · Clubs", "WOODWORK|WAGON|NONE": "Woodwork · Wagons",
    "FORESTRY|LOG|NONE": "Forestry", "CURING|SKIN|NONE": "Curing", "TANNING|SKIN|NONE": "Tanning",
  };
  const forest = new Set(["CH", "D", "DF", "DH", "JG", "JH", "UJS", "LCM", "LJM", "UM"]);
  const waterResources = /\b(lake|ocean|river|coast)\b/i;
  let catalogSource, catalog;
  let view = sections[0];

  const key = (u, plan) => `worksheet.${plan.turn}.${plan.variant}.${u.unit}`;
  const endpoint = (plan, suffix) => `/api/planner/${plan.turn}/${suffix}?variant=${encodeURIComponent(plan.variant)}`;
  const pending = new Map();
  const reviews = new WeakMap();
  const changedGmActions = new WeakSet();
  const validations = new WeakMap();

  function draft(u, plan) {
    const id = key(u, plan);
    const saved = plan.worksheet?.[u.unit];
    const recovery = recall(id + ".pending", null);
    const result = structuredClone(pending.get(id)?.orders ||
      (recovery?.revision === (saved?.revision || 0) ? recovery.orders : null) ||
      saved?.orders || recall(id, null) ||
      { rows: [], cap: null, skills: u.kind === "Tribe" ? ["", "", ""] : [], gm: [] });
    if (typeof result.gm === "string") result.gm = result.gm ? [result.gm] : [];
    result.gm ??= [];
    result.rows ??= [];
    result.skills ??= [];
    if (u.kind === "Tribe") result.skills = Array.from({ length: 3 }, (_, i) => result.skills[i] ?? "");
    result.transfers ??= [];
    result.comments ??= [];
    result.research ??= [];
    result.auto_gm ??= {};
    return result;
  }

  const transferAnalyses = new WeakMap();
  const wagonCount = (order) => sum(order.rows.filter(([name, , , fields]) => fields?.activity
    ? fields.activity.toUpperCase() === "WOODWORK" && fields.item?.toUpperCase() === "WAGON"
    : name === "Woodwork · Wagons").map(([, workers]) => Math.floor(workers / 10)));

  function observedOutputs(row, u, plan) {
    if (u.new) return null;
    const codes = activityCatalog(plan).get(row[0]);
    const fields = row[3];
    const activity = fields?.activity?.toUpperCase() || codes?.activity;
    const item = fields?.item?.toUpperCase() || codes?.item;
    const distinction = fields?.distinction?.toUpperCase() || codes?.distinction || "NONE";
    const seasonal = ["HUNTING", "FURRIER", "MINING"].includes(activity);
    const matches = (plan.activity_observations || []).filter((result) =>
      result.activity === activity && result.item === item && result.distinction === distinction &&
      result.level === (u.skills[result.skill] || 0) &&
      (!seasonal || (result.season?.toLowerCase() === "winter") === plan.calendar.winter));
    const local = matches.filter((result) => result.terrain && result.terrain === u.where?.terrain);
    const samples = local.length ? local : matches;
    if (!samples.length) return null;
    const goods = new Map();
    for (const sample of samples) {
      for (const [good, qty] of Object.entries(sample.goods)) {
        const total = goods.get(good) || { qty: 0, workers: 0 };
        total.qty += qty;
        total.workers += sample.workers;
        goods.set(good, total);
      }
    }
    const turns = [...new Set(samples.map((sample) => sample.turn))];
    const { skill, level } = samples[0];
    return {
      outputs: [...goods].map(([good, total]) => [good, total.qty / total.workers, "per worker"]),
      source: `${plan.skill_info[skill]?.skill || skill} ${level} · ${samples.length} ${samples.length === 1 ? "observation" : "observations"} · ${turns.join(", ")}${local.length ? " · same terrain" : ""}`,
    };
  }

  function activityOutputs(row, u, plan) {
    if (row[3]?.outputs) return { outputs: row[3].outputs, source: "Manual estimate" };
    if (row[2] != null) return { outputs: [["PROVS", row[2], "per worker"]], source: "Manual estimate" };
    return observedOutputs(row, u, plan) || { outputs: [], source: "No matching observations" };
  }

  function plannedOutput([code, amount, basis], workers, plan) {
    const good = code.trim().toUpperCase();
    const qty = workers ? Math.round((amount || 0) * (basis === "per worker" ? workers : 1)) : 0;
    return [good, qty, plan.goods_catalog?.[good]?.short || good];
  }

  function transferAnalysis(plan) {
    if (!transferAnalyses.has(plan)) {
      const orders = new Map(plan.units.map((u) => [u.unit, draft(u, plan)]));
      transferAnalyses.set(plan, PlannerTransfers.analyse(plan, orders, (order, unit) => ({
        yields: order.rows.flatMap((row) => activityOutputs(row, unit, plan).outputs.map((output) => {
          const [code, qty, name] = plannedOutput(output, row[1], plan);
          const activity = row[3]?.activity || activityCatalog(plan).get(row[0])?.activity;
          return { code, qty, name, deferred: name.toUpperCase() === "LOG" && activity?.toUpperCase() === "FORESTRY" };
        })),
        materials: [["LOG", wagonCount(order) * 6], ...order.rows.flatMap((row) => row[3]?.materials || [])],
      })));
    }
    return transferAnalyses.get(plan);
  }

  function saveDraft(u, plan, orders) {
    const id = key(u, plan);
    const entry = pending.get(id) || { revision: plan.worksheet?.[u.unit]?.revision || 0 };
    Object.assign(entry, { orders, plan, unit: u.unit, error: "" });
    pending.set(id, entry);
    store(id + ".pending", { revision: entry.revision, orders });
    if (JSON.stringify(orders.gm || []) !== JSON.stringify(plan.worksheet?.[u.unit]?.orders.gm || [])) {
      changedGmActions.add(plan);
    }
    transferAnalyses.delete(plan);
    reviews.delete(plan);
    const validation = validations.get(plan);
    if (validation?.baseline === "plan" && !validation.running) validations.delete(plan);
    writePending(id, entry);
  }

  function status() {
    const node = document.getElementById("plSaveStatus");
    if (!node) return;
    const error = [...pending.values()].find((entry) => entry.error);
    const plan = state.planner;
    const recovery = plan?.units.some((u) => {
      const saved = recall(key(u, plan) + ".pending", null);
      return saved && saved.revision !== (plan.worksheet?.[u.unit]?.revision || 0);
    });
    node.textContent = error ? error.error : pending.size ? "Saving draft…" : recovery
      ? "An earlier unsaved edit remains in this browser." : "Drafts save with the plan";
    node.classList.toggle("pl-flag", Boolean(error));
  }

  function writePending(id, entry) {
    if (entry.sending) return entry.sending;
    entry.sending = (async () => {
      while (true) {
        const orders = entry.orders;
        try {
          const { revision } = await api(endpoint(entry.plan, `worksheet/${entry.unit}`),
            { method: "PUT", json: { orders, revision: entry.revision } });
          entry.revision = revision;
          (entry.plan.worksheet ??= {})[entry.unit] = { revision, orders };
          if (orders === entry.orders) {
            pending.delete(id);
            store(id, null);
            store(id + ".pending", null);
            break;
          }
          store(id + ".pending", { revision, orders: entry.orders });
        } catch (err) {
          entry.error = `Draft kept in browser · ${err.message}`;
          break;
        }
      }
    })().finally(() => { entry.sending = null; status(); });
    status();
    return entry.sending;
  }

  async function flush(plan) {
    for (const u of plan?.units || []) {
      const id = key(u, plan);
      if (!pending.has(id) && (recall(id + ".pending", null)?.revision === (plan.worksheet?.[u.unit]?.revision || 0) || (!plan.worksheet?.[u.unit] &&
          recall(id, null)))) {
        saveDraft(u, plan, draft(u, plan));
      }
    }
    await Promise.all([...pending].map(([id, entry]) => writePending(id, entry)));
    if (pending.size) throw new Error([...pending.values()][0].error || "Drafts are still saving.");
  }

  function activityCatalog(plan) {
    if (catalogSource === plan.activity_info && catalog) return catalog;
    catalogSource = plan.activity_info;
    catalog = new Map();
    for (const item of plan.activity_info || []) {
      if (item.activity === "SCOUTING") continue;  // derived from the routes
      const key = [item.activity, item.item, item.distinction].join("|");
      const title = [item.activity, item.item, item.distinction].filter((value, index) =>
        value && value !== "NONE" && (index === 0 || value !== item.activity)).map((value) =>
          value.toLowerCase().replace(/(^|[\s&/()-])\p{L}/gu, (c) => c.toUpperCase())).join(" · ");
      catalog.set(simpleActivities[key] || title, item);
    }
    return catalog;
  }

  function locationSuggestions(u, plan) {
    const where = u.where;
    const suggestions = new Map();
    if (!where) return suggestions;
    for (const resource of where.resources) {
      const good = resource.toUpperCase() === "DIAMONDS" ? "DIAMOND" : resource.toUpperCase();
      const mining = [...activityCatalog(plan)].find(([, item]) => item.activity === "MINING" && item.item === good);
      if (mining) suggestions.set(mining[0], `${resource} deposit at the start hex`);
    }
    if (forest.has(where.terrain)) {
      suggestions.set("Forestry", "Cut logs in this wooded hex");
      suggestions.set("Woodwork · Clubs", "Make clubs from standing timber");
    }
    if (where.river || where.water.length || Object.values(where.hexsides).flat().some((edge) => waterResources.test(edge))) {
      suggestions.set("Fishing", "Water borders the start hex");
    }
    if (u.herders.total) suggestions.set("Herding", `${fmt(u.herders.total)} herders needed for this unit's animals`);
    return suggestions;
  }

  const fmt = (value) => value == null ? "Unknown" : num(value);
  const pounds = (value) => value == null ? "Unknown" : `${fmt(value)} lb`;
  const sum = (values) => values.reduce((total, value) => total + value, 0);
  const parent = (u) => u.kind === "Element" ? (u.parent || u.unit.split("e")[0]) : u.unit;

  function skillWorkerLimits(u, plan, orders) {
    const tribe = parent(u);
    const owner = plan.units.find((unit) => unit.unit === tribe) || u;
    const limited = new Map(Object.entries(plan.skill_info).filter(([code, skill]) =>
      skill.limited && (owner.skills[code] || 0) < 10).map(([code, skill]) =>
      [skill.skill.toUpperCase(), { name: skill.skill, level: owner.skills[code] || 0, assigned: 0 }]));
    const catalog = activityCatalog(plan);
    const limitFor = ([name, , , fields]) =>
      limited.get((fields?.activity || catalog.get(name)?.activity || name).trim().toUpperCase());
    for (const unit of plan.units.filter((unit) => parent(unit) === tribe)) {
      for (const row of (unit === u ? orders : draft(unit, plan)).rows) {
        const skill = limitFor(row);
        if (skill) skill.assigned += row[1];
      }
    }
    return { byRow: orders.rows.map(limitFor), bySkill: limited };
  }

  function workerTargets(current, free, skill) {
    const skillRoom = skill ? skill.level * 10 - (skill.assigned - current) : Infinity;
    const available = Math.min(current + free, 999999999999999);
    const max = Math.max(0, Math.min(available, skillRoom));
    const room = Math.max(0, max - current);
    return { minus: Math.max(0, current - 1), plus: current + Number(available > current),
      half: current + Math.floor(room / 2), max };
  }

  const workerLimitText = (skill) => skill
    ? `${skill.name} ${skill.level}: ${fmt(skill.assigned)} / ${fmt(skill.level * 10)} workers across the tribe` : "";

  const overSkillCap = (skill) => Boolean(skill && skill.assigned > skill.level * 10);

  function skillWorkerChecks(u, plan, orders) {
    const limits = skillWorkerLimits(u, plan, orders);
    const skills = u.kind === "Tribe" ? [...limits.bySkill.values()] : [...new Set(limits.byRow)];
    return skills.filter(overSkillCap).map((skill) => ({
      level: "warn",
      text: `${skill.name} ${skill.level} allows ${fmt(skill.level * 10)} workers across this tribe. Assigned ${fmt(skill.assigned)}.`,
      source: "Planner draft",
    }));
  }

  function reportChecks(u, plan) {
    return checkList([...skillWorkerChecks(u, plan, draft(u, plan)), ...u.checks]);
  }

  function movementCapacity(u, weight) {
    const { mounted, walking } = u.carry;
    const fallback = u.mover === "mounted" && mounted != null && walking != null &&
      (mounted === 0 || (weight != null && weight > mounted));
    const mode = u.mover === "mounted" && !fallback ? "mounted" : "walking";
    return { capacity: u.carry[mode], mode, fallback };
  }

  function totals(u, plan, orders = draft(u, plan)) {
    const start = u.inventory["Finished Goods"]?.Provs || 0;
    const scouts = sum(u.plan.scouts.map((party) => party.scouts || 0));
    const scoutMounts = sum(u.plan.scouts.map((party) => party.horses ?? 2));
    const ordinary = sum(orders.rows.filter(([name]) => activityCatalog(plan).get(name)?.activity !== "KILLING")
      .map(([, workers]) => workers));
    const logistics = transferAnalysis(plan).get(u.unit);
    const warriors = Math.max(0, (u.people.Warriors || 0) - logistics.reservedWarriors);
    const actives = Math.max(0, (u.people.Actives || 0) - logistics.reservedActives);
    const assigned = scouts + ordinary;
    const workers = warriors + actives;
    const parties = sum(plan.units.filter((other) => parent(other) === parent(u)).map((other) => other.plan.scouts.length));
    const herders = sum(orders.rows.filter(([activity]) => activity === "Herding").map(([, quantity]) => quantity));
    const load = u.carry.weight == null ? null : Math.round(u.carry.weight + logistics.weightDelta);
    const { capacity, mode, fallback } = movementCapacity(u, load);
    return { scouts, parties, assigned, workers, free: workers - assigned, herders, start, afterActivities: logistics.before,
      freeActives: Math.max(0, actives - ordinary),
      freeWarriors: Math.max(0, warriors - scouts - Math.max(0, ordinary - actives)),
      shortScouts: Math.max(0, scouts - logistics.movingWarriors), scoutMounts, availableMounts: logistics.scoutHorses,
      carried: logistics.carried, load, capacity, mode, fallback,
      margin: load == null || capacity == null ? null : capacity - load,
      food: logistics.food, afterMeal: logistics.food.holder === u.unit ? logistics.food.balance : null };
  }

  function balance(u, plan) {
    return u.new ? "—" : fmt(totals(u, plan).free);
  }

  function budget(u, plan) {
    const t = totals(u, plan);
    const stat = (label, value, flagged = false) =>
      `<div class="pl-stat${flagged ? " pl-flag" : ""}"><span>${label}</span><strong>${value}</strong></div>`;
    return `
      ${stat("Workers assigned", u.new ? fmt(t.assigned) : `${fmt(t.assigned)} / ${fmt(t.workers)}`)}
      ${stat("Workers free", balance(u, plan), !u.new && t.free < 0)}
      ${stat("Unspent warriors", u.new ? "—" : fmt(t.freeWarriors), !u.new && t.shortScouts > 0)}
      ${stat("Unspent actives", u.new ? "—" : fmt(t.freeActives))}
      ${stat("Herders assigned / needed", `${fmt(t.herders)} / ${fmt(u.herders.total)}`, t.herders < u.herders.total)}
      ${stat("Shared scout parties", `${t.parties} / 8`, t.parties > 8)}
      <div class="pl-phase">
        <h4>Before movement</h4>
        ${stat("Provisions at start", fmt(t.start))}
        ${stat("After activities · est.", fmt(t.afterActivities))}
        ${stat('<button class="pl-inline" type="button" data-pl-section="Transfers">After transfers · est.</button>', fmt(t.carried))}
        ${stat("Load after BM transfers · est.", pounds(t.load))}
        ${stat(t.mode === "mounted" ? "Mounted capacity" : "Walking capacity", pounds(t.capacity))}
        ${stat(t.margin < 0 ? "Estimated excess" : "Estimated spare capacity", pounds(t.margin == null ? null : Math.abs(t.margin)), t.margin < 0)}
      </div>
      <div class="pl-phase">${t.food.holder === u.unit ? stat("Provisions after eating · est.", fmt(t.afterMeal), t.afterMeal < 0) :
        `<small class="muted">Food reserve is included under Goods Tribe ${esc(t.food.holder)}.</small>`}</div>
      <small class="muted">Load includes estimated output, materials and transfers with known weights. Capacity stays at its reported level.</small>`;
  }

  const numberInput = (label, attr, value, step = "1") =>
    `<input type="number" min="0" max="999999999999999" step="${step}" aria-label="${esc(label)}" ${attr} value="${value ?? ""}">`;

  function activityOptions(label, extra, index, catalog) {
    const codes = catalog.get(label);
    const fields = ["activity", "item", "distinction"].map((field) => `<label>${field}
      <input data-pl-activity-field="${field}" data-pl-activity-index="${index}"
        value="${esc(extra[field] ?? codes?.[field] ?? (field === "activity" ? label.toUpperCase() : ""))}"></label>`).join("");
    const pairs = Object.entries({ implements: "implement", materials: "material" }).map(([field, name]) =>
      `<div>${(extra[field] || []).map(([good, qty], i) => `<div class="pl-editor-actions">
        <input placeholder="${name}" aria-label="${name} ${i + 1}" data-pl-pair-code="${i}" data-pl-list="${field}"
          data-pl-activity-index="${index}" value="${esc(good)}">
        ${numberInput(`${name} ${i + 1} quantity`, `data-pl-pair-qty="${i}" data-pl-list="${field}" data-pl-activity-index="${index}"`, qty)}
        <button type="button" data-pl-action="pair-remove" data-pl-list="${field}" data-pl-activity-index="${index}" data-pl-pair-index="${i}">Remove</button>
      </div>`).join("")}<button type="button" data-pl-action="pair-add" data-pl-list="${field}" data-pl-activity-index="${index}">Add ${name}</button></div>`).join("");
    return `<details class="pl-activity-options"><summary>Workbook fields${extra.implements?.length ? ` · ${extra.implements.length} implements` : ""}</summary>
      <div class="pl-editor-actions">${fields}</div>${pairs}
      <small class="muted">Added materials reduce estimated stock. Wagon logs are calculated automatically.</small></details>`;
  }

  function outputSummary(row, u, plan) {
    const { outputs } = activityOutputs(row, u, plan);
    const amounts = outputs.map((output) => plannedOutput(output, row[1], plan))
      .filter(([code, qty]) => code && qty).map(([, qty, name]) => `${fmt(qty)} ${name}`);
    return amounts.length ? amounts.join(" · ") : outputs.length ? "Edit estimate" : "Add estimate";
  }

  function activityEstimate(row, index, u, plan) {
    const { outputs, source } = activityOutputs(row, u, plan);
    const fields = outputs.map(([code, qty, basis], i) => `<div class="pl-output-fields">
      <input value="${esc(code)}" list="plOutputGoods" placeholder="Good"
        aria-label="${esc(row[0])} output ${i + 1} good" data-pl-output-field="0" data-pl-output-index="${i}" data-pl-activity-index="${index}">
      ${numberInput(`${row[0]} output ${i + 1} amount`,
        `data-pl-output-field="1" data-pl-output-index="${i}" data-pl-activity-index="${index}"`, Number(qty.toPrecision(10)), "any")}
      <select aria-label="${esc(row[0])} output ${i + 1} basis" data-pl-output-field="2" data-pl-output-index="${i}" data-pl-activity-index="${index}">
        <option${basis === "total" ? " selected" : ""}>total</option><option${basis === "per worker" ? " selected" : ""}>per worker</option>
      </select>
      <button type="button" aria-label="Remove output ${i + 1}" data-pl-action="output-remove" data-pl-output-index="${i}" data-pl-activity-index="${index}">×</button>
      </div>`).join("");
    return `<details class="pl-activity-output" data-pl-output-row="${index}">
      <summary data-pl-output-total="${index}">${esc(outputSummary(row, u, plan))}</summary>
      <small class="muted" data-pl-output-source="${index}">${esc(source)}</small>
      ${fields}
      <button type="button" data-pl-action="output-add" data-pl-activity-index="${index}">Add output</button>
      <button type="button" data-pl-action="output-reset" data-pl-activity-index="${index}"
        ${source === "Manual estimate" && observedOutputs(row, u, plan) ? "" : "hidden"}>Use observed rates</button>
    </details>`;
  }

  function activityRows(u, plan, orders) {
    const t = totals(u, plan, orders);
    const options = activityCatalog(plan);
    const suggestions = [...locationSuggestions(u, plan)];
    const optionNames = [...new Set([...suggestions.map(([name]) => name), ...options.keys()])];
    const { byRow: limits } = skillWorkerLimits(u, plan, orders);
    const rows = orders.rows.map((row, i) => {
      const [activity, workers, , extra = {}] = row;
      const isQuantity = (extra.activity || options.get(activity)?.activity || "").toUpperCase() === "KILLING";
      const targets = workerTargets(workers, t.free, limits[i]);
      const workerAction = (action, label, description) => `<button type="button"
        data-pl-action="worker-${action}" data-pl-worker-row="${i}"
        aria-label="${esc(`${activity}: ${description}`)}" title="${esc(description)}"${targets[action] === workers ? " disabled" : ""}>${label}</button>`;
      const input = numberInput(`${activity} ${isQuantity ? "quantity" : "workers"}`, `data-pl-workers="${i}"`, workers);
      return `<tr>
      <td><strong>${esc(activity)}</strong><small>${esc(outcomes[activity] || options.get(activity)?.outcome || (options.has(activity) ? "" : "Custom activity"))}</small>
      ${activityOptions(activity, extra, i, options)}</td>
      <td class="num">${isQuantity ? input : `<div class="pl-worker-stepper">
        ${workerAction("minus", "−", "Remove one worker")}${input}${workerAction("plus", "+", "Add one worker")}</div>
        <div class="pl-worker-bulk">${workerAction("half", "½", "Add half the remaining workers")}
          ${workerAction("max", "Max", "Fill up to the worker and skill limits")}</div>
        <small class="${overSkillCap(limits[i]) ? "pl-flag" : "muted"}" data-pl-worker-limit="${i}">${esc(workerLimitText(limits[i]))}</small>`}</td>
      <td>${activityEstimate(row, i, u, plan)}</td>
      <td><button type="button" data-pl-remove="${i}" aria-label="Remove ${esc(activity)}">×</button></td>
    </tr>`;
    }).join("");
    return `<div class="pl-order-table"><table>
      <thead><tr><th>Activity</th><th class="num">Workers / qty</th><th>Estimated output</th><th></th></tr></thead>
      <tbody>${rows}<tr><td><strong>Scouting</strong><small>From ${u.plan.scouts.length} map routes</small></td>
        <td class="num">${fmt(t.scouts)}</td><td></td><td></td></tr></tbody>
      </table></div>
      <datalist id="plOutputGoods">${Object.keys(plan.goods_catalog || {}).sort().map((good) => `<option value="${esc(good)}"></option>`).join("")}</datalist>
      <div id="plWorkRemaining" class="pl-worker-remainder" aria-live="polite">${workerRemainder(u, t)}</div>
      <div class="pl-editor-actions">
        <form id="plActivityForm"><input id="plAddActivity" list="plActivities" aria-label="Find or type an activity" placeholder="Find or type an activity" required>
        <datalist id="plActivities">${optionNames.map((name) => `<option value="${esc(name)}"></option>`).join("")}</datalist>
        <button type="submit">Add activity</button></form>
        ${orders.rows.some(([name]) => name === "Hunting") ? '<button type="button" data-pl-action="hunt">Balance with Hunting</button>' : ""}
      </div>
      ${suggestions.length ? `<div class="pl-suggestions"><h4>Notable at ${esc(u.where.hex)}</h4>
        ${suggestions.map(([name, why]) => {
          const included = orders.rows.some(([existing]) => name === existing);
          return `<div>${included ? `<strong>${esc(name)}</strong>` : `<button type="button" data-pl-suggest="${esc(name)}">+ ${esc(name)}</button>`}
            <small class="muted">${esc(why)}${included ? " · planned" : ""}</small></div>`;
        }).join("")}</div>` : ""}`;
  }

  function workerRemainder(u, t) {
    if (u.new) return '<small class="muted">Worker balance needs a report for this unit.</small>';
    return `<strong class="${t.free < 0 ? "pl-flag" : ""}">${fmt(t.freeWarriors)} warriors and ${fmt(t.freeActives)} actives unspent</strong>
      <small class="muted">Scouting reserves warriors. Other activities use actives first in this estimate.</small>`;
  }

  function skillDetails(u, plan, orders) {
    const entries = Object.entries(plan.skill_info);
    const selected = orders.skills.map((name) => entries.find(([code, s]) => code === name || s.skill === name));
    const silver = Object.values(u.inventory).find((section) => "Silver" in section)?.Silver;
    return selected.map((entry, i) => {
      if (!entry || !orders.skills[i]) return null;
      const [code, skill] = entry;
      const level = (u.skills[code] || 0) + 1;
      const teacher = i === 2;
      const sameGroup = i === 1 && selected[0]?.[1].group === skill.group;
      const multiplier = i === 0 ? 1 : sameGroup ? .25 : .5;
      const cost = teacher ? 300 * level : 0;
      const problems = [];
      if (selected.slice(0, i).some((earlier) => earlier?.[0] === code)) problems.push("This skill is already attempted earlier in the turn.");
      if (level > 10) problems.push("This skill is already at level 10.");
      if (i && !selected.slice(0, i).every(Boolean)) problems.push("Fill the earlier attempts first.");
      if (teacher && (skill.group !== "A" || selected.slice(0, 2).some((earlier) => earlier && !["B", "C"].includes(earlier[1].group)))) {
        problems.push("A teacher needs a Group A skill after two Group B or C attempts.");
      }
      if (teacher && level > 7) problems.push("A teacher can only take a skill up to level 7.");
      if (teacher && silver != null && silver < cost) {
        problems.push(`Costs ${fmt(cost)} silver. This unit starts with ${fmt(silver)}; check its silver at skill time.`);
      }
      return { group: skill.group, level, chance: Math.max(0, (11 - level) * 10 * multiplier), cost, sameGroup, problems };
    });
  }

  function skillRows(u, plan, orders) {
    if (!orders.skills.length) return '<p class="muted">Enter skill attempts on the tribe.</p>';
    const entries = Object.entries(plan.skill_info).sort((a, b) => a[1].skill.localeCompare(b[1].skill));
    const details = skillDetails(u, plan, orders);
    return orders.skills.map((name, i) => {
      const detail = details[i];
      const label = `Attempt ${i + 1}${i === 2 ? " (teacher)" : ""}`;
      return `<label class="pl-field" for="plSkill${i}">${label}
        <select id="plSkill${i}" data-pl-skill="${i}"><option value="">None</option>
        ${entries.map(([code, s]) => {
          const selected = name === s.skill || name === code;
          return `<option value="${esc(s.skill)}"${selected ? " selected" : ""}>${esc(s.skill)} · Group ${esc(s.group)}</option>`;
        }).join("")}</select></label>
        ${detail ? `<div class="pl-skill-details"><strong>Group ${esc(detail.group)} · Level ${detail.level} · ${fmt(detail.chance)}% chance</strong>
          ${detail.cost ? `<small>Teacher costs ${fmt(detail.cost)} silver · half base chance</small>` : ""}
          ${i === 1 ? `<small>${detail.sameGroup ? "Quarter base chance · same group as attempt 1" : "Half base chance"}</small>` : ""}
          ${detail.problems.map((problem) => `<small class="pl-flag">${esc(problem)}</small>`).join("")}</div>` : ""}`;
    }).join("");
  }

  function gmActionCount(lines) {
    const actions = typeof lines === "string" ? [lines] : (lines || []);
    return actions.filter((text) => text.trim()).length;
  }

  const generatedGmActions = (plan, unit) => plan.units
    .filter((candidate) => candidate.creation?.from === unit && candidate.creation.gm_action)
    .map((candidate) => candidate.creation.gm_action);

  function gmSummary(u, plan, orders) {
    const units = new Map(plan.units.map((unit) => [unit.unit, unit]));
    const ids = new Set([...units.keys(), ...Object.keys(plan.worksheet || {})]);
    ids.delete(u.unit);
    const links = [];
    for (const id of ids) {
      const owner = units.get(id);
      const count = gmActionCount(owner ? draft(owner, plan).gm : plan.worksheet[id].orders.gm)
        + generatedGmActions(plan, id).length;
      if (!count) continue;
      const target = owner
        ? `data-pl-section="GM Actions" data-pl-fix-unit="${esc(id)}"`
        : 'data-pl-section="Review" data-pl-open-sheet="GM Actions"';
      links.push(`<li><button type="button" class="pl-inline" ${target}>${esc(id)} · ${fmt(count)} GM ${count === 1 ? "action" : "actions"}</button></li>`);
    }
    const empty = gmActionCount(orders.gm) || generatedGmActions(plan, u.unit).length ? "" : `<p class="muted">${links.length
      ? "No GM actions entered for this unit." : "No GM actions entered in this plan."}</p>`;
    return empty + (links.length ? `<p>GM actions on other units</p><ul>${links.join("")}</ul>` : "");
  }

  function gmRows(u, plan, orders) {
    const summary = `<div id="plGmSummary" aria-live="polite">${gmSummary(u, plan, orders)}</div>`;
    const generated = generatedGmActions(plan, u.unit).map((line) => `<li>${esc(line)}</li>`).join("");
    const creations = generated ? `<div class="pl-phase"><h4>Planned tribe creation</h4><ul>${generated}</ul></div>` : "";
    return summary + creations + Object.entries({ gm: "GM action", comments: "Comment", research: "Research attempt" }).map(([field, label]) =>
      `<div class="pl-phase">${orders[field].map((text, i) => `<div class="pl-gm-row">
        <label class="pl-field">${label} ${i + 1}<textarea data-pl-text="${field}" data-pl-line="${i}" rows="3">${esc(text)}</textarea></label>
        <button type="button" data-pl-gm-remove="${i}" data-pl-text="${field}" aria-label="Remove ${label} ${i + 1}">×</button>
        </div>`).join("")}
        <button type="button" data-pl-action="gm-add" data-pl-text="${field}">+ Add ${label}</button></div>`).join("");
  }

  const timing = ["BM", "AM"];
  const autoGmGroups = {
    units: { title: "Unit management", add: "unit order",
      fields: [["action", "Action", ["Create Unit", "Convert Unit", "Absorb Unit"]], ["timing", "Timing", timing],
        ["to", "Target unit ID"], ["direction", "Direction", ["Current", "N", "NE", "SE", "S", "SW", "NW"]]] },
    goods_tribe: { title: "Goods Tribe relationships", add: "relationship",
      fields: [["action", "Action", ["Create GT Relationship", "Dissolve GT Relationship"]], ["timing", "Timing", timing],
        ["to", "Subordinate unit ID"]] },
    diplomacy: { title: "Diplomacy", add: "declaration",
      fields: [["clan", "Other clan ID"], ["action", "Declaration", ["Truce", "No Truce", "WAR"]]] },
    names: { title: "Unit name", add: "rename", single: true, fields: [["name", "New name"]] },
    villages: { title: "Village ownership", add: "village transfer",
      fields: [["hex", "Village hex"], ["to", "New owner ID"]] },
  };

  function autoGmRows(u, plan, orders) {
    const options = `<datalist id="plAutoUnits">${plan.units.map((unit) =>
      `<option value="${esc(unit.unit)}">${esc(unit.name)}</option>`).join("")}</datalist>`;
    const groups = Object.entries(autoGmGroups).filter(([group]) => group !== "names" || !u.new)
      .map(([group, { title, add, fields, single }]) => {
        const rows = orders.auto_gm[group] || [];
        return `<section class="pl-phase">
          <h4>${title}</h4>
          ${group === "units" ? `<p class="muted">Use Plan a new unit to set up a unit in the Planner before movement.
            New tribes go through GM Actions. For an adjacent creation or absorption, check the Meeting House requirement.</p>
            <button type="button" data-pl-action="auto-gm-plan-unit">Plan a new unit</button>` : ""}
          ${group === "villages" ? '<p class="muted">The new owner must reach the village after movement, before other Auto-GM orders.</p>' : ""}
          ${rows.map((row, index) => `<div class="pl-auto-row" data-pl-auto-group="${group}" data-pl-auto-index="${index}">
            ${fields.map(([field, label, choices]) => {
              const id = `pl-auto-${group}-${index}-${field}`;
              const attr = `id="${id}" data-pl-auto-field="${field}"`;
              const value = row[field] || "";
              const control = choices
                ? `<select ${attr}><option value="">Choose…</option>${choices.map((choice) =>
                    `<option ${choice === value ? "selected" : ""}>${esc(choice)}</option>`).join("")}</select>`
                : `<input ${attr} value="${esc(value)}" ${field === "to" ? 'list="plAutoUnits"' : ""}>`;
              return `<div class="pl-field"><label for="${id}">${label}</label>${control}</div>`;
            }).join("")}
            <button type="button" data-pl-action="auto-gm-remove" aria-label="Remove ${add} ${index + 1}">×</button>
          </div>`).join("")}
          ${(single && rows.length) || rows.length >= 100 ? "" : `<button type="button" data-pl-action="auto-gm-add"
            data-pl-auto-group="${group}">+ Add ${add}</button>`}</section>`;
      }).join("");
    return `<p class="muted">Auto-GM orders for <strong>${esc(u.unit)} ${esc(u.name)}</strong>. Review shows how to enter them in the official workbook.</p>
      ${options}${groups}
      <section class="pl-phase"><h4>Population growth</h4>
      <label><input type="checkbox" data-pl-auto-growth ${orders.auto_gm.growth?.length ? "checked" : ""}>
        No growth this turn</label></section>`;
  }

  function draftChecks(u, plan, orders = draft(u, plan), t = totals(u, plan, orders)) {
    const checks = [];
    const add = (section, text, link) => checks.push({ section, text, link });
    if (!u.new && t.free < 0) add("Activities", `${fmt(-t.free)} workers over budget.`);
    for (const warning of skillWorkerChecks(u, plan, orders)) add("Activities", warning.text);
    if ((!u.new || u.creation) && t.shortScouts) add("Activities", `Scouting needs ${fmt(t.shortScouts)} more warriors after BM transfers.`);
    if ((!u.new || u.creation) && t.scoutMounts > t.availableMounts) {
      add("Transfers", `Scouting requests ${fmt(t.scoutMounts)} ${t.scoutMounts === 1 ? "horse" : "horses"}. ${fmt(t.availableMounts)} available after transfers.`,
          "Review transfers");
    }
    if (t.parties > 8) add("Activities", `${t.parties} scout parties across the tribe and its elements. The limit is 8.`);
    const herdShortfall = u.herders.total - t.herders;
    if (herdShortfall > 0) add("Activities", `Assign ${fmt(herdShortfall)} more herders to cover the starting herd.`);
    const wagons = wagonCount(orders);
    const logs = u.inventory["Raw Materials"]?.Log || 0;
    if (wagons * 6 > logs) add("Activities", `${fmt(wagons)} wagons need ${fmt(wagons * 6)} logs. Only ${fmt(logs)} are on hand at the start.`);
    if (orders.rows.some(([name]) => name === "Woodwork · Clubs") && u.where?.terrain && !forest.has(u.where.terrain)) {
      add("Activities", "Clubs using standing timber need a wooded start hex.");
    }
    if (u.plan.move && t.margin < 0) {
      add("Transfers", `Estimated movement load is ${pounds(-t.margin)} over reported ${t.mode} capacity.`);
    } else if (u.plan.move && t.fallback && t.margin != null) {
      add("Transfers", "Estimated load fits walking capacity. Set the move to foot to check its walking range.");
    }
    if (t.afterMeal < 0) {
      add("Transfers", `Estimated shortfall of ${fmt(-t.afterMeal)} provisions this turn. Check yields, transfers and the cap.`,
          "Review food transfers");
    } else if (t.afterMeal != null && t.afterMeal < t.food.eaters) {
      add("Transfers", "Estimated reserve covers less than one further turn.", "Review food transfers");
    }
    const held = plan.held_scouts?.filter((route) => route.unit === u.unit).length || 0;
    if (held) add("Review", `${held} scout order(s) held after a movement change.`);
    const logistics = transferAnalysis(plan).get(u.unit);
    for (const issue of Object.values(logistics.issues)) add("Transfers", issue);
    for (const warning of logistics.warnings) add("Transfers", warning);
    for (const [i, detail] of skillDetails(u, plan, orders).entries()) {
      for (const problem of detail?.problems || []) add("Skills", `Attempt ${i + 1}. ${problem}`);
    }
    return checks;
  }

  function checks(u, plan) {
    const entries = draftChecks(u, plan);
    return entries.length ? `<ul class="pl-draft-checks">${entries.map(({ section, text }) =>
      `<li><button type="button" class="pl-inline" data-pl-section="${section}">${section}</button> · ${esc(text)}</li>`).join("")}</ul>`
      : '<p class="muted">No issues found in the current draft checks.</p>';
  }

  function reviewSheet(sheet) {
    const capRows = new Set(sheet.provision_cap_rows || []);
    const rows = sheet.rows.map((row, index) => `<tr>${row.map((cell, column) => {
      const label = column === 2 && capRows.has(index)
        ? `<small>Keep at most ${fmt(row[3])} provisions before movement</small>` : "";
      return `<td>${esc(cell)}${label}</td>`;
    }).join("")}</tr>`).join("");
    const name = sheet.section ? `${sheet.name} · ${sheet.section}` : sheet.name;
    const entry = sheet.paste_at ? `paste at ${esc(sheet.paste_at)}` : "match rows in the official workbook";
    return `<details class="pl-export-sheet" data-pl-review-sheet="${esc(name)}"><summary>${esc(name)} · ${sheet.rows.length} rows · ${entry}</summary>
      ${sheet.instructions ? `<p>${esc(sheet.instructions)}</p>` : ""}
      <div class="pl-order-table"><table><thead><tr>${sheet.headers.map((header) => `<th>${esc(header)}</th>`).join("")}</tr></thead>
        <tbody>${rows}</tbody></table></div></details>`;
  }

  function skillOmission(notice) {
    if (!notice) return "";
    const unit = esc(notice.unit);
    if (notice.confirmed) {
      return `<p class="muted">Skill attempts intentionally omitted.
        <button type="button" class="pl-inline" data-pl-action="restore-skill-reminder" data-pl-unit="${unit}">Restore reminder</button></p>`;
    }
    return `<p class="pl-flag">No skill attempts entered for this tribe.
      <button type="button" class="pl-inline" data-pl-fix-unit="${unit}" data-pl-section="Skills">Open Skills</button>
      <button type="button" class="pl-inline" data-pl-action="confirm-skill-omission" data-pl-unit="${unit}">Omit this turn</button></p>`;
  }

  function validationResults(result) {
    const errors = result.findings.filter((finding) => finding.severity === "error").length;
    const warnings = result.findings.length - errors;
    const source = result.baseline === "export" ? "last export" : "current plan";
    const location = (entry) => entry.sheet + (entry.cell ? "!" + entry.cell : "");
    const labels = { missing: "Missing from workbook", changed: "Changed", extra: "Workbook only" };
    return `<p>${fmt(result.checked_orders)} workbook ${result.checked_orders === 1 ? "order" : "orders"} checked against the ${source}.</p>
      <p>${fmt(errors)} errors · ${fmt(warnings)} warnings · ${fmt(result.differences.length)} differences</p>
      ${result.findings.length ? `<details open><summary>Workbook checks</summary>
        <ul class="checks">${result.findings.map((entry) => `<li class="${entry.severity === "error" ? "warn" : "info"}">
          <strong>${esc(location(entry))}</strong> ${esc(entry.message)}</li>`).join("")}</ul></details>` : ""}
      ${result.differences.length ? `<details open><summary>Plan comparison</summary>
        <div class="pl-order-table"><table><thead><tr><th>Location</th><th>Order</th><th>Planned</th><th>Workbook</th></tr></thead>
          <tbody>${result.differences.map((entry) => `<tr><td>${esc(location(entry))}</td><td>${labels[entry.kind]}
            ${esc([entry.section, entry.unit, entry.field].filter(Boolean).join(" · "))}</td>
            <td>${esc(entry.planned ?? "")}</td><td>${esc(entry.workbook ?? "")}</td></tr>`).join("")}</tbody>
        </table></div></details>` : ""}`;
  }

  function validator(plan) {
    const review = reviews.get(plan);
    const job = validations.get(plan);
    const baseline = job?.baseline || "plan";
    const disabled = job?.running ? " disabled" : "";
    return `<div class="pl-phase">
      <label>Compare with <select id="plValidationBaseline"${disabled}>
        <option value="plan">Current plan</option>
        ${review?.exported_at ? `<option value="export"${baseline === "export" ? " selected" : ""}>Last export</option>` : ""}
      </select></label>
      <button type="button" data-pl-action="validate-orders"${disabled}>Choose workbook</button>
      <div role="status">${job?.running ? "Checking " + esc(job.file.name) + "…" :
        job?.error ? `<span class="pl-flag">${esc(job.error)}</span>` : job?.result ? esc(job.file.name) : ""}</div>
      ${job?.result ? validationResults(job.result) : ""}
    </div>`;
  }

  async function validateWorkbook(file, plan, baseline) {
    if (!file || !plan) return;
    const job = { file, baseline, running: true };
    validations.set(plan, job);
    const refresh = () => {
      if (state.planner === plan && view === "Review" && validations.get(plan) === job) {
        const panel = document.getElementById("plOrderValidation");
        if (panel) panel.innerHTML = validator(plan);
      }
    };
    refresh();
    try {
      if (!/\.xlsx$/i.test(file.name) || file.size > 20 * 1024 * 1024) {
        throw new Error("Choose an orders .xlsx workbook under 20 MB.");
      }
      await flush(plan);
      job.result = await api(endpoint(plan, "validate-orders"), { json: { baseline, data: await readBase64(file) } });
    } catch (err) {
      job.error = err.message;
    } finally {
      job.running = false;
      refresh();
    }
  }

  async function openValidation(file, plan) {
    const baseline = document.getElementById("plValidationBaseline")?.value || "plan";
    if (view !== "Review" || !reviews.has(plan)) {
      view = "Review";
      renderPlanner();
      await loadReview(plan);
    }
    if (state.planner !== plan || view !== "Review" || !reviews.has(plan)) return;
    const panel = document.getElementById("plOrderValidation");
    if (!panel) return;
    panel.scrollIntoView({ block: "start" });
    panel.focus({ preventScroll: true });
    await validateWorkbook(file, plan, baseline);
  }

  function validationInput(event, plan) {
    if (event.target.id !== "plValidationBaseline") return;
    const job = validations.get(plan);
    if (job) validateWorkbook(job.file, plan, event.target.value);
  }

  function foodSummary(u, { holder, units, balance, eaters, estimated }) {
    if (holder !== u.unit) return `<p class="muted">Food reserve is included under Goods Tribe ${esc(holder)}.</p>`;
    if (balance == null) return '<p class="muted">Food forecast needs a known population.</p>';
    const remaining = Math.max(0, balance);
    const turns = eaters ? remaining / eaters : null;
    const runway = turns == null ? "" : ` · ${turns > 0 && turns < 0.01 ? "&lt;0.01" : fmt(Math.floor(turns * 100) / 100)}
      further ${turns === 1 ? "turn" : "turns"}`;
    return `<p class="pl-food-forecast"><strong>${units.length > 1 ? "Goods Tribe food forecast" : "Food forecast"}</strong>
      · ${fmt(remaining)} provisions after eating · ${fmt(eaters)} eaters${runway}
      ${estimated ? `<small>Includes ${fmt(estimated)} provisions from estimated activity yields.</small>` : ""}
      ${units.length > 1 ? `<small>Reported pool includes ${esc(units.join(", "))}.</small>` : ""}</p>`;
  }

  function review(plan) {
    const data = reviews.get(plan);
    const skillOmissions = new Map((data?.skill_omissions || []).map((notice) => [notice.unit, notice]));
    const newUnits = data?.new_valid_units || [];
    const exportPanel = data ? `
      <div class="pl-export">
        <button type="button" data-pl-action="export" ${data.issues.length || !data.sheets.length ? "disabled" : ""}>Download paste-in workbook</button>
        <button type="button" data-pl-action="review-refresh">Refresh export preview</button>
        <p id="plExportStatus" role="status" hidden></p>
        <div id="plOrderValidation" tabindex="-1">${validator(plan)}</div>
        <p class="muted">${data.exported_at ? (data.changed ? "Draft differs from last export." : "Draft matches last export.") : "Paste the listed ranges into the official orders workbook."}</p>
        ${newUnits.length ? `<p class="muted">Optional for dropdowns and TNValidator.
          If these IDs are missing, add them as text at the bottom of column A on the official workbook's
          <strong>Valid Units</strong> sheet. <strong>${esc(newUnits.join(", "))}</strong></p>` : ""}
        ${data.issues.map((issue) => `<p class="pl-flag"><button type="button" class="pl-inline" data-pl-fix-unit="${esc(issue.unit)}"
          data-pl-section="${esc(issue.section)}" data-pl-fix-row="${esc(issue.row)}" data-pl-fix-group="${esc(issue.group)}">${esc(issue.unit)} · ${esc(issue.section)}${issue.row ? ` · row ${issue.row}` : ""}</button> ${esc(issue.message)}</p>`).join("")}
        ${data.sheets.map(reviewSheet).join("")}
      </div>` : '<p class="muted" id="plReviewMessage">Loading export rows…</p>';
    return exportPanel + heldScouts(plan) + `<p class="muted">Food forecasts use planned transfers, provision caps and reported Goods Tribe storage.
      Reserves use one provision per eater, before population growth or automatic slaughter.</p>` + plan.units.map((u) => {
      const orders = draft(u, plan);
      const t = totals(u, plan, orders);
      return `<section class="pl-review-unit">
        <h4>${esc(u.unit)} ${esc(u.name)}</h4>
        <p>${fmt(t.assigned)} workers assigned · ${u.plan.scouts.length} scout parties
          ${u.plan.move ? ` · ${esc(u.plan.move.orders)} → ${esc(u.plan.move.end || "?")}` : ""}</p>
        ${foodSummary(u, t.food)}
        ${skillOmission(skillOmissions.get(u.unit))}
        ${draftChecks(u, plan, orders, t).map(({ section, text, link }) => `<p class="pl-flag">${esc(text)}
          ${link ? `<button type="button" class="pl-inline" data-pl-fix-unit="${esc(u.unit)}"
            data-pl-section="${esc(section)}">${esc(link)}</button>` : ""}</p>`).join("")}
        <details><summary>Order details</summary><ul>
          ${orders.rows.map(([activity, workers]) => `<li>${esc(activity)} · ${fmt(workers)} workers</li>`).join("")}
          ${orders.cap != null ? `<li>Keep up to ${fmt(orders.cap)} provisions before movement</li>` : ""}
          ${orders.transfers.map((order) => `<li>${PlannerTransfers.phases[order.phase]} · ${order.external === "receive" ? "Receive" : "Send"} ${fmt(order.qty)} ${esc(order.good)} ${order.external === "receive" ? "from" : "to"} ${esc(order.to || "unselected unit")}</li>`).join("")}
          ${orders.skills.map((name, i) => name ? `<li>Skill attempt ${i + 1} · ${esc(name)}</li>` : "").join("")}
          ${orders.gm.filter((text) => text.trim()).map((text) => `<li>GM Action · ${esc(text)}</li>`).join("")}
        </ul></details>
      </section>`;
    }).join("");
  }

  function heldScouts(plan) {
    if (!plan.held_scouts?.length) return "";
    return `<div class="pl-phase" id="plHeldScouts"><h4>Scouts held after movement changes</h4>
      ${plan.held_scouts.map((r) => `<p>${esc(r.unit)} · Scout ${r.party} · ${esc(r.orders)}
        <button type="button" data-pl-action="scout-restore" data-pl-unit="${esc(r.unit)}" data-pl-party="${r.party}">Use from new launch hex</button>
        <button type="button" data-pl-action="scout-discard" data-pl-unit="${esc(r.unit)}" data-pl-party="${r.party}">Omit order</button></p>`).join("")}</div>`;
  }

  function carryForward(u, plan, orders) {
    const prior = plan.previous_export;
    const from = prior?.worksheet[u.unit];
    if (!from) return "";
    const labels = { rows: "Activities", transfers: "Transfers", skills: "Skills", gm: "GM Actions",
      comments: "Comments", research: "Research" };
    const options = Object.entries(labels).filter(([field]) => from[field]?.some(Boolean) && !orders[field].some(Boolean));
    if (!options.length) return "";
    return `<details class="pl-phase pl-carry"><summary>Bring forward from ${esc(prior.turn)} · ${esc(prior.variant)}</summary>
      <form id="plCarryForward" class="pl-editor-actions">${options.map(([field, label]) =>
        `<label><input type="checkbox" name="section" value="${field}"> ${label}</label>`).join("")}
      <button type="submit">Copy selected orders</button></form></details>`;
  }

  async function resolveScout(button, plan, restore) {
    button.disabled = true;
    try {
      await api(endpoint(plan, "scout-review"), {
        json: { unit: button.dataset.plUnit, party: Number(button.dataset.plParty), restore },
      });
      await loadAll(true);
    } catch (err) {
      const message = document.createElement("span");
      message.className = "pl-flag";
      message.textContent = err.message;
      button.after(message);
    } finally {
      button.disabled = false;
    }
  }

  async function refreshCreationRoster(plan) {
    if (!changedGmActions.has(plan)) return;
    const fresh = await api(`/api/planner/${plan.turn}?variant=${encodeURIComponent(plan.variant)}`);
    if (state.planner !== plan) return;
    Object.assign(plan, fresh);
    changedGmActions.delete(plan);
    transferAnalyses.delete(plan);
  }

  async function loadReview(plan, openSheet) {
    try {
      await flush(plan);
      await refreshCreationRoster(plan);
      const result = await api(endpoint(plan, "review"));
      reviews.set(plan, result);
      if (state.planner === plan && view === "Review") {
        renderPlanner();
        if (openSheet) {
          const sheet = document.querySelector(`[data-pl-review-sheet="${CSS.escape(openSheet)}"]`);
          if (sheet) {
            sheet.open = true;
            sheet.querySelector("summary")?.focus();
          }
        }
      }
    } catch (err) {
      const message = document.getElementById("plReviewMessage");
      if (state.planner === plan && message) message.textContent = err.message;
    }
  }

  async function exportDraft(button, plan, message, fresh = false) {
    button.disabled = true;
    message.hidden = true;
    message.classList.remove("pl-flag");
    try {
      await flush(plan);
      await refreshCreationRoster(plan);
      const review = fresh ? await api(endpoint(plan, "review")) : reviews.get(plan);
      if (!review) throw new Error("Refresh Review to load the export rows.");
      if (review.issues.length || !review.sheets.length) {
        if (!review.sheets.length && !review.issues.length) throw new Error("This plan has no orders to export.");
        if (state.tab === "planner" && state.planner === plan) {
          reviews.set(plan, review);
          view = "Review";
          renderPlanner();
        }
        throw new Error("Resolve the incomplete orders in Review before exporting.");
      }
      const response = await fetch(endpoint(plan, "export"), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ digest: review.digest, estimates: Object.fromEntries(plan.units.map((unit) => {
          const result = transferAnalysis(plan).get(unit.unit);
          const stock = result.finalStock;
          const provisions = totals(unit, plan).afterMeal;
          return [unit.unit, { ...(provisions == null ? {} : { Provs: Math.max(0, provisions) }),
            ...(stock.has("HORSE") ? { Horse: stock.get("HORSE").qty } : {}),
            ...(stock.has("LOG") ? { Log: stock.get("LOG").qty } : {}) }];
        })) }),
      });
      const filename = await download(response, "PlanPaste.xlsx");
      message.textContent = `Downloaded ${filename}`;
      message.hidden = false;
      await loadReview(plan);
    } catch (err) {
      message.classList.add("pl-flag");
      message.textContent = err.message;
      message.hidden = false;
    } finally {
      button.disabled = false;
    }
  }

  function loaded(plan) {
    status();
    if (view === "Review") loadReview(plan);
  }

  function editor(u, plan) {
    const orders = draft(u, plan);
    const bodies = {
      Activities: () => activityRows(u, plan, orders),
      Transfers: () => PlannerTransfers.editor(u, plan, orders, transferAnalysis(plan).get(u.unit)),
      Skills: () => skillRows(u, plan, orders),
      "GM Actions": () => gmRows(u, plan, orders),
      "Auto-GM": () => autoGmRows(u, plan, orders),
      Review: () => review(plan),
    };
    return `<div class="pl-order-heading"><h3>Draft orders</h3><small class="muted" id="plSaveStatus" role="status">Draft saved with plan</small></div>
      <nav class="pl-order-nav" aria-label="Draft order sections">${sections.map((section) =>
        `<button type="button" data-pl-section="${section}" aria-current="${view === section}">${section}</button>`).join("")}</nav>
      <div class="pl-order-body">${bodies[view]()}${view === "Review" ? "" : carryForward(u, plan, orders)}</div>`;
  }

  function refreshBudget(u, plan) {
    document.getElementById("plBudget").innerHTML = budget(u, plan);
    document.getElementById("plDraftChecks").innerHTML = checks(u, plan);
    document.getElementById("plReportChecks").innerHTML = reportChecks(u, plan);
    const cell = document.querySelector(`[data-pl-worker-balance="${CSS.escape(u.unit)}"]`);
    cell.textContent = balance(u, plan);
    for (const unit of plan.units) {
      document.querySelector(`[data-pl-draft-count="${CSS.escape(unit.unit)}"]`).innerHTML = checkCount(unit, plan);
    }
    applyPlannerFilter();
    const orders = draft(u, plan);
    const remainder = document.getElementById("plWorkRemaining");
    if (remainder) {
      const total = totals(u, plan, orders);
      remainder.innerHTML = workerRemainder(u, total);
      const { byRow: limits } = skillWorkerLimits(u, plan, orders);
      const targets = orders.rows.map((row, i) => workerTargets(row[1], total.free, limits[i]));
      for (const button of document.querySelectorAll("[data-pl-worker-row]")) {
        const index = button.dataset.plWorkerRow;
        const action = button.dataset.plAction.slice("worker-".length);
        button.disabled = targets[index][action] === orders.rows[index][1];
      }
      for (const note of document.querySelectorAll("[data-pl-worker-limit]")) {
        const skill = limits[note.dataset.plWorkerLimit];
        note.textContent = workerLimitText(skill);
        note.classList.toggle("pl-flag", overSkillCap(skill));
        note.classList.toggle("muted", !overSkillCap(skill));
      }
    }
    for (const detail of document.querySelectorAll("[data-pl-output-row]")) {
      const index = detail.dataset.plOutputRow;
      const row = orders.rows[index];
      const { source } = activityOutputs(row, u, plan);
      detail.querySelector("[data-pl-output-total]").textContent = outputSummary(row, u, plan);
      detail.querySelector("[data-pl-output-source]").textContent = source;
      detail.querySelector('[data-pl-action="output-reset"]').hidden = source !== "Manual estimate" || !observedOutputs(row, u, plan);
    }
    PlannerTransfers.refreshRows(plan, orders, transferAnalysis(plan).get(u.unit));
  }

  function checkCount(u, plan) {
    const count = draftChecks(u, plan).length;
    return `<span class="count${count ? " warn" : ""}">${count}</span>`;
  }

  function refreshEditor(u, plan) {
    const card = document.querySelector(".pl-editor");
    card.innerHTML = editor(u, plan);
    refreshBudget(u, plan);
    return card;
  }

  function activityFields(row, plan) {
    row[3] ??= {};
    const fields = row[3];
    const codes = activityCatalog(plan).get(row[0]);
    if (codes) for (const key of ["activity", "item", "distinction"]) fields[key] ??= codes[key];
    fields.implements ??= [];
    fields.materials ??= [];
    return fields;
  }

  function manualOutputs(row, u, plan) {
    const outputs = structuredClone(activityOutputs(row, u, plan).outputs);
    const fields = activityFields(row, plan);
    fields.outputs = outputs;
    row[2] = null;
    return outputs;
  }

  function addActivity(u, plan, name) {
    const orders = draft(u, plan);
    const match = [...activityCatalog(plan).keys()].find((option) => option.toLowerCase() === name.toLowerCase());
    const row = [match || name, 0, null];
    activityFields(row, plan);
    orders.rows.push(row);
    saveDraft(u, plan, orders);
    refreshEditor(u, plan).querySelector(`[data-pl-workers="${orders.rows.length - 1}"]`).focus();
  }

  function click(event, plan, unit) {
    const button = event.target.closest("button");
    if (!button || !plan) return false;
    const { plSection, plAction, plRemove, plSuggest, plGmRemove, plTransferAdd, plTransferRemove, plFixUnit, plFixRow } = button.dataset;
    if (!plSection && !plAction && !plSuggest && !plTransferAdd &&
        plRemove === undefined && plGmRemove === undefined && plTransferRemove === undefined) return false;
    const u = plan.units.find((candidate) => candidate.unit === unit);
    if (!u) return false;
    if (plAction === "validate-orders") { document.getElementById("validateOrdersFile").click(); return true; }
    if (plAction === "export") { exportDraft(button, plan, document.getElementById("plExportStatus")); return true; }
    if (plAction === "auto-gm-plan-unit") {
      const form = document.getElementById("plCreateUnit");
      if (form.hidden) document.getElementById("plShowCreate").click();
      else form.elements.namedItem("unit").focus();
      return true;
    }
    if (plAction === "review-refresh") { loadReview(plan); return true; }
    if (plAction === "confirm-skill-omission" || plAction === "restore-skill-reminder") {
      const tribe = plan.units.find((candidate) => candidate.unit === button.dataset.plUnit);
      if (!tribe) return true;
      const orders = draft(tribe, plan);
      if (plAction === "confirm-skill-omission") orders.skill_omission_confirmed = true;
      else delete orders.skill_omission_confirmed;
      saveDraft(tribe, plan, orders);
      renderPlanner();
      loadReview(plan);
      return true;
    }
    if (plAction === "scout-restore" || plAction === "scout-discard") {
      resolveScout(button, plan, plAction === "scout-restore");
      return true;
    }
    if (plFixUnit) {
      if (plSection === "Scouts") {
        document.getElementById("plHeldScouts")?.scrollIntoView({ block: "center" });
        return true;
      }
      view = plSection;
      state.plUnit = plFixUnit;
      renderPlanner();
      if (plSection === "Activities") {
        const field = document.querySelector(`[data-pl-workers="${Number(plFixRow) - 1}"]`);
        const details = field?.closest("tr")?.querySelector("details");
        if (details) details.open = true;
        field?.focus();
      } else if (plSection === "Skills") {
        document.querySelector("[data-pl-skill]")?.focus();
      } else if (plSection === "GM Actions") {
        [...document.querySelectorAll('textarea[data-pl-text="gm"]')].find((field) => field.value.trim())?.focus();
      } else if (plSection === "Auto-GM") {
        const group = button.dataset.plFixGroup;
        const field = group === "growth" ? document.querySelector("[data-pl-auto-growth]") :
          document.querySelector(`[data-pl-auto-group="${CSS.escape(group)}"][data-pl-auto-index="${Number(plFixRow) - 1}"] [data-pl-auto-field]`);
        (field || document.querySelector('.pl-order-nav [aria-current="true"]'))?.focus();
      } else if (plFixRow) {
        document.querySelector(`[data-transfer-row="${Number(plFixRow) - 1}"] [data-transfer-field="to"]`)?.focus();
      } else {
        document.querySelector('.pl-order-nav [aria-current="true"]')?.focus();
      }
      return true;
    }
    const orders = draft(u, plan);
    if (plAction?.startsWith("worker-")) {
      const index = button.dataset.plWorkerRow;
      const row = orders.rows[index];
      const limit = skillWorkerLimits(u, plan, orders).byRow[index];
      const targets = workerTargets(row[1], totals(u, plan, orders).free, limit);
      row[1] = targets[plAction.slice("worker-".length)];
      document.querySelector(`[data-pl-workers="${index}"]`).value = row[1];
      saveDraft(u, plan, orders);
      refreshBudget(u, plan);
      return true;
    }
    if (plSection) view = plSection;
    if (plSuggest) {
      addActivity(u, plan, plSuggest);
      return true;
    }
    if (plAction === "hunt") {
      const row = orders.rows.find(([name]) => name === "Hunting");
      row[1] = Math.max(0, row[1] + totals(u, plan, orders).free);
    }
    if (plRemove !== undefined) orders.rows.splice(Number(plRemove), 1);
    if (plGmRemove !== undefined) orders[button.dataset.plText].splice(Number(plGmRemove), 1);
    if (plAction === "gm-add") orders[button.dataset.plText].push("");
    const group = button.closest("[data-pl-auto-group]")?.dataset.plAutoGroup;
    if (plAction === "auto-gm-add") (orders.auto_gm[group] ??= []).push({});
    if (plAction === "auto-gm-remove") {
      orders.auto_gm[group].splice(Number(button.closest("[data-pl-auto-index]").dataset.plAutoIndex), 1);
      if (!orders.auto_gm[group].length) delete orders.auto_gm[group];
    }
    const fieldIndex = button.dataset.plActivityIndex;
    if (plAction?.startsWith("output-")) {
      const row = orders.rows[fieldIndex];
      if (plAction === "output-reset") {
        delete activityFields(row, plan).outputs;
        row[2] = null;
      } else {
        const outputs = manualOutputs(row, u, plan);
        if (plAction === "output-add" && outputs.length < 20) {
          const item = (row[3]?.item || activityCatalog(plan).get(row[0])?.item || "").toUpperCase();
          outputs.push([!outputs.length && plan.goods_catalog?.[item] ? item : "", 0, "total"]);
        }
        if (plAction === "output-remove") outputs.splice(Number(button.dataset.plOutputIndex), 1);
      }
    }
    if (plAction === "pair-add" || plAction === "pair-remove") {
      const pairs = activityFields(orders.rows[fieldIndex], plan)[button.dataset.plList];
      if (plAction === "pair-add" && pairs.length < 20) pairs.push(["", 0]);
      if (plAction === "pair-remove") pairs.splice(Number(button.dataset.plPairIndex), 1);
    }
    if (plTransferAdd) {
      const recipients = Object.keys(u.transfer_neighbours?.[plTransferAdd] || {});
      const external = button.dataset.plExternal || null;
      orders.transfers.push({ phase: plTransferAdd, to: !external && recipients.length === 1 ? recipients[0] : "",
        good: "", qty: 0, confirmed: "", external, reserve: !external && recipients.length === 1 &&
          Boolean(plan.units.find((other) => other.unit === recipients[0])?.creation) });
    }
    if (plTransferRemove !== undefined) orders.transfers.splice(Number(plTransferRemove), 1);
    if (!plSection) saveDraft(u, plan, orders);
    const card = refreshEditor(u, plan);
    if (plSection) card.querySelector('[aria-current="true"]').focus({ preventScroll: true });
    if (plAction === "gm-add") card.querySelector(`textarea[data-pl-text="${button.dataset.plText}"][data-pl-line="${orders[button.dataset.plText].length - 1}"]`).focus();
    if (plAction === "auto-gm-add") {
      card.querySelector(`[data-pl-auto-group="${group}"][data-pl-auto-index="${orders.auto_gm[group].length - 1}"] [data-pl-auto-field]`)?.focus();
    }
    if (plAction?.startsWith("output-")) {
      const detail = card.querySelector(`[data-pl-output-row="${fieldIndex}"]`);
      detail.open = true;
      if (plAction === "output-add") [...detail.querySelectorAll('[data-pl-output-field="0"]')].at(-1)?.focus();
    } else if (fieldIndex !== undefined) {
      card.querySelector(`[data-pl-activity-index="${fieldIndex}"]`).closest("details").open = true;
    }
    if (plTransferAdd) {
      const row = card.querySelector(`[data-transfer-row="${orders.transfers.length - 1}"]`);
      const to = row.querySelector('[data-transfer-field="to"]');
      (to.tagName === "SELECT" && to.options.length === 1 ? row.querySelector('[data-transfer-field="good"]') : to).focus();
    }
    if (plSection === "Review") loadReview(plan, button.dataset.plOpenSheet);
    return true;
  }

  function submit(event, plan, unit) {
    if (event.target.id === "plCarryForward") {
      event.preventDefault();
      const u = plan?.units.find((candidate) => candidate.unit === unit);
      if (!u) return;
      const from = plan.previous_export?.worksheet[unit];
      const orders = draft(u, plan);
      for (const field of new FormData(event.target).getAll("section")) {
        if (!from?.[field] || orders[field].some(Boolean)) continue;
        orders[field] = structuredClone(from[field]);
        if (field === "transfers") for (const transfer of orders[field]) transfer.confirmed = "";
      }
      saveDraft(u, plan, orders);
      refreshEditor(u, plan);
      return;
    }
    if (event.target.id !== "plActivityForm") return;
    event.preventDefault();
    const u = plan?.units.find((candidate) => candidate.unit === unit);
    const name = document.getElementById("plAddActivity").value.trim();
    if (u && name) addActivity(u, plan, name);
  }

  function input({ target }, plan, unit) {
    if (!plan || !target.closest(".pl-editor") || !target.validity?.valid) return;
    const u = plan.units.find((candidate) => candidate.unit === unit);
    if (!u) return;
    const orders = draft(u, plan);
    const { plWorkers, plSkill, plText, plLine, plActivityIndex, plActivityField, plPairCode, plPairQty, plList,
      plOutputField, plOutputIndex } = target.dataset;
    if (target.matches("[data-pl-auto-growth], [data-pl-auto-field]")) {
      if (target.matches("[data-pl-auto-growth]")) {
        if (target.checked) orders.auto_gm.growth = [{ action: "No Growth" }];
        else delete orders.auto_gm.growth;
      } else {
        const { plAutoGroup, plAutoIndex } = target.closest("[data-pl-auto-index]").dataset;
        orders.auto_gm[plAutoGroup][plAutoIndex][target.dataset.plAutoField] = target.value;
      }
      saveDraft(u, plan, orders);
      return;
    }
    const transferField = target.dataset.transferField;
    if (transferField) {
      const index = target.closest("[data-transfer-row]").dataset.transferRow;
      const order = orders.transfers[index];
      order[transferField] = transferField === "qty" ? target.valueAsNumber || 0 :
        transferField === "reserve" ? target.checked :
        transferField === "confirmed" ? (target.checked ? PlannerTransfers.confirmationKey(u, order) : "") : target.value;
      if (transferField === "to") {
        order.confirmed = "";
        order.reserve = Boolean(plan.units.find((candidate) => candidate.unit === order.to)?.creation);
      }
      saveDraft(u, plan, orders);
      if (transferField === "qty" || (transferField === "to" && order.external)) refreshBudget(u, plan);
      else if (transferField === "notes") return;
      else refreshEditor(u, plan).querySelector(`[data-transfer-row="${index}"] [data-transfer-field="${transferField}"]`).focus();
      return;
    }
    if (plOutputField !== undefined) {
      const outputs = manualOutputs(orders.rows[plActivityIndex], u, plan);
      outputs[plOutputIndex][plOutputField] = plOutputField === "1" ? target.valueAsNumber || 0 : target.value;
    } else if (plActivityIndex !== undefined) {
      const fields = activityFields(orders.rows[plActivityIndex], plan);
      if (plActivityField) fields[plActivityField] = target.value;
      else if (plPairCode !== undefined) fields[plList][plPairCode][0] = target.value;
      else if (plPairQty !== undefined) fields[plList][plPairQty][1] = target.valueAsNumber || 0;
    } else if (plLine !== undefined) {
      const wasEmpty = plText === "gm" && !gmActionCount(orders.gm);
      orders[plText][Number(plLine)] = target.value;
      if (plText === "gm" && wasEmpty !== !gmActionCount(orders.gm)) {
        document.getElementById("plGmSummary").innerHTML = gmSummary(u, plan, orders);
      }
    } else if (plSkill !== undefined) {
      orders.skills[Number(plSkill)] = target.value;
      if (target.value) delete orders.skill_omission_confirmed;
    } else if (target.id === "plProvisionCap") orders.cap = target.value === "" ? null : target.valueAsNumber;
    else if (plWorkers !== undefined) orders.rows[Number(plWorkers)][1] = target.valueAsNumber || 0;
    else return;
    saveDraft(u, plan, orders);
    if (target.type === "number" || plOutputField !== undefined || plActivityField !== undefined) refreshBudget(u, plan);
    if (plSkill !== undefined) refreshEditor(u, plan).querySelector(`[data-pl-skill="${plSkill}"]`).focus();
  }

  return { balance, budget, checks, reportChecks, checkCount, movementCapacity, editor, click, input, submit, flush, loaded, status, exportDraft, openValidation, validationInput };
})();
