"""Relatório conversacional do SIMPA via Ollama (IA local).

Fluxo: o servidor já tem a lista de alunos filtrada pelo escopo do usuário (a mesma que vira o
CSV). Este módulo transforma essa lista num RESUMO compacto (totais, médias, piores matérias e os
alunos mais críticos), manda para o Ollama e devolve o texto pronto para exibir.

Por que resumo e não o CSV inteiro: um CSV com milhares de linhas estoura o contexto de modelos
locais (e deixa a resposta lenta). Os números gerais são calculados aqui, em Python (a IA não
faz conta), e ela só interpreta e escreve. Eu Luan particularmente odeio que LLM processe dados, interpretar sim processar não..

Variáveis de ambiente:
    SIMPA_OLLAMA_URL      padrão http://127.0.0.1:11434
    SIMPA_OLLAMA_MODEL    padrão llama3.1   (qualquer modelo que você tenha: ollama list)
    SIMPA_OLLAMA_TIMEOUT  segundos de espera pela resposta (padrão 180)

Antes, uma vez:  ollama pull llama3.1   (e deixe o Ollama rodando, da de fazer o codigo iniciar o ollama. Mas sinceramente muita preguiça)
"""
import os

import requests

from predicao import simpa_predicao as _sp


def _br(v):
    return f"{v:.2f}".replace(".", ",")

