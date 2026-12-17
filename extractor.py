from telethon.sync import TelegramClient
from telethon.tl.functions.channels import GetParticipantsRequest, JoinChannelRequest
from telethon.tl.types import ChannelParticipantsSearch
import json
import os
import asyncio
import tempfile
import logging
import hashlib
import sqlite3
import threading
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from config import SESSIONS_DIR, MEMBERS_FILE
from data_store import atomic_write_json, load_json_file

# Suprime warnings de reconexão do Telethon
logging.getLogger('telethon').setLevel(logging.ERROR)

_extraction_sessions_guard = threading.Lock()
_extraction_sessions = {}


def snapshot_session(source, destination, timeout=30):
    """Copy committed SQLite state, including WAL, without writing the original."""
    path = Path(source)
    if path.suffix != '.session':
        path = Path(str(path) + '.session')
    deadline = time.monotonic() + timeout

    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError('A sessão está temporariamente ocupada por outra operação. Tente novamente após ela terminar.')

    original = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
    try:
        copied = sqlite3.connect(str(destination))
        try:
            original.backup(copied, pages=256, progress=progress, sleep=.05)
        finally:
            copied.close()
    finally:
        original.close()


def get_session_auth_key_fingerprint(source):
    """Return a stable fingerprint for copied Telethon session auth keys."""
    path = Path(source)
    if path.suffix != '.session':
        path = Path(str(path) + '.session')
    connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        row = connection.execute('SELECT auth_key FROM sessions LIMIT 1').fetchone()
        auth_key = row[0] if row else None
        return hashlib.sha256(auth_key).hexdigest() if auth_key else None
    finally:
        connection.close()

