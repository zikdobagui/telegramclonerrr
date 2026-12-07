(() => {
    const el = id => document.getElementById(id);
    const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const labels = {paused:'Pausada', running:'Em execução', pending:'A criar / vincular', creating:'Criando', warming:'Aquecendo', ready:'Pronto para distribuir', error:'Precisa de revisão'};
    let editingId = null;
    let savingTask = false;
    let selectedImages = [];
    let selectedGroupImage = [];
    let pendingGroupImages = [];
    let selectedDescriptions = [];
    let version = 0;
    let snapshot = null;
    let sessionRequest = null;
    let loadingTasks = 0;
    const taskFromUrl = () => {
        const value = new URL(window.location.href).searchParams.get('group_task');
        return /^\d+$/.test(value || '') && Number(value) > 0 ? Number(value) : null;
    };
    let selectedTaskId = taskFromUrl();
    let listScrollY = 0;
    let taskLoadFailed = false;
    const taskPanels = new Map();
    let viewInitialized = false;
    let groupActionSubmitting = false;
    const adminRepairs = new Set();
    let logStream = null;
    let streamTaskId = null;
    let streamOpenedAt = 0;
    let lastStreamSignal = 0;
    let lastActivitySync = 0;
    const activityPolls = new Set();
    let streamState = 'connecting';
    const streamLabels = {live:'Ao vivo', connecting:'Conectando…', reconnecting:'Reconectando…', polling:'Atualizando por consulta'};
    const activityCursors = new Map();
    const liveEvents = new Map();
    const sessionLabels = new Map();
    const taskLogCounts = new Map();
    const logFilters = new Map();
    const logCutoffs = new Map();
    const oldExecutorSummary = /^Grupo \d+: (?:executor ativo ·|execução simultânea iniciada com|rodada encerrada sem novos envios\.)/;
    function rememberEvents(id, events, clearedThrough = 0) {
        const cutoff = Math.max(logCutoffs.get(id) || 0, clearedThrough, ...events.map(event => event.logs_cleared_through || 0));
        logCutoffs.set(id, cutoff);
        activityCursors.set(id, Math.max(activityCursors.get(id) || 0, cutoff, ...events.map(event => event.id)));
        const merged = new Map((liveEvents.get(id) || []).map(event => [event.id, event]));
        for (const event of events) {
            if (!oldExecutorSummary.test(event.message)) merged.set(event.id, event);
        }
        liveEvents.set(id, [...merged.values()].filter(event => event.id > cutoff).sort((a, b) => b.id - a.id).slice(0, 500));
    }
    function updateLogs(id) {
        const history = el('campaign-list').querySelector(`[data-detail="events-${id}"]`);
        if (!history) return;
        const list = history.querySelector('.gc-live-content');
        const scroll = list.querySelector('.gc-log-list')?.scrollTop || 0;
        list.innerHTML = renderHistory(liveEvents.get(id) || [], logFilters.get(id), taskLogCounts.get(id));
        const next = list.querySelector('.gc-log-list');
        if (next) next.scrollTop = scroll;
        history.querySelector('.gc-log-count').textContent = (liveEvents.get(id) || []).length;
        updateActivitySync();
    }
    function activityTime(ms) {
        return new Date(ms).toLocaleTimeString('pt-BR', {timeZone:'America/Sao_Paulo'});
    }
    function updateActivitySync() {
        const id = selectedTaskId;
        const node = el('campaign-list').querySelector(`[data-detail="events-${id}"] .gc-activity-sync`);
        if (!node) return;
        const latest = liveEvents.get(id)?.[0];
        const event = latest ? `Último evento às ${activityTime(latest.created * 1000)}` : 'Nenhum evento registrado';
        const sync = lastActivitySync && streamTaskId === id ? `Conexão verificada às ${activityTime(lastActivitySync)}` : 'Conexão ainda não verificada';
        node.textContent = `${event} · ${sync}`;
    }
    function updateStreamState(state) {
        streamState = state;
        document.querySelectorAll('.gc-live-state').forEach(node => {
            node.dataset.state = state;
            node.textContent = streamLabels[state];
        });
        updateActivitySync();
    }
    function applyActivity(id, rows) {
        if (!rows.length) return;
        for (const row of rows) {
            if (row.task_counts) {
                taskLogCounts.set(id, row.task_counts);
                document.querySelectorAll(`[data-task-count="${id}"]`).forEach(node => node.textContent = Number(row.task_counts[node.dataset.countKey] || 0).toLocaleString('pt-BR'));
            }
            if (row.lead_progress) {
                for (const field of ['remaining', 'completed', 'total']) document.querySelectorAll(`[data-lead-${field}="${id}"]`).forEach(node => node.textContent = Number(row.lead_progress[field]).toLocaleString('pt-BR'));
            }
        }
        rememberEvents(id, rows);
        updateLogs(id);
    }
    function startLogStream(id) {
        if (logStream) logStream.close();
        if (streamTaskId !== id) lastActivitySync = 0;
        streamTaskId = id;
        streamOpenedAt = Date.now();
        lastStreamSignal = 0;
        const stream = new EventSource(`/api/group-campaigns/events/stream?task=${id}&after=${activityCursors.get(id) || 0}`);
        logStream = stream;
        const onSignal = () => {
            if (logStream !== stream) return;
            lastActivitySync = lastStreamSignal = Date.now();
            updateStreamState('live');
        };
        stream.addEventListener('heartbeat', onSignal);
        stream.onerror = () => {
            if (logStream === stream) {
                lastStreamSignal = 0;
                updateStreamState('reconnecting');
            }
        };
        stream.onmessage = message => {
            if (logStream !== stream) return;
            const rows = JSON.parse(message.data).filter(row => row.campaign_id === id);
            applyActivity(id, rows);
            onSignal();
        };
    }

    async function checkLogStream() {
        const id = streamTaskId;
        if (!logStream || id === null || document.hidden) return;
        const now = Date.now();
        if (lastStreamSignal && now - lastStreamSignal < 12000) return;
        if (now - streamOpenedAt >= 12000) {
            updateStreamState('reconnecting');
            startLogStream(id);
        } else if (streamState === 'connecting') {
            return;
        }
        if (activityPolls.has(id)) return;
        activityPolls.add(id);
        try {
            const result = await api(`/${id}/events?after=${activityCursors.get(id) || 0}`);
            if (streamTaskId !== id) return;
            lastActivitySync = Date.now();
            if (!lastStreamSignal) {
                applyActivity(id, result.events);
                updateStreamState('polling');
            } else {
                // A recovered stream can carry duplicates or fresher counters.
                // Keep the history but leave its counters to that stream.
                const cursor = activityCursors.get(id) || 0;
                applyActivity(id, result.events.filter(row => row.id > cursor));
            }
        } catch (error) {
            if (streamTaskId === id && !lastStreamSignal) updateStreamState('reconnecting');
        } finally {
            activityPolls.delete(id);
        }
    }

    function syncLogStream() {
        const selected = snapshot?.campaigns.find(task => task.id === selectedTaskId);
        const history = selected && el('campaign-list').querySelector(`[data-detail="events-${selected.id}"]`);
        if (!document.hidden && el('comingSoon').classList.contains('active') && !el('campaign-monitor').hidden && history && !selected.summary_only) {
            if (!logStream || streamTaskId !== selected.id) {
                updateStreamState('connecting');
                startLogStream(selected.id);
            }
        } else if (logStream) {
            logStream.close();
            logStream = null;
            streamTaskId = null;
            lastActivitySync = 0;
            updateStreamState('connecting');
        }
    }

    const percent = (value, total) => total > 0 ? Math.min(100, Math.max(0, Math.round(value / total * 100))) : 0;
    function progress(value, total, label) {
        const pct = percent(value, total);
        return `<div class="gc-progress"><div class="gc-progress-label"><span>${esc(label)}</span><strong>${pct}%</strong></div><progress max="${Math.max(1, total)}" value="${Math.min(value, total)}" aria-label="${esc(label)}"></progress><small>${value.toLocaleString('pt-BR')} de ${total.toLocaleString('pt-BR')} adições confirmadas neste ciclo de 24h</small></div>`;
    }

    function duration(seconds) {
        seconds = Math.max(0, Math.floor(seconds));
        const days = Math.floor(seconds / 86400);
        return `${days ? days + 'd ' : ''}${String(Math.floor(seconds / 3600) % 24).padStart(2, '0')}:${String(Math.floor(seconds / 60) % 60).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
    }
    function updateClocks() {
        document.querySelectorAll('[data-gc-clock]').forEach(node => {
            node.textContent = duration(Date.now() / 1000 - Number(node.dataset.gcClock));
        });
    }
    function clockRow(task, added, goal) {
        const timing = task.timing || {};
        const clock = value => `<time data-gc-clock="${Number(value)}">${duration(Date.now() / 1000 - value)}</time>`;
        const met = goal > 0 && added >= goal;
        return `<div class="gc-timing"><span title="Tempo corrido desde a criação, incluindo pausas">Criada há ${timing.created_at ? clock(timing.created_at) : '—'}</span>${timing.started_at ? `<span>Ativa há ${clock(timing.started_at)}</span>` : ''}<span class="${met ? 'gc-goal-met' : ''}">${met ? `Meta batida${timing.goal_reached_at ? ' há ' + clock(timing.goal_reached_at) : ''}` : timing.cycle_started_at ? 'Sem bater a meta há ' + clock(timing.cycle_started_at) : 'Meta aguardando início do ciclo'}</span></div>`;
    }

    function groupShareLink(group) {
        if (!group.channel_id) return '';
        const link = group.invite || group.reference || '';
        if (/^https:\/\/t\.me\/[\w+/-]+$/.test(link)) return link;
        if (/^t\.me\/[\w+/-]+$/.test(link)) return 'https://' + link;
        if (/^@[\w]+$/.test(link)) return 'https://t.me/' + link.slice(1);
        return '';
    }

    async function copyGroupList(task) {
        const groups = task.groups.filter(group => groupShareLink(group));
        if (!groups.length) throw new Error('Esta tarefa ainda não tem grupos com links disponíveis.');
        const text = groups.map(group => `${group.title}\n${groupShareLink(group)}`).join('\n\n');
        let copied = false;
        try {
            if (navigator.clipboard?.writeText) {
                await navigator.clipboard.writeText(text);
                copied = true;
            }
        } catch (_) { /* Try the fallback for browsers without clipboard permission. */ }
        if (!copied) {
            const input = document.createElement('textarea');
            input.value = text;
            input.style.position = 'fixed';
            input.style.opacity = '0';
            document.body.appendChild(input);
            input.select();
            try { copied = document.execCommand('copy'); } catch (_) { /* Manual copy below. */ }
            finally { input.remove(); }
        }
        if (!copied) {
            window.prompt('Copie a lista de nomes e links abaixo:', text);
            return;
        }
        const missing = task.groups.length - groups.length;
        notice(`${groups.length} grupo(s) copiado(s) com nome e link.${missing ? ` ${missing} grupo(s) sem link disponível ficaram de fora.` : ''}`);
    }

    function deletionControls(task, group, busy) {
        if (!group.channel_id || !group.access_hash || !group.creator) return '';
        return `<details class="gc-ownership gc-delete-group" data-detail="delete-${group.id}">
            <summary>Excluir grupo do painel e do Telegram</summary>
            <p>Apaga permanentemente este grupo no Telegram para todos os participantes e o remove da lista. A ação não pode ser desfeita. O histórico de leads é preservado e nenhum grupo substituto será criado.</p>
            <p>A tarefa deve estar pausada e a sessão criadora precisa continuar sendo dona do grupo.</p>
            ${group.deletion_status === 'unknown' ? '<p class="gc-alert">A tentativa anterior não foi confirmada. Confira o grupo no Telegram antes de tentar novamente. Falta de acesso não significa que ele foi excluído.</p>' : ''}
            <form data-delete-group="${group.id}" data-task="${task.id}"><button type="submit" class="btn btn-danger" ${busy ? 'disabled' : ''}>Excluir permanentemente do Telegram e do painel</button></form>
        </details>`;
    }

    function ownershipControls(task, group, busy) {
        if (!group.channel_id || !group.access_hash || !group.creator) return '';
        const transfer = group.ownership;
        const blocked = transfer && transfer.status !== 'failed';
        const username = transfer?.username || (task.settings.admin_usernames || [])[0] || '';
        return `<details class="gc-ownership" data-detail="owner-${group.id}">
            <summary>Transferir posse do grupo <span class="gc-badge">Beta — em testes</span></summary>
            <p>Este recurso está em beta. A sessão criadora (${esc(group.creator)}) passará a posse para o usuário informado. Depois da transferência, só o novo dono poderá devolver a posse. As permissões das sessões ficam sob controle dele.</p>
            ${transfer ? `<p role="status">${transfer.status === 'confirmed' ? 'Posse transferida' : transfer.status === 'failed' ? 'Transferência não realizada' : 'Resultado ainda não confirmado'}: @${esc(transfer.username)}</p>` : ''}
            ${blocked ? (transfer.status === 'confirmed' ? '' : `<form data-owner="${group.id}" data-task="${task.id}" data-owner-check="true"><button class="btn btn-primary" ${busy ? 'disabled' : ''}>Consultar resultado no Telegram</button><small>A consulta não repete a transferência.</small></form>`) : `
            <form data-owner="${group.id}" data-task="${task.id}" autocomplete="off">
                <p>Pause a tarefa e adicione o destinatário como administrador do grupo antes de transferir. O Telegram exige verificação em duas etapas e pode impor prazos de espera para senha ou sessão recente.</p>
                <div class="form-group"><label>Novo dono (@username)<input name="username" value="${esc(username)}" placeholder="@usuario" required maxlength="33" ${busy ? 'disabled' : ''}></label></div>
                <div class="form-group"><label>Senha de verificação em duas etapas da conta criadora<input name="password" type="password" autocomplete="new-password" required ${busy ? 'disabled' : ''}></label><small>Use a senha do Telegram da sessão criadora. A senha não será salva.</small></div>
                <label class="gc-owner-confirm"><input name="confirmed" type="checkbox" required ${busy ? 'disabled' : ''}>Confirmo que quero passar a posse deste grupo ao usuário acima.</label>
                <button class="btn btn-warning" ${busy ? 'disabled' : ''}>Transferir posse — Beta</button>
            </form>`}
        </details>`;
    }
    async function api(path = '', options = {}) {
        const controller = new AbortController();
        const timeout = (!options.method || options.method === 'GET') ? setTimeout(() => controller.abort(), 30000) : null;
        let response, result;
        try {
            response = await fetch('/api/group-campaigns' + path, {cache:'no-store', signal:controller.signal, ...options});
            if (response.status === 413) throw new Error('O servidor recusou o tamanho do arquivo. Reduza o arquivo e tente novamente.');
            if (response.redirected || response.status === 401) throw new Error('Entre novamente no painel para continuar.');
            if (!response.headers.get('content-type')?.includes('application/json')) {
                throw new Error(`O servidor respondeu em um formato inesperado (HTTP ${response.status}).`);
            }
            result = await response.json();
        } catch (error) {
            if (controller.signal.aborted) throw new Error('A consulta demorou demais. Clique em Atualizar para tentar novamente.');
            throw error;
        } finally {
            clearTimeout(timeout);
        }
        if (!response.ok || !result.success) {
            const error = new Error(result.error || 'Não foi possível concluir a operação');
            error.code = result.code;
            throw error;
        }
        return result;
    }
    const json = (method, data) => ({method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
    function notice(message, error = false) {
        el('campaign-status').textContent = message;
        if (typeof showNotification === 'function') showNotification(message, error ? 'error' : 'success');
    }
    function sessionWaitLabel(wait) {
        if (wait.requires_review) return wait.review_label || 'Precisa de revisão manual no Telegram (sem prazo automático)';
        if (!wait.until) return 'Prazo de nova consulta ainda não informado';
        return 'Próxima consulta a partir de ' + new Date(wait.until * 1000).toLocaleString('pt-BR', {timeZone:'America/Sao_Paulo'}) + ' BRT';
    }
    function eventTone(message) {
        const text = String(message || '').toLocaleLowerCase('pt-BR');
        if (/^executor da tarefa iniciado|^tarefa iniciada com/.test(text)) return 'info';
        if (/origem precisa de correção/.test(text)) return 'warning';
        if (/coleta da origem concluída/.test(text)) return 'success';
        if (/não confirmado|não adicionado|não foi possível|erro|rejeitad|spam|flood|indisponível|falha|inválid|desativad/.test(text)) return 'warning';
        if (/congelad/.test(text)) return 'warning';
        if (/aguardando|meta diária|intervalo|espera|pendente/.test(text)) return 'waiting';
        if (/adicionado|sucesso|iniciado|confirmad/.test(text)) return 'success';
        return 'info';
    }
    function describeEvent(event) {
        const raw = String(event.message || '');
        const context = event.context || {};
        let title = raw, note = '', outcome = '', tone = eventTone(raw);
        if (/^Grupo \d+: aguardando porque /i.test(raw)) {
            title = /fila compartilhada|não há contatos disponíveis/i.test(raw) ? 'Fila compartilhada em espera' : 'Grupo aguardando a próxima etapa';
            note = 'Este é um resumo da fila do grupo. Resultados pendentes precisam de verificação antes de uma nova tentativa.';
            tone = 'waiting';
        } else if (/autorização indisponível durante a confirmação/i.test(raw)) {
            title = 'Uma conta precisa ser reconectada';
            note = 'A conta com falha de autorização será ignorada enquanto estiver indisponível. Outras contas podem continuar a verificação.';
            tone = 'warning';
        } else if (/consulta de confirmação indisponível/i.test(raw)) {
            title = /TimeoutError/i.test(raw) ? 'A consulta de participação demorou demais' : 'Falha na consulta de participação';
            note = 'Nenhuma adição foi confirmada nesta consulta. O motivo original está nos detalhes.';
            tone = 'warning';
        } else if (/adicionado e confirmado|adicionado com confirmação|lead #\d+ adicionado \(/i.test(raw)) {
            title = 'Adição confirmada'; note = 'O Telegram confirmou a participação deste contato no grupo.'; outcome = 'added'; tone = 'success';
        } else if (/não confirmado|sem confirmação|não foi possível confirmar|participação ainda não confirmada/i.test(raw)) {
            title = 'Resultado ainda não confirmado'; note = 'O convite precisa de verificação. Ainda não conta como adição concluída.'; outcome = 'unknown'; tone = 'warning';
        } else if (/verificação pendente:/i.test(raw)) {
            outcome = 'unknown'; tone = 'warning';
            if (/sem ID utilizável|username.*não corresponde|ID importado|username da lista não está disponível/i.test(raw)) {
                title = 'Verificação precisa de dados atualizados';
                note = 'Atualize a extração deste contato com o ID e o username corretos. Nenhum convite foi reenviado.';
            } else if (/Contas ocupadas|Nenhuma conta disponível|Contas temporariamente indisponíveis/i.test(raw)) {
                title = 'Aguardando uma conta disponível para verificar';
                note = 'A consulta continua quando uma conta ficar livre. Nenhum convite foi reenviado.';
                tone = 'waiting';
            } else {
                title = 'Verificação de participação pendente';
                note = 'A consulta desta rodada não foi concluída. O contato foi preservado; veja o motivo nos detalhes.';
            }
        } else if (/ignorado por duplicidade|já estava no grupo/i.test(raw)) {
            title = 'Contato ignorado por duplicidade'; note = 'Nenhuma nova adição foi contabilizada.'; outcome = 'skipped'; tone = 'info';
        } else if (/não adicionado pelo Telegram|Telegram não permitiu adicionar/i.test(raw)) {
            title = 'Contato não adicionado'; note = 'O Telegram não permitiu esta adição.'; outcome = 'failed'; tone = 'warning';
        } else if (/referência indisponível nesta sessão/i.test(raw)) {
            const attempts = raw.match(/(\d+)\/(\d+) sessões tentadas/);
            title = 'Buscando uma referência válida para este contato';
            note = `${attempts ? `Contas tentadas: ${attempts[1]} de ${attempts[2]}. ` : ''}Contato preservado para a próxima tentativa.`;
            tone = 'warning';
        } else if (/Contato adiado/i.test(raw)) {
            title = 'Contato adiado; seguindo para outros'; note = 'A consulta será retomada após o prazo. A conta pode processar outros contatos.'; tone = 'waiting';
        } else if (/username não retornou|username ausente|atualizando o username|validando o ID exportado|hash exportado não foi aceito/i.test(raw)) {
            title = 'Atualizando os dados do contato'; note = 'Buscando uma referência válida antes de enviar o convite.'; tone = 'waiting';
        } else if (/intervalo individual de (\d+)s/i.test(raw)) {
            title = 'Conta em intervalo'; note = `Próxima tentativa desta conta em ${raw.match(/intervalo individual de (\d+)s/i)[1]} segundos.`; tone = 'waiting';
        } else if (/iniciando adição simultânea|iniciando adição do lead|conectando ao grupo e resolvendo/i.test(raw)) {
            title = 'Preparando a adição'; note = 'Verificando o contato e o acesso ao grupo.'; tone = 'info';
        } else if (/verificando se o lead já participa|conferindo a participação/i.test(raw)) {
            title = 'Verificando a participação no grupo'; note = 'Aguardando a confirmação do Telegram.'; tone = 'waiting';
        } else if (/enviando convite ao Telegram/i.test(raw)) {
            title = 'Solicitando adição ao grupo'; note = 'A adição será contabilizada após a confirmação.'; tone = 'waiting';
        } else if (/coleta da origem aguardando liberação|coleta da origem aguardando a liberação/i.test(raw)) {
            title = 'Coleta aguardando o Telegram'; note = 'O progresso foi salvo. A coleta continua quando o prazo de espera terminar.'; tone = 'waiting';
        } else if (/coleta da origem foi atribuída à sessão/i.test(raw)) {
            title = 'Conta de coleta atualizada'; note = 'A nova conta consulta a origem com suas próprias referências.'; tone = 'info';
        } else if (/coleta da origem em andamento/i.test(raw)) {
            title = 'Atualizando os contatos da origem';
            const progress = raw.match(/(\d+) membros (?:processados|já processados)/i);
            note = progress ? `${progress[1]} membros processados. Os dados já coletados estão salvos.` : 'A coleta continua a partir da última página salva.';
            tone = 'info';
        } else if (/Origem precisa de correção|coleta da origem não concluída/i.test(raw)) {
            title = 'Não foi possível atualizar esta origem'; note = 'Veja nos detalhes o grupo que precisa de atenção. As outras contas e origens podem continuar.'; tone = 'warning';
        } else if (/^Executor da tarefa iniciado/i.test(raw)) {
            title = 'Preparando grupos e contas'; tone = 'info';
        } else if (/^Tarefa iniciada com (\d+)/i.test(raw)) {
            title = `Tarefa iniciada com ${raw.match(/^Tarefa iniciada com (\d+)/i)[1]} contas disponíveis`; tone = 'info';
        } else if (/coleta da origem concluída/i.test(raw)) {
            title = 'Dados da origem atualizados'; note = 'Coleta concluída. Isso ainda não representa uma adição ao grupo.'; tone = 'info';
        }
        const session = context.session || raw.match(/sessão ([^ :·;]+)/i)?.[1];
        const account = session ? (sessionLabels.get(session) || session.replace(/^Contas_55_/, 'Conta ').replace(/\.session$/, '')) : '';
        const fields = [context.contact_name, context.username ? '@' + context.username.replace(/^@/, '') : '', context.group_name, account].filter(Boolean);
        return {raw, title, note, outcome, tone, account, context, search: [raw, ...fields].join(' ').toLocaleLowerCase('pt-BR')};
    }
    function renderHistory(events = [], filter = {}, taskCounts = null) {
        const query = String(filter.query || '').toLocaleLowerCase('pt-BR');
        const shown = events.map(event => ({event, ...describeEvent(event)})).filter(item =>
            (!filter.tone || (filter.tone === 'success' ? item.outcome === 'added' : item.tone === filter.tone)) && item.search.includes(query));
        if (!shown.length) return '<p class="gc-log-empty">Nenhum evento para exibir. Novas etapas aparecem automaticamente.</p>';
        const visibleConfirmed = new Set(shown.filter(item => item.outcome === 'added').map(item => item.context.lead_id ? `${item.context.group_name || ''}:${item.context.lead_id}` : item.event.id || item.raw)).size;
        const confirmed = taskCounts ? Number(taskCounts.added || 0) : visibleConfirmed;
        const pending = taskCounts ? Number(taskCounts.unknown || 0) : shown.filter(item => item.outcome === 'unknown').length;
        const scope = taskCounts ? 'na tarefa' : query || filter.tone ? 'neste filtro' : 'neste histórico';
        const summary = `<div class="gc-log-stats"><small>${shown.length} registros · horário de Brasília</small><details class="gc-activity-summary"><summary>Sobre os resultados</summary><p>${confirmed ? `${confirmed} ${confirmed === 1 ? 'adição confirmada' : 'adições confirmadas'} ${scope}` : `Nenhuma adição confirmada ${scope}`}. ${pending ? `${pending} resultado(s) ainda sem confirmação. ` : ''}Somente “Adição confirmada” significa que deu certo.</p></details></div>`;
        const levels = {success:'Confirmado', warning:'Atenção', waiting:'Aguardando', info:'Etapa'};
        const dateOptions = {timeZone:'America/Sao_Paulo', day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false};
        return summary + `<div class="gc-log-list" role="log" aria-label="Eventos da tarefa">${shown.map(item => {
            const {event, context, account, raw, title, note, tone} = item;
            const contact = context.contact_name || '';
            const username = context.username ? '@' + context.username.replace(/^@/, '') : '';
            const identity = contact ? `<strong class="gc-log-contact">${esc(contact)}</strong>` : '';
            const destination = [context.group_name ? `Grupo: ${context.group_name}` : '', account ? `Conta: ${account}` : ''].filter(Boolean);
            const details = `${username ? `<span>${esc(username)}</span>` : ''}${destination.map(value => `<span>${esc(value)}</span>`).join('')}${note ? `<p>${esc(note)}</p>` : ''}${title !== raw ? `<pre>${esc(raw)}</pre>` : ''}`;
            return `<article class="gc-log ${tone}"><time class="gc-log-time" datetime="${esc(new Date(event.created * 1000).toISOString())}" title="${esc(new Date(event.created * 1000).toLocaleString('pt-BR', dateOptions))} BRT">${esc(new Date(event.created * 1000).toLocaleTimeString('pt-BR', {timeZone:'America/Sao_Paulo',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}))}</time><span class="gc-log-level">${levels[tone]}</span><div class="gc-log-body"><p class="gc-log-title">${identity}${identity ? '<span class="gc-log-separator"> · </span>' : ''}${esc(title)}</p>${details ? `<details class="gc-log-detail"><summary>Detalhes técnicos</summary><div class="gc-log-extra">${details}</div></details>` : ''}</div></article>`;
        }).join('')}</div>`;
    }
    function reveal(id) {
        const target = el(id);
        if (id === 'campaign-builder' || id === 'campaign-monitor') {
            viewInitialized = true;
            const editor = id === 'campaign-builder';
            el('campaign-builder').hidden = !editor;
            el('campaign-monitor').hidden = editor;
            el('campaign-view-list').toggleAttribute('aria-current', !editor);
            el('campaign-view-editor').toggleAttribute('aria-current', editor);
            (editor ? el('campaign-view-editor') : el('campaign-view-list')).setAttribute('aria-current', 'page');
        }
        applyTaskView();
        syncLogStream();
        if (target.tagName === 'DETAILS') target.open = true;
        target.scrollIntoView({behavior:'smooth', block:'start'});
    }
    function applyTaskPanel(task) {
        const id = Number(task.dataset.taskId);
        const active = taskPanels.get(id) || 'activity';
        for (const [name, selector] of [['activity','.gc-history'],['groups','.gc-group-list'],['settings','.gc-controls']]) {
            const panel = task.querySelector(selector);
            panel.id = `task-${id}-${name}`;
            panel.hidden = name !== active;
            panel.open = name === active;
            panel.setAttribute('role', 'tabpanel');
            panel.setAttribute('aria-labelledby', `task-${id}-${name}-tab`);
            panel.querySelector('summary').tabIndex = -1;
            const button = task.querySelector(`[data-task-panel="${name}"]`);
            button.setAttribute('aria-selected', String(name === active));
            button.tabIndex = name === active ? 0 : -1;
        }
    }
    function applyTaskView() {
        const detail = selectedTaskId !== null && !el('campaign-monitor').hidden;
        el('comingSoon').classList.toggle('gc-detail-mode', detail);
        const navigation = el('campaign-task-navigation');
        if (navigation) navigation.hidden = !detail;
        const query = el('campaign-task-search').value.trim().toLocaleLowerCase('pt-BR');
        const status = el('campaign-task-filter').value;
        const tasks = [...el('campaign-list').querySelectorAll('.gc-task')];
        tasks.forEach(task => {
            const selected = Number(task.dataset.taskId) === selectedTaskId;
            task.hidden = detail ? !selected : !task.dataset.search.includes(query) || Boolean(status && task.dataset.status !== status);
            const disclosure = task.querySelector('.gc-task-disclosure');
            disclosure.open = detail && selected;
            const heading = task.querySelector('.gc-task-row');
            heading.tabIndex = detail ? -1 : 0;
            heading.setAttribute('aria-label', detail ? task.querySelector('h3').textContent : 'Abrir tarefa ' + task.querySelector('h3').textContent);
            if (detail && selected && task.querySelector('.gc-history')) applyTaskPanel(task);
        });
        el('campaign-filter-empty').hidden = detail || !tasks.length || tasks.some(task => !task.hidden);
    }
    function selectTask(id, navigate = true) {
        if (id !== null && !snapshot?.campaigns.some(task => task.id === id)) return;
        if (selectedTaskId === null && id !== null) listScrollY = window.scrollY;
        selectedTaskId = id;
        if (navigate) {
            const url = new URL(window.location.href);
            if (id === null) url.searchParams.delete('group_task');
            else url.searchParams.set('group_task', String(id));
            window.history.pushState(window.history.state, '', url);
        }
        applyTaskView();
        syncLogStream();
        if (id !== null) {
            el('campaign-task-back').focus({preventScroll:true});
            el('campaign-monitor').scrollIntoView({block:'start', behavior:'instant'});
        } else {
            window.scrollTo({top:listScrollY, behavior:'instant'});
            el('campaign-task-search').focus({preventScroll:true});
        }
        load();
    }
    function filterTasks() { applyTaskView(); }
    function customGroupNames() {
        return el('campaign-names').value.split(/\r?\n/).map(name => name.trim()).filter(Boolean);
    }
    function preview() {
        if (editingId === null) {
            const names = customGroupNames();
            el('campaign-count').disabled = names.length > 0;
            if (names.length) el('campaign-count').value = names.length;
        }
        const count = Number(el('campaign-count').value) || 0;
        const limit = Number(el('campaign-limit').value) || 0;
        const perGroup = el('campaign-limit-scope').value === 'group';
        const sessions = el('campaign-sessions').selectedOptions.length;
        el('campaign-session-count').textContent = `${sessions} selecionadas`;
        el('campaign-limit-explanation').textContent = perGroup
            ? `Meta de ${limit} leads por grupo: o Grupo 1 recebe até ${limit} primeiro; só então o sistema passa ao Grupo 2. Total máximo em 24h: ${count * limit}.`
            : `Até ${limit} adições a cada 24h, divididas entre os ${count} grupos.`;
        el('campaign-preview').textContent = `${count} grupos · ${sessions} sessões · até ${perGroup ? count * limit : limit} adições/24h · ${el('campaign-warming').value === 'yes' ? 'com aquecimento' : 'sem aquecimento'}`;
    }
    function visibleSessionOptions() {
        const query = String(el('campaign-session-search')?.value || '').trim().toLocaleLowerCase('pt-BR');
        const available = [...el('campaign-sessions').options].filter(option => !option.disabled);
        const shown = available.filter(option => !query || `${option.dataset.name} ${option.dataset.phone} ${option.value}`.toLocaleLowerCase('pt-BR').includes(query));
        return {query, available, shown};
    }
    function renderSessions() {
        const {query, available, shown} = visibleSessionOptions();
        el('campaign-session-available').textContent = `${shown.length} de ${available.length} disponíveis`;
        el('campaign-session-apply').disabled = !shown.length;
        el('campaign-session-options').innerHTML = shown.map(option => `<label class="gc-session"><input type="checkbox" value="${esc(option.value)}" ${option.selected ? 'checked' : ''}><span class="gc-session-identity"><strong>${esc(option.dataset.name)}</strong><small>${esc(option.dataset.phone)}</small></span><span class="gc-session-state">Disponível</span></label>`).join('') || `<p>${query ? 'Nenhuma sessão disponível encontrada.' : 'Nenhuma sessão disponível no momento.'}</p>`;
        preview();
    }
    async function loadSessions() {
        if (sessionRequest) return sessionRequest;
        sessionRequest = refreshSessions();
        try { await sessionRequest; }
        catch (error) {
            el('campaign-session-available').textContent = 'Disponibilidade não verificada';
            if (!el('campaign-sessions').options.length) {
                el('campaign-session-options').textContent = 'Não foi possível carregar as sessões. Use Atualizar ou abra a tarefa novamente.';
            }
            throw error;
        }
        finally { sessionRequest = null; }
    }
    async function refreshSessions() {
        const [data, locksResponse] = await Promise.all([
            api('/session-options'),
            fetch('/api/tasks/blocked-sessions', {cache:'no-store'}),
        ]);
        if (!locksResponse.ok) throw new Error('Não foi possível verificar quais sessões estão disponíveis');
        const taskData = await locksResponse.json();
        const occupied = new Set([...(taskData.reserved_sessions || []), ...(taskData.blocked_sessions || [])].map(String));
        for (const task of data.reservations) {
            if (task.id !== editingId) for (const name of task.sessions) occupied.add(name);
        }
        const selected = new Set(Array.from(el('campaign-sessions').selectedOptions, option => option.value));
        el('campaign-sessions').innerHTML = (data.sessions || []).map((s, index) => {
            const unavailable = s.active === false || (s.status && s.status !== 'active') || occupied.has(String(index)) || occupied.has(s.session_name);
            const name = [s.first_name, s.last_name].filter(Boolean).join(' ').trim() || s.name || s.username || s.session_name || 'Sem nome';
            const phone = s.phone ? String(s.phone) : 'Telefone não informado';
            sessionLabels.set(s.session_name, name === s.session_name ? (s.phone ? 'Conta ' + s.phone : name.replace(/^Contas_55_/, 'Conta ')) : name);
            return `<option data-name="${esc(name)}" data-phone="${esc(phone)}" value="${esc(s.session_name)}" ${unavailable ? 'disabled' : ''} ${selected.has(s.session_name) && !unavailable ? 'selected' : ''}>${esc(name)} · ${esc(phone)}${unavailable ? ' — indisponível' : ''}</option>`;
        }).join('');
        renderSessions();
    }
    function resetEditor() {
        editingId = null;
        el('campaign-import-options').hidden = true;
        el('campaign-current-leads').textContent = 'Você pode importar agora ou ao editar a tarefa.';
        selectedImages = [];
        selectedGroupImage = [];
        pendingGroupImages = [];
        selectedDescriptions = [];
        el('campaign-images-status').textContent = '';
        el('campaign-group-image-status').textContent = '';
        el('campaign-descriptions-status').textContent = '';
        el('campaign-create-form').reset();
        el('campaign-count').disabled = false;
        el('campaign-names').disabled = false;
        el('campaign-names-file').disabled = false;
        el('campaign-dedup').disabled = false;
        el('campaign-editor-title').textContent = 'Criar uma tarefa';
        el('campaign-save-button').textContent = 'Salvar tarefa';
        el('campaign-cancel-edit').hidden = true;
        el('campaign-edit-note').hidden = true;
        el('campaign-warm-fields').hidden = true;
        for (const option of el('campaign-sessions').options) option.selected = false;
        renderSessions();
    }
    async function editTask(task) {
        if (savingTask) return;
        const previousId = editingId;
        editingId = task.id;
        try { await loadSessions(); }
        catch (error) { editingId = previousId; throw error; }
        if (savingTask) return;
        el('campaign-leads-file').value = '';
        el('campaign-import-options').hidden = true;
        el('campaign-create-form').querySelector('[name="campaign-import-mode"][value="append"]').checked = true;
        el('campaign-current-leads').textContent = (task.active_lead_count ?? task.lead_count ?? 0).toLocaleString('pt-BR') + ' contatos ativos nesta tarefa' + (task.lead_source ? ' · ' + task.lead_source.filename : '');
        el('campaign-names').value = task.groups.map(group => group.title).join('\n');
        el('campaign-names').disabled = true;
        el('campaign-names-file').disabled = true;
        const settings = task.settings;
        selectedImages = [...(settings.images || [])];
        selectedGroupImage = settings.group_images || (settings.group_image ? [settings.group_image] : []);
        pendingGroupImages = [];
        selectedDescriptions = [...(settings.descriptions || [])];
        el('campaign-images').value = '';
        el('campaign-images-status').textContent = `${selectedImages.length} imagens salvas`;
        el('campaign-group-image').value = '';
        el('campaign-group-image-status').textContent = selectedGroupImage.length ? `${selectedGroupImage.length} imagens dos grupos salvas` : '';
        el('campaign-descriptions-file').value = '';
        el('campaign-descriptions-status').textContent = selectedDescriptions.length ? `${selectedDescriptions.length} descrições salvas` : '';
        const fields = {name:task.name, count:task.groups.length, limit:settings.daily_limit,
            parallel:'yes', 'limit-scope':settings.limit_scope, dedup:settings.dedup, 'delay-min':settings.delay_min ?? settings.delay ?? 60, 'delay-max':settings.delay_max ?? settings.delay ?? 60,
            admin:(settings.admin_usernames || [settings.admin_username].filter(Boolean)).join('\n'),
            warming:settings.warming ? 'yes' : 'no', phrases:settings.messages.join('\n'),
            'warm-days':settings.warm_days, 'warm-interval':settings.warm_interval};
        for (const [field, value] of Object.entries(fields)) el('campaign-' + field).value = value;
        for (const option of el('campaign-sessions').options) option.selected = settings.sessions.includes(option.value) && !option.disabled;
        el('campaign-count').disabled = true;
        el('campaign-dedup').disabled = Object.values(task.counts).some(count => count > 0);
        el('campaign-editor-title').textContent = `Editar tarefa #${task.id}`;
        el('campaign-save-button').textContent = 'Salvar alterações';
        el('campaign-cancel-edit').hidden = false;
        el('campaign-edit-note').hidden = false;
        el('campaign-warm-fields').hidden = !settings.warming;
        renderSessions();
        reveal('campaign-builder');
    }
    async function load() {
        const current = ++version;
        const taskId = selectedTaskId;
        loadingTasks++;
        try {
            const data = await api(taskId === null ? '?view=compact' : `?view=compact&task=${taskId}`);
            if (current !== version) return;
            snapshot = data;
            if (taskLoadFailed) el('campaign-status').textContent = '';
            taskLoadFailed = false;
            if (!viewInitialized) {
                reveal(data.campaigns.length ? 'campaign-monitor' : 'campaign-builder');
            }
            el('campaign-task-summary').textContent = `${data.campaigns.length} tarefa(s) · ${data.campaigns.filter(task => task.status === 'running').length} em execução`;
            const overview = el('campaign-overview');
            const totals = data.campaigns.reduce((sum, task) => ({
                running: sum.running + Number(task.status === 'running'),
                added: sum.added + (task.counts.added || 0),
                pending: sum.pending + (task.counts.unknown || 0)
            }), {running: 0, added: 0, pending: 0});
            if (overview) overview.innerHTML = `<div><span>Tarefas</span><strong>${data.campaigns.length}</strong><small>no seu painel</small></div><div><span>Em execução</span><strong>${totals.running}</strong><small>tarefas ativas</small></div><div><span>Adições confirmadas</span><strong>${totals.added.toLocaleString('pt-BR')}</strong><small>histórico das tarefas</small></div><div><span>Sem confirmação</span><strong>${totals.pending.toLocaleString('pt-BR')}</strong><small>resultados a verificar</small></div>`;
            // Preserve forms while the user is editing a group.
            if (groupActionSubmitting || (el('campaign-list').contains(document.activeElement) && document.activeElement.matches('input')) || [...el('campaign-list').querySelectorAll('input[name="password"]')].some(input => input.value)) return;
            const openDetails = new Set([...el('campaign-list').querySelectorAll('details[open][data-detail]')].map(detail => detail.dataset.detail));
            const logScroll = new Map([...el('campaign-list').querySelectorAll('.gc-history')].map(history => [history.dataset.detail, history.querySelector('.gc-log-list')?.scrollTop || 0]));
            el('campaign-list').innerHTML = data.campaigns.map(task => {
                const draining = task.status !== 'running' && (data.active_worker_ids || []).includes(task.id);
                const busy = draining || task.status === 'running';
                const stateLabel = draining ? 'Pausando…' : task.execution_state === 'reconciling' ? 'Verificando resultados' : labels[task.status] || task.status;
                const editHint = draining ? 'Aguardando as operações em curso. A edição será liberada automaticamente.' : 'Pause para editar as configurações.';
                const adminRepairBlocked = busy;
                const counts = task.counts;
                const leadProgress = task.lead_progress || {total: task.lead_count || 0, remaining: null, completed: null};
                taskLogCounts.set(task.id, counts);
                if (!task.summary_only) rememberEvents(task.id, task.events, task.logs_cleared_through || 0);
                const perGroup = task.settings.limit_scope === 'group';
                const dailyGoal = perGroup ? task.groups.reduce((sum, group) => sum + group.daily_limit, 0) : task.settings.daily_limit;
                const dailyAdded = task.groups.reduce((sum, group) => sum + (group.today_added || 0), 0);
                const focus = perGroup ? task.groups.find(group => group.status !== 'error' && (group.today_added || 0) < group.daily_limit) : null;
                const sessionWaits = task.session_waits || [];
                const readySessions = Math.max(0, (task.settings.sessions || []).length - sessionWaits.length);
                const spamAlert = sessionWaits.length ? `<details class="gc-alert gc-session-alert" data-detail="waits-${task.id}"><summary>⚠️ ${readySessions} sem espera registrada · ${sessionWaits.length} em espera/revisão <span>Ver detalhes</span></summary><p>Contas em espera ficam fora da rodada. FloodWait informa quando uma nova consulta pode ser tentada, sem garantir liberação. Falhas de autorização exigem reconectar a sessão; spam e contas congeladas precisam de revisão no Telegram.</p><ul>${sessionWaits.map(wait => `<li><strong>${esc(wait.name)}</strong> — ${esc(sessionWaitLabel(wait))}${wait.kind ? ` · ${esc(wait.kind)}` : ''}${wait.reason ? ` · ${esc(wait.reason)}` : ''}</li>`).join('')}</ul></details>` : `<p class="gc-session-summary">${(task.settings.sessions || []).length} sessões configuradas · nenhuma em espera</p>`;
                return `<section class="card task-card-modern gc-task" data-task-id="${task.id}" data-status="${esc(task.status)}" data-search="${esc((task.name + ' #' + task.id).toLocaleLowerCase('pt-BR'))}">
                    <details class="gc-task-disclosure" data-detail="task-${task.id}">
                    <summary class="gc-task-row">
                        <span class="gc-row-name"><span class="gc-task-id">#${task.id} · ${task.groups.length} grupos</span><h3>${esc(task.name)}</h3></span>
                        <span class="gc-badge ${esc(draining || task.execution_state === 'reconciling' ? 'warming' : task.status)}">${esc(stateLabel)}</span>
                        <span class="gc-row-progress"><span>${dailyAdded.toLocaleString('pt-BR')} / ${dailyGoal.toLocaleString('pt-BR')} <small>neste ciclo · ${percent(dailyAdded, dailyGoal)}%</small></span><progress max="${Math.max(1, dailyGoal)}" value="${Math.min(dailyAdded, dailyGoal)}" aria-label="Meta do ciclo de ${esc(task.name)}"></progress></span>

                        <span class="gc-row-indicator" title="${sessionWaits.length} sessões em espera${task.error ? ' · Tarefa com erro' : ''}">${task.error ? 'Erro' : sessionWaits.length ? '⚠ ' + sessionWaits.length : ''}</span>
                        <span class="gc-row-toggle" aria-hidden="true">→</span>
                    </summary>
                    ${task.summary_only ? '<p class="gc-task-body" data-task-loading role="status">Carregando detalhes da tarefa…</p>' : `<div class="gc-task-body">
                    <div class="gc-task-actionbar"><div class="gc-task-actions">${task.status === 'running' ? `<button class="btn btn-warning" data-action="pause" data-id="${task.id}">Pausar tarefa</button>` : `<button class="btn btn-primary" data-action="start" data-id="${task.id}" ${busy || !task.groups.length ? 'disabled' : ''}>${draining ? 'Pausando…' : 'Iniciar tarefa'}</button>`}<button type="button" class="btn gc-edit-task" data-action="edit" data-id="${task.id}" ${busy || !task.groups.length ? 'disabled' : ''} title="${busy ? editHint : 'Editar nome, sessões, metas e contatos'}">Editar tarefa</button><button type="button" class="btn" data-action="copy-links" data-id="${task.id}" ${task.groups.some(group => groupShareLink(group)) ? '' : 'disabled'}>Copiar links</button></div>${busy ? `<small>${editHint}</small>` : ''}</div>
                    <div class="gc-operation-summary">
                        <div class="gc-remaining"><span>Contatos restantes</span><strong data-lead-remaining="${task.id}">${leadProgress.remaining == null ? '—' : leadProgress.remaining.toLocaleString('pt-BR')}</strong><small><b data-lead-completed="${task.id}">${leadProgress.completed == null ? '—' : leadProgress.completed.toLocaleString('pt-BR')}</b> concluídos de <b data-lead-total="${task.id}">${leadProgress.total.toLocaleString('pt-BR')}</b> contatos</small><small>${task.settings.dedup === 'group' ? 'Baixa após confirmar em todos os grupos.' : 'Baixa a cada adição confirmada.'}</small></div>
                        <div class="gc-current-destination"><span>Próximo grupo</span><strong>${focus ? esc(focus.title) : dailyGoal > 0 && dailyAdded >= dailyGoal ? 'Meta do ciclo concluída' : 'Distribuição entre grupos'}</strong><small>${task.settings.sessions.length} sessões · ${(task.active_sessions || []).length} em andamento${sessionWaits.length ? ` · ${sessionWaits.length} em espera` : ''}</small><small>Intervalo de ${task.settings.delay_min ?? task.settings.delay ?? 60} a ${task.settings.delay_max ?? task.settings.delay ?? 60}s por sessão</small></div>
                        <div class="gc-result-totals"><div><span>Adições confirmadas</span><strong data-task-count="${task.id}" data-count-key="added">${counts.added || 0}</strong></div><div><span>Não adicionados</span><strong data-task-count="${task.id}" data-count-key="failed">${counts.failed || 0}</strong></div><div><span>Sem confirmação</span><strong data-task-count="${task.id}" data-count-key="unknown">${counts.unknown || 0}</strong></div><div><span>Em processamento</span><strong data-task-count="${task.id}" data-count-key="sending">${counts.sending || 0}</strong></div><div><span>Duplicados</span><strong data-task-count="${task.id}" data-count-key="skipped">${counts.skipped || 0}</strong></div></div>
                    </div>
                    ${sessionWaits.length ? spamAlert : ''}
                    ${task.execution_reason ? `<div class="gc-alert gc-execution-notice" role="status"><strong>Verificando resultados anteriores</strong><p>${esc(task.execution_reason)}</p></div>` : ''}
                    <nav class="gc-task-panel-nav" role="tablist" aria-label="Seções da tarefa">${[['activity','Atividade'],['groups','Grupos de destino'],['settings','Contatos e configurações']].map(([name,label]) => `<button type="button" role="tab" id="task-${task.id}-${name}-tab" data-task-panel="${name}" aria-controls="task-${task.id}-${name}" aria-selected="${name === (taskPanels.get(task.id) || 'activity')}">${label}</button>`).join('')}</nav>
                    ${task.error ? `<p class="gc-alert" role="alert">${esc(task.error)}</p>` : ''}
                    <details class="gc-history" data-detail="events-${task.id}"><summary><span>Atividade da tarefa</span><span class="gc-live-state" data-state="${streamState}">${streamLabels[streamState]}</span><span class="gc-badge gc-log-count">${(liveEvents.get(task.id) || []).length}</span></summary><div class="gc-log-toolbar"><input type="search" data-log-search="${task.id}" placeholder="Buscar conta, grupo ou contato…" aria-label="Buscar na atividade" value="${esc(logFilters.get(task.id)?.query || '')}"><select data-log-tone="${task.id}" aria-label="Filtrar atividade">${[['','Tudo'],['info','Etapas'],['success','Adições confirmadas'],['warning','Atenção'],['waiting','Aguardando']].map(([value,label]) => `<option value="${value}" ${logFilters.get(task.id)?.tone === value ? 'selected' : ''}>${label}</option>`).join('')}</select><button type="button" class="btn gc-clear-logs" data-action="clear-logs" data-id="${task.id}" title="Limpar apenas os registros exibidos. Novas atividades continuam ao vivo.">Limpar</button></div><small class="gc-activity-sync"></small><div class="gc-live-content">${renderHistory(liveEvents.get(task.id), logFilters.get(task.id), counts)}</div></details>
                    <details class="gc-controls" data-detail="controls-${task.id}"><summary>Contatos e configurações <span>${task.lead_count || 0} contatos · delay ${task.settings.delay_min ?? task.settings.delay ?? 60}–${task.settings.delay_max ?? task.settings.delay ?? 60}s</span></summary><div class="gc-controls-body">
                    <div class="gc-secondary-actions">                    <button class="btn btn-danger" data-action="delete" data-id="${task.id}" ${busy ? 'disabled' : ''}>Excluir tarefa</button></div>
                    <p class="info">${task.lead_source || task.lead_count ? `Arquivo desta tarefa: <strong>${esc(task.lead_source?.filename || 'Base de leads salva')}</strong> · ${task.active_lead_count ?? task.lead_count} contatos ativos · ${task.excluded_lead_count || 0} removidos da base ativa por referência inválida ou conta desativada` : 'Esta tarefa está sem arquivo próprio. Importe os contatos para habilitar as adições; a lista compartilhada antiga não será usada.'}</p>
                    <button type="button" class="btn btn-primary" data-action="import-leads" data-id="${task.id}" ${busy ? 'disabled' : ''}>Importar arquivo desta tarefa</button><a class="btn btn-primary gc-export-leads" href="/api/group-campaigns/${task.id}/leads/export" download="leads-tarefa-${task.id}.json">Exportar base limpa (JSON)</a><small>Importe este JSON em outro login. Contas desativadas são excluídas; referências não resolvidas e o arquivo original são preservados.</small>

                    ${!task.groups.length ? '<p class="info">Esta tarefa não tem mais grupos. O histórico foi mantido; você pode excluir a tarefa quando quiser.</p>' : ''}
                    ${busy ? `<p class="info gc-note">${task.status === 'running' ? 'Para editar, excluir ou substituir grupos, pause esta tarefa e aguarde a ação atual terminar.' : 'Esta tarefa já está pausada. Aguardando a operação em andamento terminar para liberar as alterações automaticamente.'}</p>` : ''}
                    <form data-settings="${task.id}" class="gc-upload gc-delay-settings"><div class="form-group"><label>Delay mínimo (segundos)<input name="delay_min" type="number" min="1" max="3600" required value="${task.settings.delay_min ?? task.settings.delay ?? 60}" ${busy ? 'disabled' : ''}></label></div><div class="form-group"><label>Delay máximo (segundos)<input name="delay_max" type="number" min="1" max="3600" required value="${task.settings.delay_max ?? task.settings.delay ?? 60}" ${busy ? 'disabled' : ''}></label></div><button class="btn btn-primary" ${busy ? 'disabled' : ''}>Salvar delay</button></form><small>Pause a tarefa para ajustar. Para delay fixo, informe o mesmo valor nos dois campos. No modo simultâneo, o intervalo vale por sessão. O tempo de resposta e as esperas exigidas pelo Telegram continuam valendo.</small>
                    ${task.settings.limit_scope === 'task' ? `<form data-settings="${task.id}" class="gc-upload"><div class="form-group"><label>Limite por ciclo de 24h de todos os grupos juntos<input name="daily_limit" type="number" value="${task.settings.daily_limit}" min="1" max="10000" required ${busy ? 'disabled' : ''}></label></div><button class="btn btn-primary" ${busy ? 'disabled' : ''}>Salvar limite</button></form>` : ''}
                    <p class="info gc-note">${counts.unresolved || 0} referências não resolvidas preservadas · ${task.settings.warming ? 'Com aquecimento' : 'Sem aquecimento'} · ${task.settings.dedup === 'task' ? 'Um grupo por lead' : 'Uma vez por grupo'}</p>
                    ${task.groups.some(group => group.channel_id && group.creator) ? `<div class="gc-admin-repair"><button type="button" class="btn btn-primary" data-action="repair-admins" data-id="${task.id}" ${adminRepairBlocked || adminRepairs.has(task.id) ? 'disabled' : ''}>${adminRepairs.has(task.id) ? 'Atualizando administradores…' : 'Dar admin total em todos os grupos'}</button>${adminRepairBlocked && !adminRepairs.has(task.id) ? '<small>Pause esta tarefa e aguarde o executor dela parar.</small>' : ''}</div>` : ''}
                    </div></details>

                    <details class="gc-group-list" data-detail="groups-${task.id}"><summary>Grupos de destino <span class="gc-badge">${task.groups.length}</span></summary><div class="gc-group-grid">
                    ${task.groups.map(group => `<details class="gc-group ${group.status === 'error' ? 'gc-group-error' : ''} ${focus?.id === group.id ? 'gc-focused' : ''}" data-detail="group-${group.id}">
                        <summary><span><span class="gc-group-title">${esc(group.title)}</span><small>${group.members?.count != null ? `${Number(group.members.count).toLocaleString('pt-BR')} membros no grupo · ` : ''}${group.added} adicionados pela tarefa · cota usada no ciclo: ${group.today}${task.settings.limit_scope === 'group' ? '/' + group.daily_limit : ''}</small>${group.status === 'error' ? `<span class="gc-group-error-message" role="status">${esc(group.review_label || 'Grupo indisponível')}: ${esc(group.error || 'Revise o acesso e as permissões deste grupo.')}</span>` : ''}${perGroup ? progress(group.today_added || 0, group.daily_limit, 'Meta do grupo · 24 horas') : ''}${group.quota_resets_at ? `<small>Ciclo renova em ${esc(new Date(group.quota_resets_at * 1000).toLocaleString('pt-BR'))}</small>` : '<small>O ciclo de 24h começa na primeira tentativa.</small>'}${group.unconfirmed ? `<small class="gc-reserved">${group.unconfirmed} sem confirmação · não bloqueiam novas adições</small>` : ''}${group.today > (group.today_added || 0) ? `<small class="gc-reserved">${group.today - (group.today_added || 0)} vaga(s) reservada(s) por envios em andamento</small>` : ''}</span><span class="gc-badge ${esc(group.status)}">${esc(group.status === 'error' ? group.review_label || 'Grupo indisponível' : labels[group.status] || group.status)}</span><i class="fas fa-chevron-down" aria-hidden="true"></i></summary>
                        <div class="gc-group-content">
                        ${group.channel_id ? `<div class="gc-members"><p><strong>Membros no Telegram: ${group.members?.count != null ? Number(group.members.count).toLocaleString('pt-BR') : 'Ainda não consultado'}</strong></p>${group.members?.updated ? `<small>Consultado em ${esc(new Date(group.members.updated * 1000).toLocaleString('pt-BR'))}. Atualização automática durante a execução, com intervalo mínimo de 1 minuto.</small>` : ''}${group.members?.error ? `<p class="gc-alert">${esc(group.members.error)}</p>` : ''}<button type="button" class="btn btn-primary" data-action="members" data-id="${task.id}" data-group-id="${group.id}">Atualizar membros</button><button type="button" class="btn btn-danger" data-action="remove-deleted-members" data-id="${task.id}" data-group-id="${group.id}" ${busy ? 'disabled' : ''} title="Usa uma sessão dona ou administradora com permissão para remover membros">Remover contas excluídas</button><small>Use com a tarefa pausada. A ação procura uma sessão dona ou administradora deste grupo.</small></div>` : ''}
                        ${group.invite && /^https:\/\/t\.me\//.test(group.invite) ? `<p><a href="${esc(group.invite)}" target="_blank" rel="noopener noreferrer">Abrir grupo no Telegram ↗</a></p>` : ''}
                        ${group.error ? `<p class="gc-alert" role="alert">${esc(group.error)}</p>` : ''}
                        ${group.status === 'warming' ? `<p>Aquecimento até ${esc(new Date(group.warm_until * 1000).toLocaleString('pt-BR'))}</p>` : ''}
                        <form data-group="${group.id}" data-task="${task.id}">
                            ${task.settings.limit_scope === 'group' ? `<div class="gc-upload"><div class="form-group"><label>Leads por dia neste grupo<input name="daily_limit" type="number" value="${group.daily_limit}" min="1" max="10000" required ${busy ? 'disabled' : ''}></label></div><button class="btn btn-primary" name="action" value="limit" ${busy ? 'disabled' : ''}>Salvar limite</button></div>` : ''}
                            <details class="gc-replace" data-detail="replace-${group.id}" ${group.status === 'error' ? 'open' : ''}><summary>Trocar grupo banido ou indisponível</summary><p>${task.status === 'running' ? 'Pause esta tarefa para trocar o grupo.' : busy ? 'Tarefa pausada. Aguarde o encerramento da operação atual.' : 'Tarefa pausada. Você já pode substituir este grupo.'} O histórico de leads, a posição na rotação de imagens e a cota usada no ciclo são mantidos.</p>
                            <div class="form-group"><label>Nome do novo grupo<input name="title" value="${esc(group.title)}" maxlength="100" ${busy ? 'disabled' : ''}></label></div>
                            <div class="form-group"><label>Link de um grupo existente (opcional)<input name="reference" placeholder="https://t.me/+..." ${busy ? 'disabled' : ''}></label><small>Deixe vazio para criar um novo grupo quando iniciar a tarefa.</small></div>
                            <button class="btn btn-primary" name="action" value="replace" ${busy ? 'disabled' : ''}>Substituir grupo</button><button class="btn btn-primary" name="action" value="replace-banned" ${busy ? 'disabled' : ''}>Trocar grupo banido</button><small>A troca afeta apenas este grupo da tarefa. O grupo anterior não será excluído do Telegram.</small></details>
                        </form>${ownershipControls(task, group, busy)}${deletionControls(task, group, busy)}</div>
                    </details>`).join('')}</div></details>

                    </div>`}
                    </details>
                </section>`;
            }).join('') || '<div class="gc-empty"><i class="fas fa-layer-group" aria-hidden="true"></i><h3>Sua primeira tarefa começa aqui</h3><p>Escolha os grupos e as sessões. Depois de salvar, ela aparecerá neste espaço.</p><button class="btn btn-primary" type="button" data-reveal="campaign-builder">Criar minha primeira tarefa</button></div>';
            if (selectedTaskId !== null && !data.campaigns.some(task => task.id === selectedTaskId)) {
                selectedTaskId = null;
                const url = new URL(window.location.href);
                url.searchParams.delete('group_task');
                window.history.replaceState(window.history.state, '', url);
                el('campaign-status').textContent = 'Esta tarefa não está mais disponível. Você voltou à lista.';
            }
            updateClocks();
            el('campaign-list').querySelectorAll('details[data-detail]').forEach(detail => detail.open = openDetails.has(detail.dataset.detail));
            applyTaskView();
            syncLogStream();
            updateActivitySync();
            el('campaign-list').querySelectorAll('.gc-history').forEach(history => {
                const list = history.querySelector('.gc-log-list');
                if (list) list.scrollTop = logScroll.get(history.dataset.detail) || 0;
            });
        } catch (error) {
            if (current !== version) return;
            taskLoadFailed = true;
            console.error('Falha ao carregar tarefas de grupos:', error);
            el('campaign-status').textContent = error.message;
            el('campaign-task-summary').textContent = 'Não foi possível carregar as tarefas. Clique em Atualizar para tentar novamente.';
            const loading = el('campaign-list').querySelector(`[data-task-id="${taskId}"] [data-task-loading]`);
            if (loading) loading.textContent = 'Não foi possível abrir esta tarefa agora. Volte à lista e tente novamente.';
            if (!el('campaign-list').children.length) el('campaign-list').innerHTML = '<p class="gc-alert" role="alert">As tarefas não foram carregadas. Use Atualizar para tentar novamente.</p>';
        } finally {
            loadingTasks--;
        }
    }
    async function submit(form, work, reportError = message => notice(message, true)) {
        const buttons = [...form.querySelectorAll('button')];
        buttons.forEach(button => button.disabled = true);
        try { await work(); } catch (error) { reportError(error.message); }
        finally { buttons.forEach(button => button.disabled = false); }
    }
    function initializeCampaigns() {
        if (!el('comingSoon') || el('comingSoon').dataset.campaignInitialized) return;
        el('comingSoon').dataset.campaignInitialized = 'true';
        // A browser can still have the previous HTML when updated JS arrives.
        // Build the new navigation before registering its event handlers.
        if (!el('campaign-task-navigation')) {
            const navigation = document.createElement('nav');
            navigation.id = 'campaign-task-navigation';
            navigation.className = 'gc-task-navigation';
            navigation.hidden = true;
            navigation.setAttribute('aria-label', 'Navegação da tarefa');
            navigation.innerHTML = '<button type="button" id="campaign-task-back" class="btn">← Todas as tarefas</button><span>Painel da tarefa</span>';
            el('campaign-monitor').prepend(navigation);
        }
        el('comingSoon').addEventListener('click', event => {
            const button = event.target.closest('[data-reveal]');
            if (button) {
                if (button.dataset.reveal === 'campaign-monitor' && selectedTaskId !== null) selectTask(null);
                reveal(button.dataset.reveal);
            }
            const panelButton = event.target.closest('[data-task-panel]');
            if (panelButton) {
                const task = panelButton.closest('.gc-task');
                taskPanels.set(Number(task.dataset.taskId), panelButton.dataset.taskPanel);
                applyTaskPanel(task);
            }
            const panelHeading = event.target.closest('.gc-history > summary, .gc-controls > summary, .gc-group-list > summary');
            if (panelHeading && selectedTaskId !== null) event.preventDefault();
            const row = event.target.closest('.gc-task-row');
            if (row) {
                event.preventDefault();
                if (selectedTaskId === null) selectTask(Number(row.closest('.gc-task').dataset.taskId));
            }
        });
        el('comingSoon').addEventListener('keydown', event => {
            const button = event.target.closest('[data-task-panel]');
            if (!button || !['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
            event.preventDefault();
            const buttons = [...button.closest('[role="tablist"]').querySelectorAll('[role="tab"]')];
            const index = buttons.indexOf(button);
            const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length;
            buttons[next].click();
            buttons[next].focus();
        });
        el('campaign-task-back').addEventListener('click', () => selectTask(null));
        window.addEventListener('popstate', () => {
            const next = taskFromUrl();
            if (snapshot) selectTask(next, false);
            else selectedTaskId = next;
        });
        el('campaign-new').addEventListener('click', async () => {
            if (savingTask) return;
            resetEditor();
            reveal('campaign-builder');
            try { await loadSessions(); } catch (error) { notice(error.message, true); }
        });
        el('campaign-task-search').addEventListener('input', filterTasks);
        el('campaign-task-filter').addEventListener('change', filterTasks);
        el('campaign-cancel-edit').addEventListener('click', () => { resetEditor(); reveal('campaign-monitor'); });
        el('campaign-create-form').addEventListener('input', preview);
        el('campaign-create-form').addEventListener('change', preview);
        el('campaign-create-form').addEventListener('invalid', event => {
            const label = event.target.labels?.[0]?.textContent || 'Campo inválido';
            el('campaign-save-status').textContent = `${label}: ${event.target.validationMessage}`;
        }, true);
        el('campaign-session-options').addEventListener('change', event => {
            const option = [...el('campaign-sessions').options].find(option => option.value === event.target.value);
            if (option) option.selected = event.target.checked;
            preview();
        });
        el('campaign-session-search').addEventListener('input', renderSessions);
        el('campaign-session-apply').addEventListener('click', () => {
            const {shown} = visibleSessionOptions();
            const count = Number(el('campaign-session-quantity').value);
            if (!Number.isInteger(count) || count < 1 || count > shown.length) {
                notice(`Informe quantas sessões usar (de 1 a ${shown.length}).`, true);
                return;
            }
            const picked = new Set(shown.slice(0, count));
            for (const option of el('campaign-sessions').options) option.selected = picked.has(option);
            renderSessions();
        });
        const sessionList = el('campaign-session-options');
        let drag = null;
        sessionList.addEventListener('pointerdown', event => {
            if (event.pointerType !== 'mouse' || event.button !== 0) return;
            const input = event.target.closest('.gc-session')?.querySelector('input');
            const options = new Map([...el('campaign-sessions').options].map(option => [option.value, option]));
            drag = input ? {input, options, checked:!input.checked, visited:new Set(), moved:false} : null;
        });
        sessionList.addEventListener('pointermove', event => {
            if (!drag || !(event.buttons & 1)) return;
            const input = event.target.closest('.gc-session')?.querySelector('input');
            if (!input || (!drag.moved && input === drag.input)) return;
            drag.moved = true;
            for (const item of [drag.input, input]) {
                if (drag.visited.has(item)) continue;
                drag.visited.add(item);
                const option = drag.options.get(item.value);
                if (!option || option.disabled) continue;
                item.checked = option.selected = drag.checked;
            }
            preview();
        });
        window.addEventListener('pointerup', () => {
            const completed = drag;
            setTimeout(() => { if (drag === completed) drag = null; }, 0);
        });
        window.addEventListener('pointercancel', () => { drag = null; });
        sessionList.addEventListener('click', event => {
            if (drag?.moved) event.preventDefault();
        }, true);
        preview();
        el('campaign-leads-file').addEventListener('change', () => {
            el('campaign-import-options').hidden = editingId === null || !el('campaign-leads-file').files.length;
            const file = el('campaign-leads-file').files[0];
            if (file) el('campaign-current-leads').textContent = `${file.name} selecionado. Clique em Salvar para importar os leads nesta tarefa.`;
        });
        el('campaign-images-clear').addEventListener('click', () => {
            selectedImages = [];
            el('campaign-images').value = '';
            el('campaign-images-status').textContent = 'Nenhuma imagem selecionada';
        });
        el('campaign-images').addEventListener('change', () => {
            el('campaign-images-status').textContent = [...el('campaign-images').files].map(file => file.name).join(', ');
        });
        for (const id of ['campaign-group-image', 'campaign-group-folder']) {
            el(id).addEventListener('change', () => {
                pendingGroupImages = [...el(id).files].filter(file => /\.(jpe?g|png|webp)$/i.test(file.name))
                    .sort((a, b) => (a.webkitRelativePath || a.name).localeCompare(b.webkitRelativePath || b.name, 'pt-BR', {numeric:true}));
                el(id === 'campaign-group-image' ? 'campaign-group-folder' : 'campaign-group-image').value = '';
                el('campaign-group-image-status').textContent = pendingGroupImages.length ? `${pendingGroupImages.length} imagens em rotação: ${pendingGroupImages.map(file => file.name).join(', ')}` : 'Nenhuma imagem compatível selecionada';
            });
        }

        el('campaign-descriptions-file').addEventListener('change', async event => {
            const file = event.target.files[0];
            if (!file) return;
            try {
                if (file.size > 1024 * 1024) throw new Error('O arquivo de descrições deve ter até 1 MB.');
                const text = await file.text();
                const blocks = text.replace(/\r/g, '').split(/\n\s*\n/).map(item => item.trim()).filter(Boolean);
                selectedDescriptions = (blocks.length > 1 ? blocks : text.split(/\r?\n/)).map(item => item.trim()).filter(Boolean).slice(0, 30);
                if (!selectedDescriptions.length) throw new Error('O arquivo não contém descrições válidas.');
                el('campaign-descriptions-status').textContent = `${selectedDescriptions.length} descrições carregadas`;
            } catch (error) { selectedDescriptions = []; el('campaign-descriptions-status').textContent = ''; notice(error.message, true); }
        });
        el('campaign-warming').addEventListener('change', () => {
            el('campaign-warm-fields').hidden = el('campaign-warming').value !== 'yes';
        });
        el('campaign-sessions').addEventListener('change', () => {
            el('campaign-session-count').textContent = `${el('campaign-sessions').selectedOptions.length} selecionadas`;
        });
        el('campaign-names-file').addEventListener('change', async event => {
            const file = event.target.files[0];
            if (!file) return;
            try {
                if (file.size > 1024 * 1024) throw new Error('O arquivo de nomes deve ter até 1 MB.');
                el('campaign-names').value = await file.text();
                preview();
            } catch (error) { notice(error.message, true); }
        });
        el('campaign-phrases-file').addEventListener('change', async event => {
            const file = event.target.files[0];
            if (!file) return;
            if (file.size > 1024 * 1024) return notice('O arquivo de frases deve ter até 1 MB', true);
            el('campaign-phrases').value = await file.text();
        });
        el('campaign-create-form').addEventListener('submit', async event => {
            event.preventDefault();
            if (savingTask) return;
            const taskId = editingId;
            const fileInput = el('campaign-leads-file');
            const leadFile = fileInput.files[0];
            savingTask = true;
            fileInput.disabled = true;
            const saveStatus = el('campaign-save-status');
            saveStatus.textContent = 'Salvando tarefa…';
            try {
              await submit(event.currentTarget, async () => {
                if (leadFile && leadFile.size > 25 * 1024 * 1024) throw new Error('O arquivo de leads deve ter até 25 MB.');
                if (!el('campaign-sessions').selectedOptions.length) {
                    el('campaign-session-options').scrollIntoView({behavior:'smooth', block:'center'});
                    throw new Error('Marque pelo menos uma sessão na etapa 02.');
                }
                if (Number(el('campaign-delay-max').value) < Number(el('campaign-delay-min').value)) throw new Error('O intervalo máximo deve ser maior ou igual ao mínimo.');
                const names = taskId === null ? customGroupNames() : [];
                if (names.length > 30 || names.some(name => Array.from(name).length > 100)) throw new Error('Use até 30 nomes com no máximo 100 caracteres cada.');
                const files = [...el('campaign-images').files];
                if (files.length) {
                    if (files.length > 30 || files.some(file => file.size > 10 * 1024 * 1024) || files.reduce((sum, file) => sum + file.size, 0) > 30 * 1024 * 1024) throw new Error('Selecione até 30 imagens: 10 MB por arquivo e 30 MB no total.');
                    const data = new FormData();
                    files.forEach(file => data.append('images', file));
                    selectedImages = (await api('/images', {method:'POST', body:data})).images;
                    el('campaign-images').value = '';
                    el('campaign-images-status').textContent = `${selectedImages.length} imagens carregadas`;
                }
                if (pendingGroupImages.length) {
                    const files = pendingGroupImages;
                    if (files.length > 30 || files.some(file => file.size > 10 * 1024 * 1024) || files.reduce((sum, file) => sum + file.size, 0) > 30 * 1024 * 1024) throw new Error('Selecione até 30 imagens dos grupos: 10 MB por arquivo e 30 MB no total.');
                    const data = new FormData();
                    files.forEach(file => data.append('images', file));
                    selectedGroupImage = (await api('/images', {method:'POST', body:data})).images;
                    pendingGroupImages = [];
                    el('campaign-group-image').value = '';
                    el('campaign-group-folder').value = '';
                    el('campaign-group-image-status').textContent = `${selectedGroupImage.length} imagens dos grupos carregadas`;
                }
                const payload = {
                    images:selectedImages,
                    group_images:selectedGroupImage, descriptions:selectedDescriptions,
                    group_names:taskId === null ? names : undefined,
                    name:el('campaign-name').value, count:el('campaign-count').value, daily_limit:el('campaign-limit').value,
                    admin_usernames:el('campaign-admin').value,
                    sessions:Array.from(el('campaign-sessions').selectedOptions, option => option.value),
                    warming:el('campaign-warming').value === 'yes', messages:el('campaign-phrases').value,
                    warm_days:el('campaign-warm-days').value, warm_interval:el('campaign-warm-interval').value,
                    parallel_sessions:el('campaign-parallel').value === 'yes', delay_min:el('campaign-delay-min').value, delay_max:el('campaign-delay-max').value, dedup:el('campaign-dedup').value, limit_scope:el('campaign-limit-scope').value,
                };
                payload.import_mode = el('campaign-create-form').querySelector('[name="campaign-import-mode"]:checked').value;
                payload.lead_file_selected = Boolean(leadFile);
                const method = taskId === null ? 'POST' : 'PUT';
                let options = json(method, payload);
                if (leadFile) {
                    const body = new FormData();
                    body.append('payload', JSON.stringify(payload));
                    body.append('file', leadFile);
                    options = {method, body};
                }
                const result = await api(taskId === null ? '' : `/${taskId}`, options);
                const savedId = Number(result.id ?? taskId);
                resetEditor();
                saveStatus.textContent = '';
                const count = result.lead_count;
                const summary = Number.isInteger(count)
                    ? ` ${count.toLocaleString('pt-BR')} ${count === 1 ? 'lead vinculado' : 'leads vinculados'} à tarefa.`
                    : '';
                await load();
                reveal('campaign-monitor');
                if (el('campaign-list').querySelector(`[data-task-id="${savedId}"]`)) {
                    selectTask(savedId);
                    notice(`Tarefa #${savedId} salva.${summary}`);
                } else {
                    notice(`Tarefa #${savedId} salva.${summary} Clique em Atualizar para recarregar a lista.`);
                }
              }, message => {
                  saveStatus.textContent = message;
                  notice(message, true);
              });
            } finally {
                fileInput.disabled = false;
                savingTask = false;
            }
        });
        el('campaign-list').addEventListener('click', async event => {
            const button = event.target.closest('button[data-action]');
            if (!button) return;
            button.disabled = true;
            try {
                const id = Number(button.dataset.id);
                if (button.dataset.action === 'clear-logs') {
                    try {
                        const result = await api(`/${id}/logs/clear`, {method:'POST'});
                        rememberEvents(id, [], result.logs_cleared_through);
                        updateLogs(id);
                        notice('Logs limpos. Novos eventos continuam ao vivo.');
                    } finally { button.disabled = false; }
                    return;
                }
                if (button.dataset.action === 'import-leads') {
                    await editTask(snapshot.campaigns.find(task => task.id === id));
                    el('campaign-leads-file').focus();
                    button.disabled = false;
                    return;
                }
                if (button.dataset.action === 'members') {
                    button.textContent = 'Consultando Telegram…';
                    try {
                        const result = await api(`/${id}/groups/${button.dataset.groupId}/members`, {method:'POST'});
                        notice(result.members.error || (result.members.count != null ? `${Number(result.members.count).toLocaleString('pt-BR')} membros na última consulta ao Telegram.` : 'Consulta em andamento. Atualize novamente em instantes.'), Boolean(result.members.error));
                        document.activeElement?.blur();
                        await load();
                    } finally {
                        button.disabled = false;
                        button.textContent = 'Atualizar membros';
                    }
                    return;
                }
                if (button.dataset.action === 'repair-admins') {
                    const task = snapshot.campaigns.find(task => task.id === id);
                    if (adminRepairs.has(id)) return;
                    try {
                        if (!window.confirm(`Dar todas as permissões aos administradores atuais de todos os grupos já criados da tarefa "${task.name}"?`)) return;
                        adminRepairs.add(id);
                        button.textContent = 'Atualizando administradores…';
                        let result = await api(`/${id}/repair-admins`, {method:'POST'});
                        while (result.status === 'running') {
                            button.textContent = `Atualizando ${result.completed}/${result.total}…`;
                            await new Promise(resolve => setTimeout(resolve, 1000));
                            result = await api(`/${id}/repair-admins`);
                        }
                        const message = `Reparo concluído em ${result.successful} de ${result.total} grupo(s). ${result.updated} admin(s) atualizado(s) e ${result.unchanged} já completo(s). ${result.failures.join(' · ')}`.trim();
                        notice(message, result.failures.length > 0);
                    } finally {
                        adminRepairs.delete(id);
                        button.disabled = false;
                        button.textContent = 'Dar admin total em todos os grupos';
                        await load();
                    }
                    return;
                }
                if (button.dataset.action === 'remove-deleted-members') {
                    const task = snapshot.campaigns.find(task => task.id === id);
                    const group = task.groups.find(group => group.id === Number(button.dataset.groupId));
                    if (!window.confirm(`Remover do grupo "${group.title}" todas as contas marcadas como excluídas pelo Telegram?`)) {
                        button.disabled = false;
                        return;
                    }
                    button.textContent = 'Removendo contas…';
                    try {
                        const result = await api(`/${id}/groups/${group.id}/remove-deleted-members`, {method:'POST'});
                        notice(result.message);
                        await load();
                    } finally {
                        button.disabled = false;
                        button.textContent = 'Remover contas excluídas';
                    }
                    return;
                }
                if (button.dataset.action === 'copy-links') {
                    await copyGroupList(snapshot.campaigns.find(task => task.id === id));
                    button.disabled = false;
                    return;
                }
                if (button.dataset.action === 'edit') {
                    await editTask(snapshot.campaigns.find(task => task.id === id));
                    button.disabled = false;
                    return;
                }
                if (button.dataset.action === 'delete') {
                    const task = snapshot.campaigns.find(task => task.id === id);
                    if (!window.confirm(`Excluir a tarefa "${task.name}" e seu histórico? Os grupos no Telegram e o banco de leads serão mantidos.`)) {
                        button.disabled = false;
                        return;
                    }
                    await api(`/${id}`, {method:'DELETE'});
                    if (editingId === id) { resetEditor(); reveal('campaign-monitor'); }
                    notice('Tarefa excluída');
                    await load();
                    return;
                }
                await api(`/${button.dataset.id}/${button.dataset.action}`, {method:'POST'});
                notice(button.dataset.action === 'pause' ? 'Pausa solicitada. Aguardando a ação atual terminar.' : 'Tarefa iniciada');
                await load();
            } catch (error) { notice(error.message, true); button.disabled = false; }
        });
        el('campaign-list').addEventListener('submit', event => {
            event.preventDefault();
            const form = event.target;
            if (form.dataset.deleteGroup) {
                if (groupActionSubmitting) return;
                const task = snapshot.campaigns.find(item => item.id === Number(form.dataset.task));
                const group = task.groups.find(item => item.id === Number(form.dataset.deleteGroup));
                if (!window.confirm(`Excluir permanentemente o grupo "${group.title}" (ID Telegram: ${group.channel_id})?\n\nO grupo será apagado no Telegram para todos os participantes e removido do painel. Essa ação não pode ser desfeita.`)) return;
                groupActionSubmitting = true;
                submit(form, async () => {
                    try {
                        const result = await api(`/${task.id}/groups/${group.id}`, json('DELETE', {confirmed:true, title:group.title, channel_id:group.channel_id}));
                        if (editingId === task.id) resetEditor();
                        notice(result.message);
                    } finally {
                        groupActionSubmitting = false;
                        document.activeElement?.blur();
                        await load();
                    }
                });
                return;
            }
            if (form.dataset.owner) {
                if (groupActionSubmitting) return;
                const checkOnly = form.dataset.ownerCheck === 'true';
                const payload = checkOnly ? {} : {
                    username:form.elements.username.value,
                    password:form.elements.password.value,
                    confirmed:form.elements.confirmed.checked,
                };
                groupActionSubmitting = true;
                submit(form, async () => {
                    try {
                        const result = await api(`/${form.dataset.task}/groups/${form.dataset.owner}/ownership${checkOnly ? '/check' : ''}`, json('POST', payload));
                        notice(result.message, result.status !== 'confirmed');
                    } finally {
                        delete payload.password;
                        if (!checkOnly) {
                            form.elements.password.value = '';
                            form.elements.confirmed.checked = false;
                        }
                        groupActionSubmitting = false;
                        document.activeElement?.blur();
                        await load();
                    }
                });
                return;
            }
            const banned = event.submitter?.value === 'replace-banned';
            const replace = banned || event.submitter?.value === 'replace';
            const data = Object.fromEntries(new FormData(form));
            const taskId = form.dataset.task || form.dataset.settings;
            submit(form, async () => {
                const task = snapshot.campaigns.find(task => task.id === Number(taskId));
                if (replace) {
                    data.replace = true;
                    if (banned) data.replacement_reason = 'banned';
                    data.daily_limit ??= task.groups.find(group => group.id === Number(form.dataset.group)).daily_limit;
                }
                const path = form.dataset.group ? `/${taskId}/groups/${form.dataset.group}` : `/${taskId}/settings`;
                await api(path, json('PUT', data));
                notice(replace ? 'Grupo substituído. Clique em Iniciar para continuar o ciclo.' : 'delay_min' in data ? 'Delay atualizado. Inicie a tarefa para usar o novo intervalo.' : 'Limite atualizado');
                document.activeElement?.blur();
                await load();
            });
        });
        el('campaign-list').addEventListener('input', event => {
            const id = Number(event.target.dataset.logSearch || event.target.dataset.logTone);
            if (!id) return;
            const filter = logFilters.get(id) || {};
            if (event.target.dataset.logSearch) filter.query = event.target.value;
            else filter.tone = event.target.value;
            logFilters.set(id, filter);
            updateLogs(id);
        });
        setInterval(() => {
            if (!document.hidden && el('comingSoon').classList.contains('active') && !el('campaign-monitor').hidden) updateClocks();
        }, 1000);
        syncLogStream();
        setInterval(checkLogStream, 4000);
        document.addEventListener('visibilitychange', syncLogStream);
        document.querySelectorAll('.tab-btn').forEach(button => button.addEventListener('click', syncLogStream));
        window.addEventListener('pagehide', () => { logStream?.close(); logStream = null; streamTaskId = null; lastActivitySync = 0; });
        window.addEventListener('pageshow', syncLogStream);
        el('campaign-refresh').addEventListener('click', async () => {
            await Promise.all([load(), loadSessions().catch(error => notice(error.message, true))]);
        });
        document.querySelector('[data-tab="comingSoon"]').addEventListener('click', async () => {
            if (!loadingTasks) load();
            loadSessions().catch(error => notice(error.message, true));
        });
        if (selectedTaskId !== null && !el('comingSoon').classList.contains('active')) document.querySelector('[data-tab="comingSoon"]').click();
        if (el('comingSoon').classList.contains('active')) {
            load();
            loadSessions().catch(error => notice(error.message, true));
        }
        setInterval(() => {
            if (!loadingTasks && !document.hidden && el('comingSoon').classList.contains('active') && !el('campaign-monitor').hidden) load();
        }, 10000);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initializeCampaigns, {once:true});
    else initializeCampaigns();
})();
