'use strict';

const keys = ['fresh', 'read', 'write', 'output'];
const names = ['Świeże wejście', 'Odczyt cache', 'Zapis cache', 'Wyjście'];
const fmt = new Intl.NumberFormat('pl-PL', {maximumFractionDigits: 0});
const dateFormat = new Intl.DateTimeFormat('pl-PL', {day: 'numeric', month: 'short', timeZone: 'UTC'});
const label = day => dateFormat.format(new Date(day + 'T12:00:00Z'));
const amount = row => keys.reduce((n, key) => n + row[key], 0);
const usdFormat = new Intl.NumberFormat('pl-PL', {style: 'currency', currency: 'USD', currencyDisplay: 'code'});
const money = n => n === null ? 'Brak wyceny' : n > 0 && n < .005 ? '< 0,01 USD' : usdFormat.format(n);
const zero = () => ({fresh: 0, read: 0, write: 0, output: 0, reasoning: 0,
  usd: {fresh:0, read:0, write:0, output:0}, priced_tokens:0, assumed_write_tokens:0,
  unpriced_observations:0, coverage_gap:false});
const partiallyPriced = row => Boolean(row.coverage_gap || row.unpriced_observations || amount(row) > row.priced_tokens);
const cost = row => partiallyPriced(row) && !row.priced_tokens ? null : row.usd && amount(row.usd);
const missingVolume = row => row.coverage_gap && !amount(row);
function add(target, row) {
  for (const k of [...keys, 'reasoning', 'priced_tokens', 'assumed_write_tokens', 'unpriced_observations']) target[k] += row[k] || 0;
  for (const k of keys) target.usd[k] += row.usd?.[k] || 0;
  target.coverage_gap ||= Boolean(row.coverage_gap);
  return target;
}

// Calendar arithmetic on already-local ISO dates stays independent of DST and browser timezone.
function shift(day, n) {
  const d = new Date(day + 'T12:00:00Z');
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}

function shiftMonths(day, n) {
  const [year, month, date] = day.split('-').map(Number);
  const first = new Date(Date.UTC(year, month - 1 + n, 1, 12));
  const last = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 0, 12)).getUTCDate();
  first.setUTCDate(Math.min(date, last));
  return first.toISOString().slice(0, 10);
}

function periodBounds(today, period) {
  if (period === 'day') return [today, today];
  if (period === 'week') return [shift(today, -6), today];
  if (period === 'month') return [shiftMonths(today, -1), today];
  if (period === 'quarter') return [shiftMonths(today, -3), today];
  if (period === 'year') return [shiftMonths(today, -12), today];
  return [today.slice(0, 4) + '-01-01', today];
}

function periodSum(days, start, end) {
  const total = zero();
  for (let day = start; day <= end; day = shift(day, 1)) {
    if (days.has(day)) add(total, days.get(day));
  }
  return total;
}

function periodSummary(first, days, requestedStart, end) {
  const start = first && requestedStart < first ? first : requestedStart;
  return {start, total:periodSum(days, start, end), historyAvailable:Boolean(first && first <= end),
    partialHistory:Boolean(first && first > requestedStart && first <= end)};
}

const assignmentReasons = {
  legacy_counter: 'Migawki bez identyfikatora odpowiedzi',
  missing_session_identity: 'Brak jawnego ID wątku lub sesji',
  evidence_unavailable: 'Rejestr przypisania niedostępny',
  no_evidence: 'Brak zapisanych dowodów przypisania',
  no_verified_range: 'Poza potwierdzonym zakresem',
  unverified_boundary: 'Niepotwierdzona granica odpowiedzi',
  conflicting_evidence: 'Sprzeczne zakresy przypisania',
};

if (typeof module !== 'undefined') module.exports = {shift, shiftMonths, periodBounds, periodSummary, periodSum, zero, add, cost, partiallyPriced, missingVolume};
if (typeof document !== 'undefined') startDashboard();

