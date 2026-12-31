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

Multi-cidade (Medina + Itaobim):
  Cada cliente tem um `slug` único (minúsculas, sem acento). Na inicialização
  são semeados, se ausentes, os clientes slug "medina" (Prefeitura Municipal
  de Medina/MG) e "itaobim" (Prefeitura Municipal de Itaobim/MG); clientes
  antigos sem slug recebem um derivado do nome (ex.: "Teste Smart Nerd" ->
  "teste-smart-nerd"). Solicitações têm cliente_id (as antigas vão para
  Medina) e o POST do morador aceita `cidade` = slug (ausente = "medina",
  compatível com apps antigos; slug inexistente = 400). Protocolo de Medina
  mantém o formato ML-AAAAMMDD-NNNN; outras cidades ganham prefixo com o
  slug, ex.: ML-ITAOBIM-AAAAMMDD-NNNN.
  O Master é escopado pela licença: listar/detalhar/atualizar solicitações
  exige X-Master-Token + X-Licenca-Chave + X-Aparelho-Id e só enxerga o
  cliente da licença (token sozinho = 403; solicitação de outra cidade =
  404). A consulta pública por protocolo (morador, sem cabeçalhos do
  Master) continua como antes. A config é por cidade (chave
  "config:<slug>" na tabela config; a config antiga vira a de Medina e uma
  cidade sem config própria herda a de Medina até a primeira edição):
  GET /api/config?cidade=slug é público (ausente/desconhecida = Medina);
  PUT aceita admin (qualquer cidade) ou Master com licença (só a sua;
  sem ?cidade=, o Master edita a própria cidade).
  Risco residual da perda do DB: os seeds são recriados com ids novos, então
  uma licença recuperada pela assinatura pode apontar para um cliente
  placeholder (ou, no pior caso, para o seed que ocupar o id embutido na
  chave) e o Master ficaria escopado nele. Importe o backup logo após a
  perda, antes de validar licenças, para restaurar ids/slugs corretos.
