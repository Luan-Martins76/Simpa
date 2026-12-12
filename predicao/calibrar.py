"""
SIMPA - Calibracao dos pesos do score com aprendizado de maquina (ML).

A ideia
-------
O score do SIMPA e feito de 4 sinais (frequencia, nota, instabilidade, inadimplencia) combinados por
pesos. Hoje esses pesos sao PLACEHOLDERS. Este script aprende pesos melhores a partir do que
realmente aconteceu:

    * ENTRADA : o que o sistema enxergava no fim do ciclo 1 e do ciclo 2 (sinais de cada aluno)
    * ROTULO  : se o aluno reprovou de fato no fim do semestre (ciclo 3, notas fechadas)

So entram alunos AINDA RECUPERAVEIS naquele ciclo (reprovacao ainda nao consumada). Quem ja estava
reprovado de forma certa nao ensina nada ao modelo: o rotulo ja era conhecido (vazamento).

Quatro candidatos competem, todos avaliados por validacao cruzada AGRUPADA POR ALUNO (o mesmo aluno
nunca aparece no treino e no teste ao mesmo tempo):

    padrao     -> os pesos atuais (a referencia a ser batida)
    lr         -> regressao logistica nos 4 sinais; coeficientes negativos viram 0 e o resto e normalizado
    otimizado  -> pesos (soma 1, nunca negativos) que minimizam a perda logistica do score REAL do
                  sistema, mantendo a formula max(soma ponderada, probabilidade de reprovar)
    mistura    -> pesos + troca do max por uma MISTURA: beta * soma ponderada + (1-beta) * prob. de reprovar.
                  Com o max, a probabilidade sempre manda e os pesos quase nao importam; a mistura deixa
                  os sinais e a probabilidade conversarem, e e onde mora o ganho de verdade.

O vencedor so vira o novo padrao se superar o atual em precisao media (AP) por uma margem minima.
Se nao superar, nada e alterado. O resultado vai para predicao/pesos_calibrados.json, que o
simpa_predicao.py le sozinho ao subir (e o painel mostra a tag "ML").

Uso:
    python -m predicao.calibrar                    # calibra e grava o JSON se houver ganho
    python -m predicao.calibrar --dry-run          # so mostra o relatorio, nao grava
    python -m predicao.calibrar --forcar           # grava o melhor candidato mesmo sem ganho
    python -m predicao.calibrar --rotulo-dados "semestre 2026.1 (reais)"   # com dados de verdade

IMPORTANTE: com dados sinteticos (protótipo) o modelo apenas reaprende como o gerador cria os
alunos. Serve para provar que o pipeline funciona, nao para decidir pesos. A calibracao que vale
roda com 1 ou 2 semestres reais fechados.

Para voltar aos pesos placeholder sem apagar nada: SIMPA_PESOS_PLACEHOLDER=1 python app.py
"""
import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.model_selection import GroupKFold

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

from predicao import simpa_predicao as sp  # noqa: E402

# (nome do fator em r["fatores"], chave do peso) na ordem do vetor de pesos
SINAIS = [
    ("frequencia_invertida", "w1_frequencia_invertida"),
    ("queda_desempenho", "w2_queda_desempenho"),
    ("desvio_padrao", "w3_desvio_padrao"),
    ("inadimplencia", "w4_inadimplencia"),
]
CHAVES = [c for _, c in SINAIS]
FRACAO_TOPO = 0.15          # "recall no top 15%": dos que reprovam, quantos estao entre os 15% de maior score
GANHO_MIN_AP = 0.005        # ganho minimo de precisao media (AP) para trocar os pesos
SEMENTE = 7


class CalibracaoErro(Exception):
    """Falha esperada da calibracao (poucos dados, conta que nao bate...). A mensagem e para o usuario."""


