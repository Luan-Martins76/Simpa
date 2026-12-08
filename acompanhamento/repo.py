"""Acompanhamento de alunos pela coordenação e sinalização de prioridade pelos professores.

Fica em um arquivo SEPARADO (acompanhamento.db): o dados.db é só leitura (a instituição pode
reimportá-lo à vontade) e o acesso.db pode ser recriado; o histórico da coordenação sobrevive aos dois.
O aluno é identificado só pelo id_aluno; o autor é guardado como texto (login, nome, perfil) no momento
do registro, então o histórico não depende de o usuário continuar existindo.

Nada é sobrescrito: cada registro novo é uma linha nova (histórico). Este módulo só fala com o banco;
quem pode ler/escrever o quê é decidido em app.py.
"""
import sqlite3
from datetime import datetime, timezone

ESTADOS = {"em_andamento": "Em andamento", "resolvido": "Resolvido", "nao_resolvido": "Não resolvido"}
OBS_MAX = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS acompanhamento (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_aluno INTEGER NOT NULL,
    ciclo INTEGER NOT NULL,
    estado TEXT NOT NULL CHECK (estado IN ('em_andamento', 'resolvido', 'nao_resolvido')),
    observacao TEXT,
    autor_login TEXT NOT NULL,
    autor_nome TEXT NOT NULL,
    autor_perfil TEXT NOT NULL,
    criado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_acomp_aluno ON acompanhamento(id_aluno);

CREATE TABLE IF NOT EXISTS sinalizacao (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_aluno INTEGER NOT NULL,
    autor_login TEXT NOT NULL,
    autor_nome TEXT NOT NULL,
    criado_em TEXT NOT NULL,
    removida_em TEXT
);
CREATE INDEX IF NOT EXISTS ix_sinal_aluno ON sinalizacao(id_aluno);
"""

# prioridade ativa = professor sinalizou, não retirou, e a coordenação ainda não registrou nada depois
_PRIORIDADE_ATIVA = ("s.removida_em IS NULL AND NOT EXISTS ("
                     "SELECT 1 FROM acompanhamento a WHERE a.id_aluno = s.id_aluno AND a.criado_em >= s.criado_em)")


def _agora():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _abrir(caminho):
    conn = sqlite3.connect(caminho, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)       # IF NOT EXISTS: barato, e o app não cai se o arquivo for apagado
    return conn


def garantir_tabelas(caminho):
    conn = _abrir(caminho)
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _in(ids):
    return ",".join("?" * len(ids))


def registrar(caminho, id_aluno, ciclo, estado, observacao, autor):
    """autor = dict(login, nome, perfil). Levanta ValueError se o estado for inválido."""
    if estado not in ESTADOS:
        raise ValueError("estado inválido")
    obs = " ".join((observacao or "").split())[:OBS_MAX] or None     # sem quebras/controle; no máximo OBS_MAX
    conn = _abrir(caminho)
    try:
        conn.execute(
            "INSERT INTO acompanhamento (id_aluno, ciclo, estado, observacao, autor_login, autor_nome, "
            "autor_perfil, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (id_aluno, ciclo, estado, obs, autor["login"], autor["nome"], autor["perfil"], _agora()))
        conn.commit()
    finally:
        conn.close()


def historico(caminho, id_aluno):
    conn = _abrir(caminho)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM acompanhamento WHERE id_aluno = ? ORDER BY id DESC", (id_aluno,))]
    finally:
        conn.close()


def ultimo_por_aluno(caminho, ids):
    """{id_aluno: {estado, criado_em}} do registro mais recente de cada aluno."""
    ids = list(ids)
    if not ids:
        return {}
    conn = _abrir(caminho)
    try:
        rows = conn.execute(
            "SELECT a.id_aluno, a.estado, a.criado_em FROM acompanhamento a JOIN ("
            f"SELECT id_aluno, MAX(id) m FROM acompanhamento WHERE id_aluno IN ({_in(ids)}) GROUP BY id_aluno"
            ") x ON a.id = x.m", ids)
        return {r["id_aluno"]: {"estado": r["estado"], "criado_em": r["criado_em"]} for r in rows}
    finally:
        conn.close()


def sinalizar(caminho, id_aluno, autor_login, autor_nome):
    conn = _abrir(caminho)
    try:
        if not conn.execute("SELECT 1 FROM sinalizacao WHERE id_aluno = ? AND autor_login = ? AND removida_em IS NULL",
                            (id_aluno, autor_login)).fetchone():
            conn.execute("INSERT INTO sinalizacao (id_aluno, autor_login, autor_nome, criado_em) VALUES (?, ?, ?, ?)",
                         (id_aluno, autor_login, autor_nome, _agora()))
            conn.commit()
    finally:
        conn.close()


def remover_sinalizacao(caminho, id_aluno, autor_login):
    conn = _abrir(caminho)
    try:
        conn.execute("UPDATE sinalizacao SET removida_em = ? WHERE id_aluno = ? AND autor_login = ? "
                     "AND removida_em IS NULL", (_agora(), id_aluno, autor_login))
        conn.commit()
    finally:
        conn.close()


def prioridades(caminho, ids):
    """{id_aluno: [{autor_login, autor_nome, criado_em}]} das prioridades ATIVAS (ver _PRIORIDADE_ATIVA)."""
    ids = list(ids)
    if not ids:
        return {}
    conn = _abrir(caminho)
    try:
        out = {}
        for r in conn.execute(
                f"SELECT s.* FROM sinalizacao s WHERE s.id_aluno IN ({_in(ids)}) AND {_PRIORIDADE_ATIVA} "
                "ORDER BY s.id", ids):
            out.setdefault(r["id_aluno"], []).append(
                {"autor_login": r["autor_login"], "autor_nome": r["autor_nome"], "criado_em": r["criado_em"]})
        return out
    finally:
        conn.close()


def sinalizado_por(caminho, ids, autor_login):
    """Ids que este autor sinalizou e não retirou (mesmo já atendidos pela coordenação)."""
    ids = list(ids)
    if not ids:
        return set()
    conn = _abrir(caminho)
    try:
        return {r[0] for r in conn.execute(
            f"SELECT id_aluno FROM sinalizacao WHERE id_aluno IN ({_in(ids)}) AND autor_login = ? "
            "AND removida_em IS NULL", [*ids, autor_login])}
    finally:
        conn.close()


def ids_com_prioridade(caminho):
    conn = _abrir(caminho)
    try:
        return {r[0] for r in conn.execute(f"SELECT DISTINCT s.id_aluno FROM sinalizacao s WHERE {_PRIORIDADE_ATIVA}")}
    finally:
        conn.close()


def ids_acompanhados(caminho):
    conn = _abrir(caminho)
    try:
        return {r[0] for r in conn.execute("SELECT DISTINCT id_aluno FROM acompanhamento")}
    finally:
        conn.close()
