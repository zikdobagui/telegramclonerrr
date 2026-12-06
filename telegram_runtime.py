"""Validate the Telegram library before starting account operations."""

import re


def require_supported_telethon():
    import telethon

    version = getattr(telethon, '__version__', '')
    match = re.match(r'^(\d+)\.(\d+)\.(\d+)', version)
    release = tuple(map(int, match.groups())) if match else ()
    if not release or release < (1, 46, 0) or release >= (2, 0, 0):
        raise ValueError(
            f'A biblioteca Telegram do servidor está incompatível (Telethon {version or "desconhecido"}). '
            'Atualize as dependências de requirements.txt e reinicie o servidor antes de iniciar a tarefa. '
            'Nenhum grupo foi criado nem alterado.'
        )
