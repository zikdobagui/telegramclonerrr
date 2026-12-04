const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/group_campaigns.js', 'utf8');
const start = source.indexOf('    function eventTone(');
const end = source.indexOf('    function reveal(', start);
const context = vm.createContext({});
vm.runInContext(`const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));\n${source.slice(start, end)}; this.render = renderHistory;`, context);
const events = [
    {created: 1796300000, message: 'Lead #123 · sessão conta: referência indisponível nesta sessão (KeyError: 123); 2/42 sessões tentadas. Outra sessão poderá tentar; contato preservado'},
    {created: 1796300000, message: 'Contato adicionado e confirmado <script>alert(1)</script>'},
];
const html = context.render(events);
assert.match(html, /Contas tentadas: 2 de 42/);
assert.match(html, /Detalhes técnicos/);
assert.match(html, /KeyError: 123/);
assert.match(html, /&lt;script&gt;/);
assert.ok(!html.includes('<script>'));
assert.match(html, /gc-log-stats/);
assert.ok(!context.render(events, {tone: 'success'}).includes('KeyError'));
assert.match(context.render(events, {query: 'ausente'}), /Nenhum evento/);
assert.match(context.render(), /Nenhum evento/);
console.log('Activity rendering: summary, filtering, diagnostics and escaping passed.');
