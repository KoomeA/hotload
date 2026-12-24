<script>
  import { onMount } from 'svelte';
  import { t } from '#lib/i18n.svelte.js';
  import { PLACEHOLDER, renderMarkdown } from '#lib/markdown.js';

  let { doc, title } = $props();
  let html = $state('');
  let state = $state('loading'); // loading | ready | draft | missing

  onMount(async () => {
    try {
      const res = await fetch(`/legal/${doc}.md`, { cache: 'no-cache' });
      if (!res.ok) throw new Error(String(res.status));
      const text = await res.text();
      html = renderMarkdown(text.replace(/^#\s+.*\n/, '')); // the file's own title is replaced by the page's
      state = PLACEHOLDER.test(text) ? 'draft' : 'ready';
    } catch {
      state = 'missing';
    }
  });
</script>

<svelte:head><title>{title} · Hotload</title></svelte:head>

<h1>{title}</h1>
{#if state === 'missing'}
  <p class="muted">{t('legal.missing')}</p>
{:else}
  {#if state === 'draft'}<p class="err" role="alert">{t('legal.draft')}</p>{/if}
  <!-- renderMarkdown escapes all markup and allows only http(s), mailto and same-site links -->
  <article class="legal">{@html html}</article>
{/if}

<style>
  .legal :global(table) { border-collapse: collapse; width: 100%; font-size: 0.9rem; margin: 12px 0; display: block; overflow-x: auto; }
  .legal :global(th), .legal :global(td) { border: 1px solid var(--line); padding: 6px 8px; text-align: left; vertical-align: top; }
  .legal :global(li) { margin: 4px 0; }
</style>
