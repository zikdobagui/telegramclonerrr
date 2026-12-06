# Tarefas de grupos

A aba que antes se chamava **Em breve** agora reúne criação de grupos, aquecimento e distribuição de leads. Salvar uma tarefa não executa ações no Telegram; a execução começa em **Iniciar / continuar**.

## Uso

1. No formulário de criação da tarefa, selecione seu arquivo de leads (JSON, CSV ou TXT, até 25 MB). A importação ocorre ao salvar e a lista pertence somente àquela tarefa. Também é possível criar sem arquivo e importar depois pela edição.
2. Ao editar uma tarefa, selecione outro arquivo e escolha **Adicionar à lista atual** ou **Substituir a lista atual**. Salve para aplicar. As duas opções preservam o histórico de contatos processados e não alteram as listas das outras tarefas.
3. Escolha se cada lead pode ser usado apenas uma vez na tarefa ou uma vez por grupo. Na segunda opção, a troca de um grupo conserva o histórico daquela posição da tarefa.
4. Se habilitar aquecimento, informe os dias, intervalo em minutos e frases (digitadas ou importadas de TXT, uma por linha). Cada grupo começa a receber leads depois do seu aquecimento.
5. Inicie a tarefa. A execução acontece no servidor e continua com o navegador fechado ou o computador desligado. Sem leads ou após consumir a cota, ela aguarda. Cada ciclo dura 24 horas desde a primeira tentativa; o histórico de deduplicação permanece.
6. Para alterar limites ou substituir um grupo, pause e aguarde a operação em andamento terminar. Informe o link do substituto ou deixe vazio para criar outro ao continuar. O grupo antigo não é apagado do Telegram. Os leads usados e a cota consumida continuam registrados.

## Persistência e execução

