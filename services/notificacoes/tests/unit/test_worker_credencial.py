from typing import Any

from pydantic import SecretStr

from notificacoes.config import Config
from notificacoes.worker import criar_credencial_da_identidade
from plataforma.oauth import CredencialFixa, ProvedorClientCredentials
from plataforma.testes.tokens import SEGREDO_SERVICO_TESTE


def _config(**mudancas: Any) -> Config:
    return Config(token_servico_segredo=SecretStr(SEGREDO_SERVICO_TESTE), **mudancas)


def test_sem_credencial_configurada() -> None:
    assert criar_credencial_da_identidade(_config()) is None


async def test_credencial_fixa() -> None:
    credencial = criar_credencial_da_identidade(_config(identidade_credencial=SecretStr("fixa")))
    assert isinstance(credencial, CredencialFixa)
    assert await credencial.obter() == "fixa"


async def test_client_credentials() -> None:
    credencial = criar_credencial_da_identidade(
        _config(
            identidade_auth_url="https://auth.exemplo",
            identidade_client_id="worker-notificacoes",
            identidade_client_secret=SecretStr("segredo-m2m"),
            identidade_resource="https://perfis.exemplo",
        )
    )
    assert isinstance(credencial, ProvedorClientCredentials)
    await credencial.fechar()
