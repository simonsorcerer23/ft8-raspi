<script>
  import { onMount } from 'svelte';
  import { api } from '../lib/api.js';
  import { logStore, statusStore } from '../lib/stores.svelte.js';
  import { t } from '../lib/i18n.svelte.js';
  import { fmtUtcDateTime } from '../lib/time.js';

  const activeCall = $derived(statusStore.value.callsign ?? null);
  // v0.21.2 — ADIF-Export ist standardmaessig auf den aktiven Operator
  // gefiltert. Verhindert das Schicken von DK9XR-QSOs in den DO3XR-
  // ClubLog-Account beim manuellen Upload.
  const exportUrl = $derived(activeCall ? api.adifUrl(activeCall) : api.adifUrl());
  let manualStatus = $state(null);
  let manualExport = $state(null);
  let manualOperators = $state([]);
  let manualOperator = $state(null);
  let manualBusy = $state(false);
  let manualError = $state(null);
  let manualMessage = $state('');
  let exportError = $state(null);
  const manualCall = $derived(manualOperator || activeCall);

  const COLOURS = { worked: '#22c55e', heard: '#f59e0b', both: '#38bdf8',
                    new_dxcc: '#a78bfa' };

  onMount(() => {
    logStore.refresh();
    loadManualOperators();
    const t = setInterval(() => {
      logStore.refresh();
      refreshManualStatus();
    }, 30_000);
    return () => clearInterval(t);
  });

  const shortTs = fmtUtcDateTime;
  function fmtFreq(hz) {
    return hz ? (hz / 1000).toFixed(2) + ' kHz' : '';
  }
  function fmtRst(r) {
    if (r === null || r === undefined) return '';
    return (r >= 0 ? '+' : '') + r;
  }
  function extractPrefix(call) {
    // Best-effort DXCC-prefix: portable-prefix style ("9A/DK9XR" → "9A")
    // wins over plain ("DK9XR" → "DK"). Matches the backend prefix filter.
    const m = call.match(/^([A-Z0-9]{1,3})\//);
    if (m) return m[1];
    const n = call.match(/^([A-Z]{1,2}\d|\d[A-Z])/);
    return n ? n[1] : call.slice(0, 2);
  }
  async function loadManualOperators() {
    try {
      const data = await api.operatorsList();
      manualOperators = data.operators ?? [];
      if (!manualOperator) {
        const fallback = manualOperators.find(op => !op.has_clublog_credentials)
                      ?? manualOperators.find(op => op.callsign === activeCall)
                      ?? manualOperators[0];
        manualOperator = fallback?.callsign ?? activeCall;
      }
      await refreshManualStatus();
    } catch (e) {
      manualError = e.message;
    }
  }
  async function refreshManualStatus() {
    if (!manualCall) return;
    try {
      manualStatus = await api.clublogManualStatus(manualCall);
      manualError = null;
    } catch (e) {
      manualError = e.message;
    }
  }
  async function createManualExport() {
    if (!manualCall || manualBusy) return;
    manualBusy = true;
    manualMessage = '';
    try {
      const res = await api.clublogManualCreateExport(manualCall);
      manualExport = res;
      manualError = null;
      await refreshManualStatus();
      if (res.download_url) {
        await api.download(res.download_url, res.filename ?? manualDownloadName);
        manualMessage = t('log.clublog_manual_export_ready', { n: res.qso_count });
      } else {
        manualMessage = t('log.clublog_manual_none');
      }
    } catch (e) {
      manualError = e.message;
    } finally {
      manualBusy = false;
    }
  }
  async function confirmManualExport() {
    const batch = manualStatus?.last_batch_id ?? manualExport?.batch_id;
    if (!manualCall || !batch || manualBusy) return;
    manualBusy = true;
    manualMessage = '';
    try {
      const res = await api.clublogManualConfirm(batch, manualCall);
      manualError = null;
      manualMessage = t('log.clublog_manual_confirmed', { n: res.confirmed_count });
      await refreshManualStatus();
      await logStore.refresh();
    } catch (e) {
      manualError = e.message;
    } finally {
      manualBusy = false;
    }
  }
  async function downloadManualExport(event) {
    event?.preventDefault();
    const url = manualStatus?.last_download_url;
    if (!url || manualBusy) return;
    manualBusy = true;
    manualMessage = '';
    try {
      await api.download(url, manualDownloadName);
      manualError = null;
    } catch (e) {
      manualError = e.message;
    } finally {
      manualBusy = false;
    }
  }
  async function downloadActiveExport(event, format = 'adi') {
    event?.preventDefault();
    try {
      // Kein Dateiname von hier: den vergibt der Server (Content-Disposition).
      if (format === 'adx') {
        await api.downloadAdif(activeCall, undefined, 'adx');
      } else {
        await api.downloadAdif(activeCall);
      }
      exportError = null;
    } catch (e) {
      exportError = e.message;
    }
  }
  const manualDownloadName = $derived(
    manualExport?.filename
      ?? (manualStatus?.last_batch_id
          ? `${manualCall?.toLowerCase()}_clublog_manual_${manualStatus.last_batch_id}.adif`
          : `${(manualCall ?? 'log').toLowerCase()}_clublog_manual.adif`)
  );

  const totalPages = $derived(Math.max(1, Math.ceil(logStore.total / logStore.pageSize)));
  function sortArrow(col) {
    if (logStore.sortBy !== col) return '';
    return logStore.sortDir === 'desc' ? ' ▼' : ' ▲';
  }

  const headers = $derived([
    { col: 'qso_start',  label: t('log.col_time') },
    { col: 'call',       label: t('common.call') },
    { col: 'band',       label: 'Band' },
    { col: 'mode',       label: 'Mode' },
    { col: 'freq_hz',    label: t('log.col_freq') },
    { col: 'rst_sent',   label: 'RST↑' },
    { col: 'rst_rcvd',   label: 'RST↓' },
    { col: 'grid_rcvd',  label: 'Grid' },
    { col: 'my_power_w', label: 'P' },
    { col: 'swr_avg',    label: 'SWR' },
  ]);
</script>

<div class="wrap">
  <div class="header">
    <h2>{t('log.title')}</h2>
    <a class="export" href={exportUrl} download onclick={downloadActiveExport}>
      {t('log.adif_export', { who: activeCall ?? t('log.adif_all') })}
    </a>
    <a class="export" href={api.adifUrl(activeCall, 'adx')} download
       onclick={event => downloadActiveExport(event, 'adx')}>
      {t('log.adx_export', { who: activeCall ?? t('log.adif_all') })}
    </a>
  </div>
  {#if exportError}<p class="manual-error">{exportError}</p>{/if}
  {#if manualCall}
    <div class="manual-clublog">
      <span class="manual-title">{t('log.clublog_manual')}</span>
      {#if manualOperators.length > 1}
        <select class="manual-select"
                aria-label={t('log.clublog_manual_operator')}
                value={manualCall}
                onchange={(e) => {
                  manualOperator = e.target.value;
                  manualExport = null;
                  manualMessage = '';
                  refreshManualStatus();
                }}>
          {#each manualOperators as op}
            <option value={op.callsign}>{op.callsign}</option>
          {/each}
        </select>
      {/if}
      <span class="manual-counts">
        {t('log.clublog_manual_counts', {
          new: manualStatus?.unexported_count ?? 0,
          open: manualStatus?.exported_unconfirmed_count ?? 0,
        })}
      </span>
      <button class="manual-btn"
              disabled={manualBusy || ((manualStatus?.unexported_count ?? 0) === 0 && (manualStatus?.exported_unconfirmed_count ?? 0) === 0)}
              onclick={createManualExport}>
        {manualBusy ? t('log.clublog_manual_busy') : t('log.clublog_manual_export')}
      </button>
      {#if manualStatus?.last_download_url}
        <a class="manual-link"
           href={manualStatus.last_download_url}
           download={manualDownloadName}
           onclick={downloadManualExport}>
          {t('log.clublog_manual_redownload')}
        </a>
      {/if}
      <button class="manual-btn confirm"
              disabled={manualBusy || (manualStatus?.exported_unconfirmed_count ?? 0) === 0 || !manualStatus?.last_batch_id}
              onclick={confirmManualExport}>
        {t('log.clublog_manual_confirm')}
      </button>
      {#if manualMessage}<span class="manual-ok">{manualMessage}</span>{/if}
      {#if manualError}<span class="manual-error">{manualError}</span>{/if}
    </div>
  {/if}

  <div class="filters">
    <input type="text" placeholder={t('log.f_call_ph')}
           value={logStore.filters.call}
           oninput={(e) => logStore.setFilter('call', e.target.value)}/>
    <input type="text" placeholder={t('log.f_prefix_ph')}
           value={logStore.filters.prefix}
           style="text-transform: uppercase; max-width: 8rem"
           oninput={(e) => logStore.setFilter('prefix', e.target.value)}/>
    <select value={logStore.filters.band}
            onchange={(e) => logStore.setFilter('band', e.target.value)}>
      <option value="">{t('log.all_bands')}</option>
      {#each ['160m','80m','60m','40m','30m','20m','17m','15m','12m','10m','6m','2m','70cm'] as b}
        <option value={b}>{b}</option>
      {/each}
    </select>
    <select value={logStore.filters.mode}
            onchange={(e) => logStore.setFilter('mode', e.target.value)}>
      <option value="">{t('log.all_modes')}</option>
      <option value="FT8">FT8</option>
      <option value="FT4">FT4</option>
    </select>
    <input type="text" placeholder="Grid"
           value={logStore.filters.grid}
           style="text-transform: uppercase; max-width: 6rem"
           oninput={(e) => logStore.setFilter('grid', e.target.value)}/>
    <select value={logStore.filters.since_days}
            onchange={(e) => logStore.setFilter('since_days', parseInt(e.target.value) || null)}>
      <option value="">{t('log.any_period')}</option>
      <option value={1}>{t('log.last_24h')}</option>
      <option value={7}>{t('log.last_7d')}</option>
      <option value={30}>{t('log.last_30d')}</option>
      <option value={365}>{t('log.last_year')}</option>
    </select>
    <input type="number" placeholder="min RST↓"
           value={logStore.filters.min_snr ?? ''}
           style="max-width: 6rem"
           oninput={(e) => logStore.setFilter('min_snr', Number.isFinite(e.target.valueAsNumber) ? e.target.valueAsNumber : null)}/>
    <select value={logStore.filters.continent}
            onchange={(e) => logStore.setFilter('continent', e.target.value)}>
      <option value="">{t('log.all_continents')}</option>
      <option value="EU">{t('cont.EU')}</option>
      <option value="AF">{t('cont.AF')}</option>
      <option value="AS">{t('cont.AS')}</option>
      <option value="NA">{t('cont.NA')}</option>
      <option value="SA">{t('cont.SA')}</option>
      <option value="OC">{t('cont.OC')}</option>
      <option value="AN">{t('cont.AN')}</option>
    </select>
    <input type="text" placeholder={t('log.dxcc_ph')}
           value={logStore.filters.dxcc}
           style="max-width: 9rem"
           oninput={(e) => logStore.setFilter('dxcc', e.target.value)}/>
    <label class="mf-filter" title={t('log.marine_title')}>
      <input type="checkbox" checked={logStore.filters.marine}
             onchange={(e) => logStore.setFilter('marine', e.target.checked)}/>
      ⚓ {t('log.marine')}
    </label>
    <button class="clear" onclick={() => logStore.clearFilters()}>{t('log.reset_filters')}</button>
    <span class="count">{logStore.total} {t('log.hits')}</span>
  </div>

  {#if logStore.loading && logStore.qsos.length === 0}
    <p class="empty">{t('log.loading')}</p>
  {:else if logStore.qsos.length === 0}
    <p class="empty">{t('log.empty')}</p>
  {:else}
    <table>
      <thead>
        <tr>
          <th class="pfx-col">{t('log.prefix')}</th>
          {#each headers as h}
            <th class="sortable {h.col === 'call' ? 'call-col' : ''}"
                onclick={() => logStore.setSort(h.col)}>
              {h.label}{sortArrow(h.col)}
            </th>
          {/each}
        </tr>
      </thead>
      <tbody>
        {#each logStore.qsos as q (q.id)}
          <tr>
            <td><span class="pfx-tag"
                       onclick={() => logStore.setFilter('prefix', extractPrefix(q.call))}
                       title={t('log.filter_prefix_title')}>{extractPrefix(q.call)}</span></td>
            <td class="ts">{shortTs(q.qso_start)}</td>
            <td class="call-col">
              {#if q.flag}<span class="flag" title={q.call}>{q.flag}</span>{/if}
              {#if q.mf_mfnr}<span class="mf-badge" title={t('dl.tip_mf', { nr: q.mf_mfnr })}>⚓</span>{/if}
              <span class="call" style="color: {COLOURS.worked}">{q.call}</span>
            </td>
            <td>{q.band}</td>
            <td><span class="mode-tag mode-{(q.mode ?? 'FT8').toLowerCase()}">{q.mode ?? 'FT8'}</span></td>
            <td class="freq">{fmtFreq(q.freq_hz)}</td>
            <td class="rst">{fmtRst(q.rst_sent)}</td>
            <td class="rst">{fmtRst(q.rst_rcvd)}</td>
            <td>{q.grid_rcvd ?? ''}</td>
            <td>{q.my_power_w ? q.my_power_w + 'W' : ''}</td>
            <td>{q.swr_avg ? q.swr_avg.toFixed(2) : ''}</td>
          </tr>
        {/each}
      </tbody>
    </table>

    <div class="pager">
      <button onclick={() => logStore.setPage(1)}                disabled={logStore.page === 1}>«</button>
      <button onclick={() => logStore.setPage(logStore.page - 1)} disabled={logStore.page === 1}>‹</button>
      <span>{t('log.page_count', { page: logStore.page, total: totalPages })}</span>
      <button onclick={() => logStore.setPage(logStore.page + 1)} disabled={logStore.page >= totalPages}>›</button>
      <button onclick={() => logStore.setPage(totalPages)}       disabled={logStore.page >= totalPages}>»</button>
    </div>
  {/if}
</div>

<style>
  .wrap { background: var(--panel); border-radius: 8px; padding: 0.6rem; }
  .header { display: flex; align-items: center; gap: 0.7rem;
            flex-wrap: wrap; justify-content: space-between; }
  h2 { margin: 0; font-size: 1rem; color: var(--accent); }
  .export {
    color: var(--accent); text-decoration: none; font-size: 0.85rem;
    border: 1px solid #334155; border-radius: 4px; padding: 0.2rem 0.5rem;
  }
  .export:hover { background: #1e293b; }
  .manual-clublog {
    display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap;
    margin: 0.45rem 0 0.2rem;
    padding: 0.35rem 0.45rem;
    border: 1px solid #334155; border-radius: 4px;
    background: rgba(15,23,42,0.45);
    font-size: 0.82rem;
  }
  .manual-title { color: var(--accent); font-weight: 600; }
  .manual-counts { color: #cbd5e1; }
  .manual-select {
    border: 1px solid #334155; border-radius: 4px;
    padding: 0.22rem 0.4rem; font-size: 0.78rem;
    background: #0b1220; color: var(--fg);
  }
  .manual-btn, .manual-link {
    border: 1px solid #334155; border-radius: 4px;
    padding: 0.24rem 0.5rem; font-size: 0.78rem;
    background: #0b1220; color: var(--fg); text-decoration: none;
    cursor: pointer;
  }
  .manual-btn:hover:not(:disabled), .manual-link:hover { background: #1e293b; }
  .manual-btn.confirm { color: #86efac; border-color: rgba(34,197,94,0.45); }
  .manual-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .manual-ok { color: #86efac; }
  .manual-error { color: #fca5a5; }
  .filters {
    display: flex; gap: 0.3rem; align-items: center; flex-wrap: wrap;
    margin: 0.5rem 0;
  }
  .filters input, .filters select {
    background: #0b1220; color: var(--fg); border: 1px solid #334155;
    border-radius: 4px; padding: 0.3rem 0.5rem; font-size: 0.85rem;
    font-family: ui-monospace, monospace;
  }
  .filters input[type="text"] { max-width: 10rem; }
  .clear {
    background: transparent; color: #94a3b8; border: 1px solid #334155;
    border-radius: 4px; padding: 0.3rem 0.6rem; cursor: pointer; font-size: 0.8rem;
  }
  .clear:hover { color: var(--fg); }
  .count { color: #94a3b8; font-size: 0.8rem; margin-left: auto; }
  .empty { color: #94a3b8; font-style: italic; padding: 1rem 0; }
  table { width: 100%; border-collapse: collapse; font-size: 0.85rem;
          font-family: ui-monospace, monospace; }
  th, td { text-align: left; padding: 0.3rem 0.4rem; border-bottom: 1px solid #1e293b; }
  th {
    color: #94a3b8; text-transform: uppercase; letter-spacing: 0.05em;
    font-size: 0.7rem; font-family: system-ui, sans-serif;
    background: rgba(15,23,42,0.5); user-select: none;
  }
  th.sortable { cursor: pointer; }
  th.sortable:hover { color: var(--accent); background: rgba(56,189,248,0.05); }
  .pfx-col { width: 4rem; }
  .pfx-tag {
    display: inline-block; padding: 0.05em 0.4em; border-radius: 3px;
    background: rgba(167,139,250,0.15); color: #a78bfa; font-size: 0.7rem;
    font-weight: 700; letter-spacing: 0.03em; cursor: pointer;
  }
  .pfx-tag:hover { background: rgba(167,139,250,0.3); }
  /* Call-Spalte breit genug fuer Flag + 7-Zeichen-Call wie "DK9XR/P"
     ohne Umbruch. Sebastian-Bug 2026-05-24 nach Flag-Einbau (v0.3.0).
     min-width damit auch lange Special-Calls (3-letter-prefix + 3-digit
     + 3-letter-suffix) keine umbrechen. */
  .call-col { min-width: 8.5rem; white-space: nowrap; }
  .call { font-weight: 700; }
  .flag { display: inline-block; margin-right: 0.3em; vertical-align: middle; }
  .mf-badge { display: inline-block; margin-right: 0.3em; color: #5eead4; cursor: help; }
  .mode-tag {
    display: inline-block; padding: 0.05em 0.4em; border-radius: 3px;
    font-size: 0.7rem; font-weight: 700; font-family: ui-monospace, monospace;
    border: 1px solid;
  }
  .mode-tag.mode-ft8 {
    color: var(--accent); border-color: rgba(56,189,248,0.4);
    background: rgba(56,189,248,0.08);
  }
  .mode-tag.mode-ft4 {
    color: #fb923c; border-color: rgba(251,146,60,0.4);
    background: rgba(251,146,60,0.10);
  }
  .ts { color: #94a3b8; }
  .freq, .rst { text-align: right; color: #cbd5e1; }
  .pager {
    display: flex; gap: 0.4rem; align-items: center; justify-content: center;
    padding: 0.7rem 0 0.2rem; color: #94a3b8;
  }
  .pager button {
    background: #1e293b; color: var(--fg); border: 1px solid #334155;
    border-radius: 4px; padding: 0.3rem 0.6rem; cursor: pointer;
  }
  .pager button:disabled { opacity: 0.4; cursor: not-allowed; }
</style>
