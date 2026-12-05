"""Credencial de serviço para os nossos workers chamarem outras equipes (spec §3.6).

- ``CredencialFixa``: um Bearer fixo, vindo da configuração.
- ``ProvedorClientCredentials``: OAuth 2.0 Client Credentials (RFC 6749 §4.4), como no
  contrato da Eq. 1: ``POST /v1/oauth/tokens`` com ``client_secret_basic``, ``resource``
  (RFC 8707) e ``scope``. Não há refresh token: o token fica em cache e outro é pedido
  um pouco antes de expirar, ou logo depois de um ``invalidar()`` (ex.: o destino
  respondeu 401).

O pedido de token é repetido em timeout, erro de rede e 5xx (o ``ClienteHttp`` cuida
disso): os serviços da Eq. 1 dormem no plano gratuito e a primeira chamada pode falhar.
Se ainda assim falhar, sai ``ErroDependenciaIndisponivel``, e a tarefa volta para a
fila de retry. O segredo e o token nunca vão para os logs.
"""

import asyncio
import base64
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from plataforma.cliente_http import ClienteHttp
from plataforma.erros import ErroDependenciaIndisponivel
from plataforma.logs import obter_logger

_log = obter_logger(__name__)

ROTA_DE_EMISSAO = "/v1/oauth/tokens"
MARGEM_RENOVACAO_SEGUNDOS = 60.0


class ProvedorDeCredencial(Protocol):
    async def obter(self) -> str: ...

    def invalidar(self) -> None: ...


class CredencialFixa:
    def __init__(self, valor: str) -> None:
        self._valor = valor

    async def obter(self) -> str:
        return self._valor

    def invalidar(self) -> None:
        """Nada a renovar: o valor vem da configuração."""

    def __repr__(self) -> str:
        return "CredencialFixa(***)"


@dataclass(frozen=True, slots=True)
class ParametrosClientCredentials:
    url_auth: str
    client_id: str
    client_secret: str = field(repr=False)
    resource: str
    scope: str


class _RespostaToken(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: str = Field(min_length=1)
    token_type: str
    expires_in: int = Field(gt=0)


class _ErroOAuth(BaseModel):
    model_config = ConfigDict(extra="ignore")

    error: str | None = None


def _erro_oauth(conteudo: bytes) -> str | None:
    """O campo ``error`` da resposta OAuth (ex.: ``invalid_client``), quando houver."""
    try:
        return _ErroOAuth.model_validate_json(conteudo).error
    except ValidationError:
        return None


class ProvedorClientCredentials:
    def __init__(
        self,
        http: ClienteHttp,
        parametros: ParametrosClientCredentials,
        *,
        margem_segundos: float = MARGEM_RENOVACAO_SEGUNDOS,
        relogio: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._client_id = parametros.client_id
        basico = f"{parametros.client_id}:{parametros.client_secret}".encode()
        self._autorizacao = f"Basic {base64.b64encode(basico).decode()}"
        self._formulario = {
            "grant_type": "client_credentials",
            "resource": parametros.resource,
            "scope": parametros.scope,
        }
        self._margem = margem_segundos
        self._relogio = relogio
        self._token: str | None = None
        self._renovar_em = 0.0
        self._trava = asyncio.Lock()

    async def obter(self) -> str:
        token = self._token_valido()
        if token is not None:
            return token
        async with self._trava:
            token = self._token_valido()
            if token is None:
                token = await self._emitir()
            return token

    def invalidar(self) -> None:
        self._token = None
        self._renovar_em = 0.0

    async def fechar(self) -> None:
        await self._http.fechar()

    def _token_valido(self) -> str | None:
        if self._token is not None and self._relogio() < self._renovar_em:
            return self._token
        return None

    async def _emitir(self) -> str:
        pedido_em = self._relogio()
        resposta = await self._http.requisitar(
            "POST",
            ROTA_DE_EMISSAO,
            data=self._formulario,
            headers={"Authorization": self._autorizacao},
            seguro_para_repetir=True,
        )
        if resposta.status_code != 200:
            _log.error(
                "token_servico_recusado",
                dependencia=self._http.dependencia,
                client_id=self._client_id,
                status=resposta.status_code,
                erro_oauth=_erro_oauth(resposta.content),
            )
            raise ErroDependenciaIndisponivel(
                self._http.dependencia,
                f"Emissão do token de serviço recusada: HTTP {resposta.status_code}.",
            )
        try:
            dados = _RespostaToken.model_validate_json(resposta.content)
        except ValidationError as erro:
            raise ErroDependenciaIndisponivel(
                self._http.dependencia, "Resposta de token de serviço inválida."
            ) from erro
        if dados.token_type.lower() != "bearer":
            raise ErroDependenciaIndisponivel(
                self._http.dependencia, f"Tipo de token não suportado: {dados.token_type}."
            )
        margem = min(self._margem, dados.expires_in / 2)
        self._token = dados.access_token
        self._renovar_em = pedido_em + dados.expires_in - margem
        _log.info(
            "token_servico_emitido",
            dependencia=self._http.dependencia,
            client_id=self._client_id,
            validade_segundos=dados.expires_in,
        )
        return dados.access_token
