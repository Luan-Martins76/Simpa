"""
SIMPA - servidor Flask (login + API de predição por perfil).

    python app.py                      -> http://127.0.0.1:5000

Antes, uma vez:  python -m dados_prototipo.gerar_simpa_db   (gera dados.db e acesso.db)

Variáveis de ambiente:
    SIMPA_SECRET_KEY      chave que assina o cookie de sessão. Em produção, defina uma fixa e secreta;
                          sem ela uma chave aleatória é criada a cada start (todo mundo é deslogado).
    SIMPA_COOKIE_SECURE=1 marca o cookie como Secure (use quando servir por HTTPS).
    SIMPA_PORT            porta (padrão 5000).

Toda a validação de permissão é feita AQUI, no servidor: o front só esconde/mostra coisas por
conveniência. Os dados chegam já filtrados pelo escopo do usuário logado (login/escopo.py).
"""
import io
import os
import secrets
import threading
import time
from collections import OrderedDict
from datetime import timedelta

from flask import Flask, Response, g, jsonify, request, send_from_directory

from acompanhamento import repo as acomp
from dados_prototipo.config import DB_ACESSO_PATH, DB_ACOMPANHAMENTO_PATH, DB_DADOS_PATH
from envio import correio
from ia import relatorio_ia
from login.auth import abrir_acesso, salvar_email
from login.escopo import ROTULO_PERFIL
from login.rotas import bp as login_bp, csrf_ok, csrf_token, login_obrigatorio
from predicao import simpa_predicao as predicao

POR_PAGINA = 10 #paginação, na minha cabeça 50 era um numero bom, professor disse 10... Então é 10 o Senior e ele é eu não kkkk
_ia_ocupada = threading.Lock()   # uma geração de relatório por vez (o Ollama local é lento)

# Relatórios gerados ficam um tempo na memória, presos a quem os gerou, só para o botão "Enviar por
# e-mail" mandar EXATAMENTE o que a IA escreveu (o front manda só o id, nunca o texto: ninguém usa
# o servidor para enviar texto livre). Somem sozinhos e quando o servidor reinicia.
_RELATORIOS_TTL = 60 * 60
_RELATORIOS_MAX = 300
_relatorios = OrderedDict()
_relatorios_lock = threading.Lock()
_envios = {}                      # id_usuario -> instantes dos últimos envios (limite por minuto)
ENVIOS_POR_MINUTO = 5
TEXTO_EMAIL_MAX = 20000

# Quem pode REGISTRAR acompanhamento: coordenação para cima (sempre só dentro do escopo de cada um).
# O professor não registra: ele só vê uma fita e pode SINALIZAR prioridade para a coordenação/secretaria.
PERFIS_REGISTRAM = {"coordenador", "secretario", "reitor_setor", "reitor_geral", "admin"}
ROTULO_PROFESSOR = {"em_andamento": "Em andamento", "resolvido": "Acompanhado", "nao_resolvido": "Acompanhado"}
LIMIAR_TENDENCIA = 0.10    # variação de score entre ciclos que conta como melhora/piora


def _guardar_relatorio(id_usuario, titulo, subtitulo, texto):
    agora = time.time()
    rid = secrets.token_urlsafe(16)
    with _relatorios_lock:
        for k in [k for k, v in _relatorios.items() if agora - v["ts"] > _RELATORIOS_TTL]:
            del _relatorios[k]
        while len(_relatorios) >= _RELATORIOS_MAX:
            _relatorios.popitem(last=False)
        _relatorios[rid] = {"uid": id_usuario, "titulo": titulo, "subtitulo": subtitulo,
                            "texto": texto, "ts": agora}
    return rid


def _achar_relatorio(rid, id_usuario):
    with _relatorios_lock:
        r = _relatorios.get(rid)
    if r and r["uid"] == id_usuario and time.time() - r["ts"] <= _RELATORIOS_TTL:
        return r
    return None


