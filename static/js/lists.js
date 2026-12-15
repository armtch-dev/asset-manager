// Restore from the canonical URL, not a snapshot taken after the filters changed.
document.addEventListener('DOMContentLoaded', () => { htmx.config.refreshOnHistoryMiss = true; });

function exportCsv(button, columns) {
  const url = new URL(button.dataset.export, location.origin);
  for (const [key, value] of new FormData(button.form)) {
    if (value !== '') url.searchParams.set(key, value);
  }
  if (columns) {
    if (!columns.length) return;
    url.searchParams.set('columns', columns.join(','));
  }
  window.location.assign(url);
}

// A page change replaces the focused control. Typing in a search field must not steal focus.
document.addEventListener('htmx:afterSettle', event => {
  const source = event.detail.requestConfig?.elt;
  if (!source?.closest('[data-pagination]')) return;
  const region = event.target.querySelector('[role="region"]');
  if (!region) return;
  region.focus({preventScroll: true});
  region.scrollIntoView({block: 'start'});
});

function columnPrefs(storageKey, defaults) {
  return {
    cols: Object.assign({}, defaults),
    init() {
      var saved = null;
      try { saved = JSON.parse(localStorage.getItem(storageKey)); } catch (e) { saved = null; }
      if (!saved || typeof saved !== 'object') return;
      // Only keys the server still publishes are honoured: a stale payload
      // from an older build can neither resurrect a dropped column nor smuggle
      // an unknown key into the export's ?columns= whitelist.
      var merged = Object.assign({}, defaults);
      for (var key in merged) {
        if (typeof saved[key] === 'boolean') merged[key] = saved[key];
      }
      if (!merged.tag && !merged.name) merged.name = true;
      this.cols = merged;
    },
    required(key) {
      return (key === 'name' && !this.cols.tag) || (key === 'tag' && !this.cols.name);
    },
    setCol(key, shown) {
      if (!shown && this.required(key)) return;
      this.cols[key] = shown;
      this.persist();
    },
    resetCols() {
      this.cols = Object.assign({}, defaults);
      this.persist();
    },
    persist() {
      try { localStorage.setItem(storageKey, JSON.stringify(this.cols)); } catch (e) { /* private mode */ }
    },
    exportColumns() {
      // The Name cell includes the tag whenever the standalone column is hidden.
      return Object.keys(defaults).filter(key => this.cols[key] || key === 'tag');
    },
  };
}