function startDashboard() {
  const el = id => document.getElementById(id);
  const pilot = document.body.dataset.renderer === 'shared';
  const errorState = el('usage-error');
  let data, selected, visible, daily, first, observedDays, undatedGap, chartRows, refreshing = false;
  const chartReady = pilot ? import('/usage-chart.js').then(() => {
    if (typeof window.renderUsageHistory !== 'function') throw Error('Missing chart adapter');
  }).catch(() => { location.replace('/'); }) : Promise.resolve();
  const filter = el('filter'), period = el('period'), dayInput = el('day');
  const projects = element('section');
  projects.className = 'usage-projects';
  projects.setAttribute('aria-labelledby', 'projects-heading');
  const projectHeading = element('h2', 'Zużycie według projektu');
  projectHeading.id = 'projects-heading';
  const projectContent = element('div');
  projects.append(projectHeading, projectContent);
  el('pricing-status').closest('section').after(projects);

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text !== undefined) node.append(text);
    return node;
  }
  function value(text) {
    if (!/\d/.test(text)) return String(text);
    const span = element('span', String(text));
    span.className = 'value';
    return span;
  }
  // Callers explicitly identify measurements. Model identifiers stay intact.
  function values(parts, ...measurements) {
    const fragment = document.createDocumentFragment();
    parts.forEach((part, i) => {
      fragment.append(part);
      if (i < measurements.length) fragment.append(value(measurements[i]));
    });
    return fragment;
  }
  function options() {
    const choice = filter.value;
    filter.replaceChildren(new Option('Wszystkie', '[]'));
    for (const harness of Object.keys(data.sources)) {
      const group = element('optgroup');
      group.label = harness;
      group.append(new Option(harness + ' · wszystkie modele', JSON.stringify([harness])));
      const models = data.rows.filter(row => row.harness === harness).map(row => row.model);
      for (const model of [...new Set(models)].sort()) {
        const option = new Option(model, JSON.stringify([harness, model]));
        if (model !== 'Model nieznany') option.className = 'value';
        group.append(option);
      }
      filter.append(group);
    }
    if (Array.from(filter.options).some(o => o.value === choice)) filter.value = choice;
  }
  function modelTable(rows) {
    const host = el('models');
    const expanded = new Set([...host.querySelectorAll('details[open]')].map(d => d.dataset.model));
    host.replaceChildren();
    const groups = new Map();
    for (const row of rows) {
      const k = JSON.stringify([row.harness, row.model]);
      groups.set(k, add(groups.get(k) || zero(), row));
    }
    if (!groups.size) {
      host.textContent = 'Brak zarejestrowanego użycia w tym zakresie.';
      return;
    }
    const table = element('table');
    const head = table.createTHead().insertRow();
    const columns = ['Model', 'Tokeny łącznie', 'Koszt API'];
    for (const name of columns) {
      const th = element('th', name); th.scope = 'col'; head.append(th);
    }
    const body = table.createTBody();
    for (const [k, usage] of [...groups].sort((a,b) => (cost(b[1]) ?? -1) - (cost(a[1]) ?? -1))) {
      const [source, model] = JSON.parse(k);
      const row = body.insertRow();
      const name = row.insertCell();
      const details = element('details');
      details.dataset.model = k;
      details.open = expanded.has(k);
      const summary = element('summary');
      const provider = source === 'Codex' && model.startsWith('gpt-') ? 'openai'
        : source === 'Claude Code' && model.startsWith('claude-') ? 'claude' : null;
      if (provider) {
        const mark = element('img');
        mark.src = '/marks/' + provider + '.svg';
        mark.alt = '';
        mark.className = 'provider-mark ' + provider;
        summary.append(mark);
      }
      const identifier = element('span',model);
      if (model !== 'Model nieznany') identifier.className = 'value';
      summary.append(identifier);
      details.append(summary, element('small', source));
      for (const [i,key] of keys.entries()) {
        const price = cost(usage) === null ? null : usage.usd[key];
        const breakdown = element('small', names[i] + ' · ');
        breakdown.append(values`${fmt.format(usage[key])} · ${money(price)}`);
        details.append(breakdown);
      }
      name.append(details);
      row.insertCell().append(value(fmt.format(amount(usage))));
      const costCell = row.insertCell();
      costCell.append(value(money(cost(usage))));
      if (cost(usage) !== null && partiallyPriced(usage)) costCell.append(element('small','Częściowa wycena'));
    }
    host.append(table);
  }
  function projectTable(attribution, rows, hasGap) {
    projects.hidden = attribution?.version !== 1;
    if (projects.hidden) return;
    const detailOpen = projectContent.querySelector('details')?.open;
    projectContent.replaceChildren();
    const groups = new Map();
    const reasons = new Map();
    let total = 0, observations = 0, latest = '';
    for (const row of rows) {
      const group = groups.get(row.project_id) || {...zero(), observations:0};
      add(group, row);
      group.observations += row.observations;
      groups.set(row.project_id, group);
      total += amount(row);
      observations += row.observations;
      if (row.latest_source_at > latest) latest = row.latest_source_at;
      if (row.reason) reasons.set(row.reason, (reasons.get(row.reason) || 0) + row.observations);
    }
    const coverage = element('p');
    const unknown = groups.get(null);
    if (observations) {
      coverage.append(values`Przypisano ${fmt.format(total - (unknown ? amount(unknown) : 0))} z ${fmt.format(total)} zaobserwowanych tokenów · ${fmt.format(observations - (unknown?.observations || 0))} z ${fmt.format(observations)} obserwacji.`);
    } else {
      coverage.textContent = 'Brak zaobserwowanych liczników dla tego filtra.';
    }
    const provenance = element('p');
    if (hasGap) provenance.append('W źródłach są luki. Pełna suma jest nieznana. ');
    if (attribution.evidence === 'unavailable') provenance.append('Odczyt rejestru przypisań jest niedostępny. ');
    else if (attribution.evidence !== 'available') provenance.append('Brak zapisanych dowodów przypisania. ');
    if (latest) provenance.append('Ostatni zapis źródłowy ' + latest.replace('T', ' ').replace('+00:00', ' UTC') + '. ');
    provenance.append('Dni liczone w czasie lokalnym hosta (' + data.zone + '). Odczyt odświeża się co minutę.');
    projectContent.append(coverage, provenance);
    if (!observations) return;

    const table = element('table');
    const head = table.createTHead().insertRow();
    for (const label of ['Projekt', 'Tokeny', 'Obserwacje']) {
      const column = element('th', label);
      column.scope = 'col';
      head.append(column);
    }
    const body = table.createTBody();
    const entries = [...groups].filter(([id]) => id !== null).sort((a, b) => amount(b[1]) - amount(a[1]));
    const empty = {...zero(), observations:0};
    for (const [id, group] of [...entries, [null, unknown || empty]]) {
      const row = body.insertRow();
      const cell = element('th', id === null ? 'Nieprzypisane' : attribution.projects[id]);
      cell.scope = 'row';
      if (group.observations) {
        const components = keys.map((key, i) => names[i] + ' ' + fmt.format(group[key]));
        cell.append(element('small', components.join(' · ')));
      }
      row.append(cell, element('td', fmt.format(amount(group))), element('td', fmt.format(group.observations)));
    }
    const footer = table.createTFoot().insertRow();
    const label = element('th', 'Łącznie zaobserwowane');
    label.scope = 'row';
    footer.append(label, element('td', fmt.format(total)), element('td', fmt.format(observations)));
    projectContent.append(table);
    if (reasons.size) {
      const details = element('details');
      details.open = Boolean(detailOpen);
      details.append(element('summary', 'Przyczyny braku przypisania'));
      const list = element('ul');
      for (const [reason, count] of reasons) {
        list.append(element('li', assignmentReasons[reason] + ' · ' + fmt.format(count)));
      }
      details.append(list);
      projectContent.append(details);
    }
  }
  function historyRows() {
    return visible.map(day => {
      const usage = usageForDay(day);
      const known = observedDays.has(day);
      const today = day === data.today;
      const tokens = known && !missingVolume(usage) ? amount(usage) : null;
      const usd = known ? cost(usage) : null;
      return {day, today, tokens, usd, tokenLabel:'Tokeny łącznie', dateLabel:day,
        tickLabel:today ? 'Dziś*' : label(day),
        tokenText:missingVolume(usage) ? 'Niepełne dane' : known ?
          fmt.format(tokens) + (usage.coverage_gap ? ' · dane częściowe' : '') : 'Brak obserwacji',
        costText:known ? money(usd) + (usd !== null && partiallyPriced(usage) ? ' · częściowa wycena' : '') : 'Brak obserwacji'};
    });
  }
  function updateHistoryTable() {
    const body = el('history-table')?.querySelector('tbody');
    if (!body) return;
    body.replaceChildren(...chartRows.map(point => {
      const tr = element('tr');
      const day = element('th', point.dateLabel);
      day.scope = 'row';
      tr.append(day, element('td', point.tokenText), element('td', point.costText));
      return tr;
    }));
  }
  function usageForDay(day) {
    const row = daily.get(day) || zero();
    row.coverage_gap ||= undatedGap;
    return row;
  }
  function selectDay(d) {
    selected = dayInput.value = d;
    const row = usageForDay(d);
    const detail = el('day-detail');
    detail.replaceChildren();
    const dayTotal = el('day-total');
    dayTotal.replaceChildren(missingVolume(row) ? 'Niepełne dane · brak ustalonej sumy' :
      !observedDays.has(d) ? 'Brak zaobserwowanych liczników' :
      values`${fmt.format(amount(row))} tokenów · ${money(cost(row))}`);
    if (row.coverage_gap && !missingVolume(row)) dayTotal.append(' · dane częściowe');
    if (observedDays.has(d) && cost(row) !== null && partiallyPriced(row)) dayTotal.append(' · częściowa wycena');
    if (missingVolume(row)) {
      detail.textContent = 'Brak ustalonej sumy tokenów lub wyceny dla tego dnia.';
    } else if (!observedDays.has(d)) {
      detail.textContent = 'Brak liczników dla tego dnia i filtra.';
    } else {
      const total = element('div');
      total.append(element('small','Koszt API Standard'), element('span',value(money(cost(row)))));
      if (cost(row) !== null && partiallyPriced(row)) total.append(element('small','Częściowa wycena'));
      detail.append(total);
      for (const [i, key] of keys.entries()) {
        const item = element('div');
        item.append(element('small',names[i]), element('span',value(fmt.format(row[key]))),
                    element('small', value(cost(row) === null ? 'Brak wyceny' : money(row.usd[key]))));
        detail.append(item);
      }
      const note = element('p',values`Łącznie ${fmt.format(amount(row))} tokenów · w wyjściu ${fmt.format(row.reasoning)} tokenów rozumowania.`);
      if (row.assumed_write_tokens) note.append(values` Dla ${fmt.format(row.assumed_write_tokens)} zapisanych tokenów przyjęto krótszy czas cache.`);
      detail.append(note);
    }
    window.renderUsageHistory({rows:chartRows, selected, selectDay});
  }
  function render() {
    const [source, model] = JSON.parse(filter.value);
    const sourceRows = data.rows.filter(r => (!source || r.harness === source) && r.day <= data.today);
    const sources = Object.entries(data.sources).filter(([name]) => !source || name === source).map(([, status]) => status);
    const gapDays = [...new Set(sources.flatMap(status => Object.keys(status.gaps || {})))].filter(day => day <= data.today);
    undatedGap = sources.some(status => !status.available || status.errors || status.undated_gaps?.length);
    first = [...sourceRows.map(r => r.day), ...gapDays].reduce((min, day) => !min || day < min ? day : min, null);
    const rows = sourceRows.filter(r => !model || r.model === model);
    observedDays = new Set(rows.map(r => r.day));
    daily = new Map();
    for (const r of rows) daily.set(r.day, add(daily.get(r.day) || zero(), r));
    for (const day of gapDays) daily.set(day, add(daily.get(day) || zero(), {coverage_gap:true}));
    for (const control of [filter, period]) control.classList.toggle('value', control.selectedOptions[0].classList.contains('value'));
    const [requestedStart, end] = periodBounds(data.today, period.value);
    const summary = periodSummary(first, daily, requestedStart, end);
    const {start} = summary;
    const inRange = rows.filter(r => r.day >= requestedStart && r.day <= end);
    const {total, historyAvailable, partialHistory} = summary;
    total.coverage_gap ||= undatedGap;
    el('average').replaceChildren(cost(total) === null || !inRange.length ? 'Brak wyceny' : value(money(cost(total))));
    el('current-period').replaceChildren(values`${requestedStart} — ${end}${end === data.today ? ' · dziś trwa' : ''}${partialHistory ? ' · historia od ' + first : ''}`);
    const pricingStatus = total.coverage_gap ? (cost(total) === null ?
      'Niepełne dane źródłowe. Widok obejmuje ustalone obserwacje.' :
      'Niepełne dane źródłowe. Wycena obejmuje ustalone obserwacje z dostępną ceną.') :
      !historyAvailable ? 'Brak historii dla wybranego źródła.' :
      cost(total) !== null && partiallyPriced(total) ? 'Częściowa wycena.' :
      !inRange.length ? 'Brak obserwacji dla tego filtra.' : '';
    el('pricing-status').textContent = pricingStatus;
    const attribution = data.attribution;
    const projectRows = attribution?.version === 1 ? attribution.rows.filter(r =>
      r.day >= requestedStart && r.day <= end && (!source || r.harness === source) && (!model || r.model === model)) : [];
    projectTable(attribution, projectRows, total.coverage_gap || partialHistory || !historyAvailable);
    visible = [];
    for (let d = start; d <= end; d = shift(d,1)) visible.push(d);
    chartRows = historyRows();
    updateHistoryTable();
    if (pilot) el('empty-history').hidden = historyAvailable;
    dayInput.replaceChildren(...visible.slice().reverse().map(d =>
      new Option(d, d)));
    modelTable(inRange);
    selectDay(visible.includes(selected) ? selected : end);
  }
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const reply = await fetch('/api/usage', {cache:'no-store'});
      if (!reply.ok) throw Error();
      const next = await reply.json();
      await chartReady;
      const changed = data?.updated !== next.updated;
      data = next;
      if (pilot) {
        el('usage-filters').disabled = false;
        if (errorState.contains(document.activeElement)) filter.focus();
        errorState.hidden = true;
      }
      el('status').hidden = true;
      if (changed) {
        options();
        el('pricing-note').replaceChildren(values`Wersja cennika API Standard · ${data.pricing_version}`);
        const sources = el('sources');
        sources.replaceChildren();
        for (const [name, source] of Object.entries(data.sources)) {
          if (sources.childNodes.length) sources.append(' / ');
          sources.append(name + ' · ', source.available ? values`${source.files} plików JSONL` : 'brak katalogu');
          if (source.errors) sources.append(values` · błędy odczytu: ${source.errors}`);
          if (source.skipped) sources.append(values` · pominięte rekordy: ${source.skipped}`);
          const gaps = Object.values(source.gaps || {}).flat().concat(source.undated_gaps || []);
          if (gaps.length) sources.append(' · luki w licznikach');
          if (gaps.some(reason => reason.endsWith('_conflict'))) sources.append(' · sprzeczne zapisy');
          if (gaps.includes('mixed_codex')) sources.append(' · nieustalone nakładanie migawek');
          if (gaps.includes('missing_identity')) sources.append(' · brak identyfikatora');
          if (gaps.includes('missing_counters')) sources.append(' · brak liczników odpowiedzi');
        }
        sources.append('.');
        el('dashboard').hidden = false;
        render();
      }
    } catch {
      if (pilot) {
        el('status').hidden = true;
        errorState.hidden = false;
      } else {
        el('status').hidden = false;
        el('status').textContent = 'Dane chwilowo niedostępne. Kolejna próba za minutę.';
      }
    } finally {
      refreshing = false;
    }
  }
  errorState?.querySelector('button').addEventListener('click', refresh);
  for (const control of [filter, period]) control.addEventListener('change', render);
  dayInput.addEventListener('change', () => selectDay(dayInput.value));
  async function poll() {
    if (!document.hidden) await refresh();
    setTimeout(poll, 60000);
  }
  poll();
}
