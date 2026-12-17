const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/painel.js', 'utf8');
const block = source.slice(source.indexOf('// The server owns the job;'), source.indexOf('\n// Helpers', source.indexOf('// The server owns the job;')));
const elements = Object.fromEntries(['extract-status', 'extract-logs', 'extract-warning-count', 'extract-details'].map(id => [id, {innerHTML: '', textContent: ''}]));
const handlers = {};
let response;
let lastState;
let progress;
let logs = [];
const context = vm.createContext({
    window: {}, console, setInterval() {},
    document: {getElementById: id => elements[id], addEventListener() {}},
    socket: {on: (event, fn) => {handlers[event] = fn;}},
    fetch: async () => response,
    setExtractionState: (state, label) => {lastState = {state, label};},
    renderExtractionProgress: (current, total) => {progress = {current, total};},
    addLog: (id, message) => logs.push(message),
});
const run = code => vm.runInContext(code, context);
run(block);
const processState = {id: 'job-1', type: 'extraction', status: 'running', current: 2, total: 4, message: 'Extraindo…'};
(async () => {
    response = {ok: true, json: async () => ({success: true, extraction: {process: processState, revision: 5, logs: [{message: 'Grupo 2'}]}})};
    await run('restoreExtractionState()');
    assert.equal(lastState.state, 'running');
    assert.equal(progress.current, 2);
    assert.equal(context.window.extractionStartPending, false);
    assert.deepEqual(logs, ['Grupo 2']);
    await run('restoreExtractionState()');
    assert.equal(logs.length, 1, 'unchanged snapshot must not duplicate logs');
    // A completion received while HTTP is pending must win over that response.
    let resolve;
    response = {ok: true, json: () => new Promise(r => {resolve = r;})};
    const pending = run('restoreExtractionState()');
    await new Promise(r => setImmediate(r));
    handlers.process_update({...processState, status: 'completed', current: 4, message: 'Concluída'});
    resolve({success: true, extraction: {process: processState, revision: 5, logs: []}});
    await pending;
    assert.equal(lastState.state, 'idle');
    assert.equal(lastState.label, 'Concluída');
    handlers.process_update({...processState, status: 'cancelling'});
    assert.equal(lastState.state, 'cancelling');
    assert.equal(context.window.extractionCancelling, true);
    handlers.process_update({...processState, status: 'error', message: 'Falha'});
    assert.equal(elements['extract-details'].open, true);
    console.log('Extraction recovery tests passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
