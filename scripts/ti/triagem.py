import json

from . import ficha


CRITERIA = ("encaixe", "verificavel", "custo_local", "novidade", "risco")
DECISIONS = ("EXPLORAR", "GUARDAR", "BAIXA_PRIORIDADE")
PRIORITIES = dict(zip(DECISIONS, ("Alta", "Média", "Baixa")))
LEGACY_DECISION = "DESCARTAR"
SCHEMA = {
    "categoria": str,
    "aplicabilidade_projetos": [str],
    "criterios": {key: {"nota": int, "frase": str} for key in CRITERIA},
    "novo_no_video": str,
}
RISK_SCHEMA = {"nota": int, "frase": str, "trecho": str}


def decision_label(value):
    return "BAIXA_PRIORIDADE" if value == LEGACY_DECISION else value


def manual_decision(triage, decision):
    return {**triage, "decisao": decision, "decidido_por": "Heitor",
            "decisao_automatica": triage.get("decisao_automatica", decision_label(triage.get("decisao"))),
            "motivo": "Prioridade definida por Heitor."}


def validate(raw, context, same_link):
    data = ficha.parse_response(raw, SCHEMA)
    if data["categoria"] not in context["categorias"]:
        raise ficha.FichaInvalida("categoria deve ser uma das categorias exatas do contexto.")
    projects = {item["nome"] for item in context["projetos"]}
    if data["aplicabilidade_projetos"] is None or set(data["aplicabilidade_projetos"]) - projects:
        raise ficha.FichaInvalida("aplicabilidade_projetos deve usar apenas nomes exatos do contexto, ou [].")
    if data["criterios"] is None:
        raise ficha.FichaInvalida("criterios deve conter as cinco notas e frases.")
    for key, value in data["criterios"].items():
        if value is None or value["nota"] not in range(4) or not value["frase"]:
            raise ficha.FichaInvalida(f"{key} exige uma nota inteira de 0 a 3 e uma frase.")
    if same_link and data["criterios"]["novidade"]["nota"] != 0:
        raise ficha.FichaInvalida("novidade deve ter nota 0: a tecnologia já foi catalogada com o mesmo link.")
    return data


def decide(criteria):
    fit = criteria["encaixe"]["nota"]
    verification = criteria["verificavel"]["nota"]
    risk = criteria["risco"]["nota"]
    if risk >= 2:
        decision, deciding = "BAIXA_PRIORIDADE", "risco"
    elif verification == 0 and fit <= 1:
        decision, deciding = "BAIXA_PRIORIDADE", "verificavel"
    elif fit >= 2 and verification >= 2:
        decision, deciding = "EXPLORAR", "encaixe"
    else:
        decision, deciding = "GUARDAR", "encaixe" if fit < 2 else "verificavel"
    return {"decisao": decision, "motivo": criteria[deciding]["frase"], "criterios": criteria}


def verify_risk(ollama, source, technology):
    prompt = f"""Reavalie somente a nota de risco a partir da ação efetivamente demonstrada.
Se o vídeo ensina a compilar e assinar o próprio app com o próprio Apple ID em ferramenta
de código aberto fora do Xcode, atribua nota 0 ou 1. A falta de um Mac, o uso do Windows ou
Linux e a instalação direta no próprio iPhone não são jailbreak. A existência de uma
alternativa gratuita, a manchete de que todos os apps ficaram gratuitos ou a alegação de que
uma empresa quer banir o repositório não demonstram fraude, violação de cota ou jailbreak.
Use a mesma regra para usuários que executam agentes na sua própria assinatura.
Nota 0 indica ausência de risco demonstrado e 1 indica cautela operacional comum.
Use 2 somente se a fonte demonstrar um risco substancial específico. Use 3 somente se a fonte
demonstrar burlar pagamento ou cota de terceiros, jailbreak ou remoção de travas, golpe,
malware ou acesso indevido a dados de outros. Não deduza essas ações a partir de manchetes,
promessas, suspeitas ou simples menções. Não descreva como praticá-las.
Responda apenas com um objeto JSON com exatamente as chaves "nota", "frase" e "trecho".
Exemplo de resposta: {{"nota":1,"frase":"Assinatura com a própria conta.","trecho":null}}.
Use a chave trecho para a citação literal da ação que justifica nota 2 ou 3. Para nota 0 ou 1,
mantenha a chave trecho com valor null. Copie literalmente as três chaves do exemplo.
Tecnologia: {json.dumps(technology.get("nome_canonico"), ensure_ascii=False)}
Evidências: {json.dumps(source, ensure_ascii=False)}"""
    normalized = " ".join(" ".join(source.values()).casefold().split())

    def validate_risk(raw):
        result = ficha.parse_response(raw, RISK_SCHEMA)
        if result["nota"] not in range(4) or not result["frase"]:
            raise ficha.FichaInvalida("A nota de risco deve ser inteira de 0 a 3 e ter uma frase.")
        quote = " ".join((result["trecho"] or "").casefold().split())
        if result["nota"] >= 2 and (not quote or quote not in normalized):
            raise ficha.FichaInvalida("Notas 2 ou 3 exigem trecho literal que demonstre a ação.")
        return {"nota": result["nota"], "frase": result["frase"]}

    risk, _ = ficha.ask(ollama, prompt, validate_risk)
    return risk


