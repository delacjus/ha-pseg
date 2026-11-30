function escapeHtml(str) {
  if (str == null) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

// An optional export reading: a finite, nonnegative number (an observed zero
// included), or null when the field is absent or unusable.
function observedAmount(value) {
  let number = NaN;
  if (typeof value === "number") {
    number = value;
  } else if (typeof value === "string" && value.trim() !== "") {
    number = Number(value);
  }
  return Number.isFinite(number) && number >= 0 ? number : null;
}

const SOLAR_STYLES = `
        .chart-row.solar-chart {
          height: 76px;
        }
        .solar-track {
          align-items: stretch;
        }
        .solar-zero {
          position: absolute;
          left: 0;
          right: 0;
          top: 50%;
          height: 1px;
          background: rgba(255, 255, 255, 0.25);
        }
        .bar-up,
        .bar-down,
        .net-unknown {
          position: absolute;
          left: 50%;
          transform: translateX(-50%);
          width: 100%;
          max-width: 28px;
          box-sizing: border-box;
        }
        .bar-up {
          bottom: 50%;
          border-radius: 4px 4px 0 0;
        }
        .bar-down {
          top: 50%;
          border-radius: 0 0 4px 4px;
          background: linear-gradient(180deg, rgba(6, 182, 212, 0.55) 0%, rgba(6, 182, 212, 0.95) 100%);
        }
        .bar-down.export-zero {
          height: 2px;
          border-radius: 0;
          background: rgba(6, 182, 212, 0.95);
        }
        .bar-down.export-unavailable,
        .net-unknown {
          background: transparent;
          border: 1px dashed rgba(255, 255, 255, 0.30);
        }
        .bar-up.gross-missing {
          background: rgba(255, 255, 255, 0.12);
          border: 1px dashed rgba(255, 255, 255, 0.20);
        }
        .net-unknown {
          top: calc(50% - 5px);
          height: 10px;
          border-radius: 3px;
        }
        .bar-col.is-latest .bar-up,
        .bar-col.is-latest .bar-down {
          outline: 1.5px solid rgba(255, 255, 255, 0.45);
          outline-offset: 1px;
        }
        .solar-val {
          position: absolute;
          left: 0;
          right: 0;
          text-align: center;
          font-size: 7.5px;
          font-weight: 700;
          color: rgba(255, 255, 255, 0.75);
          line-height: 1;
          pointer-events: none;
          white-space: nowrap;
        }
        .solar-val-up {
          top: 0;
        }
        .solar-val-down {
          bottom: 0;
        }
        .solar-legend {
          font-size: 8.5px;
          color: rgba(255, 255, 255, 0.45);
          margin-top: 3px;
          text-align: right;
          white-space: nowrap;
        }`;

/**
 * PSEG Energy Card - Ultra-Minimal Galleria Edition
 *
 * Requirements & Features:
 * - 2 Rows total (tight gap, perfectly aligned header):
 *   - Row 1: Left meta (As of MM/DD, Meter ...XXXX) + Right horizontal mini stat items (Latest with ↑/↓ % pill, Avg, Proj with vs last cycle %, Rate)
 *   - Row 2: Compact bar chart (7d or 14d governed by separator toggle `input_boolean.pseg_chart_14d` or config `days`)
 * - Color-coded bars relative to average:
 *   - Green to Amber scheme (no harsh red):
 *     - Below avg (< -5%): Soft emerald green
 *     - At/near avg (within ±5%): Amber-yellow
 *     - Above avg (> +5%): Warm amber/orange
 * - Continuous daily timeline: detects and fills missing calendar dates (e.g. 10/10) with 0 / N/A dotted slot so all dates are represented.
 * - Bar spacing reduced: bars take wider width (up to 28px max-width) with small 3px gaps.
 * - Values inside (<10: 1 decimal, >=10: rounded); when in dollar mode, bars display numbers without '$' sign.
 * - Projection shows vs last cycle diff badge (e.g. +5% or -5%).
 * - Perfectly aligned mini stat items: fixed height labels, baseline-aligned values.
 * - Tapping anywhere opens detailed popup (`#pseg_energy_popup`).
 */

class PsegEnergyCard extends HTMLElement {
  static getStubConfig() {
    return {
      entity: "sensor.pseg_electricity_consumption",
    };
  }

  constructor() {
    super();
    // Remove the old account-agnostic cache. Readings now come only from the
    // configured HA entity, which already restores its last successful data.
    try {
      localStorage.removeItem("pseg_last_valid_entity");
    } catch (_) {}
  }

  setConfig(config) {
    if (!config || !config.entity) {
      throw new Error("PSEG Energy Card: Please specify an entity");
    }
    this.config = {
      cost_per_kwh: null,
      cycle_days: 30,
      days: 14,
      last_cycle_kwh: null,
      toggle_entity: "input_boolean.pseg_display_dollars",
      range_toggle_entity: "input_boolean.pseg_chart_14d",
      next_update_entity: null,
      connection_status_entity: null,
      show_next_update: false,
      popup_hash: null,
      solar_view: "split",
      ...config
    };
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
    }
    if (this._hass) {
      this.render();
    }
  }

  set hass(hass) {
    const oldHass = this._hass;
    this._hass = hass;
    if (!this.config) return;

    // The entity registry can arrive after the first render; when it changes
    // which status sensors belong to this account, render again even if no
    // state object changed.
    const e4 = this.config.next_update_entity || this._accountEntity("next_update");
    const e5 = this.config.connection_status_entity || this._accountEntity("connection_status");
    const accountIds = `${e4}|${e5}`;
    const sameIds = this._accountIds === accountIds;
    this._accountIds = accountIds;

    if (sameIds && oldHass && oldHass.states && hass.states) {
      const e1 = this.config.entity;
      const e2 = this.config.toggle_entity;
      const e3 = this.config.range_toggle_entity;

      const sameE1 = !e1 || oldHass.states[e1] === hass.states[e1];
      const sameE2 = !e2 || oldHass.states[e2] === hass.states[e2];
      const sameE3 = !e3 || oldHass.states[e3] === hass.states[e3];
      const sameE4 = !e4 || oldHass.states[e4] === hass.states[e4];
      const sameE5 = !e5 || !hass.states[e5] || oldHass.states[e5] === hass.states[e5];

      if (sameE1 && sameE2 && sameE3 && sameE4 && sameE5) {
        return;
      }
    }

    this.render();
  }

  connectedCallback() {
    if (this._hass && this.config) {
      this.render();
    }
  }

  // Find this account's own copy of a PSE&G sensor such as "connection_status".
  // A second account's sensors get a "_2" suffix, so the fixed ID would show
  // the first account's status on the second account's card. Without the
  // entity registry (older HA) the card keeps the fixed ID.
  _accountEntity(key) {
    const fixedId = `sensor.pseg_${key}`;
    const entities = this._hass && this._hass.entities;
    const own = entities && entities[this.config.entity];
    if (!own || !own.device_id) return fixedId;
    // hass.entities is replaced only when the registry changes, so scan it once
    // per registry version instead of on every state push.
    const cache = this._accountCache;
    if (!cache || cache.entities !== entities || cache.entity !== this.config.entity) {
      this._accountCache = { entities, entity: this.config.entity, ids: {} };
    }
    const ids = this._accountCache.ids;
    if (!(key in ids)) {
      const pattern = new RegExp(`^sensor\\.pseg_${key}(_\\d+)?$`);
      const match = Object.values(entities).find(
        (e) => e.device_id === own.device_id && pattern.test(e.entity_id)
      );
      ids[key] = match ? match.entity_id : null;
    }
    return ids[key];
  }

  getCardSize() {
    return 2;
  }

  getGridOptions() {
    return {
      columns: 12,
      min_columns: 6,
      max_columns: 12,
    };
  }

  openPopup() {
    if (this.config.popup_hash) {
      window.location.hash = this.config.popup_hash;
    } else {
      const event = new CustomEvent("hass-more-info", {
        bubbles: true,
        composed: true,
        detail: { entityId: this.config.entity }
      });
      this.dispatchEvent(event);
    }
  }

  // Format value for bar labels (never show $ sign in bars)
  formatBarVal(kwh, isDollars, rate) {
    if (isDollars) {
      const d = kwh * rate;
      return d < 10 ? d.toFixed(1) : `${Math.round(d)}`;
    }
    return kwh < 10 ? kwh.toFixed(1) : `${Math.round(kwh)}`;
  }

  // Format value for header stats (clean numbers only, unit is indicated in the column label)
  formatPrecision(kwh, isDollars, rate) {
    if (isDollars) {
      const d = kwh * rate;
      return d.toFixed(2);
    }
    return kwh.toFixed(2);
  }

  // Green to Amber gradient (smooth transition without aggressive red)
  getBarColor(kwh, avgKwh) {
    if (!avgKwh || avgKwh <= 0) {
      return "linear-gradient(180deg, rgba(16, 185, 129, 0.95) 0%, rgba(16, 185, 129, 0.50) 100%)";
    }
    const ratio = kwh / avgKwh;
    if (ratio < 0.95) {
      // Below avg -> Emerald Green
      return "linear-gradient(180deg, rgba(16, 185, 129, 0.95) 0%, rgba(16, 185, 129, 0.45) 100%)";
    } else if (ratio <= 1.12) {
      // Near avg -> Warm Yellow / Amber
      return "linear-gradient(180deg, rgba(234, 179, 8, 0.95) 0%, rgba(234, 179, 8, 0.50) 100%)";
    } else {
      // Higher than avg -> Warm Amber / Orange (soft amber, not red)
      return "linear-gradient(180deg, rgba(245, 158, 11, 0.95) 0%, rgba(217, 119, 6, 0.55) 100%)";
    }
  }

  // Bars, header stats and legend for a history that observes solar export.
  // Import keeps the gross estimate (kWh x rate, cost_per_kwh honoured). Export
  // dollars come only from the day's estimated return_cost, never kWh x rate, and
  // a missing leg is unknown: never zero, never part of a net value or average.
  renderSolarParts(activeData, ctx) {
    const { isDollars, rate, daysToShow, avgKwh } = ctx;
    const view = this.config.solar_view === "net" ? "net" : "split";
    const days = activeData.map(item => {
      const imp = item.isMissing ? null : (isDollars ? observedAmount(item.kwh * rate) : item.kwh);
      const exp = isDollars ? item.returnCost : item.returnKwh;
      const net = imp === null || exp === null ? null : imp - exp;
      return { ...item, imp, exp, net };
    });

    const floor = isDollars ? 1 : 6;
    const magnitudes = view === "net"
      ? days.map(d => Math.abs(d.net ?? 0))
      : days.flatMap(d => [d.imp ?? 0, d.exp ?? 0]);
    const scale = Math.max(...magnitudes, floor);
    const half = (value) => (value > 0 ? Math.min(Math.max((value / scale) * 50, 3), 50) : 0);
    const short = (value) => {
      const text = Math.abs(value) < 10 ? value.toFixed(1) : `${Math.round(value)}`;
      return text === "-0.0" || text === "-0" ? text.slice(1) : text;
    };
    const amount = (value, missing) => {
      if (value === null) return missing;
      return isDollars ? `$${value.toFixed(2)}` : `${value.toFixed(2)} kWh`;
    };
    const exportMissing = isDollars ? "estimate unavailable" : "unavailable";
    const estimate = isDollars ? " (estimated)" : "";
    const unit = isDollars ? "est $" : "kWh";

    const barsHtml = days.map((d, idx) => {
      const isLatest = idx === days.length - 1 && d.hasRecord;
      const dParts = d.date.split("-");
      const dateText = dParts.length === 3 ? `${parseInt(dParts[1])}/${parseInt(dParts[2])}` : d.date;
      let title;
      let inner;
      if (!d.hasRecord) {
        title = `${d.date}: No Data`;
        inner = `<div class="bar-up gross-missing" style="height: 4%;"></div>`;
      } else if (view === "net") {
        const missingLeg = d.imp === null && d.exp === null
          ? "import and export"
          : d.imp === null ? "import" : "export";
        title = `${d.date}: Net ${amount(d.net, `unknown (${missingLeg} unavailable)`)}${estimate}`;
        if (d.net === null) {
          inner = `<div class="net-unknown"></div><span class="solar-val solar-val-up">?</span>`;
        } else if (d.net >= 0) {
          inner = `${d.net > 0 ? `<div class="bar-up net-pos" style="height: ${half(d.net)}%; background: ${this.getBarColor(d.kwh - (d.returnKwh || 0), avgKwh)};"></div>` : ""}<span class="solar-val solar-val-up">${escapeHtml(short(d.net))}</span>`;
        } else {
          inner = `<div class="bar-down net-neg" style="height: ${half(-d.net)}%;"></div><span class="solar-val solar-val-down">${escapeHtml(short(d.net))}</span>`;
        }
      } else {
        title = `${d.date}: In ${amount(d.imp, "unavailable")} • Out ${amount(d.exp, exportMissing)} • Net ${amount(d.net, "unknown")}${estimate}`;
        let up = "";
        if (d.imp === null) {
          up = `<div class="bar-up gross-missing" style="height: 4%;"></div>`;
        } else if (d.imp > 0) {
          up = `<div class="bar-up" style="height: ${half(d.imp)}%; background: ${this.getBarColor(d.kwh, avgKwh)};"></div>`;
        }
        let down;
        if (d.exp === null) {
          down = `<div class="bar-down export-unavailable" style="height: 8%;"></div><span class="solar-val solar-val-down">-</span>`;
        } else if (d.exp > 0) {
          down = `<div class="bar-down" style="height: ${half(d.exp)}%;"></div><span class="solar-val solar-val-down">${escapeHtml(short(d.exp))}</span>`;
        } else {
          down = `<div class="bar-down export-zero"></div><span class="solar-val solar-val-down">0</span>`;
        }
        inner = `${up}<span class="solar-val solar-val-up">${d.imp === null ? "-" : escapeHtml(short(d.imp))}</span>${down}`;
      }
      return `
        <div class="bar-col solar-col ${isLatest ? 'is-latest' : ''} ${!d.hasRecord ? 'is-missing' : ''}" title="${escapeHtml(title)}">
          <div class="bar-track solar-track">
            <div class="solar-zero"></div>
            ${inner}
          </div>
          <span class="bar-date">${escapeHtml(dateText)}</span>
        </div>
      `;
    }).join("");

    const stat = (label, value, extra = "", title = "") => `
            <div class="stat-item"${title ? ` title="${escapeHtml(title)}"` : ""}>
              <span class="stat-label">${escapeHtml(label)}</span>
              <div class="stat-val-row">
                <span class="stat-val">${escapeHtml(value)}</span>${extra}
              </div>
            </div>`;
    const present = days.filter(d => d.hasRecord);
    const latest = present[present.length - 1];
    const rateStat = stat("Rate", ctx.rateDisplay, "", "Import rate used for import estimates");
    let metricsHtml;
    let legend;
    if (view === "net") {
      const known = days.filter(d => d.net !== null);
      const avgNet = known.length ? known.reduce((acc, d) => acc + d.net, 0) / known.length : null;
      metricsHtml = [
        stat(`Net (${unit})`, latest && latest.net !== null ? latest.net.toFixed(2) : "-", "",
          "Import minus export for the latest day"),
        stat(`Avg net (${daysToShow}d)`, avgNet === null ? "-" : avgNet.toFixed(2), "",
          `Average over ${known.length} day(s) with both legs known`),
        rateStat,
      ].join("") + "\n          ";
      legend = `Net = import - export · ${isDollars ? "estimated $" : "kWh"} · dashed = unavailable`;
    } else {
      const pill = `
                <span class="diff-pill ${ctx.pillClass}">
                  ${ctx.arrowSymbol}${ctx.absDiff}%
                </span>`;
      metricsHtml = [
        stat(`Usage (${ctx.unitLabel})`, latest && latest.imp !== null ? ctx.latestDisplay : "-", latest && latest.imp !== null ? pill : ""),
        stat(`Export (${unit})`, latest && latest.exp !== null ? latest.exp.toFixed(2) : "-", "",
          isDollars ? "Estimated export compensation for the latest day" : "Returned to grid on the latest day"),
        stat(`Avg (${daysToShow}d)`, ctx.avgDisplay),
        stat("Proj (Cycle)", ctx.projDisplay, ctx.projDiffBadge, "Projected import for the cycle"),
        rateStat,
      ].join("") + "\n          ";
      legend = `▲ Import ▼ Export · ${isDollars ? "estimated $" : "kWh"} · dashed = unavailable`;
    }
    const legendHtml = `
        <div class="solar-legend">${escapeHtml(legend)}</div>`;
    return { barsHtml, metricsHtml, legendHtml };
  }

  render() {
    if (!this.shadowRoot || !this._hass || !this.config) return;

    try {
      const entity = this._hass.states[this.config.entity];
      const isUnavailable = !entity || entity.state === "unavailable" || entity.state === "unknown";

      if (!entity || !entity.attributes || !entity.attributes.history_14d || entity.attributes.history_14d.length === 0) {
        this.shadowRoot.innerHTML = `
          <ha-card style="background: rgba(25, 25, 25, 0.45); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); border-radius: 18px; border: 1px solid rgba(255, 255, 255, 0.08); padding: 16px 20px; display: flex; align-items: center; justify-content: space-between; color: rgba(255, 255, 255, 0.7); font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', Roboto, sans-serif; font-size: 13px;">
            <div style="display: flex; align-items: center;">
              <span style="width: 8px; height: 8px; border-radius: 50%; background: #f59e0b; display: inline-block; margin-right: 10px; box-shadow: 0 0 8px #f59e0b;"></span>
              <div>
                <div style="color: #ffffff; font-weight: 600;">PSE&amp;G Energy</div>
                <div style="font-size: 11px; color: rgba(255, 255, 255, 0.45); margin-top: 2px;">Waiting for initial data sync...</div>
              </div>
            </div>
            <span style="font-size: 11px; color: rgba(255,255,255,0.4);">Connecting</span>
          </ha-card>
        `;
        return;
      }

      const connectionStatusEnt = this.config.connection_status_entity || this._accountEntity("connection_status");
      const connectionStatus = connectionStatusEnt ? this._hass.states[connectionStatusEnt]?.state : undefined;
      const isAuthRequired = isUnavailable ||
                            entity.attributes.auth_required === true ||
                            connectionStatus === "auth_required";

    const toggleEnt = this.config.toggle_entity || "input_boolean.pseg_display_dollars";
    const isDollars = this._hass.states[toggleEnt]?.state === "on";

    const rangeToggleEnt = this.config.range_toggle_entity || "input_boolean.pseg_chart_14d";
    let daysToShow = parseInt(this.config.days) || 14;
    if (this._hass.states[rangeToggleEnt]) {
      daysToShow = this._hass.states[rangeToggleEnt].state === "on" ? 14 : 7;
    }

    // Auto-derive effective electric rate from actual entity readings if not explicitly configured
    let autoRate = 0.247;
    const latestKwhVal = parseFloat(entity.attributes.latest_kwh) || parseFloat(entity.state) || 0;
    const latestCostVal = parseFloat(entity.attributes.latest_cost);
    if (latestKwhVal > 0 && Number.isFinite(latestCostVal) && latestCostVal >= 0) {
      autoRate = parseFloat((latestCostVal / latestKwhVal).toFixed(3));
    }
    const rate = (this.config.cost_per_kwh != null && !isNaN(parseFloat(this.config.cost_per_kwh)))
      ? parseFloat(this.config.cost_per_kwh)
      : autoRate;

    const cycleDays = parseInt(this.config.cycle_days) || 30;
    const hasLastCycle = this.config.last_cycle_kwh != null && !isNaN(parseFloat(this.config.last_cycle_kwh));
    const lastCycleKwh = hasLastCycle ? parseFloat(this.config.last_cycle_kwh) : 0;

    const rawHistory = entity.attributes.history_14d || [];
    const latestRawDate = entity.attributes.latest_date || "";
    const meterRaw = entity.attributes.meter || "";

    // Extract Meter last 4 digits
    const meterNumMatch = meterRaw.match(/\d+/);
    const fullMeterNum = meterNumMatch ? meterNumMatch[0] : "";
    const meterLast4 = fullMeterNum.length >= 4 ? fullMeterNum.slice(-4) : fullMeterNum;
    const meterText = meterLast4 ? `Meter ...${meterLast4}` : "Electric";

    // Solar views only when the history observes export at least once (an
    // observed zero counts); anything else keeps the existing card unchanged.
    const solarMode = rawHistory.some(item => item && observedAmount(item.return_kwh) !== null);

    // Reconstruct calendar sequence to avoid missing dates (e.g. 10/10).
    const historyMap = new Map();
    rawHistory.forEach(item => {
      if (item && item.date) {
        historyMap.set(item.date, solarMode ? observedAmount(item.kwh) : (parseFloat(item.kwh) || 0));
      }
    });

    const returnMap = new Map();
    if (solarMode) {
      rawHistory.forEach(item => {
        if (item && item.date) {
          const returnKwh = observedAmount(item.return_kwh);
          // Estimated dollars belong to an observed export quantity only.
          const returnCost = returnKwh === null ? null : observedAmount(item.return_cost);
          returnMap.set(item.date, { returnKwh, returnCost });
        }
      });
    }

    // Reference end date: yesterday (since meter readings are delayed by 1 day)
    const now = new Date();
    const yesterday = new Date(now.getTime() - 86400000);
    const yesterdayIso = yesterday.toISOString().slice(0, 10);

    let endDate = yesterdayIso;
    if (latestRawDate && latestRawDate > endDate) {
      endDate = latestRawDate;
    }
    if (!endDate && rawHistory.length > 0) {
      endDate = rawHistory[rawHistory.length - 1].date;
    }
    if (!endDate) {
      endDate = new Date().toISOString().slice(0, 10);
    }

    const endDt = new Date(endDate + "T12:00:00Z");
    const activeData = [];
    for (let i = daysToShow - 1; i >= 0; i--) {
      const cur = new Date(endDt.getTime() - i * 86400000);
      const iso = cur.toISOString().slice(0, 10);
      const val = historyMap.has(iso) ? historyMap.get(iso) : null;
      const day = {
        date: iso,
        kwh: val,
        isMissing: val === null
      };
      if (solarMode) {
        const ret = returnMap.get(iso);
        day.hasRecord = historyMap.has(iso);
        day.returnKwh = ret?.returnKwh ?? null;
        day.returnCost = ret?.returnCost ?? null;
      }
      activeData.push(day);
    }

    // Format As of MM/DD header date
    let asOfDateStr = latestRawDate;
    const lParts = latestRawDate.split("-");
    if (lParts.length === 3) {
      asOfDateStr = `${lParts[1]}/${lParts[2]}`;
    }

    // Format Next Update timestamp
    let nextUpdateInline = "";
    let nextUpdateTooltip = "";
    const nextUpdateEntId = this.config.next_update_entity || this._accountEntity("next_update");
    const nextEnt = nextUpdateEntId ? this._hass.states[nextUpdateEntId] : undefined;
    const nextVal = (nextEnt && nextEnt.state) ? nextEnt.state : (entity.attributes.next_update || "");
    if (nextVal && nextVal !== "unknown" && nextVal !== "unavailable") {
      try {
        const nextDt = new Date(nextVal);
        if (!isNaN(nextDt.getTime())) {
          const now = new Date();
          const isToday = nextDt.getDate() === now.getDate() && nextDt.getMonth() === now.getMonth() && nextDt.getFullYear() === now.getFullYear();
          const timeStr = nextDt.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
          const fullStr = isToday ? timeStr : `${nextDt.getMonth() + 1}/${nextDt.getDate()} ${timeStr}`;
          nextUpdateTooltip = `Next pull: ${fullStr}`;
          if (this.config.show_next_update) {
            nextUpdateInline = ` • ↻ ${fullStr}`;
          }
        }
      } catch (e) {}
    }

    // Calculate Average over valid points
    const validPoints = activeData.filter(d => !d.isMissing);
    const count = validPoints.length || 1;
    const avgKwh = validPoints.reduce((acc, c) => acc + (c.kwh || 0), 0) / count;

    // Latest day data
    const lastValidPoint = validPoints[validPoints.length - 1] || { kwh: parseFloat(entity.state) || 0 };
    const latestKwh = parseFloat(lastValidPoint.kwh) || 0;

    // Latest vs Average Diff %
    const diffPct = avgKwh > 0 ? ((latestKwh - avgKwh) / avgKwh) * 100 : 0;
    const isHigher = diffPct > 0;
    const absDiff = Math.abs(diffPct).toFixed(0);
    const arrowSymbol = isHigher ? "↑" : "↓";
    const pillClass = isHigher ? "pill-amber" : "pill-green";

    // Cycle Projection & comparison vs last cycle
    const projKwh = avgKwh * cycleDays;
    let projDiffBadge = "";
    if (hasLastCycle && lastCycleKwh > 0) {
      const projDiffPct = ((projKwh - lastCycleKwh) / lastCycleKwh) * 100;
      const isProjHigher = projDiffPct > 0;
      const absProjDiff = Math.abs(projDiffPct).toFixed(0);
      const projArrowSymbol = isProjHigher ? "↑" : "↓";
      const projPillClass = isProjHigher ? "pill-amber" : "pill-green";
      projDiffBadge = `
        <span class="diff-pill ${projPillClass}" title="${projDiffPct >= 0 ? '+' : ''}${projDiffPct.toFixed(0)}% vs last cycle">
          ${projArrowSymbol}${absProjDiff}%
        </span>
      `;
    }

    // Single-unit string representations for header mini stats
    const latestDisplay = this.formatPrecision(latestKwh, isDollars, rate);
    const avgDisplay = this.formatPrecision(avgKwh, isDollars, rate);
    const projDisplay = isDollars
      ? `${Math.round(projKwh * rate)}`
      : `${Math.round(projKwh)}`;
    const unitLabel = isDollars ? "$" : "kWh";
    const rateDisplay = rate.toFixed(2);

    // Solar views replace the bars and the header stats; gross semantics stay.
    const solarParts = solarMode
      ? this.renderSolarParts(activeData, {
          isDollars, rate, daysToShow, avgKwh, unitLabel, latestDisplay, pillClass,
          arrowSymbol, absDiff, avgDisplay, projDisplay, projDiffBadge, rateDisplay,
        })
      : null;

    // Build bars with reduced gap and wider fill
    const maxKwh = Math.max(...validPoints.map(d => d.kwh || 0), 6);
    const barsHtml = solarParts ? solarParts.barsHtml : activeData.map((item, idx) => {
      const kwh = item.kwh !== null ? item.kwh : 0;
      const heightPct = item.isMissing ? 4 : Math.min(Math.max((kwh / maxKwh) * 100, 16), 100);
      const isLatest = idx === activeData.length - 1 && !item.isMissing;
      const barValText = item.isMissing ? "-" : this.formatBarVal(kwh, isDollars, rate);
      const barBg = item.isMissing ? "rgba(255, 255, 255, 0.12)" : this.getBarColor(kwh, avgKwh);

      // Compact date (M/D)
      const dParts = item.date.split("-");
      const dateText = dParts.length === 3 ? `${parseInt(dParts[1])}/${parseInt(dParts[2])}` : item.date;
      const fitsInside = heightPct >= 32;

      return `
        <div class="bar-col ${isLatest ? 'is-latest' : ''} ${item.isMissing ? 'is-missing' : ''}" title="${escapeHtml(item.date)}: ${item.isMissing ? 'No Data' : escapeHtml(kwh) + ' kWh'}">
          <div class="bar-track">
            <div class="bar-fill" style="height: ${heightPct}%; background: ${barBg};">
              ${!item.isMissing && fitsInside ? `<span class="val-inside">${escapeHtml(barValText)}</span>` : ""}
            </div>
            ${!item.isMissing && !fitsInside ? `<span class="val-above" style="bottom: ${heightPct + 2}%;">${escapeHtml(barValText)}</span>` : ""}
          </div>
          <span class="bar-date">${escapeHtml(dateText)}</span>
        </div>
      `;
    }).join("");

    const metricsHtml = solarParts ? solarParts.metricsHtml : `
            <!-- Latest + Higher/Lower Arrow Pill -->
            <div class="stat-item">
              <span class="stat-label">Usage (${unitLabel})</span>
              <div class="stat-val-row">
                <span class="stat-val">${latestDisplay}</span>
                <span class="diff-pill ${pillClass}">
                  ${arrowSymbol}${absDiff}%
                </span>
              </div>
            </div>

            <!-- Avg -->
            <div class="stat-item">
              <span class="stat-label">Avg (${daysToShow}d)</span>
              <div class="stat-val-row">
                <span class="stat-val">${avgDisplay}</span>
              </div>
            </div>

            <!-- Projection (Cycle) -->
            <div class="stat-item">
              <span class="stat-label">Proj (Cycle)</span>
              <div class="stat-val-row">
                <span class="stat-val">${projDisplay}</span>
                ${projDiffBadge}
              </div>
            </div>

            <!-- Rate -->
            <div class="stat-item">
              <span class="stat-label">Rate</span>
              <div class="stat-val-row">
                <span class="stat-val">${rateDisplay}</span>
              </div>
            </div>
          `;

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          font-family: var(--primary-font-family, 'Montserrat', sans-serif);
        }
        ha-card {
          position: relative;
          background: rgba(25, 25, 25, 0.40) !important;
          backdrop-filter: blur(10px) !important;
          -webkit-backdrop-filter: blur(10px) !important;
          border-radius: 18px !important;
          border: 1px solid rgba(255, 255, 255, 0.08) !important;
          box-shadow: 0 4px 20px 0 rgba(0, 0, 0, 0.25) !important;
          padding: 10px 14px 8px;
          color: #ffffff;
          overflow: hidden;
          box-sizing: border-box;
          cursor: pointer;
          transition: transform 0.15s ease, border-color 0.15s ease;
        }
        ha-card:hover {
          border-color: rgba(255, 255, 255, 0.16) !important;
        }
        ha-card:active {
          transform: scale(0.995);
        }

        /* ROW 1: TOP ROW (Left Meta + Right Single-Line Mini Stats) */
        .top-row {
          display: flex;
          justify-content: space-between;
          align-items: flex-end;
          gap: 10px;
          margin-bottom: 2px;
          padding-bottom: 0px;
        }

        /* Left Meta */
        .meta-col {
          display: flex;
          flex-direction: column;
          justify-content: flex-end;
          flex-shrink: 0;
          padding-bottom: 1px;
        }
        .meta-date {
          font-size: 13.5px;
          font-weight: 700;
          color: #ffffff;
          letter-spacing: -0.2px;
          line-height: 1.15;
          white-space: nowrap;
        }
        .meta-meter {
          font-size: 11px;
          font-weight: 500;
          color: rgba(255, 255, 255, 0.50);
          letter-spacing: 0.1px;
          margin-top: 2px;
          line-height: 1.1;
          white-space: nowrap;
        }

        /* Right Metrics Strip */
        .metrics-inline {
          display: flex;
          align-items: flex-end;
          gap: 12px;
          overflow-x: auto;
          scrollbar-width: none;
        }
        .metrics-inline::-webkit-scrollbar {
          display: none;
        }

        .stat-item {
          display: flex;
          flex-direction: column;
          align-items: flex-end;
          justify-content: flex-end;
        }
        .stat-label {
          font-size: 9px;
          font-weight: 600;
          text-transform: uppercase;
          color: rgba(255, 255, 255, 0.45);
          letter-spacing: 0.35px;
          line-height: 1;
          margin-bottom: 4px;
          white-space: nowrap;
          height: 9px;
        }
        .stat-val-row {
          display: flex;
          align-items: center;
          gap: 3px;
          height: 18px;
        }
        .stat-val {
          font-size: 13px;
          font-weight: 700;
          color: #ffffff;
          letter-spacing: -0.2px;
          line-height: 1;
        }

        /* Pill Badges for Higher/Lower */
        .diff-pill {
          display: inline-flex;
          align-items: center;
          gap: 1px;
          padding: 1px 4px;
          border-radius: 9px;
          font-size: 9.5px;
          font-weight: 700;
          line-height: 1.15;
        }
        .pill-green {
          background: rgba(16, 185, 129, 0.18);
          color: #34d399;
          border: 1px solid rgba(16, 185, 129, 0.35);
        }
        .pill-amber {
          background: rgba(245, 158, 11, 0.18);
          color: #fbbf24;
          border: 1px solid rgba(245, 158, 11, 0.35);
        }

        /* ROW 2: COMPACT BAR CHART */
        .chart-row {
          display: flex;
          align-items: flex-end;
          gap: 3px;
          height: 62px;
          padding-top: 10px;
          box-sizing: border-box;
        }
        .bar-col {
          flex: 1;
          display: flex;
          flex-direction: column;
          align-items: center;
          height: 100%;
          min-width: 0;
          position: relative;
        }
        .bar-track {
          flex: 1;
          width: 100%;
          position: relative;
          display: flex;
          align-items: flex-end;
          justify-content: center;
        }
        .bar-fill {
          width: 100%;
          max-width: 28px;
          border-radius: 4px 4px 2px 2px;
          position: relative;
          display: flex;
          justify-content: center;
          align-items: flex-start;
          padding-top: 2px;
          box-sizing: border-box;
          transition: height 0.3s cubic-bezier(0.4, 0, 0.2, 1);
        }
        .bar-col.is-latest .bar-fill {
          outline: 1.5px solid rgba(255, 255, 255, 0.45);
          outline-offset: 1px;
        }
        .bar-col.is-missing .bar-fill {
          border: 1px dashed rgba(255, 255, 255, 0.20);
        }

        .val-inside {
          font-size: 8.5px;
          font-weight: 700;
          color: #ffffff;
          line-height: 1;
          text-shadow: 0 1px 2px rgba(0, 0, 0, 0.8);
          pointer-events: none;
        }
        .val-above {
          position: absolute;
          font-size: 8px;
          font-weight: 700;
          color: rgba(255, 255, 255, 0.75);
          line-height: 1;
          pointer-events: none;
          text-align: center;
          white-space: nowrap;
        }
        .bar-date {
          font-size: 8.5px;
          font-weight: 500;
          color: rgba(255, 255, 255, 0.45);
          margin-top: 3px;
          line-height: 1;
          white-space: nowrap;
        }
        .bar-col.is-latest .bar-date {
          color: #ffffff;
          font-weight: 700;
        }${solarMode ? SOLAR_STYLES : ""}
      </style>

      <ha-card id="cardWrapper" title="Click for details & meter history">
        ${isAuthRequired ? `
          <div id="psegAuthWarning" style="
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: rgba(245, 158, 11, 0.16);
            border: 1px solid rgba(245, 158, 11, 0.38);
            border-radius: 9px;
            padding: 5px 9px;
            margin-bottom: 8px;
            cursor: pointer;
            transition: background 0.2s ease;
          ">
            <div style="display: flex; align-items: center; gap: 6px;">
              <span style="font-size: 13px; line-height: 1;">⚠️</span>
              <span style="font-size: 11px; font-weight: 600; color: #fbbf24; letter-spacing: -0.1px;">
                Session expired &bull; Re-authentication required
              </span>
            </div>
            <span style="
              font-size: 9.5px;
              font-weight: 700;
              color: #fbbf24;
              background: rgba(245, 158, 11, 0.25);
              border-radius: 5px;
              padding: 2px 6px;
              text-transform: uppercase;
              letter-spacing: 0.3px;
            ">Reconfigure</span>
          </div>
        ` : ''}

        <!-- Row 1: Left Meta + Right Single-Line Mini Stats -->
        <div class="top-row">
          <div class="meta-col">
            <span class="meta-date" title="${nextUpdateTooltip || `As of ${escapeHtml(asOfDateStr)}`}">As of ${escapeHtml(asOfDateStr)}</span>
            <span class="meta-meter">${escapeHtml(meterText)}${escapeHtml(nextUpdateInline)}</span>
          </div>

          <div class="metrics-inline">${metricsHtml}</div>
        </div>

        <!-- Row 2: Compact Bar Chart Colored Against Avg -->
        <div class="chart-row${solarParts ? " solar-chart" : ""}">
          ${barsHtml}
        </div>${solarParts ? solarParts.legendHtml : ""}
      </ha-card>
    `;

    // Click handler for auth warning banner
    const authBanner = this.shadowRoot.getElementById("psegAuthWarning");
    if (authBanner) {
      authBanner.addEventListener("click", (e) => {
        e.stopPropagation();
        window.location.href = "/config/integrations";
      });
    }

    // Click handler for popup
    this.shadowRoot.getElementById("cardWrapper")?.addEventListener("click", () => {
      this.openPopup();
    });
    } catch (err) {
      console.error("PSEG Energy Card render error:", err);
      this.shadowRoot.innerHTML = `
        <ha-card style="background: rgba(25, 25, 25, 0.4); backdrop-filter: blur(10px); padding: 14px 18px; border-radius: 18px; color: #ff6b6b; border: 1px solid rgba(255,255,255,0.08); font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', Roboto, sans-serif; font-size: 13px;">
          PSE&amp;G Card Error: ${escapeHtml(err.message || err)}
        </ha-card>
      `;
    }
  }
}

if (!customElements.get("pseg-energy-card")) {
  customElements.define("pseg-energy-card", PsegEnergyCard);
}
window.customCards = window.customCards || [];
if (!window.customCards.some(c => c.type === "pseg-energy-card")) {
  window.customCards.push({
    type: "pseg-energy-card",
    name: "PSEG Energy Card (Ultra-Minimal)",
    preview: true,
    description: "Ultra-compact minimal Galleria energy card with smooth green-amber bars and single-line metrics."
  });
}
