const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');
const source = readFileSync(require.resolve('../static/js/lists.js'), 'utf8');

function page(saved) {
  const context = vm.createContext({
    URL, document: {addEventListener() {}},
    localStorage: {getItem: () => JSON.stringify(saved), setItem() {}},
    FormData: class { constructor(form) { return form; } },
    location: {origin: 'https://inventory.example', assign(url) { this.url = url; }},
  });
  context.window = context;
  vm.runInContext(source, context);
  return context;
}

test('old hidden identities recover and the final link cannot be removed', () => {
  const app = page({tag: false, name: false, type: false});
  const assets = app.columnPrefs('assets', {tag: false, name: true, type: true});
  assets.init();
  assert.equal(assets.cols.name, true);
  assert.equal(assets.exportColumns().join(), 'tag,name');
  assets.setCol('tag', true);
  assert.equal(assets.exportColumns().join(), 'tag,name');
  assets.setCol('name', false);
  assets.setCol('tag', false);
  assert.equal(assets.exportColumns().join(), 'tag');
  const people = app.columnPrefs('people', {name: true});
  people.init();
  people.setCol('name', false);
  assert.equal(people.exportColumns().join(), 'name');
});

test('exports use live filters, omit empty options and never widen an empty column selection', () => {
  const app = page();
  const button = {dataset: {export: '/api/v1/export/assets.csv'},
    form: [['q', 'A&B'], ['status', 'in_stock'], ['category_id', '']]};
  app.exportCsv(button, []);
  assert.equal(app.location.url, undefined);
  app.exportCsv(button, ['tag', 'name']);
  assert.deepEqual(Object.fromEntries(app.location.url.searchParams),
    {q: 'A&B', status: 'in_stock', columns: 'tag,name'});
  button.form = [['q', 'new']];
  app.exportCsv(button, ['tag']);
  assert.equal(app.location.url.search, '?q=new&columns=tag');
});