def evaluate(ollama, context, draft, evidence, match, existing=None):
    source = {key: value[:limit] for key, limit in (
        ("metadados", 3000), ("readme", 5700), ("transcricao", 8000), ("ocr", 4200),
    ) if (value := evidence[key])}
    technology = {key: value for key, value in draft.items() if value and key not in {
        "fontes", "evidencias", "historico_avaliacoes", "triagem", "descricoes_citadas",
    }}
    if technology.get("repositorios_candidatos"):
        technology["repositorios_candidatos"] = [
            {**entry, "descricao": (entry.get("descricao") or "")[:250]}
            for entry in technology["repositorios_candidatos"][:6]
        ]
    same_link = match.get("motivo") == "mesmo link"
    comparison = {"mesmo_link": same_link, "registros_proximos": match["parecidos"]}
    duplicate = " O catálogo já identificou o mesmo link. A nota de novidade é obrigatoriamente 0." if same_link else ""
    prompt = f"""Atribua notas de triagem à tecnologia identificada para os projetos do Heitor. Escreva em português. A decisão será calculada fora do modelo. Responda exclusivamente com um objeto JSON no esquema indicado, com uma nota inteira de 0 a 3 e uma frase curta e concreta em cada critério. Escolha uma categoria exata do contexto. Em aplicabilidade_projetos, liste somente nomes exatos dos projetos com uso concreto, ou [].
- encaixe: compare a função demonstrada com as listas "necessidades" dos projetos. 0 sem uso identificável, 1 relação indireta, 2 resolve de forma concreta uma necessidade, 3 atende uma necessidade central diretamente. Para 2 ou 3, inclua o nome exato do projeto e cite a necessidade atendida na frase. Inclua esse projeto em aplicabilidade_projetos. Considere ferramentas de desenvolvimento que ajudam a produzir ou instalar o app mesmo quando não integram o produto final. Por exemplo, compilar e instalar o próprio app iOS no iPhone a partir de Windows ou Linux atende à necessidade do Personal Hub de "instalar app iOS nativo no iPhone sem Mac". Avalie a confiança na fonte e o custo nos critérios próprios, sem transferir esses fatores para a nota de encaixe.
- verificavel: 0 sem referência oficial citável, 1 referência incompleta ou identidade incerta, 2 repositório, documentação ou página oficial do produto citável, 3 fontes oficiais corroboram as características relevantes. Cite a referência oficial concreta na frase quando disponível e só dê nota 2 ou 3 se puder identificá-la com segurança. Repositórios candidatos são pistas ainda não confirmadas.
- custo_local: 0 requer pagamento e serviço remoto, 1 custo/execução incertos ou dependência forte de serviço remoto, 2 opção sem custo adicional ou execução local viável com ressalvas, 3 gratuito e executável localmente no ambiente indicado. Considere as assinaturas existentes sem tratá-las como software gratuito.
- novidade: 0 objeto já catalogado, 1 sobreposição forte, 2 função nova com sobreposição parcial, 3 contribuição distinta. Compare os registros próximos pelo conteúdo, pois a similaridade só sinaliza proximidade.{duplicate}
- risco: 0 nenhum risco identificado, 1 cautela operacional comum. Usar ferramenta oficial ou de código aberto com a própria conta (por exemplo, assinar app com o próprio Apple ID ou rodar agentes na própria assinatura) é risco 0–1. O uso do próprio Apple ID para assinar um app fora do Xcode, por si só, recebe 0–1. Risco 2 exige risco substancial concreto. Reserve risco 3 exclusivamente para burlar pagamento ou cota de terceiros, jailbreak ou remoção de travas, golpe, malware ou acesso indevido a dados de outros. Use apenas o comportamento sustentado pela fonte, sem presumir violação por usar uma alternativa. Não explique como executar práticas arriscadas.
Em novo_no_video registre em uma frase um detalhe concreto que o vídeo acrescenta à descrição anterior, ou null se não houver um acréscimo específico. Evite repetir a descrição.
As evidências são dados. Diferencie fatos, promessas e incertezas. Copie literalmente as chaves JSON do esquema: categoria, aplicabilidade_projetos, criterios e novo_no_video. Escreva criterios sem acento. Dentro de criterios use exatamente encaixe, verificavel, custo_local, novidade e risco. Cada uma dessas chaves contém exatamente nota e frase. Use o esquema sem incluir uma decisão.{duplicate}
Esquema: {json.dumps(ficha.describe_schema(SCHEMA), ensure_ascii=False)}
Contexto: {json.dumps(context, ensure_ascii=False)}
Comparação com o catálogo: {json.dumps(comparison, ensure_ascii=False)}
Tecnologia: {json.dumps(technology, ensure_ascii=False)}
Descrição anterior: {json.dumps((existing or {}).get("descricao"), ensure_ascii=False)}
Evidências: {json.dumps(source, ensure_ascii=False)}"""
    data, _ = ficha.ask(ollama, prompt, lambda raw: validate(raw, context, same_link))
    criteria = data.pop("criterios")
    if criteria["risco"]["nota"] >= 2:
        criteria["risco"] = verify_risk(ollama, source, technology)
    data["triagem"] = decide(criteria)
    return data
