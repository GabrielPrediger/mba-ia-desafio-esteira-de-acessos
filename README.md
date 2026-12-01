# Acesso na medida: a esteira de acessos da Nimbus

Agente e workflow em Google ADK que transformam um pedido de RH em texto
livre — admissão ou desligamento — nos acessos previstos pela política da
empresa, provisionados em paralelo nos quatro sistemas simulados, com
aprovação humana para o que é sensível e trilha de auditoria persistente.

## Arquitetura

O workflow é um único grafo (`agente/workflow.py`, objeto
`esteira_de_acessos`), construído com `google.adk.workflow.Workflow`. Ele
tem dois caminhos — admissão e desligamento —, que se separam logo depois
da validação e nunca se cruzam de novo:

```
START
  └─ extrator_pedido (LlmAgent)
       └─ registrar_pedido
            └─ validar_e_rotear ──────────────┐
                                                │
      ┌─────────────────[admissao]─────────────┘──────[desligamento]──────┐
      │                                                                    │
calcular_acessos                                              calcular_acessos_a_revogar
      │                                                                    │
      ├──► provisionar_email    ─┐                                        ├──► revogar_email    ─┐
      ├──► provisionar_github   ─┤                                        ├──► revogar_github   ─┤
      ├──► provisionar_chat     ─┼─► join_normais                         ├──► revogar_chat     ─┼─► join_revogacao
      └──► provisionar_nuvem    ─┘        │                                └──► revogar_nuvem    ─┘        │
                                            │                                                              │
                                 registrar_criados_normais                                       concluir_desligamento
                                            │
                                  verificar_sensiveis
                                   [pular]  │  [aprovado]
                                     │      ├──► provisionar_github_sensivel ─┐
                                     │      └──► provisionar_nuvem_sensivel  ─┼─► join_sensiveis
                                     │                                            │
                                     │                               registrar_criados_sensiveis
                                     └──────────────┬─────────────────────────────┘
                                                     ▼
                                            concluir_admissao
```

### Cada nó, e por que ele existe

**`extrator_pedido`** (`LlmAgent`, `mode="single_turn"`, `output_schema=PedidoExtraido`
— `agente/workflow.py:78`) é o único lugar do projeto onde o modelo decide
alguma coisa: ler o texto do RH e extrair tipo, pessoa, time, cargo e
nível — só o que o texto diz, sem completar o que não foi dito (a
instrução do agente proíbe isso explicitamente). A partir daqui, nenhum
nó seguinte chama o modelo para decidir nada; a única outra chamada de
modelo possível no projeto inteiro seria zero, porque até a releitura da
resposta do RH a uma pergunta pendente é feita em código (veja
`agente/interpretar_resposta.py`) — uma escolha deliberada para gastar o
mínimo de cota possível, já que o enunciado avisa que o plano gratuito do
Google AI Studio tem limite diário curto.

**`registrar_pedido`** (`agente/workflow.py:102`) grava o pedido extraído
em `ctx.state["pedido"]` antes de qualquer outra coisa. Existe como nó
separado, e não como um *plugin* ou *hook*, por causa de uma pegadinha do
ADK que o próprio enunciado aponta nas dicas finais: a saída de um agente
não chega a um plugin como saída de nó, então uma trilha de auditoria
montada só por hooks nunca veria o pedido que o agente acabou de
extrair. Gravando em um nó de função comum, a trilha sempre tem o pedido
completo.

**`validar_e_rotear`** (`agente/workflow.py:135`, `rerun_on_resume=True`)
é o nó mais longo do projeto: consulta o diretório pelo MCP (nunca lendo
`dados/diretorio.json`), decide se falta algum dado ou se o que foi dito
não existe, e nesses casos devolve um `RequestInput` em vez de um valor —
o que interrompe só este ramo do workflow (Regra 5). Ele roda de novo, do
zero, toda vez que o RH responde (`rerun_on_resume=True` + leitura de
`ctx.resume_inputs`), porque uma resposta pode resolver um campo e ainda
deixar outro pendente, ou substituir um valor inválido por outro também
inválido — exatamente o caso que o fluxo do avaliador exercita (time
"Jurídico" não existe, pergunta de novo). Ao final, ele marca
`ctx.route = "admissao"` ou `"desligamento"`, e é essa marca que o grafo
usa para rotear.