# ----------------------------------------------------------------------------------------------
# Dados: o que o sistema enxergava em cada ciclo x o que aconteceu no fim
# ----------------------------------------------------------------------------------------------
def coletar(db_path):
    """Monta as matrizes de treino. Cada linha = um aluno visto em um ciclo (1 ou 2)."""
    base = dict(sp.PESOS_ORIGINAIS)
    final = {r["id_aluno"]: int(r["reprovacao_certa"]) for r in sp.obter_resultados(db_path, base, sp.N_CICLOS)}
    ids, ciclos, V, M, P, S, Y = [], [], [], [], [], [], []
    for ciclo in range(1, sp.N_CICLOS):
        for r in sp.obter_resultados(db_path, base, ciclo):
            if r["reprovacao_certa"]:              # ja consumada: rotulo conhecido, nao ensina nada
                continue
            f = {x["fator"]: x for x in r["fatores"]}
            ids.append(r["id_aluno"])
            ciclos.append(ciclo)
            V.append([f[n]["valor"] for n, _ in SINAIS])
            M.append([f[n]["peso"] > 0 for n, _ in SINAIS])   # sinal presente (com dado) neste ciclo
            P.append(r["prob_reprovacao"])
            S.append(r["score"])
            Y.append(final[r["id_aluno"]])
    return {
        "id": np.array(ids), "ciclo": np.array(ciclos), "V": np.array(V, float),
        "M": np.array(M, bool), "P": np.array(P, float), "S": np.array(S, float), "y": np.array(Y, int),
    }


def score_com_pesos(V, M, P, w, beta=None):
    """Reproduz EXATAMENTE a conta de calcular_risco_aluno: pesos renormalizados so entre os sinais
    com dado. beta=None -> score = max(soma ponderada, prob. de reprovar) (formula original);
    beta=x -> score = x * soma ponderada + (1 - x) * prob. de reprovar (mistura)."""
    W = M * w
    soma = W.sum(axis=1)
    pond = np.divide((W * V).sum(axis=1), soma, out=np.zeros(len(V)), where=soma > 0)
    if beta is None:
        return np.minimum(np.maximum(pond, P), 1.0)
    return np.clip(beta * pond + (1 - beta) * P, 0.0, 1.0)


# ----------------------------------------------------------------------------------------------
# Candidatos
# ----------------------------------------------------------------------------------------------
def _normalizar(w, piso):
    w = np.maximum(np.asarray(w, float), piso)
    return w / w.sum()


def _pesos_originais():
    return np.array([sp.PESOS_ORIGINAIS[c] for c in CHAVES], float)


def ajustar_padrao(d, idx, piso):
    return _pesos_originais(), None


def ajustar_lr(d, idx, piso):
    m = LogisticRegression(max_iter=2000).fit(d["V"][idx], d["y"][idx])
    w = np.clip(m.coef_[0], 0, None)
    if w.sum() <= 0:
        return ajustar_padrao(d, idx, piso)
    return _normalizar(w, piso), None


def _otimizar(d, idx, piso, misturar, lam=0.05):
    """Pesos na simplex (softmax) + reta de Platt (a, b) [+ beta da mistura], minimizando a perda
    logistica do score real. A penalidade `lam` puxa de leve para os pesos atuais: sem muitos dados,
    nao inventa moda."""
    V, M, P, y = d["V"][idx], d["M"][idx], d["P"][idx], d["y"][idx]
    w0 = _pesos_originais()

    def pesos(theta):
        e = np.exp(theta - theta.max())
        return e / e.sum()

    def desempacotar(par):
        beta = float(expit(par[6])) if misturar else None
        return pesos(par[:4]), beta

    def perda(par):
        w, beta = desempacotar(par)
        p = np.clip(expit(par[4] * score_com_pesos(V, M, P, w, beta) + par[5]), 1e-9, 1 - 1e-9)
        ll = -np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))
        return ll + lam * np.sum((w - w0) ** 2)

    ini = np.concatenate([np.log(w0), [4.0, -2.5], [2.0]])      # beta inicial ~0,88 (ainda perto do max)
    res = minimize(perda, ini, method="L-BFGS-B")
    w, beta = desempacotar(res.x)
    return _normalizar(w, piso), beta


