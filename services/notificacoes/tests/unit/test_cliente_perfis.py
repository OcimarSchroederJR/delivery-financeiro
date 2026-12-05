from typing import Any

import httpx
import pytest
import respx

from notificacoes.adaptadores.clientes.perfis import ClientePerfisHttp
from notificacoes.aplicacao.portas import Perfil, PerfilInvalido, PerfilNaoEncontrado
from plataforma.cliente_http import ClienteHttp
from plataforma.erros import ErroDependenciaIndisponivel
from plataforma.oauth import CredencialFixa, ProvedorDeCredencial

BASE = "http://identidade.teste"
PERFIL_JSON = {"id": "cliente-1", "nome": "Ana", "email": "cliente-1@exemplo.com", "papel": None}


class Relogio:
    def __init__(self) -> None:
        self.agora = 0.0

    def __call__(self) -> float:
        return self.agora


class CredencialRenovavel:
    """Um token diferente a cada invalidação, como o Client Credentials."""

    def __init__(self) -> None:
        self.emitidos = 0
        self._atual: str | None = None

    async def obter(self) -> str:
        if self._atual is None:
            self.emitidos += 1
            self._atual = f"tok-{self.emitidos}"
        return self._atual

    def invalidar(self) -> None:
        self._atual = None


def _perfis(
    *, relogio: Relogio | None = None, credencial: ProvedorDeCredencial | None = None
) -> ClientePerfisHttp:
    return ClientePerfisHttp(
        ClienteHttp("identidade", BASE, espera_base=0, espera_maxima=0),
        credencial=credencial,
        ttl_segundos=300.0,
        relogio=relogio or Relogio(),
    )


@respx.mock
async def test_busca_perfil_e_usa_cache_por_5_minutos() -> None:
    rota = respx.get(f"{BASE}/perfis/cliente-1").mock(
        return_value=httpx.Response(200, json=PERFIL_JSON)
    )
    relogio = Relogio()
    perfis = _perfis(relogio=relogio)
    assert await perfis.obter("cliente-1") == Perfil("cliente-1", "cliente-1@exemplo.com", "Ana")
    relogio.agora = 299.0
    await perfis.obter("cliente-1")
    assert rota.call_count == 1
    relogio.agora = 301.0
    await perfis.obter("cliente-1")
    assert rota.call_count == 2
    await perfis.fechar()


@respx.mock
async def test_envia_credencial_de_servico_so_quando_configurada() -> None:
    rota = respx.get(f"{BASE}/perfis/cliente-1").mock(
        return_value=httpx.Response(200, json=PERFIL_JSON)
    )
    await _perfis(credencial=CredencialFixa("credencial-eq1")).obter("cliente-1")
    assert rota.calls.last.request.headers["Authorization"] == "Bearer credencial-eq1"
    await _perfis().obter("cliente-1")
    assert "Authorization" not in rota.calls.last.request.headers


@respx.mock
async def test_aceita_dominios_de_demonstracao() -> None:
    respx.get(f"{BASE}/perfis/loja-1").mock(
        return_value=httpx.Response(200, json={"id": "loja-1", "email": "loja@financeiro.local"})
    )
    perfil = await _perfis().obter("loja-1")
    assert (perfil.email, perfil.nome) == ("loja@financeiro.local", None)


@respx.mock
async def test_404_e_perfil_nao_encontrado() -> None:
    respx.get(f"{BASE}/perfis/ninguem").mock(return_value=httpx.Response(404))
    with pytest.raises(PerfilNaoEncontrado):
        await _perfis().obter("ninguem")


@respx.mock
@pytest.mark.parametrize(
    "corpo",
    [
        {"id": "c1"},
        {"id": "c1", "email": "sem-arroba"},
        {"id": "c1", "email": "a b@exemplo.com"},
    ],
)
async def test_perfil_sem_email_valido(corpo: dict[str, Any]) -> None:
    respx.get(f"{BASE}/perfis/c1").mock(return_value=httpx.Response(200, json=corpo))
    with pytest.raises(PerfilInvalido):
        await _perfis().obter("c1")


@respx.mock
@pytest.mark.parametrize("status", [503, 401])
async def test_identidade_fora_ou_recusando_e_erro_transitorio(status: int) -> None:
    respx.get(f"{BASE}/perfis/c1").mock(return_value=httpx.Response(status))
    with pytest.raises(ErroDependenciaIndisponivel):
        await _perfis().obter("c1")


@respx.mock
async def test_401_invalida_o_token_e_a_retentativa_usa_outro() -> None:
    rota = respx.get(f"{BASE}/perfis/c1").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json=PERFIL_JSON)]
    )
    credencial = CredencialRenovavel()
    perfis = _perfis(credencial=credencial)
    with pytest.raises(ErroDependenciaIndisponivel):
        await perfis.obter("c1")
    await perfis.obter("c1")
    assert [chamada.request.headers["Authorization"] for chamada in rota.calls] == [
        "Bearer tok-1",
        "Bearer tok-2",
    ]


@respx.mock
async def test_outros_erros_nao_invalidam_o_token() -> None:
    respx.get(f"{BASE}/perfis/c1").mock(return_value=httpx.Response(503))
    credencial = CredencialRenovavel()
    with pytest.raises(ErroDependenciaIndisponivel):
        await _perfis(credencial=credencial).obter("c1")
    assert await credencial.obter() == "tok-1"


@respx.mock
async def test_base_com_v1_chama_perfis_sob_o_prefixo() -> None:
    rota = respx.get("http://identidade.teste/v1/perfis/u1").mock(
        return_value=httpx.Response(200, json={"id": "u1", "nome": "U", "email": "u@exemplo.com"})
    )
    cliente = ClientePerfisHttp(ClienteHttp("identidade", "http://identidade.teste/v1"))
    perfil = await cliente.obter("u1")
    assert (perfil.id, perfil.email) == ("u1", "u@exemplo.com")
    assert rota.call_count == 1