**`calcular_acessos`** / **`calcular_acessos_a_revogar`** chamam
`agente/politica.py`, puro código sem nenhuma chamada de modelo — a
Garantia 1, detalhada abaixo.

**Os quatro `provisionar_*`** (Garantia 4) são nós de função comuns, cada
um com seu próprio `retry_config`, ligados ao nó anterior por uma aresta
de "leque" (`(calcular_acessos, (provisionar_email, provisionar_github,
provisionar_chat, provisionar_nuvem))`, `agente/workflow.py:511`) — o ADK
cria uma tarefa `asyncio` para cada um desses quatro nós e as executa
concorrentemente de verdade (não é só uma licença de leitura: o próprio
laço do `Workflow` espera a primeira tarefa concluir entre as quatro,
processa, e continua escalonando as demais — ver
`google/adk/workflow/_workflow.py`, método `_run_loop`). Cada nó só
devolve sua própria lista de resultados; nenhum deles escreve em
`ctx.state` diretamente.

**`join_normais`** é um `JoinNode` (Garantia 4): por definição
(`_requires_all_predecessors = True`) ele só dispara depois que os quatro
nós de provisionamento terminam, e agrega os resultados num dicionário
`{nome_do_nó: [...]}`. É só depois dessa junção — ou seja, depois que o
provisionamento realmente aconteceu, não apenas foi agendado — que
**`registrar_criados_normais`** grava tudo em `ctx.state["acessos"]` e na
trilha. Rodar a gravação de estado só depois do join, num nó que executa
uma única vez, elimina de propósito qualquer necessidade de lidar com
escrita concorrente em `ctx.state`: não existe round de dados compartilhados
disputado por dois nós ao mesmo tempo em lugar nenhum deste projeto.

**`verificar_sensiveis`** (`agente/workflow.py:341`, também
`rerun_on_resume=True`) é a Garantia 2: se não há nada sensível, roteia
direto para `concluir_admissao` (rota `"pular"`); se há, monta a pendência
de aprovação (identificando o gestor do time, lido do diretório) e
interrompe com `RequestInput`, sem bloquear os ramos que já terminaram —
os acessos não sensíveis já foram criados antes desta pausa, porque
`verificar_sensiveis` só roda depois de `join_normais`.

**`provisionar_github_sensivel`** / **`provisionar_nuvem_sensivel`** só
disparam na rota `"aprovado"`, e só existem para os dois sistemas que a
política marca como sensíveis (`times_github` e `papeis_nuvem` — e-mail e
canais nunca são, por regra). **`join_sensiveis`** e
**`registrar_criados_sensiveis`** espelham o par
`join_normais`/`registrar_criados_normais`.

**`concluir_admissao`** / **`concluir_desligamento`** são os dois nós
terminais (sem aresta de saída) — nunca os dois produzem saída na mesma
execução, porque a rota escolhida em `validar_e_rotear` é exclusiva, então
a regra do `Workflow` de "no máximo uma saída terminal por execução" nunca
é violada.

### Decisões de projeto que não vêm das aulas

O enunciado avisa que ramo paralelo, junção e política de repetição não
aparecem nos projetos do curso — só nas aulas — e que isso é pesquisa.
Três decisões vieram dessa pesquisa, direto no código-fonte do ADK (não há
documentação oficial sobre elas):

1. **Paralelismo de verdade, não só leques declarativos.** O grafo (leque
   + `JoinNode`) é o jeito "oficial" de declarar ramos paralelos, mas
   quem garante que eles rodam ao mesmo tempo é o laço de execução do
   `Workflow` (`_run_loop`, em `google/adk/workflow/_workflow.py`): ele
   escalona todas as tarefas prontas e usa `asyncio.wait(...,
   return_when=FIRST_COMPLETED)` para seguir em frente assim que a
   primeira termina, sem esperar as outras em fila. Foi essa leitura do
   código-fonte que confirmou que o desenho do grafo bastava — sem
   precisar de nenhum truque adicional para forçar concorrência.