class MemberExtractor:
    def __init__(self, api_id, api_hash, data_dir=None, members_file=None):
        self.api_id = api_id
        self.api_hash = api_hash
        self.data_dir = data_dir
        self.members_file = members_file or MEMBERS_FILE
        self.progress_callback = None
        self.last_error = None
        self.last_stats = {
            'received': 0,
            'bots_or_deleted': 0,
            'excluded_by_filters': 0,
            'saved': 0,
            'filters': []
        }
        self.cancel_event = threading.Event()
        self._active_loop = None
        self._active_task = None
        self._active_client = None

    def cancel(self):
        """Cancel pending Telegram work and disconnect its client immediately."""
        self.cancel_event.set()
        loop, task, client = self._active_loop, self._active_task, self._active_client
        if loop and loop.is_running():
            if task and not task.done():
                loop.call_soon_threadsafe(task.cancel)
            elif client:
                asyncio.run_coroutine_threadsafe(client.disconnect(), loop)

    def _check_cancelled(self):
        if self.cancel_event.is_set():
            raise InterruptedError('Extração cancelada pelo usuário.')

    def _normalize_group_id(self, value):
        """Converte IDs -100... para o ID interno usado pelas entidades."""
        text = str(value or '').strip()
        if not text:
            return None

        try:
            numeric = int(text)
        except Exception:
            return None

        if text.startswith('-100'):
            try:
                return int(text[4:])
            except Exception:
                return abs(numeric)

        return abs(numeric)
    
    def set_progress_callback(self, callback):
        """Define callback para progresso em tempo real"""
        self.progress_callback = callback
    
    def extract_members(self, session_info, group_link, filters=None):
        """Extrai membros de um grupo"""
        path = session_info.get('session_path') or os.path.join(SESSIONS_DIR, session_info['session_name'])
        if not str(path).endswith('.session'):
            path = str(path) + '.session'
        key = os.path.normcase(os.path.realpath(path))
        with _extraction_sessions_guard:
            lock = _extraction_sessions.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            self.last_error = 'Esta sessão já está extraindo membros. Aguarde a extração atual terminar.'
            if self.progress_callback:
                self.progress_callback('error', self.last_error)
            return []
        loop = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            task = loop.create_task(self._extract_async(session_info, group_link, filters or {}))
            self._active_loop = loop
            self._active_task = task
            try:
                result = loop.run_until_complete(task)
            except asyncio.CancelledError:
                self.last_error = 'Extração cancelada pelo usuário.'
                result = []
            return result
        finally:
            self._active_loop = None
            self._active_task = None
            self._active_client = None
            try:
                if loop is not None:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.close()
                    asyncio.set_event_loop(None)
            finally:
                lock.release()
    
    async def _extract_async(self, session_info, group_link, filters=None):
        """Extração assíncrona"""
        self.last_error = None
        filters = filters or {}
        # CORRIGIDO: Usa o caminho completo da sessão se fornecido
        if 'session_path' in session_info:
            session_path = session_info['session_path']
        else:
            # Fallback para o método antigo
            session_path = os.path.join(SESSIONS_DIR, session_info['session_name'])
        
        client = None
        temporary_session = None
        try:
            from telethon import TelegramClient
            # Telegram writes entities and update state while extracting. Give
            # this client its own database so other operations cannot lock or
            # close its connection. SQLite backup also includes committed WAL.
            temporary_session = tempfile.TemporaryDirectory(prefix='extract_session_')
            isolated_path = os.path.join(temporary_session.name, 'extract.session')
            await asyncio.to_thread(snapshot_session, session_path, isolated_path)
            client = TelegramClient(
                isolated_path,
                self.api_id, 
                self.api_hash
            )
            self._active_client = client
            
            await client.connect()
            self._check_cancelled()
            
            # TESTA SE A SESSÃO ESTÁ FUNCIONANDO
            try:
                if self.progress_callback:
                    self.progress_callback('info', '🔐 Testando sessão...')
                
                # Verifica se está autorizado
                if not await client.is_user_authorized():
                    self.last_error = 'Sessão não autorizada. Faça login novamente nesta sessão.'
                    if self.progress_callback:
                        self.progress_callback('error', '❌ SESSÃO NÃO AUTORIZADA')
                        self.progress_callback('error', '⚠️ Esta sessão precisa fazer login novamente')
                    return []
                
                me = await client.get_me()
                
                if not me:
                    self.last_error = 'Sessão inválida: o Telegram não retornou o usuário.'
                    if self.progress_callback:
                        self.progress_callback('error', '❌ SESSÃO INVÁLIDA: get_me() retornou None')
                    return []
                
                if self.progress_callback:
                    session_display = me.first_name or me.username or str(me.id)
                    self.progress_callback('success', f'✅ Sessão válida: {session_display} (ID: {me.id})')
                    self.progress_callback('info', f'🔍 Extraindo com: {session_display}')
                    
            except Exception as test_error:
                error_msg = str(test_error)
                self.last_error = error_msg
                
                if 'AUTH_KEY_UNREGISTERED' in error_msg or 'The key is not registered' in error_msg:
                    if self.progress_callback:
                        self.progress_callback('error', '❌ SESSÃO BANIDA/EXPIRADA')
                        self.progress_callback('error', '⚠️ Esta sessão foi desconectada pelo Telegram')
                        self.progress_callback('error', '💡 Você precisa criar uma nova sessão com este número')
                    return []
                elif 'USER_DEACTIVATED' in error_msg:
                    if self.progress_callback:
                        self.progress_callback('error', '❌ CONTA DESATIVADA')
                        self.progress_callback('error', '⚠️ Esta conta foi desativada pelo Telegram')
                    return []
                else:
                    if self.progress_callback:
                        self.progress_callback('error', f'❌ Erro ao testar sessão: {error_msg}')
                    return []
            
            # Limpa o link primeiro
            original_link = group_link.strip()
            clean_link = original_link
            clean_link = clean_link.replace('https://t.me/', '').replace('http://t.me/', '')
            clean_link = clean_link.replace('https://telegram.me/', '').replace('http://telegram.me/', '')
            clean_link = clean_link.replace('@', '').strip('/')
            
            if self.progress_callback:
                self.progress_callback('info', f'🔗 Link processado: {clean_link}')
            
            # Tenta pegar a entidade do grupo primeiro
            group = None
            last_error = None
            
            # Verifica se é um ID numérico (começa com -100)
            is_numeric_id = clean_link.startswith('-100') or (clean_link.replace('-', '').isdigit() and len(clean_link) > 5)
            
            if is_numeric_id:
                if self.progress_callback:
                    self.progress_callback('info', f'🔢 Detectado ID numérico: {clean_link}')
                try:
                    group = await client.get_entity(int(clean_link))
                    if self.progress_callback:
                        self.progress_callback('success', f'✅ Grupo encontrado por ID: {group.title}')
                except Exception as e:
                    last_error = str(e)
                    if self.progress_callback:
                        self.progress_callback('error', f'❌ Erro ao buscar por ID: {last_error}')

                if not group:
                    normalized_group_id = self._normalize_group_id(clean_link)
                    if self.progress_callback:
                        self.progress_callback('info', '🔎 Procurando esse ID nos diálogos da sessão...')
                        self.progress_callback('info', 'ℹ️ Para grupo privado, a sessão precisa estar no grupo ou ter o chat no cache.')

                    try:
                        async for dialog in client.iter_dialogs():
                            entity = dialog.entity
                            entity_id = getattr(entity, 'id', None)
                            dialog_id = getattr(dialog, 'id', None)
                            possible_ids = {
                                str(entity_id or ''),
                                f'-100{entity_id}' if entity_id else '',
                                str(dialog_id or '')
                            }

                            if str(normalized_group_id) in possible_ids or str(clean_link) in possible_ids:
                                group = entity
                                if self.progress_callback:
                                    title = getattr(dialog, 'title', None) or getattr(entity, 'title', None) or clean_link
                                    self.progress_callback('success', f'✅ Grupo privado encontrado nos diálogos: {title}')
                                break
                    except Exception as e:
                        last_error = str(e)
                        if self.progress_callback:
                            self.progress_callback('warning', f'⚠️ Busca por ID nos diálogos falhou: {last_error}')
            
            # Se não é ID ou falhou, tenta como username
            if not group:
                # Lista de tentativas em ordem
                attempts = [
                    ('Link direto', clean_link),
                    ('Com @', f'@{clean_link}'),
                    ('Com t.me/', f't.me/{clean_link}'),
                    ('Link original', original_link),
                ]
                
                # Se for link de convite privado
                if 'joinchat' in original_link or '+' in original_link:
                    if self.progress_callback:
                        self.progress_callback('info', '🔐 Detectado link de convite privado')
                    
                    try:
                        from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
                        invite_hash = original_link.split('/')[-1].replace('+', '')
                        
                        if self.progress_callback:
                            self.progress_callback('info', 'Verificando convite privado...')
                        
                        invite_info = await client(CheckChatInviteRequest(invite_hash))
                        group = getattr(invite_info, 'chat', None)
                        result = None
                        if group is None:
                            try:
                                result = await client(ImportChatInviteRequest(invite_hash))
                            except Exception as join_error:
                                from telethon.errors import UserAlreadyParticipantError
                                if not isinstance(join_error, UserAlreadyParticipantError):
                                    raise
                            update_result = getattr(result, 'updates', result)
                            chats = getattr(update_result, 'chats', None) or []
                            if chats:
                                group = chats[0]
                            await asyncio.sleep(2)
                            invite_info = await client(CheckChatInviteRequest(invite_hash))
                            group = getattr(invite_info, 'chat', None) or group

                        if group is not None:
                            from telethon.tl.types import Channel, InputPeerSelf
                            if isinstance(group, Channel):
                                from telethon.tl.functions.channels import GetParticipantRequest
                                await client(GetParticipantRequest(group, InputPeerSelf()))
                            elif getattr(invite_info, 'chat', None) is None:
                                raise ValueError('O convite foi aceito, mas a participacao no grupo nao foi confirmada.')
                            if self.progress_callback:
                                self.progress_callback('success', f'✅ Participação confirmada no grupo: {group.title}')
                        if group is None:
                            last_error = (
                                'O convite nao retornou uma entidade de grupo '
                                f'(consulta: {type(invite_info).__name__}; '
                                f'entrada: {type(result).__name__}). '
                                'Confirme que o convite permite entrada direta e nao exige aprovacao.'
                            )
                    except Exception as e:
                        group = None
                        last_error = str(e)
                        if self.progress_callback:
                            self.progress_callback('error', f'❌ Erro ao entrar no grupo privado: {last_error}')
                else:
                    # Grupo público - tenta diferentes formatos
                    for attempt_name, attempt_link in attempts:
                        try:
                            if self.progress_callback:
                                self.progress_callback('info', f'� Tentativa: {attempt_name} ({attempt_link})')
                            
                            group = await client.get_entity(attempt_link)
                            
                            if group:
                                if self.progress_callback:
                                    self.progress_callback('success', f'✅ Grupo encontrado: {group.title}')
                                break
                        except Exception as e:
                            last_error = str(e)
                            if self.progress_callback:
                                self.progress_callback('warning', f'⚠️ {attempt_name} falhou: {last_error}')
                            continue
                    
                    # Se não conseguiu com get_entity, tenta entrar primeiro
                    if not group:
                        if self.progress_callback:
                            self.progress_callback('info', '🔄 Tentando entrar no grupo antes de extrair...')
                        
                        for attempt_name, attempt_link in attempts:
                            try:
                                if self.progress_callback:
                                    self.progress_callback('info', f'🚪 Entrando via: {attempt_name}')
                                
                                await client(JoinChannelRequest(attempt_link))
                                await asyncio.sleep(2)
                                group = await client.get_entity(attempt_link)
                                
                                if group:
                                    if self.progress_callback:
                                        self.progress_callback('success', f'✅ Entrou e encontrou: {group.title}')
                                    break
                            except Exception as e:
                                last_error = str(e)
                                continue
                    
                    # Última tentativa: buscar nos diálogos (conversas)
                    if not group:
                        if self.progress_callback:
                            self.progress_callback('info', '🔍 Buscando grupo nas suas conversas...')
                        
                        try:
                            search_terms = [clean_link.lower(), original_link.lower()]
                            
                            async for dialog in client.iter_dialogs():
                                # Verifica se é um grupo/canal
                                if hasattr(dialog.entity, 'megagroup') or hasattr(dialog.entity, 'broadcast'):
                                    # Busca por título
                                    if any(term in dialog.title.lower() for term in search_terms):
                                        group = dialog.entity
                                        if self.progress_callback:
                                            self.progress_callback('success', f'✅ Grupo encontrado nas conversas: {dialog.title}')
                                        break
                                    
                                    # Busca por username
                                    if hasattr(dialog.entity, 'username') and dialog.entity.username:
                                        if any(term in dialog.entity.username.lower() for term in search_terms):
                                            group = dialog.entity
                                            if self.progress_callback:
                                                self.progress_callback('success', f'✅ Grupo encontrado nas conversas: {dialog.title}')
                                            break
                        except Exception as e:
                            last_error = str(e)
                            if self.progress_callback:
                                self.progress_callback('warning', f'⚠️ Busca em conversas falhou: {last_error}')
            
            if not group:
                if not last_error:
                    last_error = 'A API do Telegram nao retornou uma entidade para este link.'
                error_msg = f"❌ Não foi possível acessar o grupo.\n\n"
                error_msg += f"📋 DICAS:\n"
                error_msg += f"• Verifique se o link/username está correto\n"
                error_msg += f"• Tente usar o ID numérico do grupo (ex: -1001234567890)\n"
                error_msg += f"• Para pegar o ID: encaminhe uma mensagem do grupo para @userinfobot\n"
                error_msg += f"• Certifique-se que você está no grupo\n"
                error_msg += f"• O username pode ter sido alterado\n\n"
                error_msg += f"🔴 Último erro: {last_error}"
                
                if self.progress_callback:
                    self.progress_callback('error', error_msg)
                
                raise Exception(error_msg)
            
            if self.progress_callback:
                self.progress_callback('success', f'📊 Grupo: {group.title}')
            
            if filters.get('include_hidden'):
                await self._check_hidden_participants_access(client, group)

            # Pega lista de admins e dono
            if self.progress_callback:
                self.progress_callback('info', '🔍 Identificando admins e dono...')
            
            from telethon.tl.types import (
                ChannelParticipantAdmin, 
                ChannelParticipantCreator,
                ChatParticipantAdmin,
                ChatParticipantCreator,
                ChannelParticipantsAdmins
            )
            
            admin_ids = set()
            try:
                async def collect_admins():
                    found_admins = set()
                    async for participant in client.iter_participants(group, filter=ChannelParticipantsAdmins):
                        if hasattr(participant, 'participant'):
                            if isinstance(participant.participant, (ChannelParticipantAdmin, ChannelParticipantCreator, ChatParticipantAdmin, ChatParticipantCreator)):
                                found_admins.add(participant.id)
                    return found_admins

                admin_ids = await asyncio.wait_for(collect_admins(), timeout=20)
            except Exception as admin_error:
                if self.progress_callback:
                    self.progress_callback('warning', f'⚠️ Não consegui listar admins diretamente: {str(admin_error)}')
                    self.progress_callback('info', 'ℹ️ Continuando extração sem bloquear por isso...')
            
            if self.progress_callback:
                self.progress_callback('info', f'🛡️ {len(admin_ids)} admins/dono identificados')
            
            all_participants = []
            
            if self.progress_callback:
                self.progress_callback('info', '📥 Iniciando extração de membros...')
                self.progress_callback('info', '💡 Para grupos grandes, pode levar alguns minutos...')
            
            # Tenta extrair todos os membros usando diferentes métodos
            try:
                count = 0
                seen_ids = set()  # Para evitar duplicatas
                
                # Método 1: Extração normal (pega até 10k)
                if self.progress_callback:
                    self.progress_callback('info', '🔄 Método 1: Extração direta...')
                
                limit = 200
                total_hint = None
                page_count = 0
                async def fetch_partition(offset, page_stride):
                    nonlocal total_hint, page_count
                    page = offset // limit + 1
                    while True:
                        self._check_cancelled()
                        if self.progress_callback:
                            self.progress_callback('info', f'📄 Buscando página {page} (offset {offset})...')
                        try:
                            page_result = await asyncio.wait_for(client(GetParticipantsRequest(
                                channel=group, filter=ChannelParticipantsSearch(''),
                                offset=offset, limit=limit, hash=0
                            )), timeout=45)
                        except asyncio.TimeoutError as timeout_error:
                            if self.progress_callback:
                                self.progress_callback('error', f'⏱️ Tempo limite na página {page}.')
                            raise RuntimeError(f'Tempo limite ao buscar a página {page}; a lista pode estar incompleta.') from timeout_error
                        except Exception as page_error:
                            if self.progress_callback:
                                self.progress_callback('error', f'⚠️ Falha ao buscar a página {page}: {page_error}')
                            raise RuntimeError(f'Falha ao buscar a página {page}: {page_error}') from page_error
                        users = getattr(page_result, 'users', []) or []
                        total_hint = max(total_hint or 0, getattr(page_result, 'count', 0) or 0) or None
                        if not users:
                            break
                        for user in users:
                            if user.id not in seen_ids:
                                seen_ids.add(user.id)
                                all_participants.append(user)
                        page_count += 1
                        if self.progress_callback:
                            total_text = f' / aprox. {total_hint}' if total_hint else ''
                            self.progress_callback('info', f'📥 Página {page}: {len(users)} recebidos · {len(seen_ids)} únicos{total_text}')
                        if len(users) < limit or (total_hint is not None and offset + page_stride * limit >= total_hint):
                            break
                        offset += page_stride * limit
                        page = offset // limit + 1
                        await asyncio.sleep(0.2)

                # Parallel page requests on one client are unsafe for private
                # groups and may return inconsistent offsets; multi-session
                # acceleration is handled by distributing separate groups.
                await fetch_partition(0, 1)
                all_participants.sort(key=lambda user: user.id)
                count = len(all_participants)
                
                if self.progress_callback:
                    self.progress_callback('info', f'Método 1: {len(all_participants)} contas recebidas antes dos filtros')
                
                # Se pegou menos de 10k, já tem todos
                if len(all_participants) < 10000:
                    if self.progress_callback:
                        self.progress_callback('info', f'📊 Coleta encerrada: {len(all_participants)} contas únicas recebidas do Telegram.')
                else:
                    # Método 2: Busca por letras para pegar membros além dos 10k
                    if self.progress_callback:
                        self.progress_callback('info', '🔄 Método 2: Buscando membros adicionais por filtro...')
                    
                    # Busca por cada letra do alfabeto
                    search_queries = list('abcdefghijklmnopqrstuvwxyz') + list('0123456789')
                    
                    for query in search_queries:
                        try:
                            query_count = 0
                            async for user in client.iter_participants(group, search=query, limit=None):
                                self._check_cancelled()
                                if user.id not in seen_ids:
                                    all_participants.append(user)
                                    seen_ids.add(user.id)
                                    count += 1
                                    query_count += 1
                            
                            if query_count > 0 and self.progress_callback:
                                self.progress_callback('info', f'📥 Letra "{query}": +{query_count} novos | Total: {count}')
                            
                            await asyncio.sleep(0.5)  # Delay entre buscas
                            
                        except InterruptedError:
                            raise
                        except Exception as search_error:
                            # Ignora erros em buscas específicas
                            pass
                    
                    if self.progress_callback:
                        self.progress_callback('success', f'Coleta recebida: {len(all_participants)} contas antes dos filtros')
                    
            except Exception as e:
                if isinstance(e, InterruptedError) or self.cancel_event.is_set():
                    raise InterruptedError('Extração cancelada pelo usuário.')
                if self.progress_callback:
                    self.progress_callback('error', f'❌ Erro durante extração: {str(e)}')
                    self.progress_callback('info', f'ℹ️ Membros extraídos até o erro: {len(all_participants)}')
                raise RuntimeError(f'Extração incompleta: {e}') from e
            
            # Salva pessoas reais, incluindo administradores e dono.
            members_data = []
            filtered_count = 0
            user_filter_count = 0
            active_filters = self._describe_filters(filters)

            if active_filters and self.progress_callback:
                self.progress_callback('info', f'🔎 Filtros ativos: {", ".join(active_filters)}')
            
            for user in all_participants:
                # Ignora bots
                if user.bot:
                    filtered_count += 1
                    continue
                
                # Ignora deletados
                if user.deleted:
                    filtered_count += 1
                    continue
                
                if not self._passes_member_filters(user, filters):
                    user_filter_count += 1
                    continue
                
                members_data.append({
                    'id': user.id,
                    'access_hash': user.access_hash,  # IMPORTANTE: Salva o access_hash
                    'username': user.username,
                    'first_name': user.first_name,
                    'last_name': user.last_name,
                    'phone': user.phone,
                    'is_admin': user.id in admin_ids,
                    'source_group_id': getattr(group, 'id', None),
                    'source_group_access_hash': getattr(group, 'access_hash', None),
                    'extracted_by_user_id': getattr(me, 'id', None),
                    'added': False
                })

            self.last_stats = {
                'received': len(all_participants),
                'bots_or_deleted': filtered_count,
                'excluded_by_filters': user_filter_count,
                'saved': len(members_data),
                'filters': active_filters
            }
            
            if self.progress_callback:
                self.progress_callback('info', f'🚫 Bots/deletados ignorados: {filtered_count}')
                if user_filter_count:
                    self.progress_callback('info', f'🔎 Não atenderam aos filtros ({", ".join(active_filters)}): {user_filter_count}')

            if not members_data:
                self.last_error = (
                    f'Nenhum membro exportavel: {len(all_participants)} recebido(s), '
                    f'{filtered_count} bot(s)/deletado(s), {user_filter_count} removido(s) pelos filtros.'
                )
                if self.progress_callback:
                    self.progress_callback('error', self.last_error)
                return []
            
            self.save_members(members_data)
            
            # Exporta para arquivo
            self.export_to_file(members_data, group.title, group_link)
            
            if self.progress_callback:
                self.progress_callback('success', f'✅ Total extraído: {len(members_data)} membros válidos')
                self.progress_callback('success', f'💾 Arquivo exportado: members_export.json')
            
            return members_data
            
        except Exception as e:
            self.last_error = str(e)
            if self.progress_callback:
                self.progress_callback('error', f'❌ Erro: {str(e)}')
            return []
        finally:
            # Disconnect exactly once, before removing the private database.
            try:
                if client is not None:
                    await asyncio.wait_for(client.disconnect(), timeout=30)
            except Exception:
                logging.getLogger(__name__).warning('Falha ao encerrar cliente de extração', exc_info=True)
            finally:
                if temporary_session is not None:
                    temporary_session.cleanup()
    
    async def _check_hidden_participants_access(self, client, group):
        """Use the authorized participant list; do not infer hidden identities."""
        from telethon.tl.functions.channels import GetFullChannelRequest
        from telethon.tl.types import Channel
        if not isinstance(group, Channel):
            return
        response = await client(GetFullChannelRequest(group))
        full = response.full_chat
        if getattr(full, 'participants_hidden', False) and not getattr(full, 'can_view_participants', False):
            raise RuntimeError('A lista de membros está oculta e esta sessão não tem permissão para visualizá-la. Selecione uma sessão administradora com acesso aos participantes.')
        if self.progress_callback:
            self.progress_callback('info', 'Lista de participantes autorizada para esta sessão. Serão exportados somente os membros retornados pelo Telegram.')

    def save_members(self, members):
        """Salva membros extraídos"""
        atomic_write_json(self.members_file, members)
    
    def load_members(self):
        """Carrega membros salvos"""
        if os.path.exists(self.members_file):
            return load_json_file(self.members_file, [])
        return []

    def _describe_filters(self, filters):
        labels = {
            'active_7d': 'ativos 7 dias',
            'active_3d': 'ativos 3 dias',
            'online': 'online',
            'photo': 'com foto',
            'username': 'com username',
            'phone': 'com telefone'
        }
        return [label for key, label in labels.items() if filters.get(key)]

    def _passes_member_filters(self, user, filters):
        if not filters:
            return True

        if filters.get('username') and not user.username:
            return False

        if filters.get('phone') and not user.phone:
            return False

        if filters.get('photo') and not user.photo:
            return False

        status = getattr(user, 'status', None)

        if filters.get('online') and status.__class__.__name__ != 'UserStatusOnline':
            return False

        if filters.get('active_3d') and not self._was_recently_active(status, 3):
            return False

        if filters.get('active_7d') and not self._was_recently_active(status, 7):
            return False

        return True

    def _was_recently_active(self, status, days):
        if not status:
            return False

        status_name = status.__class__.__name__
        if status_name in ('UserStatusOnline', 'UserStatusRecently'):
            return True

        was_online = getattr(status, 'was_online', None)
        if not was_online:
            return False

        if was_online.tzinfo is None:
            was_online = was_online.replace(tzinfo=timezone.utc)

        return datetime.now(timezone.utc) - was_online <= timedelta(days=days)
    
    def get_pending_members(self):
        """Retorna membros que ainda não foram adicionados"""
        members = self.load_members()
        return [m for m in members if not m.get('added', False)]
    
    def export_to_file(self, members, group_name, group_link=None, *, timestamp=None, mixed_sources=False):
        """Exporta membros para arquivo JSON"""
        from datetime import datetime
        
        export_data = {
            'group_name': group_name,
            'source_group_link': group_link,  # Salva o link do grupo de origem
            'source_group_id': members[0].get('source_group_id') if members and not mixed_sources else None,
            'source_group_access_hash': members[0].get('source_group_access_hash') if members and not mixed_sources else None,
            'extracted_by_user_id': members[0].get('extracted_by_user_id') if members and not mixed_sources else None,
            'extracted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'total_members': len(members),
            'extraction_timestamp': timestamp or datetime.now().strftime('%Y%m%d_%H%M%S'),
            'members': members
        }
        
        # Salva no diretório data
        from config import DATA_DIR
        data_dir = self.data_dir or DATA_DIR
        os.makedirs(data_dir, exist_ok=True)
        export_file = os.path.join(data_dir, 'members_export.json')
        
        atomic_write_json(export_file, export_data)
        
        return export_file
    
    def export_group_files_to_file(self, files, *, timestamp):
        """Publish the exact unique records from this run's persisted group files."""
        records, unique, seen = 0, [], set()
        for item in files:
            with open(os.path.join(self.data_dir, item['filename']), encoding='utf-8') as source:
                payload = json.load(source)
            members = payload['members']
            if len(members) != item['total_members'] or payload['total_members'] != len(members):
                raise ValueError(f"Contagem inconsistente no arquivo {item['filename']}")
            records += len(members)
            for member in members:
                key = str(member['id'])
                if key not in seen:
                    seen.add(key)
                    unique.append(member)
        self.export_to_file(unique, 'Extração por lista', timestamp=timestamp, mixed_sources=True)
        return unique, records

    def split_members_into_batches(self, members, batch_count):
        """
        Divide membros em lotes (batches)
        
        Args:
            members: Lista de membros
            batch_count: Número de lotes para dividir
        
        Returns:
            Lista de lotes
        """
        if batch_count <= 0:
            batch_count = 1
        
        total = len(members)
        if total == 0:
            return []
        batch_count = min(int(batch_count), total)
        batch_size = total // batch_count
        remainder = total % batch_count
        
        batches = []
        start = 0
        
        for i in range(batch_count):
            # Adiciona 1 extra nos primeiros 'remainder' lotes
            end = start + batch_size + (1 if i < remainder else 0)
            batches.append(members[start:end])
            start = end
        
        return batches
    
    def export_batches_to_files(self, members, group_name, batch_count, group_link=None, *, timestamp=None, mixed_sources=False):
        """
        Exporta membros divididos em múltiplos arquivos
        
        Args:
            members: Lista de membros
            group_name: Nome do grupo
            batch_count: Número de arquivos para criar
            group_link: Link do grupo de origem
        
        Returns:
            Lista de caminhos dos arquivos criados
        """
        from datetime import datetime
        from config import DATA_DIR
        data_dir = self.data_dir or DATA_DIR
        os.makedirs(data_dir, exist_ok=True)
        
        # Divide em lotes
        batches = self.split_members_into_batches(members, batch_count)
        
        created_files = []
        timestamp = timestamp or datetime.now().strftime('%Y%m%d_%H%M%S')
        batch_count = len(batches)
        
        for i, batch in enumerate(batches, 1):
            export_data = {
                'group_name': group_name,
                'source_group_link': group_link,
                'source_group_id': batch[0].get('source_group_id') if batch and not mixed_sources else None,
                'source_group_access_hash': batch[0].get('source_group_access_hash') if batch and not mixed_sources else None,
                'extracted_by_user_id': batch[0].get('extracted_by_user_id') if batch and not mixed_sources else None,
                'extracted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'batch_number': i,
                'total_batches': len(batches),
                'batch_size': len(batch),
                'total_members': len(batch),
                'total_members_extracted': len(members),
                'members': batch
            }
            
            # Nome do arquivo com número do lote
            filename = f'members_export_lote_{i}_de_{batch_count}_{timestamp}.json'
            export_file = os.path.join(data_dir, filename)
            
            atomic_write_json(export_file, export_data)
            
            created_files.append({
                'filename': filename,
                'path': export_file,
                'batch_number': i,
                'size': len(batch)
            })
        
        # Também salva um arquivo índice com informações de todos os lotes
        index_data = {
            'group_name': group_name,
            'source_group_link': group_link,
            'extracted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'total_members': len(members),
            'total_batches': len(created_files),
            'batches': created_files
        }
        
        index_file = os.path.join(data_dir, f'members_export_index_{timestamp}.json')
        atomic_write_json(index_file, index_data)
        
        return created_files, index_file
    
    def get_source_group(self):
        """Retorna o grupo de origem dos membros"""
        from config import DATA_DIR
        data_dir = self.data_dir or DATA_DIR
        export_file = os.path.join(data_dir, 'members_export.json')
        
        if os.path.exists(export_file):
            try:
                data = load_json_file(export_file, {})
                return data.get('source_group_link')
            except:
                pass
        return None
