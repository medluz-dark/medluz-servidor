#!/usr/bin/env python3
"""Servidor MedLuz — recebe solicitações de troca de lâmpada (iluminação urbana).

Sem dependências: só Python 3. Banco SQLite local (medluz.db).
Uso:  python3 servidor.py [porta]        (padrão 8765)
Variáveis de ambiente:
  MEDLUZ_MASTER_TOKEN  se definida, o APK master precisa enviar o cabeçalho
                       X-Master-Token com esse valor para listar/alterar.
"""
import copy, json, os, re, sqlite3, sys, threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "medluz.db")
TOKEN = os.environ.get("MEDLUZ_MASTER_TOKEN", "")
LOCK = threading.Lock()
STATUS_VALIDOS = ("recebida", "em_atendimento", "concluida")
TIPOS_VALIDOS = ("apagada", "piscando", "quebrada", "outro")

CONFIG_PADRAO = {
    "titulo": "MedLuz",
    "boas_vindas": "Lâmpada apagada na sua rua? Peça a troca em menos de um minuto.",
    "cor_primaria": "#0b2a4a",
    "cor_destaque": "#ffc400",
    "aviso_ativo": False,
    "aviso_texto": "",
    "contato_telefone": "",
    "texto_ajuda": "",
    "tipos_problema": [
        {"valor": "apagada", "rotulo": "Apagada", "icone": "🌑"},
        {"valor": "piscando", "rotulo": "Piscando", "icone": "✨"},
        {"valor": "quebrada", "rotulo": "Quebrada", "icone": "💥"},
    ],
    "atualizacao": {
        "versao_nome": "1.3",
        "versao_codigo": 4,
        "link_download": "",
        "novidades": "",
        "obrigatoria": False,
    },
}