2. **O cliente MCP precisa abrir uma sessão por chamada, não manter uma
   persistente.** A primeira versão deste projeto mantinha uma única
   sessão MCP viva, aberta uma vez na subida da API. Um teste de ponta a
   ponta revelou o motivo de isso ser uma limitação real do framework: o
   `Runner` do ADK roda cada nó do workflow numa `asyncio.Task` própria, e
   o transporte `streamable-http` do pacote `mcp` usa um *cancel scope* do
   `anyio` que só pode ser fechado na mesma tarefa em que foi aberto —
   chamar uma ferramenta a partir de uma tarefa diferente da que abriu a
   sessão quebra com `RuntimeError: Attempted to exit cancel scope in a
   different task`. A solução, documentada em
   `agente/diretorio_mcp_client.py`, é abrir e fechar uma sessão por
   chamada (`_chamar`, linha 75): o custo de um handshake a mais por
   consulta é desprezível perto do volume de chamadas do fluxo.

3. **Um cliente que responde a uma pausa pendente manda uma
   `FunctionResponse` com o mesmo id do `interrupt_id`.** A API
   (`agente/app.py`) usa `create_request_input_response` — uma função
   **não documentada e não reexportada publicamente**, encontrada em
   `google/adk/workflow/utils/_workflow_hitl_utils.py` — para montar a
   mensagem de retomada: um `types.Content` cujo `Part` é uma
   `FunctionResponse` com `id=pendencia_id`. É assim que o `Runner`
   encontra a invocação original e decide se o nó deve rodar de novo
   (`rerun_on_resume=True`) ou se a resposta vira a própria saída do nó.

## Garantias

Cada garantia abaixo aponta o arquivo e o trecho que a implementam, e por
que o resultado não depende de nenhuma decisão do modelo.

### Garantia 1 — quem decide acesso é a política

`agente/politica.py:54` (`calcular_acessos_totais`) soma os três blocos de
`dados/politica.json` — `todos` + `por_time[time]` + `por_nivel[nivel]` —
em código puro, sem nenhum argumento vindo do modelo: `time` e `nivel` só
chegam aqui depois de validados contra o diretório em `validar_e_rotear`.
`agente/politica.py:79` (`separar_sensiveis`) separa o resultado em
sensível/não sensível só olhando o bloco `sensiveis` da própria política.
Essas funções são determinísticas por construção — mesma entrada, mesma
saída, sempre — e são puro Python, dataclasses e dict; nenhuma delas
importa nada de `nimbus/` (a lógica equivalente de referência,
`nimbus/estado.py::calcular_acessos`, foi só consultada para conferir o
comportamento esperado, nunca importada). O teste manual deste projeto
(veja a seção de testes, abaixo) confere, para seis perfis diferentes,
que o conjunto de acessos criados bate exatamente com o que a política
prevê.

### Garantia 2 — nada sensível sem o gestor

`agente/workflow.py:341` (`verificar_sensiveis`) só dispara o
`RequestInput` de aprovação quando `acessos_sensiveis_planejados` (vindo
só de `calcular_acessos`, nunca do modelo) tem algo dentro; o payload da
pendência inclui o gestor do time, lido do diretório
(`ctx.state["time_info"]["gestor"]`, ele mesmo obtido só por MCP). Como
`verificar_sensiveis` só roda depois de `join_normais` (que só dispara
quando os quatro provisionamentos normais já terminaram de verdade), os
acessos não sensíveis sempre existem antes da pausa — nunca depois.

A sobrevivência a um reinício da API não é um mecanismo escrito à mão: é
consequência de usar `SqliteSessionService` (`agente/app.py:54`), que
grava cada evento da sessão — inclusive o `RequestInput` pendente — num
arquivo (`var/sessoes.db`). Reiniciar o processo cria um novo
`SqliteSessionService` apontando para o mesmo arquivo; quando o `Runner`
recebe a resposta, ele reconstrói o estado do nó interrompido a partir
dos eventos persistidos (`Workflow._scan_child_events`, no código-fonte do
ADK) e continua dali. O teste manual reproduz exatamente isso: abre um
`SqliteSessionService`/`Runner` novos, apontando para o mesmo arquivo, no
meio de um pedido pendente, e confirma que a pendência aparece idêntica.

O `409` de resposta duplicada (`agente/app.py:204`, rota
`/pedidos/{id}/respostas`) vem de `_pendencia_aberta` (`agente/app.py:94`),
que varre os eventos da sessão respeitando a ordem deles: cada chamada de
pergunta reabre o id, a resposta que vem depois fecha; responder nesse
mesmo id de novo, depois que ele já foi fechado, não acha pendência
nenhuma — daí o 409.

