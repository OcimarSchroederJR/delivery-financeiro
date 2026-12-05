import asyncio
import base64
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from plataforma.cliente_http import ClienteHttp
from plataforma.erros import ErroDependenciaIndisponivel
from plataforma.oauth import CredencialFixa, ParametrosClientCredentials, ProvedorClientCredentials

AUTH = "http://auth.teste"
URL_TOKEN = f"{AUTH}/v1/oauth/tokens"
SEGREDO = "segredo-m2m-de-teste"
PARAMETROS = ParametrosClientCredentials(
    url_auth=AUTH,
    client_id="worker-notificacoes",
    client_secret=SEGREDO,
    resource="https://perfis.teste",
    scope="perfis:ler",
)


class Relogio:
    def __init__(self) -> None:
        self.agora = 1_000.0

    def __call__(self) -> float:
        return self.agora


def _token(valor: str = "tok-1", validade: int = 600, tipo: str = "Bearer") -> httpx.Response:
    corpo = {"access_token": valor, "token_type": tipo, "expires_in": validade}
    return httpx.Response(200, json=corpo)


def _provedor(relogio: Relogio | None = None) -> ProvedorClientCredentials:
    return ProvedorClientCredentials(
        ClienteHttp("identidade-auth", AUTH, espera_base=0, espera_maxima=0),
        PARAMETROS,
        relogio=relogio or Relogio(),
    )


@respx.mock
async def test_pede_token_com_basic_auth_resource_e_scope() -> None:
    rota = respx.post(URL_TOKEN).mock(return_value=_token())
    assert await _provedor().obter() == "tok-1"
    pedido = rota.calls.last.request
    esperado = base64.b64encode(f"worker-notificacoes:{SEGREDO}".encode()).decode()
    assert pedido.headers["Authorization"] == f"Basic {esperado}"
    assert pedido.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert parse_qs(pedido.content.decode()) == {
        "grant_type": ["client_credentials"],
        "resource": ["https://perfis.teste"],
        "scope": ["perfis:ler"],
    }


@respx.mock
async def test_reusa_o_token_e_renova_60_s_antes_de_expirar() -> None:
    rota = respx.post(URL_TOKEN).mock(side_effect=[_token("tok-1"), _token("tok-2")])
    relogio = Relogio()
    provedor = _provedor(relogio)
    assert await provedor.obter() == "tok-1"
    relogio.agora += 539
    assert await provedor.obter() == "tok-1"
    assert rota.call_count == 1
    relogio.agora += 1
    assert await provedor.obter() == "tok-2"
    assert rota.call_count == 2


@respx.mock
async def test_token_curto_renova_na_metade_da_validade() -> None:
    rota = respx.post(URL_TOKEN).mock(side_effect=[_token(validade=60), _token("tok-2")])
    relogio = Relogio()
    provedor = _provedor(relogio)
    await provedor.obter()
    relogio.agora += 29
    await provedor.obter()
    assert rota.call_count == 1
    relogio.agora += 1
    assert await provedor.obter() == "tok-2"


@respx.mock
async def test_invalidar_pede_outro_token() -> None:
    rota = respx.post(URL_TOKEN).mock(side_effect=[_token("tok-1"), _token("tok-2")])
    provedor = _provedor()
    await provedor.obter()
    provedor.invalidar()
    assert await provedor.obter() == "tok-2"
    assert rota.call_count == 2


@respx.mock
async def test_chamadas_simultaneas_pedem_um_token_so() -> None:
    rota = respx.post(URL_TOKEN).mock(return_value=_token())
    provedor = _provedor()
    tokens = await asyncio.gather(*(provedor.obter() for _ in range(5)))
    assert tokens == ["tok-1"] * 5
    assert rota.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    "falha",
    [httpx.ConnectTimeout("acordando"), httpx.ReadTimeout("acordando"), httpx.Response(502)],
)
async def test_servico_acordando_a_tentativa_seguinte_funciona(
    falha: httpx.Response | Exception,
) -> None:
    rota = respx.post(URL_TOKEN).mock(side_effect=[falha, _token()])
    assert await _provedor().obter() == "tok-1"
    assert rota.call_count == 2


@respx.mock
async def test_auth_fora_vira_dependencia_indisponivel() -> None:
    rota = respx.post(URL_TOKEN).mock(side_effect=httpx.ConnectError("fora"))
    with pytest.raises(ErroDependenciaIndisponivel) as erro:
        await _provedor().obter()
    assert erro.value.dependencia == "identidade-auth"
    assert rota.call_count == 3


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 403])
async def test_recusa_nao_repete_e_loga_sem_o_segredo(status: int) -> None:
    rota = respx.post(URL_TOKEN).mock(
        return_value=httpx.Response(status, json={"error": "invalid_client", "erro": True})
    )
    with capture_logs() as logs, pytest.raises(ErroDependenciaIndisponivel):
        await _provedor().obter()
    assert rota.call_count == 1
    recusa = next(log for log in logs if log["event"] == "token_servico_recusado")
    assert recusa["status"] == status
    assert recusa["erro_oauth"] == "invalid_client"
    assert recusa["client_id"] == "worker-notificacoes"
    assert SEGREDO not in repr(logs)


@respx.mock
@pytest.mark.parametrize(
    "resposta",
    [
        httpx.Response(200, json={"token_type": "Bearer", "expires_in": 600}),
        httpx.Response(200, json={"access_token": "t", "token_type": "Bearer"}),
        httpx.Response(200, text="não é json"),
        _token(tipo="mac"),
    ],
)
async def test_resposta_de_token_invalida(resposta: httpx.Response) -> None:
    respx.post(URL_TOKEN).mock(return_value=resposta)
    with pytest.raises(ErroDependenciaIndisponivel):
        await _provedor().obter()


@respx.mock
async def test_token_nao_aparece_nos_logs() -> None:
    respx.post(URL_TOKEN).mock(return_value=_token("token-secreto"))
    with capture_logs() as logs:
        await _provedor().obter()
    assert any(log["event"] == "token_servico_emitido" for log in logs)
    assert "token-secreto" not in repr(logs)


async def test_credencial_fixa() -> None:
    credencial = CredencialFixa("valor-fixo")
    assert await credencial.obter() == "valor-fixo"
    credencial.invalidar()
    assert await credencial.obter() == "valor-fixo"
    assert "valor-fixo" not in repr(credencial)
    assert SEGREDO not in repr(PARAMETROS)