OLLAMA_URL = os.environ.get("SIMPA_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODELO = os.environ.get("SIMPA_OLLAMA_MODEL", "gemma3:4b")
OLLAMA_TIMEOUT = int(os.environ.get("SIMPA_OLLAMA_TIMEOUT", "180"))

TOP_ALUNOS = 15       # quantos alunos críticos vão detalhados para a IA
TOP_MATERIAS = 5      # quantas matérias com maior taxa de risco

SISTEMA = (
    "Você é um analista pedagógico que escreve para coordenadores e professores de uma "
    "universidade brasileira. Escreva em português do Brasil, em tom conversacional e claro, "
    "como se estivesse explicando para um colega. Use SOMENTE os dados fornecidos; não invente "
    "números, nomes ou causas. As 'hipóteses de causa' vêm de uma heurística numérica, então "
    "trate-as como hipóteses, nunca como certeza. Não use markdown (sem #, *, listas com "
    "hífen ou negrito): escreva parágrafos curtos separados por linha em branco. A reprovação "
    "ocorre com frequência abaixo de 75% ou média abaixo de 6 em qualquer disciplina; o sistema "
    "prevê isso durante o semestre, então priorize quem ainda dá tempo de salvar."
)


class IAIndisponivel(Exception):
    """Ollama fora do ar, modelo ausente ou resposta inválida. A mensagem é segura para o usuário."""


def _pct(v):
    return "n/d" if v is None else f"{v * 100:.0f}%"


def montar_resumo(resultados, kpis, financeiro, grupos_materia, escopo, filtros):
    """Texto compacto com tudo que a IA precisa. `resultados` já vem filtrado pelo escopo."""
    cont = {}
    for r in resultados:
        cont[r["classificacao"]] = cont.get(r["classificacao"], 0) + 1
    media = kpis.get("media_geral")

    linhas = [f"ESCOPO DO USUÁRIO: {escopo}"]
    if filtros:
        linhas.append("FILTROS APLICADOS: " + "; ".join(filtros))
    linhas += [
        "",
        f"TOTAL DE ALUNOS ANALISADOS: {len(resultados)}",
        f"- risco crítico (score >= {_br(_sp.LIM_CRITICO)}): {cont.get('risco critico', 0)}",
        f"- ponto de atenção ({_br(_sp.LIM_ATENCAO)} até abaixo de {_br(_sp.LIM_CRITICO)}): {cont.get('ponto de atencao', 0)}",
        f"- regular: {cont.get('regular', 0)}",
        "",
        "INDICADORES GERAIS:",
        f"- média geral de notas: {media if media is not None else 'n/d'}",
        f"- frequência média: {_pct(kpis.get('frequencia_media'))}",
        f"- proporção em risco crítico de reprovar: {_pct(kpis.get('taxa_evasao_proxy'))}",
        f"- proporção com 50% ou mais de chance de reprovar: {_pct(kpis.get('taxa_reprovacao_prevista'))}",
        f"- alunos que já reprovaram em alguma disciplina (sem volta): {kpis.get('reprovacao_certa', 0)}",
    ]
    if financeiro:   # professor não recebe dado financeiro: nem a IA pode ver
        linhas.append(f"- inadimplência média: {_pct(kpis.get('taxa_inadimplencia'))}")

    if grupos_materia:
        linhas += ["", f"MATÉRIAS COM MAIOR PROPORÇÃO DE ALUNOS EM RISCO (top {TOP_MATERIAS}):"]
        for g in grupos_materia[:TOP_MATERIAS]:
            linhas.append(
                f"- {g['disciplina']} ({g['curso_nome'].replace('_', ' ')}), prof. {g['docente']}: "
                f"{g['alunos']} alunos, média {g['media'] if g['media'] is not None else 'n/d'}, "
                f"frequência {_pct(g['frequencia'])}, {g['criticos']} críticos, "
                f"{g['em_risco']} em risco")

    piores = sorted((r for r in resultados if r["classificacao"] != "regular"),
                    key=lambda r: -r["score"])[:TOP_ALUNOS]
    if piores:
        linhas += ["", f"ALUNOS MAIS PREOCUPANTES (top {len(piores)} por score):"]
        for r in piores:
            linhas.append(
                f"- {r['nome']} | {r['curso'].replace('_', ' ')}, {r['periodo']}º período | "
                f"score {r['score']:.2f} ({r['classificacao']}, {r['prob_reprovacao'] * 100:.0f}% de chance de reprovar"
            f"{', já reprovado' if r['reprovacao_certa'] else ''}) | principal fator: "
                f"{r['motivo_principal']} | hipótese: {r['diagnostico'] or 'sem hipótese'}")
    return "\n".join(linhas)


def montar_prompt(resumo):
    return (
        "Com base nos dados abaixo, escreva um relatório conversacional para quem acompanha "
        "esses alunos. Estrutura sugerida, em parágrafos corridos: (1) um panorama geral da "
        "situação; (2) os pontos que mais chamam atenção, citando matérias e alunos pelo nome "
        "quando fizer sentido; (3) padrões que se repetem entre os alunos em risco; "
        "(4) três ou quatro sugestões práticas de ação. Termine lembrando, em uma frase, que as "
        "causas são hipóteses a confirmar conversando com os alunos. "
        "Tamanho: no máximo umas 350 palavras.\n\n=== DADOS ===\n" + resumo
    )


def _chamar_ollama(sistema, prompt):
    """Envia system+prompt ao Ollama e devolve o texto. Levanta IAIndisponivel com mensagem amigável."""
    corpo = {
        "model": OLLAMA_MODELO,
        "stream": False,
        "options": {"temperature": 0.3, "num_ctx": 8192},
        "messages": [
            {"role": "system", "content": sistema},
            {"role": "user", "content": prompt},
        ],
    }
    try:
        resp = requests.post(f"{OLLAMA_URL}/api/chat", json=corpo, timeout=OLLAMA_TIMEOUT)
    except requests.ConnectionError:
        raise IAIndisponivel("Não consegui falar com o Ollama. Confira se ele está rodando "
                             "(comando: ollama serve).")
    except requests.Timeout:
        raise IAIndisponivel("O Ollama demorou demais para responder. Tente de novo ou use um "
                             "modelo menor.")
    if resp.status_code == 404:
        raise IAIndisponivel(f"O modelo '{OLLAMA_MODELO}' não está instalado no Ollama "
                             f"(comando: ollama pull {OLLAMA_MODELO}).")
    if not resp.ok:
        raise IAIndisponivel(f"O Ollama respondeu com erro (HTTP {resp.status_code}).")
    try:
        texto = resp.json()["message"]["content"].strip()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise IAIndisponivel("Resposta inesperada do Ollama.")
    if not texto:
        raise IAIndisponivel("O Ollama devolveu uma resposta vazia. Tente de novo.")
    return texto


def gerar_relatorio(resumo):
    """Relatório geral (turma/curso/instituição) a partir do resumo montado em montar_resumo."""
    return _chamar_ollama(SISTEMA, montar_prompt(resumo))


# ---------------------------------------------------------------------------------------------
# Relatório INDIVIDUAL (um aluno). Mesma regra de ouro: os números vêm prontos do Python; a IA só
# interpreta e escreve. Só entra aqui o que o usuário logado já pode ver (professor não recebe
# fatores financeiros porque o resultado dele nem os contém).
# ---------------------------------------------------------------------------------------------
def montar_resumo_aluno(r, escopo, ciclo, n_ciclos, evolucao=None, acompanhamento=None):
    """`r` é o resultado serializado do aluno (predicao.serializar) já dentro do escopo.
    `evolucao`: [{ciclo, score, classificacao}] até o ciclo atual. `acompanhamento`: [{rotulo, criado_em, ciclo}]
    só com os ESTADOS (nunca a observação livre) e só para quem pode ver o histórico."""
    linhas = [
        f"ESCOPO DO USUÁRIO: {escopo}",
        f"MOMENTO DO SEMESTRE: ciclo {ciclo} de {n_ciclos} (dados até o fim desse ciclo)",
        "",
        f"ALUNO: {r['nome']}",
        f"CURSO: {r['curso_nome'].replace('_', ' ')}, {r['periodo']}º período",
        f"SCORE DE RISCO: {r['score']:.2f} ({r['classificacao']})",
        f"CHANCE DE REPROVAR EM ALGUMA DISCIPLINA: {r['prob_reprovacao'] * 100:.0f}%"
        + (" (já reprovado em alguma disciplina, sem volta)" if r["reprovacao_certa"] else ""),
        f"MÉDIA GERAL DE NOTAS: {r['nota_media'] if r['nota_media'] is not None else 'n/d'}",
        f"PRINCIPAL FATOR: {r['motivo_principal']}",
        f"HIPÓTESE DE CAUSA (heurística): {r['diagnostico'] or 'sem hipótese'}",
        "",
        "FATORES DO SCORE (peso x valor):",
    ]
    for f in r["fatores"]:
        if f["peso"] > 0:
            linhas.append(f"- {f['fator'].replace('_', ' ')}: peso {f['peso']:.2f}, valor {f['valor']:.2f} | {f['motivo']}")
    if evolucao and len(evolucao) > 1:
        linhas += ["", "EVOLUÇÃO DO SCORE POR CICLO (maior = pior): " + " -> ".join(
            f"ciclo {p['ciclo']}: {p['score']:.2f} ({p['classificacao']})" for p in evolucao)]
    if acompanhamento:
        linhas += ["", "ACOMPANHAMENTO JÁ REGISTRADO PELA COORDENAÇÃO (do mais recente ao mais antigo):"]
        linhas += [f"- {h['criado_em'][:10]}, ciclo {h['ciclo']}: {h['rotulo']}" for h in acompanhamento[:5]]
    if r["alertas"]:
        linhas += ["", "DISCIPLINAS EM RISCO DE REPROVAR:"]
        for a in r["alertas"]:
            linhas.append(f"- {a['disciplina']}: {a['prob'] * 100:.0f}% de chance"
                          f"{' (já consumado)' if a['consumada'] else ''} | {a['detalhe']}")
    if r["materias"]:
        linhas += ["", "DESEMPENHO POR DISCIPLINA:"]
        for m in r["materias"]:
            freq = f"{100 * m['presencas'] / m['total']:.0f}%" if m["total"] else "n/d"
            media = f"{m['media']:.1f}" if m["media"] is not None else "n/d"
            linhas.append(f"- {m['disciplina']} (prof. {m['docente']}): média {media}, frequência {freq}")
    return "\n".join(linhas)


def montar_prompt_aluno(resumo):
    return (
        "Com base nos dados abaixo, escreva um relatório individual sobre este aluno para quem o "
        "acompanha (coordenador ou professor). Em parágrafos corridos: (1) a situação atual do "
        "aluno em uma visão geral; (2) o que mais pesa no risco, citando disciplinas com seus "
        "números; (3) o que ainda dá tempo de fazer, em duas ou três ações práticas (por exemplo "
        "o que conversar com o aluno e em qual disciplina focar). Se houver evolução por ciclo, comente se a situação está melhorando ou piorando; se houver acompanhamento já registrado, leve isso em conta e não sugira recomeçar do zero. Se o aluno já estiver reprovado "
        "em alguma disciplina, diga isso com clareza e foque no que ainda pode ser salvo. Termine "
        "lembrando, em uma frase, que a causa é uma hipótese a confirmar conversando com o aluno. "
        "Tamanho: no máximo umas 250 palavras.\n\n=== DADOS ===\n" + resumo
    )


def gerar_relatorio_aluno(resumo):
    return _chamar_ollama(SISTEMA, montar_prompt_aluno(resumo))