- Os dados ficam em `group_campaigns.db` no diretório de dados de cada usuário. Inclua esse banco nos backups. Não remova o banco para reiniciar uma tarefa: ele contém o histórico que impede repetições.
- Uma tarefa de grupos executa por usuário de cada vez. É possível salvar outras tarefas enquanto uma está ativa. As operações anteriores que verificam o bloqueio de sessões aguardam a pausa desta tarefa.
- A execução usa o processo único de `python app.py`, conforme o Procfile atual. O registro de workers e os bloqueios de sessões são locais a esse processo; não executar múltiplos processos de aplicação sobre o mesmo banco.
- Na inicialização do servidor, o supervisor restaura as tarefas que estavam em execução, sem login ou acesso ao painel. A cada 30 segundos, verifica executores encerrados e tenta retomar tarefas ainda ativas. Pausas feitas pelo usuário são mantidas. Pausas automáticas de versões antigas identificadas pela mensagem de reinício são restauradas.
- A retomada usa os caminhos, sessões e API salvos de cada usuário. Se a API ou as sessões estiverem indisponíveis, ou outra operação estiver usando as sessões, a tarefa aguarda e registra o motivo no histórico. Ela continua respeitando cotas, intervalos e restrições do Telegram.
- Criações interrompidas exigem revisar o Telegram e vincular o grupo existente para evitar criar uma cópia. A retomada automática não recria esses grupos e não reenvia convites de resultado incerto.
- A deduplicação utiliza ID, username e telefone disponíveis na importação, além de uma reserva única pelo ID resolvido no Telegram antes do convite. Os hashes numéricos do JSON são lidos no Python, preservando sua precisão.
- Resultados sem confirmação permanecem no histórico e o mesmo lead não é reenviado automaticamente. Eles não ocupam a cota: a tarefa continua com outros leads até atingir a meta de adições confirmadas. Envios em andamento ainda reservam vagas para controlar a concorrência. A consulta de membros pode confirmar ou descartar resultados pendentes; se uma tentativa incerta tiver funcionado, o total real poderá ultrapassar a meta. Falhas definitivas também permanecem no histórico, sem novas tentativas automáticas.
- Restrições de sessão e FloodWait fazem a execução aguardar a liberação da conta, mantendo as outras sessões disponíveis em uso. Erros de acesso a um grupo deixam esse grupo para revisão; os demais podem continuar.
- O grupo substituto precisa ser um supergrupo acessível, com permissão para gerar convite e adicionar participantes. As sessões precisam estar autorizadas. O Telegram pode recusar convites conforme as permissões e a privacidade do usuário; a resposta é verificada antes de contabilizar sucesso. Referência: [API de convite do Telegram](https://core.telegram.org/method/channels.inviteToChannel).

## Validação local

```text
python -m unittest discover -s tests -v
python -m py_compile app.py group_campaigns.py
node --check static/group_campaigns.js
```

O teste opcional `python tests/browser_group_campaigns.py` usa Playwright/Chromium e um banco temporário para conferir os formulários. Os testes não criam grupos nem adicionam pessoas no Telegram.

### Falhas de sessão e acesso

- `AuthKeyDuplicatedError`, sessão revogada, expirada ou não autorizada são falhas da conta, não evidências de queda do grupo. A sessão entra em espera de 5 minutos para nova consulta, e precisa ser reconectada quando a autorização foi invalidada. No caso de chave duplicada, interrompa o uso simultâneo do mesmo arquivo de sessão em servidores diferentes. Outras sessões disponíveis continuam.
- Convite expirado, falta de permissão e acesso privado exigem revisão de acesso. Não comprovam exclusão ou banimento do grupo. O painel distingue essa revisão de uma falha de operação e não afirma queda sem comprovação.
- Grupos salvos com falso erro de autorização são recuperados preservando identidade, histórico e metas. O motivo anterior fica registrado nos eventos.

### Origem e distribuição entre contas

A coletora atualiza os usernames públicos e salva hashes vinculados à própria sessão. Todas as contas selecionadas podem reservar contatos: cada uma resolve o username ou consulta a origem para obter sua própria referência. Hashes da coletora não são distribuídos para outras contas. Contatos sem username podem exigir acesso da própria conta ao grupo de origem.

Uma origem inválida fica temporariamente suspensa para a conta que falhou; contatos de outras origens continuam. O diagnóstico mostra o endereço que precisa de correção. Se o arquivo guardar `source_group_id`, um username antigo pode ser recuperado pelo ID exato no cache ou nos diálogos da própria conta, sem reutilizar o hash de grupo de outra sessão. A importação preserva esses metadados também quando estão apenas no cabeçalho do JSON.

Os convites de contas diferentes podem executar simultaneamente; a fila de operações é mantida por conta para evitar sobreposição da mesma sessão entre tarefas.

Consultas de identidade pendentes adiam apenas o contato por um prazo persistido; a conta pode seguir para outros contatos. Referências já disponíveis têm prioridade sobre consultas sem solução. A coleta pode liberar o convite assim que a página com o ID esperado for salva. Repetir o mesmo hash não apaga rejeições anteriores, e uma referência nova limpa apenas a tentativa da conta que a atualizou.

Quando todos os contatos selecionados já têm histórico e restam apenas resultados incertos, a interface informa “Verificando resultados” e a tarefa reconcilia o histórico. O ciclo diário renovar não apaga a deduplicação nem libera reenvios incertos. A verificação usa primeiro a conta que enviou o convite. Contagens de grupos e preparação da origem têm um prazo total para não impedir o início das adições disponíveis; uma coleta usa apenas a fila da conta escolhida.

Conexões são publicadas no pool apenas depois de conectar e validar a autorização. Conexões desconectadas são reconectadas; cancelamentos removem e fecham clientes incompletos. Esperar por uma conta ocupada não conta como erro de rede. Falhas de conexão durante a renovação de convite preservam sua causa, e contas que já pertencem ao destino podem confirmar o acesso pelo próprio cache sem depender de um link antigo. Falhas transitórias comprovadamente anteriores ao envio adiam o contato; falhas depois do envio continuam sem confirmação até serem verificadas.

Pendências legadas sem `resolved_id` usam o ID imutável do lead importado para uma consulta de participação. O username só fornece uma referência quando retorna exatamente o mesmo ID; hashes de outra conta não são reutilizados. Uma lista de participantes vazia ou parcial não libera reenvio. Se a verificação não puder concluir, o motivo é salvo no histórico com o nome do contato, em vez de repetir apenas um resumo genérico.
