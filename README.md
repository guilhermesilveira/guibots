# GuiBots

GuiBots gerencia bots persistentes na sua máquina. Cada bot tem uma responsabilidade, um objetivo, instruções, projetos autorizados e uma frequência de heartbeat. O serviço roda em segundo plano e registra no SQLite as rondas, a fila, as threads do Codex, os resultados e as decisões pendentes.

## Começar

Requer Python 3.11+ em macOS ou Linux e um executável `codex` autenticado que ofereça `codex app-server` e perfis de permissões. O fluxo foi exercitado no macOS com o Codex local `0.169.0-alpha.11.1` e login ChatGPT. Indique o caminho do executável com `GUIBOTS_CODEX_BIN` se o terminal não encontrar o Codex.

Na raiz deste repositório, execute:

```sh
codex login status
python3 -m guibots bot put examples/bot-demo.json
python3 -m guibots start
python3 -m guibots bot unpause demo
python3 -m guibots rounds --bot demo
```

O perfil de exemplo começa pausado. Depois de ativá-lo, aguarde o primeiro heartbeat. Uma ronda `empty` tem `run_id` nulo e ocorre sem iniciar o App Server ou chamar um modelo.

Para enfileirar um trabalho já definido:

```sh
python3 -m guibots task enqueue demo catalogo \
  'Confira quais linhas de catalogo.csv estão sem categoria e registre os IDs.' \
  --key revisao-catalogo-001
```

Use `--triage` quando o gatilho precisar de uma decisão do bot. O Codex pode concluir a triagem, formular uma pergunta ou delegar uma tarefa ao mesmo projeto. Uma delegação cria um novo item na fila e usa outra thread de trabalho.

```sh
python3 -m guibots task enqueue demo catalogo \
  'Inspecione o catálogo. Se vir uma lacuna, delegue a confirmação da linha e peça a decisão de categoria.' \
  --triage --key triagem-catalogo-001
```

`--key` é opcional. Reutilize a mesma chave e os mesmos dados quando reenviar um gatilho para o mesmo bot. Alterar os dados de uma chave existente retorna erro.

## Acompanhar e responder

```sh
python3 -m guibots status
python3 -m guibots bot list
python3 -m guibots rounds --bot demo
python3 -m guibots tasks --bot demo
python3 -m guibots runs --bot demo
python3 -m guibots decisions
python3 -m guibots task show ID_DA_TAREFA
python3 -m guibots task resume ID_DA_TAREFA 'Escolho a categoria ornamental.'
```

`task show` mostra o diretório, o ID da thread, os turnos, os resultados e as delegações. `task resume` enfileira a resposta e, quando há uma thread gravada, continua nela com um novo turno. Cada execução mantém um registro próprio. Para abrir a thread local interativamente, use `codex resume ID_DA_THREAD` a partir do projeto quando o GuiBots já tiver concluído o turno. Envie as respostas operacionais via `task resume` para que apareçam no histórico do GuiBots.

## Adicionar ou pausar bots

Crie um JSON por bot usando [bot-demo.json](examples/bot-demo.json) como modelo. Defina o `id`, `name`, `responsibility`, `goal`, `instructions`, `heartbeat_seconds`, `state` e o mapa `projects`. Cada projeto define um `path` absoluto ou relativo ao JSON e um `access` de `read-only` ou `workspace-write`. Os valores padrão são `paused` para o bot e `read-only` para cada projeto. Guarde perfis reais fora deste repositório ou na pasta local ignorada `.guibots/`.

```sh
python3 -m guibots bot put /caminho/para/bot.json
python3 -m guibots bot unpause ID_DO_BOT
python3 -m guibots bot wake ID_DO_BOT
python3 -m guibots bot pause ID_DO_BOT
```

Reimporte o mesmo ID para atualizar o perfil. A importação aplica o estado declarado no JSON. Pausar bloqueia novas reservas e permite que uma execução já reservada seja acompanhada até o fim. `wake` adianta a próxima ronda de um bot ativo. O contexto inclui o perfil e até cinco resumos recentes do mesmo bot e projeto. A própria thread guarda o histórico das retomadas daquela tarefa.

