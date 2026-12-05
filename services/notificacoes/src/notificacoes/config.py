"""Configuração do serviço de Notificações (variáveis de ambiente)."""

from typing import Annotated, ClassVar, Self

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator

from notificacoes.aplicacao.solicitante import PoliticaDeUrl
from plataforma.config import ConfiguracaoBase
from plataforma.oauth import ParametrosClientCredentials

TTLS_RETRY_PADRAO_MS = (1_000, 5_000, 30_000, 120_000, 600_000)

TtlMs = Annotated[int, Field(gt=0, le=3_600_000)]


class Config(ConfiguracaoBase):
    CAMPOS_EXPLICITOS_EM_PRODUCAO: ClassVar[tuple[str, ...]] = (
        *ConfiguracaoBase.CAMPOS_EXPLICITOS_EM_PRODUCAO,
        "identidade_url",
    )

    servico: str = "notificacoes"

    # Base da API de Perfis da Eq. 1, com o prefixo da versão quando houver
    # (ex.: https://perfis.exemplo/v1): o adapter chama ``/perfis/{id}`` a partir dela.
    identidade_url: str = "http://localhost:8001"
    perfis_cache_ttl_segundos: float = Field(default=300.0, gt=0)
    # Credencial do worker para GET /perfis/{id}: um Bearer fixo OU o Client Credentials
    # da Eq. 1 (IDENTIDADE_AUTH_URL, _CLIENT_ID, _CLIENT_SECRET e _RESOURCE juntos).
    identidade_credencial: SecretStr | None = None
    identidade_auth_url: str | None = None
    identidade_client_id: str | None = None
    identidade_client_secret: SecretStr | None = None
    identidade_resource: str | None = None
    identidade_scope: str = "perfis:ler"
    # Emitir o token é lento na Eq. 1 (~2,3 s no staging: hash do segredo + consulta ao
    # RBAC), perto dos 3 s padrão; como acontece uma vez a cada ~9 min, o limite é maior.
    identidade_auth_timeout_segundos: float = Field(default=10.0, gt=0)

    smtp_host: str = "localhost"
    smtp_porta: int = 1025
    smtp_remetente: str = "notificacoes@financeiro-eq5.local"
    smtp_timeout_segundos: float = Field(default=5.0, gt=0)
    email_admin: str = "admin@financeiro-eq5.local"

    webhook_timeout_segundos: float = Field(default=5.0, gt=0)
    webhook_segredo_cifragem: Annotated[SecretStr, Field(min_length=32)] | None = None

    fila_retry_ttls_ms: Annotated[tuple[TtlMs, ...], Field(min_length=1, max_length=10)] = (
        TTLS_RETRY_PADRAO_MS
    )
    relay_intervalo_segundos: float = Field(default=1.0, gt=0)
    consumidor_pausa_em_erro_segundos: float = Field(default=1.0, ge=0)
    # Mensagens em processamento ao mesmo tempo por fila (prefetch do canal).
    consumidor_prefetch: int = Field(default=10, ge=1, le=100)

    @field_validator(
        "identidade_credencial",
        "identidade_auth_url",
        "identidade_client_id",
        "identidade_client_secret",
        "identidade_resource",
        mode="before",
    )
    @classmethod
    def identidade_vazia_e_ausente(cls, valor: object) -> object:
        """O .env de produção escreve as opcionais sem valor como ``''``.

        O nome não pode repetir o de um validador da ``ConfiguracaoBase``: o daqui o
        substituiria, e ``JWT_TIPO=""`` passaria a recusar todos os tokens.
        """
        return None if valor == "" else valor

    @model_validator(mode="after")
    def validar_credencial_da_identidade(self) -> Self:
        campos = {
            "IDENTIDADE_AUTH_URL": self.identidade_auth_url,
            "IDENTIDADE_CLIENT_ID": self.identidade_client_id,
            "IDENTIDADE_CLIENT_SECRET": self.identidade_client_secret,
            "IDENTIDADE_RESOURCE": self.identidade_resource,
        }
        ausentes = [nome for nome, valor in campos.items() if valor is None]
        if 0 < len(ausentes) < len(campos):
            raise ValueError(
                f"Client Credentials da Identidade incompleto: defina {', '.join(ausentes)}."
            )
        if not ausentes and self.identidade_credencial is not None:
            raise ValueError("Use IDENTIDADE_CREDENCIAL ou o Client Credentials, não os dois.")
        return self

    @model_validator(mode="after")
    def exigir_chave_de_cifragem_em_producao(self) -> Self:
        if self.ambiente == "producao" and self.webhook_segredo_cifragem is None:
            raise ValueError("WEBHOOK_SEGREDO_CIFRAGEM é obrigatório em produção.")
        return self

    @property
    def max_retentativas(self) -> int:
        """Uma retentativa por fila de retry (spec: 5 filas)."""
        return len(self.fila_retry_ttls_ms)

    def client_credentials_da_identidade(self) -> ParametrosClientCredentials | None:
        if (
            self.identidade_auth_url is None
            or self.identidade_client_id is None
            or self.identidade_client_secret is None
            or self.identidade_resource is None
        ):
            return None
        return ParametrosClientCredentials(
            url_auth=self.identidade_auth_url,
            client_id=self.identidade_client_id,
            client_secret=self.identidade_client_secret.get_secret_value(),
            resource=self.identidade_resource,
            scope=self.identidade_scope,
        )

    def timeout_da_emissao_de_token(self) -> httpx.Timeout:
        return httpx.Timeout(
            self.identidade_auth_timeout_segundos, connect=self.http_timeout_conexao
        )

    def segredo_de_cifragem(self) -> str:
        """Fora de produção, sem chave própria, deriva do segredo de serviço."""
        segredo = self.webhook_segredo_cifragem or self.token_servico_segredo
        return segredo.get_secret_value()

    def politica_de_url(self) -> PoliticaDeUrl:
        """https obrigatório e sem host interno, exceto em ``local`` e ``teste``."""
        local = self.ambiente != "producao"
        return PoliticaDeUrl(permitir_http=local, permitir_rede_interna=local)
