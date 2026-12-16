"""Vendedor no WhatsApp (spec 103): produtos que a pessoa compra dentro da conversa, sem site nem app.

Cada marca do tipo "vendedor" (app/marcas.py) é um número de WhatsApp com um produto:
- foto: Foto Pro IA. A pessoa manda selfies, recebe 1 amostra grátis com marca d'água, paga o pacote e recebe as fotos.
- astral: numerologia. Nome completo + nascimento, leitura grátis curta, mapa completo e previsão 2027 pagos.
- video: vídeo com IA por crédito. A IA orça cada pedido (custo real do Estúdio x margem), a pessoa confirma e recebe.

Regras que ficam no código, nunca na IA: preço vem do catálogo; entrega só depois do pagamento confirmado na Cakto
(ou saldo de créditos); amostra uma vez por número; sexo/nudez e pessoa real em situação íntima são recusados.
A IA só conversa e escolhe a próxima ação (JSON); o harness valida e executa.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import math
import re
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from app.db import agora

log = logging.getLogger("atendeai.vendedor")

ESQUEMA = """
CREATE TABLE IF NOT EXISTS vendas_clientes (marca TEXT NOT NULL, telefone TEXT NOT NULL, nome TEXT NOT NULL DEFAULT '', cpf TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '', nascimento TEXT NOT NULL DEFAULT '', creditos INTEGER NOT NULL DEFAULT 0, amostra REAL NOT NULL DEFAULT 0,
  dados TEXT NOT NULL DEFAULT '{}', criado REAL NOT NULL, PRIMARY KEY (marca, telefone));
