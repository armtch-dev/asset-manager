// Apply browser-local display choices before the first paint, including HTMX pages.
function appearancePreferences() {
  return {
    compact: document.documentElement.classList.contains('compact-tables'),
    slate: document.documentElement.classList.contains('slate-sidebar'),
    save() {
      document.documentElement.classList.toggle('compact-tables', this.compact);
      document.documentElement.classList.toggle('slate-sidebar', this.slate);
      try {
        localStorage.setItem('am_appearance', JSON.stringify({compact: this.compact, slate: this.slate}));
      } catch (e) { /* Preferences still apply when browser storage is unavailable. */ }
    },
  };
}
try {
  const saved = JSON.parse(localStorage.getItem('am_appearance'));
  if (saved && typeof saved === 'object') {
    document.documentElement.classList.toggle('compact-tables', saved.compact === true);
    document.documentElement.classList.toggle('slate-sidebar', saved.slate === true);
  }
} catch (e) { /* Invalid or unavailable preferences use the default appearance. */ }
