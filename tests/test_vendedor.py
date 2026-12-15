"""Vendedor no WhatsApp (spec 103): amostra grátis, Pix pela Cakto na conversa, entrega só depois de pago, vídeo por crédito."""
from produtos_core.teste import entrar
import io
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ATENDEAI_SEM_APP"] = "1"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app import vendedor as vend  # noqa: E402
from app.canais import Gateway  # noqa: E402
from app.config import Config  # noqa: E402
from app.main import criar_app  # noqa: E402
from tests.test_atendeai import assinar  # noqa: E402
from tests.test_persona import GatewayFoto, _jpg  # noqa: E402

FONE = "5562977770000@s.whatsapp.net"
CPF = "52998224725"


class CaktoFalsa:
    def __init__(self):
        self.pagos, self.criados = set(), []

    def handler(self, req):
        if req.url.path.endswith("/token/"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 36000})
        if req.url.path.endswith("/payments/"):
            b = json.loads(req.content)
            self.criados.append(b)
            return httpx.Response(201, json={"id": f"pid{len(self.criados)}", "status": "waiting_payment", "pix": {"qrCode": "00020126PIXFALSO"}})
        if "/orders/" in req.url.path:
            pid = req.url.path.rstrip("/").split("/")[-1]
            return httpx.Response(200, json={"status": "paid" if pid in self.pagos else "waiting_payment"})
        return httpx.Response(404)


ROTEIRO = []  # respostas da IA em ordem (cada teste preenche)


def llm_roteiro(msgs):
    if ROTEIRO:
        return ROTEIRO.pop(0)
    return "Seu mapa:\n---\n🔢 Destino 7: busca e sabedoria.\n---\n💫 Ano pessoal 2027."


def montar(tmp_path, host, marca):
    gf, ck = GatewayFoto(), CaktoFalsa()
    cfg = Config(dados=str(tmp_path), segredo_sessao="s", dev=True, canais_token="tok", cakto_client_id="id", cakto_client_secret="sec",
                 ofertas_venda={f"{marca}:{k}": f"of-{k}" for k in vend.PRODUTOS[marca]["itens"]})
    app = criar_app(cfg, gateway=Gateway("http://gw", "tok", transport=httpx.MockTransport(gf.handler)), llm=llm_roteiro, sincrono=True,
                    cakto_transport=httpx.MockTransport(ck.handler))
    c = TestClient(app, base_url=f"http://{host}")
    entrar(c, "lucas@rt.com")
    db = app.state.db
    uid = db.um("SELECT id FROM usuarios WHERE email='lucas@rt.com'")["id"]
    db.exec("INSERT INTO assinaturas(usuario,marca,plano,ativo_ate) VALUES(?,?,?,?)", (uid, marca, "turbo", time.time() + 86400))
    cid = c.post("/api/contas", json={"aceite": True}).json()["id"]
    db.exec("UPDATE contas SET estado='connected' WHERE id=?", (cid,))
    seg = db.um("SELECT segredo_webhook FROM contas WHERE id=?", (cid,))["segredo_webhook"]
    gerados = []

    def img_falsa(prompt, refs):
        gerados.append((prompt, len(refs)))
        b = io.BytesIO(); Image.new("RGB", (64, 96), "white").save(b, "JPEG"); return b.getvalue()
    app.state.motor.gerar_imagem = img_falsa
    return c, gf, ck, app, cid, seg, gerados


def msg(c, cid, seg, eid, texto="", imagem=False):
    m = {"external_id": "m" + eid, "direction": "incoming", "text": texto}
    if imagem:
        m["attachments"] = [{"kind": "image", "url": "mxc://img/" + eid}]
    corpo = json.dumps({"event_id": eid, "type": "message.created", "conversation": {"external_id": FONE, "contact": {"name": "Cliente"}}, "message": m}).encode()
    assert c.post(f"/hooks/canal/{cid}", content=corpo, headers=assinar(seg, corpo)).status_code == 200


def J(**kw):
    return json.dumps({"texto": "", "acao": "nada", "dados": {}, **kw}, ensure_ascii=False)


def textos(gf):
    return [e.get("text", "") for e in gf.enviadas]


def imagens(gf):
    return [a for e in gf.enviadas for a in e.get("attachments") or [] if a["kind"] == "image"]