_RE_COR = re.compile(r"^#[0-9a-fA-F]{6}$")
_RE_SLUG = re.compile(r"^[a-z0-9_-]{1,30}$")

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS solicitacoes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            protocolo TEXT UNIQUE NOT NULL,
            rua TEXT NOT NULL, numero TEXT, bairro TEXT NOT NULL,
            referencia TEXT, tipo TEXT NOT NULL,
            nome TEXT NOT NULL, telefone TEXT NOT NULL,
            latitude REAL, longitude REAL, foto TEXT,
            status TEXT NOT NULL DEFAULT 'recebida',
            criado_em TEXT NOT NULL, atualizado_em TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS config(
            chave TEXT PRIMARY KEY, valor TEXT NOT NULL)""")

def carregar_config():
    """Config atual mesclada sobre o padrão (garante todos os campos)."""
    cfg = copy.deepcopy(CONFIG_PADRAO)
    try:
        with db() as c:
            r = c.execute("SELECT valor FROM config WHERE chave='config'").fetchone()
    except sqlite3.Error:
        return cfg
    if not r:
        return cfg
    try:
        salvo = json.loads(r["valor"])
    except Exception:
        return cfg
    if not isinstance(salvo, dict):
        return cfg
    for chave in cfg:
        if chave in salvo and chave != "atualizacao":
            cfg[chave] = salvo[chave]
    if isinstance(salvo.get("atualizacao"), dict):
        for chave in cfg["atualizacao"]:
            if chave in salvo["atualizacao"]:
                cfg["atualizacao"][chave] = salvo["atualizacao"][chave]
    return cfg

def salvar_config(cfg):
    with db() as c:
        c.execute(
            "INSERT INTO config(chave, valor) VALUES('config', ?) "
            "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
            (json.dumps(cfg, ensure_ascii=False),))

def _texto(valor, campo, maximo, minimo=0):
    if not isinstance(valor, str) or not (minimo <= len(valor) <= maximo) \
            or (minimo and not valor.strip()):
        raise ValueError(f"campo inválido: {campo}")
    return valor

def mesclar_config(atual, payload):
    """Valida o payload (parcial ou completo) e devolve a config resultante.

    Chaves desconhecidas são ignoradas. Levanta ValueError se algo for inválido,
    sem alterar a config atual.
    """
    if not isinstance(payload, dict):
        raise ValueError("config deve ser um objeto JSON")
    cfg = copy.deepcopy(atual)
    textos = {"titulo": (1, 60), "boas_vindas": (0, 300), "aviso_texto": (0, 300),
              "contato_telefone": (0, 30), "texto_ajuda": (0, 1000)}
    for campo, (minimo, maximo) in textos.items():
        if campo in payload:
            cfg[campo] = _texto(payload[campo], campo, maximo, minimo)
    for campo in ("cor_primaria", "cor_destaque"):
        if campo in payload:
            valor = payload[campo]
            if not isinstance(valor, str) or not _RE_COR.match(valor):
                raise ValueError(f"campo inválido: {campo} (use #rrggbb)")
            cfg[campo] = valor.lower()
    if "aviso_ativo" in payload:
        if not isinstance(payload["aviso_ativo"], bool):
            raise ValueError("campo inválido: aviso_ativo")
        cfg["aviso_ativo"] = payload["aviso_ativo"]
    if "tipos_problema" in payload:
        cfg["tipos_problema"] = _validar_tipos(payload["tipos_problema"])
    if "atualizacao" in payload:
        cfg["atualizacao"] = _validar_atualizacao(cfg["atualizacao"],
                                                 payload["atualizacao"])
    return cfg

def _validar_tipos(valor):
    if not isinstance(valor, list) or not (1 <= len(valor) <= 8):
        raise ValueError("tipos_problema deve ser uma lista de 1 a 8 itens")
    tipos, vistos = [], set()
    for item in valor:
        if not isinstance(item, dict):
            raise ValueError("cada tipo_problema deve ser um objeto")
        slug = item.get("valor")
        if not isinstance(slug, str) or not _RE_SLUG.match(slug):
            raise ValueError("valor de tipo_problema inválido")
        if slug in vistos:
            raise ValueError(f"tipo_problema duplicado: {slug}")
        vistos.add(slug)
        rotulo = _texto(item.get("rotulo"), "rotulo", 40, 1)
        icone = _texto(item.get("icone", ""), "icone", 8)
        tipos.append({"valor": slug, "rotulo": rotulo, "icone": icone})
    return tipos

def _validar_atualizacao(atual, valor):
    if not isinstance(valor, dict):
        raise ValueError("atualizacao deve ser um objeto")
    atu = copy.deepcopy(atual)
    if "versao_nome" in valor:
        atu["versao_nome"] = _texto(valor["versao_nome"], "versao_nome", 20)
    if "versao_codigo" in valor:
        codigo = valor["versao_codigo"]
        if isinstance(codigo, bool) or not isinstance(codigo, int) \
                or not (0 <= codigo <= 100000):
            raise ValueError("campo inválido: versao_codigo")
        atu["versao_codigo"] = codigo
    if "link_download" in valor:
        link = _texto(valor["link_download"], "link_download", 500)
        if link and (not link.startswith(("http://", "https://"))
                     or any(ch.isspace() for ch in link)):
            raise ValueError("campo inválido: link_download")
        atu["link_download"] = link
    if "novidades" in valor:
        atu["novidades"] = _texto(valor["novidades"], "novidades", 1000)
    if "obrigatoria" in valor:
        if not isinstance(valor["obrigatoria"], bool):
            raise ValueError("campo inválido: obrigatoria")
        atu["obrigatoria"] = valor["obrigatoria"]
    return atu

def row_dict(r, com_foto=False):
    d = dict(r)
    d["tem_foto"] = bool(d.get("foto"))
    if not com_foto:
        d.pop("foto", None)
    return d

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Master-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4_000_000:
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return None

    def _master_ok(self):
        return not TOKEN or self.headers.get("X-Master-Token") == TOKEN

    def do_OPTIONS(self):
        self._send(204, {})

    def do_GET(self):
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if u.path == "/api/health":
            return self._send(200, {"ok": True, "servico": "MedLuz"})
        if u.path == "/api/config":
            return self._send(200, carregar_config())
        if parts[:2] == ["api", "solicitacoes"] and len(parts) == 2:
            if not self._master_ok():
                return self._send(401, {"erro": "token do master inválido"})
            q = parse_qs(u.query)
            sql = "SELECT * FROM solicitacoes WHERE 1=1"
            args = []
            if q.get("status"):
                sql += " AND status=?"; args.append(q["status"][0])
            if q.get("bairro"):
                sql += " AND bairro LIKE ?"; args.append("%" + q["bairro"][0] + "%")
            if q.get("q"):
                sql += " AND (rua LIKE ? OR nome LIKE ? OR protocolo LIKE ? OR telefone LIKE ?)"
                args += ["%" + q["q"][0] + "%"] * 4
            sql += " ORDER BY id DESC LIMIT 500"
            with db() as c:
                rows = c.execute(sql, args).fetchall()
            return self._send(200, {"solicitacoes": [row_dict(r) for r in rows]})
        if parts[:2] == ["api", "solicitacoes"] and len(parts) == 3:
            with db() as c:
                r = c.execute("SELECT * FROM solicitacoes WHERE protocolo=?",
                              (parts[2],)).fetchone()
            if not r:
                return self._send(404, {"erro": "protocolo não encontrado"})
            return self._send(200, row_dict(r, com_foto=True))
        return self._send(404, {"erro": "rota não encontrada"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/api/solicitacoes":
            return self._send(404, {"erro": "rota não encontrada"})
        data = self._body()
        if not isinstance(data, dict):
            return self._send(400, {"erro": "JSON inválido ou foto muito grande (máx. ~3 MB)"})
        for campo in ("rua", "bairro", "tipo", "nome", "telefone"):
            if not str(data.get(campo) or "").strip():
                return self._send(400, {"erro": f"campo obrigatório: {campo}"})
        tipos_aceitos = set(TIPOS_VALIDOS) | {
            t.get("valor") for t in carregar_config().get("tipos_problema") or []
            if isinstance(t, dict)}
        if data["tipo"] not in tipos_aceitos:
            return self._send(400, {"erro": "tipo inválido"})
        foto = data.get("foto") or None
        if foto and (not str(foto).startswith("data:image/") or len(foto) > 3_000_000):
            return self._send(400, {"erro": "foto inválida ou muito grande"})
        agora = datetime.now().isoformat(timespec="seconds")
        with LOCK, db() as c:
            cur = c.execute(
                """INSERT INTO solicitacoes(protocolo,rua,numero,bairro,referencia,tipo,
                   nome,telefone,latitude,longitude,foto,status,criado_em,atualizado_em)
                   VALUES('',?,?,?,?,?,?,?,?,?,?,'recebida',?,?)""",
                (str(data["rua"]).strip(), str(data.get("numero") or "").strip(),
                 str(data["bairro"]).strip(), str(data.get("referencia") or "").strip(),
                 data["tipo"], str(data["nome"]).strip(), str(data["telefone"]).strip(),
                 data.get("latitude"), data.get("longitude"), foto, agora, agora))
            protocolo = "ML-%s-%04d" % (datetime.now().strftime("%Y%m%d"), cur.lastrowid)
            c.execute("UPDATE solicitacoes SET protocolo=? WHERE id=?",
                      (protocolo, cur.lastrowid))
        return self._send(201, {"protocolo": protocolo, "status": "recebida"})

    def do_PUT(self):
        u = urlparse(self.path)
        if u.path != "/api/config":
            return self._send(404, {"erro": "rota não encontrada"})
        if not self._master_ok():
            return self._send(401, {"erro": "token do master inválido"})
        data = self._body()
        if data is None:
            return self._send(400, {"erro": "JSON inválido"})
        with LOCK:
            try:
                cfg = mesclar_config(carregar_config(), data)
            except ValueError as e:
                return self._send(400, {"erro": str(e)})
            salvar_config(cfg)
        return self._send(200, cfg)

    def do_PATCH(self):
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if parts[:2] != ["api", "solicitacoes"] or len(parts) != 3:
            return self._send(404, {"erro": "rota não encontrada"})
        if not self._master_ok():
            return self._send(401, {"erro": "token do master inválido"})
        data = self._body() or {}
        if data.get("status") not in STATUS_VALIDOS:
            return self._send(400, {"erro": "status inválido"})
        agora = datetime.now().isoformat(timespec="seconds")
        with db() as c:
            cur = c.execute("UPDATE solicitacoes SET status=?, atualizado_em=? WHERE protocolo=?",
                            (data["status"], agora, parts[2]))
            if cur.rowcount == 0:
                return self._send(404, {"erro": "protocolo não encontrado"})
            r = c.execute("SELECT * FROM solicitacoes WHERE protocolo=?",
                          (parts[2],)).fetchone()
        return self._send(200, row_dict(r))

if __name__ == "__main__":
    init_db()
    porta = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8765"))
    print(f"MedLuz servidor em http://0.0.0.0:{porta}  (banco: {DB})")
    ThreadingHTTPServer(("0.0.0.0", porta), Handler).serve_forever()