## Operar o serviço

`start` inicia um processo em segundo plano que continua em execução quando o chat ou o terminal fecha, enquanto o computador estiver ligado e acordado. `stop` solicita a parada e encerra o App Server local. Se houver um turno em curso, a próxima inicialização confere o histórico para recuperar o desfecho. Durante o desenvolvimento, `serve` roda no terminal e aceita Ctrl+C. O processo é iniciado manualmente após um reboot.

```sh
python3 -m guibots start
python3 -m guibots status
python3 -m guibots stop
```

Por padrão o banco fica em `.guibots/state.sqlite3` e o log em `.guibots/state.sqlite3.log`. Use `GUIBOTS_DB` ou `--db` antes do subcomando para escolher outro banco. Use o mesmo caminho para todos os comandos de um serviço. SQLite e os logs são locais. Os modelos e a sessão do Codex usam a conta autenticada no executável local.

## Como a recuperação funciona

- A ronda registra a reserva em uma transação SQLite. O serviço aceita uma execução por bot de cada vez e evita concorrência entre diretórios de trabalho iguais ou aninhados no mesmo banco.
- O GuiBots grava o ID retornado por `thread/start` antes de enviar qualquer trabalho. A execução e seu identificador de envio também ficam gravados antes de `turn/start`.
- Depois de um reinício, uma execução com envio iniciado é conciliada pelo ID do turno ou pelo marcador de execução no histórico da thread. Se o desfecho continuar ambíguo, a fila de decisões mostra `uncertain`. Confira a thread e os efeitos no projeto antes de optar por uma retomada.
- O resultado da triagem e o trabalho delegado são registrados na mesma transação. Uma nova ronda pode despachar o trabalho assim que o bot e o projeto estiverem disponíveis.
- O App Server confirma um perfil que limita o acesso do shell ao diretório autorizado e às ferramentas mínimas do sistema, com rede desativada. O GuiBots desativa Apps, plugins, MCP configurados, hooks e busca web no processo de trabalho. A triagem usa leitura, mesmo em projeto que autoriza escrita.

## Escolhas do primeiro recorte

A identidade persistente, os gatilhos, a delegação e a fila de decisões vêm do desenho do Devin Bots. Aqui o gatilho é a entrada local idempotente na fila e o contexto fica no perfil e nos resultados persistidos. [Anúncio do Devin Bots](https://devin.ai/blog/introducing-devin-bots) · [Devin Bots](https://devin.ai/bots)

O oh-my-symphony usa um tracker, um registro de leases em SQLite e threads Codex via App Server. O GuiBots usa uma fila local por bot e executa no diretório explicitamente cadastrado, com serialização de projetos sobrepostos. [Arquitetura do oh-my-symphony](https://github.com/cskwork/oh-my-symphony#how-it-works) · [Backend Codex](https://github.com/cskwork/oh-my-symphony/blob/main/src/symphony/backends/codex.py)

O SDK oficial oferece sessões e retomada. Escolhi o App Server local via stdio para usar diretamente o executável que já está autenticado e observar separadamente a criação da thread, o envio e a leitura dos turnos. O cliente usa a biblioteca padrão do Python. [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) · [Codex App Server](https://learn.chatgpt.com/docs/app-server) · [Perfis de permissões](https://learn.chatgpt.com/docs/permissions)

## Verificar

```sh
python3 -m unittest discover -s tests -v
python3 tests/live_demo.py
```

O segundo comando usa o Codex autenticado e cria um banco separado em `.guibots/`. Ele verifica a ronda vazia, uma triagem e seu trabalho em threads distintas, a decisão pendente, quatro envios concorrentes com a mesma chave, o reinício sem novo despacho e a resposta na mesma thread. O teste encerra o serviço e deixa o perfil de demonstração pausado.