def ajustar_otimizado(d, idx, piso):
    return _otimizar(d, idx, piso, misturar=False)


def ajustar_mistura(d, idx, piso):
    return _otimizar(d, idx, piso, misturar=True)


CANDIDATOS = {"padrao": ajustar_padrao, "lr": ajustar_lr, "otimizado": ajustar_otimizado, "mistura": ajustar_mistura}


def platt(scores, y):
    """Reta que transforma score em probabilidade de verdade (score 0,66 -> ~66% de chance)."""
    m = LogisticRegression(C=1e6, max_iter=1000).fit(scores.reshape(-1, 1), y)
    return float(m.coef_[0][0]), float(m.intercept_[0])


# ----------------------------------------------------------------------------------------------
# Metricas
# ----------------------------------------------------------------------------------------------
def recall_topo(y, s, frac=FRACAO_TOPO):
    k = max(int(len(y) * frac), 1)
    return float(y[np.argsort(-s)[:k]].sum() / max(y.sum(), 1))


def metricas(y, s, p=None):
    out = {"auc": float(roc_auc_score(y, s)), "ap": float(average_precision_score(y, s)),
           "recall_topo": recall_topo(y, s)}
    if p is not None:
        out["brier"] = float(brier_score_loss(y, p))
    return out


def validar(d, piso, folds):
    """Validacao cruzada agrupada por aluno. Devolve metricas fora da amostra de cada candidato."""
    gkf = GroupKFold(n_splits=folds)
    saida = {}
    for nome, ajustar in CANDIDATOS.items():
        s_oof = np.zeros(len(d["y"]))
        p_oof = np.zeros(len(d["y"]))
        for tr, te in gkf.split(d["V"], d["y"], groups=d["id"]):
            w, beta = ajustar(d, tr, piso)
            s_tr = score_com_pesos(d["V"][tr], d["M"][tr], d["P"][tr], w, beta)
            a, b = platt(s_tr, d["y"][tr])
            s_te = score_com_pesos(d["V"][te], d["M"][te], d["P"][te], w, beta)
            s_oof[te], p_oof[te] = s_te, expit(a * s_te + b)
        geral = metricas(d["y"], s_oof, p_oof)
        por_ciclo = {int(c): metricas(d["y"][d["ciclo"] == c], s_oof[d["ciclo"] == c])
                     for c in np.unique(d["ciclo"])}
        saida[nome] = {"geral": geral, "por_ciclo": por_ciclo}
    return saida


# ----------------------------------------------------------------------------------------------
# Execucao
# ----------------------------------------------------------------------------------------------
def conferir_reproducao(d):
    """Trava de seguranca: a conta vetorizada precisa dar o mesmo score que o sistema deu."""
    w, _ = ajustar_padrao(d, None, 0)            # pesos usados na coleta (os originais)
    s = score_com_pesos(d["V"], d["M"], d["P"], w, sp.MISTURA_BETA)   # formula que o sistema esta usando agora
    erro = float(np.abs(s - d["S"]).max())
    if erro > 0.01:
        raise CalibracaoErro(f"A conta do calibrar nao bate com o score do sistema (erro max {erro:.3f}). "
                             "O modelo de score mudou? Ajuste score_com_pesos antes de calibrar.")
    return erro