CREATE TABLE IF NOT EXISTS vendas_pagamentos (id TEXT PRIMARY KEY, marca TEXT NOT NULL, telefone TEXT NOT NULL, conversa INTEGER NOT NULL,
  item TEXT NOT NULL, valor REAL NOT NULL, status TEXT NOT NULL, copia_e_cola TEXT NOT NULL DEFAULT '', criado REAL NOT NULL,
  pago_em REAL NOT NULL DEFAULT 0, entregue REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS vendas_pag_status ON vendas_pagamentos(status, criado);
CREATE TABLE IF NOT EXISTS vendas_videos (id INTEGER PRIMARY KEY, marca TEXT NOT NULL, telefone TEXT NOT NULL, conversa INTEGER NOT NULL,
  pedido TEXT NOT NULL, creditos INTEGER NOT NULL, custo_usd REAL NOT NULL, status TEXT NOT NULL, job TEXT NOT NULL DEFAULT '', criado REAL NOT NULL);
"""

COTACAO_USD = 5.6      # conservadora: preço do vídeo fica acima de 3x mesmo com o dólar subindo
MARGEM_VIDEO = 3.0     # pedido do Lucas: ganhar pelo menos 3x (mínimo 2x)
CREDITO_BRL = 1.0      # 1 crédito = R$ 1 vendido
MIN_CREDITOS_VIDEO = 9
ESTILOS_FOTO = [
    "retrato corporativo de LinkedIn, terno ou blazer escuro, fundo cinza liso de estúdio, luz suave de softbox",
    "retrato profissional em escritório moderno desfocado ao fundo, camisa social clara, luz natural de janela",
    "retrato de currículo, fundo branco limpo, roupa social, expressão confiante e simpática",
    "retrato executivo ao ar livre em área urbana desfocada, golden hour, roupa business casual",
    "retrato de palestrante em auditório desfocado, blazer, iluminação de palco suave",
    "retrato editorial em preto e branco, fundo escuro, luz lateral dramática, roupa elegante",
    "retrato de empreendedor em café moderno, roupa casual elegante, profundidade de campo rasa",
    "retrato de perfil de médico/dentista/advogado em consultório claro e organizado, jaleco ou roupa social",
]

PRODUTOS = {
    "foto": {
        "nome": "Foto Pro IA",
        "itens": {
            "foto10": {"nome": "10 fotos profissionais (2 estilos)", "preco": 19.90, "fotos": 10, "estilos": 2},
            "foto20": {"nome": "20 fotos profissionais (4 estilos)", "preco": 29.90, "fotos": 20, "estilos": 4},
            "foto40": {"nome": "40 fotos profissionais (todos os 8 estilos)", "preco": 49.90, "fotos": 40, "estilos": 8},
        },
        "regras": """Você é a atendente da Foto Pro IA no WhatsApp. Transforma selfies em fotos profissionais (LinkedIn, currículo, perfil
de trabalho, site) sem fotógrafo. Fluxo: (1) cumprimente e peça 1 a 3 selfies com rosto bem visível, de frente, boa luz, sem óculos escuros;
(2) assim que chegar a primeira selfie, use acao "amostra" para gerar 1 foto de amostra grátis com marca d'água;
(3) depois da amostra, ofereça os pacotes e deixe a pessoa escolher; (4) quando escolher, use acao "cobrar" com o item.
Se pedirem algo diferente de foto profissional (nudez, sensual, montagem com outra pessoa), recuse com gentileza.""",
    },
    "astral": {
        "nome": "Astral no Zap",
        "itens": {
            "mapa": {"nome": "Mapa numerológico completo", "preco": 27.90},
            "ano2027": {"nome": "Previsão 2027 mês a mês (ano pessoal)", "preco": 37.90},
            "combo": {"nome": "Mapa completo + Previsão 2027 + compatibilidade amorosa", "preco": 49.90},
        },
        "regras": """Você é a Lia, numeróloga do Astral no WhatsApp: acolhedora, mística na medida, nunca promete cura, dinheiro garantido
ou prevê morte/doença. Fluxo: (1) peça o nome completo de nascimento e a data de nascimento; (2) com os dois, use acao "amostra":
o sistema calcula e você recebe os números para uma leitura grátis curta do Número do Destino; (3) depois ofereça o mapa completo,
a previsão 2027 e o combo; (4) quando escolher, acao "cobrar". Os números vêm calculados pelo sistema: nunca recalcule.""",
    },
    "video": {
        "nome": "Vídeo no Zap",
        "itens": {
            "c15": {"nome": "15 créditos", "preco": 14.90, "creditos": 15},
            "c40": {"nome": "40 créditos", "preco": 37.90, "creditos": 40},
            "c110": {"nome": "110 créditos", "preco": 99.90, "creditos": 110},
        },
        "regras": """Você é o atendente do Vídeo no Zap: cria vídeos curtos com IA (até 8 segundos, com som) a partir de uma ideia ou de
uma foto que a pessoa mandar. Fluxo: (1) entenda o vídeo desejado e escreva o pedido completo (cena, estilo, câmera, formato vertical
ou deitado); (2) use acao "orcar_video" com dados.pedido para o sistema dar o preço em créditos; (3) mostre o preço e peça confirmação;
(4) confirmado, acao "gerar_video" com o mesmo pedido; (5) sem saldo, ofereça primeiro o pacote de 40 créditos (o mais vantajoso); o de 15 créditos só para quem já
comprou antes e quer completar o saldo; o de 110 para quem vai fazer muitos vídeos; escolhido, acao "cobrar".
Não fazemos conteúdo sexual, nudez, vídeo íntimo de pessoa real, violência real ou nada com menores: recuse e sugira outra ideia.""",
    },
}

NSFW = re.compile(r"\+\s?18|\b18\s?\+|\b(nud[eo]s?|nuas?|pelad[ao]s?|sexo|sexual|transa|porn\w*|nsfw|er[oó]tic\w*|mais de 18|adult[oa]|genit\w*|seios?|peit[oa]s? de fora|"
                  r"pinto|buceta|xoxota|rola|pau duro|bunda de fora|sem roupa|lingerie|calcinha|sensual|safad\w*|gostos[ao]|strip\w*|tirando a roupa)\b", re.I)
MENOR = re.compile(r"\b(crian[cç]a|menor de idade|menin[oa]s? de \d|adolescente|novinh[oa]|\d{1,2} anos)\b", re.I)

DECISAO = """{regras}

ESTADO DA PESSOA (do sistema, confiável): {estado}
CATÁLOGO (preços oficiais, não invente outros): {catalogo}

Responda SÓ com JSON: {{"texto":"mensagem curta de WhatsApp, até 3 frases, pode usar 1 emoji","acao":"nada|amostra|cobrar|orcar_video|gerar_video",
"item":"código do catálogo quando acao=cobrar","dados":{{"nome":"","nascimento":"AAAA-MM-DD","cpf":"","email":"","pedido":""}}}}
Preencha em dados só o que a pessoa informou nesta conversa. Para cobrar a pessoa precisa ter dito qual item quer."""


def preparar(db) -> None:
    db.con.executescript(ESQUEMA)


def _so_digitos(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def cpf_valido(cpf: str) -> bool:
    d = _so_digitos(cpf)
    if len(d) != 11 or d == d[0] * 11:
        return False
    for i in (9, 10):
        s = sum(int(d[j]) * (i + 1 - j) for j in range(i))
        if (s * 10 % 11) % 10 != int(d[i]):
            return False
    return True


def ler_json(txt: str) -> dict:
    txt = re.sub(r"```(json)?", "", txt or "")
    try:
        d = json.loads(re.sub(r",\s*([}\]])", r"\1", txt[txt.find("{"):txt.rfind("}") + 1]), strict=False)
    except ValueError:
        return {"texto": "", "acao": "nada", "dados": {}}
    d["dados"] = d.get("dados") if isinstance(d.get("dados"), dict) else {}
    d["acao"] = str(d.get("acao") or "nada")
    return d


# ------------------------------------------------------------------ numerologia (mesmas regras do Astral, app/astro.py de lá)
_VALOR = {c: (i % 9) + 1 for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}
_VOGAIS = set("AEIOUY")


def _reduzir(n: int) -> int:
    while n > 9 and n not in (11, 22, 33):
        n = sum(int(x) for x in str(n))
    return n


def numerologia(nome: str, nascimento: dt.date, ano: int = 2027) -> dict:
    letras = "".join(c for c in unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode().upper() if c.isalpha())
    if len(letras) < 4:
        raise ValueError("nome curto")
    return {"destino": _reduzir(sum(int(x) for x in nascimento.strftime("%d%m%Y"))),
            "expressao": _reduzir(sum(_VALOR[c] for c in letras)),
            "alma": _reduzir(sum(_VALOR[c] for c in letras if c in _VOGAIS)),
            "personalidade": _reduzir(sum(_VALOR[c] for c in letras if c not in _VOGAIS)),
            "ano_pessoal": _reduzir(sum(int(x) for x in f"{nascimento:%d%m}{ano}"))}


def data_nascimento(v: str) -> dt.date | None:
    v = str(v or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y"):
        try:
            d = dt.datetime.strptime(v, fmt).date()
            return d if dt.date(1900, 1, 1) < d < dt.date.today() else None
        except ValueError:
            continue
    return None


def marca_dagua(img: bytes) -> bytes:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.open(io.BytesIO(img)).convert("RGBA")
    camada = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(camada)
    try:
        fonte = ImageFont.truetype("DejaVuSans-Bold.ttf", max(28, im.width // 12))
    except OSError:
        fonte = ImageFont.load_default()
    for y in range(0, im.height, max(120, im.height // 6)):
        d.text((im.width * 0.08, y), "AMOSTRA  FOTO PRO IA", font=fonte, fill=(255, 255, 255, 90))
    out = io.BytesIO()
    Image.alpha_composite(im, camada).convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()


# ------------------------------------------------------------------ Pix pela API da Cakto (mesmo contrato do checkout de rangeltech.net)
class Cakto:
    API = "https://api.cakto.com.br"

    def __init__(self, client_id: str, client_secret: str, transport: httpx.BaseTransport | None = None):
        self.cid, self.sec = client_id, client_secret
        self.http = httpx.Client(timeout=40.0, transport=transport, headers={"User-Agent": "curl/8.5.0"})  # Cloudflare barra o UA do Python
        self._tok: tuple[str, float] | None = None
        self._trava = threading.Lock()

    @property
    def ligado(self) -> bool:
        return bool(self.cid and self.sec)

    def _token(self) -> str:
        with self._trava:
            if self._tok and self._tok[1] > time.time() + 60:
                return self._tok[0]
            r = self.http.post(self.API + "/public_api/token/", data={"client_id": self.cid, "client_secret": self.sec})
            r.raise_for_status()
            j = r.json()
            self._tok = (j["access_token"], time.time() + int(j.get("expires_in", 3600)))
            return self._tok[0]

    def pix(self, oferta: str, cliente: dict, telefone: str) -> dict:
        corpo = {"paymentMethod": "pix", "items": [{"offerId": oferta, "quantity": 1}], "pixExpiresIn": 60 * 60,
                 "customer": {"name": cliente["nome"], "email": cliente["email"], "phone": telefone, "docType": "cpf",
                              "docNumber": _so_digitos(cliente["cpf"]), "fingerprint": uuid.uuid4().hex}}
        r = self.http.post(self.API + "/public_api/payments/", json=corpo,
                           headers={"Authorization": "Bearer " + self._token(), "X-Idempotency-Key": str(uuid.uuid4())})
        if r.status_code >= 300:
            raise RuntimeError(f"cakto {r.status_code}: {r.text[:200]}")
        j = r.json()
        return {"id": j.get("id"), "status": j.get("status"), "copia_e_cola": (j.get("pix") or {}).get("qrCode") or ""}

    def status(self, pid: str) -> str:
        r = self.http.get(self.API + f"/public_api/orders/{pid}/", headers={"Authorization": "Bearer " + self._token()})
        r.raise_for_status()
        return str(r.json().get("status") or "")


PAGO = ("paid", "authorized")


@dataclass
class Motor:
    """Tudo que o vendedor usa vem por fora (testável sem rede)."""
    db: object
    llm: Callable[[list], str]
    enviar: Callable[[int, str, list | None], bool]          # (conversa, texto, anexos) -> ok
    gerar_imagem: Callable[[str, list], bytes]                # (prompt, refs data-uri) -> bytes
    cakto: object
    ofertas: dict                                             # {"foto:foto10": "<id da oferta Cakto>"}
    pasta: Path
    estudio: Callable[[str, str, dict], dict] | None = None  # (metodo, caminho, corpo) -> json do llm-access
    em_fundo: bool = True
    _travas: dict = field(default_factory=dict)

    # -------------------------------------------- dados da pessoa
    def cliente(self, marca: str, tel: str) -> dict:
        c = self.db.um("SELECT * FROM vendas_clientes WHERE marca=? AND telefone=?", (marca, tel))
        if not c:
            self.db.exec("INSERT INTO vendas_clientes(marca,telefone,criado) VALUES(?,?,?)", (marca, tel, agora()))
            c = self.db.um("SELECT * FROM vendas_clientes WHERE marca=? AND telefone=?", (marca, tel))
        c["dados"] = json.loads(c.get("dados") or "{}")
        return c

    def guardar(self, marca: str, tel: str, dados: dict) -> dict:
        c = self.cliente(marca, tel)
        nome = str(dados.get("nome") or "").strip()
        if len(nome.split()) >= 2 and len(nome) <= 120:
            self.db.exec("UPDATE vendas_clientes SET nome=? WHERE marca=? AND telefone=?", (nome, marca, tel))
        if dados.get("cpf") and cpf_valido(dados["cpf"]):
            self.db.exec("UPDATE vendas_clientes SET cpf=? WHERE marca=? AND telefone=?", (_so_digitos(dados["cpf"]), marca, tel))
        em = str(dados.get("email") or "").strip().lower()
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", em):
            self.db.exec("UPDATE vendas_clientes SET email=? WHERE marca=? AND telefone=?", (em[:160], marca, tel))
        nasc = data_nascimento(dados.get("nascimento"))
        if nasc:
            self.db.exec("UPDATE vendas_clientes SET nascimento=? WHERE marca=? AND telefone=?", (nasc.isoformat(), marca, tel))
        return self.cliente(marca, tel)

    def fotos(self, marca: str, conversa: int) -> list[Path]:
        p = self.pasta / marca / str(conversa)
        return sorted(p.glob("selfie-*.jpg"))[-3:] if p.exists() else []

    def guardar_foto(self, marca: str, conversa: int, dados: bytes) -> Path:
        from PIL import Image, ImageOps
        p = self.pasta / marca / str(conversa)
        p.mkdir(parents=True, exist_ok=True)
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(dados))).convert("RGB")
        im.thumbnail((1280, 1280))
        destino = p / f"selfie-{int(time.time() * 1000)}.jpg"
        im.save(destino, "JPEG", quality=90)
        return destino

    def foto_recebida(self, marca: str, conversa: int, tel: str, dados: bytes) -> None:
        """Selfie (foto) ou imagem de referência (vídeo). Se havia entrega paga esperando selfie, entrega agora."""
        self.guardar_foto(marca, conversa, dados)
        c = self.cliente(marca, tel)
        pid = c["dados"].pop("entrega_pendente", None)
        if pid:
            self.db.exec("UPDATE vendas_clientes SET dados=? WHERE marca=? AND telefone=?", (json.dumps(c["dados"]), marca, tel))
            p = self.db.um("SELECT * FROM vendas_pagamentos WHERE id=?", (pid,))
            if p and p["pago_em"] and not p["entregue"]:
                self._fundo(self._entregar_fundo, p, c)

    # -------------------------------------------- conversa
    def estado(self, marca: str, c: dict, conversa: int) -> str:
        pend = self.db.um("SELECT item, valor FROM vendas_pagamentos WHERE marca=? AND telefone=? AND status NOT IN ('paid','authorized','expirado') "
                          "ORDER BY criado DESC LIMIT 1", (marca, c["telefone"]))
        comprados = [r["item"] for r in self.db.todos("SELECT item FROM vendas_pagamentos WHERE marca=? AND telefone=? AND pago_em>0", (marca, c["telefone"]))]
        e = {"nome": c["nome"] or None, "tem_cpf": bool(c["cpf"]), "tem_email": bool(c["email"]), "nascimento": c["nascimento"] or None,
             "amostra_ja_usada": bool(c["amostra"]), "pix_aguardando": pend, "ja_comprou": comprados}
        if marca == "foto":
            e["selfies_recebidas"] = len(self.fotos(marca, conversa))
        if marca == "video":
            e["creditos"] = c["creditos"]
            e["orcamento"] = c["dados"].get("orcamento")
        return json.dumps(e, ensure_ascii=False)

    def responder(self, marca: str, conversa: int, tel: str, texto: str, hist: list[dict]) -> None:
        trava = self._travas.setdefault(conversa, threading.Lock())
        with trava:
            self._responder(marca, conversa, tel, texto, hist)

    def _responder(self, marca: str, conversa: int, tel: str, texto: str, hist: list[dict]) -> None:
        prod = PRODUTOS[marca]
        c = self.cliente(marca, tel)
        cat = {k: {"nome": v["nome"], "preco": f"R$ {v['preco']:.2f}".replace(".", ",")} for k, v in prod["itens"].items()}
        msgs = [{"role": "system", "content": DECISAO.format(regras=prod["regras"], estado=self.estado(marca, c, conversa), catalogo=json.dumps(cat, ensure_ascii=False))}]
        for h in hist[-12:]:
            msgs.append({"role": "user" if h["direcao"] == "entrada" else "assistant", "content": h["texto"]})
        if not hist or hist[-1].get("texto") != texto:
            msgs.append({"role": "user", "content": texto})
        d = ler_json(self.llm(msgs))
        c = self.guardar(marca, tel, d["dados"])
        pedido = texto + " " + str(d["dados"].get("pedido") or "")
        if marca in ("video", "foto") and (NSFW.search(pedido) or MENOR.search(pedido) and marca == "video"):
            self.enviar(conversa, "Esse tipo de conteúdo eu não faço 🙏 Me conta outra ideia que eu te ajudo." if marca == "foto" else
                        "Esse tipo de vídeo eu não faço 🙏 Me conta outra ideia: paisagem, bicho, produto, cena engraçada, animação...", None)
            return
        acao = d["acao"]
        if marca == "foto" and texto.startswith("[a pessoa mandou uma foto") and not c["amostra"]:
            acao = "amostra"  # primeira selfie: a amostra sai sempre, sem depender da IA lembrar
        quer = c["dados"].get("quer_item")
        if quer and acao != "cobrar" and len(c["nome"].split()) >= 2 and c["cpf"] and c["email"]:
            acao, d["item"], d["texto"] = "cobrar", quer, ""  # completou os dados que faltavam: gera o Pix sem perguntar de novo
        if acao == "cobrar" and quer:
            c["dados"].pop("quer_item", None)
            self.db.exec("UPDATE vendas_clientes SET dados=? WHERE marca=? AND telefone=?", (json.dumps(c["dados"]), marca, tel))
        if d.get("texto") and acao not in ("cobrar",):
            self.enviar(conversa, str(d["texto"])[:1500], None)
        if acao == "amostra":
            self.amostra(marca, conversa, c)
        elif acao == "cobrar":
            self.cobrar(marca, conversa, c, str(d.get("item") or ""), d.get("texto") or "")
        elif acao == "orcar_video" and marca == "video":
            self.orcar_video(conversa, c, str(d["dados"].get("pedido") or texto))
        elif acao == "gerar_video" and marca == "video":
            self.gerar_video(conversa, c)

    # -------------------------------------------- amostra grátis
    def amostra(self, marca: str, conversa: int, c: dict) -> None:
        if c["amostra"]:
            return
        if marca == "foto":
            refs = self.fotos(marca, conversa)
            if not refs:
                self.enviar(conversa, "Me manda uma selfie de frente, com boa luz, que eu faço a sua amostra grátis 📸", None)
                return
            self.db.exec("UPDATE vendas_clientes SET amostra=? WHERE marca=? AND telefone=?", (agora(), marca, c["telefone"]))
            self._fundo(self._amostra_foto, conversa, refs, c["telefone"])
        elif marca == "astral":
            nasc = data_nascimento(c["nascimento"])
            if not (c["nome"] and nasc):
                self.enviar(conversa, "Pra calcular preciso do seu nome completo de nascimento e da data (dia/mês/ano) ✨", None)
                return
            n = numerologia(c["nome"], nasc)
            self.db.exec("UPDATE vendas_clientes SET amostra=?, dados=? WHERE marca=? AND telefone=?",
                         (agora(), json.dumps({**c["dados"], "numeros": n}), marca, c["telefone"]))
            leitura = self.llm([{"role": "system", "content": PRODUTOS["astral"]["regras"]},
                                {"role": "user", "content": f"Números calculados de {c['nome']}: {json.dumps(n)}. Escreva a leitura GRÁTIS só do Número do Destino "
                                                            f"({n['destino']}): 3 parágrafos curtos de WhatsApp, termine dizendo que o mapa completo revela "
                                                            "Expressão, Alma, Personalidade e o Ano Pessoal 2027, sem citar preço."}])
            self.enviar(conversa, leitura.strip()[:2500], None)
            self.enviar(conversa, "Quer o mapa completo? 🔮\n" + self.lista_itens("astral"), None)

    def _amostra_foto(self, conversa: int, refs: list[Path], tel: str) -> None:
        try:
            img = self.gerar_imagem(self.prompt_foto(ESTILOS_FOTO[0]), [self._uri(p) for p in refs])
            self.enviar(conversa, "", [self._anexo(marca_dagua(img), "amostra.jpg")])
            self.enviar(conversa, "Essa é a sua amostra 😍 No pacote vem sem marca d'água, em vários estilos:\n" + self.lista_itens("foto"), None)
        except Exception as e:  # noqa: BLE001
            log.warning("amostra de foto falhou na conversa %s: %s", conversa, e)
            self.enviar(conversa, "Tive um probleminha pra gerar agora. Me manda outra selfie que eu tento de novo?", None)
            self.db.exec("UPDATE vendas_clientes SET amostra=0 WHERE marca='foto' AND telefone=?", (tel,))

    @staticmethod
    def prompt_foto(estilo: str) -> str:
        return (f"Fotografia profissional realista da MESMA pessoa das fotos de referência: {estilo}. Mantenha fielmente rosto, traços, tom de pele, "
                "cabelo, idade e gênero; não embeleze a ponto de mudar a pessoa. Enquadramento do peito para cima, olhar para a câmera, "
                "nitidez de câmera full-frame 85 mm. Sem texto, sem marca d'água.")

    def lista_itens(self, marca: str) -> str:
        return "\n".join(f"• {v['nome']}: R$ {v['preco']:.2f}".replace(".", ",") for v in PRODUTOS[marca]["itens"].values())

    # -------------------------------------------- cobrança (Pix na conversa)
    def cobrar(self, marca: str, conversa: int, c: dict, item: str, texto_ia: str) -> None:
        it = PRODUTOS[marca]["itens"].get(item)
        if not it:
            self.enviar(conversa, "Qual opção você quer?\n" + self.lista_itens(marca), None)
            return
        falta = [n for n, ok in (("nome completo", len(c["nome"].split()) >= 2), ("CPF", bool(c["cpf"])), ("e-mail", bool(c["email"]))) if not ok]
        if falta:
            self.enviar(conversa, f"Perfeito! Pra gerar o seu Pix de R$ {it['preco']:.2f} eu preciso do seu ".replace(".", ",") + ", ".join(falta)
                        + " (vai no recibo da compra) 🙂", None)
            c["dados"]["quer_item"] = item
            self.db.exec("UPDATE vendas_clientes SET dados=? WHERE marca=? AND telefone=?", (json.dumps(c["dados"]), marca, c["telefone"]))
            return
        oferta = self.ofertas.get(f"{marca}:{item}")
        if not (oferta and self.cakto.ligado):
            log.error("sem oferta Cakto para %s:%s", marca, item)
            self.enviar(conversa, "O pagamento está em manutenção agora. Me chama daqui a pouquinho que eu gero o seu Pix 🙏", None)
            return
        try:
            p = self.cakto.pix(oferta, c, "55" + _so_digitos(c["telefone"])[-11:])
        except Exception as e:  # noqa: BLE001
            log.warning("pix falhou (%s:%s): %s", marca, item, e)
            self.enviar(conversa, "Não consegui gerar o Pix agora. Confere se o CPF e o e-mail estão certos e me manda de novo?", None)
            return
        self.db.exec("INSERT INTO vendas_pagamentos(id,marca,telefone,conversa,item,valor,status,copia_e_cola,criado) VALUES(?,?,?,?,?,?,?,?,?)",
                     (p["id"], marca, c["telefone"], conversa, item, it["preco"], p["status"] or "waiting_payment", p["copia_e_cola"], agora()))
        anexos = None
        try:
            import segno
            buf = io.BytesIO()
            segno.make(p["copia_e_cola"], error="m").save(buf, kind="png", scale=8, border=2)
            anexos = [self._anexo(buf.getvalue(), "pix.png", "image/png")]
        except Exception:  # noqa: BLE001
            pass
        self.enviar(conversa, f"Pronto! Pix de R$ {it['preco']:.2f} para *{it['nome']}*.".replace(".", ",", 1) + " Copie o código abaixo no app do banco"
                    " (Pix copia e cola) ou leia o QR. Assim que cair eu já te mando 💚", anexos)
        self.enviar(conversa, p["copia_e_cola"], None)

    def verificar_pagamentos(self) -> int:
        """Confere na Cakto os Pix pendentes (até 2 h) e entrega o que foi pago. Devolve quantos entregou."""
        n = 0
        for p in self.db.todos("SELECT * FROM vendas_pagamentos WHERE pago_em=0 AND status NOT IN ('expirado') AND criado>?", (agora() - 2 * 3600,)):
            try:
                st = self.cakto.status(p["id"])
            except Exception as e:  # noqa: BLE001
                log.warning("status Cakto %s: %s", p["id"], e)
                continue
            if st in PAGO:
                self.db.exec("UPDATE vendas_pagamentos SET status=?, pago_em=? WHERE id=? AND pago_em=0", (st, agora(), p["id"]))
                self.entregar(p)
                n += 1
            elif st and st != p["status"]:
                self.db.exec("UPDATE vendas_pagamentos SET status=? WHERE id=?", (st, p["id"]))
        self.db.exec("UPDATE vendas_pagamentos SET status='expirado' WHERE pago_em=0 AND criado<=?", (agora() - 2 * 3600,))
        return n

    # -------------------------------------------- entrega
    def entregar(self, p: dict) -> None:
        marca, conv = p["marca"], p["conversa"]
        it = PRODUTOS[marca]["itens"][p["item"]]
        c = self.cliente(marca, p["telefone"])
        self.enviar(conv, f"Pagamento confirmado! ✅ Obrigado, {c['nome'].split()[0] if c['nome'] else ''}. Já estou preparando: {it['nome']}.", None)
        if marca == "video":
            self.db.exec("UPDATE vendas_clientes SET creditos=creditos+? WHERE marca=? AND telefone=?", (it["creditos"], marca, p["telefone"]))
            self.db.exec("UPDATE vendas_pagamentos SET entregue=? WHERE id=?", (agora(), p["id"]))
            saldo = self.cliente(marca, p["telefone"])["creditos"]
            self.enviar(conv, f"Seu saldo agora é de {saldo} créditos. Me diz o vídeo que você quer 🎬", None)
            return
        self._fundo(self._entregar_fundo, p, c)

    def _entregar_fundo(self, p: dict, c: dict) -> None:
        marca, conv = p["marca"], p["conversa"]
        it = PRODUTOS[marca]["itens"][p["item"]]
        try:
            if marca == "foto":
                refs = [self._uri(x) for x in self.fotos(marca, conv)]
                if not refs:
                    self.enviar(conv, "Me manda 1 a 3 selfies que eu começo as suas fotos agora 📸", None)
                    c["dados"]["entrega_pendente"] = p["id"]
                    self.db.exec("UPDATE vendas_clientes SET dados=? WHERE marca=? AND telefone=?", (json.dumps(c["dados"]), marca, c["telefone"]))
                    return
                estilos = ESTILOS_FOTO[:it["estilos"]]
                por = math.ceil(it["fotos"] / len(estilos))
                feitas = 0
                for est in estilos:
                    for _ in range(por):
                        if feitas >= it["fotos"]:
                            break
                        try:
                            self.enviar(conv, "", [self._anexo(self.gerar_imagem(self.prompt_foto(est), refs), f"foto-{feitas + 1}.jpg")])
                            feitas += 1
                        except Exception as e:  # noqa: BLE001
                            log.warning("foto %s da conversa %s falhou: %s", feitas + 1, conv, e)
                self.enviar(conv, f"Prontinho: {feitas} fotos entregues 🎉 Gostou? Se alguma não ficou com a sua cara, me fala qual que eu refaço.", None)
            elif marca == "astral":
                n = numerologia(c["nome"], data_nascimento(c["nascimento"]))
                pedidos = {"mapa": "o MAPA NUMEROLÓGICO COMPLETO (Destino, Expressão, Alma, Personalidade, desafios e talentos)",
                           "ano2027": "a PREVISÃO 2027 pelo Ano Pessoal, mês a mês (12 meses), com amor, trabalho e dinheiro",
                           "combo": "o MAPA COMPLETO, a PREVISÃO 2027 mês a mês e um guia de compatibilidade amorosa (com quais números combina)"}
                txt = self.llm([{"role": "system", "content": PRODUTOS["astral"]["regras"]},
                                {"role": "user", "content": f"Escreva {pedidos[p['item']]} de {c['nome']}, nascida(o) em {c['nascimento']}. Números do sistema: "
                                                            f"{json.dumps(n)}. Use títulos com emoji, parágrafos curtos, tom acolhedor. Separe as seções com uma linha '---'."}])
                for parte in [x.strip() for x in txt.split("---") if x.strip()][:16]:
                    self.enviar(conv, parte[:3500], None)
                    time.sleep(1.2 if self.em_fundo else 0)
                self.enviar(conv, "Esse é o seu mapa ✨ Guarde esta conversa. Se quiser, me pergunte qualquer coisa sobre ele.", None)
            self.db.exec("UPDATE vendas_pagamentos SET entregue=? WHERE id=?", (agora(), p["id"]))
        except Exception as e:  # noqa: BLE001
            log.exception("entrega falhou %s", p["id"])
            self.enviar(conv, "Tive um problema na entrega e já avisei a equipe. Você não perde nada: te mando assim que resolver 🙏", None)

    # -------------------------------------------- vídeo por crédito (preço = custo real x 3)
    def orcar_video(self, conversa: int, c: dict, pedido: str) -> None:
        if not self.estudio:
            self.enviar(conversa, "A geração de vídeo está em manutenção agora. Me chama daqui a pouco 🙏", None)
            return
        o = self.estudio("POST", "/estudio/orcar", {"efeito": "video-google", "qualidade": "720p-audio", "segundos": 8})
        creditos = max(MIN_CREDITOS_VIDEO, math.ceil(float(o["custo_usd"]) * COTACAO_USD * MARGEM_VIDEO / CREDITO_BRL))
        c["dados"]["orcamento"] = {"pedido": pedido[:1500], "creditos": creditos, "custo_usd": o["custo_usd"], "quando": agora()}
        self.db.exec("UPDATE vendas_clientes SET dados=? WHERE marca='video' AND telefone=?", (json.dumps(c["dados"]), c["telefone"]))
        saldo = c["creditos"]
        msg = f"Esse vídeo (8 s, vertical, com som) custa *{creditos} créditos*. Você tem {saldo}."
        msg += " Posso gerar? Responde *sim* 🎬" if saldo >= creditos else "\nPra gerar, escolha um pacote:\n" + self.lista_itens("video")
        self.enviar(conversa, msg, None)

    def gerar_video(self, conversa: int, c: dict) -> None:
        o = c["dados"].get("orcamento")
        if not o or agora() - o["quando"] > 3600:
            self.enviar(conversa, "Me conta de novo como você quer o vídeo que eu faço o orçamento 🙂", None)
            return
        if c["creditos"] < o["creditos"]:
            self.enviar(conversa, f"Faltam {o['creditos'] - c['creditos']} créditos. Pacotes:\n" + self.lista_itens("video"), None)
            return
        cur = self.db.exec("UPDATE vendas_clientes SET creditos=creditos-? WHERE marca='video' AND telefone=? AND creditos>=?",
                           (o["creditos"], c["telefone"], o["creditos"]))
        if not getattr(cur, "rowcount", 1):
            return
        vid = self.db.exec("INSERT INTO vendas_videos(marca,telefone,conversa,pedido,creditos,custo_usd,status,criado) VALUES(?,?,?,?,?,?,?,?)",
                           ("video", c["telefone"], conversa, o["pedido"], o["creditos"], o["custo_usd"], "gerando", agora())).lastrowid
        c["dados"].pop("orcamento", None)
        self.db.exec("UPDATE vendas_clientes SET dados=? WHERE marca='video' AND telefone=?", (json.dumps(c["dados"]), c["telefone"]))
        self.enviar(conversa, "Gerando! Leva uns 2 a 3 minutos ⏳", None)
        self._fundo(self._video_fundo, vid, conversa, c["telefone"], o)

    def _video_fundo(self, vid: int, conversa: int, tel: str, o: dict) -> None:
        try:
            corpo = {"efeito": "video-google", "qualidade": "720p-audio", "segundos": 8, "prompt": o["pedido"], "largura": 720, "altura": 1280}
            ref = self.fotos("video", conversa)
            if ref:
                corpo["inputs"] = {"frameImages": [{"inputImage": self._uri(ref[-1]), "frame": "first"}]}
            job = self.estudio("POST", "/estudio/gerar", corpo)
            jid = job.get("id") or job.get("job_id")
            self.db.exec("UPDATE vendas_videos SET job=? WHERE id=?", (str(jid), vid))
            fim = time.time() + 900
            while not job.get("url") and job.get("status") not in ("error", "failed") and time.time() < fim:
                time.sleep(8 if self.em_fundo else 0)
                job = self.estudio("GET", f"/estudio/jobs/{jid}", {})
            if not job.get("url"):
                raise RuntimeError(f"vídeo sem url: {job.get('status')} {job.get('erro')}")
            dados = httpx.get(job["url"], timeout=120).content
            self.enviar(conversa, "", [self._anexo(dados, "video.mp4", "video/mp4", "video")])
            self.db.exec("UPDATE vendas_videos SET status='pronto' WHERE id=?", (vid,))
            self.enviar(conversa, "Seu vídeo está pronto 🎉 Quer outro? É só me contar a ideia.", None)
        except Exception as e:  # noqa: BLE001
            log.warning("vídeo %s falhou: %s", vid, e)
            self.db.exec("UPDATE vendas_clientes SET creditos=creditos+? WHERE marca='video' AND telefone=?", (o["creditos"], tel))
            self.db.exec("UPDATE vendas_videos SET status='erro' WHERE id=?", (vid,))
            self.enviar(conversa, "Esse vídeo não saiu e eu devolvi os seus créditos. Quer tentar com outra descrição?", None)

    # -------------------------------------------- utilidades
    def _fundo(self, fn, *args) -> None:
        if self.em_fundo:
            threading.Thread(target=fn, args=args, daemon=True).start()
        else:
            fn(*args)

    @staticmethod
    def _uri(p: Path) -> str:
        import base64
        return "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()

    @staticmethod
    def _anexo(dados: bytes, nome: str, mime: str = "image/jpeg", tipo: str = "image") -> dict:
        import base64
        if tipo == "image" and dados[:4] == b"\x89PNG":
            mime = "image/png"
        return {"kind": tipo, "mime": mime, "name": nome, "url": f"data:{mime};base64," + base64.b64encode(dados).decode()}
