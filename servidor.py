#!/usr/bin/env python3
"""Servidor MedLuz — recebe solicitações de troca de lâmpada (iluminação urbana).

Sem dependências: só Python 3. Banco SQLite local (medluz.db).
Uso:  python3 servidor.py [porta]        (padrão 8765)
Variáveis de ambiente:
  MEDLUZ_MASTER_TOKEN  se definida, o APK master precisa enviar o cabeçalho
                       X-Master-Token com esse valor para listar/alterar.
"""
import json, os, sqlite3, sys, threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "medluz.db")
TOKEN = os.environ.get("MEDLUZ_MASTER_TOKEN", "")
LOCK = threading.Lock()
STATUS_VALIDOS = ("recebida", "em_atendimento", "concluida")
TIPOS_VALIDOS = ("apagada", "piscando", "quebrada", "outro")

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
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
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
        if data is None:
            return self._send(400, {"erro": "JSON inválido ou foto muito grande (máx. ~3 MB)"})
        for campo in ("rua", "bairro", "tipo", "nome", "telefone"):
            if not str(data.get(campo) or "").strip():
                return self._send(400, {"erro": f"campo obrigatório: {campo}"})
        if data["tipo"] not in TIPOS_VALIDOS:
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