def calcular_proposta(db_path, folds=5, piso=0.02, ganho_min=GANHO_MIN_AP, forcar=False,
                      corte_atencao=0.40, corte_critico=0.66, rotulo_dados="sintetico (prototipo)"):
    """Roda a calibracao inteira SEM gravar nada e devolve a proposta (dict). E o que a CLI e o botao do
    painel usam. `proposta["registro"]` so existe quando um candidato supera o padrao (ou com `forcar`)."""
    if not (0.0 < corte_atencao < corte_critico < 1.0):
        raise CalibracaoErro("Os cortes precisam respeitar 0 < atencao < critico < 1.")
    np.random.seed(SEMENTE)
    d = coletar(db_path)
    n, n_alunos, pos = len(d["y"]), len(set(d["id"])), float(d["y"].mean()) if len(d["y"]) else 0.0
    if n == 0:
        raise CalibracaoErro("Nao ha observacoes de ciclos 1 e 2 com aluno ainda recuperavel.")
    erro = conferir_reproducao(d)
    if d["y"].sum() < 50 or (d["y"] == 0).sum() < 50:
        raise CalibracaoErro("Poucos exemplos de uma das classes (menos de 50): nao calibra com seguranca.")

    val = validar(d, piso, max(2, min(folds, n_alunos)))
    melhor = max(val, key=lambda k: val[k]["geral"]["ap"])
    ganho = val[melhor]["geral"]["ap"] - val["padrao"]["geral"]["ap"]
    promove = melhor != "padrao" and (ganho >= ganho_min or forcar)
    proposta = {"observacoes": n, "alunos": n_alunos, "taxa_reprovacao": pos, "erro_conferencia": erro,
                "validacao": val, "melhor": melhor, "ganho_ap": float(ganho), "ganho_min": ganho_min,
                "promove": bool(promove), "registro": None}
    if not promove:
        return proposta

    w, beta = CANDIDATOS[melhor](d, np.arange(n), piso)
    a, b = platt(score_com_pesos(d["V"], d["M"], d["P"], w, beta), d["y"])
    if a <= 0:
        raise CalibracaoErro("A curva de calibracao saiu invertida (a <= 0): o score nao separa quem reprova. Nao grava.")
    faixas = {nome: round(float(np.clip((np.log(p / (1 - p)) - b) / a, 0.05, 0.99)), 3)
              for nome, p in (("atencao", corte_atencao), ("critico", corte_critico))}
    pesos = {c: round(float(x), 4) for c, x in zip(CHAVES, w)}
    maior = CHAVES[int(np.argmax(w))]
    pesos[maior] = round(pesos[maior] + round(1 - sum(pesos.values()), 4), 4)       # soma exata 1
    formula = {"tipo": "mistura", "beta": round(float(beta), 4)} if beta is not None else {"tipo": "max"}
    proposta["registro"] = {
        "versao": 1, "origem": "ml", "metodo": melhor,
        "descricao": "Pesos calibrados com validacao cruzada agrupada por aluno; rotulo = reprovacao no fim do semestre.",
        "gerado_em": datetime.now().isoformat(timespec="seconds"),
        "dados": rotulo_dados,
        "pesos": pesos, "formula": formula, "faixas": faixas,
        "platt": {"a": round(a, 4), "b": round(b, 4)},
        "treino": {"observacoes": n, "alunos": n_alunos, "ciclos": list(range(1, sp.N_CICLOS)),
                   "taxa_reprovacao": round(pos, 4), "piso_peso": piso, "folds": folds,
                   "corte_atencao": corte_atencao, "corte_critico": corte_critico},
        "metricas": {"padrao": val["padrao"]["geral"], "escolhido": val[melhor]["geral"],
                     "por_ciclo_padrao": val["padrao"]["por_ciclo"], "por_ciclo_escolhido": val[melhor]["por_ciclo"]},
    }
    return proposta


def gravar_registro(registro, caminho=None):
    """Grava o JSON de forma atomica e guarda o anterior em <arquivo>.anterior (para poder desfazer)."""
    caminho = Path(caminho or sp.ARQ_CALIBRACAO)
    if caminho.exists():
        shutil.copy2(caminho, str(caminho) + ".anterior")
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(registro, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, caminho)
    return caminho