"""
import copy, hashlib, hmac, json, os, re, secrets, sqlite3, sys, threading
import unicodedata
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

# ---------------------------------------------------------------------------
# Multi-cidade: slug do cliente (identificador da cidade nos apps)
# ---------------------------------------------------------------------------
_RE_SLUG_CLIENTE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SLUG_PADRAO = "medina"
CLIENTES_SEED = (
    {"nome": "Prefeitura Municipal de Medina", "cidade": "Medina",
     "uf": "MG", "slug": "medina"},
    {"nome": "Prefeitura Municipal de Itaobim", "cidade": "Itaobim",
     "uf": "MG", "slug": "itaobim"},
)

def slugify(texto):
    """Minúsculas, sem acento, só [a-z0-9-]. '' se nada sobrar."""
    s = unicodedata.normalize("NFKD", str(texto or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:60].strip("-")

def _slug_derivado(nome, cidade=""):
    """Slug a partir do nome (sem o prefixo de prefeitura, para
    'Prefeitura Municipal de Medina' virar 'medina'); cai para a cidade
    quando o nome não rende slug útil."""
    base = slugify(nome)
    for prefixo in ("prefeitura-municipal-de-", "prefeitura-municipal-do-",
                    "prefeitura-municipal-da-", "prefeitura-de-",
                    "prefeitura-do-", "prefeitura-da-",
                    "municipio-de-", "municipio-do-", "municipio-da-"):
        if base.startswith(prefixo):
            base = base[len(prefixo):]
            break
    if not base or base in ("prefeitura", "prefeitura-municipal",
                            "municipio"):
        base = slugify(cidade)
    return base or "cliente"

def _slug_valido(slug):
    return isinstance(slug, str) and len(slug) <= 60 \
        and bool(_RE_SLUG_CLIENTE.match(slug))

def _slug_unico(c, base, excluir_id=None):
    """base, ou base-2, base-3... até não colidir com outro cliente."""
    slug, n = base, 2
    while True:
        row = c.execute("SELECT id FROM clientes WHERE slug=?",
                        (slug,)).fetchone()
        if row is None or row["id"] == excluir_id:
            return slug
        slug = f"{base}-{n}"
        n += 1

def _cliente_por_slug(c, slug):
    return c.execute("SELECT * FROM clientes WHERE slug=?",
                     (slug,)).fetchone()

def _normalizar_slug_param(valor):
    """Slug vindo de query/body: strip + minúsculas; '' se ausente/vazio."""
    return str(valor or "").strip().lower()

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS solicitacoes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            protocolo TEXT UNIQUE NOT NULL,
            cliente_id INTEGER REFERENCES clientes(id),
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
            slug TEXT,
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
        _migrar_multi_cidade(c)

def _colunas(c, tabela):
    return {r["name"] for r in c.execute(f"PRAGMA table_info({tabela})")}

def _migrar_multi_cidade(c):
    """Migração idempotente: colunas slug/cliente_id, slug derivado para
    clientes antigos, seed Medina/Itaobim, solicitações antigas para
    Medina e config legada ('config') virando a de Medina."""
    if "slug" not in _colunas(c, "clientes"):
        c.execute("ALTER TABLE clientes ADD COLUMN slug TEXT")
    if "cliente_id" not in _colunas(c, "solicitacoes"):
        c.execute("ALTER TABLE solicitacoes ADD COLUMN cliente_id INTEGER "
                  "REFERENCES clientes(id)")
    # Slug para quem não tem (ou tem inválido/duplicado), derivado do nome.
    vistos = set()
    for row in c.execute("SELECT id,nome,cidade,slug FROM clientes "
                         "ORDER BY id").fetchall():
        slug = _normalizar_slug_param(row["slug"])
        if not _slug_valido(slug) or slug in vistos:
            slug = _slug_unico(c, _slug_derivado(row["nome"], row["cidade"]),
                               excluir_id=row["id"])
            # _slug_unico olha o banco, que ainda pode ter o slug repetido
            # em linha posterior; o conjunto `vistos` manda no desempate.
            base, n = slug, 2
            while slug in vistos:
                slug = f"{base}-{n}"
                n += 1
            c.execute("UPDATE clientes SET slug=? WHERE id=?",
                      (slug, row["id"]))
        vistos.add(slug)
    # Seed idempotente das duas prefeituras atendidas.
    for seed in CLIENTES_SEED:
        if _cliente_por_slug(c, seed["slug"]) is None:
            c.execute(
                "INSERT INTO clientes(nome,cidade,uf,contato,observacoes,"
                "slug,criado_em) VALUES(?,?,?,'','',?,?)",
                (seed["nome"], seed["cidade"], seed["uf"], seed["slug"],
                 _agora()))
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clientes_slug "
              "ON clientes(slug) WHERE slug IS NOT NULL AND slug<>''")
    c.execute("CREATE INDEX IF NOT EXISTS idx_solicitacoes_cliente "
              "ON solicitacoes(cliente_id)")
    medina = _cliente_por_slug(c, SLUG_PADRAO)
    if medina is not None:
        c.execute("UPDATE solicitacoes SET cliente_id=? "
                  "WHERE cliente_id IS NULL", (medina["id"],))
    # Config legada (chave 'config') vira a config de Medina.
    legada = c.execute("SELECT valor FROM config WHERE chave='config'") \
        .fetchone()
    if legada is not None:
        c.execute("INSERT OR IGNORE INTO config(chave,valor) "
                  "VALUES('config:medina',?)", (legada["valor"],))
        c.execute("DELETE FROM config WHERE chave='config'")

def carregar_config(slug=SLUG_PADRAO):
    """Config da cidade mesclada sobre o padrão (garante todos os campos).
    Cidade sem config própria herda a de Medina (cópia viva até a primeira
    edição dela); sem nenhuma gravada, vale o padrão."""
    cfg = copy.deepcopy(CONFIG_PADRAO)
    slug = _normalizar_slug_param(slug) or SLUG_PADRAO
    try:
        with db() as c:
            r = c.execute("SELECT valor FROM config WHERE chave=?",
                          (f"config:{slug}",)).fetchone()
            if r is None and slug != SLUG_PADRAO:
                r = c.execute("SELECT valor FROM config "
                              "WHERE chave='config:medina'").fetchone()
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

def salvar_config(cfg, slug=SLUG_PADRAO):
    slug = _normalizar_slug_param(slug) or SLUG_PADRAO
    with db() as c:
        c.execute(
            "INSERT INTO config(chave, valor) VALUES(?, ?) "
            "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
            (f"config:{slug}", json.dumps(cfg, ensure_ascii=False)))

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

_SQL_SOLICITACAO = """SELECT s.*, cl.slug AS cidade,
    cl.nome AS cliente_nome
    FROM solicitacoes s LEFT JOIN clientes cl ON cl.id = s.cliente_id"""

def row_dict(r, com_foto=False):
    d = dict(r)
    d["tem_foto"] = bool(d.get("foto"))
    if not com_foto:
        d.pop("foto", None)
    # Cidade da solicitação = slug do cliente (contrato com os apps).
    if not d.get("cidade"):
        d["cidade"] = SLUG_PADRAO
    d.setdefault("cliente_id", None)
    if not d.get("cliente_nome"):
        d["cliente_nome"] = ""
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
    cl.slug AS cliente_slug, cl.uf AS cliente_uf,
    (SELECT COUNT(*) FROM aparelhos a WHERE a.licenca_id = l.id)
        AS aparelhos_usados
    FROM licencas l LEFT JOIN clientes cl ON cl.id = l.cliente_id"""

