const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/group_campaigns.js', 'utf8');
const start = source.indexOf('    function eventTone(');
const end = source.indexOf('    function reveal(', start);
const context = vm.createContext({});
vm.runInContext(`const sessionLabels = new Map(); const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));\n${source.slice(start, end)}; this.render = renderHistory;`, context);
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
assert.match(html, /1 adição confirmada neste histórico/);
assert.ok(!context.render(events, {tone: 'success'}).includes('KeyError'));
assert.match(context.render(events, {query: 'ausente'}), /Nenhum evento/);
assert.match(context.render(), /Nenhum evento/);
console.log('Activity rendering: summary, filtering, diagnostics and escaping passed.');

const named = [
    {id: 10, created: 1796300000, message: 'Grupo 1: sessão account · lead #123: adicionado e confirmado.', context: {contact_name:'Maria Silva', username:'maria', group_name:'Comunidade Principal', session:'account', lead_id:123}},
    {id: 11, created: 1796300000, message: 'Sessão account: coleta da origem concluída: 200 membros processados.'},
    {id: 12, created: 1796300000, message: 'Grupo 1: sessão account · lead #124: username não retornou o ID esperado; tentando hash e grupo de origem.', context: {contact_name:'João Souza', group_name:'Comunidade Principal', session:'account', lead_id:124}},
];
const namedHtml = context.render(named);
assert.match(namedHtml, /Maria Silva/);
assert.match(namedHtml, /Grupo: Comunidade Principal/);
assert.match(namedHtml, /Adição confirmada/);
assert.match(namedHtml, /1 adição confirmada neste histórico/);
assert.match(context.render(named, {query:'Maria Silva'}), /Maria Silva/);
assert.ok(!context.render(named, {tone:'success'}).includes('Dados da origem atualizados'));
assert.match(namedHtml, /Atualizando os dados do contato/);
const unknown = context.render([{id:13, created:1796300000, message:'Grupo 1: sessão account · lead #123: não confirmado: Convite enviado, mas não foi possível confirmar a participação.'}]);
assert.match(unknown, /Nenhuma adição confirmada/);
assert.match(unknown, /Resultado ainda não confirmado/);
console.log('Named contacts, confirmed outcomes and technical stages passed.');

assert.match(context.render(named, {}, {added:25, unknown:2}), /25 adições confirmadas na tarefa/);
assert.match(context.render(named, {}, {added:25, unknown:2}), /2 resultado\(s\) ainda sem confirmação/);

assert.match(context.render([{id:14,created:1796300000,message:'Grupo 1: sessão account · lead #123: Consulta parcial. Contato adiado; esta conta seguirá para outros contatos.'}]), /Contato adiado; seguindo para outros/);

assert.match(context.render([{id:15,created:1796300000,message:'Grupo 1: lead #123: verificação pendente: O username atual não corresponde ao ID importado. Atualize a extração deste contato; nenhum convite foi reenviado.'}]), /Verificação precisa de dados atualizados/);

const queueEvent = [{id:16,created:1796300000,message:'Grupo 1: aguardando porque não há contatos disponíveis para nova tentativa nesta sessão; base da tarefa: 434 contatos únicos, histórico desta tarefa: 11 confirmados, 397 aguardando confirmação, 1 para nova tentativa, 25 recusados. Resultados sem confirmação não são reenviados automaticamente.'}];
assert.match(context.render(queueEvent), /Sem contatos liberados para esta conta/);
assert.ok(!context.render(queueEvent).includes('Resultado ainda não confirmado'));
assert.ok(!context.render(queueEvent).includes('1 resultado(s) ainda sem confirmação'));
assert.match(context.render([{id:17,created:1796300000,message:'Sessão one: autorização indisponível durante a confirmação (AuthKeyUnregisteredError); reconecte esta conta.'}]), /Uma conta precisa ser reconectada/);
assert.match(context.render([{id:18,created:1796300000,message:'Grupo 1: lead #123: verificação pendente: Nenhuma conta disponível para verificar a participação. Revise as autorizações e os prazos de espera; nenhum convite foi reenviado.'}]), /Aguardando uma conta disponível para verificar/);

vm.runInContext(source.slice(source.indexOf('    function sessionWaitLabel('), source.indexOf('    function eventTone(')) + ';this.waitLabel = sessionWaitLabel;', context);
assert.equal(context.waitLabel({requires_review:true, review_label:'Reconectar a sessão; esperar não recupera a autorização', until:1796300000}), 'Reconectar a sessão; esperar não recupera a autorização');
assert.equal(context.waitLabel({requires_review:true, review_label:'Revisar restrição no @SpamBot', until:1796300000}), 'Revisar restrição no @SpamBot');
assert.match(context.waitLabel({until:1796300000}), /^Próxima consulta a partir de /);
assert.ok(!context.waitLabel({until:1796300000}).includes('disponível novamente'));