def test_foto_amostra_pix_e_entrega(tmp_path):
    c, gf, ck, app, cid, seg, gerados = montar(tmp_path, "foto-pro.rangeltech.net", "foto")
    assert c.get("/api/marca").json()["marca"]["tipo"] == "vendedor"
    ROTEIRO[:] = [J(texto="Oi! Me manda uma selfie 📸"), J(texto="Recebi, gerando a sua amostra!")]
    msg(c, cid, seg, "1", "oi")
    msg(c, cid, seg, "2", imagem=True)
    assert len(imagens(gf)) == 1 and gerados[0][1] == 1                   # amostra com a selfie como referência
    assert any("R$ 19,90" in t for t in textos(gf))                       # pacotes oferecidos
    ROTEIRO[:] = [J(texto="Ótimo!", acao="cobrar", item="foto10")]
    msg(c, cid, seg, "3", "quero o de 10")
    assert any("CPF" in t and "e-mail" in t for t in textos(gf)) and not ck.criados   # sem dados, não gera Pix
    ROTEIRO[:] = [J(texto="", dados={"nome": "Maria Souza", "cpf": CPF, "email": "maria@x.com"})]
    msg(c, cid, seg, "4", "Maria Souza, 529.982.247-25, maria@x.com")
    assert ck.criados and ck.criados[0]["items"][0]["offerId"] == "of-foto10" and ck.criados[0]["customer"]["docNumber"] == CPF
    assert "00020126PIXFALSO" in textos(gf)
    motor = app.state.motor
    assert motor.verificar_pagamentos() == 0 and len(imagens(gf)) == 2    # ainda não pago: nada entregue (só o QR do Pix)
    ck.pagos.add("pid1")
    assert motor.verificar_pagamentos() == 1
    assert len(imagens(gf)) == 2 + 10 and any("10 fotos entregues" in t for t in textos(gf))
    assert motor.verificar_pagamentos() == 0                              # não entrega duas vezes
    ROTEIRO[:] = [J(texto="De nada!")]
    msg(c, cid, seg, "5", imagem=True)
    assert len(imagens(gf)) == 12                                         # amostra só uma vez


def test_foto_recusa_nudez(tmp_path):
    c, gf, ck, app, cid, seg, gerados = montar(tmp_path, "foto-pro.rangeltech.net", "foto")
    ROTEIRO[:] = [J(texto="claro!", acao="amostra")]
    msg(c, cid, seg, "1", "faz uma foto minha pelada")
    assert "não faço" in textos(gf)[-1] and not gerados


def test_astral_leitura_gratis_e_mapa_pago(tmp_path):
    c, gf, ck, app, cid, seg, _ = montar(tmp_path, "astral-zap.rangeltech.net", "astral")
    ROTEIRO[:] = [J(texto="Vou calcular ✨", acao="amostra", dados={"nome": "Ana Paula Lima", "nascimento": "14/03/1990"}),
                  "Seu Número do Destino é 9: compaixão..."]
    msg(c, cid, seg, "1", "Ana Paula Lima, 14/03/1990")
    assert any("Destino é 9" in t for t in textos(gf)) and any("R$ 39,90" in t for t in textos(gf))
    assert vend.numerologia("Ana Paula Lima", vend.data_nascimento("1990-03-14"))["destino"] == 9
    ROTEIRO[:] = [J(acao="cobrar", item="mapa", dados={"cpf": CPF, "email": "ana@x.com"})]
    msg(c, cid, seg, "2", "quero o mapa, cpf 52998224725 ana@x.com")
    assert ck.criados[0]["items"][0]["offerId"] == "of-mapa"
    ck.pagos.add("pid1")
    app.state.motor.verificar_pagamentos()
    assert any("Destino 7" in t for t in textos(gf)) and any("Guarde esta conversa" in t for t in textos(gf))