def _licenca_publica(row):
    return {
        "id": row["id"], "chave": row["chave"],
        "cliente_id": row["cliente_id"],
        "cliente_nome": row["cliente_nome"] or "",
        "cliente_slug": row["cliente_slug"] or "",
        "slug": row["cliente_slug"] or "",
        "cidade": row["cidade"] or "",
        "uf": row["cliente_uf"] or "",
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
            "slug": row["slug"] or "",
            "uf": row["uf"], "contato": row["contato"],
            "observacoes": row["observacoes"], "criado_em": row["criado_em"],
            "licencas_ativas": ativas, "licencas_total": total}

def _buscar_licenca(c, licenca_id):
    return c.execute(_SQL_LICENCA + " WHERE l.id=?", (licenca_id,)).fetchone()

def _garantir_cliente_placeholder(c, cliente_id):
    if c.execute("SELECT 1 FROM clientes WHERE id=?",
                 (cliente_id,)).fetchone() is not None:
        return
    slug = _slug_unico(c, f"cliente-{cliente_id}")
    c.execute(
        "INSERT OR IGNORE INTO clientes(id,nome,cidade,uf,contato,observacoes,"
        "slug,criado_em) VALUES(?,?, '', '', '', ?, ?, ?)",
        (cliente_id, f"Cliente {cliente_id}",
         "Recuperado automaticamente de chave assinada após perda do banco; "
         "atualize o cadastro.", slug, _agora()))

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
                        "cidade": row["cidade"] or "",
                        "slug": row["cliente_slug"] or "",
                        "uf": row["cliente_uf"] or ""},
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
    if "slug" in data:
        slug = _normalizar_slug_param(
            _texto(data["slug"], "slug", 60) if data["slug"] is not None
            else "")
        if slug:
            if not _slug_valido(slug):
                raise ValueError("campo inválido: slug (minúsculas, sem "
                                 "acento, só letras, números e hífen)")
            campos["slug"] = slug
        # slug vazio = ausente (deriva do nome/cidade na criação)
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
        solicitacoes = [row_dict(r, com_foto=True) for r in
                        c.execute(_SQL_SOLICITACAO + " ORDER BY s.id")]
    # "config" (Medina) mantém compatibilidade com importadores antigos;
    # "configs" traz a config efetiva de cada cidade/cliente.
    configs = {cl["slug"]: carregar_config(cl["slug"])
               for cl in clientes if cl.get("slug")}
    return {"versao": 2, "exportado_em": _agora(), "clientes": clientes,
            "licencas": licencas, "aparelhos": aparelhos,
            "solicitacoes": solicitacoes,
            "config": carregar_config(SLUG_PADRAO), "configs": configs}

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
    for campo in ("clientes", "licencas", "aparelhos", "solicitacoes"):
        if campo in backup and not isinstance(backup[campo], list):
            raise ValueError(f"campo inválido no backup: {campo}")
    if "configs" in backup and not isinstance(backup["configs"], dict):
        raise ValueError("campo inválido no backup: configs")
    importados = {"clientes": 0, "licencas": 0, "aparelhos": 0,
                  "solicitacoes": 0, "config": 0}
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
                slug = _normalizar_slug_param(item.get("slug"))
                if not _slug_valido(slug):
                    slug = ""
                # Mesmo slug em outro id = mesmo cliente (ex.: seed criado
                # na inicialização vs. cliente do backup): funde no
                # existente e mapeia o id do backup para ele.
                dono_slug = _cliente_por_slug(c, slug) if slug else None
                if dono_slug is not None and dono_slug["id"] != bid:
                    c.execute(
                        "UPDATE clientes SET nome=?,cidade=?,uf=?,contato=?,"
                        "observacoes=? WHERE id=?",
                        valores + (dono_slug["id"],))
                    if bid:
                        mapa_clientes[bid] = dono_slug["id"]
                    importados["clientes"] += 1
                    continue
                if not slug:
                    # Backup antigo sem slug: deriva único do nome/cidade.
                    slug = _slug_unico(
                        c, _slug_derivado(nome, valores[1]),
                        excluir_id=bid)
                if bid:
                    c.execute(
                        "INSERT INTO clientes(id,nome,cidade,uf,contato,"
                        "observacoes,slug,criado_em) VALUES(?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET nome=excluded.nome,"
                        "cidade=excluded.cidade,uf=excluded.uf,"
                        "contato=excluded.contato,"
                        "observacoes=excluded.observacoes,"
                        "slug=excluded.slug",
                        (bid,) + valores + (slug, criado))
                    mapa_clientes[bid] = bid
                else:
                    cur = c.execute(
                        "INSERT INTO clientes(nome,cidade,uf,contato,"
                        "observacoes,slug,criado_em) VALUES(?,?,?,?,?,?,?)",
                        valores + (slug, criado))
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

            medina = _cliente_por_slug(c, SLUG_PADRAO)
            for item in backup.get("solicitacoes") or []:
                if not isinstance(item, dict):
                    continue
                protocolo = _texto_backup(item, "protocolo", 60).strip()
                rua = _texto_backup(item, "rua", 200).strip()
                bairro = _texto_backup(item, "bairro", 120).strip()
                tipo = _texto_backup(item, "tipo", 40).strip()
                nome_sol = _texto_backup(item, "nome", 120).strip()
                telefone = _texto_backup(item, "telefone", 40).strip()
                if not all((protocolo, rua, bairro, tipo, nome_sol,
                            telefone)):
                    continue
                # Cidade: slug explícito manda; senão cliente_id mapeado;
                # backup antigo sem nenhum dos dois cai em Medina.
                cliente_id = None
                slug_sol = _normalizar_slug_param(item.get("cidade"))
                if slug_sol:
                    dono = _cliente_por_slug(c, slug_sol)
                    if dono is not None:
                        cliente_id = dono["id"]
                if cliente_id is None:
                    ref = item.get("cliente_id")
                    ref = mapa_clientes.get(ref, ref)
                    if isinstance(ref, int) and not isinstance(ref, bool) \
                            and c.execute("SELECT 1 FROM clientes WHERE id=?",
                                          (ref,)).fetchone() is not None:
                        cliente_id = ref
                if cliente_id is None and medina is not None:
                    cliente_id = medina["id"]
                status = item.get("status")
                if status not in STATUS_VALIDOS:
                    status = "recebida"
                foto = item.get("foto")
                if not (isinstance(foto, str)
                        and foto.startswith("data:image/")
                        and len(foto) <= 3_000_000):
                    foto = None
                def _coord(campo):
                    valor = item.get(campo)
                    return valor if isinstance(valor, (int, float)) \
                        and not isinstance(valor, bool) else None
                criado = _texto_backup(item, "criado_em", 40) or agora
                atualizado = _texto_backup(item, "atualizado_em", 40) \
                    or criado
                valores_sol = (
                    protocolo, cliente_id, rua,
                    _texto_backup(item, "numero", 40), bairro,
                    _texto_backup(item, "referencia", 300), tipo, nome_sol,
                    telefone, _coord("latitude"), _coord("longitude"),
                    foto, status, criado, atualizado)
                existente = c.execute(
                    "SELECT id FROM solicitacoes WHERE protocolo=?",
                    (protocolo,)).fetchone()
                bid = _id_backup(item)
                if existente is None and bid:
                    existente = c.execute(
                        "SELECT id FROM solicitacoes WHERE id=?",
                        (bid,)).fetchone()
                if existente is not None:
                    c.execute(
                        "UPDATE solicitacoes SET protocolo=?,cliente_id=?,"
                        "rua=?,numero=?,bairro=?,referencia=?,tipo=?,nome=?,"
                        "telefone=?,latitude=?,longitude=?,foto=?,status=?,"
                        "criado_em=?,atualizado_em=? WHERE id=?",
                        valores_sol + (existente["id"],))
                elif bid:
                    c.execute(
                        "INSERT INTO solicitacoes(id,protocolo,cliente_id,"
                        "rua,numero,bairro,referencia,tipo,nome,telefone,"
                        "latitude,longitude,foto,status,criado_em,"
                        "atualizado_em) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (bid,) + valores_sol)
                else:
                    c.execute(
                        "INSERT INTO solicitacoes(protocolo,cliente_id,rua,"
                        "numero,bairro,referencia,tipo,nome,telefone,"
                        "latitude,longitude,foto,status,criado_em,"
                        "atualizado_em) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        valores_sol)
                importados["solicitacoes"] += 1

        # Config antiga (sem cidade) é a de Medina; "configs" por slug
        # sobrescreve a cidade correspondente quando o cliente existe.
        config = backup.get("config")
        if isinstance(config, dict):
            try:
                salvar_config(mesclar_config(
                    carregar_config(SLUG_PADRAO), config), SLUG_PADRAO)
                importados["config"] += 1
            except ValueError:
                pass  # config inválida no backup não bloqueia o restante
        configs = backup.get("configs")
        if isinstance(configs, dict):
            with db() as c:
                slugs_existentes = {r["slug"] for r in c.execute(
                    "SELECT slug FROM clientes WHERE slug IS NOT NULL")}
            for slug_cfg, cfg_backup in configs.items():
                slug_cfg = _normalizar_slug_param(slug_cfg)
                if slug_cfg not in slugs_existentes \
                        or not isinstance(cfg_backup, dict):
                    continue
                try:
                    salvar_config(mesclar_config(
                        carregar_config(slug_cfg), cfg_backup), slug_cfg)
                    importados["config"] += 1
                except ValueError:
                    pass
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
                         "Content-Type, X-Master-Token, X-Admin-Token, "
                         "X-Licenca-Chave, X-Aparelho-Id, X-Aparelho-Nome")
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

    def _master_escopo(self):
        """Gate do Master escopado por licença. Devolve o cliente da
        licença (dict com id/nome/cidade/slug/uf) ou None, já tendo
        respondido o erro: 401 token inválido; 403 sem licença/aparelho
        (token sozinho não basta mais) ou licença inválida/vencida/
        suspensa/revogada/sem vaga, com a mensagem da validação.
        Aparelho já ativado não consome vaga (validar_licenca)."""
        if not self._master_ok():
            self._send(401, {"erro": "token do master inválido"})
            return None
        chave = (self.headers.get("X-Licenca-Chave") or "").strip()
        aparelho = (self.headers.get("X-Aparelho-Id") or "").strip()
        if not chave or not aparelho:
            self._send(403, {"erro": "Atualize e ative o Master com uma "
                                     "licença válida para acessar as "
                                     "solicitações da sua cidade "
                                     "(cabeçalhos X-Licenca-Chave e "
                                     "X-Aparelho-Id obrigatórios)."})
            return None
        resultado = validar_licenca(
            chave, aparelho, self.headers.get("X-Aparelho-Nome") or "")
        if not resultado["ok"]:
            self._send(403, {"erro": resultado["mensagem"],
                             "mensagem": resultado["mensagem"],
                             "status": resultado["status"]})
            return None
        return resultado["cliente"]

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
                por_cidade = [{
                    "cliente_id": r["id"], "cliente_nome": r["nome"],
                    "cidade": r["slug"] or "", "slug": r["slug"] or "",
                    "cidade_nome": r["cidade"], "uf": r["uf"],
                    "total": r["total"], "recebida": r["recebida"],
                    "em_atendimento": r["em_atendimento"],
                    "concluida": r["concluida"],
                } for r in c.execute(
                    "SELECT cl.id, cl.nome, cl.slug, cl.cidade, cl.uf, "
                    "COUNT(s.id) AS total, "
                    "COALESCE(SUM(s.status='recebida'),0) AS recebida, "
                    "COALESCE(SUM(s.status='em_atendimento'),0) "
                    "AS em_atendimento, "
                    "COALESCE(SUM(s.status='concluida'),0) AS concluida "
                    "FROM clientes cl LEFT JOIN solicitacoes s "
                    "ON s.cliente_id=cl.id GROUP BY cl.id ORDER BY cl.id")]
                solicitacoes["por_cidade"] = por_cidade
                clientes_total = contar("SELECT COUNT(*) n FROM clientes")
                limite_data = (_hoje() + timedelta(days=30)).isoformat()
                proximos = [_licenca_publica(r) for r in c.execute(
                    _SQL_LICENCA + " WHERE l.status='ativa' "
                    "AND l.validade>=? AND l.validade<=? "
                    "ORDER BY l.validade, l.id", (hoje, limite_data))]
            return self._send(200, {
                "solicitacoes": solicitacoes, "licencas": licencas_stats,
                "por_cidade": por_cidade,
                "total_geral": solicitacoes["total"],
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
                if campos.get("slug"):
                    if _cliente_por_slug(c, campos["slug"]) is not None:
                        return self._send(409, {
                            "erro": "slug já está em uso por outro cliente: "
                                    + campos["slug"]})
                    slug = campos["slug"]
                else:
                    slug = _slug_unico(c, _slug_derivado(
                        campos["nome"], campos["cidade"]))
                cur = c.execute(
                    "INSERT INTO clientes(nome,cidade,uf,contato,observacoes,"
                    "slug,criado_em) VALUES(?,?,?,?,?,?,?)",
                    (campos["nome"], campos["cidade"], campos["uf"],
                     campos["contato"], campos["observacoes"], slug,
                     _agora()))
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
                if campos.get("slug"):
                    dono = _cliente_por_slug(c, campos["slug"])
                    if dono is not None and dono["id"] != cliente_id:
                        return self._send(409, {
                            "erro": "slug já está em uso por outro cliente: "
                                    + campos["slug"]})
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
            try:
                with db() as c:
                    cidades = [r["slug"] for r in c.execute(
                        "SELECT slug FROM clientes WHERE slug IS NOT NULL "
                        "AND slug<>'' ORDER BY id")]
            except sqlite3.Error:
                cidades = []
            return self._send(200, {"ok": True, "servico": "MedLuz",
                                    "cidades": cidades})
        if u.path == "/api/config":
            q = parse_qs(u.query)
            slug = _normalizar_slug_param(
                q["cidade"][0] if q.get("cidade") else "")
            with db() as c:
                cliente = _cliente_por_slug(c, slug) if slug else None
                if cliente is None:
                    # Ausente/desconhecida: fallback Medina.
                    slug = SLUG_PADRAO
                    cliente = _cliente_por_slug(c, slug)
            cfg = carregar_config(slug)
            cfg["cidade"] = slug
            cfg["cliente_nome"] = cliente["nome"] if cliente else ""
            return self._send(200, cfg)
        if parts[:2] == ["api", "solicitacoes"] and len(parts) == 2:
            cliente = self._master_escopo()
            if cliente is None:
                return
            q = parse_qs(u.query)
            sql = _SQL_SOLICITACAO + " WHERE s.cliente_id=?"
            args = [cliente["id"]]
            if q.get("status"):
                sql += " AND s.status=?"; args.append(q["status"][0])
            if q.get("bairro"):
                sql += " AND s.bairro LIKE ?"
                args.append("%" + q["bairro"][0] + "%")
            if q.get("q"):
                sql += (" AND (s.rua LIKE ? OR s.nome LIKE ? "
                        "OR s.protocolo LIKE ? OR s.telefone LIKE ?)")
                args += ["%" + q["q"][0] + "%"] * 4
            sql += " ORDER BY s.id DESC LIMIT 500"
            with db() as c:
                rows = c.execute(sql, args).fetchall()
            return self._send(200, {
                "solicitacoes": [row_dict(r) for r in rows],
                "cidade": cliente["slug"], "cliente_id": cliente["id"],
                "cliente_nome": cliente["nome"]})
        if parts[:2] == ["api", "solicitacoes"] and len(parts) == 3:
            # Com cabeçalhos do Master: detalhe escopado pela licença
            # (outra cidade = 404). Sem eles: consulta pública do morador
            # por protocolo, como antes.
            if any(self.headers.get(h) for h in
                   ("X-Master-Token", "X-Licenca-Chave", "X-Aparelho-Id")):
                cliente = self._master_escopo()
                if cliente is None:
                    return
                with db() as c:
                    r = c.execute(
                        _SQL_SOLICITACAO
                        + " WHERE s.protocolo=? AND s.cliente_id=?",
                        (parts[2], cliente["id"])).fetchone()
            else:
                with db() as c:
                    r = c.execute(_SQL_SOLICITACAO + " WHERE s.protocolo=?",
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
        # Cidade (slug) opcional: apps antigos sem o campo vão para Medina.
        slug = _normalizar_slug_param(data.get("cidade")) or SLUG_PADRAO
        with db() as c:
            cliente = _cliente_por_slug(c, slug)
        if cliente is None:
            return self._send(400, {
                "erro": f"cidade inválida: {slug}. Confira a cidade "
                        "selecionada e tente novamente."})
        tipos_aceitos = set(TIPOS_VALIDOS) | {
            t.get("valor")
            for t in carregar_config(slug).get("tipos_problema") or []
            if isinstance(t, dict)}
        if data["tipo"] not in tipos_aceitos:
            return self._send(400, {"erro": "tipo inválido"})
        foto = data.get("foto") or None
        if foto and (not str(foto).startswith("data:image/") or len(foto) > 3_000_000):
            return self._send(400, {"erro": "foto inválida ou muito grande"})
        agora = datetime.now().isoformat(timespec="seconds")
        with LOCK, db() as c:
            cur = c.execute(
                """INSERT INTO solicitacoes(protocolo,cliente_id,rua,numero,bairro,referencia,tipo,
                   nome,telefone,latitude,longitude,foto,status,criado_em,atualizado_em)
                   VALUES('',?,?,?,?,?,?,?,?,?,?,?,'recebida',?,?)""",
                (cliente["id"],
                 str(data["rua"]).strip(), str(data.get("numero") or "").strip(),
                 str(data["bairro"]).strip(), str(data.get("referencia") or "").strip(),
                 data["tipo"], str(data["nome"]).strip(), str(data["telefone"]).strip(),
                 data.get("latitude"), data.get("longitude"), foto, agora, agora))
            # Medina mantém o formato histórico; outras cidades ganham o
            # slug como prefixo (ex.: ML-ITAOBIM-20261231-0007).
            prefixo = "ML" if slug == SLUG_PADRAO else \
                "ML-" + slug.replace("-", "").upper()
            protocolo = "%s-%s-%04d" % (
                prefixo, datetime.now().strftime("%Y%m%d"), cur.lastrowid)
            c.execute("UPDATE solicitacoes SET protocolo=? WHERE id=?",
                      (protocolo, cur.lastrowid))
        return self._send(201, {"protocolo": protocolo, "status": "recebida",
                                "cidade": slug,
                                "cliente_id": cliente["id"],
                                "cliente_nome": cliente["nome"]})

    def do_PUT(self):
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if parts[:2] == ["api", "admin"]:
            if not self._admin_gate():
                return
            return self._admin_put(parts)
        if u.path != "/api/config":
            return self._send(404, {"erro": "rota não encontrada"})
        q = parse_qs(u.query)
        slug_param = _normalizar_slug_param(
            q["cidade"][0] if q.get("cidade") else "")
        if self._admin_token_ok():
            # Admin edita qualquer cidade; sem ?cidade=, Medina (legado).
            slug = slug_param or SLUG_PADRAO
            with db() as c:
                cliente = _cliente_por_slug(c, slug)
            if cliente is None:
                return self._send(404, {
                    "erro": f"cidade não encontrada: {slug}"})
        else:
            # Master: token + licença, e só a config da própria cidade.
            # Sem ?cidade=, edita a cidade da licença (não Medina).
            cliente = self._master_escopo()
            if cliente is None:
                return
            if slug_param and slug_param != cliente["slug"]:
                return self._send(403, {
                    "erro": "Sua licença só pode alterar a configuração "
                            f"de {cliente['cidade'] or cliente['slug']}."})
            slug = cliente["slug"]
        data = self._body()
        if data is None:
            return self._send(400, {"erro": "JSON inválido"})
        with LOCK:
            try:
                cfg = mesclar_config(carregar_config(slug), data)
            except ValueError as e:
                return self._send(400, {"erro": str(e)})
            salvar_config(cfg, slug)
        cfg = dict(cfg)
        cfg["cidade"] = slug
        cfg["cliente_nome"] = cliente["nome"]
        return self._send(200, cfg)

    def do_PATCH(self):
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if parts[:2] != ["api", "solicitacoes"] or len(parts) != 3:
            return self._send(404, {"erro": "rota não encontrada"})
        cliente = self._master_escopo()
        if cliente is None:
            return
        data = self._body() or {}
        if data.get("status") not in STATUS_VALIDOS:
            return self._send(400, {"erro": "status inválido"})
        agora = datetime.now().isoformat(timespec="seconds")
        with db() as c:
            # Escopado pelo cliente da licença: solicitação de outra
            # cidade responde 404, igual a protocolo inexistente.
            cur = c.execute(
                "UPDATE solicitacoes SET status=?, atualizado_em=? "
                "WHERE protocolo=? AND cliente_id=?",
                (data["status"], agora, parts[2], cliente["id"]))
            if cur.rowcount == 0:
                return self._send(404, {"erro": "protocolo não encontrado"})
            r = c.execute(_SQL_SOLICITACAO + " WHERE s.protocolo=?",
                          (parts[2],)).fetchone()
        return self._send(200, row_dict(r))

if __name__ == "__main__":
    init_db()
    porta = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8765"))
    print(f"MedLuz servidor em http://0.0.0.0:{porta}  (banco: {DB})")
    ThreadingHTTPServer(("0.0.0.0", porta), Handler).serve_forever()
