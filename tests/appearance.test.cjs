const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');
const source = readFileSync(new URL('../static/js/appearance.js', `file://${__filename}`), 'utf8');

test('display preferences persist across pages and tolerate unavailable storage', () => {
  let saved = null;
  function page(blocked = false) {
    const classes = new Set();
    const context = vm.createContext({
      document: {documentElement: {classList: {
        contains: name => classes.has(name),
        toggle: (name, enabled) => enabled ? classes.add(name) : classes.delete(name),
      }}},
      localStorage: {
        getItem: () => {if (blocked) throw Error('Unavailable'); return saved;},
        setItem: (key, value) => {if (blocked) throw Error('Unavailable'); saved = value;},
      },
    });
    vm.runInContext(source, context);
    return {classes, prefs: context.appearancePreferences()};
  }
  let current = page();
  assert.equal(current.prefs.compact, false);
  current.prefs.compact = current.prefs.slate = true;
  current.prefs.save();
  current = page();
  assert.equal(current.prefs.compact, true);
  assert.equal(current.classes.has('slate-sidebar'), true);
  current.prefs.compact = current.prefs.slate = false;
  current.prefs.save();
  assert.equal(page().classes.size, 0);
  saved = '{broken';
  assert.equal(page().classes.size, 0);
  current = page(true);
  current.prefs.compact = true;
  current.prefs.save();
  assert.equal(current.classes.has('compact-tables'), true);
});