### Garantia 3 — cada acesso acontece uma vez só

Cada um dos quatro sistemas tem seu próprio jeito de não duplicar, em
`agente/sistemas_client.py`:

- **E-mail** (`criar_conta_email`): `409` numa tentativa de criação é
  tratado como sucesso (a conta já existe, que era o objetivo), nunca como
  erro a repetir.
- **GitHub** (`adicionar_membro_github`): o `PUT` é idempotente por
  natureza — chamar de novo não muda o resultado —, então uma retentativa
  simples (via `_com_retentativas`, que trata os status `503`/`504` como
  transitórios — `agente/sistemas_client.py:44`) resolve sozinha.
- **Chat** (`adicionar_membro_chat`, linha 165): toda chamada carrega um
  `Idempotency-Key` estável, derivado do pedido, do canal e da pessoa
  (`_chave_idempotencia_chat`). O servidor simulado grava a primeira
  resposta sob essa chave e devolve a mesma resposta em qualquer repetição
  — mesmo que a primeira tentativa tenha gravado o efeito e ainda assim
  respondido erro (modo `grava_e_falha`), porque a chave já foi gravada
  antes do erro ser devolvido.
- **Nuvem** (`atribuir_papel_nuvem`, linha 198): não existe chave de
  idempotência nenhuma nesse sistema, então o código verifica
  (`_papel_ja_atribuido`, linha 192) se a atribuição já existe antes de
  criar, e repete essa verificação antes de cada nova tentativa — inclusive
  depois de um `504` (que pode ter gravado o efeito mesmo respondendo
  erro). Isso fecha exatamente o buraco que o enunciado descreve: a
  tentativa seguinte sempre enxerga o que a anterior já gravou, antes de
  decidir se tenta de novo.

O teste manual configura exatamente o cenário do passo 8 do fluxo do
avaliador (`chat` indisponível 3 vezes, `nuvem` grava e falha 1 vez) e
confere, depois, que nenhuma chamada em `GET /admin/registro` tem efeito
`duplicado`.

### Garantia 4 — os quatro sistemas em paralelo

Coberta em detalhe na seção Arquitetura: o leque
`(calcular_acessos, (provisionar_email, provisionar_github,
provisionar_chat, provisionar_nuvem))` em `agente/workflow.py:511`, somado
ao laço de execução do próprio `Workflow` do ADK (que escalona as quatro
tarefas e segue assim que a primeira termina, sem fila), é quem garante a
concorrência — não um `asyncio.gather` escrito à mão por fora do grafo.
`join_normais` (`agente/workflow.py:320`) é o `JoinNode` que fecha o
leque.

### Garantia 5 — desligamento não deixa sobra

`agente/workflow.py` (ramo de desligamento): `calcular_acessos_a_revogar`
usa `calcular_acessos_totais` (o mesmo código da Garantia 1, sem separar
sensível — no desligamento, tudo sai, inclusive o que é sensível) para
saber quais times, canais e papéis revisar. Os quatro `revogar_*` chamam
`agente/sistemas_client.py`:

- `remover_conta_email` / `remover_membro_github` / `remover_membro_chat`
  chamam as rotas de `DELETE`, que o enunciado descreve como sempre
  idempotentes (`204` mesmo se já não existir, ou sem sobra na segunda
  tentativa).
- `remover_atribuicoes_nuvem` (`agente/sistemas_client.py:234`) não confia
  no cálculo da política para saber quais papéis remover: ele consulta
  `GET /nuvem/papeis?email=...` e apaga **cada atribuição que existir de
  verdade**, uma por uma. Isso cobre o caso em que uma falha anterior
  deixou uma atribuição duplicada — o desligamento ainda assim limpa tudo,
  porque ele olha o estado real, não uma lista calculada.

Como cada chamada de revogação é escopada ao e-mail da pessoa (e o e-mail
vem do diretório, nunca de um cálculo que possa vazar para outra pessoa),
o acesso de qualquer outra pessoa nunca é tocado — o teste manual confirma
isso comparando o estado de duas pessoas diferentes antes e depois de um
desligamento.

### A trilha de auditoria

