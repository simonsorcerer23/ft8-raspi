<script>
  import { parse, stringify } from 'yaml';
  import { onMount } from 'svelte';
  import { api } from '../lib/api.js';
  import { t } from '../lib/i18n.svelte.js';
  import { RIG_MODELS, rigKnown, rigLabel, rigMaxPowerW, rigSerialHint } from '../lib/rigs.js';
  import SystemUpdateCard from './SystemUpdateCard.svelte';

  // Lizenzklassen — Label fürs Dropdown ($derived: reagiert auf Sprachwechsel).
  const LICENSE_LABELS = $derived({
    A: t('lic.A'),
    E: t('lic.E'),
    N: t('lic.N'),
  });
  // v0.10.0 Hunt-Priority-Tier-Labels (deutsch, kompakt) + Icons.
  // Muss synchron sein mit HUNT_TIERS in backend/statemachine/machine.py.
  const TIER_ICONS = {
    not_bad_reputation: '✋',
    not_his_tx_slot:    '⏱️',
    watchlist:          '👀',
    not_in_pileup:      '🌪️',
    lonely_cq:          '🙋',
    continent_prior:    '🌍',
    marine_psk:      '⚓📡',
    marine:          '⚓',
    tail_end_target: '🎯',
    grayline:        '🌅',
    band_open:       '☀️',
    active_hour:     '⏰',
    buddy_seen:      '🤝',
    new_dxcc_psk:    '🆕📡',
    new_dxcc:        '🆕',
    psk_heard_us:    '📡',
    psk_snr:         '📶📡',
    new_dxcc_band:   '🌐',
    new_grid:        '📍',
    new_grid_band:   '📍🌐',
    not_worked:      '❄️',
    dxcc_rarity:     '⭐',
    snr:             '📶',
  };
  const TIER_LABELS = $derived({
    not_bad_reputation: t('tier.not_bad_reputation'),
    not_his_tx_slot:    t('tier.not_his_tx_slot'),
    watchlist:          t('tier.watchlist'),
    not_in_pileup:      t('tier.not_in_pileup'),
    lonely_cq:          t('tier.lonely_cq'),
    continent_prior:    t('tier.continent_prior'),
    marine_psk:      t('tier.marine_psk'),
    marine:          t('tier.marine'),
    tail_end_target: t('tier.tail_end_target'),
    grayline:        t('tier.grayline'),
    band_open:       t('tier.band_open'),
    active_hour:     t('tier.active_hour'),
    buddy_seen:      t('tier.buddy_seen'),
    new_dxcc_psk:    t('tier.new_dxcc_psk'),
    new_dxcc:        t('tier.new_dxcc'),
    psk_heard_us:    t('tier.psk_heard_us'),
    psk_snr:         t('tier.psk_snr'),
    new_dxcc_band:   t('tier.new_dxcc_band'),
    new_grid:        t('tier.new_grid'),
    new_grid_band:   t('tier.new_grid_band'),
    not_worked:      t('tier.not_worked'),
    dxcc_rarity:     t('tier.dxcc_rarity'),
    snr:             t('tier.snr'),
  });

  let cfg = $state(null);
  let error = $state(null);
  let saving = $state(false);
  let saved = $state(false);
  let yamlMode = $state(false);
  let yamlText = $state('');
  let formBaseline = null;
  let switching = $state(false);
  let detecting = $state(false);
  let detectMsg = $state(null);

  async function detectRig() {
    detecting = true; detectMsg = null;
    try {
      const r = await api.detectRig();
      const cands = r.candidates || [];
      if (cands.length === 0) {
        detectMsg = { kind: 'warn', text: t('cfg.no_rig_found') };
      } else {
        const top = cands[0];
        cfg.rig.model = top.model;
        cfg.rig.serial_device = top.serial_device;
        cfg.rig.max_power_w = null;  // reset override → rig stock max
        const cap = rigMaxPowerW(top.model);
        if (cfg.operator.default_power_w > cap) cfg.operator.default_power_w = cap;
        detectMsg = { kind: 'ok', text: t('cfg.detected', { desc: top.description }) };
      }
    } catch (e) {
      detectMsg = { kind: 'warn', text: t('cfg.detect_failed', { err: e.message }) };
    } finally { detecting = false; }
  }

  // Effective max-power for the slider: explicit override wins over the
  // rig's stock max.
  function powerCap(c) {
    return c?.rig?.max_power_w ?? rigMaxPowerW(c?.rig?.model ?? 'ic705');
  }

  function configToYaml(c) {
    const ind = (n) => ' '.repeat(n);
    // Defensive: Copy-Paste aus Webseiten (z.B. QRZ-Logbook-API-Key)
    // schleppt oft Tabs + Whitespace mit, was den YAML-Parser zerlegt.
    // Plus Sonderzeichen wie : oder # müssen quotiert sein.
    const yq = (v) => {
      if (v == null) return '""';
      const t = String(v).replace(/[\t\r\n]/g, '').trim();
      // YAML-1.1-Magic-Booleans MUESSEN quoted werden sonst werden
      // sie als bool false/true interpretiert (Sebastian-Bug v0.4.4
      // wiedergekehrt v0.6.1: boot_mode: off → bool False → Pydantic-
      // Literal-Error). Liste aus YAML 1.1 spec — alle case-insensitive.
      const yamlMagicBool = /^(y|Y|yes|Yes|YES|n|N|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$/;
      // Quote wenn leer oder Sonderzeichen drin — sonst lassen wir
      // den Default-Stil unangetastet (Lesbarkeit).
      if (t === '' || /[:#&*!|>'"%@`,\[\]\{\}]/.test(t) || yamlMagicBool.test(t)) {
        return `"${t.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
      }
      return t;
    };
    const ylist = (items) => `[${(items ?? []).map(yq).join(', ')}]`;
    let s = '';
    s += `operator:\n`;
    s += `${ind(2)}callsign: ${yq(c.operator.callsign)}\n`;
    s += `${ind(2)}default_locator: ${c.operator.default_locator ? yq(c.operator.default_locator) : 'null'}\n`;
    s += `${ind(2)}default_power_w: ${c.operator.default_power_w}\n`;
    if (c.operator.license_class)
      s += `${ind(2)}license_class: ${c.operator.license_class}\n`;
    if (c.rig) {
      s += `\nrig:\n`;
      s += `${ind(2)}model: ${c.rig.model}\n`;
      s += `${ind(2)}serial_device: ${JSON.stringify(c.rig.serial_device ?? '')}\n`;
      s += `${ind(2)}cat_baud: ${c.rig.cat_baud}\n`;
      // Ausdrueckliches null statt Weglassen: Das Backend behaelt seit
      // 2026-11-14 jeden nicht genannten Wert, ein geleertes Feld muss
      // also als leer ankommen.
      s += `${ind(2)}max_power_w: ${c.rig.max_power_w != null && c.rig.max_power_w !== '' ? c.rig.max_power_w : 'null'}\n`;
      s += `${ind(2)}audio_card_hint: ${JSON.stringify(c.rig.audio_card_hint ?? '')}\n`;
    }
    const yamlLists = {
      bands: (c.bands ?? []).map(b => ({
        ...b,
        freq_khz_ft4: b.freq_khz_ft4 ?? null,
      })),
      antennas: c.antennas ?? [],
    };
    s += '\n' + stringify(yamlLists, { version: '1.1', directives: false });

    s += `\noperating:\n`;
    // Emittiere ALLE Felder die das Backend kennt — sonst füllt
    // Pydantic die fehlenden mit Defaults und überschreibt die
    // Werte des Operators bei jedem Speichern.
    s += `${ind(2)}mode: ${c.operating.mode}\n`;
    s += `${ind(2)}autopilot_enabled: ${c.operating.autopilot_enabled === true}\n`;
    s += `${ind(2)}autopilot_allowed_bands: ${ylist(c.operating.autopilot_allowed_bands)}\n`;
    s += `${ind(2)}autopilot_allowed_modes: ${ylist(c.operating.autopilot_allowed_modes)}\n`;
    s += `${ind(2)}autopilot_window_min: ${c.operating.autopilot_window_min ?? 15}\n`;
    s += `${ind(2)}autopilot_cooldown_min: ${c.operating.autopilot_cooldown_min ?? 20}\n`;
    s += `${ind(2)}autopilot_min_decodes: ${c.operating.autopilot_min_decodes ?? 30}\n`;
    s += `${ind(2)}autopilot_min_attempts: ${c.operating.autopilot_min_attempts ?? 6}\n`;
    s += `${ind(2)}autopilot_ft4_good_completion_pct: ${c.operating.autopilot_ft4_good_completion_pct ?? 12}\n`;
    s += `${ind(2)}autopilot_ft4_fallback_completion_pct: ${c.operating.autopilot_ft4_fallback_completion_pct ?? 8}\n`;
    s += `${ind(2)}autopilot_ft4_probe_min_decodes: ${c.operating.autopilot_ft4_probe_min_decodes ?? 150}\n`;
    s += `${ind(2)}autopilot_ft4_probe_dwell_min: ${c.operating.autopilot_ft4_probe_dwell_min ?? 5}\n`;
    s += `${ind(2)}autopilot_ft4_null_decode_limit: ${c.operating.autopilot_ft4_null_decode_limit ?? 3}\n`;
    s += `${ind(2)}autopilot_ft4_null_probe_threshold: ${c.operating.autopilot_ft4_null_probe_threshold ?? 2}\n`;
    s += `${ind(2)}autopilot_ft4_null_cooldown_min: ${c.operating.autopilot_ft4_null_cooldown_min ?? 120}\n`;
    s += `${ind(2)}autopilot_ft4_null_cooldown_max_min: ${c.operating.autopilot_ft4_null_cooldown_max_min ?? 360}\n`;
    s += `${ind(2)}cq_directed: ${yq(c.operating.cq_directed || '')}\n`;
    s += `${ind(2)}decoder_mode: ${yq(c.operating.decoder_mode || 'standard')}\n`;
    s += `${ind(2)}auto_notch_enabled: ${c.operating.auto_notch_enabled === false ? 'false' : 'true'}\n`;
    s += `${ind(2)}auto_cq_interval_s: ${c.operating.auto_cq_interval_s}\n`;
    s += `${ind(2)}max_ptt_s: ${c.operating.max_ptt_s}\n`;
    s += `${ind(2)}cq_idle_timeout_min: ${c.operating.cq_idle_timeout_min}\n`;
    s += `${ind(2)}swr_max: ${c.operating.swr_max}\n`;
    s += `${ind(2)}alc_max: ${c.operating.alc_max}\n`;
    s += `${ind(2)}audio_gain: ${c.operating.audio_gain}\n`;
    s += `${ind(2)}alc_target_low: ${c.operating.alc_target_low}\n`;
    s += `${ind(2)}alc_target_high: ${c.operating.alc_target_high}\n`;
    s += `${ind(2)}qso_cooldown_min: ${c.operating.qso_cooldown_min}\n`;
    s += `${ind(2)}qso_max_stale_slots: ${c.operating.qso_max_stale_slots}\n`;
    if (c.operating.qso_max_cq_resends !== undefined) s += `${ind(2)}qso_max_cq_resends: ${c.operating.qso_max_cq_resends}\n`;
    s += `${ind(2)}hunt_skip_worked: ${c.operating.hunt_skip_worked}\n`;
    s += `${ind(2)}hunt_dxcc_only: ${c.operating.hunt_dxcc_only}\n`;
    // v0.10.0 Hunt-Priority-Tiers — als YAML-Liste schreiben
    if (c.operating.hunt_priority && c.operating.hunt_priority.length) {
      s += `${ind(2)}hunt_priority:\n`;
      for (const t of c.operating.hunt_priority) {
        s += `${ind(4)}- ${yq(t)}\n`;
      }
    }
    s += `${ind(2)}tail_end_hunter_enabled: ${c.operating.tail_end_hunter_enabled === true}\n`;
    // 2026-09-07 Hunting-Strategie + Rig-Auto-Restore
    s += `${ind(2)}hunt_weak_requires_psk: ${c.operating.hunt_weak_requires_psk !== false}\n`;
    if (c.operating.hunt_weak_snr_db !== undefined) s += `${ind(2)}hunt_weak_snr_db: ${c.operating.hunt_weak_snr_db}\n`;
    s += `${ind(2)}hunt_cq_fallback: ${c.operating.hunt_cq_fallback !== false}\n`;
    if (c.operating.hunt_cq_fallback_after_slots !== undefined) s += `${ind(2)}hunt_cq_fallback_after_slots: ${c.operating.hunt_cq_fallback_after_slots}\n`;
    s += `${ind(2)}hunt_reply_ab_test: ${c.operating.hunt_reply_ab_test !== false}\n`;
    s += `${ind(2)}hunt_continent_gate: ${c.operating.hunt_continent_gate !== false}\n`;
    if (c.operating.hunt_continent_gate_pct !== undefined) s += `${ind(2)}hunt_continent_gate_pct: ${c.operating.hunt_continent_gate_pct}\n`;
    if (c.operating.hunt_cq_fallback_max_cqs !== undefined) s += `${ind(2)}hunt_cq_fallback_max_cqs: ${c.operating.hunt_cq_fallback_max_cqs}\n`;
    if (c.operating.hunt_cq_fallback_pause_min !== undefined) s += `${ind(2)}hunt_cq_fallback_pause_min: ${c.operating.hunt_cq_fallback_pause_min}\n`;
    if (c.operating.hunt_cq_fallback_pause_max_min !== undefined) s += `${ind(2)}hunt_cq_fallback_pause_max_min: ${c.operating.hunt_cq_fallback_pause_max_min}\n`;
    s += `${ind(2)}rig_auto_restore: ${c.operating.rig_auto_restore === true}\n`;
    if (c.operating.dxped_ng3k_push_enabled !== undefined)
      s += `${ind(2)}dxped_ng3k_push_enabled: ${c.operating.dxped_ng3k_push_enabled === true}\n`;
    if (c.operating.dxped_ng3k_push_min_rarity !== undefined)
      s += `${ind(2)}dxped_ng3k_push_min_rarity: ${c.operating.dxped_ng3k_push_min_rarity}\n`;
    s += `${ind(2)}psk_reciprocity_enabled: ${c.operating.psk_reciprocity_enabled === true}\n`;
    s += `${ind(2)}psk_reciprocity_refresh_s: ${c.operating.psk_reciprocity_refresh_s ?? 600}\n`;
    // YAML 1.1: "off"/"on"/"yes"/"no" sind Boolean-Keywords → ohne
    // Quotes wird "off" als False geparst, Pydantic Literal-Check
    // schlaegt fehl. Sebastian-Bug 2026-05-24 nach Mode-Switch im UI.
    s += `${ind(2)}boot_mode: ${yq(c.operating.boot_mode || 'off')}\n`;
    s += `${ind(2)}mode_watchdog_min: ${c.operating.mode_watchdog_min}\n`;
    s += `${ind(2)}public_hostname: ${yq(c.operating.public_hostname || 'ft8')}\n`;
    s += `\nintegrations:\n`;
    s += `${ind(2)}qrz:\n`;
    s += `${ind(4)}enabled: ${c.integrations.qrz.enabled}\n`;
    if (c.integrations.qrz.user) s += `${ind(4)}user: ${yq(c.integrations.qrz.user)}\n`;
    if (c.integrations.qrz.password) s += `${ind(4)}password: ${yq(c.integrations.qrz.password)}\n`;
    if (c.integrations.qrz.logbook_api_key) s += `${ind(4)}logbook_api_key: ${yq(c.integrations.qrz.logbook_api_key)}\n`;
    s += `${ind(4)}logbook_auto_upload: ${c.integrations.qrz.logbook_auto_upload}\n`;
    s += `${ind(2)}hamqth:\n${ind(4)}enabled: ${c.integrations.hamqth.enabled}\n`;
    s += `${ind(2)}psk_reporter:\n`;
    s += `${ind(4)}enabled: ${c.integrations.psk_reporter.enabled}\n`;
    s += `${ind(4)}upload_decodes: ${c.integrations.psk_reporter.upload_decodes}\n`;
    if (c.integrations.psk_reporter.contact_email)
      s += `${ind(4)}contact_email: ${yq(c.integrations.psk_reporter.contact_email)}\n`;
    s += `${ind(2)}hamqsl:\n${ind(4)}enabled: ${c.integrations.hamqsl.enabled}\n`;
    s += `${ind(2)}blitzortung:\n`;
    s += `${ind(4)}enabled: ${c.integrations.blitzortung.enabled}\n`;
    s += `${ind(4)}alarm_radius_km: ${c.integrations.blitzortung.alarm_radius_km}\n`;
    s += `${ind(2)}ntfy:\n${ind(4)}enabled: ${c.integrations.ntfy.enabled}\n`;
    if (c.integrations.ntfy.topic) s += `${ind(4)}topic: ${yq(c.integrations.ntfy.topic)}\n`;
    if (c.integrations.dx_cluster) {
      s += `${ind(2)}dx_cluster:\n`;
      s += `${ind(4)}enabled: ${c.integrations.dx_cluster.enabled}\n`;
      s += `${ind(4)}host: ${yq(c.integrations.dx_cluster.host)}\n`;
      s += `${ind(4)}port: ${c.integrations.dx_cluster.port}\n`;
    }
    if (c.network && c.network.ap_fallback) {
      s += `\nnetwork:\n`;
      s += `${ind(2)}ap_fallback:\n`;
      s += `${ind(4)}ssid: ${yq(c.network.ap_fallback.ssid)}\n`;
      s += `${ind(4)}psk: ${yq(c.network.ap_fallback.psk)}\n`;
    }
    // ui.language / ui.theme werden nicht mehr im Frontend exponiert,
    // aber der Backend-Schema-Default hält die Felder noch — wir lassen
    // sie hier weg, das Backend füllt mit Default auf.
    return s;
  }

  onMount(async () => {
    try { cfg = await api.config(); }
    catch (e) { error = e.message; }
  });

  const parseConfigYaml = text => parse(text, { version: '1.1' }) ?? {};

  // Form edits overlay only the fields changed since the YAML preview.
  function overlayForm(draft, previous, current) {
    if (JSON.stringify(previous) === JSON.stringify(current)) return draft;
    if (previous == null || current == null) return current;
    if (Array.isArray(current)) {
      if (!Array.isArray(previous) || !Array.isArray(draft)
          || !current.every(x => typeof x?.name === 'string')) return current;
      return current.map(item => {
        const old = previous.find(x => x.name === item.name);
        const raw = draft.find(x => x.name === item.name);
        return raw && old ? overlayForm(raw, old, item) : item;
      });
    }
    if (typeof current !== 'object' || typeof previous !== 'object') return current;
    const entries = Object.entries(current)
      .filter(([key, value]) => JSON.stringify(previous[key]) !== JSON.stringify(value))
      .map(([key, value]) => [key, overlayForm(draft?.[key], previous[key], value)]);
    return { ...draft, ...Object.fromEntries(entries) };
  }

  function yamlWithFormEdits() {
    const form = configToYaml(cfg);
    if (!formBaseline) return form;
    const current = parseConfigYaml(form);
    if (JSON.stringify(current) === JSON.stringify(formBaseline)) return yamlText;
    const draft = overlayForm(parseConfigYaml(yamlText), formBaseline, current);
    return stringify(draft, { version: '1.1', directives: false });
  }

  async function switchView(event) {
    const target = event.currentTarget.checked;
    event.currentTarget.checked = yamlMode;
    switching = true; error = null;
    try {
      if (target) {
        yamlText = yamlWithFormEdits();
      } else {
        const validated = await api.previewConfig(yamlText);
        formBaseline = parseConfigYaml(configToYaml(validated));
        cfg = validated;
      }
      yamlMode = target;
    } catch (e) { error = e.message; }
    finally { switching = false; }
  }

  async function save() {
    saving = true; error = null; saved = false;
    try {
      const yaml = yamlMode ? yamlText : yamlWithFormEdits();
      const r = await api.saveConfig(yaml);
      cfg = r;
      formBaseline = null;
      yamlText = configToYaml(cfg);
      saved = true;
      setTimeout(() => { saved = false; }, 3000);
    } catch (e) { error = e.message; }
    finally { saving = false; }
  }

  // Standard-FT4-Dial-Frequenzen pro Band (Mirror der backend
  // FT4_DEFAULT_DIALS-Tabelle). Wird im Placeholder + als Default
  // beim Hinzufuegen neuer Baender genutzt. Quelle: WSJT-X / IARU.
  const FT4_DEFAULT_DIALS = {
    '160m':   1840, '80m':   3575, '60m':    5357, '40m':    7047,
    '30m':   10140, '20m':  14080, '17m':   18104, '15m':   21140,
    '12m':   24919, '10m':  28180, '6m':    50318, '2m':   144170,
  };
  // FT8-Standard-Dial-Frequenzen analog — fuer addBand-Default.
  // 70cm fehlt in FT4_DEFAULT_DIALS bewusst: dafuer gibt es keinen
  // etablierten FT4-Dial, ein geratener Wert waere eine Fehlabstimmung.
  const FT8_DEFAULT_DIALS = {
    '160m':   1840, '80m':   3573, '60m':    5357, '40m':    7074,
    '30m':   10136, '20m':  14074, '17m':   18100, '15m':   21074,
    '12m':   24915, '10m':  28074, '6m':    50313, '2m':   144174,
    '70cm': 432174,
  };

  const availableBand = $derived(
    Object.keys(FT8_DEFAULT_DIALS).find(name => !cfg?.bands?.some(b => b.name === name))
  );
  function addBand() {
    const name = availableBand;
    if (!name) return;
    cfg.bands = [...(cfg.bands || []),
                 { name, freq_khz: FT8_DEFAULT_DIALS[name], freq_khz_ft4: FT4_DEFAULT_DIALS[name] ?? null }];
  }
  function removeBand(i) { cfg.bands = cfg.bands.filter((_, j) => j !== i); }

  function addAntenna() {
    cfg.antennas = [...(cfg.antennas || []), { name: 'new', bands: ['20m'], auto_band_switch: false }];
  }
  function removeAntenna(i) { cfg.antennas = cfg.antennas.filter((_, j) => j !== i); }

  function toggleAutopilotBand(name, enabled) {
    const list = [...(cfg.operating.autopilot_allowed_bands ?? [])];
    cfg.operating.autopilot_allowed_bands = enabled
      ? (list.includes(name) ? list : [...list, name])
      : list.filter(x => x !== name);
  }

  function toggleAutopilotMode(mode, enabled) {
    const list = [...(cfg.operating.autopilot_allowed_modes ?? [])];
    cfg.operating.autopilot_allowed_modes = enabled
      ? (list.includes(mode) ? list : [...list, mode])
      : list.filter(x => x !== mode);
  }

  // v0.10.0 Hunt-Priority-Tiers: Sortier-Logik
  function moveTier(idx, delta) {
    const list = [...(cfg.operating.hunt_priority ?? [])];
    const newIdx = idx + delta;
    if (newIdx < 0 || newIdx >= list.length) return;
    [list[idx], list[newIdx]] = [list[newIdx], list[idx]];
    cfg.operating.hunt_priority = list;
  }

  // Drag&Drop für die Tier-Liste
  let _tierDragFrom = null;
  function onTierDragStart(e, idx) {
    _tierDragFrom = idx;
    e.dataTransfer.effectAllowed = 'move';
  }
  function onTierDrop(e, idx) {
    e.preventDefault();
    if (_tierDragFrom === null || _tierDragFrom === idx) return;
    const list = [...(cfg.operating.hunt_priority ?? [])];
    const [moved] = list.splice(_tierDragFrom, 1);
    list.splice(idx, 0, moved);
    cfg.operating.hunt_priority = list;
    _tierDragFrom = null;
  }
</script>

<div class="wrap">
  <header>
    <h2>{t('cfg.title')}</h2>
    <label class="mode-toggle">
      <input type="checkbox" checked={yamlMode} onchange={switchView} disabled={!cfg || switching || saving}/>
      <span>{t('cfg.yaml_mode')}</span>
    </label>
  </header>

  <!-- System-Update-Card: lädt asynchron, blockiert nichts, ist auch
       sichtbar wenn die Konfig selbst noch nicht geladen ist oder
       fehlschlägt — Self-Update soll dann gerade nutzbar bleiben. -->
  <SystemUpdateCard />

  {#if !cfg && !error}
    <p class="empty">{t('cfg.loading')}</p>
  {:else if cfg}
    {#if yamlMode}
      <textarea bind:value={yamlText} spellcheck="false"></textarea>
    {:else}
      <!-- Operator -->
      <section>
        <h3>{t('cfg.operator')}</h3>
        <div class="grid">
          <label>
            <span>{t('cfg.callsign')}</span>
            <input type="text" bind:value={cfg.operator.callsign}
                   style="text-transform: uppercase; font-family: ui-monospace, monospace"/>
          </label>
          <label>
            <span>{t('cfg.locator')}</span>
            <input type="text" bind:value={cfg.operator.default_locator}
                   placeholder="JN58td" maxlength="6"
                   style="font-family: ui-monospace, monospace"/>
          </label>
          <label>
            <span>{t('cfg.tx_power', { max: powerCap(cfg) })}</span>
            <input type="number" bind:value={cfg.operator.default_power_w}
                   min="1" max={powerCap(cfg)}/>
          </label>
          <label>
            <span>{t('cfg.license')}</span>
            <select bind:value={cfg.operator.license_class}>
              {#each Object.entries(LICENSE_LABELS) as [id, label]}
                <option value={id}>{label}</option>
              {/each}
            </select>
          </label>
        </div>
      </section>

      <!-- Rig -->
      {#if cfg.rig}
      <section>
        <h3>{t('cfg.rig_section')}
          <button class="add" onclick={detectRig} disabled={detecting}>
            {detecting ? '🔍…' : t('cfg.auto_detect')}
          </button>
          {#if detectMsg}
            <small style:color={detectMsg.kind === 'ok' ? 'var(--ok)' : 'var(--danger)'}
                   style="font-size: 0.75rem; margin-left: 0.5rem;">
              {detectMsg.text}
            </small>
          {/if}
        </h3>
        <div class="grid">
          <label>
            <span>{t('cfg.model')}</span>
            <select bind:value={cfg.rig.model} onchange={() => {
              // Snap default_power_w into the new rig's max when switching.
              const cap = rigMaxPowerW(cfg.rig.model);
              if (cfg.operator.default_power_w > cap) cfg.operator.default_power_w = cap;
              // Clear an explicit override so the rig's stock max kicks in.
              cfg.rig.max_power_w = null;
              // Suggest a sensible default serial-by-id for known rigs.
              const hint = rigSerialHint(cfg.rig.model);
              if (hint) cfg.rig.serial_device = hint;
            }}>
              {#each RIG_MODELS as id}
                <option value={id}>{rigLabel(id)}</option>
              {/each}
              {#if !rigKnown(cfg.rig.model)}
                <option value={cfg.rig.model}>{rigLabel(cfg.rig.model)}</option>
              {/if}
            </select>
          </label>
          <label>
            <span>{t('cfg.cat_device')}</span>
            <input type="text" bind:value={cfg.rig.serial_device}
                   style="font-family: ui-monospace, monospace; font-size: 0.78rem"/>
          </label>
          <label>
            <span>{t('cfg.cat_baud')}</span>
            <select bind:value={cfg.rig.cat_baud}>
              <option value={4800}>4800</option>
              <option value={9600}>9600</option>
              <option value={19200}>19200</option>
              <option value={38400}>38400</option>
              <option value={57600}>57600</option>
              <option value={115200}>115200</option>
            </select>
          </label>
          <label>
            <span>{t('cfg.max_power_override')}</span>
            <input type="number" placeholder={String(rigMaxPowerW(cfg.rig.model))}
                   bind:value={cfg.rig.max_power_w} min="1" max="200"/>
          </label>
        </div>
      </section>
      {/if}

      <!-- Bänder (definieren erst die Frequenzen) -->
      <section>
        <h3>{t('cfg.bands')}<button class="add" onclick={addBand} disabled={!availableBand}>{t('cfg.add_band')}</button></h3>
        {#each cfg.bands as b, i}
          {@const ft4Default = FT4_DEFAULT_DIALS[b.name]}
          <!-- FT8-Reihe (immer vorhanden) -->
          <div class="row band-row">
            <input type="text" bind:value={b.name} placeholder="20m"
                   class="band-name"/>
            <span class="mode-badge ft8">FT8</span>
            <input type="number" bind:value={b.freq_khz} placeholder="14074" min="1800"
                   class="band-freq"/>
            <button class="rm" onclick={() => removeBand(i)}
                    title={t('cfg.remove_band_title')}>×</button>
          </div>
          <!-- FT4-Reihe (gleicher Band-Index, b.freq_khz_ft4) -->
          {#if b.ft4_enabled !== false}
            <div class="row band-row band-row-ft4">
              <span class="band-name-mirror">↪ {b.name}</span>
              <span class="mode-badge ft4">FT4</span>
              <input type="number" bind:value={b.freq_khz_ft4}
                     placeholder={ft4Default ?? b.freq_khz} min="1800"
                     class="band-freq"/>
              <button class="rm-ft4"
                      onclick={() => { b.ft4_enabled = false; }}
                      title={t('cfg.remove_ft4_title')}>×&nbsp;FT4</button>
            </div>
          {:else}
            <div class="row band-row band-row-ft4-add">
              <span class="band-name-mirror">↪ {b.name}</span>
              <button class="add-ft4"
                      onclick={() => { b.ft4_enabled = true; }}>
                {t('cfg.enable_ft4', { band: b.name })}
              </button>
            </div>
          {/if}
        {/each}
      </section>

      <!-- Antennen (verweisen auf Bänder die sie abdecken) -->
      <section>
        <h3>{t('cfg.antennas')}<button class="add" onclick={addAntenna}>{t('cfg.add_antenna')}</button></h3>
        {#each cfg.antennas as a, i}
          <div class="ant-row">
            <input type="text" bind:value={a.name} placeholder="endfed_2040"
                   class="ant-name"/>
            <div class="band-chips">
              {#each cfg.bands as b}
                <label class="chip">
                  <input type="checkbox"
                         checked={a.bands.includes(b.name)}
                         onchange={(e) => {
                           if (e.target.checked) {
                             if (!a.bands.includes(b.name)) a.bands = [...a.bands, b.name];
                           } else {
                             a.bands = a.bands.filter(x => x !== b.name);
                           }
                         }}/>
                  <span>{b.name}</span>
                </label>
              {/each}
            </div>
            <label class="chip ant-auto" title={t('cfg.antenna_auto_band_switch')}>
              <input type="checkbox" bind:checked={a.auto_band_switch}/>
              <span>{t('cfg.antenna_auto_band_switch_short')}</span>
            </label>
            <button class="rm" onclick={() => removeAntenna(i)}>×</button>
          </div>
        {/each}
      </section>

      <!-- Operating -->
      <section>
        <h3>{t('cfg.operating')}</h3>

        <h5 class="subgroup">{t('cfg.slot_decoder')}</h5>
        <div class="grid slot-decoder-grid">
          <label class="field"><span>{t('cfg.mode')}</span>
            <select bind:value={cfg.operating.mode}>
              <option value="FT8">{t('cfg.mode_ft8')}</option>
              <option value="FT4">{t('cfg.mode_ft4')}</option>
            </select>
          </label>
          <label class="field"><span>{t('cfg.decoder_mode')}</span>
            <select bind:value={cfg.operating.decoder_mode}>
              <option value="standard">{t('cfg.dec_standard')}</option>
              <option value="deep">{t('cfg.dec_deep')}</option>
              <option value="multi">{t('cfg.dec_multi')}</option>
              <option value="extreme">{t('cfg.dec_extreme')}</option>
            </select>
          </label>
          <label class="field toggle-field">
            <span>{t('cfg.auto_notch')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.auto_notch_enabled}
                    onclick={() => cfg.operating.auto_notch_enabled = !cfg.operating.auto_notch_enabled}
                    aria-pressed={cfg.operating.auto_notch_enabled}>
              <span class="toggle-knob"></span>
            </button>
          </label>
        </div>

        <h5 class="subgroup">{t('cfg.autopilot')}</h5>
        <div class="grid">
          <label class="field toggle-field">
            <span>{t('cfg.autopilot_active')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.autopilot_enabled}
                    onclick={() => cfg.operating.autopilot_enabled = !cfg.operating.autopilot_enabled}
                    aria-label={t('cfg.autopilot_active')}
                    aria-pressed={cfg.operating.autopilot_enabled}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field"><span>{t('cfg.autopilot_window')}<small>(min)</small></span>
            <input type="number" bind:value={cfg.operating.autopilot_window_min} min="5" max="120"/>
          </label>
          <label class="field"><span>{t('cfg.autopilot_cooldown')}<small>(min)</small></span>
            <input type="number" bind:value={cfg.operating.autopilot_cooldown_min} min="5" max="240"/>
          </label>
          <label class="field"><span>{t('cfg.autopilot_min_decodes')}</span>
            <input type="number" bind:value={cfg.operating.autopilot_min_decodes} min="0" max="2000"/>
          </label>
          <label class="field"><span>{t('cfg.autopilot_ft4_probe_dwell')}<small>(min)</small></span>
            <input type="number" bind:value={cfg.operating.autopilot_ft4_probe_dwell_min} min="1" max="60"/>
          </label>
          <label class="field"><span>{t('cfg.autopilot_ft4_max_pause')}<small>(min)</small></span>
            <input type="number" bind:value={cfg.operating.autopilot_ft4_null_cooldown_max_min} min="5" max="1440"/>
          </label>
        </div>
        <div class="autopilot-pickers">
          <div class="autopilot-picker">
            <span class="picker-title">{t('cfg.autopilot_bands')}</span>
            <div class="band-chips">
              {#each (cfg.bands ?? []) as b}
                <label class="chip">
                  <input type="checkbox"
                         checked={(cfg.operating.autopilot_allowed_bands ?? []).includes(b.name)}
                         onchange={(e) => toggleAutopilotBand(b.name, e.target.checked)}/>
                  <span>{b.name}</span>
                </label>
              {/each}
            </div>
          </div>
          <div class="autopilot-picker">
            <span class="picker-title">{t('cfg.autopilot_modes')}</span>
            <div class="band-chips">
              {#each ['FT8', 'FT4'] as mode}
                <label class="chip">
                  <input type="checkbox"
                         checked={(cfg.operating.autopilot_allowed_modes ?? []).includes(mode)}
                         onchange={(e) => toggleAutopilotMode(mode, e.target.checked)}/>
                  <span>{mode}</span>
                </label>
              {/each}
            </div>
          </div>
        </div>

        <h5 class="subgroup">{t('cfg.safety_limits')}</h5>
        <div class="grid">
          <label class="field"><span>{t('cfg.max_ptt')}<small>(s)</small></span>
            <input type="number" bind:value={cfg.operating.max_ptt_s} min="15" max="60"/>
          </label>
          <label class="field"><span>{t('cfg.max_swr')}</span>
            <input type="number" step="0.1" bind:value={cfg.operating.swr_max} min="1" max="5"/>
          </label>
        </div>

        <h5 class="subgroup">{t('cfg.qso_behavior')}</h5>
        <div class="grid">
          <label class="field"><span>{t('cfg.qso_cooldown')}<small>{t('cfg.unit_min_band')}</small></span>
            <input type="number" min="0" max="1440"
                   bind:value={cfg.operating.qso_cooldown_min}/>
          </label>
          <label class="field"><span>{t('cfg.qso_patience')}<small>(Slots)</small></span>
            <input type="number" min="2" max="20"
                   bind:value={cfg.operating.qso_max_stale_slots}/>
          </label>
        </div>

        <h4>{t('cfg.hunt_priority_title')}</h4>
        <div class="hunt-tier-list">
          {#each (cfg.operating.hunt_priority ?? []) as tier, idx (tier)}
            <div class="hunt-tier-row"
                 draggable="true"
                 ondragstart={(e) => onTierDragStart(e, idx)}
                 ondragover={(e) => e.preventDefault()}
                 ondrop={(e) => onTierDrop(e, idx)}>
              <span class="drag-handle" title={t('cfg.drag_title')}>☰</span>
              <span class="tier-rank">#{idx + 1}</span>
              <span class="tier-icon">{TIER_ICONS[tier] ?? '•'}</span>
              <span class="tier-label">{TIER_LABELS[tier] ?? tier}</span>
              <button type="button" class="tier-btn" title={t('cfg.up')}
                      disabled={idx === 0}
                      onclick={() => moveTier(idx, -1)}>▲</button>
              <button type="button" class="tier-btn" title={t('cfg.down')}
                      disabled={idx === (cfg.operating.hunt_priority?.length ?? 0) - 1}
                      onclick={() => moveTier(idx, +1)}>▼</button>
            </div>
          {/each}
        </div>
        <h5 class="subgroup">{t('cfg.tail_end_hunter')}</h5>
        <div class="grid">
          <label class="field toggle-field">
            <span>{t('cfg.tailend_active')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.tail_end_hunter_enabled}
                    onclick={() => cfg.operating.tail_end_hunter_enabled = !cfg.operating.tail_end_hunter_enabled}
                    aria-pressed={cfg.operating.tail_end_hunter_enabled}>
              <span class="toggle-knob"></span>
            </button>
          </label>
        </div>
        <h5 class="subgroup">{t('cfg.hunt_strategy')}</h5>
        <div class="grid">
          <label class="field toggle-field">
            <span>{t('cfg.hunt_weak_gate')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.hunt_weak_requires_psk}
                    onclick={() => cfg.operating.hunt_weak_requires_psk = !cfg.operating.hunt_weak_requires_psk}
                    aria-pressed={cfg.operating.hunt_weak_requires_psk}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field toggle-field">
            <span>{t('cfg.hunt_cq_fallback')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.hunt_cq_fallback}
                    onclick={() => cfg.operating.hunt_cq_fallback = !cfg.operating.hunt_cq_fallback}
                    aria-pressed={cfg.operating.hunt_cq_fallback}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field toggle-field">
            <span>{t('cfg.hunt_reply_ab')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.hunt_reply_ab_test}
                    onclick={() => cfg.operating.hunt_reply_ab_test = !cfg.operating.hunt_reply_ab_test}
                    aria-pressed={cfg.operating.hunt_reply_ab_test}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field toggle-field">
            <span>{t('cfg.hunt_continent_gate')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.hunt_continent_gate}
                    onclick={() => cfg.operating.hunt_continent_gate = !cfg.operating.hunt_continent_gate}
                    aria-pressed={cfg.operating.hunt_continent_gate}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field toggle-field">
            <span>{t('cfg.rig_auto_restore')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.rig_auto_restore}
                    onclick={() => cfg.operating.rig_auto_restore = !cfg.operating.rig_auto_restore}
                    aria-pressed={cfg.operating.rig_auto_restore}>
              <span class="toggle-knob"></span>
            </button>
          </label>
        </div>
        <h5 class="subgroup">{t('cfg.dxped_pushes')}</h5>
        <div class="grid">
          <label class="field toggle-field">
            <span>{t('cfg.push_on_decode')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.dxped_ng3k_push_enabled}
                    onclick={() => cfg.operating.dxped_ng3k_push_enabled = !cfg.operating.dxped_ng3k_push_enabled}
                    aria-pressed={cfg.operating.dxped_ng3k_push_enabled}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field">
            <span>{t('cfg.rarity_threshold')}<small>(0–100)</small></span>
            <input type="number" min="0" max="100" step="5"
                   bind:value={cfg.operating.dxped_ng3k_push_min_rarity}/>
          </label>
        </div>
        <h5 class="subgroup">{t('cfg.psk_recip')}</h5>
        <div class="grid">
          <label class="field toggle-field">
            <span>{t('cfg.psk_recip_active')}</span>
            <button type="button" class="toggle"
                    class:on={cfg.operating.psk_reciprocity_enabled}
                    onclick={() => cfg.operating.psk_reciprocity_enabled = !cfg.operating.psk_reciprocity_enabled}
                    aria-pressed={cfg.operating.psk_reciprocity_enabled}>
              <span class="toggle-knob"></span>
            </button>
          </label>
          <label class="field">
            <span>{t('cfg.refresh_interval')}<small>(s)</small></span>
            <input type="number" min="120" max="3600"
                   bind:value={cfg.operating.psk_reciprocity_refresh_s}/>
          </label>
        </div>

        <h4>{t('cfg.auto_alc')}</h4>
        <div class="grid grid-bottom">
          <label><span>{t('cfg.start_gain')}<small>(0.0–1.0)</small></span>
            <input type="number" step="0.05" min="0.1" max="1.0"
                   bind:value={cfg.operating.audio_gain}/>
          </label>
        </div>
      </section>

      <!-- Integrations -->
      <section>
        <h3>{t('cfg.online_services')}</h3>
        <div class="grid integration-toggles">
          <label class="check">
            <input type="checkbox" bind:checked={cfg.integrations.qrz.enabled}/>
            <span>{t('cfg.qrz_com')}</span>
          </label>
          <label class="check">
            <input type="checkbox" bind:checked={cfg.integrations.hamqth.enabled}/>
            <span>{t('cfg.hamqth')}</span>
          </label>
          <label class="check">
            <input type="checkbox" bind:checked={cfg.integrations.psk_reporter.enabled}/>
            <span>{t('cfg.psk_reporter')}</span>
          </label>
          <label class="check">
            <input type="checkbox" bind:checked={cfg.integrations.psk_reporter.upload_decodes}/>
            <span>{t('cfg.upload_decodes')}</span>
          </label>
          <label class="check">
            <input type="checkbox" bind:checked={cfg.integrations.hamqsl.enabled}/>
            <span>{t('cfg.hamqsl_solar')}</span>
          </label>
          {#if cfg.integrations.dx_cluster}
            <label class="check">
              <input type="checkbox" bind:checked={cfg.integrations.dx_cluster.enabled}/>
              <span>{t('cfg.dxcluster')}</span>
            </label>
          {/if}
        </div>

        <h4>{t('cfg.blitzortung')}</h4>
        <div class="grid two-col">
          <label class="check">
            <input type="checkbox" bind:checked={cfg.integrations.blitzortung.enabled}/>
            <span>{t('cfg.lightning_active')}</span>
          </label>
          {#if cfg.integrations.blitzortung.enabled}
            <label><span>{t('cfg.alarm_radius')}<small>(km)</small></span>
              <input type="number" min="1" max="500"
                     bind:value={cfg.integrations.blitzortung.alarm_radius_km}/>
            </label>
          {/if}
        </div>

        {#if cfg.integrations.qrz.enabled}
          <h4>{t('cfg.qrz_credentials')}</h4>
          <div class="grid">
            <label><span>{t('cfg.qrz_user')}</span>
              <input type="text" bind:value={cfg.integrations.qrz.user}/>
            </label>
            <label><span>{t('cfg.qrz_password')}</span>
              <input type="password" bind:value={cfg.integrations.qrz.password}/>
            </label>
            <label><span>{t('cfg.qrz_api_key')}</span>
              <input type="password"
                     bind:value={cfg.integrations.qrz.logbook_api_key}
                     placeholder={t('cfg.qrz_api_key_ph')}/>
            </label>
          </div>
          <label class="check">
            <input type="checkbox"
                   bind:checked={cfg.integrations.qrz.logbook_auto_upload}/>
            <span>{t('cfg.qso_autoupload')}</span>
          </label>
        {/if}

        <h4>{t('cfg.push_notif')}</h4>
        <label class="check">
          <input type="checkbox" bind:checked={cfg.integrations.ntfy.enabled}/>
          <span>{t('cfg.push_notif_active')}</span>
        </label>
        {#if cfg.integrations.ntfy.enabled}
          <div class="grid">
            <label><span>{t('cfg.ntfy_topic')}</span>
              <input type="text" bind:value={cfg.integrations.ntfy.topic}
                     placeholder="ft8-hochgericht-xyz"/>
            </label>
          </div>
        {/if}
      </section>

      <!-- Netzwerk-Fallback ist auf die WLAN-Seite umgezogen
           (sinnvoll gebündelt mit den anderen Netzwerk-Settings).
           Sprache + Theme entfernt: die Dropdowns hatten keine
           Implementierung dahinter, UI ist hartkodiert deutsch/dark.
           Wenn wir mal i18n und Light-Mode bauen, kommen sie zurück. -->
    {/if}

    <div class="actions">
      <button class="primary" onclick={save} disabled={saving || switching}>
        {saving ? t('cfg.saving') : t('cfg.save')}
      </button>
      {#if saved}<span class="status ok">{t('cfg.saved')}</span>{/if}
      {#if error}<span class="status err">⚠ {error}</span>{/if}
    </div>
  {/if}
</div>

<style>
  .wrap { background: var(--panel); border-radius: 8px; padding: 0.8rem; }
  header { display: flex; justify-content: space-between; align-items: center;
           margin-bottom: 0.7rem; }
  h2 { margin: 0; color: var(--accent); font-size: 1rem; }
  h3 { margin: 1rem 0 0.4rem; color: var(--accent); font-size: 0.9rem;
       display: flex; align-items: center; gap: 0.7rem; }
  section {
    margin-bottom: 0.4rem; padding: 0.6rem;
    background: rgba(15,23,42,0.4); border-radius: 6px;
  }
  .grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr));
    gap: 0.5rem;
  }
  .slot-decoder-grid {
    grid-template-columns:
      minmax(12rem, 1.1fr)
      minmax(14rem, 1.3fr)
      minmax(10rem, 0.8fr);
  }
  /* Variante fuer Reihen mit ungleich langen Labels — Inputs unten
     bündig statt Top-Aligned. So sitzen die Eingabefelder auf
     gleicher Höhe egal ob das Label 1- oder 2-zeilig umbricht.
     Sebastian-Hinweis 2026-05-27 zu Auto-ALC-Block. */
  .grid-bottom { align-items: end; }
  /* 2-Spalten-Override mit ALIGN-end damit Blitzortung-Toggle + Radius-
     Eingabe nebeneinander auf gleicher Hoehe sitzen. */
  .grid.two-col {
    grid-template-columns: 1fr 1fr;
    align-items: end;
  }
  /* Online-Dienste-Toggles: ueberschreibt minmax 11rem auf 14rem damit
     drei Toggles pro Reihe statt vier eng zusammengequetscht — auf
     Desktop-Width entsteht eine 3x2-Matrix mit Platz zwischen den
     Spalten. Sebastian-Feedback 2026-05-27. */
  .integration-toggles {
    grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
    column-gap: 1rem;
    row-gap: 0.6rem;
  }
  label { display: flex; flex-direction: column; gap: 0.2rem;
          font-size: 0.85rem; color: #cbd5e1; }
  label.check { flex-direction: row; align-items: center; gap: 0.4rem; }
  label span { color: #94a3b8; font-size: 0.75rem; text-transform: uppercase;
               letter-spacing: 0.05em; }
  label span small { text-transform: none; font-size: 0.9em; color: #64748b;
                     font-weight: 400; margin-left: 0.3em; letter-spacing: 0; }
  input[type=text], input[type=number], input[type=password], select {
    background: #0b1220; color: var(--fg); border: 1px solid #334155;
    border-radius: 4px; padding: 0.35rem 0.5rem; font-size: 0.9rem;
    min-width: 0;
    box-sizing: border-box;
  }
  .row { display: flex; gap: 0.4rem; margin-bottom: 0.3rem; align-items: center; }
  .row input { flex: 1; min-width: 4rem; }
  .add {
    background: transparent; color: var(--accent); border: 1px solid var(--accent);
    border-radius: 4px; padding: 0.15rem 0.5rem; font-size: 0.75rem; cursor: pointer;
  }
  .rm {
    background: transparent; color: var(--danger); border: 1px solid #334155;
    border-radius: 4px; width: 1.8rem; cursor: pointer; font-size: 1.1rem;
  }
  /* Bänder-Tabelle: 2 Rows pro physisches Band (FT8 + FT4). Sebastian
     v0.4.4 — vorher 2 Frequenz-Spalten, jetzt vertikal mit Mode-Badge. */
  .band-row { align-items: center; }
  .band-name { max-width: 5rem; flex: 0 0 5rem; }
  .band-name-mirror {
    max-width: 5rem; flex: 0 0 5rem;
    color: #64748b; font-size: 0.85rem; padding-left: 0.4rem;
    font-family: ui-monospace, monospace;
  }
  .band-freq { flex: 1; }
  .mode-badge {
    flex: 0 0 3.5rem; text-align: center;
    padding: 0.1rem 0.4rem; border-radius: 4px;
    font-size: 0.7rem; font-weight: 700; font-family: ui-monospace, monospace;
    border: 1px solid;
  }
  .mode-badge.ft8 {
    color: var(--accent); border-color: rgba(56,189,248,0.4);
    background: rgba(56,189,248,0.08);
  }
  .mode-badge.ft4 {
    color: #fb923c; border-color: rgba(251,146,60,0.4);
    background: rgba(251,146,60,0.10);
  }
  .band-row-ft4 { opacity: 0.85; margin-bottom: 0.6rem; }
  .band-row-ft4-add { opacity: 0.7; margin-bottom: 0.6rem; }
  .rm-ft4 {
    background: transparent; color: #64748b; border: 1px solid #334155;
    border-radius: 4px; padding: 0.1rem 0.4rem; cursor: pointer; font-size: 0.7rem;
  }
  .rm-ft4:hover { color: var(--danger); border-color: var(--danger); }
  .add-ft4 {
    background: transparent; color: #fb923c;
    border: 1px dashed rgba(251,146,60,0.4); border-radius: 4px;
    padding: 0.1rem 0.6rem; font-size: 0.75rem; cursor: pointer; flex: 1;
  }
  .add-ft4:hover { background: rgba(251,146,60,0.08); }
  /* Antennen-Block: Name + Band-Chips + Remove-Button */
  .ant-row {
    display: flex; gap: 0.5rem; align-items: flex-start;
    padding: 0.5rem 0; flex-wrap: wrap;
  }
  .ant-name { min-width: 9rem; }
  .band-chips {
    display: flex; flex-wrap: wrap; gap: 0.3rem;
    flex: 1; min-width: 14rem;
  }
  .autopilot-pickers {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
    gap: 0.6rem; margin-top: 0.6rem;
  }
  .autopilot-picker {
    display: flex; flex-direction: column; gap: 0.35rem;
    min-width: 0;
  }
  .autopilot-picker .band-chips {
    min-width: 0;
    width: 100%;
    flex: initial;
  }
  .picker-title {
    color: #94a3b8; font-size: 0.75rem; text-transform: uppercase;
    letter-spacing: 0.05em;
  }
  .chip {
    display: inline-flex; align-items: center; gap: 0.25rem;
    background: rgba(15,23,42,0.6); border: 1px solid #334155;
    border-radius: 999px; padding: 0.15rem 0.55rem;
    font-size: 0.8rem; font-family: ui-monospace, monospace;
    cursor: pointer; user-select: none;
    min-width: 0;
  }
  .chip input { margin: 0; cursor: pointer; }
  .chip:has(input:checked) {
    background: rgba(56,189,248,0.15); border-color: var(--accent);
    color: var(--accent);
  }
  .hint {
    color: #94a3b8; font-size: 0.85rem; margin: 0 0 0.5rem;
  }
  textarea {
    width: 100%; min-height: 22rem; resize: vertical;
    background: #0b1220; color: var(--fg); border: 1px solid #334155;
    border-radius: 6px; padding: 0.7rem;
    font-family: ui-monospace, monospace; font-size: 0.9rem;
  }
  .mode-toggle { display: flex; align-items: center; gap: 0.3rem;
                 font-size: 0.85rem; color: #94a3b8; cursor: pointer; }
  .actions { display: flex; gap: 1rem; align-items: center; flex-wrap: wrap;
             margin-top: 1rem; }
  .primary {
    background: var(--accent); color: #0f172a; border: none;
    border-radius: 6px; padding: 0.5rem 1.2rem; font-weight: 600; cursor: pointer;
  }
  .primary:disabled { opacity: 0.5; cursor: not-allowed; }
  .status.ok { color: var(--ok); }
  .status.err { color: var(--danger); }
  .empty { color: #94a3b8; font-style: italic; }

  /* v0.10.1: Sub-Group-Headers im Operating */
  h5.subgroup {
    margin: 1.4rem 0 0.5rem;
    padding-bottom: 0.3rem;
    border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    color: #94a3b8;
    font-size: 0.85em;
    font-weight: 500;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }
  h5.subgroup:first-of-type { margin-top: 0.5rem; }

  /* v0.10.2: Konsistente Field-Layout — Labels haben FESTE Höhe damit
     Inputs IMMER auf gleicher Baseline sitzen, egal wie lang der
     Label-Text wird. Long labels umbrechen lassen + clamp auf 2 Zeilen.
     Sebastian-Feedback: "Überschriften und Eingabeboxen IMMER auf
     derselben Höhe" — vorheriges flex column gap konnte das nicht
     garantieren weil Spans verschiedene line-counts hatten. */
  .field {
    display: grid;
    grid-template-rows: 2.6em 2.4em;  /* feste Höhen Label + Input */
    gap: 0.3rem;
    align-items: end;
    min-width: 0;
  }
  .field > span {
    font-size: 0.85em;
    color: #cbd5e1;
    font-weight: 500;
    line-height: 1.25;
    align-self: end;
    /* 2-Zeilen-Clamp falls Label sehr lang — bleibt in der 2.6em-Zelle */
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .field > span small {
    font-size: 0.9em; color: #64748b; font-weight: 400; margin-left: 0.3em;
  }
  .field > input[type="text"],
  .field > input[type="number"],
  .field > select {
    width: 100%;
    min-width: 0;
    box-sizing: border-box;
    height: 2.4em;
    padding: 0 0.7em;
    background: rgba(15, 23, 42, 0.9);  /* dark statt rgba(white) damit
                                            select-Dropdown nicht weiß
                                            rendert (Sebastian-Bug v0.10.1) */
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 6px;
    color: #e2e8f0;
    font-size: 0.95em;
    transition: border-color 120ms;
    /* Native select-styling soweit möglich entfernen — appearance:none
       sorgt dafür dass option-Text auch die dark-Farben erbt */
    -webkit-appearance: none;
    -moz-appearance: none;
    appearance: none;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath fill='%2394a3b8' d='M2 4l4 4 4-4z'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 0.7em center;
    background-size: 10px;
    padding-right: 2em;
  }
  .field > input[type="text"],
  .field > input[type="number"] {
    /* Inputs sollen NICHT die select-Chevron-Background haben */
    background-image: none;
    padding-right: 0.7em;
  }
  .field > select option {
    background: #0f172a;
    color: #e2e8f0;
  }
  .field > input:focus,
  .field > select:focus {
    outline: none;
    border-color: var(--accent);
  }
  .field > input::placeholder { color: #475569; font-style: italic; }

  /* v0.10.1+v0.10.2: Toggle-Switch (statt Checkbox) — iOS-style.
     Toggle-Field überschreibt das Field-Grid-Layout: Label LINKS, Toggle RECHTS
     auf gleicher Baseline wie die anderen Inputs (Höhe 5em = 2.6em Label-
     Block + 2.4em Input-Block der Geschwister-Fields). */
  .toggle-field {
    display: flex;
    flex-direction: row;
    align-items: flex-end;
    justify-content: space-between;
    gap: 0.8rem;
    height: 5em;
    padding-bottom: 0.5em;  /* Toggle auf Höhe der Input-Mitte ausrichten */
    grid-template-rows: none;  /* override des .field-Grids */
  }
  .toggle-field > span {
    flex: 1;
    align-self: center;
    -webkit-line-clamp: unset;  /* override des Field-Span-Clamps */
    overflow: visible;
  }
  .toggle {
    position: relative;
    width: 44px;
    height: 24px;
    background: rgba(255, 255, 255, 0.1);
    border: 1px solid rgba(255, 255, 255, 0.15);
    border-radius: 12px;
    cursor: pointer;
    padding: 0;
    transition: background 180ms, border-color 180ms;
    flex-shrink: 0;
  }
  .toggle.on {
    background: var(--accent);
    border-color: var(--accent);
  }
  .toggle-knob {
    position: absolute;
    top: 2px;
    left: 2px;
    width: 18px;
    height: 18px;
    background: #f1f5f9;
    border-radius: 50%;
    transition: transform 180ms cubic-bezier(0.4, 0, 0.2, 1);
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.3);
  }
  .toggle.on .toggle-knob { transform: translateX(20px); }
  .toggle:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

  @media (max-width: 720px) {
    .slot-decoder-grid {
      grid-template-columns: 1fr;
    }
  }

  /* v0.10.0 Hunt-Priority-Tier-Liste */
  .hunt-tier-list {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
    margin-top: 0.5rem;
  }
  .hunt-tier-row {
    display: grid;
    grid-template-columns: 24px 32px 32px 1fr 32px 32px;
    align-items: center;
    gap: 0.4rem;
    padding: 0.4rem 0.5rem;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 6px;
    cursor: grab;
    transition: background 120ms;
  }
  .hunt-tier-row:hover { background: rgba(255, 255, 255, 0.08); }
  .hunt-tier-row:active { cursor: grabbing; }
  .drag-handle {
    font-size: 1.2em;
    color: #64748b;
    user-select: none;
    text-align: center;
  }
  .tier-rank {
    font-weight: 600;
    color: var(--accent);
    text-align: center;
    font-variant-numeric: tabular-nums;
  }
  .tier-icon { font-size: 1.1em; text-align: center; }
  .tier-label { color: #e2e8f0; }
  .tier-btn {
    background: transparent;
    border: 1px solid rgba(255, 255, 255, 0.15);
    color: #94a3b8;
    border-radius: 4px;
    padding: 2px 6px;
    cursor: pointer;
    font-size: 0.9em;
  }
  .tier-btn:hover:not(:disabled) {
    background: rgba(255, 255, 255, 0.08);
    color: #e2e8f0;
  }
  .tier-btn:disabled { opacity: 0.3; cursor: not-allowed; }
</style>