def _limite_envio(id_usuario):
    agora = time.time()
    with _relatorios_lock:
        recentes = [t for t in _envios.get(id_usuario, []) if agora - t < 60]
        if len(recentes) >= ENVIOS_POR_MINUTO:
            _envios[id_usuario] = recentes
            return False
        recentes.append(agora)
        _envios[id_usuario] = recentes
    return True


def criar_app():
    app = Flask(__name__, static_folder=None)

    chave = os.environ.get("SIMPA_SECRET_KEY")
    if not chave:
        chave = secrets.token_hex(32)
        print("[aviso] SIMPA_SECRET_KEY não definida: usando chave temporária "
              "(as sessões são perdidas quando o servidor reinicia).")
    app.config.update(
        SECRET_KEY=chave,
        DB_ACESSO_PATH=DB_ACESSO_PATH,
        DB_DADOS_PATH=DB_DADOS_PATH,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SIMPA_COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
    app.register_blueprint(login_bp)
    acomp.garantir_tabelas(DB_ACOMPANHAMENTO_PATH)

    @app.after_request
    def sem_cache(resp):
        # Dado de aluno não deve ficar no cache do navegador (nem voltar no botão "voltar" após o logout).
        if request.path == "/" or request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        return resp

    # ---- seleção de dados já dentro do escopo do usuário ------------------------------------
    def ciclo_pedido():
        """Ciclo do semestre que o usuário quer ver (1 a 3). Valor inválido cai no padrão."""
        return predicao.ciclo_valido(request.args.get("ciclo"))

    def visao(pesos):
        """(resultados do escopo, financeiro?) para o usuário logado, no ciclo pedido."""
        e = g.escopo
        return predicao.resultados_visiveis(DB_DADOS_PATH, pesos, e.cursos_ou_none, e.codigo_docente,
                                            ciclo_pedido())

    def selecionar():
        pesos = predicao.ler_pesos(request.args.get("pesos"))
        q = request.args.get("q", "").strip().lower()
        curso = request.args.get("curso", "")
        cls = request.args.get("classificacao", "")
        mat = request.args.get("mat", type=int)
        todos, financeiro = visao(pesos)
        base = [r for r in todos
                if (not q or q in r["nome"].lower())
                and (not curso or r["curso"] == curso)
                and (mat is None or any(m[0] == mat for m in r["materias"]))]
        filtro_acomp = request.args.get("acomp", "")
        if filtro_acomp and not g.escopo.e_professor:       # o filtro é da coordenação
            if filtro_acomp == "prioridade":
                marcados = acomp.ids_com_prioridade(DB_ACOMPANHAMENTO_PATH)
                base = [r for r in base if r["id_aluno"] in marcados]
            elif filtro_acomp == "sem":
                feitos = acomp.ids_acompanhados(DB_ACOMPANHAMENTO_PATH)
                base = [r for r in base if r["id_aluno"] not in feitos]
        itens = [r for r in base if not cls or r["classificacao"] == cls]
        return pesos, financeiro, base, itens

    # ---- evolução entre ciclos ----------------------------------------------------------------
    def evolucao(pesos, ids, ate_ciclo):
        """{id_aluno: [{ciclo, score, classificacao}]} do ciclo 1 até o escolhido (nada do futuro)."""
        quer, e = set(ids), g.escopo
        saida = {i: [] for i in quer}
        for c in range(1, ate_ciclo + 1):
            res, _ = predicao.resultados_visiveis(DB_DADOS_PATH, pesos, e.cursos_ou_none, e.codigo_docente, c)
            for r in res:
                if r["id_aluno"] in quer:
                    saida[r["id_aluno"]].append({"ciclo": c, "score": r["score"], "classificacao": r["classificacao"]})
        return saida

    def tendencia(pontos):
        """Etiqueta comparando o ciclo atual com o anterior. None se não houver os dois."""
        if len(pontos) < 2:
            return None
        ant, atu = pontos[-2], pontos[-1]
        if ant["classificacao"] == "risco critico" and atu["classificacao"] != "risco critico":
            return {"chave": "saiu", "rotulo": "saiu do risco crítico"}
        if ant["classificacao"] != "risco critico" and atu["classificacao"] == "risco critico":
            return {"chave": "entrou", "rotulo": "entrou em risco crítico"}
        d = atu["score"] - ant["score"]
        if d >= LIMIAR_TENDENCIA:
            return {"chave": "piorou", "rotulo": "piorou"}
        if d <= -LIMIAR_TENDENCIA:
            return {"chave": "melhorou", "rotulo": "melhorou"}
        return {"chave": "estavel", "rotulo": "estável"}

    def kpi_evolucao(pesos, base, ciclo):
        """Dos alunos em risco crítico no ciclo anterior (dentro da MESMA seleção), quantos saíram."""
        if ciclo < 2:
            return None
        e = g.escopo
        ant, _ = predicao.resultados_visiveis(DB_DADOS_PATH, pesos, e.cursos_ou_none, e.codigo_docente, ciclo - 1)
        crit_antes = {r["id_aluno"] for r in ant if r["classificacao"] == "risco critico"}
        antes = [r for r in base if r["id_aluno"] in crit_antes]
        sairam = sum(r["classificacao"] != "risco critico" for r in antes)
        entraram = sum(r["classificacao"] == "risco critico" for r in base if r["id_aluno"] not in crit_antes)
        return {"ciclo_anterior": ciclo - 1, "criticos_antes": len(antes), "sairam": sairam, "entraram": entraram}

    # ---- acompanhamento / prioridade ------------------------------------------------------------
    def e_coordenacao():
        return g.usuario.perfil in PERFIS_REGISTRAM

    def aluno_no_escopo(id_aluno):
        """Só devolve o aluno se ele está dentro do escopo de quem pede (senão None -> 404)."""
        todos, _ = visao(dict(predicao.PESOS_PADRAO))
        return next((r for r in todos if r["id_aluno"] == id_aluno), None)

    def resumo_acomp(ids):
        """{id_aluno: dict} para as fitas da lista. Professor recebe só rótulos genéricos."""
        ultimo = acomp.ultimo_por_aluno(DB_ACOMPANHAMENTO_PATH, ids)
        saida = {}
        if e_coordenacao():
            prio = acomp.prioridades(DB_ACOMPANHAMENTO_PATH, ids)
            for i in ids:
                u, p = ultimo.get(i), prio.get(i, [])
                saida[i] = {"estado": u["estado"] if u else None,
                            "rotulo": acomp.ESTADOS[u["estado"]] if u else None,
                            "quando": u["criado_em"] if u else None,
                            "prioridade": len(p),
                            "prioridade_rotulo": ("Prioridade" + (f" ({len(p)})" if len(p) > 1 else "")) if p else None}
        else:
            minhas = acomp.sinalizado_por(DB_ACOMPANHAMENTO_PATH, ids, g.usuario.login)
            for i in ids:
                u = ultimo.get(i)
                saida[i] = {"estado": ("em_andamento" if u["estado"] == "em_andamento" else "acompanhado") if u else None,
                            "rotulo": ROTULO_PROFESSOR[u["estado"]] if u else None, "quando": None,
                            "prioridade": int(i in minhas),
                            "prioridade_rotulo": "Sinalizado por você" if i in minhas else None}
        return saida

    # páginas e API 
    @app.get("/")
    @login_obrigatorio()
    def index():
        return send_from_directory(os.path.join(app.root_path, "templates"), "index.html")

    @app.get("/api/me")
    @login_obrigatorio(api=True)
    def api_me():
        u, e = g.usuario, g.escopo
        return jsonify(nome=u.nome, login=u.login, perfil=u.perfil,
                       perfil_rotulo=ROTULO_PERFIL.get(u.perfil, u.perfil),
                       escopo=e.descricao, professor=e.e_professor,
                       financeiro=e.ve_financeiro, csrf=csrf_token(),
                       email=u.email, email_ativo=correio.configurado(),
                       ciclos=predicao.N_CICLOS, ciclo_padrao=predicao.CICLO_PADRAO,
                       modelo=predicao.info_modelo())

    # ---- calibração dos pesos por ML (só a conta admin) ----------------------------------------
    # O cálculo leva ~10 s, então roda numa thread e o painel consulta o andamento. A proposta fica na
    # memória do servidor: "aplicar" grava EXATAMENTE a que o admin viu, sem recalcular.
    calib = {"estado": "ocioso", "inicio": None, "fim": None, "proposta": None, "erro": None, "params": None}
    calib_lock = threading.Lock()          # protege o dicionário acima e serializa aplicar/reverter

    def so_admin():
        if g.usuario.perfil != "admin":
            return jsonify(erro="sem_permissao", mensagem="Só a conta de administração calibra o modelo."), 403
        return None

    def estado_atual():
        c = predicao.CALIBRACAO or {}
        return {"pesos": dict(predicao.PESOS_PADRAO),
                "formula": {"tipo": "mistura" if predicao.MISTURA_BETA is not None else "max",
                            "beta": predicao.MISTURA_BETA},
                "faixas": {"atencao": predicao.LIM_ATENCAO, "critico": predicao.LIM_CRITICO},
                "dados": c.get("dados"), "gerado_em": str(c.get("gerado_em", ""))[:10] or None,
                "aplicado_por": c.get("aplicado_por")}

    def resumo_proposta(pr):
        v = pr["validacao"]
        cands = [{"nome": n, "auc": x["geral"]["auc"], "ap": x["geral"]["ap"],
                  "recall_topo": x["geral"]["recall_topo"], "brier": x["geral"]["brier"],
                  "auc_ciclos": [x["por_ciclo"][c]["auc"] for c in sorted(x["por_ciclo"])]}
                 for n, x in v.items()]
        reg = pr["registro"]
        return {"observacoes": pr["observacoes"], "alunos": pr["alunos"], "taxa_reprovacao": pr["taxa_reprovacao"],
                "candidatos": cands, "melhor": pr["melhor"], "ganho_ap": pr["ganho_ap"], "ganho_min": pr["ganho_min"],
                "promove": pr["promove"],
                "proposto": None if reg is None else {"pesos": reg["pesos"], "formula": reg["formula"],
                                                      "faixas": reg["faixas"], "dados": reg["dados"]}}

    def estado_calibracao():
        with calib_lock:
            return {"estado": calib["estado"], "erro": calib["erro"], "params": calib["params"],
                    "resultado": resumo_proposta(calib["proposta"]) if calib["proposta"] else None,
                    "atual": estado_atual(), "modelo": predicao.info_modelo()}

    def rodar_calibracao(params):
        try:
            from predicao import calibrar          # import tardio: numpy/scikit-learn só são exigidos aqui
        except ImportError:
            with calib_lock:
                calib.update(estado="erro", fim=time.time(), proposta=None,
                             erro="Faltam as bibliotecas de ML no servidor: pip install numpy scipy scikit-learn")
            return
        try:
            proposta = calibrar.calcular_proposta(DB_DADOS_PATH, **params)
            with calib_lock:
                calib.update(estado="pronto", fim=time.time(), proposta=proposta, erro=None)
        except calibrar.CalibracaoErro as e:
            with calib_lock:
                calib.update(estado="erro", fim=time.time(), proposta=None, erro=str(e))
        except Exception:
            import traceback
            traceback.print_exc()
            with calib_lock:
                calib.update(estado="erro", fim=time.time(), proposta=None,
                             erro="Falha inesperada ao calibrar. Veja o log do servidor.")

    @app.get("/api/calibracao")
    @login_obrigatorio(api=True)
    def api_calibracao():
        negado = so_admin()
        return negado or jsonify(estado_calibracao())

    @app.post("/api/calibracao/simular")
    @login_obrigatorio(api=True)
    def api_calibracao_simular():
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        negado = so_admin()
        if negado:
            return negado
        corpo = request.get_json(silent=True) or {}
        try:
            at = float(corpo.get("corte_atencao", 0.40))
            cr = float(corpo.get("corte_critico", 0.66))
        except (TypeError, ValueError):
            return jsonify(erro="parametro", mensagem="Os cortes precisam ser números."), 400
        if not (0.05 <= at < cr <= 0.95):
            return jsonify(erro="parametro", mensagem="Use 5% ≤ atenção < crítico ≤ 95%."), 400
        rotulo = "".join(ch for ch in str(corpo.get("rotulo_dados") or "") if ch.isprintable()).strip()[:80]
        params = {"corte_atencao": at, "corte_critico": cr, "rotulo_dados": rotulo or "sintetico (prototipo)"}
        with calib_lock:
            if calib["estado"] == "rodando":
                return jsonify(erro="ocupado", mensagem="Já há uma calibração em andamento."), 409
            calib.update(estado="rodando", inicio=time.time(), fim=None, proposta=None, erro=None, params=params)
        threading.Thread(target=rodar_calibracao, args=(params,), daemon=True).start()
        return jsonify(estado="rodando"), 202

    @app.post("/api/calibracao/aplicar")
    @login_obrigatorio(api=True)
    def api_calibracao_aplicar():
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        negado = so_admin()
        if negado:
            return negado
        with calib_lock:
            pr = calib["proposta"] if calib["estado"] == "pronto" else None
            if pr is None or pr["registro"] is None:
                return jsonify(erro="nada_para_aplicar",
                               mensagem="Não há proposta com ganho para aplicar. Rode a simulação."), 409
            from predicao import calibrar
            reg = dict(pr["registro"])
            reg["aplicado_por"] = g.usuario.login
            reg["aplicado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            calibrar.gravar_registro(reg)
            info = predicao.recarregar_calibracao()
            calib.update(estado="ocioso", proposta=None, erro=None, fim=time.time())
        print(f"[calibracao] {g.usuario.login} aplicou os pesos calibrados (método {reg['metodo']}).")
        return jsonify(modelo=info, atual=estado_atual())

    @app.post("/api/calibracao/reverter")
    @login_obrigatorio(api=True)
    def api_calibracao_reverter():
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        negado = so_admin()
        if negado:
            return negado
        with calib_lock:
            if calib["estado"] == "rodando":
                return jsonify(erro="ocupado", mensagem="Aguarde a calibração em andamento terminar."), 409
            arq = predicao.ARQ_CALIBRACAO
            if os.path.exists(arq):
                os.replace(arq, str(arq) + ".anterior")      # guarda para poder desfazer
            info = predicao.recarregar_calibracao()
            calib.update(estado="ocioso", proposta=None, erro=None)
        print(f"[calibracao] {g.usuario.login} voltou aos pesos provisórios.")
        return jsonify(modelo=info, atual=estado_atual())

    @app.get("/api/filtros")
    @login_obrigatorio(api=True)
    def api_filtros():
        e = g.escopo
        cursos, materias = predicao.filtros_visiveis(DB_DADOS_PATH, e.cursos_ou_none, e.codigo_docente)
        return jsonify(cursos=cursos, materias=materias)

    @app.get("/api/risco")
    @login_obrigatorio(api=True)
    def api_risco():
        pesos, financeiro, base, itens = selecionar()
        pagina_pedida = request.args.get("pagina", 1, type=int)
        paginas = max(-(-len(itens) // POR_PAGINA), 1)
        pagina = min(max(pagina_pedida, 1), paginas)
        ini = (pagina - 1) * POR_PAGINA
        contagem = {rot: 0 for _, rot, _ in predicao.FAIXAS}
        for r in base:
            contagem[r["classificacao"]] += 1
        turmas = predicao.obter_dados(DB_DADOS_PATH).turmas
        pagina_itens = [predicao.serializar(r, turmas) for r in itens[ini:ini + POR_PAGINA]]
        ids = [r["id_aluno"] for r in pagina_itens]
        fitas, evol = resumo_acomp(ids), evolucao(pesos, ids, ciclo_pedido())
        for r in pagina_itens:
            r["acomp"] = fitas[r["id_aluno"]]
            r["evolucao"] = evol[r["id_aluno"]]
            r["tendencia"] = tendencia(evol[r["id_aluno"]])
        return jsonify(
            total=len(base), contagem=contagem, ciclo=ciclo_pedido(),
            pesos=predicao.pesos_efetivos(pesos, financeiro),
            visao={"financeiro": financeiro},
            pagina=pagina, paginas=paginas, inicio=ini,
            itens=pagina_itens,
            kpis=predicao.calcular_kpis(base, financeiro),
            evolucao=kpi_evolucao(pesos, base, ciclo_pedido()),
        )

    @app.get("/api/agrupado")
    @login_obrigatorio(api=True)
    def api_agrupado():
        modo = "professor" if request.args.get("modo") == "professor" else "materia"
        curso = request.args.get("curso", "")
        pesos = predicao.ler_pesos(request.args.get("pesos"))
        todos, _ = visao(pesos)
        base = [r for r in todos if not curso or r["curso"] == curso]
        total, linhas = predicao.agrupar(DB_DADOS_PATH, base, modo)
        return jsonify(modo=modo, total=total, itens=linhas)

    @app.get("/api/indicadores")
    @login_obrigatorio(api=True)
    def api_indicadores():
        """Estatística descritiva, histograma e dispersão frequência x nota da MESMA seleção da tabela
        (já dentro do escopo do usuário; o filtro de classificação não entra, para o gráfico mostrar o todo)."""
        return jsonify(predicao.calcular_indicadores(selecionar()[2]))

    @app.get("/api/risco.csv")
    @login_obrigatorio(api=True)
    def api_csv():
        buf = io.StringIO()
        predicao.escrever_csv(selecionar()[3], buf)
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=simpa_risco.csv"})

    @app.post("/api/relatorio")
    @login_obrigatorio(api=True)
    def api_relatorio():
        """Gera o relatório conversacional (Ollama) sobre a MESMA seleção do CSV: já filtrada pelo
        escopo do usuário. O front manda os filtros na query string e o token CSRF no header."""
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        pesos, financeiro, base, itens = selecionar()
        if not itens:
            return jsonify(erro="Não há alunos nessa seleção para gerar o relatório."), 400
        if not _ia_ocupada.acquire(blocking=False):
            return jsonify(erro="Já há um relatório sendo gerado. Aguarde alguns segundos."), 429
        try:
            _, grupos = predicao.agrupar(DB_DADOS_PATH, itens, "materia", limite=relatorio_ia.TOP_MATERIAS)
            filtros = [f"ciclo {ciclo_pedido()} de {predicao.N_CICLOS} do semestre (dados até o fim desse ciclo)"]
            if request.args.get("curso"):
                filtros.append("curso " + request.args["curso"].replace("_", " "))
            if request.args.get("classificacao"):
                filtros.append("classificação " + request.args["classificacao"])
            if request.args.get("q"):
                filtros.append("busca por nome")
            resumo = relatorio_ia.montar_resumo(
                itens, predicao.calcular_kpis(itens, financeiro), financeiro, grupos,
                g.escopo.descricao, filtros)
            try:
                texto = relatorio_ia.gerar_relatorio(resumo)
            except relatorio_ia.IAIndisponivel as e:
                return jsonify(erro=str(e)), 503
            rid = _guardar_relatorio(g.usuario.id_usuario, "Relatório de risco acadêmico",
                                     f"{g.escopo.descricao} · {'; '.join(filtros)}", texto)
            return jsonify(relatorio=texto, modelo=relatorio_ia.OLLAMA_MODELO, total=len(itens), id=rid)
        finally:
            _ia_ocupada.release()

    @app.post("/api/relatorio/aluno")
    @login_obrigatorio(api=True)
    def api_relatorio_aluno():
        """Relatório individual. O aluno é procurado SÓ dentro do escopo do usuário: fora dele, 404
        (mesma resposta de um id que não existe, para não revelar que o aluno existe)."""
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        id_aluno = request.args.get("id", type=int)
        pesos = predicao.ler_pesos(request.args.get("pesos"))
        todos, _ = visao(pesos)
        r = next((x for x in todos if x["id_aluno"] == id_aluno), None) if id_aluno is not None else None
        if r is None:
            return jsonify(erro="Aluno não encontrado."), 404
        if not _ia_ocupada.acquire(blocking=False):
            return jsonify(erro="Já há um relatório sendo gerado. Aguarde alguns segundos."), 429
        try:
            turmas = predicao.obter_dados(DB_DADOS_PATH).turmas
            aluno = predicao.serializar(r, turmas)
            hist = ([{"rotulo": h["rotulo"], "criado_em": h["criado_em"], "ciclo": h["ciclo"]} for h in
                     [{**x, "rotulo": acomp.ESTADOS[x["estado"]]} for x in acomp.historico(DB_ACOMPANHAMENTO_PATH, id_aluno)]]
                    if e_coordenacao() else None)       # só estados; a observação livre nunca vai para a IA
            resumo = relatorio_ia.montar_resumo_aluno(
                aluno, g.escopo.descricao, ciclo_pedido(), predicao.N_CICLOS,
                evolucao(pesos, [id_aluno], ciclo_pedido())[id_aluno], hist)
            try:
                texto = relatorio_ia.gerar_relatorio_aluno(resumo)
            except relatorio_ia.IAIndisponivel as e:
                return jsonify(erro=str(e)), 503
            rid = _guardar_relatorio(
                g.usuario.id_usuario, f"Relatório individual: {aluno['nome']}",
                f"{aluno['curso_nome'].replace('_', ' ')}, {aluno['periodo']}º período · ciclo {ciclo_pedido()} de {predicao.N_CICLOS}",
                texto)
            return jsonify(relatorio=texto, modelo=relatorio_ia.OLLAMA_MODELO, id=rid,
                           titulo=f"Relatório de {aluno['nome']}")
        finally:
            _ia_ocupada.release()

    @app.post("/api/relatorio/email")
    @login_obrigatorio(api=True)
    def api_relatorio_email():
        """Envia por e-mail um relatório que ESTE usuário gerou. Corpo JSON: {id, email}."""
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        corpo = request.get_json(silent=True) or {}
        rel = _achar_relatorio(str(corpo.get("id", "")), g.usuario.id_usuario)
        if rel is None:
            return jsonify(erro="Esse relatório expirou. Gere o relatório de novo para enviá-lo."), 404
        destino = str(corpo.get("email") or g.usuario.email or "").strip()
        if not correio.email_valido(destino):
            return jsonify(erro="Informe um e-mail válido."), 400
        if not _limite_envio(g.usuario.id_usuario):
            return jsonify(erro="Muitos envios seguidos. Aguarde um minuto e tente de novo."), 429
        # O usuário pode ter editado o texto antes de enviar. Continua exigindo um relatório gerado por
        # ele (id) e limita o tamanho; o e-mail avisa no rodapé que o texto foi editado.
        texto, revisado_por = rel["texto"], None
        editado = corpo.get("texto")
        if isinstance(editado, str) and editado.strip():
            editado = editado.strip()
            if len(editado) > TEXTO_EMAIL_MAX:
                return jsonify(erro=f"O texto passa de {TEXTO_EMAIL_MAX:,} caracteres.".replace(",", ".")), 400
            if editado != rel["texto"].strip():
                texto, revisado_por = editado, g.usuario.nome
        try:
            correio.enviar_relatorio(destino, rel["titulo"], rel["subtitulo"], texto, revisado_por)
        except correio.EnvioIndisponivel as e:
            return jsonify(erro=str(e)), 503
        if destino != g.usuario.email:      # lembra o endereço para o próximo envio
            conn = abrir_acesso(DB_ACESSO_PATH)
            try:
                salvar_email(conn, g.usuario.id_usuario, destino)
            finally:
                conn.close()
        return jsonify(ok=True, email=destino)

    @app.get("/api/aluno/<int:id_aluno>/acompanhamento")
    @login_obrigatorio(api=True)
    def api_acompanhamento(id_aluno):
        """Coordenação: histórico completo (com autor) e quem sinalizou. Professor: só a fita genérica."""
        if aluno_no_escopo(id_aluno) is None:
            return jsonify(erro="Aluno não encontrado."), 404
        fita = resumo_acomp([id_aluno])[id_aluno]
        if not e_coordenacao():
            return jsonify(pode_registrar=False, pode_sinalizar=True, fita=fita, sinalizado=bool(fita["prioridade"]))
        hist = [{"estado": h["estado"], "rotulo": acomp.ESTADOS[h["estado"]], "ciclo": h["ciclo"],
                 "observacao": h["observacao"], "autor": h["autor_nome"],
                 "autor_perfil": ROTULO_PERFIL.get(h["autor_perfil"], h["autor_perfil"]), "criado_em": h["criado_em"]}
                for h in acomp.historico(DB_ACOMPANHAMENTO_PATH, id_aluno)]
        prio = acomp.prioridades(DB_ACOMPANHAMENTO_PATH, [id_aluno]).get(id_aluno, [])
        return jsonify(pode_registrar=True, pode_sinalizar=False, fita=fita, historico=hist,
                       prioridades=[{"autor": p["autor_nome"], "criado_em": p["criado_em"]} for p in prio],
                       obs_max=acomp.OBS_MAX)

    @app.post("/api/aluno/<int:id_aluno>/acompanhamento")
    @login_obrigatorio(api=True)
    def api_registrar_acompanhamento(id_aluno):
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        if not e_coordenacao():
            return jsonify(erro="Seu perfil não registra acompanhamento."), 403
        if aluno_no_escopo(id_aluno) is None:
            return jsonify(erro="Aluno não encontrado."), 404
        corpo = request.get_json(silent=True) or {}
        estado, obs = corpo.get("estado"), corpo.get("observacao") or ""
        if estado not in acomp.ESTADOS:
            return jsonify(erro="Escolha o estado do acompanhamento."), 400
        if not isinstance(obs, str) or len(obs) > acomp.OBS_MAX:
            return jsonify(erro=f"A observação passa de {acomp.OBS_MAX} caracteres."), 400
        acomp.registrar(DB_ACOMPANHAMENTO_PATH, id_aluno, ciclo_pedido(), estado, obs,
                        {"login": g.usuario.login, "nome": g.usuario.nome, "perfil": g.usuario.perfil})
        return jsonify(ok=True)

    @app.post("/api/aluno/<int:id_aluno>/prioridade")
    @login_obrigatorio(api=True)
    def api_prioridade(id_aluno):
        """O professor marca/desmarca prioridade de um aluno das turmas dele. Corpo JSON: {ativa: bool}."""
        if not csrf_ok():
            return jsonify(erro="csrf"), 400
        if not g.escopo.e_professor:
            return jsonify(erro="Só o professor sinaliza prioridade."), 403
        if aluno_no_escopo(id_aluno) is None:
            return jsonify(erro="Aluno não encontrado."), 404
        if (request.get_json(silent=True) or {}).get("ativa"):
            acomp.sinalizar(DB_ACOMPANHAMENTO_PATH, id_aluno, g.usuario.login, g.usuario.nome)
        else:
            acomp.remover_sinalizacao(DB_ACOMPANHAMENTO_PATH, id_aluno, g.usuario.login)
        return jsonify(ok=True, fita=resumo_acomp([id_aluno])[id_aluno])

    return app


def main():
    for rotulo, caminho in (("dados.db", DB_DADOS_PATH), ("acesso.db", DB_ACESSO_PATH)):
        if not os.path.exists(caminho):
            raise SystemExit(f"{rotulo} não encontrado em '{caminho}'. "
                             f"Rode antes: python -m dados_prototipo.gerar_simpa_db")
    app = criar_app()
    print("Carregando dados (só na primeira vez)...")
    predicao.obter_resultados(DB_DADOS_PATH, dict(predicao.PESOS_PADRAO), predicao.CICLO_PADRAO)   # aquece o cache
    port = int(os.environ.get("SIMPA_PORT", 5000))
    print(f"SIMPA em http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port, debug=True, threaded=True)


if __name__ == "__main__":
    main()
