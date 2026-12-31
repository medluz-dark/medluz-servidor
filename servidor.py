#!/usr/bin/env python3
"""Servidor MedLuz — solicitações de troca de lâmpada + licenças/admin.

Sem dependências: só Python 3. Banco SQLite local (medluz.db).
Uso:  python3 servidor.py [porta]        (padrão 8765)
Variáveis de ambiente:
  MEDLUZ_MASTER_TOKEN   se definida, o APK master precisa enviar o cabeçalho
                        X-Master-Token com esse valor para listar/alterar.
  MEDLUZ_ADMIN_TOKEN    token do painel admin (cabeçalho X-Admin-Token).
                        Se vazia/ausente, /api/admin/* responde 503.
  MEDLUZ_LICENSE_SECRET segredo HMAC que assina as chaves de licença.
                        Se ausente, usa MEDLUZ_ADMIN_TOKEN como fallback.
  MEDLUZ_DB_PATH        caminho alternativo do SQLite (testes); padrão
                        medluz.db ao lado deste arquivo.

Persistência das licenças (Render Free apaga o SQLite ao reiniciar):
  Cada chave é ASSINADA com HMAC e carrega embutidos, no próprio payload,
  o código do cliente, a validade e o limite de aparelhos. Se o banco for
  apagado, validar uma chave legítima (assinatura confere) recria o
  registro da licença — e um cliente placeholder com o código embutido,
  se necessário — e a chave continua funcionando até a validade embutida.
  O que NÃO sobrevive à perda do banco (vive só no DB): renovações feitas
  depois da emissão (a validade volta à embutida na chave), suspensão,
  revogação, aparelhos já registrados (o limite recomeça do zero) e os
  dados cadastrais do cliente (nome/cidade viram placeholder). Mitigação:
  exportar o backup (GET /api/admin/backup) com regularidade e importá-lo
  (POST /api/admin/backup/importar) logo após uma perda do banco, ANTES de
  cadastrar novos clientes (para não reutilizar códigos de clientes
  antigos). Risco residual honesto: sem backup importado, uma licença
  suspensa/revogada/renovada volta ao estado embutido na chave após a
  perda do DB; e trocar MEDLUZ_LICENSE_SECRET/MEDLUZ_ADMIN_TOKEN invalida
  a assinatura das chaves já emitidas para fins de recuperação (chaves já
  presentes no DB continuam validando pela consulta ao banco). Mantenha o
  segredo estável e guardado fora do servidor.
"""
import copy, hashlib, hmac, json, os, re, secrets, sqlite3, sys, threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("MEDLUZ_DB_PATH") or os.path.join(BASE, "medluz.db")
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
_RE_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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
        c.execute("""CREATE TABLE IF NOT EXISTS clientes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL, cidade TEXT NOT NULL DEFAULT '',
            uf TEXT NOT NULL DEFAULT '', contato TEXT NOT NULL DEFAULT '',
            observacoes TEXT NOT NULL DEFAULT '',
            criado_em TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS licencas(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chave TEXT NOT NULL, chave_norm TEXT UNIQUE NOT NULL,
            cliente_id INTEGER NOT NULL REFERENCES clientes(id),
            validade TEXT NOT NULL,
            limite_aparelhos INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'ativa',
            criado_em TEXT NOT NULL, atualizado_em TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS aparelhos(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            licenca_id INTEGER NOT NULL REFERENCES licencas(id),
            aparelho_id TEXT NOT NULL, aparelho_nome TEXT NOT NULL DEFAULT '',
            ativado_em TEXT NOT NULL, ultimo_acesso TEXT NOT NULL,
            UNIQUE(licenca_id, aparelho_id))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_licencas_cliente "
                  "ON licencas(cliente_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_aparelhos_licenca "
                  "ON aparelhos(licenca_id)")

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

# ---------------------------------------------------------------------------
# Licenças: chave assinada (HMAC) com payload embutido
# ---------------------------------------------------------------------------
# Formato legível: 5 grupos de 4 caracteres (XXXX-XXXX-XXXX-XXXX-XXXX),
# alfabeto base32 sem caracteres ambíguos (sem I, L, O, U). São 100 bits:
#   payload (60 bits): versão 3 | cliente_id 20 | validade 16 (dias desde
#                      2020-01-01) | limite_aparelhos 7 | nonce 14
#   assinatura (40 bits): HMAC-SHA256 truncado do payload.
# Limites decorrentes: cliente_id até 1.048.575, validade até ~2199,
# limite_aparelhos até 127.

_ALFABETO = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_EPOCA = date(2020, 1, 1)
_MAX_CLIENTE_ID = (1 << 20) - 1
_MAX_LIMITE = (1 << 7) - 1

def _admin_token():
    return os.environ.get("MEDLUZ_ADMIN_TOKEN", "") or ""

def _segredo_licenca():
    return os.environ.get("MEDLUZ_LICENSE_SECRET", "") or _admin_token()

def _agora():
    return datetime.now().isoformat(timespec="seconds")

def _hoje():
    return date.today()

def _parse_data(valor):
    """'YYYY-MM-DD' -> date, ou None se inválida."""
    if not isinstance(valor, str) or not _RE_DATA.match(valor):
        return None
    try:
        return date.fromisoformat(valor)
    except ValueError:
        return None

def _data_br(valor_iso):
    d = _parse_data(valor_iso)
    return d.strftime("%d/%m/%Y") if d else str(valor_iso)

def normalizar_chave(chave):
    """Maiúsculas, sem espaços/hífens; O->0 e I/L->1 (não ocorrem nas chaves
    geradas, então a troca só corrige erro de digitação)."""
    if not isinstance(chave, str):
        return ""
    s = re.sub(r"[\s\-]+", "", chave.strip().upper())
    return s.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))

def formatar_chave(chave_norm):
    return "-".join(chave_norm[i:i + 4] for i in range(0, len(chave_norm), 4))

def _assinatura(payload):
    segredo = _segredo_licenca()
    if not segredo:
        return None
    msg = b"medluz-licenca-v1:" + payload.to_bytes(8, "big")
    return hmac.new(segredo.encode("utf-8"), msg, hashlib.sha256).digest()[:5]

def gerar_chave(cliente_id, validade, limite_aparelhos):
    """Gera chave assinada. Levanta ValueError fora dos limites do formato."""
    dias = (validade - _EPOCA).days
    if not (1 <= cliente_id <= _MAX_CLIENTE_ID):
        raise ValueError("cliente_id fora do limite suportado pela chave")
    if not (0 <= dias <= 0xFFFF):
        raise ValueError("validade fora do intervalo suportado (2020 a 2199)")
    if not (1 <= limite_aparelhos <= _MAX_LIMITE):
        raise ValueError(f"limite_aparelhos deve ser de 1 a {_MAX_LIMITE}")
    if not _segredo_licenca():
        raise ValueError("segredo de assinatura não configurado no servidor")
    payload = ((1 << 57) | (cliente_id << 37) | (dias << 21)
               | (limite_aparelhos << 14) | secrets.randbits(14))
    assinatura = int.from_bytes(_assinatura(payload), "big")
    total = (payload << 40) | assinatura
    norm = "".join(_ALFABETO[(total >> (5 * i)) & 31] for i in range(19, -1, -1))
    return formatar_chave(norm)

def decodificar_chave(chave_norm):
    """Verifica a assinatura e devolve o payload embutido, ou None."""
    if len(chave_norm) != 20 or any(ch not in _ALFABETO for ch in chave_norm):
        return None
    total = 0
    for ch in chave_norm:
        total = (total << 5) | _ALFABETO.index(ch)
    payload, assinatura = total >> 40, total & ((1 << 40) - 1)
    if payload >> 57 != 1:
        return None
    cliente_id = (payload >> 37) & _MAX_CLIENTE_ID
    dias = (payload >> 21) & 0xFFFF
    limite = (payload >> 14) & _MAX_LIMITE
    if cliente_id == 0 or limite == 0:
        return None
    esperada = _assinatura(payload)
    if esperada is None or not hmac.compare_digest(
            assinatura.to_bytes(5, "big"), esperada):
        return None
    return {"cliente_id": cliente_id,
            "validade": _EPOCA + timedelta(days=dias),
            "limite_aparelhos": limite}

def _status_derivado(status_gravado, validade_iso):
    """'vencida' é derivada da data; suspensa/revogada têm precedência."""
    if status_gravado in ("suspensa", "revogada"):
        return status_gravado
    return "vencida" if validade_iso < _hoje().isoformat() else "ativa"

def _dias_restantes(validade_iso):
    d = _parse_data(validade_iso)
    return (d - _hoje()).days if d else None

_SQL_LICENCA = """SELECT l.*, cl.nome AS cliente_nome, cl.cidade AS cidade,
    (SELECT COUNT(*) FROM aparelhos a WHERE a.licenca_id = l.id)
        AS aparelhos_usados
    FROM licencas l LEFT JOIN clientes cl ON cl.id = l.cliente_id"""

def _licenca_publica(row):
    return {
        "id": row["id"], "chave": row["chave"],
        "cliente_id": row["cliente_id"],
        "cliente_nome": row["cliente_nome"] or "",
        "cidade": row["cidade"] or "",
        "validade": row["validade"],
        "dias_restantes": _dias_restantes(row["validade"]),
        "limite_aparelhos": row["limite_aparelhos"],
        "aparelhos_usados": row["aparelhos_usados"],
        "status": _status_derivado(row["status"], row["validade"]),
        "criado_em": row["criado_em"], "atualizado_em": row["atualizado_em"],
    }

def _cliente_publico(c, row):
    hoje = _hoje().isoformat()
    total = c.execute("SELECT COUNT(*) n FROM licencas WHERE cliente_id=?",
                      (row["id"],)).fetchone()["n"]
    ativas = c.execute(
        "SELECT COUNT(*) n FROM licencas WHERE cliente_id=? "
        "AND status='ativa' AND validade>=?", (row["id"], hoje)).fetchone()["n"]
    return {"id": row["id"], "nome": row["nome"], "cidade": row["cidade"],
            "uf": row["uf"], "contato": row["contato"],
            "observacoes": row["observacoes"], "criado_em": row["criado_em"],
            "licencas_ativas": ativas, "licencas_total": total}

def _buscar_licenca(c, licenca_id):
    return c.execute(_SQL_LICENCA + " WHERE l.id=?", (licenca_id,)).fetchone()

def _garantir_cliente_placeholder(c, cliente_id):
    c.execute(
        "INSERT OR IGNORE INTO clientes(id,nome,cidade,uf,contato,observacoes,"
        "criado_em) VALUES(?,?, '', '', '', ?, ?)",
        (cliente_id, f"Cliente {cliente_id}",
         "Recuperado automaticamente de chave assinada após perda do banco; "
         "atualize o cadastro.", _agora()))

def validar_licenca(chave, aparelho_id, aparelho_nome=""):
    """Valida a chave e registra o aparelho quando permitido.

    Se a chave não estiver no banco mas a assinatura conferir, o registro é
    recriado a partir do payload embutido (recuperação pós-perda do DB).
    """
    chave_norm = normalizar_chave(chave)
    resultado = {"ok": False, "status": "invalida",
                 "mensagem": "Chave de licença inválida. Confira a chave e "
                             "tente novamente.",
                 "cliente": None, "validade": None, "dias_restantes": None,
                 "aparelhos_usados": 0, "limite_aparelhos": 0}
    if not chave_norm:
        return resultado
    aparelho_id = str(aparelho_id).strip()
    aparelho_nome = str(aparelho_nome or "").strip()[:120]
    with LOCK, db() as c:
        row = c.execute(_SQL_LICENCA + " WHERE l.chave_norm=?",
                        (chave_norm,)).fetchone()
        if row is None:
            payload = decodificar_chave(chave_norm)
            if payload is None:
                return resultado
            agora = _agora()
            _garantir_cliente_placeholder(c, payload["cliente_id"])
            cur = c.execute(
                "INSERT INTO licencas(chave,chave_norm,cliente_id,validade,"
                "limite_aparelhos,status,criado_em,atualizado_em) "
                "VALUES(?,?,?,?,?,'ativa',?,?)",
                (formatar_chave(chave_norm), chave_norm, payload["cliente_id"],
                 payload["validade"].isoformat(), payload["limite_aparelhos"],
                 agora, agora))
            row = _buscar_licenca(c, cur.lastrowid)

        status = _status_derivado(row["status"], row["validade"])
        dias = _dias_restantes(row["validade"])
        usados = row["aparelhos_usados"]
        limite = row["limite_aparelhos"]
        resultado.update({
            "status": status, "validade": row["validade"],
            "dias_restantes": dias, "aparelhos_usados": usados,
            "limite_aparelhos": limite,
            "cliente": {"id": row["cliente_id"],
                        "nome": row["cliente_nome"] or "",
                        "cidade": row["cidade"] or ""},
        })
        if status == "vencida":
            resultado["mensagem"] = (
                f"Licença vencida em {_data_br(row['validade'])}. "
                "Renove para continuar usando.")
            return resultado
        if status == "suspensa":
            resultado["mensagem"] = ("Licença suspensa. Entre em contato "
                                     "com o suporte.")
            return resultado
        if status == "revogada":
            resultado["mensagem"] = ("Licença revogada. Entre em contato "
                                     "com o suporte.")
            return resultado

        # Licença ativa: aparelho já registrado sempre entra; novo só se
        # houver vaga dentro do limite.
        aparelho = c.execute(
            "SELECT * FROM aparelhos WHERE licenca_id=? AND aparelho_id=?",
            (row["id"], aparelho_id)).fetchone()
        if aparelho is not None:
            c.execute(
                "UPDATE aparelhos SET ultimo_acesso=?, "
                "aparelho_nome=CASE WHEN ?<>'' THEN ? ELSE aparelho_nome END "
                "WHERE id=?",
                (_agora(), aparelho_nome, aparelho_nome, aparelho["id"]))
        elif usados < limite:
            agora = _agora()
            c.execute(
                "INSERT INTO aparelhos(licenca_id,aparelho_id,aparelho_nome,"
                "ativado_em,ultimo_acesso) VALUES(?,?,?,?,?)",
                (row["id"], aparelho_id, aparelho_nome, agora, agora))
            resultado["aparelhos_usados"] = usados + 1
        else:
            resultado["status"] = "limite"
            resultado["mensagem"] = (
                f"Limite de aparelhos atingido ({usados} de {limite}). "
                "Libere um aparelho ou amplie a licença.")
            return resultado

        resultado["ok"] = True
        if dias == 0:
            resultado["mensagem"] = (
                f"Licença ativa. Vence hoje, {_data_br(row['validade'])}.")
        elif dias == 1:
            resultado["mensagem"] = (
                f"Licença ativa até {_data_br(row['validade'])} "
                "(1 dia restante).")
        else:
            resultado["mensagem"] = (
                f"Licença ativa até {_data_br(row['validade'])} "
                f"({dias} dias restantes).")
        return resultado

def _validar_cliente_payload(data, parcial=False):
    """Valida campos de cliente; devolve dict só com os campos presentes
    (ou todos, com padrões, quando parcial=False)."""
    if not isinstance(data, dict):
        raise ValueError("cliente deve ser um objeto JSON")
    limites = {"nome": 120, "cidade": 80, "uf": 2, "contato": 120,
               "observacoes": 1000}
    campos = {}
    for campo, maximo in limites.items():
        if campo in data:
            valor = _texto(data[campo], campo, maximo,
                           1 if campo == "nome" else 0)
            campos[campo] = valor.strip() if campo != "observacoes" else valor
        elif not parcial:
            campos[campo] = ""
    if not parcial and not campos.get("nome"):
        raise ValueError("campo obrigatório: nome")
    if campos.get("uf"):
        campos["uf"] = campos["uf"].upper()
        if not re.match(r"^[A-Z]{2}$", campos["uf"]):
            raise ValueError("campo inválido: uf (use a sigla, ex.: MG)")
    return campos

def _inteiro(valor, campo):
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise ValueError(f"campo inválido: {campo}")
    return valor

def exportar_backup():
    with db() as c:
        clientes = [_cliente_publico(c, r) for r in
                    c.execute("SELECT * FROM clientes ORDER BY id")]
        licencas = [_licenca_publica(r) for r in
                    c.execute(_SQL_LICENCA + " ORDER BY l.id")]
        aparelhos = [dict(r) for r in
                     c.execute("SELECT id,licenca_id,aparelho_id,aparelho_nome,"
                               "ativado_em,ultimo_acesso FROM aparelhos "
                               "ORDER BY id")]
    return {"versao": 1, "exportado_em": _agora(), "clientes": clientes,
            "licencas": licencas, "aparelhos": aparelhos,
            "config": carregar_config()}

def _texto_backup(item, campo, maximo):
    valor = item.get(campo)
    return valor[:maximo] if isinstance(valor, str) else ""

def _id_backup(item):
    valor = item.get("id")
    return valor if isinstance(valor, int) and not isinstance(valor, bool) \
        and valor > 0 else None

def importar_backup(backup):
    """Restaura clientes/licenças/aparelhos/config com upsert por id/chave.
    Linhas inválidas são ignoradas; devolve a contagem do que entrou."""
    if not isinstance(backup, dict):
        raise ValueError("backup deve ser um objeto JSON")
    for campo in ("clientes", "licencas", "aparelhos"):
        if campo in backup and not isinstance(backup[campo], list):
            raise ValueError(f"campo inválido no backup: {campo}")
    importados = {"clientes": 0, "licencas": 0, "aparelhos": 0, "config": 0}
    agora = _agora()
    with LOCK:
        with db() as c:
            mapa_clientes = {}
            for item in backup.get("clientes") or []:
                if not isinstance(item, dict):
                    continue
                nome = _texto_backup(item, "nome", 120).strip()
                if not nome:
                    continue
                valores = (nome, _texto_backup(item, "cidade", 80),
                           _texto_backup(item, "uf", 2).upper(),
                           _texto_backup(item, "contato", 120),
                           _texto_backup(item, "observacoes", 1000))
                bid = _id_backup(item)
                criado = _texto_backup(item, "criado_em", 40) or agora
                if bid:
                    c.execute(
                        "INSERT INTO clientes(id,nome,cidade,uf,contato,"
                        "observacoes,criado_em) VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET nome=excluded.nome,"
                        "cidade=excluded.cidade,uf=excluded.uf,"
                        "contato=excluded.contato,"
                        "observacoes=excluded.observacoes",
                        (bid,) + valores + (criado,))
                    mapa_clientes[bid] = bid
                else:
                    cur = c.execute(
                        "INSERT INTO clientes(nome,cidade,uf,contato,"
                        "observacoes,criado_em) VALUES(?,?,?,?,?,?)",
                        valores + (criado,))
                    if item.get("id") is not None:
                        mapa_clientes[item["id"]] = cur.lastrowid
                importados["clientes"] += 1

            mapa_licencas = {}
            for item in backup.get("licencas") or []:
                if not isinstance(item, dict):
                    continue
                chave_norm = normalizar_chave(item.get("chave"))
                validade = _parse_data(item.get("validade"))
                limite = item.get("limite_aparelhos")
                cliente_ref = item.get("cliente_id")
                cliente_id = mapa_clientes.get(cliente_ref, cliente_ref)
                if not chave_norm or validade is None \
                        or isinstance(limite, bool) \
                        or not isinstance(limite, int) \
                        or not (1 <= limite <= _MAX_LIMITE) \
                        or not isinstance(cliente_id, int) \
                        or isinstance(cliente_id, bool) or cliente_id <= 0:
                    continue
                _garantir_cliente_placeholder(c, cliente_id)
                status = item.get("status")
                # 'vencida' é derivada da data; gravada volta a ser 'ativa'.
                if status not in ("ativa", "suspensa", "revogada"):
                    status = "ativa"
                chave = formatar_chave(chave_norm) \
                    if len(chave_norm) == 20 else str(item.get("chave")).strip()
                criado = _texto_backup(item, "criado_em", 40) or agora
                atualizado = _texto_backup(item, "atualizado_em", 40) or agora
                bid = _id_backup(item)
                existente = c.execute(
                    "SELECT id FROM licencas WHERE chave_norm=?",
                    (chave_norm,)).fetchone()
                if existente is None and bid:
                    existente = c.execute(
                        "SELECT id FROM licencas WHERE id=?",
                        (bid,)).fetchone()
                if existente is not None:
                    c.execute(
                        "UPDATE licencas SET chave=?,chave_norm=?,cliente_id=?,"
                        "validade=?,limite_aparelhos=?,status=?,atualizado_em=? "
                        "WHERE id=?",
                        (chave, chave_norm, cliente_id, validade.isoformat(),
                         limite, status, atualizado, existente["id"]))
                    atual_id = existente["id"]
                elif bid:
                    c.execute(
                        "INSERT INTO licencas(id,chave,chave_norm,cliente_id,"
                        "validade,limite_aparelhos,status,criado_em,"
                        "atualizado_em) VALUES(?,?,?,?,?,?,?,?,?)",
                        (bid, chave, chave_norm, cliente_id,
                         validade.isoformat(), limite, status, criado,
                         atualizado))
                    atual_id = bid
                else:
                    cur = c.execute(
                        "INSERT INTO licencas(chave,chave_norm,cliente_id,"
                        "validade,limite_aparelhos,status,criado_em,"
                        "atualizado_em) VALUES(?,?,?,?,?,?,?,?)",
                        (chave, chave_norm, cliente_id, validade.isoformat(),
                         limite, status, criado, atualizado))
                    atual_id = cur.lastrowid
                if bid:
                    mapa_licencas[bid] = atual_id
                importados["licencas"] += 1

            for item in backup.get("aparelhos") or []:
                if not isinstance(item, dict):
                    continue
                lic_ref = item.get("licenca_id")
                licenca_id = mapa_licencas.get(lic_ref, lic_ref)
                aparelho_id = _texto_backup(item, "aparelho_id", 200).strip()
                if not aparelho_id or not isinstance(licenca_id, int) \
                        or isinstance(licenca_id, bool) \
                        or c.execute("SELECT 1 FROM licencas WHERE id=?",
                                     (licenca_id,)).fetchone() is None:
                    continue
                nome = _texto_backup(item, "aparelho_nome", 120)
                ativado = _texto_backup(item, "ativado_em", 40) or agora
                ultimo = _texto_backup(item, "ultimo_acesso", 40) or ativado
                bid = _id_backup(item)
                existente = c.execute(
                    "SELECT id FROM aparelhos WHERE licenca_id=? "
                    "AND aparelho_id=?", (licenca_id, aparelho_id)).fetchone()
                if existente is None and bid:
                    existente = c.execute(
                        "SELECT id FROM aparelhos WHERE id=?",
                        (bid,)).fetchone()
                if existente is not None:
                    c.execute(
                        "UPDATE aparelhos SET licenca_id=?,aparelho_id=?,"
                        "aparelho_nome=?,ultimo_acesso=? WHERE id=?",
                        (licenca_id, aparelho_id, nome, ultimo,
                         existente["id"]))
                elif bid:
                    c.execute(
                        "INSERT INTO aparelhos(id,licenca_id,aparelho_id,"
                        "aparelho_nome,ativado_em,ultimo_acesso) "
                        "VALUES(?,?,?,?,?,?)",
                        (bid, licenca_id, aparelho_id, nome, ativado, ultimo))
                else:
                    c.execute(
                        "INSERT INTO aparelhos(licenca_id,aparelho_id,"
                        "aparelho_nome,ativado_em,ultimo_acesso) "
                        "VALUES(?,?,?,?,?)",
                        (licenca_id, aparelho_id, nome, ativado, ultimo))
                importados["aparelhos"] += 1

        config = backup.get("config")
        if isinstance(config, dict):
            try:
                salvar_config(mesclar_config(carregar_config(), config))
                importados["config"] = 1
            except ValueError:
                pass  # config inválida no backup não bloqueia o restante
    return importados

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Master-Token, X-Admin-Token")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, PATCH, PUT, DELETE, OPTIONS")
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

    def _admin_token_ok(self):
        token = _admin_token()
        enviado = self.headers.get("X-Admin-Token") or ""
        return bool(token) and hmac.compare_digest(
            enviado.encode("utf-8"), token.encode("utf-8"))

    def _admin_gate(self):
        """True se pode seguir; senão já responde 503/401 e devolve False."""
        if not _admin_token():
            self._send(503, {"erro": "admin não configurado no servidor "
                                     "(MEDLUZ_ADMIN_TOKEN ausente)"})
            return False
        if not self._admin_token_ok():
            self._send(401, {"erro": "token de admin inválido"})
            return False
        return True

    @staticmethod
    def _id_rota(texto):
        return int(texto) if texto.isdigit() and int(texto) > 0 else None

    def do_OPTIONS(self):
        self._send(204, {})

    def do_DELETE(self):
        parts = [unquote(p) for p in urlparse(self.path).path.split("/") if p]
        if parts[:2] == ["api", "admin"] and not self._admin_gate():
            return
        return self._send(404, {"erro": "rota não encontrada"})

    # -- admin: leitura ----------------------------------------------------
    def _admin_get(self, parts):
        hoje = _hoje().isoformat()
        if parts == ["api", "admin", "clientes"]:
            with db() as c:
                clientes = [_cliente_publico(c, r) for r in
                            c.execute("SELECT * FROM clientes ORDER BY id")]
            return self._send(200, {"clientes": clientes})
        if len(parts) == 4 and parts[2] == "clientes":
            cliente_id = self._id_rota(parts[3])
            with db() as c:
                row = c.execute("SELECT * FROM clientes WHERE id=?",
                                (cliente_id,)).fetchone() if cliente_id else None
                if row is None:
                    return self._send(404, {"erro": "cliente não encontrado"})
                return self._send(200, {"cliente": _cliente_publico(c, row)})
        if parts == ["api", "admin", "licencas"]:
            with db() as c:
                licencas = [_licenca_publica(r) for r in
                            c.execute(_SQL_LICENCA + " ORDER BY l.id")]
            return self._send(200, {"licencas": licencas})
        if len(parts) == 4 and parts[2] == "licencas":
            licenca_id = self._id_rota(parts[3])
            with db() as c:
                row = _buscar_licenca(c, licenca_id) if licenca_id else None
            if row is None:
                return self._send(404, {"erro": "licença não encontrada"})
            return self._send(200, {"licenca": _licenca_publica(row)})
        if len(parts) == 5 and parts[2] == "licencas" \
                and parts[4] == "aparelhos":
            licenca_id = self._id_rota(parts[3])
            with db() as c:
                if not licenca_id or _buscar_licenca(c, licenca_id) is None:
                    return self._send(404, {"erro": "licença não encontrada"})
                aparelhos = [dict(r) for r in c.execute(
                    "SELECT id,aparelho_id,aparelho_nome,ativado_em,"
                    "ultimo_acesso FROM aparelhos WHERE licenca_id=? "
                    "ORDER BY id", (licenca_id,))]
            return self._send(200, {"aparelhos": aparelhos})
        if parts == ["api", "admin", "estatisticas"]:
            with db() as c:
                def contar(sql, args=()):
                    return c.execute(sql, args).fetchone()["n"]
                solicitacoes = {"total": contar(
                    "SELECT COUNT(*) n FROM solicitacoes")}
                for status in STATUS_VALIDOS:
                    solicitacoes[status] = contar(
                        "SELECT COUNT(*) n FROM solicitacoes WHERE status=?",
                        (status,))
                for rotulo, dias in (("ultimos_7_dias", 7),
                                     ("ultimos_30_dias", 30)):
                    corte = (datetime.now() - timedelta(days=dias)) \
                        .isoformat(timespec="seconds")
                    solicitacoes[rotulo] = contar(
                        "SELECT COUNT(*) n FROM solicitacoes "
                        "WHERE criado_em>=?", (corte,))
                licencas_stats = {
                    "total": contar("SELECT COUNT(*) n FROM licencas"),
                    "ativas": contar(
                        "SELECT COUNT(*) n FROM licencas WHERE status='ativa' "
                        "AND validade>=?", (hoje,)),
                    "suspensas": contar(
                        "SELECT COUNT(*) n FROM licencas "
                        "WHERE status='suspensa'"),
                    "revogadas": contar(
                        "SELECT COUNT(*) n FROM licencas "
                        "WHERE status='revogada'"),
                    "vencidas": contar(
                        "SELECT COUNT(*) n FROM licencas WHERE status='ativa' "
                        "AND validade<?", (hoje,)),
                }
                clientes_total = contar("SELECT COUNT(*) n FROM clientes")
                limite_data = (_hoje() + timedelta(days=30)).isoformat()
                proximos = [_licenca_publica(r) for r in c.execute(
                    _SQL_LICENCA + " WHERE l.status='ativa' "
                    "AND l.validade>=? AND l.validade<=? "
                    "ORDER BY l.validade, l.id", (hoje, limite_data))]
            return self._send(200, {
                "solicitacoes": solicitacoes, "licencas": licencas_stats,
                "clientes_total": clientes_total,
                "vencimentos_proximos": proximos})
        if parts == ["api", "admin", "backup"]:
            return self._send(200, exportar_backup())
        return self._send(404, {"erro": "rota não encontrada"})

    # -- admin: escrita ------------------------------------------------------
    def _admin_post(self, parts):
        if parts == ["api", "admin", "clientes"]:
            data = self._body()
            try:
                campos = _validar_cliente_payload(data)
            except ValueError as e:
                return self._send(400, {"erro": str(e)})
            with LOCK, db() as c:
                cur = c.execute(
                    "INSERT INTO clientes(nome,cidade,uf,contato,observacoes,"
                    "criado_em) VALUES(?,?,?,?,?,?)",
                    (campos["nome"], campos["cidade"], campos["uf"],
                     campos["contato"], campos["observacoes"], _agora()))
                row = c.execute("SELECT * FROM clientes WHERE id=?",
                                (cur.lastrowid,)).fetchone()
                cliente = _cliente_publico(c, row)
            return self._send(201, {"cliente": cliente})

        if parts == ["api", "admin", "licencas"]:
            data = self._body()
            if not isinstance(data, dict):
                return self._send(400, {"erro": "JSON inválido"})
            try:
                cliente_id = _inteiro(data.get("cliente_id"), "cliente_id")
                limite = _inteiro(data.get("limite_aparelhos", 1),
                                  "limite_aparelhos")
                if "validade" in data and data["validade"] is not None:
                    validade = _parse_data(data["validade"])
                    if validade is None:
                        raise ValueError("campo inválido: validade "
                                         "(use YYYY-MM-DD)")
                else:
                    dias = _inteiro(data.get("dias", 365), "dias")
                    if not (-3650 <= dias <= 36500):
                        raise ValueError("campo inválido: dias")
                    validade = _hoje() + timedelta(days=dias)
            except ValueError as e:
                return self._send(400, {"erro": str(e)})
            with LOCK, db() as c:
                if c.execute("SELECT 1 FROM clientes WHERE id=?",
                             (cliente_id,)).fetchone() is None:
                    return self._send(404, {"erro": "cliente não encontrado"})
                # Nonce aleatório: repete só em colisão de chave.
                for _ in range(20):
                    try:
                        chave = gerar_chave(cliente_id, validade, limite)
                    except ValueError as e:
                        return self._send(400, {"erro": str(e)})
                    agora = _agora()
                    try:
                        cur = c.execute(
                            "INSERT INTO licencas(chave,chave_norm,cliente_id,"
                            "validade,limite_aparelhos,status,criado_em,"
                            "atualizado_em) VALUES(?,?,?,?,?,'ativa',?,?)",
                            (chave, normalizar_chave(chave), cliente_id,
                             validade.isoformat(), limite, agora, agora))
                        break
                    except sqlite3.IntegrityError:
                        continue
                else:
                    return self._send(500, {"erro": "não foi possível gerar "
                                                    "uma chave única"})
                licenca = _licenca_publica(_buscar_licenca(c, cur.lastrowid))
            return self._send(201, {"licenca": licenca})

        if len(parts) == 5 and parts[2] == "licencas" and parts[4] in (
                "renovar", "suspender", "reativar", "revogar"):
            licenca_id = self._id_rota(parts[3])
            acao = parts[4]
            data = self._body()
            if data is None:
                data = {}
            with LOCK, db() as c:
                row = _buscar_licenca(c, licenca_id) if licenca_id else None
                if row is None:
                    return self._send(404, {"erro": "licença não encontrada"})
                status_gravado = row["status"]
                if acao == "renovar":
                    try:
                        dias = _inteiro(
                            data.get("dias") if isinstance(data, dict)
                            else None, "dias")
                    except ValueError as e:
                        return self._send(400, {"erro": str(e)})
                    if not (1 <= dias <= 36500):
                        return self._send(400, {"erro": "campo inválido: dias "
                                                        "(deve ser positivo)"})
                    base = max(_hoje(), _parse_data(row["validade"]))
                    nova_validade = base + timedelta(days=dias)
                    if (nova_validade - _EPOCA).days > 0xFFFF:
                        return self._send(400, {"erro": "validade resultante "
                                                        "além de 2199"})
                    c.execute("UPDATE licencas SET validade=?,atualizado_em=? "
                              "WHERE id=?",
                              (nova_validade.isoformat(), _agora(), licenca_id))
                elif acao == "suspender":
                    if status_gravado == "revogada":
                        return self._send(409, {"erro": "licença revogada não "
                                                        "pode ser suspensa"})
                    c.execute("UPDATE licencas SET status='suspensa',"
                              "atualizado_em=? WHERE id=?",
                              (_agora(), licenca_id))
                elif acao == "reativar":
                    if status_gravado == "revogada":
                        return self._send(409, {"erro": "licença revogada não "
                                                        "pode ser reativada"})
                    c.execute("UPDATE licencas SET status='ativa',"
                              "atualizado_em=? WHERE id=?",
                              (_agora(), licenca_id))
                else:  # revogar (definitivo; idempotente)
                    c.execute("UPDATE licencas SET status='revogada',"
                              "atualizado_em=? WHERE id=?",
                              (_agora(), licenca_id))
                licenca = _licenca_publica(_buscar_licenca(c, licenca_id))
            return self._send(200, {"licenca": licenca})

        if len(parts) == 5 and parts[2] == "aparelhos" \
                and parts[4] == "liberar":
            aparelho_pk = self._id_rota(parts[3])
            self._body()
            with LOCK, db() as c:
                cur = c.execute("DELETE FROM aparelhos WHERE id=?",
                                (aparelho_pk,)) if aparelho_pk else None
                if cur is None or cur.rowcount == 0:
                    return self._send(404, {"erro": "aparelho não encontrado"})
            return self._send(200, {"ok": True})

        if parts == ["api", "admin", "backup", "importar"]:
            data = self._body()
            if not isinstance(data, dict):
                return self._send(400, {"erro": "JSON inválido"})
            backup = data.get("backup", data)
            try:
                importados = importar_backup(backup)
            except ValueError as e:
                return self._send(400, {"erro": str(e)})
            return self._send(200, {"ok": True, "importados": importados})

        return self._send(404, {"erro": "rota não encontrada"})

    def _admin_put(self, parts):
        if len(parts) == 4 and parts[2] == "clientes":
            cliente_id = self._id_rota(parts[3])
            data = self._body()
            try:
                campos = _validar_cliente_payload(data, parcial=True)
            except ValueError as e:
                return self._send(400, {"erro": str(e)})
            with LOCK, db() as c:
                row = c.execute("SELECT * FROM clientes WHERE id=?",
                                (cliente_id,)).fetchone() if cliente_id else None
                if row is None:
                    return self._send(404, {"erro": "cliente não encontrado"})
                if campos:
                    atribuicoes = ", ".join(f"{campo}=?" for campo in campos)
                    c.execute(f"UPDATE clientes SET {atribuicoes} WHERE id=?",
                              tuple(campos.values()) + (cliente_id,))
                    row = c.execute("SELECT * FROM clientes WHERE id=?",
                                    (cliente_id,)).fetchone()
                cliente = _cliente_publico(c, row)
            return self._send(200, {"cliente": cliente})
        return self._send(404, {"erro": "rota não encontrada"})

    def do_GET(self):
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if parts[:2] == ["api", "admin"]:
            if not self._admin_gate():
                return
            return self._admin_get(parts)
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
        parts = [unquote(p) for p in u.path.split("/") if p]
        if parts[:2] == ["api", "admin"]:
            if not self._admin_gate():
                return
            return self._admin_post(parts)
        if u.path == "/api/licenca/validar":
            data = self._body()
            if not isinstance(data, dict):
                return self._send(400, {"erro": "JSON inválido"})
            if not str(data.get("chave") or "").strip():
                return self._send(400, {"erro": "campo obrigatório: chave"})
            if not str(data.get("aparelho_id") or "").strip():
                return self._send(400, {"erro": "campo obrigatório: "
                                                "aparelho_id"})
            return self._send(200, validar_licenca(
                data["chave"], data["aparelho_id"],
                data.get("aparelho_nome") or ""))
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
        parts = [unquote(p) for p in u.path.split("/") if p]
        if parts[:2] == ["api", "admin"]:
            if not self._admin_gate():
                return
            return self._admin_put(parts)
        if u.path != "/api/config":
            return self._send(404, {"erro": "rota não encontrada"})
        if not self._master_ok() and not self._admin_token_ok():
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
