"""
Sistema de Criação de Sessões via Telefone e Código
"""

import asyncio
import os
import threading
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError, PhoneCodeInvalidError, PhoneNumberInvalidError
from logger import log_info, log_error, log_warning
from runtime_diagnostics import observe_asyncio_error

class SessionCreator:
    def __init__(self, api_id, api_hash, phone, sessions_dir):
        self.api_id = api_id
        self.api_hash = api_hash
        self.phone = phone
        self.sessions_dir = sessions_dir
        self.client = None
        self.phone_code_hash = None
        self.loop = asyncio.new_event_loop()  # Cria loop dedicado
        self.loop.set_exception_handler(observe_asyncio_error)
        self.thread = None
        self.owner = None
        self.operation_lock = threading.Lock()
        
    def run_in_loop(self, coro):
        """Executa uma coroutine no loop dedicado desta sessão"""
        if not self.operation_lock.acquire(blocking=False):
            coro.close()
            return False, 'Já existe uma solicitação para esta sessão. Aguarde a resposta.'
        try:
            if self.thread is None:
                self.thread = threading.Thread(target=self._run_loop, daemon=True)
                self.thread.start()
            if self.loop.is_closed():
                coro.close()
                return False, 'Sessão expirada. Solicite um novo código.'
            future = asyncio.run_coroutine_threadsafe(asyncio.wait_for(coro, timeout=18), self.loop)
            try:
                return future.result(timeout=20)
            except TimeoutError:
                future.cancel()
                return False, 'O Telegram demorou a responder. Aguarde um momento e tente novamente.'
        finally:
            self.operation_lock.release()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            if pending:
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.close()
    
    async def send_code(self):
        """Envia código de verificação para o telefone"""
        try:
            # Cria nome da sessão
            session_name = self.phone.replace('+', '').replace(' ', '').replace('-', '')
            session_path = os.path.join(self.sessions_dir, session_name)
            
            # Cria cliente
            self.client = TelegramClient(session_path, self.api_id, self.api_hash, timeout=6,
                                         connection_retries=1, request_retries=1, flood_sleep_threshold=0)
            await self.client.connect()
            
            # Envia código
            result = await self.client.send_code_request(self.phone)
            self.phone_code_hash = result.phone_code_hash
            
            log_info(f"✅ Código enviado para {self.phone}")
            return True, "Código enviado com sucesso!"
            
        except PhoneNumberInvalidError:
            log_error(f"Número de telefone inválido: {self.phone}")
            return False, "Número de telefone inválido"
        except Exception as e:
            log_error(f"Erro ao enviar código: {e}")
            return False, str(e)
    
    async def verify_code(self, code):
        """Verifica o código e cria a sessão"""
        try:
            if not self.client:
                return False, "Cliente não conectado. Envie o código primeiro."
            
            if not self.phone_code_hash:
                return False, "Código não foi enviado. Envie o código primeiro."
            
            # Tenta fazer login com o código
            try:
                me = await self.client.sign_in(self.phone, code, phone_code_hash=self.phone_code_hash)
                log_info(f"✅ Login bem-sucedido: {me.first_name} ({self.phone})")
                
                # Prepara dados do usuário
                user_data = {
                    'phone': self.phone,
                    'name': f"{me.first_name or ''} {me.last_name or ''}".strip(),
                    'username': me.username or '',
                    'user_id': me.id
                }
                
                # Desconecta
                await self.client.disconnect()
                
                return True, user_data
                
            except SessionPasswordNeededError:
                # Conta tem verificação em 2 fatores - NÃO desconecta
                log_warning(f"Conta {self.phone} tem senha 2FA")
                return False, "2FA_REQUIRED"
                
            except PhoneCodeInvalidError:
                log_error(f"Código inválido para {self.phone}")
                return False, "Código inválido"
                
        except Exception as e:
            log_error(f"Erro ao verificar código: {e}")
            return False, str(e)
    
    async def verify_password(self, password):
        """Verifica senha 2FA"""
        try:
            if not self.client:
                return False, "Sessão não iniciada"
            
            me = await self.client.sign_in(password=password)
            log_info(f"✅ Login 2FA bem-sucedido: {me.first_name} ({self.phone})")
            
            # Prepara dados do usuário
            user_data = {
                'phone': self.phone,
                'name': f"{me.first_name or ''} {me.last_name or ''}".strip(),
                'username': me.username or '',
                'user_id': me.id
            }
            
            await self.client.disconnect()
            
            return True, user_data
            
        except Exception as e:
            log_error(f"Erro ao verificar senha 2FA: {e}")
            return False, str(e)
    
    async def cancel(self):
        """Cancela o processo de criação"""
        try:
            if self.client:
                await asyncio.wait_for(self.client.disconnect(), timeout=3)
        except Exception as error:
            log_warning(f'Falha ao encerrar criação de sessão: {type(error).__name__}')
        finally:
            self.loop.call_soon(self.loop.stop)

    def close(self):
        if self.loop.is_running():
            asyncio.run_coroutine_threadsafe(self.cancel(), self.loop)


# Dicionário global para armazenar sessões em criação com seus loops
active_session_creators = {}
_creators_lock = threading.Lock()

def get_session_creator(session_id, owner):
    """Pega um SessionCreator"""
    creator = active_session_creators.get(session_id)
    return creator if creator and creator.owner == owner else None

def set_session_creator(session_id, creator):
    """Armazena um SessionCreator"""
    with _creators_lock:
        if any(item.owner == creator.owner and item.phone == creator.phone for item in active_session_creators.values()):
            return False
        active_session_creators[session_id] = creator
        return True

def remove_session_creator(session_id):
    """Remove um SessionCreator"""
    with _creators_lock:
        creator = active_session_creators.pop(session_id, None)
    if creator:
        creator.close()
