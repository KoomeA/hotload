<script>
  import { onMount } from 'svelte';
  import { ApiError, api } from '#lib/api.js';
  import { getLocale, t } from '#lib/i18n.svelte.js';

  // Called after this browser signs itself out from the list, so the page can show the signed-out view.
  let { onsignedout } = $props();

  let sessions = $state([]);
  let currentListed = $state(true);
  let error = $state('');
  let notice = $state('');
  let busy = $state(false);

  onMount(load);

  async function load() {
    try {
      const r = await api('/api/v1/me/sessions');
      sessions = r.sessions;
      currentListed = r.current_listed;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onsignedout?.();
    }
  }

  async function end(s) {
    error = notice = '';
    try {
      await api(`/api/v1/me/sessions/${encodeURIComponent(s.id)}`, { method: 'DELETE' });
      if (s.current) return onsignedout?.();
      await load();
    } catch (e) {
      error = e instanceof ApiError ? e.message : t('error.generic');
    }
  }

  async function endOthers() {
    error = notice = '';
    busy = true;
    try {
      const r = await api('/api/v1/me/sessions/end-others', { method: 'POST' });
      notice = t('sessions.ended', { count: r.ended });
      await load();
    } catch (e) {
      error = e instanceof ApiError ? e.message : t('error.generic');
    } finally {
      busy = false;
    }
  }

  const when = (ts) => new Date(ts * 1000).toLocaleString(getLocale());
  const others = $derived(sessions.filter((s) => !s.current).length);
</script>

<section class="card" aria-labelledby="sessions-h">
  <h2 id="sessions-h">{t('sessions.title')}</h2>
  <p class="muted">{t('sessions.intro')}</p>
  <p class="err" role="alert">{error}</p>
  <p class="ok" role="status">{notice}</p>

  <ul class="sessions">
    {#each sessions as s (s.id)}
      <li>
        <div class="grow">
          <strong>{s.label}</strong>
          {#if s.current}<span class="badge">{t('sessions.this')}</span>{/if}
          <div class="muted small">
            {[t('sessions.seen', { when: when(s.last_seen) }), t('sessions.since', { when: when(s.created) }), s.network]
              .filter(Boolean)
              .join(' · ')}
          </div>
        </div>
        <button class="secondary" onclick={() => end(s)}>{t('sessions.end')}</button>
      </li>
    {/each}
  </ul>

  {#if !currentListed}<p class="muted small">{t('sessions.older')}</p>{/if}
  {#if others || !currentListed}
    <div class="row"><button class="secondary" disabled={busy} onclick={endOthers}>{t('sessions.end_others')}</button></div>
  {/if}
</section>

<style>
  .sessions { list-style: none; padding: 0; margin: 12px 0 0; display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .sessions li { display: flex; gap: 8px; align-items: center; border-bottom: 1px solid var(--line); padding-bottom: 8px; }
  .sessions .grow { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .sessions button { flex: none; }
  .badge { font-size: 0.75rem; border: 1px solid var(--accent); border-radius: 999px; padding: 0 8px; margin-left: 6px; }
  .small { font-size: 0.85rem; }
</style>