Cada etapa relevante — pedido extraído, pergunta ao RH, resposta do RH,
pedido validado, acessos calculados, cada lote de provisionamento,
pendência de aprovação, decisão do gestor, conclusão — é acrescentada a
`ctx.state["trilha"]` por `_registrar_trilha` (`agente/workflow.py`), uma
única atribuição síncrona (sem `await` no meio, o que a deixa segura
mesmo quando chamada a partir de um nó que é um entre vários rodando em
paralelo — embora, por desenho, só os nós depois de um `join` escrevam em
`ctx.state`, então essa segurança nunca chega a ser testada por
concorrência de verdade, só por garantia extra). Como todo o resto, essa
trilha mora na sessão do ADK (`SqliteSessionService`), então
`GET /pedidos/{id}/trilha` continua respondendo igual depois de reiniciar
a API.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior, com [uv](https://docs.astral.sh/uv/) instalado.
- Uma chave do [Google AI Studio](https://aistudio.google.com/apikey).

### Variáveis de ambiente

Copie `.env.example` para `.env` e preencha:

```
GOOGLE_API_KEY=            # obrigatória
NIMBUS_MODELO_EXTRACAO=    # opcional — padrão: gemini-2.5-flash
```

O `.env` nunca é versionado (está no `.gitignore`); só o `.env.example`,
sem segredo nenhum, vai para o repositório.

### Instalação

```
uv sync
```

Isso instala tudo, inclusive o `google-adk==2.2.0` fixado em
`pyproject.toml`.

### Subindo os três serviços

Em três terminais separados, a partir da raiz do projeto:

```
uv run nimbus-sistemas      # sistemas simulados em http://localhost:8100
uv run nimbus-diretorio     # diretório da empresa (MCP) em http://localhost:8765/mcp
uv run uvicorn agente.app:app --host 0.0.0.0 --port 8000   # a API da esteira de acessos
```

A API só deve subir depois dos dois serviços da Nimbus, porque ela se
conecta ao diretório e aos sistemas já na inicialização (ver
`agente/app.py`, função `lifespan`).

### Testando rapidamente

```
curl -X POST http://localhost:8100/admin/reset

curl -X POST http://localhost:8000/pedidos \
  -H 'Content-Type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'
```

Uma resposta a uma pendência:

```
curl -X POST http://localhost:8000/pedidos/{pedido_id}/respostas \
  -H 'Content-Type: application/json' \
  -d '{"pendencia_id": "...", "resposta": {"texto": "É do time de Dados"}}'
```

### Sobre o modelo

O plano gratuito do Google AI Studio tem cota diária curta e por modelo —
desenvolver e testar repetidas vezes no mesmo dia e com o mesmo modelo
pode consumir a cota antes de terminar. Vale a pena escolher um modelo
para desenvolver e outro para validar, e medir a latência antes de
decidir (ela varia bastante entre modelos). `NIMBUS_MODELO_EXTRACAO`
troca o modelo sem precisar mexer em código.

### Nota sobre o ambiente de desenvolvimento

Este projeto foi desenvolvido e testado num ambiente de nuvem sem saída
de rede para a API do Gemini — só para os serviços locais da Nimbus. Por
isso, a parte de interpretação do texto livre (o nó `extrator_pedido`)
não pôde ser exercitada de ponta a ponta nesse ambiente, embora o código
e o `output_schema` tenham sido escritos e revisados com cuidado. Em
compensação, **todo o resto do fluxo foi testado de ponta a ponta de
verdade**, contra os serviços reais (`nimbus-sistemas` e
`nimbus-diretorio` no ar), substituindo só o `extrator_pedido` por um
nó de função determinístico equivalente (sem nenhuma chamada de modelo) —
os outros vinte e poucos nós do grafo são exatamente os mesmos que vão
para produção. Esse teste cobriu, com sucesso: admissão limpa sem
pendência; dado faltante seguido de time inválido (pergunta de novo);
aprovação sensível identificando o gestor correto; aprovação sobrevivendo
a um reinício simulado do processo e um `409` na resposta duplicada;
falhas simuladas no chat e na nuvem sem nenhum efeito `duplicado` no
registro; e desligamento sem sobra, inclusive sob falha simulada,
preservando o acesso de outra pessoa. Rodar o fluxo do avaliador por
inteiro, com o Gemini de verdade, é o próximo passo — fora deste
ambiente.