def main():
    ap = argparse.ArgumentParser(description="SIMPA - calibra os pesos do score com ML")
    ap.add_argument("--db", default=sp.DB_PATH_PADRAO, help="Caminho do dados.db")
    ap.add_argument("--saida", default=str(sp.ARQ_CALIBRACAO), help="Onde gravar o JSON de pesos")
    ap.add_argument("--folds", type=int, default=5, help="Dobras da validacao cruzada")
    ap.add_argument("--piso", type=float, default=0.02,
                    help="Peso minimo de cada sinal (evita zerar um sinal por completo). Padrao 0,02")
    ap.add_argument("--ganho-min", type=float, default=GANHO_MIN_AP,
                    help="Ganho minimo de AP para trocar os pesos")
    ap.add_argument("--corte-atencao", type=float, default=0.40,
                    help="Chance REAL de reprovar a partir da qual o aluno e 'ponto de atencao' (padrao 0,40)")
    ap.add_argument("--corte-critico", type=float, default=0.66,
                    help="Chance REAL de reprovar a partir da qual o aluno e 'risco critico' (padrao 0,66)")
    ap.add_argument("--forcar", action="store_true", help="Grava o melhor candidato mesmo sem ganho")
    ap.add_argument("--dry-run", action="store_true", help="So mostra o relatorio, nao grava nada")
    ap.add_argument("--rotulo-dados", default="sintetico (prototipo)",
                    help="Origem dos dados, aparece no painel. Ex.: 'semestre 2026.1 (reais)'")
    args = ap.parse_args()

    try:
        pr = calcular_proposta(args.db, args.folds, args.piso, args.ganho_min, args.forcar,
                               args.corte_atencao, args.corte_critico, args.rotulo_dados)
    except CalibracaoErro as e:
        raise SystemExit(str(e))
    val = pr["validacao"]
    print(f"Dados: {pr['observacoes']} observacoes de {pr['alunos']} alunos (ciclos 1 a {sp.N_CICLOS - 1}); "
          f"{pr['taxa_reprovacao']:.0%} reprovam no fim. Conferencia do score: erro max {pr['erro_conferencia']:.4f}.")
    print(f"\nValidacao cruzada ({args.folds} dobras, agrupada por aluno) - resultados FORA da amostra:\n")
    print(f"{'candidato':<11}{'AUC':>7}{'AP':>7}{'recall top15%':>15}{'Brier':>8}   AUC ciclo 1 / 2")
    for nome, v in val.items():
        g, pc = v["geral"], v["por_ciclo"]
        print(f"{nome:<11}{g['auc']:>7.3f}{g['ap']:>7.3f}{g['recall_topo']:>14.0%}{g['brier']:>9.3f}   "
              + " / ".join(f"{pc[c]['auc']:.3f}" for c in sorted(pc)))
    print(f"\nMelhor: {pr['melhor']} (ganho de AP sobre o padrao: {pr['ganho_ap']:+.3f}; minimo exigido {args.ganho_min}).")
    reg = pr["registro"]
    if reg is None:
        print("Sem ganho suficiente: os pesos atuais continuam valendo. Nada foi gravado.")
        return
    f = reg["formula"]
    print("\nFormula: " + (f"mistura, beta = {f['beta']:.2f} ({f['beta'] * 100:.0f}% sinais, {(1 - f['beta']) * 100:.0f}% probabilidade)"
                          if f["tipo"] == "mistura" else "max(soma ponderada, probabilidade)"))
    print(f"Cortes: atencao a partir de score {reg['faixas']['atencao']:.2f} (~{args.corte_atencao:.0%} de chance real), "
          f"critico a partir de {reg['faixas']['critico']:.2f} (~{args.corte_critico:.0%}).")
    print("Pesos:")
    for c in CHAVES:
        print(f"   {c:<26}{sp.PESOS_ORIGINAIS[c]:.2f}  ->  {reg['pesos'][c]:.2f}")
    if args.dry_run:
        print("\n--dry-run: nada foi gravado.")
        return
    print(f"\nGravado em {gravar_registro(reg, args.saida)}. Reinicie o servidor para aplicar "
          "(ou use o botao de calibracao do painel do admin, que aplica sem reiniciar).")


if __name__ == "__main__":
    main()