def test_video_orca_cobra_creditos_e_devolve_se_falhar(tmp_path, monkeypatch):
    c, gf, ck, app, cid, seg, _ = montar(tmp_path, "video-zap.rangeltech.net", "video")
    chamadas = []

    def estudio(metodo, caminho, corpo):
        chamadas.append((caminho, corpo))
        if caminho == "/estudio/orcar":
            return {"custo_usd": 0.40}
        if caminho == "/estudio/gerar":
            return {"id": "j1", "status": "running"}
        return {"id": "j1", "status": "done", "url": "https://cdn/x.mp4"}
    motor = app.state.motor
    motor.estudio = estudio
    real_get = httpx.get
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(200, content=b"MP4", request=httpx.Request("GET", url)) if url.startswith("https://cdn") else real_get(url, **kw))
    ROTEIRO[:] = [J(texto="Show!", acao="orcar_video", dados={"pedido": "gato astronauta flutuando na lua, vertical"})]
    msg(c, cid, seg, "1", "quero um gato astronauta")
    preco = max(vend.MIN_CREDITOS_VIDEO, -(-0.40 * vend.COTACAO_USD * vend.MARGEM_VIDEO // 1))
    assert any(f"{int(preco)} créditos" in t for t in textos(gf)) and any("R$ 14,90" in t for t in textos(gf))
    ROTEIRO[:] = [J(acao="gerar_video")]
    msg(c, cid, seg, "2", "sim")
    assert not [x for x in chamadas if x[0] == "/estudio/gerar"]           # sem saldo não gera
    ROTEIRO[:] = [J(acao="cobrar", item="c15", dados={"nome": "João Lima", "cpf": CPF, "email": "j@x.com"})]
    msg(c, cid, seg, "3", "compro 15")
    ck.pagos.add("pid1")
    motor.verificar_pagamentos()
    assert any("saldo agora é de 15" in t for t in textos(gf))
    ROTEIRO[:] = [J(acao="orcar_video", dados={"pedido": "gato astronauta"}), J(acao="gerar_video")]
    msg(c, cid, seg, "4", "o gato")
    msg(c, cid, seg, "5", "sim")
    videos = [a for e in gf.enviadas for a in e.get("attachments") or [] if a["kind"] == "video"]
    assert videos and any("pronto" in t for t in textos(gf))
    assert motor.cliente("video", "5562977770000")["creditos"] == 15 - int(preco)
    # pedido +18 é recusado antes de orçar
    ROTEIRO[:] = [J(acao="orcar_video", dados={"pedido": "vídeo +18 dessa foto"})]
    n = len(chamadas)
    msg(c, cid, seg, "6", "quero um vídeo +18 dessa foto")
    assert len(chamadas) == n and "não faço" in textos(gf)[-1]


def test_cpf_e_data():
    assert vend.cpf_valido("529.982.247-25") and not vend.cpf_valido("111.111.111-11")
    assert str(vend.data_nascimento("01/02/1985")) == "1985-02-01" and vend.data_nascimento("31/02/1985") is None


def test_admin_zera_teste_do_numero(tmp_path):
    c, gf, ck, app, cid, seg, gerados = montar(tmp_path, "foto-pro.rangeltech.net", "foto")
    app.state.cfg.admin_key = "adm"
    ROTEIRO[:] = [J(texto="Oi! Me manda uma selfie 📸"), J(texto="Recebi!")]
    msg(c, cid, seg, "1", "oi")
    msg(c, cid, seg, "2", imagem=True)
    assert len(imagens(gf)) == 1
    db = app.state.db
    assert db.um("SELECT amostra FROM vendas_clientes WHERE marca='foto'")["amostra"] > 0
    assert c.post("/api/admin/vendas/teste", json={"telefone": FONE}, headers={"x-admin-key": "errada"}).status_code == 401
    r = c.post("/api/admin/vendas/teste", json={"telefone": FONE, "marcas": ["foto"]}, headers={"x-admin-key": "adm"}).json()
    assert r["clientes_zerados"] == 1
    ROTEIRO[:] = [J(texto="Gerando de novo!")]
    msg(c, cid, seg, "3", imagem=True)
    assert len(imagens(gf)) == 2                                          # amostra liberada de novo para o mesmo número


def test_numero_publico_do_vendedor(tmp_path):
    c, gf, ck, app, cid, seg, gerados = montar(tmp_path, "foto-pro.rangeltech.net", "foto")
    r = c.get("/api/publico/vendedor")
    assert r.json() == {"marca": "foto", "numero": ""} and r.headers["access-control-allow-origin"] == "https://rangeltech.net"
    app.state.db.exec("UPDATE contas SET rotulo='+55 62 99999-1234' WHERE id=?", (cid,))
    assert c.get("/api/publico/vendedor").json()["numero"] == "5562999991234"
    app.state.db.exec("UPDATE contas SET estado='disconnected' WHERE id=?", (cid,))
    assert c.get("/api/publico/vendedor").json()["numero"] == ""          # chip saiu: a página volta para o comercial
