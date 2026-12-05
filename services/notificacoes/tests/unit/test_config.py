from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from notificacoes.aplicacao.solicitante import PoliticaDeUrl
from notificacoes.config import Config
from plataforma.testes.tokens import SEGREDO_SERVICO_TESTE

# Em produção as URLs de infraestrutura e das outras equipes vêm sempre explícitas.
URLS_DE_PRODUCAO: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:s@db:5432/notificacoes",
    "rabbitmq_url": "amqp://u:s@rabbitmq:5672/",
    "jwks_url": "https://identidade.exemplo/.well-known/jwks.json",
    "identidade_url": "https://identidade.exemplo",
}


def _config(**mudancas: Any) -> Config:
    return Config(token_servico_segredo=SecretStr(SEGREDO_SERVICO_TESTE), **mudancas)


def _producao(**mudancas: Any) -> Config:
    return _config(ambiente="producao", **URLS_DE_PRODUCAO, **mudancas)


def test_padroes_da_spec() -> None:
    config = _config()
    assert config.fila_retry_ttls_ms == (1000, 5000, 30000, 120000, 600000)
    assert config.max_retentativas == 5
    assert config.webhook_timeout_segundos == 5.0
    assert config.perfis_cache_ttl_segundos == 300.0
    assert config.identidade_credencial is None


def test_ttls_pelo_ambiente(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FILA_RETRY_TTLS_MS", "[100,100]")
    assert _config().fila_retry_ttls_ms == (100, 100)


@pytest.mark.parametrize("ttls", [(), (0,), tuple(range(1, 12))])
def test_ttls_invalidos(ttls: tuple[int, ...]) -> None:
    with pytest.raises(ValidationError):
        _config(fila_retry_ttls_ms=ttls)


def test_producao_exige_chave_de_cifragem() -> None:
    with pytest.raises(ValidationError, match="WEBHOOK_SEGREDO_CIFRAGEM"):
        _producao()
    config = _producao(webhook_segredo_cifragem=SecretStr("c" * 32))
    assert config.segredo_de_cifragem() == "c" * 32


def test_producao_exige_a_url_de_identidade_explicita() -> None:
    urls = {campo: valor for campo, valor in URLS_DE_PRODUCAO.items() if campo != "identidade_url"}
    with pytest.raises(ValidationError, match="IDENTIDADE_URL"):
        _config(ambiente="producao", webhook_segredo_cifragem=SecretStr("c" * 32), **urls)


def test_segredo_de_cifragem_fora_de_producao_usa_o_token_de_servico() -> None:
    assert _config().segredo_de_cifragem() == SEGREDO_SERVICO_TESTE


def test_politica_de_url_por_ambiente() -> None:
    assert _config().politica_de_url() == PoliticaDeUrl(True, True)
    producao = _producao(webhook_segredo_cifragem=SecretStr("c" * 32))
    assert producao.politica_de_url() == PoliticaDeUrl(False, False)


def test_prefetch_padrao_dos_consumidores() -> None:
    assert _config().consumidor_prefetch == 10


CLIENT_CREDENTIALS: dict[str, Any] = {
    "identidade_auth_url": "https://auth.exemplo",
    "identidade_client_id": "worker-notificacoes",
    "identidade_client_secret": SecretStr("segredo-m2m"),
    "identidade_resource": "https://perfis.exemplo",
}


def test_sem_credencial_da_identidade_por_padrao() -> None:
    config = _config()
    assert config.client_credentials_da_identidade() is None
    assert config.identidade_scope == "perfis:ler"


def test_client_credentials_completo() -> None:
    parametros = _config(**CLIENT_CREDENTIALS).client_credentials_da_identidade()
    assert parametros is not None
    assert (parametros.url_auth, parametros.client_id, parametros.client_secret) == (
        "https://auth.exemplo",
        "worker-notificacoes",
        "segredo-m2m",
    )
    assert (parametros.resource, parametros.scope) == ("https://perfis.exemplo", "perfis:ler")


@pytest.mark.parametrize("faltando", sorted(CLIENT_CREDENTIALS))
def test_client_credentials_incompleto_nao_sobe(faltando: str) -> None:
    parcial = {campo: valor for campo, valor in CLIENT_CREDENTIALS.items() if campo != faltando}
    with pytest.raises(ValidationError, match=faltando.upper()):
        _config(**parcial)


def test_credencial_fixa_e_client_credentials_juntos_nao_sobem() -> None:
    with pytest.raises(ValidationError, match="não os dois"):
        _config(identidade_credencial=SecretStr("fixa"), **CLIENT_CREDENTIALS)


def test_variaveis_vazias_contam_como_ausentes(monkeypatch: pytest.MonkeyPatch) -> None:
    for nome in (
        "IDENTIDADE_CREDENCIAL",
        "IDENTIDADE_AUTH_URL",
        "IDENTIDADE_CLIENT_ID",
        "IDENTIDADE_CLIENT_SECRET",
        "IDENTIDADE_RESOURCE",
    ):
        monkeypatch.setenv(nome, "")
    config = _config()
    assert config.identidade_credencial is None
    assert config.client_credentials_da_identidade() is None


def test_validadores_da_base_continuam_valendo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regressão: o validador daqui não pode esconder o da base (o compose passa ``''``)."""
    for nome in ("JWT_CLAIM_PAPEL", "JWT_EMISSOR", "JWT_AUDIENCIA", "JWT_TIPO"):
        monkeypatch.setenv(nome, "")
    config = _config()
    assert (config.jwt_emissor, config.jwt_audiencia, config.jwt_tipo) == (None, None, None)
    assert config.jwt_claim_papel == "papel"


def test_segredo_do_client_credentials_nao_aparece_no_repr() -> None:
    config = _config(**CLIENT_CREDENTIALS)
    assert "segredo-m2m" not in repr(config)
    assert "segredo-m2m" not in repr(config.client_credentials_da_identidade())


def test_emissao_de_token_tem_timeout_proprio() -> None:
    timeout = _config().timeout_da_emissao_de_token()
    assert (timeout.read, timeout.connect) == (10.0, 1.0)
    assert _config(identidade_auth_timeout_segundos=20).timeout_da_emissao_de_token().read == 20
