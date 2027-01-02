<p align="center"><img src="static/brand/slotta-logo.svg" alt="Slotta" height="72"></p>

<p align="center"><b>Cada item no lugar certo. Cada passo contado.</b></p>

# Slotta — Gestão e otimização de armazenagem

Sistema web local para gestão física de depósitos, mapa visual do estoque e otimização de armazenagem em bins: escolha das bins de cada endereço (Por endereço e Pool), posição dos produtos pela saída, projeto de filiais novas, planta desenhada, simulador de trajeto e vista 3D. Desenvolvido com FastAPI, Jinja2, SQLite e OR-Tools (CP-SAT).

## 🚀 Como rodar

**Requisitos**: qualquer **Python 3.11 ou superior** (testado em 3.11, 3.12, 3.13 e 3.14). Não é preciso uma versão específica.

**Windows**: dê dois cliques em `start.bat` (ou rode no terminal):
```bash
start.bat
```

**Linux/macOS**:
```bash
./start.sh
```

*Acesse `http://127.0.0.1:8000`. O banco `slotta.db` será criado automaticamente (instalações anteriores à troca do nome continuam usando o `neokioski.db` que já existe).*

O script faz o resto sozinho:
- **Sem `.venv`**: cria o ambiente virtual com o Python mais novo instalado que seja 3.11 ou superior. No Windows procura `py -3` e depois `python`/`python3` do PATH; no Linux/macOS, `python3.X`, `python3` e `python`.
- **`.venv` feita com Python anterior ao 3.11**: recria o ambiente.
- **`requirements.txt` alterado desde a última instalação**: atualiza as dependências. Nas outras vezes inicia direto.
- **Para escolher o Python**: `set NK_PYTHON=C:\caminho\python.exe` (Windows) ou `NK_PYTHON=/caminho/python3.13 ./start.sh`.
- **Para mudar a porta**: `NK_PORT=8080`.

Também funciona sem os scripts, dentro de qualquer ambiente com Python 3.11+:
```bash
python -m pip install -r requirements.txt
python -m uvicorn main:app --port 8000
```

### Banco PostgreSQL (opcional)

O padrão é o SQLite (`slotta.db`), que não precisa de nada instalado. Para usar um PostgreSQL (versão 13 ou superior),
crie um banco vazio e aponte para ele a variável de ambiente `SLOTTA_DB_URL` (o driver `psycopg` já vem no
`requirements.txt`; o `start.sh`/`start.bat` instala):
```bash
createdb -U postgres slotta
SLOTTA_DB_URL=postgresql://usuario:senha@localhost:5432/slotta ./start.sh
```
No Windows (cmd): `set SLOTTA_DB_URL=postgresql://usuario:senha@localhost:5432/slotta` e depois `start.bat`, na mesma
janela. A variável vale só nessa janela; sem ela, o app usa o SQLite. Senha com `@`, `:`, `/` ou `#` precisa ser
codificada na URL (ex.: `@` → `%40`).
- As tabelas são criadas no primeiro uso. Os dados de um `slotta.db` existente **não** são copiados.
- O usuário do banco precisa poder criar a extensão `unaccent` (busca sem acentos) e funções; o app cria as funções
  `nk_fold` e `nk_canon` ao iniciar.
- Resultados iguais aos do SQLite: as otimizações e as telas foram comparadas nos dois bancos com os mesmos dados.
  Diferença conhecida só em letras raras na busca sem acentos (ex.: no PostgreSQL, "ø" e "æ" viram "o" e "ae").
- O desfazer do mapa continua em memória, por processo: rode um único processo do app (sem `--workers`).

### Docker (servidor)

`Dockerfile` + `docker-compose.yml` sobem o app e um PostgreSQL 16:
```bash
cp .env.example .env    # preencha POSTGRES_PASSWORD e SLOTTA_ADMIN_PASSWORD (só letras e números)
docker compose up -d --build
```
- O app fica em `127.0.0.1:8000` do servidor (`SLOTTA_PORT` muda). Publique pelo proxy reverso (Nginx, Traefik…) com
  HTTPS, repassando `X-Forwarded-Proto`, com upload grande liberado (até 200 MB) e timeout longo (≥ 300 s: as
  otimizações podem demorar).
- **Uma réplica e um processo só** (sem `--workers` nem `scale`): desfazer, rodadas do "Aplicar" e jobs ficam na
  memória do processo.
- Dados: volume `pgdata` (banco) e `uploads` (planilhas enviadas, temporárias). Backup:
  `docker compose exec db pg_dump -U slotta slotta > backup.sql`.
- Atualizar: `git pull && docker compose up -d --build`. O banco se ajusta sozinho ao iniciar.
- Sem `SLOTTA_DB_URL` (imagem rodada sozinha), usa SQLite em `/app/data/slotta.db`: monte um volume nessa pasta.

**Produção (VPS própria na Hostinger, com nginx e certbot próprios):**
- **Deploy:** a cada push na branch `develop` (a `main` não dispara deploy), `.github/workflows/deploy.yml` roda os
  testes, monta a imagem e manda para o GHCR. Depois copia o compose e a pasta `deploy/` para `~/slotta` da VPS e
  roda `deploy/deploy.sh`.
- **`docker-compose.prod.yml`:** o app (sem porta no host), o Postgres, o nginx (portas 80/443) e o certbot
  (renovação automática).
- **O `deploy.sh`:**
  - cria o `.env` na primeira vez, com a senha do banco gerada na própria VPS;
  - sobe tudo e emite o certificado Let's Encrypt;
  - instala o site https e agenda o backup diário (`deploy/backup.sh`, 3h, 14 dias em `~/backups/slotta`);
  - se o nginx recusar o site https, tira o arquivo e volta ao estado anterior.
- **Domínio:** a *variable* `SLOTTA_DOMAIN` do GitHub, por exemplo o nome que a Hostinger dá à VPS
  (`srvNNNNNN.hstgr.cloud`) ou um domínio próprio com registro A para o IP da VPS. Sem ela, o deploy usa
  `<ip-da-vps>.sslip.io`, um nome gratuito que aponta para o próprio IP. Em todos os casos o certificado é válido.
- **Pré-requisitos na VPS:** Ubuntu com Docker (Compose ≥ 2.24) e firewall com as portas 22, 80 e 443 abertas.
- **Secrets do repositório:** `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY` e `SLOTTA_ADMIN_PASSWORD` (senha do admin,
  usada só com o banco vazio). *Variables* opcionais: `SLOTTA_DOMAIN` e `LETSENCRYPT_EMAIL`.
- **Rollback:** `SLOTTA_TAG=<sha> docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build`.
- **Deploy recria o processo:** o desfazer, as rodadas do "Aplicar" e os jobs em andamento se perdem. Evite fazer
  deploy durante otimizações.

---

## 🔐 Acesso (login e usuários)

Todas as telas exigem login. No primeiro uso (banco sem usuários) o sistema cria o administrador **`admin`**:

- sem configuração, ele entra com a **senha de instalação** (entregue à parte; no código fica só o hash) e é obrigado
  a definir uma senha nova no primeiro acesso;
- para outra senha inicial, defina a variável `SLOTTA_ADMIN_PASSWORD` antes do primeiro início.

Administradores criam usuários em **menu do usuário → Usuários** (senha provisória, perfil, ativar/desativar). Cada
pessoa troca a própria senha em **Minha conta**.

### Empresas (multiempresa)

Cada **empresa** tem os próprios cadastros e nenhuma vê os da outra: filiais, armazéns, endereços, produtos, saldos,
tipos de bin, estruturas, plantas, projetos, resultados de otimização e configurações. O mesmo código (SKU, filial,
armazém...) pode existir em empresas diferentes.

- **Superadmin** (o `admin` criado no primeiro uso): cria, renomeia e desativa empresas em **menu do usuário →
  Empresas** e dá acesso aos usuários. Ele acessa todas as empresas.
- **Administrador da empresa**: gerencia os usuários *dela* em **Usuários** (o perfil de administrador é por empresa).
  Ele não altera nome, senha ou situação de quem também acessa outras empresas; isso fica com o superadmin.
- **Permissão por filial**: em **Usuários**, cada usuário (não administrador) acessa *todas as filiais* (padrão,
  inclusive as criadas depois) ou *só as marcadas*. Com filiais marcadas, ele só vê e altera os dados delas:
  endereços, saldos, bins e conteúdo, níveis, estruturas das estantes, travas, plantas, políticas de estoque,
  histórico de pedidos e resultados de otimização; os armazéns ligados a elas. O cadastro de produtos e os demais
  cadastros da empresa (tipos de bin, estruturas, embalagens, medidas padrão) continuam visíveis, e o total de
  saldo do produto conta só as filiais dele. Ele não cria filiais. A troca vale a partir da próxima tela.
  Para desenvolvedores: funciona como o filtro por empresa (`services/branch_scope.py`), em toda consulta ORM
  (tabelas com `branch_id`, com `location_id` e `warehouses`), e gravar em filial não permitida é recusado (403).
- **Usuário com várias empresas**: troca a empresa ativa no **menu do usuário** (o nome da empresa aparece ao lado do
  usuário). A escolha vale para a sessão.
- Banco de versão anterior: na primeira inicialização, os dados viram a empresa **"Minha empresa"**, os usuários
  ganham acesso a ela e os administradores viram superadmin.
- Para desenvolvedores: todo modelo com `TenantMixin` recebe `company_id` da empresa ativa e toda consulta ORM é
  filtrada por ela, inclusive as subconsultas (`services/tenancy.py`). Sem empresa ativa, a consulta falha (nunca mostra
  tudo). Manutenção sem filtro: `with tenancy.system():`; como uma empresa: `with tenancy.use(id):`. SQL textual
  (`text()`) não é filtrado: inclua `WHERE company_id = :c`.

Detalhes do login:

- senhas guardadas só como hash PBKDF2-SHA256 (600 mil iterações); sessões no banco, cookie `HttpOnly`/`SameSite=Lax`,
  válidas por 14 dias com uso;
- 5 tentativas erradas seguidas bloqueiam o usuário por 5 minutos; trocar a senha encerra as sessões nos outros
  aparelhos; desativar o usuário encerra todas;
- o onboarding (tours vistos e convite do guia no Painel) é **por usuário**. Para zerar: **Guia → Reiniciar o
  onboarding** (o próprio usuário) ou **Usuários → zerar** (o administrador, para qualquer usuário).
- Esqueceu a senha do único administrador? Pare o app e rode
  `python -c "from database import *; from models import User; from services.auth import hash_password as h; db=SessionLocal(); u=db.query(User).filter_by(username='admin').one(); u.password_hash=h('NovaSenha123'); u.must_change_password=True; db.commit()"`.

## 🧭 Navegação

- **Barra do topo:** a marca (volta ao Painel), o idioma e as unidades, o **Guia**, o usuário e a **ajuda nos campos**.
- **Menu lateral** (sidenav), por assunto:
  - *Estoque*: Mapa do estoque, Planta da filial, Raio-X da filial, Demanda, Saldos, Ajuste do arranjo e Conformidade;
  - *Planejamento*: **Otimização de bins** (Por endereço, Pool, Projeto de filial nova, Resultados salvos, Aplicações) e
    **Simulador** (Simular trajeto e 3D, Histórico de pedidos, Tempos padrão);
  - *Cadastros*, em grupos por assunto:
    - **Filiais e endereços**: Filiais, Armazéns, Endereços, Gerar endereços em lote, Capacidade dos níveis;
    - **Estruturas e bins**: Tipos de Bin, Tipos de estrutura, Modelos de estrutura, Peças de estrutura, Motivos de
      estante travada;
    - **Produtos e medidas**: Produtos, Medidas padrão, Medidas e peso em lote, Coleta de medidas;
    - **Embalagens**: Modelos de embalagem, Embalagens dos produtos, Coleta de embalagens;
    - **Importações**;
  - *Sistema*: Configurações.

- **Copiar JSON** (botão ao lado do título, em toda tela com formulário ou tabela): copia para a área de
  transferência os dados da tela em JSON, para colar numa IA sem digitar nem tirar print. Traz o nome da tela e o
  endereço; em `cadastro`, os campos do formulário (rótulo → valor, como estão na tela, inclusive o que ainda não foi
  salvo; as linhas de editores, como as políticas por filial ou as bins do endereço, viram listas de objetos); em
  `filtros`, os filtros aplicados; e em `tabelas`, as linhas das tabelas (cabeçalho → célula). Senhas, campos ocultos e
  arquivos ficam de fora. Um bloco com `class="nk-nojson"` não entra (`static/copy_json.js`).

  O grupo da tela aberta já vem expandido, com o item em destaque. Em tela larga, o botão ☰ ao lado da marca
  alterna entre **expandido → só os ícones → oculto** (a tela passa a usar a largura toda) e volta ao expandido; o
  texto do botão diz o que o próximo clique faz, e a escolha fica lembrada no navegador. Em telas estreitas, o menu
  abre e fecha pelo ☰.
- **Simulador** (`/simulator`): a porta de entrada da simulação. Lista as filiais (histórico de pedidos — pedidos,
  dias e se tem o horário de liberação — e se a planta está desenhada) e os projetos de filial nova (aba Pedidos),
  com os atalhos para o **simulador de trajeto**, a **caminhada em 3D** e o **relatório de SKUs**. O que falta para
  simular aparece na linha (enviar o histórico, desenhar a planta).

## 1. Fluxo de Importação de Dados

A base do sistema exige a inserção correta de dados para mapear a realidade do armazém. O processo de importação segue uma hierarquia estrita para evitar erros de dependência.

```mermaid
flowchart TD
    A([Início]) --> B(1. Filiais)
    B --> C(2. Armazéns)
    C --> D(3. Tipos de Bin)
    D --> E(4. Endereços)
    E --> F(5. Capacidade dos Níveis)
    F --> G(6. Produtos / SKUs)
    G --> H(7. Saldos em Estoque)
    H --> J(8. Histórico de pedidos — opcional)
    J --> I([Fim: Sistema Populado])

    style B fill:#f9f,stroke:#333,stroke-width:2px
    style C fill:#f9f,stroke:#333,stroke-width:2px
    style D fill:#bbf,stroke:#333,stroke-width:2px
    style E fill:#bfb,stroke:#333,stroke-width:2px
    style F fill:#bfb,stroke:#333,stroke-width:2px
    style G fill:#fbf,stroke:#333,stroke-width:2px
    style H fill:#fbf,stroke:#333,stroke-width:2px
```

As importações ficam em **Importações** (`/imports`), na mesma ordem. O histórico de pedidos só é preciso para a posição pela saída e o simulador de trajeto (ver 6.0.1 e 6.1). Estruturas, tipos de estrutura e peças são cadastrados na tela ou vêm na planilha do projeto de filial nova.

**Estruturas** (Importações → Estruturas, depois dos endereços), cada uma com modelo CSV:
- **Peças de estrutura:** código, nome e custo por peça.
- **Tipos de estrutura e composição:** paletes no piso, passo da furação, espessura do nível, condição de armazenagem,
  porta (sem / de giro / de correr, folhas, dobradiça, abertura e tempo) e modelo 3D (automático, simples ou da
  biblioteca). Várias linhas do mesmo tipo com *Peça*, *Qtd*, *Por* (módulo ou nível) e *Cor no 3D* montam a
  composição; com peças no arquivo, a composição do tipo passa a ser a do arquivo. Peça inexistente é cadastrada com o
  código.
- **Modelos de estrutura:** código, tipo (criado se não existir), frente, profundidade, altura, níveis, vão útil,
  vãos por nível (60/40/35), 1º nível, carga, custo e zona de ouro. A capacidade das estantes com a estrutura é
  recalculada.
- **Estrutura das estantes:** filial, armazém, corredor e estante (aceitam lista e faixa), a estrutura (ou "remover"),
  a folga acima da bin, o 1º nível e as opções criar níveis que faltam e remover limites manuais — o mesmo que
  *Capacidade dos níveis → Aplicar modelo*.

Os tipos de bin também importam *Aberta em cima (sim/não)* e *Máximo acima da borda (cm)* (ver 6.0.11).

**Endereço genérico junto com sub-endereços** (importação de saldos e de endereços): por padrão, a hierarquia é estrita. Um endereço que para antes do último nível (ex.: `H.06.09`) e os sub-endereços dele (`H.06.09.01`) não convivem, e a linha que criaria o segundo dá *conflito de hierarquia*. A opção tem três escolhas: **Não permitir** (o padrão, com o conflito), **Permitir** (cria os dois, e cada um recebe o próprio saldo) e **Analisar caso a caso**. No caso a caso, essas linhas não são gravadas na hora: aparecem numa tabela no fim da importação, com os botões Permitir e Não permitir em cada linha e uma caixa de marcar por linha (e uma para todas) para decidir várias de uma vez. Permitir importa só aquelas linhas; Não permitir as descarta. Enquanto houver linhas esperando, a sincronização (zerar saldos ausentes ou excluir endereços) não roda. As pendências ficam guardadas por até 24 h. Endereço igual (o mesmo código, com qualquer separador ou sem zeros à esquerda) continua sendo o mesmo endereço. No 3D e na capacidade, as bins do genérico ocupam a estante (ou o nível) de baixo para cima, junto com as dos sub-endereços. Editar um desses endereços sem mudar o código continua possível. Mudar o código ou cadastrar um novo na tela segue a regra estrita.

**Prévia da importação de saldos:** depois de mapear as colunas, a tela mostra o que vai mudar **antes de gravar**. A prévia roda a própria importação e desfaz tudo no fim, então o que ela mostra é o que será gravado:
- os itens que mudam de posição, os saldos que vão a zero, as quantidades que mudam, os saldos novos, os cadastros criados (filiais, armazéns, endereços e produtos) e as posições liberadas;
- os avisos: linhas com erro, item que ficaria com saldo também numa posição que não veio no arquivo (provável posição antiga) e armazém da filial com saldo que não aparece no arquivo.

*Gravar importação* confirma; *Voltar e ajustar* reabre as colunas e as opções. Se a base mudar entre a prévia e a gravação, nada é gravado e a prévia é refeita.

**Liberar as posições que esvaziaram** (opção da importação de saldos, ligada por padrão): o item que ficou sem saldo sai do endereço, em vez de ficar com quantidade 0, que mantém a posição ocupada. Vale para os saldos ausentes (com *Zerar saldos ausentes*, inclusive os registros com 0 de importações anteriores) e para as linhas do arquivo com quantidade 0 de um item que tem saldo em outra posição da filial. O endereço padrão de um item sem nenhum saldo continua reservado para ele.

*Nota: Ao sincronizar dados na importação, os registros que não constarem na nova planilha e que não estiverem em uso serão removidos automaticamente.*

---

## 2. Estrutura Física e Cadastros

O sistema organiza o estoque de forma física e visual, definindo claramente onde cada item está acondicionado.

```mermaid
flowchart LR
    A[Filial] --> B[Armazém]
    B --> C[Corredor]
    C --> D[Estante]
    D --> E[Nível Físico]
    E --> F[Posição / Compartimento]
    F --> G{Endereço Ocupado?}

    G -->|Sim| H[Bins Físicas]
    G -->|Não| I[Endereço Livre]

    H --> J[Conteúdo da Bin: SKUs]
```

- **Níveis e Capacidade**: Níveis têm restrição de quantidade de Bins e vão livre. Nas estantes com estrutura, a capacidade é calculada pelas medidas (ver 7.1). Excesso de Bins em um endereço aloca os itens no "nível dedicado" acima.
- **Mapa (Layout)**: O sistema traça uma elevação frontal visual, em escala, dos corredores, com destaque por ocupação e links em 3D.
- **Compartimentos**: Bins que são divisões de uma Bin maior (ex: 1/6 de uma caixa).
- **Um compartimento por endereço** (`services/bin_repeats.py`): cada compartimento é uma posição própria, então um
  endereço tem no máximo **uma** bin que é compartimento de outra, de qualquer tipo de compartimento. Bins inteiras podem repetir.
  - O cadastro do endereço, a atribuição em massa, a geração em lote, o mapa e a importação de endereços recusam a segunda.
  - O endereço que já tem mais de uma continua editável, sem aumentar. O filtro *Com compartimento repetido*, em Endereços,
    lista todos, e o resultado do Pool e da Otimização por endereço avisa quais são os do escopo.
  - No Pool, só um compartimento do endereço recebe SKU (o que já guarda algo). O que está nos outros sai para outra bin; sem
    lugar, continua onde está e o SKU aparece com falta de bin. A Otimização por endereço só sugere até um por endereço.
  - O projeto de filial nova ainda não segue esta regra: pode criar endereços com vários compartimentos.
- **Fracionar e juntar a bin pai na otimização** (`services/bin_family.py`, `services/pool_family.py`): no cadastro do
  compartimento (onde se escolhe a bin pai) e na importação de tipos de bin (coluna *Permite fracionar a bin pai*,
  sim/não), a opção **Permitir fracionar a bin pai na otimização**. Com bins **Existentes**, a bin pai e esses
  compartimentos são a mesma caixa, com ou sem a divisória: a bin pai pode virar compartimentos (**fracionar**) e os
  compartimentos de uma mesma bin pai podem voltar a ser a bin pai inteira (**juntar**). Sem a opção, nada muda de forma.
  - **Por endereço**: a família é contada em bins pai — cada endereço usa as bins pai inteiras + ⌈n/k⌉ por tipo de
    compartimento (n compartimentos de k por bin pai), e o total não passa do que existe no escopo. Isso faz as irmãs
    ficarem na mesma bin pai (meia bin sozinha num endereço gasta uma bin pai). Heurística e CP-SAT (o mínimo de bins
    pai divididas é o último desempate). O resultado mostra quantas bins pai fracionar e quantas juntar, e os
    compartimentos que ficam vazios; o plano de ação começa com os passos **Fracionar** / **Juntar**. Aplicar só alguns
    endereços puxa junto os que liberam a bin pai.
  - **Pool** (as bins ficam no lugar, só mudam de forma): os compartimentos de um tipo, no mesmo endereço e nível,
    formam grupos de k (cada grupo é uma bin pai). Na escolha das bins, depois da zona de ouro e da caminhada, vale o
    compartimento de uma bin pai já usada (com a posição pela saída, ele ganha até ≈ 1 m de tolerância). Depois do
    plano, o Pool **consolida**: tenta esvaziar as bins pai divididas menos usadas, levando o conteúdo para compartimentos
    vazios de outras já usadas — só se a caminhada não piora mais que 1 m, não sai da zona de ouro da pega e o SKU
    continua num endereço só (quando não pode dividir). Cada bin pai dividida que fica vazia é **juntada** (volta a
    ser a bin pai inteira). Quando falta bin para algum SKU, junta compartimentos vazios para quem só cabe na bin pai e
    roda de novo. O Pool não fraciona bins pai: os compartimentos ficariam todos no mesmo endereço. Aplicar grava as
    bins de cada endereço (LocationBin), renumera e grava o conteúdo; o plano de ação tem **Juntar** depois das
    movimentações.
  - No Recurso infinito, não se aplica (os compartimentos já podem ser usados à vontade).

---

### Produto único + política de estoque por filial

O **cadastro do produto é único** e vale para todas as filiais: SKU, nome, tipo de material geral, dimensões e peso. O que muda de uma filial para outra fica na **política de estoque** (tabela `stock_policies`, uma por produto × filial): **endereço padrão** na filial, **min level** e **max level**.

- **Tela do produto:** a tabela *Política de estoque por filial* tem filial, endereço padrão (a busca mostra só endereços daquela filial), mínimo e máximo. Dá para adicionar outra filial ou remover uma. O detalhe e a lista (coluna *Mín.–Máx. por filial*) mostram as políticas.
- **Tipo de material por filial:** o produto tem um tipo geral, e a filial pode ter o seu (coluna *Tipo de material* da política, `stock_policies.material_type`; vazio = o geral). O plano de ocupação, os saldos, os endereços e os filtros com filial usam o tipo da filial; sem filial, o filtro acha o produto que é daquele tipo no geral ou em alguma filial. Na importação de produtos, a linha com filial grava o tipo só dela se o produto também está em outras filiais (saldo ou política), e a linha sem filial grava o geral. No projeto de filial nova, o tipo do arquivo não muda o de produtos que já existem: fica só na filial nova.
- **Endereço padrão automático:** continua a regra de antes, agora por filial. Com saldo na filial, o padrão é um dos endereços onde o produto está (o de maior saldo, se o escolhido não tiver saldo).
- **Medidas e peso em lote** (Cadastros → *Medidas e peso em lote*, ou o botão *Medidas em lote* em Produtos): filtre os SKUs (busca, tipo de material e situação das medidas, como "falta alguma medida ou o peso"), informe altura, largura, comprimento e/ou peso (campo vazio não muda), marque as linhas (tocar na linha também marca; o checkbox do cabeçalho marca a página, e há a opção *todos do filtro*) e clique em **Aplicar nos itens selecionados**. Antes de gravar, a tela mostra as medidas e uma caixa em 3D com elas e pede a confirmação. Feita para o celular: os filtros recolhem e o botão de aplicar fica fixo embaixo da tela.
- **Corrigir em massa pelas medidas atuais** (`services/measure_filter.py`): nas *Medidas e peso em lote*, os três campos **Medidas atuais** (altura, largura e comprimento) acham os SKUs que estão com aquelas medidas hoje; campo vazio = qualquer uma, e *em qualquer ordem* acha também as mesmas medidas trocadas de lugar. Clicar nas medidas de uma linha preenche os três. Ao lado, uma **lista com as medidas que existem hoje** (nos SKUs dos outros filtros, com quantos têm cada uma, até 300) preenche os três campos ao escolher. Junto do filtro, a tela diz quantos achou (com um link para a lista, que no celular fica mais abaixo) ou, sem nenhum, se as mesmas medidas existem em outra ordem ou quais são as mais próximas. Combina com a busca, o tipo de material e o tipo de embalagem. A confirmação mostra a medida de hoje e a nova. Se, com a medida corrigida, a quantidade gravada de alguma embalagem não couber mais, a mensagem avisa (a quantidade não muda sozinha). Número inválido no filtro não acha nenhum SKU.
- **Coleta de medidas** (Cadastros → *Coleta de medidas*), como uma lista de separação: escolha a filial e o filtro (por padrão, só os SKUs sem altura, largura ou comprimento; uma opção mostra também os que já têm). Antes de começar, cadastre as medidas que se repetem (A × L × C e o peso, opcional), que ficam guardadas no aparelho. Na coleta, a tela mostra um SKU por vez, com o endereço (o padrão da filial ou o de maior saldo), na ordem dos endereços. Toque na medida pré-cadastrada (grava na hora), em **Nova medida** (pode virar pré-cadastrada) ou em **Pular**. **Desfazer último** volta o SKU às medidas de antes. **Remover medida** (em qualquer SKU da coleta, também voltando com *Anterior*) apaga altura, largura e comprimento do SKU, e o peso se marcado; dá para desfazer. Na preparação, marque quais medidas padrão aparecem como botão na coleta (com filtro e *Todas*/*Nenhuma*): a escolha é do usuário, por empresa (`users.prefs`), e medidas novas já vêm marcadas; na coleta, um link mostra as ocultas só daquela vez.
- **Coleta de embalagens** (Cadastros → *Coleta de embalagens*, `/packagings/walk`), no mesmo padrão da coleta de medidas: os SKUs na ordem dos endereços (por padrão, só os que ainda não têm embalagem). Na preparação, marque quais modelos de embalagem aparecem como botão (preferência do usuário, por empresa), cadastre um modelo novo (código e medidas externas) e escolha em quais filiais a embalagem fica habilitada. Na coleta, um toque no modelo cria a embalagem no SKU (ou atualiza, se ele já tem esse modelo), com a quantidade informada ou, vazia, calculada pelas medidas; os avisos (ex.: sem medidas) aparecem na hora. **Desfazer último** apaga a embalagem criada ou volta a atualizada ao que era.
- **Medidas padrão** (Cadastros → *Medidas padrão*, tabela `standard_measures`): as medidas que se repetem nos SKUs da empresa (A × L × C da unidade, peso opcional e um **apelido** curto e único, como *Caixa P* ou *Fardo 12*, que é o texto dos botões da coleta e dos atalhos; criada na coleta sem apelido, ganha um automático: M1, M2…). Valem para todos os usuários e aparelhos da empresa. As medidas do SKU continuam sendo atributos do produto: aplicar uma medida padrão copia os valores para o SKU, e excluir a medida padrão não mexe nos SKUs. Na coleta de medidas, cada uma vira um botão (e a *Nova medida* pode virar medida padrão); nas medidas em lote, um atalho que preenche o formulário. A coluna *Usos* é quantos SKUs estão com a medida agora (mesma A × L × C e, se a medida tem peso, o mesmo peso): acompanha a coleta, o lote, a edição do produto e o *aplicar aos selecionados*. As mais usadas aparecem primeiro, também nos botões da coleta. As medidas que versões anteriores guardavam só no aparelho são importadas na primeira vez que a coleta abre. **Alterar uma medida padrão** (A, L, C ou peso) pergunta antes de salvar: *Aplicar para todos os itens que usam?*, com quantos e quais SKUs. Como o produto não guarda vínculo com a medida, "usam" = os SKUs com a mesma A × L × C da medida anterior (e o mesmo peso, quando a medida tem peso). A tela lista esses SKUs com um checkbox para cada um (e um no cabeçalho para marcar ou desmarcar todos); *Aplicar aos selecionados* grava a nova medida nos marcados e recalcula a distribuição nas bins; o peso novo vai para os que estavam com o peso antigo ou, se a medida não tinha peso, só para os SKUs ainda sem peso. *Não* muda só a medida padrão.
- **Filtro de saldo nas coletas** (medidas, embalagens e Ajuste do arranjo, `?balance=`): *Com saldo* (padrão), *Sem saldo* ou *Saldo: todos*. Nas coletas de medidas e de embalagens, *Com saldo* lista só os SKUs com saldo e só os endereços onde ele está (o endereço padrão vazio não é visitado); *Sem saldo* lista os SKUs sem saldo no endereço padrão deles. Conta o saldo da filial e dos endereços da busca. No Ajuste do arranjo, *Sem saldo* lista os endereços vazios (com bins ou diretos na estrutura), e **Está vazio** marca como conferido até entrar saldo; com busca de SKU, conta o saldo do SKU buscado.
- **Consulta só no botão Filtrar** (`data-autofilter`, em `templates/base.html`): nas listas com campo de digitar no filtro, a consulta sai no botão **Filtrar** ou no Enter, e dá para preencher vários campos antes. Enquanto o filtro tem algo ainda não aplicado, o botão fica em destaque, com um aviso ao lado; a lista e as ações "todos os filtrados" seguem o último filtro aplicado. Filtros só com listas de escolha (ex.: filial, em Aplicações) aplicam ao escolher.
- **Filtro por tipo de embalagem**: onde há busca de produto (Produtos, Medidas em lote, as duas coletas, Saldos, Endereços, Otimização e Pool, e a demanda do Projeto de filial), um filtro mostra só os produtos que usam um modelo de embalagem (em qualquer nível da hierarquia), os com alguma embalagem ou os sem nenhuma. Vale também para as ações "todos do filtro" (excluir, medidas em massa).
- **Importação de produtos:** dimensões atualizam o cadastro único. Min/max e endereço padrão vão para a política da filial da linha (ou da filial do endereço).
- **Otimizações** (Por endereço, Pool, cenários min/max) e **projeto de filial nova:** usam a política da filial do escopo ou de referência. "Todas as filiais" soma as políticas. Ao gerar o cadastro de uma filial nova, os produtos que já existem são reaproveitados, e só a política da filial nova é criada (min/max do arquivo e endereço padrão).
- **Migração automática** de bancos antigos (os campos ficavam no produto):
  - o endereço padrão vai para a política da filial desse endereço;
  - min/max vão para as filiais onde o produto tem saldo ou endereço padrão; sem nenhuma referência, para todas as filiais.

  Roda uma vez; as colunas antigas ficam no banco sem uso.

## 3. Otimização de Bins

A ferramenta principal para compactar o armazém ou reorganizar SKUs, usando o motor **Exato** (modelo matemático resolvido com OR-Tools CP-SAT; busca a melhor solução possível e pode demorar mais) ou a **Heurística** (chega rápido a uma boa solução, sem garantia de ser a melhor).

**Como as peças são encaixadas na bin:** o sistema não posiciona peça a peça. A capacidade de um SKU numa bin é o menor entre o **encaixe em grade** (todas as peças do SKU na mesma orientação, a melhor das permitidas: 2 em "só girar no plano", com a altura para cima, ou 6 em "qualquer orientação"), o **volume × enchimento máximo** e o **peso máximo**. Vários SKUs na mesma bin ficam em faixas ao longo do comprimento, cada um com a sua melhor orientação (o arranjo desenhado é aproximado). O solver escolhe tipos, quantidades e endereços das bins sobre essa capacidade já calculada; não faz empacotamento 3D com orientações misturadas, então o cálculo é conservador (um arranjo fora da grade pode caber mais peças do que o sistema conta).

```mermaid
flowchart TD
    A[Início: Otimização] --> B{Qual Modo?}

    B -->|Por Endereço| C[Reorganiza as bins do endereço.\nOs produtos NÃO mudam de endereço.]
    B -->|Pool de Bins| D[Os produtos mudam de endereço.\nAs bins NÃO mudam de endereço.]

    C --> E[Definição de Escopo e Filtros]
    D --> E

    E --> F[Aplica Regras: Min/Max Level, Peso, Enchimento]
    F --> G[Motor: Exato ou Heurística]

    G --> H[Resultados e Simulações]

    H --> I(Visualização 3D/2D)
    H --> J(Plano de Ação e Exportação Excel/PDF)
    H --> K[Aplicar Alterações no Banco]
```

**Filtros de produto do escopo** (modos Por endereço e Pool, e o Plano de ocupação):
- **SKU ou produto** aceita vários, separados por vírgula: `1001, 1002` traz qualquer um dos dois. Cada parte aceita os
  operadores da busca (`10*`, `=1001`) e, como antes, sem operador vale "contém". Texto com vírgula vai entre aspas
  (`"cabo 1,5"`). Vale também na lista de Endereços e na etapa Demanda do Projeto de filial nova (lá, só "contém").
- **Curvas ABC e PQR** (`services/demand.py`, `curve_condition`): as classes da tela Demanda (ABC por unidades, PQR por
  linhas de pedido), calculadas com o histórico da filial inteira, sem depender dos outros filtros. Mais de uma classe na
  mesma curva soma; as duas curvas juntas cruzam (A e B com P = AP + BP). **Sem saída** acrescenta os SKUs que não saíram
  no histórico (sozinho: só eles). Sem histórico na filial, ou PQR com histórico pela coluna Saída, a tela avisa.
- Somam-se ao tipo de material e de embalagem, e o **Foco nos SKUs filtrados** vale para todos. Por endereço, o endereço
  com um SKU do filtro entra inteiro, com os outros SKUs dele. No Plano de ocupação, só os SKUs do filtro entram no plano;
  os que dividem a bin com eles continuam contando no espaço.

**Quantidade considerada e condição por SKU** (`services/qty_rule.py`, modos Por endereço e Pool): o seletor *Saldo atual /
Min level / Max level* é a quantidade padrão. Com a chave **Condição por SKU** ligada, entra logo abaixo a regra
"Quando [Saldo/Mín/Máx] [> < = ≥ ≤ ≠] [Saldo/Mín/Máx], considere [Saldo/Mín/Máx]", avaliada SKU a SKU:
- Quem atende usa o *considere*; quem não atende, ou não tem um dos níveis comparados (vazio ou 0), usa o padrão. Se o nível
  escolhido não estiver cadastrado, vale o saldo (com aviso). Ex.: padrão Saldo e "quando Saldo < Mín, considere Máx": com
  mín. 50 e máx. 200, um SKU com 20 é dimensionado para 200 e um com 80, para 80.
- Vale no endereço padrão do produto (como os níveis), e o saldo comparado é o desse endereço. Nos demais, vale o saldo.
- O padrão nunca fica abaixo do saldo físico; o *considere* usa o **valor exato** e pode ficar. O resultado lista os SKUs com
  saldo acima do considerado. No Pool, o excesso completa as bins que o SKU já usa sozinho no plano (até o enchimento
  máximo); o que não couber fica fora de bin no próprio endereço, e o plano de ação manda tirá-lo da bin antes das movimentações.
  No Por endereço, ele fica nas bins do endereço, acima da capacidade. SKUs direto na estrutura reservam sempre ao menos o
  espaço do saldo, porque ele vai inteiro para o nível.
- A tela do antes e depois de um item ganha o cenário da condição, além dos três de sempre.

**Pool com SKUs sem bin:** **Aplicar todos** não grava nada quando algum SKU ficou sem bin (os SKUs trocam de
endereço em cadeia: aplicar só parte sem cuidado deixaria unidades sem bin) — a mensagem lista os SKUs sem bin
agrupados pelo motivo. **Aplicar só os completos** (aparece quando há falta) grava o resto: deixa de fora os SKUs sem
bin e os que dependem deles — os que iriam para uma bin de onde um SKU sem bin teria de sair, e assim por diante — e
a mensagem diz quem ficou de fora. Se a mudança de forma das bins (fracionar/juntar compartimentos) envolver um SKU
sem bin, nada é gravado.

**Itens sem saldo com endereço padrão** (`services/pool_rehome.py`): o Pool usa como livre a bin vazia de um endereço que é
o padrão de um item sem saldo. Quando o plano leva outro SKU para lá, ele inclui a **realocação do item**:
- A tela mostra o aviso com o endereço de hoje, os SKUs que vão para lá e o novo endereço. O plano de ação (tela, Excel e
  PDF) traz o passo *Realocar* antes das movimentações. Nenhuma unidade se move: só o endereço padrão muda, ao aplicar.
- Se ainda sobra no endereço uma bin livre em que o item cabe, ele continua lá.
- O novo endereço fica livre depois do plano e o item cabe nele. Preferência: sem outro item, já vazio hoje, perto do
  endereço antigo e com o mesmo tipo de bin.
- O novo endereço atende a condição e a faixa de armazenagem que o item exige, mesmo que o antigo não atendesse.
- Sem endereço livre no escopo, o aviso pede para definir à mão, e o endereço padrão não muda.
- Com o nível mín./máx., o item sem saldo entra no plano com espaço reservado; a troca de endereço dele também aparece.
- **Aplicar selecionados** e **Aplicar só os completos** gravam só as trocas causadas pelos SKUs aplicados. **Desfazer**
  volta o endereço padrão.

**Condição de armazenagem conferida no plano pronto** (`services/storage_check.py`): depois da otimização (Pool e Por
endereço), cada item com exigência (condição refrigerado, congelado ou controlado; faixa de temperatura, umidade, luz ou
classe de risco) é conferido em todo lugar onde fica. O que não atende, ou não dá para confirmar, aparece num quadro
vermelho no topo da tela, do plano de ação (tela, Excel, com aba própria, e PDF) e da filial fictícia, no próprio passo do
plano, na confirmação e na mensagem do Aplicar.
- Entram: destino do plano, novo endereço padrão, área de espera (inclusive nas trocas circulares), saldo sem bin e itens
  que já estavam em endereço que não atende.
- Filial sem cerca na planta: a faixa exigida não tem como ser confirmada, e o item é avisado.
- Ao lançar ou mover saldo e ao trocar o endereço padrão à mão, a condição da estrutura também pede confirmação.

**Quando faltar bin, o sistema pode** (Pool, bins existentes; tudo desligado por padrão, `services/pool_rescue.py`):
o usuário escolhe o que o sistema pode fazer, só pelos SKUs que ficariam sem bin — os outros SKUs ficam como o plano
decidiu. As alternativas são tentadas nesta ordem:
1. **Encher as bins até 100%**: o SKU pode passar do enchimento máximo da rodada.
2. **Dividir o SKU entre endereços**, mesmo com "mesmo SKU em mais de um endereço" desligado.
3. **Bins a mais no endereço do SKU**: **trazer bins vazias** de outros endereços do escopo (não precisa comprar) e/ou
   **acrescentar bins novas** (a providenciar). As bins a mais ficam no endereço onde o SKU já tem bins no plano (ou
   onde ele está hoje), no mesmo nível e junto às bins dele, e do mesmo tipo das bins do endereço quando dá. Só entram
   se couberem no espaço livre do nível (capacidade cadastrada ou calculada, a mesma da otimização por endereço); se o
   nível não tem capacidade, a tela avisa para conferir. Se o endereço do SKU não tem espaço, vale outro endereço do
   escopo com espaço, e o SKU vai inteiro para lá. Bin a mais que o SKU acabou não usando é desfeita.
   Se as que cabem não resolvem o SKU inteiro, o plano ainda põe as que couberem no endereço em que ele fica (com a divisão
   permitida, também em outros), mesmo sem a opção 5 (`pool_rescue.add_what_fits`). O SKU segue com falta de bin, e
   "Aplicar só os completos" deixa essas bins de fora junto com ele.
4. **Mudar outros SKUs de endereço para abrir espaço** (`pool_rescue.make_room`): só para quem ainda ficaria sem bin. O SKU vai
   inteiro para outro endereço, também um de onde os ocupantes podem sair ou um sem nenhuma bin, ou fica onde está e recebe
   as bins dos vizinhos do mesmo nível. Vale a saída que move menos unidades. Quem sai vai inteiro para bins vazias de um só
   endereço. Só entra se resolver o SKU inteiro e se, no fim, ficarem menos unidades fora de bin do que sem remanejar.
   Endereço sem bins só vale em planta sem cercas de faixa, fora de nível direto e de estrutura refrigerada, e se não for
   o endereço padrão de nenhum SKU. No plano de ação, a bin só muda de endereço depois do passo que a esvazia.
5. **Deixar fora de bin**: o que ainda sobrar fica fora de bin e o plano pode ser aplicado (situação "Parte fora de
   bin"). Se a bin de hoje fica livre no plano, essas unidades continuam nela (`pool_rescue.leave_leftover`); senão, o plano de
   ação manda tirá-las da bin, e elas continuam no próprio endereço, fora de bin, como o Aplicar grava.

Com **Permitir o mesmo SKU em mais de um endereço** e **Dividir o SKU entre endereços** desligados, o plano nunca põe um SKU
num endereço a mais (`pool_rescue.one_address`). Quem não cabe inteiro num endereço livre fica todo num endereço em que já
está, se as bins dele ali comportam tudo; senão, não sai de onde está hoje, e o que passa das bins fica fora de bin nesse
endereço. Quem o plano levava para essas bins é refeito nas que sobram. O SKU que já estava em vários endereços só continua
em mais de um quando nenhum comporta tudo. O resultado lista os SKUs que ficaram por isso.

O resultado lista o que foi feito por SKU e quantas bins novas providenciar; o plano de ação tem os passos "Trazer bin",
"Acrescentar bin" (antes das movimentações) e "Deixar fora de bin". O Aplicar grava as bins nos endereços (LocationBin) e o
Desfazer da aplicação volta tudo.

**Objetivo Reduzir excedente** (Pool, `min_loose`): só otimiza quem tem saldo fora de bin ou registrado além do que cabe nas
bins (100%). Quem está bem guardado fica onde está, mesmo acima do enchimento máximo ou em mais de um endereço, e só sai para
abrir espaço, com a opção 4 ligada, ou se perder a bin para o foco. O SKU que não teria ganho continua nas bins dele. Vale só o
saldo que existe: nível mínimo ou máximo e margem não reservam espaço. Ao escolher o objetivo, a tela liga as opções 1, 3 e 4.

**O que mudou por SKU** (`services/plan_summary.py`): o resultado do Pool e o plano de ação (tela, Excel, com aba própria, e PDF)
agrupam os SKUs: reduziram, aumentaram ou mantiveram o saldo fora de bin; deram lugar a outro SKU (a qual e em que bin);
ganharam ou perderam espaço em bins; e mudaram de endereço por outro motivo. Tudo sai do plano pronto, não das etapas do cálculo.

**Desempenho do motor exato (Por endereço):** para montar as opções de cada endereço, o motor
simula o endereço sobre o uso dos níveis da filial; essa simulação usa uma cópia que só duplica os níveis que o
endereço mexe (antes, a filial inteira era copiada a cada endereço — numa filial de 3.200 endereços, 73 dos 93 s da
rodada). As opções que entram no solver são as mesmas de antes. No **Pool**, a heurística (que também é o ponto de
partida do solver) calcula uma vez onde cada SKU está hoje e o endereço de cada local, em vez de varrer o pool inteiro
para cada SKU e cada endereço candidato (5,8 s → 0,9 s na base de demonstração; o plano é o mesmo).
Além disso, o Pool não avalia mais todos os endereços para cada SKU: endereços com as mesmas bins livres (a
"assinatura") são avaliados uma vez, e as bins abertas ficam indexadas por endereço e por SKU; no solver, a
pré-seleção dos grupos candidatos de cada SKU intercala listas já ordenadas por tipo de bin em vez de ordenar todos
os grupos 5 vezes por SKU. O plano da heurística e o modelo do solver são idênticos aos de antes (conferidos em 60 e
48 cenários). Numa filial sintética de 8.000 SKUs e 12.000 endereços: heurística ~2 min → 1,2 s; com o solver
(limite de 15 s), 4.000 SKUs 48 s → 13 s e 8.000 SKUs em 18 s. Com a **posição pela saída**, a nota de cada endereço
é calculada uma vez por SKU e endereço, e a escolha usa o limite inferior exato da nota (peso ABC × facilidade): os
endereços de cada grupo ficam em baldes por facilidade, e só os que podem vencer são avaliados (com parceiros de
pedido já posicionados, o grupo é varrido sem ordenar). Tela do Pool com posição pela saída, 8.000 SKUs: 70 s → 4,6 s
(11,6 s com ~950 pares de afinidade); planos idênticos aos de antes.

**Aplicar usa o plano da tela, sem rodar de novo** (`services/run_store.py`): cada rodada (Por endereço e Pool) fica
guardada no servidor, com um token no formulário e o carimbo dos dados (saldos, bins, conteúdo, níveis, cadastros).
O **Aplicar** cria a lista de passos exatamente desse plano — inclusive no Pool com a posição pela saída, que muda o
motor — e o cadastro muda a cada passo feito (ver [Execuções](#60199-execuções-o-plano-passo-a-passo)). Se os dados mudaram depois da rodada, se o escopo é outro ou se a rodada expirou (o servidor guarda as
últimas 8 por 1 hora), nada é criado e a tela pede para otimizar de novo. Depois de aplicar, abre a tela da execução.

---

## 4. Packing (Arranjo das Unidades) e Plano de Ação

O sistema calcula o encaixe geométrico dos itens e guia a movimentação através de Planos de Ação.

```mermaid
flowchart TD
    A[Cálculo de Arranjo 3D] --> B{Dimensões do SKU}
    B -->|Possui medidas| C[Calcula Orientação e Camadas]
    B -->|Sem medidas| D[Fica sem alocação visual 3D]

    C --> E(Renderização 3D/2D do Encaixe)

    F[Gerar Plano de Ação] --> G[Listagem de Passos]
    G --> H[Ondas de Movimentação]
    H --> I[Checklist de Retirar/Colocar]

    E -.-> I
```

- **Visualização**: Cada item otimizado pode ser visto em uma tela `/optimization/case`, demonstrando o encaixe com o cenário atual, min-level e max-level, gerando os arranjos no espaço.
- **Planos Seguros**: Movimentações (De-Para) levam em consideração evitar conflito; em caso de troca circular, os itens aguardam na "Área de Espera".
- **Orientações combinadas** (`services/unit_layout.py`, o mesmo cálculo na capacidade da otimização e no arranjo das unidades de um SKU na bin): além da grade simples nas duas orientações do plano, o arranjo
- **Refazer arranjo das bins** (Endereços → "Refazer arranjo das bins", `bin_content_service.rearrange_contents`): redistribui em lote os saldos pelas bins com a capacidade atual, nos endereços do filtro ou em todos. O conteúdo informado (digitado ou de plano aplicado) só é refeito se marcado. No modal também se escolhem a rotação das unidades, o encaixe (combinado ou padrão, em grade) e o que passa da capacidade: tudo nas bins (a última fica acima de 100%) ou até o topo (o resto fica fora das bins, como excedente; no 3D da filial cada bin mostra o próprio conteúdo e só avisa o excedente). As escolhas ficam salvas (`arr_rotation`, `arr_combine`, `arr_overflow`) e valem também para o recálculo automático do conteúdo.
- **Ajuste do arranjo** (`/locations/arrange-walk`, `services/arrange_walk.py`): como a coleta de medidas, percorre os endereços na ordem e mostra, para cada bin, os SKUs, as quantidades e o desenho do arranjo das unidades, com as bins acima de 100% e o saldo fora destacados em vermelho. "Arranjado" marca o conteúdo como conferido (informado); dá para desfazer. No 3D da filial, cada estante com bin acima de 100% (ou saldo fora) ganha um aviso visível de longe com a quantidade de bins (clicar seleciona a 1ª), e as bins pulsam em vermelho com uma faixa na frente. **Quantidade atual / Lotação máxima** (no Ajuste do arranjo, guardado no aparelho, e no 3D da bin, parâmetro `full=1`): a lotação máxima desenha a bin cheia com a mesma capacidade da conta do conteúdo (encaixe, vão do nível, peso máximo, caixas e peças soltas); com vários SKUs na bin, todos sobem na mesma proporção até 100%.
- **Mudar item de endereço** (`/stock/move`, `services/stock_move.py`): botão "Mover" nos saldos, no endereço e no produto. Escolhe a origem (endereços com saldo ou o padrão), o destino (mesma filial) e o que muda: todo o saldo, só uma parte e/ou o endereço padrão, juntos ou separados. **Excluir endereço com itens** (`/locations/{id}/delete`): mover tudo (saldo e padrão) para outro endereço, deixar em Saldos sem endereço ou apagar o saldo. O conteúdo das bins usa o encaixe geométrico quando a bin tem medidas (o volume cadastrado não corta antes); o peso máximo continua limitando, e o Ajuste do arranjo avisa quando é o peso que limita.
- **Mapa de calor no 3D** (`services/heat_map.py`, chave "Destacar" do `templates/site/view3d.html`: Ocupação, Mapa de calor ou Desligado): pinta cada bin pela movimentação do endereço no histórico de pedidos, em **linhas de pedido** ou **unidades**, e o piso em frente a cada estante pela soma dos endereços dela; as estantes mais quentes (o número é digitado) ganham um aviso. **Período**: toda a base, últimos 30 ou 90 dias dela ou datas escolhidas (`/layout/plan/heat3d.json`), pelas saídas por dia (`PickHistory.flow`); as linhas de pedido por dia só existem nos históricos importados depois que passaram a ser guardadas (antes disso, o período mostra unidades), e os itens aparecem nos endereços de hoje. O histórico é por SKU: a saída de um SKU em vários endereços é dividida na proporção do saldo (sem saldo em nenhum, em partes iguais); SKU sem endereço fica fora do mapa, e a legenda diz quanto. Na filial fictícia, a escala de cores é a da filial real no momento da cópia, para comparar as duas telas.
- **Destacar ocupação no 3D** (`templates/site/view3d.html`): a ocupação de cada bin é quantidade ÷ unidades que cabem nela (encaixe e peso, a mesma conta do conteúdo), não mais o volume cadastrado. Uma faixa (mín.–máx. %, 200 = sem limite) escolhe quais bins destacar, com aviso em cima de cada estante (vermelho acima de 100%, laranja nas outras faixas) e a opção de incluir as com excedente. O painel da bin mostra "qtd / cabem" e quando é o peso que limita. A quantidade considerada pode ser o **saldo atual**, o **nível mínimo** ou o **nível máximo** (`services/level_occupancy.py`, `/layout/plan/levels3d.json`, calculado só quando escolhido): o nível de cada SKU na filial é distribuído pelas bins do endereço padrão (sem padrão, do único endereço com saldo), mesmo sem saldo lá ou com saldo maior que o nível; SKU sem o nível usa o saldo atual, e a tela diz quantos. Só o destaque muda; o que os blocos mostram é o **Estoque representado**: o saldo atual, o nível mínimo ou o nível máximo, com a mesma regra (`/layout/plan/plan3d.json?basis=`, também só quando escolhido). Ele vale para os blocos das bins, os endereços sem bin (direto na estrutura), a cor por ocupação e as embalagens da estante. A tela sempre abre no saldo atual. O conteúdo de um plano aplicado também enche cada bin até o limite físico (o enchimento máximo da otimização só decide quantas bins).
- **Bin aberta em cima:** sem "máximo acima da borda", a carga para na borda; com ele, sobe até esse máximo, limitada ao vão do nível do endereço (o topo da carga chega, no máximo, ao nível de cima; sem folga). O palete fechado (guarda "palete") sem máximo sobe até o vão. O conteúdo das bins, o desenho do arranjo, o 3D, o otimizador e o Pool usam a mesma altura útil, e o Ajuste do arranjo avisa cada bin com carga acima da borda e o porquê (o máximo do tipo).
  1. preenche as **sobras com peças giradas** (faixas encadeadas: uma faixa numa orientação e o resto de novo);
  2. usa o **catavento** na base (quatro blocos nos cantos, alternando a orientação, e um no meio — o arranjo clássico de paletização), quando as peças por lado são poucas o bastante;
  3. com a rotação **"qualquer"**, escolhe camada a camada que medida fica na vertical (ex.: camadas em pé e, na altura que sobra, uma deitada).

  Com a rotação "altura na vertical", só as orientações do plano se combinam. Ex.: base 50 × 50 e peça 20 × 30 → 4 por camada (a grade dava 2). Vários SKUs na mesma bin continuam divididos ao longo do comprimento, cada um em grade numa orientação (aproximação); direto na estrutura, ficam lado a lado na frente (7.2). A paletização sugerida pelas medidas escolhe as caixas por camada que dão o **maior total** com o limite de peso do palete (às vezes menos caixas por camada, com mais camadas); o aviso de lastro maior que a base compara com o máximo geométrico.

---

## 5. Projeto de Filial Nova (greenfield)

Em **Otimização de bins → Projeto de filial nova** (`/optimization/site`) o sistema projeta uma filial do zero. O plano sai com a quantidade de estruturas e de bins, a planta e os endereços.

```mermaid
flowchart TD
    A[Cadastro: Modelos de estrutura\nfrente, profundidade, altura, níveis, vão, carga, custo] --> C
    B[Projeto: Imóvel\ncomprimento × largura × pé-direito, corredores, docas, transversais] --> C
    D[Demanda: produtos\nsaldo ou min/max de uma filial de referência, fator e crescimento] --> C
    C[Planta: fileiras simples/duplas e corredores\nna orientação que comporta mais] --> E[Bins por SKU\ntipo e quantidade]
    E --> F[CP-SAT: módulos por trecho de fileira\ne níveis por tipo de bin]
    F --> G[Endereçamento\nCorredor-Estante-Nível-Posição]
    G --> H(Planta 2D, quantidades, Excel)
    G --> I[Gerar cadastro da filial\nníveis, capacidades, endereços e bins]
```

- **Modelos de estrutura** (`Cadastros → Modelos de estrutura`): cada modelo (a especificação que várias estantes físicas seguem) tem tipo, frente útil, profundidade, altura total, nº de níveis, vão útil por nível, carga por nível e custo. O tipo de estrutura (ver 6.0.9) traz a composição de peças, a aparência no 3D, a condição de armazenagem e a porta (ver 6.0.10).
- **Zonas** (opcional): áreas com orientação de fileiras, largura de corredor, corredores transversais e estruturas permitidas próprias. Há dois modos:
  - **Posicionadas por X/Y:** cada zona é um retângulo em qualquer lugar do imóvel, como um obstáculo (X, Y, comprimento em X, largura em Y; largura vazia = até a parede), e o espaço entre as zonas é a circulação. Uma fileira pode ficar de frente para a borda da zona, e a ponta recebe cabeceira, quando do lado de fora há ao menos um corredor livre (sem parede, outra zona ou obstáculo). Zonas sobrepostas ou fora do imóvel são recusadas com mensagem clara.
  - **Empilhadas:** sem X/Y, as zonas são faixas ao longo do comprimento a partir da frente (docas), separadas por **avenidas** transversais.

  Exemplo de uso: num imóvel estreito com uma fileira só, o corredor termina na parede do fundo e o colaborador vai e volta. Com uma zona de fileiras **perpendiculares** de frente para a circulação, o caminho abre. O ganho de fluxo não entra no cálculo do solver, por isso é uma decisão do usuário. As zonas podem ser definidas na tela ou pela aba **Zonas** da planilha. A planta mostra o contorno e o nome de cada zona posicionada.
- **Áreas bloqueadas (obstáculos)**: escritório, sala, pilar, rampa… informados por posição X/Y, comprimento e largura (em metros, a partir do canto superior esquerdo da planta), na tela ou pela aba **Obstáculos** da planilha. As fileiras que passariam por eles são cortadas (com o afastamento das paredes), e a ponta cortada não recebe cabeceira. A planta, o PDF e o plano mostram o obstáculo.
- **Cabeceiras** (opção do imóvel, ligada por padrão): na ponta de cada trecho de fileira sobra um comprimento menor que um módulo. Um módulo **girado 90°** atravessa a fileira dupla (costas com costas) e aproveita esse espaço, de frente para o corredor transversal ou para uma faixa reservada com pelo menos a largura de um corredor. Pontas encostadas na parede não recebem cabeceira. O solver decide onde vale a pena. Na ponta final do trecho, a cabeceira fica **encostada na fileira** (padrão; a sobra vai para o lado da área livre) ou **alinhada à borda do trecho**, conforme a escolha no imóvel. As cabeceiras recebem estantes `C01`, `C02`… no corredor da fileira, aparecem tracejadas na planta e no PDF, e o plano de montagem indica a posição e para onde fica a frente.
- **Setores** (recebimento, expedição, conferência, embalagem…): na etapa *Zonas e circulação*, informe só o **nome e a área necessária** (opcional: lado mínimo e onde procurar: automático, junto às docas, fundo ou laterais). O sistema testa faixas encostadas nas paredes e cantos em várias proporções e escolhe, do maior setor para o menor, o lugar que **deixa mais posições de estrutura** (empate: o mais perto das docas). O setor entra na planta como área ocupada: corta as fileiras como um obstáculo.
  - Com *Posição fixa*, valem X/Y/comprimento/largura. Também dá para desenhar o setor com o mouse (ferramenta *Desenhar setor*).
  - Os setores aparecem na planta (os automáticos com "Mostrar fileiras"), no resultado, no PDF e no 3D (área verde no piso).
  - Na planilha, use a aba **Setores**. O exemplo *CD com porta-paletes e picking* traz recebimento e expedição.
- **Zona de ouro** (opcional, por modelo de estrutura, em *Cadastros → Modelos de estrutura*): faixa de altura (cm do piso) mais ergonômica para pegar.
  - **Como definir:** arraste no desenho da estrutura (vista de frente, com os níveis em escala e uma pessoa de 1,75 m de referência), puxe as bordas ou mova a faixa; o botão *Sugerir 75–150 cm* preenche o padrão.
  - **Quais níveis contam:** os níveis cuja altura de pega (meio do vão) cai na faixa.
  - **Onde aparece:** com estrela no plano detalhado, na coluna "Zona de ouro" da aba Níveis do Excel e no 3D (faixa dourada e a cor "Zona de ouro").
  - **Na planilha:** colunas *Zona de ouro início/fim (cm)* da aba Estruturas.
- **Posição dos SKUs pela saída (slotting)** — etapa *Posição dos SKUs*. Os mais procurados ficam nos melhores endereços, e os que saem juntos ficam perto.
  - **Dados de saída**, em duas opções:
    1. **Coluna "Saída"** na aba SKUs: você informa a saída de cada SKU no período, em linhas de pedido ou unidades.
    2. **Aba "Pedidos"** com o histórico do período: pedido, SKU, quantidade e, opcional, data. No mapeamento há a opção **Converter quantidades para valor absoluto**, para relatórios em que a saída vem negativa. Ela vem marcada quando a prévia tem negativos; sem ela, linhas negativas são ignoradas. O projeto guarda só o resumo: linhas de pedido e unidades por SKU, e os pares de SKUs que aparecem no mesmo pedido.

    Sem dados, dá para usar o max level como aproximação.
  - **Nota de facilidade de cada endereço:** caminhada em L (pelos corredores) até o **ponto de referência** + uma penalidade, em metros, quando o nível está fora da **zona de ouro** da estrutura. O ponto de referência é, por padrão, o setor de expedição (senão as docas), outro setor ou um X/Y.
  - **Duas zonas de ouro:**
    - **Da pega:** a faixa de altura ergonômica de cada estrutura.
    - **Da caminhada:** as posições até X m do ponto de referência. Sem valor informado, são as mais perto que somam 20% das bins.

    O resultado mostra as saídas em cada uma e nas duas. Na planta, a zona da caminhada aparece como um losango tracejado em volta da referência (distância em L); nos endereços, ícones de estrela (pega) e de pessoa andando (caminhada); no 3D, a cor *Zonas de ouro* (nas duas / só pega / só caminhada / fora). Os modos Por endereço e Pool têm os mesmos dois conceitos.
  - **Ordem de preenchimento:** popularidade **por bin** (muito procurado e pequeno primeiro). Os itens que saem juntos — com suporte mínimo de pedidos e força ≥ 30% — formam grupos que entram em sequência. Um SKU com parceiro já posicionado escolhe o nível com menor *caminhada + força × distância até o parceiro*. A quantidade de estruturas e níveis não muda.
  - **Resultado:**
    - caminhada média por saída, ponderada pela popularidade, comparada à de uma posição ao acaso;
    - curva PQR (linhas de pedido) ou ABC (unidades);
    - parcela das saídas na zona de ouro em relação à parcela de bins nela;
    - distância entre os pares que mais saem juntos, comparada a duas posições quaisquer.

    No 3D, a cor *Curva PQR* e o marcador do ponto de referência. No Excel, colunas de caminhada/zona de ouro (endereços) e saída/PQR (SKUs).
  - **Limite:** pares de SKUs com tipos de bin diferentes dependem de onde o solver pôs os níveis de cada tipo, então podem ficar longe.
  - Todos os projetos de exemplo trazem um mês de pedidos na aba **Pedidos**, com saídas negativas.
  - **Ponto de referência por X/Y com o mouse:** na etapa *Posição dos SKUs* há uma planta. Clicar nela marca o ponto (vira "Ponto X/Y informado"), e o marcador vermelho aparece em todas as plantas do projeto.
- **Custo total**: estrutura ou tipo de bin sem custo informado conta como R$ 0 (como no solver), e o cartão lista os itens sem custo.
- **Letras dos endereços** (no imóvel):
  - *Uma letra por corredor* (padrão): as duas fileiras de frente têm a mesma letra, com estantes ímpares de um lado e pares do outro.
  - *Uma letra por rua/fileira*: fileiras de frente uma para a outra têm letras diferentes (ex.: a rua X fica de frente para a Y, comum em CDs), com estantes 01, 02, 03… ao longo da fileira.

  - **Ruas em serpentina** (opção do modo por rua): a rua do outro lado do corredor é numerada ao contrário. B-01 fica de frente para o fim da A, e o separador desce uma rua e volta pela outra, sem voltar vazio ao início. A mesma opção existe na caminhada estimada dos modos Por endereço e Pool.

  Na planta, no PDF e no 3D, os corredores aparecem como "Ruas X | Y". Na planilha, é o campo *Endereçamento (corredor/rua)* da aba Imóvel. Nos modos Por endereço e Pool, a opção *Letras por rua* da posição pela saída faz a caminhada estimada entender que duas ruas dividem um corredor.
- **Peso**: com "Respeitar peso", o solver dimensiona os níveis pela carga máxima da estrutura (peso médio das bins de cada tipo e, se ainda faltar lugar, o da bin mais pesada). A alocação confere o peso bin a bin e, se precisar, usa um nível livre de estrutura compatível.
- **Quantidade de estruturas**: para cada estrutura você escolhe *Otimizar quantidade* (o sistema decide, com mínimo/máximo opcionais), *Quantidade fixa* (por exemplo, estruturas já compradas: o plano mostra a sobra ou a falta) ou *Não usar*.
- **Objetivo e desempates definidos pelo usuário**: escolha o objetivo e até 3 desempates em ordem, entre menos módulos, menor custo total (estruturas + bins), menos metros de fileira, menor custo de estruturas, menor custo de bins, menos bins e menos níveis ocupados. Guardar toda a demanda vem sempre em 1º lugar. Cada critério só desempata as soluções empatadas no anterior. Sem desempate escolhido vale o padrão do objetivo e, por último, menos níveis ocupados. Se algum critério depende das bins, o solver também escolhe as bins de cada SKU. O resultado lista o valor alcançado em cada etapa.
- **Regras**: tipos de bin permitidos, enchimento máximo da bin, folga acima da bin e entre bins, aproveitamento da frente do nível, rotação, um tipo de bin por SKU e peso (da bin e da carga do nível). Cada nível recebe um único tipo de bin, e as bins maiores ficam nos níveis de baixo.
- **Importar dados da filial nova**: no projeto, *Baixar modelo* gera um Excel já preenchido com os dados atuais. Ele tem as abas **Imóvel** (campo/valor, em metros), **Estruturas** (medidas em cm; modo *Otimizar*, *Fixa* ou *Não usar*; qtd. fixa, mínimo e máximo), **Bins** (os códigos novos são cadastrados) e **SKUs** (SKU, produto, material, dimensões, peso, **saldo, min level e max level da filial nova**). Todas as abas são opcionais e podem ter qualquer nome e colunas em qualquer ordem: ao enviar, abre a tela de **mapeamento**, onde você escolhe a aba de cada tipo de dado e a coluna de cada campo, com prévia das linhas. As sugestões vêm dos nomes das abas e colunas e do mapeamento usado na última importação do projeto. Um CSV é lido como uma aba só. Os SKUs ficam no projeto, sem alterar produtos ou saldos, e a fonte da demanda passa a ser *Arquivo importado*. Dimensões vazias vêm do cadastro de produtos quando o SKU existe, e SKUs repetidos têm as quantidades somadas. Assim não é preciso ter uma filial existente como referência.
- **Custos**: estruturas têm *custo por módulo* e tipos de bin têm *custo por bin* (num compartimento sem custo próprio, vale o custo da bin pai ÷ compartimentos). O objetivo **Menor custo total (estruturas + bins)** deixa o solver escolher também as bins de cada SKU, entre as melhores opções, pesando o custo delas contra o das estruturas que ocupam. O plano mostra o custo das estruturas, o das bins e o total.
- **Projetos de exemplo**: na tela de projetos há um catálogo de exemplos. Cada um mostra a planta antes de otimizar e tem os botões *Planilha* (download) e *Criar projeto*. Os exemplos são: *Galpão médio de picking*; *Fileiras nas paredes + escritório no canto* (5 zonas posicionadas por X/Y: fileiras perpendiculares nas paredes e junto ao escritório, fileiras horizontais no meio); *Imóvel estreito com avenida no fundo*; *CD com porta-paletes e picking* (zonas com corredores de 3,2 m e 1,2 m, itens volumosos em palete — um palete de 15 cm aberto em cima, com a carga até 135 cm acima da borda); *Loja com câmaras refrigeradas* (zona de seco e zona de câmaras de armazenagem com porta de giro de 2 folhas e corredor de 2 m; laticínios e frios com a condição Refrigerado, que só vão para as câmaras). Os dados ficam em `services/site_examples.py`, e as planilhas em `samples/exemplos/`, geradas por `python scripts/generate_site_seed.py` ou na hora, se faltarem. Ao importar uma planilha com a aba Estruturas, as estruturas que não estão nela ficam como "Não usar" no projeto.
- **Plano detalhado de implantação** (botão *Plano detalhado* no resultado, com download em **Excel** e **PDF**). Usa o mesmo plano aprovado na tela e traz:
  - cabeçalho com imóvel, demanda, regras e a ordem de prioridade dos critérios;
  - indicadores;
  - planta vista de cima;
  - **lista de compras** (estruturas e bins, com custo unitário e total; compartimentos viram as bins inteiras a comprar);
  - **passo a passo** em fases: 1. compras, 2. montagem de cada estante (fileira, lado do corredor e posição X/Y em metros a partir das paredes), 3. configuração dos níveis (tipo e quantidade de bins por nível) e etiquetagem, 4. abastecimento de cada endereço (bins, SKU e unidades), 5. pendências (SKUs não alocados);
  - tabelas de montagem, níveis, endereços e SKUs.

  Na tela, o checklist fica salvo no navegador e tem filtro. O Excel traz uma aba por seção, com a coluna "Feito".
- **Sugerir redução da demanda**: quando a demanda não cabe (ou para ver o limite), o botão *Sugerir redução da demanda* (etapa Demanda) calcula:
  - o **maior fator de demanda que cabe inteiro**, por busca binária com o solver;
  - **limites por SKU**: quanto de cada SKU cabe mantendo o fator atual;
  - os SKUs que mais consomem espaço e as estruturas que limitam.

  Você aplica o fator ou os limites com um clique. Os limites ficam salvos no projeto, a etapa Demanda avisa que estão ativos e o botão *Remover limites* os desfaz. Os SKUs limitados aparecem no resultado com a nota "redução da demanda".
- **Planta com medidas e edição com o mouse**: nas etapas *Imóvel* e *Zonas e circulação* aparece o desenho da planta em escala, com as cotas de comprimento e largura, as docas, as faixas reservadas, as zonas e os obstáculos. As caixas *Mostrar planta* e *Mostrar fileiras* (a planta que o servidor calcula para os valores do formulário, sem salvar) ficam lembradas no navegador. Na etapa Zonas há três ferramentas:
  - **Selecionar:** arraste para mover, use o canto para redimensionar e *Delete* para excluir;
  - **Nova zona:** arraste na planta para desenhar;
  - **Novo obstáculo:** arraste na planta para desenhar.

  Os valores (múltiplos de 0,1 m) vão direto para as tabelas, e vice-versa. Ao mover uma zona empilhada, ela passa a ser posicionada por X/Y.
- **Medidas nas plantas**: em todas as plantas aparece o seletor *Medidas*, com três opções:
  - **Ocultar:** sem medidas;
  - **Resumo:** só o tamanho do imóvel, ex.: 24 × 26 m;
  - **Completas:** cotas ao longo de toda a planta. Há a cota total e a cota encadeada nas bordas de cima (X) e da esquerda (Y), com as bordas de zonas, obstáculos, docas, avenidas e corredores. Também mostra o tamanho e a posição de cada zona e obstáculo.

  Em *Completas*, escolha também onde ficam as cotas:
  - **Por fora:** cotas encadeadas em volta da planta;
  - **Por dentro:** cada zona e obstáculo traz o próprio comprimento e largura, rente às bordas de baixo e da direita. É a melhor opção para criar zonas e obstáculos. Na etapa Zonas, a forma selecionada, a que está sendo desenhada e a que está sendo arrastada também mostram, em laranja e atualizada ao vivo, a distância até a vizinha mais próxima nos quatro lados. A vizinha pode ser uma zona, um obstáculo, a borda da zona que contém a forma ou a parede.

  O seletor está nas etapas Imóvel e Zonas, no resultado, no plano detalhado e no catálogo de exemplos. A escolha vale para todas as plantas, fica salva no navegador e também vale para o **PDF** (`plan.pdf?dims=none|summary|full&pos=out|in`).
- **Ocupação das bins** (além da ocupação dos níveis): volume dos produtos ÷ volume útil das bins alocadas. Aparece em vários lugares:
  - no total (cartão do resultado);
  - por tipo de bin, ao lado do *uso das posições*, que é bins alocadas ÷ posições reservadas nos níveis;
  - por SKU e por endereço;
  - no plano detalhado, no Excel e no PDF.

  Nos modos *Por endereço* e *Pool*, o indicador "Enchimento médio" passou a se chamar **Ocupação das bins** (antes → depois). No Pool, o "depois" conta só as unidades que o plano guarda em bins; SKUs sem bin não entram, e antes faziam a ocupação passar de 100%.
- **Arranjo 3D** (botão *Ver em 3D* no resultado e no plano detalhado; `/optimization/site/{id}/3d`): mostra a filial em 3D, com piso, corredores, zonas, obstáculos, estantes com os níveis e **cada bin no seu lugar**. Os dados vêm do mesmo plano exibido na tela (`plan3d.json`).
  - **Cores:** por tipo de bin, por ocupação das bins (vermelho → verde), por estrutura ou por SKU.
  - **Filtros e cortes:** filtro por corredor e corte por altura, para ver os níveis de dentro.
  - **Busca e seleção:** busca por SKU ou endereço (destaca as bins). Clicar numa bin mostra o endereço, o SKU, o tipo de bin, a ocupação e a estante.
  - **Exibição:** liga/desliga bins, estruturas e paredes, e vistas 3D, de cima e de frente.
  - **Simular caminhada:** anima a separação de um pedido ou de um dia da aba Pedidos (ver 6.0.1), com até 4 separadores (lista, serpentina, otimizada e lote), e grava em vídeo. **Tela cheia** no canto da vista.
  - **Navegação:** a roda aproxima em direção ao ponto sob o mouse. Perto do alvo, o zoom continua avançando dentro do imóvel, e a câmera não atravessa o piso. O duplo clique centraliza a câmera no ponto clicado.

  Usa Three.js (CDN jsdelivr, versão fixa). Lógica da geometria em `services/site_3d.py`.
- **Cenários**: duplique o projeto para comparar alternativas (outro imóvel, outras estruturas, outro fator de demanda).
- **Saídas**: indicadores, planta vista de cima, quantidades por estrutura e por tipo de bin (incluindo as bins pai dos compartimentos), situação de cada SKU, lista de endereços e o plano detalhado (tela, Excel e PDF). *Gerar cadastro da filial* cria **exatamente o plano exibido**: a filial, as estantes com a estrutura, os níveis (vão e capacidade), os endereços e as bins. Também cadastra os **produtos** que ainda não existem (nome, material, dimensões, peso, min e max level), inclusive os SKUs do arquivo que ficaram fora do plano. Opcionalmente atualiza os produtos existentes com os dados do arquivo, **atribui cada produto aos seus endereços** (saldo zerado ou o saldo do arquivo dividido na proporção do plano) e define o **endereço padrão** (só para quem não tem, para todos ou nenhum).

---

## 5.0 Trajeto e pega no objetivo

- **Projeto de filial nova:** os critérios **Menor caminhada na separação (trajeto)**, **Mais saídas na zona de ouro da pega** e **Menor tempo de separação** podem ser o objetivo ou um desempate.
  - **Trajeto no solver:** cada módulo "custa" a distância do início do trecho de fileira até a expedição. Com sobra de espaço, as estruturas ficam nos trechos mais perto.
  - **Trajeto e pega na posição:** os tipos de bin mais procurados (por bin) ficam com os níveis da zona de ouro e/ou mais perto da expedição. Os SKUs mais procurados ficam nos melhores endereços. A ordem entre os dois decide quem manda.
  - **Resultado:** os valores alcançados aparecem na lista de etapas do solver, marcados "posição dos SKUs".
- **Pool:** caminhada, zona de ouro da pega e tempo também aparecem como **desempate** (além de objetivo), junto com bins, volume, largura, movimentações e custo. Na heurística do pool, cada desempate escolhido entra logo depois do objetivo na escolha do endereço e da bin de cada SKU (antes, a heurística só seguia o objetivo). Caminhada/pega/tempo no desempate ligam a posição pela saída (usam o histórico de saídas), nos dois motores. Como a heurística decide SKU a SKU, o total do objetivo pode variar um pouco com o desempate (no exemplo do galpão médio, "menos bins": 536 bins sem desempate, 537 com caminhada — que caiu de 59,6 para 49,6 km no mês — e 526 com zona de ouro, que subiu de 79% para 95% das saídas).
- **Por endereço:** os produtos ficam nos endereços, então caminhada/pega não entram no desempate; "Maior ocupação" é o mesmo cálculo de "Menos volume" e por isso não se repete na lista.

  No exemplo do CD, com o mesmo número de módulos, a caminhada média caiu de 31,7 m para cerca de 21,5 m e as saídas na zona de ouro da pega subiram de 62% para cerca de 68%.
- **Pool:** objetivos **Menor caminhada na separação**, **Mais saídas na zona de ouro da pega** e **Menor tempo de separação**. Exigem o histórico de saídas da filial e aceitam os dois motores (ver [Separação no motor exato](#502-separação-no-motor-exato-pool)). No exemplo do CD, com pega, 93% das saídas ficam na zona de ouro.
- **Por endereço:** os produtos ficam nos endereços. Para trajeto e pega valem as trocas sugeridas da posição pela saída, ou o Pool.

## 5.0.1 Objetivos de maximizar: ocupação, capacidade e tempo

Alguns objetivos são melhor pensados como "o maior possível". Todos entram como objetivo ou desempate, nas mesmas telas dos demais.

- **Maior ocupação das bins** (Por endereço, Pool e a escolha das bins do projeto): ocupação = volume das unidades ÷ volume das bins. Como as unidades guardadas são as mesmas, a ocupação sobe exatamente quando o volume das bins cai, então o motor usa o mesmo cálculo de **Menos volume de bins**; o nome existe para quem pensa em ocupação (o indicador "ocupação antes → depois" do resultado mostra o ganho). Os dois dão o mesmo plano.
- **Maior capacidade do imóvel** (projeto de filial nova, critério `capacity`): em vez de usar só o necessário, enche o imóvel com o máximo de **níveis de armazenagem** (as estruturas que couberem, até o máximo de cada uma), atendendo à demanda. O resultado mostra os níveis totais e quantos ficam livres; o custo vira o desempate padrão (a forma mais barata de chegar à capacidade máxima). No exemplo do galpão médio: 344 níveis com o objetivo "menos módulos" e 4.896 com "maior capacidade".
- **Quanto posso crescer?** (botão no resultado do projeto, quando a demanda atual cabe): busca com o próprio otimizador o maior fator de demanda que ainda cabe com as estruturas e o imóvel atuais (todos os SKUs crescendo na mesma proporção, até 8× a atual) e mostra os níveis livres e o que limita (estruturas no máximo). *Aplicar fator* grava o fator e reotimiza. É a folga de crescimento. A busca (e a **Sugestão de redução da demanda**, que usa o mesmo mecanismo) **roda em segundo plano**: a tela mostra a rodada em andamento ("rodada 3 de 9"), o tempo decorrido e o botão **Cancelar** (cancelando no meio, mostra o melhor fator achado até ali). Para ser rápida, a rodada do plano atual tem tempo limitado (nunca "sem limite") e as rodadas de teste fazem só a 1ª tentativa de peso — ficam conservadoras: se uma rodada de teste cabe, a otimização completa também cabe. Em projetos com muitos SKUs e objetivo de custo ou capacidade, ainda pode levar de 1 a 2 minutos.
- **Menor tempo de separação** (Pool `min_time` e projeto `time`): como a caminhada, mas um item fora da zona de ouro da pega "custa" o tempo extra informado (**Fora do ouro, s por item**), convertido em metros pela **velocidade de caminhada**: metros equivalentes = s × m/s. A caminhada pura (`min_walk`) usa o valor fixo "Pega fora vale (m)". O resultado traz o **Tempo estimado por saída** (s) = caminhada média ÷ velocidade + parcela fora da zona de ouro × s por item, antes → depois (Pool e Por endereço) e na lista de etapas do projeto ("s por saída").

Já existem, sem precisar de objetivo novo: **ponderar pela saída** (medida *Unidades* em vez de *Linhas de pedido* na posição pela saída) e **níveis livres** (o critério "menos níveis ocupados").

## 5.0.2 Separação no motor exato (Pool)

Os objetivos de caminhada, zona de ouro e tempo, esses critérios no desempate e a **posição pela saída** ligada com qualquer objetivo aceitam o motor **Exato** (`services/pool_parts.py` e `services/or_engine.solve_pool`).

- **O que ele minimiza:** a soma, por SKU, de *procura × nota do endereço de cada unidade*. A nota é a mesma da heurística (caminhada + o que vale a pega fora do ouro). Endereço sem posição conhecida recebe a pior nota do escopo.
- **Ordem dos critérios:** guardar tudo → objetivo → desempates escolhidos → posição pela saída → movimentações, bins, volume, largura e custo.
- **Como calcula:** parte da heurística e melhora o plano **por partes**: 5 a 24 SKUs de cada vez, com as bins deles e algumas livres, resolvidos juntos pelo CP-SAT. Assim acha as trocas que a heurística, SKU a SKU, não vê. Em escopos pequenos (até 3.000 combinações SKU × grupo de bins), metade do tempo vai para o modelo completo, que pode provar o ótimo. Nos maiores, o resultado é "melhor no tempo limite". O plano nunca fica pior que o da heurística nos critérios escolhidos.
- **Sem limite de tempo:** em escopos pequenos vai até provar o ótimo; nos maiores, as partes crescem (até 40 SKUs) e a busca para quando não acha mais melhora. Dá para terminar antes (5.0.3).
- **Não entra no Exato:** *Deixar perto os itens que saem juntos* (a distância depende do lugar dos dois SKUs ao mesmo tempo). O resultado avisa.
- **Na tela:** o motor fica logo abaixo do objetivo. Ao escolher um objetivo ou desempate de separação, a Heurística vem marcada; ao trocar para o Exato, aparecem os avisos. Com a posição pela saída ligada e um objetivo de bins, o motor marcado continua valendo.
- **Ganho medido** (filiais simuladas, 15 s, sem pares): caminhada média de 10,6 para 8,6 m com 500 endereços e 350 SKUs, e de 14,8 para 13,5 m com 1.500 endereços e 1.000 SKUs.

## 5.0.3 Cálculo em segundo plano (motor exato)

Por endereço e Pool com o motor **Exato** calculam em segundo plano (`services/calc_jobs.py`). O que termina em até 1,5 s abre direto; senão aparece a tela de andamento (`/optimization/calc/<token>`), com os critérios na ordem, o melhor valor, o da heurística, o mínimo possível e há quanto tempo foi a última melhora.

- **Avançar etapa:** fixa o melhor valor do critério atual e passa ao próximo. Os seguintes não pioram o valor fixado.
- **Terminar agora:** para tudo e mostra o melhor plano encontrado. **Cancelar:** descarta o cálculo.
- **Separação em escopo grande:** todos os critérios melhoram juntos, por partes, então só há Terminar agora e Cancelar.
- **Sair e voltar:** o cálculo continua com o navegador fechado. O aviso **Calculando** no topo de todas as telas leva de volta ao andamento e vira **Resultado pronto**, em qualquer aparelho com o mesmo login.
- **Limites:** um cálculo por vez para cada usuário; fica na memória do servidor (reiniciar ou publicar uma versão nova perde o cálculo); o resultado espera até 24 h. Se os dados mudaram durante o cálculo, o resultado abre, mas o Aplicar pede para otimizar de novo.
- **Resultado interrompido** não entra no cache: analisar de novo calcula de novo.
- **Tolerância por etapa** (0 a 20%, padrão 0%): quanto cada critério pode piorar, sobre o melhor valor dele, para melhorar os seguintes. Falta de bin nunca entra. Na separação em escopo grande, a tolerância vale para o critério principal.

O motor conversa com a tela por `services/solve_control.py` (um ContextVar; sem cálculo em segundo plano, o motor funciona como antes).

## 5.1 Tempo limite × solução do solver a qualquer custo

No projeto (etapa Objetivo) e nos modos Por endereço e Pool (motor *Exato*) há a opção **Sem limite de tempo**. Com ela, o solver vai até **provar o ótimo** em cada critério, o que pode levar muitos minutos em escopos grandes.

Com tempo limite, a tela avisa que o resultado pode ser só a melhor solução encontrada ou vir da **heurística**, e o resultado mostra a origem:
- **ótimo comprovado;**
- **melhor no tempo limite (não comprovada ótima),** com os critérios que não chegaram a ser otimizados;
- **heurística:** o solver não achou solução melhor no tempo.

A origem também fica nos resultados salvos (lista, detalhe e comparação). O limite numérico vai de 1 a 3.600 s.

## 6. Telas em passo a passo

As telas de otimização (Por endereço, Pool e Projeto de filial nova) mostram uma etapa por vez:
- **Por endereço e Pool:** Escopo → O que otimizar → Posição pela saída → Restrições.
- **Projeto de filial nova:** Imóvel → Zonas e circulação → Estruturas → Demanda → Bins e regras → Posição dos SKUs → Objetivo.

A barra de etapas é clicável, há botões Anterior/Próximo e a etapa atual é lembrada durante a sessão. Se faltar um campo obrigatório numa etapa escondida, a tela abre essa etapa. Depois de rodar, a tela abre na última etapa, com o resultado logo abaixo. O componente é genérico (`data-stepper` + `.nk-step` em `templates/base.html`).

## 6.0 Relatório de SKUs: popularidade e afinidade

Fica em `/optimization/site/{id}/skus` no projeto (link no cartão *Posição dos SKUs* e na etapa) e em `/optimization/slotting/skus?branch_id=…` nas filiais existentes (link no histórico de saídas). Também sai em **Excel**, com as abas SKUs, Pares e Resumo.

- **Por SKU:**
  - linhas de pedido (visitas ao endereço), unidades, % das saídas e % acumulado, curva PQR e % dos pedidos;
  - **onde está:** endereço, caminhada até a referência, zona de ouro da pega e da caminhada;
  - **sai junto com:** os parceiros mais frequentes, com pedidos juntos, força e lift.
- **Pares que mais saem juntos:**
  - **força:** fração dos pedidos do menos vendido em que os dois aparecem juntos;
  - **lift:** quantas vezes saem juntos mais do que sairiam por acaso (1 = acaso).

## 6.0.1 Simulador de trajeto pelos pedidos

Fica em `/optimization/site/{id}/routes` no projeto (link no cartão *Posição dos SKUs*) e em `/optimization/slotting/routes?branch_id=…` nas filiais existentes (link no histórico de saídas). Usa uma **amostra de até 3.000 pedidos**, guardada ao importar a aba Pedidos, com a **quantidade de cada item**. Históricos enviados antes desta versão precisam ser importados de novo (sem as quantidades, cada linha conta como 1 peça).

**Data do pedido e simulação de um dia inteiro:** a aba Pedidos aceita a coluna **Data** (opcional; AAAA-MM-DD, DD/MM/AAAA, DD.MM.AAAA ou, em inglês, MM/DD/AAAA). Com ela, a amostra guarda **dias inteiros** (do mais recente para trás, até 3.000 pedidos; dias com mais de 5.000 pedidos ficam fora) e o simulador mostra o cartão **Simulação por dia**: para cada dia, pedidos, linhas, peças, quilômetros e **horas de separação** nas três rotas e o ganho da otimizada. Clicar no dia filtra a lista de pedidos; **Simular o dia em 3D** abre a caminhada com todos os pedidos do dia em sequência (um separador por rota, saindo e voltando à referência a cada pedido; o painel mostra em que pedido ele está). Na caminhada 3D, *Simular: um pedido / um dia inteiro* troca entre os dois modos. Sem a coluna Data, a amostra continua sendo de pedidos sorteados (só a simulação por pedido). Históricos enviados antes desta versão precisam ser importados de novo para ter as datas — exceto nos **projetos criados a partir de um exemplo**: ao iniciar, o app reconhece o exemplo (pelos pedidos ou pelos códigos dos SKUs) e reimporta a aba Pedidos dele com as datas, sem mexer no resto do projeto (`site_examples.refresh_example_orders`).

Cada pedido sai do ponto de referência, passa por um endereço de cada SKU (o mais perto da referência) e volta. São três rotas no mesmo plano (a 4ª, **Lote**, junta vários pedidos num trajeto; ver *Separação em lote*):
- **Lista:** na ordem dos endereços, como a lista de separação costuma sair. Mostra o efeito da numeração (por exemplo, a serpentina).
- **Serpentina:** rota em S, com os corredores em ordem e alternando o sentido. São testadas as duas ordens dos corredores (do primeiro ao último ou o contrário) e os dois sentidos de entrada no primeiro, e fica a de menor caminhada: o separador entra e sai pela ponta que for melhor.
- **Otimizada:** a melhor entre vizinho mais próximo + 2-opt e as outras duas.

**Distância:** com planta (o projeto ou a planta desenhada da filial), é o **menor caminho no piso livre** (`services/walk_net.py`):
- dentro do corredor, pelo eixo; para trocar de corredor, sai pela ponta ou por uma passagem/transversal;
- fora dos corredores, contorna as fileiras, as cabeceiras e os **obstáculos** pelos cantos (nunca atravessa uma estrutura). Vãos menores que 80 cm (costas com costas) não servem de passagem; setores (expedição, recebimento…) são áreas por onde se anda;
- respeita a **mão única** dos corredores marcados assim na planta da filial;
- sem planta (filial existente sem desenho), a distância é a estimada pelo endereço.

**Tempo:** tempo do pedido = caminhada ÷ velocidade + paradas × **tempo por parada** + peças × **tempo por peça** + itens fora da zona de ouro da pega × **s por item fora do ouro** + peças fora da zona de ouro × **s por peça fora do ouro** + o **tempo das portas** abertas (ver 6.0.10). Todos são editáveis na tela; os valores iniciais ficam em **Configurações → Simulação de separação** (de fábrica: 1 m/s, 10 s, 2 s, 5 s por item e 0 s por peça) e valem no simulador, na caminhada 3D, no resultado das otimizações (velocidade e fora do ouro do objetivo "Menor tempo" e da simulação hoje × proposta) e nos projetos novos. A velocidade do vídeo e a câmera iniciais da caminhada 3D também ficam lá. Mudar numa tela não altera o padrão; a tela mostra o tempo médio por pedido de cada rota, o tempo de pega e o total em horas.

**Uma parada por módulo:** endereços do pedido no mesmo módulo (mesma estante, mesmo ponto de parada) são **uma parada**: o separador não sai e volta, e o tempo fixo da parada conta uma vez (as peças e os itens fora do ouro de todos os endereços somam). A zona de ouro da pega de cada endereço vem da estrutura da estante e do nível onde as bins estão de fato (nível extra, excedente ou, no endereço genérico da estante, os níveis que as bins ocupam).

**Resultado:** caminhada média por pedido e por linha, mediana e 90º percentil, total, e quanto a rota otimizada economizaria. No projeto, a planta desenha as três rotas do pedido escolhido, com as paradas numeradas. No exemplo de galpão médio com letra por rua, a lista sem serpentina anda cerca de 4% mais que a rota em S; com serpentina, a lista praticamente coincide com ela.

**Caminhada em 3D e vídeo** (botão *Ver caminhada em 3D / gravar vídeo* no simulador ou *Simular caminhada* no Arranjo 3D; dados em `/optimization/site/{id}/routes3d.json`):
- **Separadores animados:** um boneco com carrinho anda pelos corredores, para em cada endereço e pega o produto. As bins do endereço se acendem na cor de quem pegou.
- **Rotas:** uma rota (lista, serpentina, otimizada ou lote) ou **as quatro ao mesmo tempo**, lado a lado, para ver qual termina antes. O trajeto já percorrido fica em cor cheia; o restante, claro.
- **Painel dos separadores** (no alto da vista, recolhível pela seta; a escolha fica lembrada no navegador):
  - **cabeçalho:** o pedido (ou o dia: pedidos, linhas e peças), a hora do dia e o tempo de simulação, com rótulo;
  - **um bloco por separador**, na cor dele:
    - *Agora*: o que ele separa (o pedido "3 de 48" ou, no lote, o trajeto "4 de 42" com os pedidos dele) e o que
      está fazendo: pegando um endereço, andando para o próximo, voltando à referência, aguardando a liberação de um
      pedido (com o horário), aguardando completar o lote (com o horário de saída) ou terminou;
    - *No dia* (ou *No pedido* / *No trajeto*): metros, paradas e peças feitos do total.
  - O vídeo grava o painel completo, mesmo recolhido (2 linhas por separador).
- **Lista de paradas:** de um separador, escolhido em *Paradas de* quando há vários; no dia inteiro, agrupada por
  pedido ou, no lote, por trajeto. Risca as paradas já feitas. O tempo de caminhada do vídeo usa a mesma distância da
  simulação (a do painel).
- **Corredores:** o filtro *Corredor* do 3D aceita **vários corredores** (marque um ou mais; *Todos* limpa, *Inverter* troca a seleção).
- **Tempo estimado:** caminhada (m/s) + tempo por parada (s) + **tempo por peça** (s) × peças + **fora do ouro** (s) × itens fora da zona de ouro da pega, todos editáveis. Cada parada (um módulo) dura o tempo fixo mais as peças e os itens fora do ouro dos endereços dela; a lista de paradas e o painel ("pegando …") mostram **todos os endereços** do módulo, as peças, os itens fora do ouro e o tempo de cada uma, e as bins de todos os endereços da parada se acendem. Também há o campo *Fora do ouro (s/peça)*.
- **Controles:** tocar/pausar (barra de espaço), barra para avançar ou voltar e velocidade do vídeo (tempo real a 50×).
- **Câmera:** seguir os separadores (afasta para caberem todos), primeira pessoa, de cima (a rota toda) ou livre.
- **Tela cheia:** botão no canto da vista 3D (Esc volta).
- **Gravar vídeo:** grava do início ao fim, com o painel de distâncias na imagem, e baixa um `.webm` (Chrome, Edge ou Firefox).

### Separação em lote (vários pedidos por trajeto)

- **Simulador de trajeto**: além de lista, serpentina e otimizada, a 4ª rota **Lote** — o separador leva até N
  pedidos do mesmo dia no mesmo trajeto (campo *Pedidos por trajeto*, padrão em Configurações, 2 a 20).
  Agrupamento: o pedido de maior caminhada ainda livre abre o trajeto e entram, um a um, os pedidos que menos
  acrescentam caminhada (entre os 12 de centro mais perto); a rota do trajeto é a melhor entre otimizada,
  serpentina e lista pelas paradas de todos (endereço repetido ou do mesmo módulo = uma parada). A caminhada e as
  paradas do trajeto são divididas entre os pedidos; peças e pega continuam de cada pedido. A tela mostra os
  trajetos por dia, a parte de cada pedido (e o nº do trajeto) e, na planta, o trajeto inteiro do pedido escolhido.
- **Hoje × proposta** (resultado do Por endereço e do Pool): interruptores **Lote hoje** e **Lote na proposta**
  (com *Pedidos por trajeto (lote)* na etapa Posição pela saída). Dá para comparar sem lote nos dois, com lote nos
  dois ou só de um lado; os números trocam na hora (as quatro combinações já vêm calculadas).
- **Caminhada em 3D**: o 4º separador, **Lote** (roxo), em "Comparar as 4" ou sozinho. Num pedido, ele faz o trajeto
  inteiro em que o pedido caiu (com os outros pedidos do mesmo dia, listados no painel); no dia inteiro, todos os
  trajetos do dia em sequência. *Pedidos por trajeto (lote)* no painel muda o agrupamento. No 3D do hoje × proposta,
  a rota "Lote" põe os dois separadores em lote.

### Horário de liberação dos pedidos

- **Coluna opcional *Liberação*** no histórico de pedidos (Importações → Histórico e aba Pedidos do projeto): o horário
  em que o pedido foi liberado para separação — hora (`08:30`), data e hora ou a hora do Excel; `8:30 PM` também vale. O pedido usa o menor
  horário entre as linhas dele; **pedido sem horário em nenhuma linha = disponível desde o início do dia**. Sem a coluna
  Data, a data que vier junto com a liberação vale como data do pedido.
- **Fuso horário do relatório**: ao conferir as colunas (Importações → Histórico e aba Pedidos do projeto), escolha o
  **Fuso do arquivo** e **Converter para**. Sem escolher o fuso do arquivo, nada é convertido. Vale para as colunas Data
  e Liberação; a tela mostra um exemplo com a amostra, e a mensagem final diz quantos pedidos mudaram de data.
  - **A data muda junto** quando a conversão passa da meia-noite: 05/10 01:30 em UTC = 04/10 22:30 em Brasília.
  - **Data e hora em colunas separadas**: a hora da Liberação é lida junto com a Data da mesma linha (ou, sem ela, com
    a data do pedido em outra linha), e a data do pedido é corrigida.
  - **Liberação com data própria, diferente da coluna Data**: cada coluna é convertida sozinha.
  - **Data sem horário** não muda: sem saber a hora, não há como dizer se o dia virou. Horário sem data nenhuma muda só
    a hora, com a diferença entre os fusos no dia da importação.
  - Os fusos por região seguem o horário de verão de cada data; os de deslocamento fixo (UTC−3 etc.), não. No dia em
    que o relógio atrasa, a hora que se repete é lida como a primeira (ainda no horário de verão); no dia em que
    adianta, a hora que não existe é lida com a diferença de antes da virada.
  - Pedido com várias linhas usa a primeira liberação, comparando data e hora já convertidas.
- **Exemplos**: a aba Pedidos das planilhas de exemplo traz a Liberação (ondas das 7h às 17h, mais pedidos de manhã;
  ~8% sem horário). Projetos e históricos criados de um exemplo antes disso recebem os horários ao iniciar o app.
- **Opção "Considerar o horário de liberação"** (simulador de trajeto, hoje × proposta e dia inteiro em 3D): só pode
  ser ligada quando o histórico tem a coluna mapeada (sem ela, aparece desativada com o motivo). Ligada, um separador
  faz os pedidos de cada dia na ordem em que foram liberados, a partir do 1º horário do dia; sem pedido liberado, ele
  espera (ocioso). O lote só junta pedidos já liberados quando o trajeto sai. A tela mostra o início e o término de
  cada dia, a espera média do pedido (da liberação até ficar pronto) e o tempo ocioso; no 3D, os separadores esperam
  na referência ("aguardando liberação").
- **Espera p/ agrupar (min)** (simulador de trajeto, hoje × proposta em *Posição pela saída*, 3D e Configurações →
  padrão): só com o horário de liberação. A janela conta da liberação do 1º pedido do lote (o mais antigo na fila):
  o separador parado não sai com esse pedido — espera os próximos e sai quando o lote completa ou quando a janela
  acaba, com os pedidos que tiver. Ao voltar de um trajeto, se o pedido mais antigo já esperou a janela inteira, sai
  na hora. 0 = sai na hora com os já liberados. A espera conta como tempo ocioso e aparece nos insights do lote
  (minutos por dia parados à espera de pedidos).
- **Insights de ociosidade** (simulador de trajeto, com a opção ligada): tempo ocioso por dia e % do turno, maior
  intervalo ocioso e quantas pausas de 15 min ou mais por dia, espera média na fila (e o percentil 90), o pior
  horário de fila, um gráfico da ociosidade por hora do dia (os 3 horários mais ociosos em destaque), a tabela por
  hora (pedidos e trabalho liberados, trabalhando, ocioso, ocupação, espera e quantos separadores dariam conta do
  trabalho liberado na hora), os dias mais e menos ociosos e recomendações em texto (janelas ociosas, fila, horário
  mais carregado, folga da equipe e o efeito do lote).

## 6.0.2 Resultados salvos e comparação

Cada execução de otimização fica guardada (tabela `optimization_runs`): Por endereço, Pool e Projeto de filial nova. Ficam os parâmetros, os indicadores (antes → depois, ou o valor no projeto), as situações e os detalhes (linhas da tabela, até 3.000; no projeto também estruturas e bins).
- **Sem duplicar:** a mesma execução (mesmos parâmetros e os mesmos dados de entrada) não é repetida; paginar ou ordenar a tela não cria outro registro.
- **Aba Resultados salvos** (`/optimization/runs`):
  - filtro por modo, filial e texto;
  - nome/observação em cada resultado;
  - Excel (indicadores, detalhes e parâmetros), reabrir com os mesmos parâmetros e excluir.
- **Comparar:** marque dois ou mais resultados. A tela mostra os indicadores lado a lado, com a diferença em relação ao 1º (verde = melhor, vermelho = pior), e a tabela dos parâmetros que mudaram.
- **Após rodar:** a própria tela do resultado mostra "Resultado salvo como nº …" com o link para comparar.

## 6.0.1.99 Execuções: o plano passo a passo

O **Aplicar** do Pool, da Otimização por endereço, da recomposição, do rearranjo e da proposta combinada **não muda o
cadastro**: cria uma **execução**, a lista dos passos do que foi aplicado (só os SKUs, endereços ou estantes escolhidos).
Cada passo é feito no depósito e apontado na tela, no celular, e **só então** o cadastro muda (saldo, bins, conteúdo,
endereço padrão, níveis, estrutura, planta). Fica em *Otimização de bins → Execuções* (`/optimization/executions`).

- **Um passo por vez:** de onde tirar, quanto, onde guardar e em qual bin. **Feito** grava e mostra o próximo.
  Tocar num passo da lista abre aquele passo.
- **Ordem:** cada passo guarda de quais depende (a bin de destino precisa estar livre, a bin precisa ter chegado…).
  O que depende de um passo pulado ou com problema fica **em espera** e não pode ser apontado antes dele.
  Na recomposição, a estante que usa peças de outra espera a que as libera.
- **Problema:** *Quantidade diferente* move as unidades encontradas e deixa o resto no saldo da origem, fora de bin, a
  conferir. *Destino ocupado*, *Item não encontrado*, *Não cabe* e *Outro motivo* não mudam o cadastro. No fim,
  **Retomar os que faltam** volta aos pulados e aos com problema.
- **Duas pessoas ao mesmo tempo:** abrir um passo o reserva para aquele aparelho; o outro recebe o próximo passo livre.
  A reserva se renova com a tela aberta e cai sozinha depois de 10 minutos sem uso, ou no **Parar**.
- **Cadastro mudou no meio** (importação, edição): o passo confere o saldo, as bins e o endereço padrão antes de gravar;
  se mudaram, avisa e não grava nada. Também confere:
  - **a bin de destino:** sem mistura de SKUs, um item que o plano não previa nela recusa o passo; com ou sem mistura, o
    conteúdo mais as unidades do passo precisam caber (100% da bin, com as medidas, as embalagens e o peso de agora).
    Uma execução criada antes desta conferência segue a mesma regra; se não couber, o aviso pede para gerar uma nova;
  - **as bins que entram num endereço (Por endereço):** o que está guardado nele precisa caber nas bins novas, com as
    medidas de agora;
  - **o nível que recebe bins:** a soma não pode passar da capacidade de agora (a calculada ou o limite manual);
  - **a estante a recompor:** as bins dos níveis, com as medidas e as folgas da estante de agora, precisam caber nos vãos
    novos.
  A tela de importação de saldo avisa que há execução em andamento.
- **Sem rede:** a tela só avança depois da confirmação do servidor. Apontar duas vezes o mesmo passo não grava duas vezes.
- **Desfazer último** devolve o cadastro ao que era antes do passo. **Encerrar com pendências** mantém os feitos e
  desiste dos outros. **Voltar passo a passo**, numa execução encerrada, cria a lista de passos da volta.
- **Volta em parte:** devolver menos que o passo pede cria um passo novo com o que falta. A aplicação de origem só fica
  desfeita quando tudo voltar; encerrar a volta com pendências a mantém valendo.
- **Apontar todos como feitos** (*Outras opções*): para quem executou pelo papel ou pela planilha.
- **Execuções sobre os mesmos endereços:** uma execução começada bloqueia outro Aplicar e os desfazeres nos mesmos
  lugares até ser encerrada; uma que não começou é substituída pela nova.
- **Planta:** muda quando todas as estantes de um corredor estão feitas (meio corredor não é um desenho possível).
- **Continuam imediatos:** o *Plano de ocupação* (só grava o max level) e o *Aplicar em Filial Fictícia* (é uma cópia).

Código: `services/plan_steps.py` monta os passos (simula o Aplicar completo e desfaz, para saber o estado final),
`services/plan_exec.py` confere, grava e desfaz cada passo, `routers/executions.py` é a tela. Tabelas `plan_executions`
e `plan_steps`.

## 6.0.2.0 Aplicações: antes e depois, Desfazer e plano de volta

Cada execução encerrada da Otimização por endereço e do Pool fica registrada (tabela `optimization_applies`,
`services/apply_log.py`, rotas `/optimization/applies`).

- **Como grava:** antes do primeiro passo e no encerramento da execução, o sistema lê da filial as bins de cada endereço, o conteúdo de
  cada bin, os saldos, o endereço padrão dos produtos, o vão dos níveis e o "ocupado" dos endereços tocados. Guarda só o que
  mudou (o antes e o gravado de cada endereço, produto e nível alterado). Se nada mudou, não há registro.
- **Antes e depois (medido no cadastro):** nos endereços do escopo da rodada — endereços com saldo, endereços com
  bins, bins cadastradas, bins com conteúdo, volume de bins, volume das bins com conteúdo, largura de frente e
  ocupação (volume dos produtos pelas medidas da unidade × saldo ÷ volume das bins; produto sem medidas não entra).
  Bins, volume e largura seguem as definições da otimização. Ao lado, os cartões **previstos** pela rodada (os da
  tela no momento de aplicar; num Aplicar parcial, o previsto é o do plano inteiro). A tela mostra também quanto
  tempo a cópia e a medição somaram ao Aplicar.
- **Onde ver:** a execução encerrada traz o link da aplicação; a tela da otimização mostra a **última aplicação da
  filial** com o link; a aba **Aplicações** lista todas (filtro por filial).
- **Desfazer aplicação:** volta os endereços alterados às bins, conteúdo e saldos de antes, o endereço padrão (a
  política criada pela aplicação só para o endereço padrão é excluída), o vão dos níveis (a capacidade calculada
  acompanha) e tira os níveis que a aplicação criou e ficaram sem uso. Regras:
  - só desfaz se o que a aplicação gravou continua igual: se um desses endereços, produtos ou níveis mudou depois
    (importação de saldo, edição, outra tela), mostra quais e não altera nada;
  - numa filial, desfaz-se da mais recente para a mais antiga (há uma mais recente valendo: desfaça-a primeiro);
  - as últimas **20** aplicações de cada filial guardam o estado anterior; das mais antigas fica só o antes e depois.
- **Plano de movimentação de volta** (tela, Excel e PDF, no formato do plano de ação): o que fazer no depósito para
  voltar ao estado anterior. Etapa 1: tirar o saldo que sai de cada endereço — direto para o destino quando as bins
  do destino não mudam, senão para a área de espera; etapa 2: trocar as bins (com a bin de antes de cada produto que
  fica) e arrumar o conteúdo dos endereços que só mudaram o conteúdo; etapa 3: da área de espera para o destino;
  etapa 4: o vão dos níveis. Vale também depois de desfeita no sistema, para conferir o depósito.

## 6.0.2.0.1 Aplicar em Filial Fictícia

Na tabela do resultado da Otimização por endereço e do Pool, **Aplicar em Filial Fictícia** (todos, só os completos ou
só os selecionados) abre em outra aba uma cópia da filial com o plano aplicado, para ver como ficaria
(`services/fictitious.py`, `routers/fictitious.py`, rotas `/optimization/fictitious/*`).

- **Só na memória:** a cópia é um banco SQLite em memória no servidor, com os dados da filial. O próprio Aplicar grava
  nela, então o que aparece é o que o Aplicar de verdade faria. A filial de verdade não muda, não entra registro em
  Aplicações e a rodada da tela continua valendo para o Aplicar.
- **O que mostra:** Mapa do estoque, 3D (com planta desenhada), Antes e depois, Endereços, Saldos e Raio-X, as mesmas
  telas do sistema, só para consulta. Editar, importar e as outras telas ficam bloqueados.
- **Deixa de existir** ao sair, fechar ou recarregar a tela. Se o navegador não avisar, some após 30 minutos sem uso; o
  servidor guarda até 6 (abrir mais uma descarta a parada há mais tempo). Só quem criou a vê.
- **Plano incompleto no Pool:** *Todos* e *Só os selecionados* funcionam mesmo com SKUs sem bin suficiente. O que não
  coube aparece fora de bin, no endereço de hoje, e um aviso lista esses SKUs. O Aplicar de verdade continua recusando.
- **De resto, as regras do Aplicar:** não vale para recurso infinito no Pool, e pede para otimizar de novo se os dados
  mudaram depois da rodada.

## 6.0.2.1 Editar no mapa do estoque

No **Mapa do estoque**, a chave **Editar no mapa** (rodapé da barra) liga a edição visual — as mesmas operações do
cadastro do endereço e da capacidade dos níveis, direto no desenho, gravadas na hora (`services/map_edit.py`,
rotas `/layout/edit/*`):

- **Clique num endereço**: painel ao lado com as bins por tipo e por nível — **+ / −**, **↑ / ↓** (leva 1 bin para o
  nível de cima ou de baixo da estante), **Pôr bins** (tipo, nível e quantidade), **Código do endereço** (corredor,
  estante, nível, posição e compartimento — **Renomear** com as regras do cadastro: hierarquia, até 20 caracteres, sem
  conflito; com saldo, o sistema pede confirmação e o saldo continua no endereço; mudando de estante, as bins que estavam em outros níveis da estante antiga voltam para o nível
  do endereço), **Adicionar produto** (veja abaixo), **Excluir endereço** (pede confirmação; com saldo, o saldo é preservado sem endereço — veja abaixo) e
  o link para o cadastro;
- **Clique num nível** (área vazia do nível): uso, capacidade por tipo (limite manual; vazio volta à calculada pela
  estrutura), vão, observação, **Direto na estrutura**, **Adicionar produto**, **Excluir nível** (só sem bins de outros endereços). Um nível que o modelo de estrutura
  tem e a estante ainda não aparece como **nível do modelo** (como no 3D), se couber na altura do modelo; o clique nele
  oferece **Criar nível**;
- **Adicionar produto** (painel do endereço e do nível): SKU e a quantidade em um ou mais níveis da estante. Soma ao
  saldo que o produto já tem no endereço. Nível sem endereço ganha um, com a posição usada nos outros níveis. Grava tudo
  ou nada; avisa se o acondicionamento do produto não combina com o nível e pede confirmação fora da faixa de
  armazenagem. Desfazer tira o saldo, o endereço criado e volta o endereço padrão;
- **Níveis que o endereço ocupa** (painel do endereço de um nível direto na estrutura): quanto do saldo fica em cada
  nível, quanto cabe e quanto falta. **Usar também** faz o endereço ocupar outro nível da estante, como as bins em outro
  nível: o item continua no mesmo endereço, com o mesmo saldo, e o que não cabe no nível dele vai para o outro (seção 7.2).
  Um nível sem endereços passa a ser direto na estrutura; se só existe no modelo de estrutura, é criado;
- **Clique no nome da estante** (abaixo do piso) ou num montante: painel da estante — modelo de estrutura atual,
  travas e níveis (de cima para baixo), com as mesmas operações de *Capacidade dos níveis*:
  - **Modelo de estrutura**: aplicar (folga acima da bin, altura do 1º nível, vão dos níveis = o do modelo, criar os
    níveis que faltam, apagar os limites manuais) ou **remover** (as capacidades ficam como limites manuais). Se o
    modelo novo faz bins deixarem de caber no nível, o sistema **pergunta antes** (elas subiriam pela regra do
    excedente); recusando, nada muda;
  - **Travas**: posição fixa e não recompor, com o motivo (grava exatamente o que está marcado);
  - **Nível novo (reservado)**: código vazio = o próximo acima do último; vão vazio = o do modelo naquela posição (ou o
    do nível de baixo);
  - **Salvar como novo modelo** (só em estante com modelo): cria um modelo de estrutura com a estante como ela está —
    nº de níveis, vão de cada nível e altura do 1º nível atuais (a altura total sobe se 1º nível + vãos passarem da do
    modelo de origem) —, copiando frente, profundidade, tipo, carga, custo, zona de ouro e aparência do modelo de
    origem; a estante passa a usar o modelo novo. O selo **difere do modelo** aparece quando a estante saiu do modelo
    (níveis, vãos ou 1º nível). Desfazer volta ao modelo de origem e apaga o modelo criado (se nenhuma outra estante o
    usa). Fora isso, ajustar uma estante nunca altera nem cria modelo: as diferenças ficam gravadas só nela;
  - **Selecionar os endereços** da estante e link para *Capacidade dos níveis* já filtrada nela;
  - **Shift + clique no nome da estante** soma (ou tira) os endereços dela da seleção; o painel de seleção ganha
    **Modelo de estrutura** e **Travas** para todas as estantes da seleção (rotas `/layout/edit/bay*`);
- **Arrastar** um endereço (as bins do nível dele) ou um bloco de bins em outro nível para **outro nível da mesma
  estante** ou para **outro endereço** (as bins mudam de dono): o painel confirma o tipo e a quantidade;
- **Shift + clique** soma/tira endereços da seleção; **Shift + arrastar** seleciona uma área: **pôr / tirar N bins do
  tipo**, **deixar só N bins do tipo**, **tirar todas as bins** e **excluir** (com ocupados na seleção, lista-os e pede confirmação; confirmado, o saldo deles vai para
  *Saldos sem endereço*);
- **Desfazer** (botão ou Ctrl+Z): antes de cada ação o sistema guarda uma foto das estantes afetadas (endereços, bins,
  conteúdo das bins, níveis, capacidades, estrutura e travas) e desfazer volta a estante exatamente como estava — inclusive os
  níveis criados pelo excedente. Ficam as últimas 20 ações por usuário, na memória do servidor.

Depois de cada ação valem as regras de sempre — o excedente do nível sobe (nível de cima ou nível dedicado), a
estrutura acompanha a bin mais alta, o conteúdo das bins e a ocupação são recalculados — e a mensagem diz o que
aconteceu, com os avisos de capacidade. Ação impossível (ex.: levar bins para um nível cheio) aparece em
**vermelho** e não altera nada.

**Saldos sem endereço** (`/stock/pending`, tabela `unaddressed_stock`): ao excluir um endereço com saldo, cada item
(SKU + quantidade) fica guardado com o endereço antigo. A tela — acessível pelo *Painel → Pendências de cadastro* e
pelo botão em *Saldos* — permite **Endereçar** (informe o endereço da mesma filial/armazém e, se quiser, só parte da
quantidade; o saldo soma ao que já estiver lá) ou **Descartar**. Desfazer a exclusão no mapa devolve o saldo ao
endereço e tira a pendência — se ela já foi endereçada ou descartada, o desfazer é recusado.

## 6.0.3 Planta desenhada das filiais existentes

O cadastro de uma filial tem só os endereços. A **Planta da filial** (`/layout/plan`, botão no *Mapa do estoque* e na etapa *Posição pela saída*) diz onde cada estante fica, vista de cima. Fica salva por filial + armazém (tabela `branch_layouts`).

**Fileiras:** o desenho é feito de fileiras. Cada uma tem:
- um corredor/rua;
- as estantes de um lado: ímpares, pares ou todas;
- posição, orientação (horizontal ou vertical) e sentido da numeração;
- o **lado do corredor**, de onde se pega (faixa laranja);
- profundidade;
- opcional: a **lista fixa de estantes** (plantas geradas do projeto, onde um corredor tem trechos separados).

A frente de cada estante vem da estrutura cadastrada (*Estruturas nas estantes*) ou da frente informada na fileira.

**Gerar automaticamente:** monta a planta a partir dos endereços. Há dois modos:
- uma letra por corredor: ímpares de um lado e pares do outro, frente a frente;
- uma letra por rua: A|B, C|D… frente a frente.

Informe a largura do corredor e o espaço livre na frente. Em *Corredores com outra largura*, dê uma largura própria a alguns corredores pela letra (ex.: `A=3,5; C=2,8`).

**Planta pela IA** (`services/plan_ai.py`): no cartão *Planta pela IA*, **Copiar prompt para a IA** leva um prompt com
o formato pedido e a lista dos corredores e estantes cadastrados da filial (os códigos, a frente média e a
profundidade). No Claude, Gemini ou ChatGPT, cole o prompt, anexe a planta do depósito (foto, PDF ou desenho) e cole a
resposta no campo; **Carregar no editor** troca a planta em edição (sem salvar: confira e clique em *Salvar planta*).
A resposta é um JSON em metros, com origem no canto de cima à esquerda:
- `building` (comprimento em x, largura em y);
- `rows`: corredor, estantes (`odd`, `even`, `all` ou a lista dos códigos), canto da fileira, direção
  (horizontal/vertical), comprimento, profundidade, lado do corredor (`above`/`below` ou `left`/`right`) e de que
  ponta a numeração começa;
- `obstacles` (pilares, escritórios, docas) e `reference` (expedição).

**Planta sem os códigos dos corredores:** o prompt pede `"aisle": "?"` e as fileiras na ordem da leitura. Fileira de
corredor que a filial não tem (ou `?`) não é descartada: entra **sem corredor** (em vermelho, no tamanho lido, rótulo
`?A`, `?1`…) e o cartão mostra a tabela **Corredor de cada fileira sem corredor**, já com a sugestão — os corredores da
filial ainda sem fileira, na ordem natural, para os grupos de fileiras na ordem da leitura (mesmo rótulo da IA ou, com
`?`, as duas fileiras frente a frente = ímpares e pares). **Aplicar os corredores** liga cada fileira ao corredor (a
frente das estantes sem estrutura sai do comprimento desenhado); também dá para escolher no campo Corredor/rua da
fileira. **Avisos de conflito** (na leitura e no cartão *Situação* do editor): fileira por cima de pilar/obstáculo,
fileiras sobrepostas, fileira que passa do imóvel e corredor mais estreito que 1 m entre fileiras frente a frente.

O app só lê a descrição, nunca executa código, e conserta os erros comuns das IAs com aviso: texto e ``` em volta,
comentários e vírgula sobrando, números em texto com vírgula decimal, medidas em cm ou mm, chaves em português,
posição em lista, corredor escrito de outro jeito (`07` = `7`), corredores e estantes que não existem (ficam de fora),
lado do corredor que não combina com a direção, imóvel menor que o desenho (é aumentado) e referência ausente. Planta
sem estantes (só o imóvel, os obstáculos e a referência, com `"rows": []`) também vale: carrega e salva assim, e as
fileiras são desenhadas depois no editor ou geradas automaticamente. A frente
das estantes sem estrutura cadastrada sai do comprimento desenhado; quando as estantes cadastradas não fecham com a
planta, o aviso mostra as duas medidas.

**Vários objetos e o imóvel com o mouse:** Shift+clique soma ou tira objetos da seleção, e Shift+arrastar o fundo seleciona por área; arrastar qualquer um move todos, as setas movem, Del apaga e R/F giram/trocam o lado das fileiras selecionadas. As alças na borda direita, na de baixo e no canto do imóvel mudam o comprimento e a largura.

**Pega pelos dois lados:** na fileira, a opção *Pega pelos dois lados* serve para estruturas que comportam 2 (ou mais) bins na profundidade e não têm vizinho encostado atrás: as bins da frente são pegas pelo corredor da frente e as do fundo pelo corredor de trás (face tracejada). O usuário decide fileira a fileira; com fileira ou obstáculo a menos de 80 cm atrás a opção é ignorada e o painel avisa. Os endereços do fundo (pela arrumação das bins do 3D) param na face de trás — no simulador, no 3D e na posição pela saída.

**Mover estantes (módulos) de uma fileira:** no painel da fileira, marque as estantes (botões com os números ou Ctrl/⌘+clique no desenho) e clique em *Separar em nova fileira*. As marcadas viram uma fileira própria (lista fixa de estantes), ao lado, para arrastar, girar (R) e posicionar onde quiser — por exemplo, um módulo perpendicular na ponta de duas ruas costas com costas. As estantes que ficam continuam no lugar (um trecho do meio separado divide a fileira em duas). *Usar todas do lado* desfaz a lista fixa.

**Corredor de cada fileira** (painel da fileira selecionada):
- **Vizinho de frente:** automático (a fileira mais perto que olha para esta, sem pular uma vizinha que está no meio), **nenhum** (fileira sozinha) ou uma fileira escolhida — vale a escolha, com qualquer vão;
- **Largura (m):** o vão até o vizinho de frente. Mudar aqui move o vizinho e, com *empurrar as seguintes*, as fileiras depois dele (cada corredor pode ter a sua largura);
- **Sentido:** dois sentidos (**contra fluxo permitido**) ou **mão única** num sentido. Num corredor de mão única o separador só anda no sentido marcado (setas azuis na planta): para voltar, sai pela ponta e dá a volta. Vale para a posição pela saída, o simulador e o 3D.

**Planta de um projeto de filial nova:** a filial criada pelo botão *Gerar cadastro da filial* do projeto já nasce com a planta do plano (fileiras, cabeceiras, obstáculos e a referência) e com o histórico de pedidos do projeto. Para uma filial criada antes, o cartão *Planta de um projeto de filial nova* do editor traz a planta do projeto (os endereços precisam ter os mesmos códigos; se o sistema foi reiniciado, rode o projeto de novo antes, porque o solver pode chegar a outro plano).

**Editor com o mouse:**
- arrastar fileiras e obstáculos (encaixe de 10 cm; com Alt, livre — o Shift seleciona vários);
- roda para zoom e arrastar o fundo para mover a vista;
- girar (R), trocar o lado do corredor (F), inverter a numeração, duplicar (cria a fileira da frente, com o outro lado dos números) e apagar (Del); as setas movem 10 cm;
- botão para marcar o **ponto de referência** (expedição) com um clique;
- imóvel (comprimento e largura) e obstáculos.

O painel *Situação* lista as estantes que ficaram **fora da planta** e as que estão em mais de uma fileira. O editor mostra os **corredores de caminhada** (faixas azuis, com a largura escrita): duas fileiras frente a frente, com até 6 m de vão (ou o vizinho escolhido à mão), formam um corredor; uma fileira sozinha tem o corredor a 1 m da face. As pontas das fileiras e as passagens entre elas são por onde se troca de corredor.

**O que muda com a planta salva:**
- **Posição pela saída** (Por endereço e Pool):
  - a caminhada de cada endereço é medida na planta, pelos corredores, desde o ponto de referência dela;
  - a distância entre os itens que saem juntos também;
  - os campos de corredor de referência e distâncias passam a valer só para estantes fora da planta;
  - o resultado mostra "referência da planta".
- **Simulador de trajeto da filial:** mede pelo menor caminho na planta (corredores, contornando fileiras e obstáculos, com a mão única) e desenha as rotas do pedido escolhido, com as paradas numeradas. SKUs sem saldo usam os endereços atribuídos (saldo zero), como na filial recém-criada pelo projeto.
- **Rótulos das ruas:** o nome da fileira vai para um lado livre (esquerda/direita ou acima/abaixo) — não fica escondido sob outra fileira ou obstáculo, nem fora do imóvel (editor, planta do simulador e 3D).
- **3D da filial** (`/layout/plan/3d`): as bins de cada endereço ficam no **nível onde estão de fato** — o próprio, um **nível extra** escolhido no endereço ou o nível do **excedente** —, e as de um **endereço genérico da estante** (sem nível) preenchem a estante de baixo para cima. Cada estante na sua posição, com a frente e a **profundidade da estrutura cadastrada** (alinhada ao corredor; sem estrutura, a da fileira), os níveis com o **vão cadastrado de cada nível** (Capacidade dos níveis; a sobra da altura da estrutura vira a espessura das longarinas; sem vão, altura ÷ níveis) e as bins cadastradas em cada endereço, com as medidas do tipo de bin, lado a lado, na ordem das posições (bins que não cabem na profundidade aparecem sobrepostas). Tem as mesmas cores (tipo de bin, ocupação, estrutura, SKU, zonas de ouro, curva PQR pelo histórico), a **simulação de caminhada** e a **gravação em vídeo**.
  - **Saldos nas bins** (chave, ligada por padrão, lembrada no navegador): dentro de cada bin, um bloco por SKU, na cor do SKU, empilhado do fundo, com a altura proporcional ao **volume do saldo ÷ a capacidade das bins do endereço** (o saldo espalhado igual pelas bins do endereço). As bins ficam transparentes (a aparência detalhada das bins é desligada enquanto a chave está ligada). SKU sem medidas e endereço com bins sem volume não são desenhados; a busca também acha o SKU de qualquer saldo do endereço.
  - **Saldo acima da capacidade:** a bin do endereço fica **vermelha, com contorno vermelho** (os blocos dos SKUs não usam tons de vermelho) e a chave **Excesso acima da bin** (ligada por padrão; só com os saldos ligados) desenha o que passa de 100% num bloco vermelho acima da bin, com a altura proporcional ao excesso, limitada ao espaço livre até o nível de cima (mínimo de 4 cm, para ser visto). Na cor **Ocupação**, acima de 100% é **roxo**, fora da escala, e a legenda conta essas bins.
  - Ao **clicar numa bin**, o painel lista os saldos do endereço (quantidade e % da capacidade, com aviso quando passa de 100%) e o botão **Arranjo das unidades** abre o packing 3D daquela bin, com o saldo do endereço dividido igualmente entre as bins dele (cálculo só sob demanda, numa aba nova).

Obstáculos aparecem na planta e no 3D e **desviam o trajeto**. Remover a planta volta a estimar a caminhada pelo endereço.

**Camadas da planta:** no painel da *Planta da filial*, o quadro **Camadas** exibe ou oculta cada tipo de objeto: fileiras, corredores, obstáculos, áreas (setores, faixas, avenidas e zonas), cercas, área de abertura das portas, grade e referência. O que fica oculto some do desenho e não pode ser selecionado, nem pelo clique nem pela seleção por área. Ocultar não apaga nada e não muda a planta salva. A escolha fica guardada no navegador. Ao criar um objeto de uma camada oculta (botões *Fileira*, *Obstáculo*, *Área*, *Cerca* ou *Referência*), a camada volta a aparecer.

- **No 3D** (da filial e do projeto de filial nova), o menu **Camadas** na barra tem: corredores (piso), nomes dos corredores, áreas (setores, faixas, avenidas e zonas), obstáculos, portas (folhas e área de abertura), referência e cercas. As cercas começam ocultas e aparecem sempre no modo de cor *Condição*. Bins, estruturas, zona de ouro e paredes continuam com as chaves próprias.
- **No editor de planta do projeto de filial nova**, o menu **Camadas** (ao lado de *Mostrar fileiras*) tem: faixas e avenidas (docas, reservada, avenidas), zonas, obstáculos, setores e referência. Ao escolher a ferramenta *Desenhar zona*, *obstáculo* ou *setor*, a camada correspondente volta a aparecer. Na etapa de marcar a referência, ela aparece sempre.
- Nas três telas, a escolha fica guardada no navegador, e ocultar não muda nada no que foi salvo nem nos cálculos.

## 6.0.4 Exclusão em massa

- **Cadastros** (Filiais, Armazéns, Tipos de bin, Estruturas, Tipos de estrutura, Peças de estrutura, Produtos, Saldos e Projetos de filial nova): marque os itens (o checkbox do cabeçalho marca a página) e clique em *Excluir selecionados*; em Produtos e Saldos também *Excluir todos do filtro*. A tela seguinte mostra os **registros relacionados** (totais e por item) e a opção **Excluir também os relacionados**:
  - filial / armazém: endereços (com saldos e bins), níveis, estruturas das estantes, planta, políticas, histórico de pedidos e resultados de otimização;
  - tipo de bin: as bins desse tipo nos endereços, as frações filhas e as capacidades dos níveis;
  - estrutura: a atribuição às estantes; tipo de estrutura: as estruturas do tipo (bloqueio: exclua ou troque o tipo delas antes); peça: a composição dos tipos que a usam; produto: os saldos; projeto: os resultados guardados.
  Sem a opção, os itens com relacionados que impedem a exclusão ficam de fora e a mensagem diz quantos.
- **Endereços:** *Excluir selecionados* ou *Excluir todos os filtrados*, com a opção de excluir também os **ocupados** (com os saldos; o endereço padrão dos produtos é recalculado).
- **Resultados de otimização** (`/optimization/runs`): *Excluir selecionados* ou *Excluir todos do filtro* (modo, filial e busca).
- **Históricos de saídas** (Importações → Histórico): marque as filiais e *Excluir selecionados* (só o histórico sai).
- **Capacidade dos níveis**: marque os níveis da página e *Excluir selecionados*. Nível reservado (sem endereços)
  some; nível com endereços perde só as capacidades cadastradas (os endereços continuam) — numa estante com
  estrutura, ele volta só com a capacidade calculada. Nível que guarda bins de outros endereços não é excluído: mova
  as bins antes.
- **Usuários** (só administradores): *Excluir selecionados* tira os usuários da empresa ativa; quem não acessa outra
  empresa é removido de vez, com as sessões. Você mesmo e o último administrador ativo da empresa nunca são excluídos
  (aparecem em vermelho na prévia, com o motivo). Para manter o histórico de acesso, prefira desativar.

## 6.0.4.1 Duplicar cadastros

O botão **Duplicar** (ícone de cópia, na lista e no formulário de edição) abre o formulário de **novo** já preenchido com os dados do original (`…/new?copy=<id>`). Um aviso no topo diz de qual cadastro é a cópia. Ao salvar, cria um registro novo com a validação normal; o original não muda.

- O que identifica o cadastro fica **vazio** (código, SKU) ou ganha **"(cópia)"** no nome (motivos de estante travada, tipos de estrutura).
- Vale para: Motivos de estante travada, Peças de estrutura, Tipos de estrutura (com a composição de peças e a aparência), Modelos de estrutura, Tipos de bin, Modelos de embalagem (com o conteúdo), Armazéns (com as filiais), Endereços (com as bins, no nível do endereço novo, sem saldo), Embalagens do produto (com os paletes) e Produtos (o cadastro e a política de cada filial, sem o endereço padrão; as embalagens do produto não são copiadas).
- Ficam de fora: Usuários, Saldos e Filiais.

## 6.0.4.2 Exportar tabelas (Excel/CSV)

Toda tabela com dados ganha o botão **Exportar** (acima dela), com **Excel (.xlsx)** e **CSV**.

- **Listas paginadas** (Produtos, Saldos, Endereços…): o servidor gera o arquivo com **todas as linhas do filtro**, não só a página (até 50.000), refazendo a consulta com `?_export=xlsx|csv`.
- **Demais tabelas** (relatórios, prévias, tabelas montadas pela tela): exporta o que está na tela.
- As colunas de checkbox e de ações e os textos só de celular saem; "—" vira célula vazia. No Excel os números viram número (no formato do idioma), códigos com zero à esquerda continuam texto, e o cabeçalho fica fixo. O CSV sai em UTF-8 com BOM, com `;` quando o idioma usa vírgula decimal.
- Para tirar o botão de uma tabela, use a classe `nk-noexport`.

## 6.0.5 Configurações de endereço e níveis extras

**Cadastros → Configurações** (`/settings`; também guarda os padrões da **Simulação de separação**: tempos, pedidos por trajeto do lote, espera para agrupar e vídeo/câmera da caminhada 3D):
- **Ordenação dos números:** numérica (2, 3, 10) ou alfabética (10, 2, 3). Vale para o mapa, a planta, o 3D e a ordem da lista de separação no simulador (a ordem física dos níveis — mapa, 3D, vão e capacidade por nível, excedente — é sempre pelo número).
- **Separadores do endereço:** o caractere entre cada parte do código — corredor → estante, estante → nível, nível → posição e posição → compartimento —, entre hífen, ponto e barra (ex.: `A.01.01.01-B`). Ao salvar uma troca, o código de **todos os endereços da empresa é regravado** (a mensagem diz quantos); endereços e códigos de nível novos já saem no formato. A leitura (importações, cadastro, buscas) aceita o código com qualquer um dos três separadores, então `A-01-01-01-B` encontra `A.01.01.01-B`. Resultados e históricos gravados antes da troca guardam o texto antigo.
- **Zeros à esquerda não diferenciam** (`07` = `7`, em qualquer parte do endereço): `F.07.01.01` e `F.7.01.02-A` ficam na mesma estante. Com a opção ligada, o cadastro recusa um endereço equivalente a um existente (e a hierarquia compara assim), e estantes/níveis são agrupados pelo código equivalente (estrutura, capacidade dos níveis, mapa, planta, 3D e posição pela saída). Os códigos gravados não mudam. As importações já reconheciam `07` = `7` ao procurar um endereço.

**Bins em outro nível da estante:**
1. o nível precisa existir: com endereços ou criado em *Capacidade dos níveis* (nível reservado, ou "criar níveis que faltam");
2. em *Endereços → editar*, cada linha de bins tem a coluna **Nível**: o próprio ou um **nível extra** da mesma estante;
3. o excedente da capacidade vai sozinho para o nível de cima, dedicado ao endereço.

**Endereço genérico** é uma **marca no endereço** (caixa *Endereço genérico* no cadastro, coluna *Genérico* na importação de endereços, selo "genérico" na lista), qualquer que seja o código: o endereço não usa o próprio nível — cada linha de bins vai para o nível escolhido na coluna *Nível* ou, sem nível escolhido, as bins ocupam os níveis da estante de baixo para cima (3D, zona de ouro da pega e uso dos níveis seguem isso). Um endereço só até a estante (sem nível) se comporta do mesmo jeito.

O mapa do estoque, o **3D** e a **zona de ouro da pega** (posição pela saída e tempo do simulador) usam o nível onde as bins estão.

## 6.0.6 Altura do 1º nível, vão por nível e palete no chão

**Cadastro do modelo de estrutura** (Cadastros → Modelos de estrutura):
- **Altura do 1º nível (cm):** a base do 1º nível a partir do piso (0 = no chão).
- **Vão de cada nível (cm), de baixo para cima:** ex.: `60; 40; 35`. Os níveis sem vão informado usam o vão útil. A sobra da altura total (altura − 1º nível − soma dos vãos) vira a espessura das longarinas; o cadastro recusa quando o 1º nível + os vãos passam da altura. O desenho de frente do módulo mostra os níveis nas alturas reais.
- **Paletes no piso:** estruturas de um tipo marcado com *Paletes no piso* (o tipo padrão "Palete no chão", ver 6.0.9) guardam paletes direto no piso, empilhados por nível (cada nível = uma camada), sem montantes nem longarinas.

**Por estante:** em *Capacidade dos níveis → Aplicar modelo*, o campo *1º nível* define a altura do 1º nível nessas estantes, quando foram montadas diferente da estrutura (vazio = a da estrutura). Aplicar a estrutura grava o vão de cada nível (de baixo para cima), e a capacidade de cada nível passa a ser calculada pelo seu vão (ver 7.1).

**Direto no endereço:** o cadastro do endereço tem a seção *Estrutura da estante*. Escolher o *Modelo de estrutura* cria os níveis que faltam e recalcula vão e capacidade ao salvar; vale para a estante inteira. Num modelo de palete no chão aparecem também:
- **Paletes lado a lado:** a frente da estante é a do modelo × a quantidade. O mesmo modelo serve estantes com 1, 2 ou 5 paletes.
- **Camadas empilhadas** e **Altura de cada camada (cm):** cada camada é um nível; sem altura, o vão do modelo é dividido entre as camadas.

O saldo é do endereço, somando os paletes; para um saldo por palete, use um endereço para cada. *Duplicar* leva o modelo e as quantidades. Para muitos endereços, a lista de Endereços tem **Aplicar modelo** (nos marcados ou em todos os do filtro).

**Onde vale:**
- **3D** (projeto e filial): a base de cada nível sai da altura do 1º nível + vãos (+ longarinas); no palete no chão, um palete de madeira por camada e as bins em cima dele.
- **Zona de ouro da pega:** o meio de cada nível na altura real (projeto, filial e posição pela saída).
- **Projeto de filial nova:** cada tipo de bin só ocupa os níveis cujo vão comporta a bin + a folga (o solver e a distribuição dos tipos nos níveis respeitam), e os níveis criados na filial gerada recebem o vão de cada um. A planilha do projeto aceita as colunas *Altura do 1º nível (cm)* e *Vãos por nível (cm)* na aba Estruturas.
- **Planta 2D:** módulos de palete no chão aparecem com as tábuas do palete (listras).

## 6.0.7 Proposta de rearranjo da disposição

O planejador escolhe a disposição que **comporta mais**. Com a flag de proposta, o sistema também compara disposições
pelo **trajeto dos pedidos** do histórico (`services/rearrange.py`). Nada muda até você aplicar uma variação.

- **Projeto de filial nova** — etapa *Imóvel*, interruptor **Propor a melhor disposição**. O resultado ganha o botão
  **Proposta de disposição** (em segundo plano, com progresso e cancelamento). O projeto roda inteiro de novo em cada
  orientação das fileiras (comprimento/largura) × 0 a 3 corredores transversais (com zonas: a orientação e os
  transversais das zonas; zonas posicionadas por X/Y variam só os transversais). Cada variação mostra o trajeto por
  pedido (aba Pedidos, rota otimizada) ou, sem pedidos, a caminhada média por saída; a **capacidade do piso** (módulos
  da estrutura mais estreita que cabem nas fileiras), os módulos do plano, as bins sem lugar e o custo. A posição dos
  SKUs pela saída fica ligada em todas, para a comparação ser justa. **Aplicar** grava a orientação e os transversais
  no projeto e otimiza de novo.
- **Filiais existentes (Por endereço e Pool)** — na *Posição pela saída*, **Propor rearranjo das estantes** (só com a
  planta desenhada). Depois de otimizar, o resultado ganha **Gerar proposta de rearranjo**, com os SKUs onde a proposta
  do otimizador os põe. A planta (*Mapa do estoque → Planta*) tem o mesmo botão, com os SKUs onde estão hoje.
  As variações usam as mesmas estantes:
  - **passagem transversal** de 2 m atravessando as fileiras paralelas (1 passagem a 1/3, 1/2 ou 2/3 do comprimento
    das fileiras, ou 2 passagens): as estantes depois do vão andam para a frente; só vale quando cabe no imóvel sem
    bater em outra fileira, obstáculo ou na referência (senão, a tabela diz o motivo);
  - **troca de corredores**: entre corredores do mesmo formato (orientação, nº de fileiras, comprimento, profundidade
    e nº de estantes), os de mais saídas vão para as posições mais perto da referência; as estantes mudam de lugar com
    o que está nelas e os endereços não mudam (a lista "A vai para o lugar de B" fica num item recolhível, na
    proposta de rearranjo e na combinada);
  - as duas juntas (a troca + a melhor passagem);
  - **corredores na largura mínima do equipamento**: cada corredor (duas fileiras que se olham) fica com a largura
    mínima do equipamento que anda nele — estreita os largos demais e alarga os estreitos demais; as fileiras de cada
    bloco andam na transversal com as estantes e o que está nelas. A ponta do bloco mais perto da referência fica no
    lugar (ou a fileira com estante de posição fixa), então o espaço liberado fica contínuo na outra ponta; a tabela
    mostra cada corredor (de → para, equipamento), os metros liberados e a **estimativa** de fileiras duplas e
    estantes novas que caberiam nele (profundidade e comprimento típicos da planta). Também **Alargar só os corredores
    abaixo do mínimo**, quando há algum. Só vale se couber no imóvel sem bater em outra fileira, obstáculo, referência
    ou porta de giro. O **Plano de obra** da variação lista as estantes que mudam de lugar, com bins e horas.
  **Equipamento do corredor**: no editor da planta, painel da fileira, *Equipamento no corredor* (a pé, carrinho de
  separação, transpaleteira, empilhadeira retrátil, empilhadeira contrabalançada) — vale para o corredor todo; sem
  escolha, o padrão. A largura mínima de cada equipamento e o padrão ficam em **Configurações → Largura mínima dos
  corredores** (padrões: 0,9 / 1,2 / 1,8 / 2,8 / 3,5 m; de 40 a 600 cm).
  **Aplicar à planta** cria a lista de passos (Execuções); feitas as estantes, a variação vira a planta e a anterior fica guardada: **Desfazer rearranjo** (na
  planta) volta a ela. Salvar a planta pelo editor descarta a anterior guardada.
- **Sem saldo nos endereços** (filial nova no sistema, com os produtos atribuídos mas sem estoque lançado): o resultado
  da otimização não tem situação atual para comparar, mas os botões de rearranjo continuam lá, usando só a proposta
  do otimizador (o aviso *Sem saldo: o rearranjo usa só a proposta.* aparece no cartão).

- **Tela das propostas** (rearranjo, combinada e disposição do projeto de filial nova): as duas plantas — a atual e a
  opção escolhida, com as estantes que mudam de lugar e as que serão recompostas pintadas — ficam **fixas no topo**,
  lado a lado; as opções ficam num **carrossel** embaixo (a atual primeiro, a melhor já escolhida), com os números
  principais, o que muda, Aplicar e Plano de obra em cada cartão. Clique num cartão (ou use ← →) para ver a planta
  dele. As variações que não servem ficam numa lista recolhível, com o motivo.

## 6.0.8 Aparência 3D de bins e estruturas

No cadastro de **tipos de bin** e de **tipos de estrutura** (ver 6.0.9), a seção *Aparência no 3D* escolhe como o item é desenhado no 3D
(projeto de filial nova e planta das filiais). Só muda o desenho: otimização, capacidade e simulador usam as medidas.
O serviço fica em `services/appearance.py` e o desenho em `static/look3d.js`.

- **Modelo 3D**:
  - *Automático* (padrão): o modelo da biblioteca sugerido pelo nome (e, nas estruturas, também pelo tipo); sem
    sugestão, o desenho simples;
  - *Desenho simples*: a caixa colorida e os montantes com bandejas de sempre;
  - um modelo da **biblioteca**, desenhado com as medidas reais do cadastro:
    - bins: palete com carga, caixa plástica, bin de prateleira, caixa de papelão, gaiola aramada, tambor, big bag e
      gaveteiro;
    - estruturas: porta-palete com longarinas, estante de aço, cantilever, flow rack e câmara fria;
  - *Código colado*: a descrição gerada por um chat de IA a partir de uma foto.
- **Código da IA**: *Copiar prompt para a IA* leva o prompt já com as medidas (e os níveis). No Claude, Gemini ou
  ChatGPT, cole o prompt, anexe a foto e cole a resposta no campo. A resposta é um JSON de peças simples (caixas e
  cilindros) em fração das medidas, com:
  - cor e opacidade;
  - `tint`: a peça leva a cor da vista (tipo, PQR, ocupação…);
  - `repeat`: ripas, grades, gavetas;
  - `each_level`: nas estruturas, longarinas e prateleiras em cada nível.

  O app só lê a descrição, nunca executa código. O limite é de 60 peças. Os erros comuns das IAs são consertados
  com aviso:
  - comentários e vírgula sobrando;
  - forma ou cor por nome;
  - números em texto;
  - medidas em cm, convertidas pelas medidas do item;
  - valores um pouco fora de 0–1;
  - a lista de peças em outra chave;
  - posição e tamanho em outro formato (`position`/`size` em lista ou objeto, `center`,
    `width`/`height`/`depth`, `radius`) e origem no meio do item.

  Peça sem tamanho é recusada; antes, ela virava o item inteiro.

  Colar o código troca o modelo para *Código colado*. Código que não dá para aplicar mostra o motivo por cima da
  prévia e é recusado ao salvar.
- **Prévia** no próprio cadastro, atualizada a cada mudança, com o modelo automático escolhido.
- **No 3D**, cada peça de um modelo é desenhada de uma vez para todos os itens (instancing). A frente do modelo fica
  voltada para o corredor, e a esquerda do modelo fica à esquerda de quem olha do corredor (como na foto). A dobradiça
  da porta (6.0.10) segue a mesma vista, na planta e no 3D. A opção **Aparência detalhada** volta ao desenho simples. Plantas com mais de 300 mil
  peças abrem com ela desligada. Os tipos com *Paletes no piso* mantêm o desenho próprio. O clique numa bin continua mostrando o
  endereço.
- **Laterais da estrutura** (modelo colado): só contam como lateral as peças fixas na faixa de 15% de um lado que
  são altas (altura ≥ 50% da estrutura, como montante, quadro ou porta) ou encostadas na borda. As outras, como as
  divisórias e os blocos dos primeiros e últimos nichos, mantêm a posição e não são espremidas na coluna. A mesma
  regra está em `appearance.side_band` e no `sideOf` do 3D.
- **Peças do equipamento:** nos tipos com *Módulos por equipamento* (6.0.9), as peças com `"each_unit": true` são
  desenhadas uma vez sobre o equipamento inteiro; as outras, em cada seção.
- **Modelo colado fixo:** um código de estrutura sem nenhuma peça `each_level` gera um aviso. O desenho fica fixo e
  não acompanha os níveis cadastrados (1º nível, vão, quantidade). O app não reencaixa as peças sozinho. O prompt da
  IA pede `each_level` para prateleiras, divisórias de nicho e fundos.
- **Base do desenho segue o 1º nível:** em refrigeradores, freezers e armários, a base (pés, rodízios, caixa do
  compressor, rodapé) é detectada no código colado. São as peças fixas largas (pelo menos metade da largura) e baixas
  (até 40% da altura) que começam perto do piso (até 10% da altura). O topo da base vai no look (`f`,
  `appearance.base_top`). No 3D (`fitBase` em `static/look3d.js`), a base estica ou encolhe para terminar
  exatamente no **1º nível cadastrado**, e o que fica acima dela (laterais, porta, topo) ocupa o resto da altura.
  Assim, quantidade, vão e altura dos níveis vêm do cadastro, não do desenho. Com o 1º nível no piso, a base some.
  O formulário do modelo de estrutura avisa, ao lado de *Altura do 1º nível*, quando a base do desenho vai mudar de
  altura ou sumir.

### Caminhada livre no 3D

No 3D da filial e do projeto de filial nova, o botão com o ícone de pessoa, ao lado da régua, abre a **caminhada
livre**. É uma visita em primeira pessoa, na altura dos olhos, sem simular pedidos.

| Comando | Ação |
|---|---|
| <kbd>↑</kbd>/<kbd>↓</kbd> ou <kbd>W</kbd>/<kbd>S</kbd> | andar para a frente e para trás |
| <kbd>←</kbd>/<kbd>→</kbd> | virar |
| <kbd>A</kbd>/<kbd>D</kbd> | andar de lado |
| <kbd>Q</kbd>/<kbd>E</kbd> | olhar para cima e para baixo |
| <kbd>Shift</kbd> | correr |
| arrastar o mouse / roda | olhar em volta / um passo para a frente ou para trás |
| <kbd>Esc</kbd> ou X | sair; a câmera volta para onde estava |

- Começa na referência (expedição) ou no ponto livre mais perto dela, olhando para o centro do imóvel.
- Anda na velocidade de caminhada configurada (m/s).
- Não atravessa estantes, obstáculos nem paredes: desliza ao longo deles.
- O clique numa bin continua mostrando o endereço.
- Abrir a caminhada livre fecha a simulação de pedidos, e vice-versa.

## 6.0.9 Tipos de estrutura, peças e recomposição das estruturas

**Cadastros → Peças de estrutura** (`/structure-pieces`): montantes, longarinas, prateleiras, braços… — código, nome
e custo por peça (opcional).

**Cadastros → Tipos de estrutura** (`/structure-kinds`): os tipos que aparecem no cadastro de estrutura. Cada tipo
tem:
- **composição de peças**: quantas peças por **módulo**, por **lateral** (colunas, quadro de montantes) e por
  **nível** (longarinas, prateleiras). Uma estrutura de N níveis usa as peças por módulo + N × as por nível. A mesma peça pode estar em vários
  tipos;
- **paletes no piso** (blocado): desenhado e calculado como o antigo "Palete no chão";
- **passo da furação** e **espessura do nível** (opcionais), usados para reespaçar os níveis;
- **aparência no 3D**: modelo da biblioteca ou código gerado por IA. A aparência saiu do cadastro de estrutura e vale
  para todas as estruturas do tipo;
- **cor de cada peça** (coluna *Cor no 3D* da composição). O prompt da IA lista as peças da composição e pede, em cada
  parte do desenho, a peça (`"piece"`) e a cor real dela na foto. Ao colar o código, as cores identificadas entram na
  composição, e você pode ajustar. Nos modelos da biblioteca, a armação leva a cor da peça por módulo e o que se repete
  por nível leva a da peça por nível. No 3D, a estrutura aparece com essas cores reais; quem leva a cor da vista
  (tipo, PQR, ocupação) são as bins.

No cadastro de **estrutura**, o tipo vem dos tipos cadastrados; as medidas e os níveis continuam ali. Bancos antigos
ganham os tipos e as peças padrão (sem custo) ao iniciar. As estruturas são ligadas ao tipo pelo nome, e a aparência
que estava na estrutura passa para o tipo. Importações que trazem um tipo novo criam o tipo.

**Laterais compartilhadas** (tipo de estrutura → *Módulos vizinhos compartilham a lateral*): na composição, as peças
de cada lado do módulo (colunas, quadro de montantes) vão **por lateral**. Um módulo sozinho usa 2 laterais; o vizinho
encostado, do mesmo tipo e da mesma profundidade, só mais 1 — N módulos seguidos usam N + 1 laterais. Os tipos padrão
(estante, porta-palete, flow rack, cantilever) já vêm assim; os de versões anteriores com a composição padrão intacta
são convertidos ao iniciar. As estantes vizinhas saem da planta desenhada (encostadas na mesma fileira) ou, sem planta,
da numeração (uma letra por corredor: a vizinha é o nº + 2; com uma letra por rua, desenhe a planta).
- **Recomposição:** as laterais contam pelas fronteiras entre vizinhas; trocar a estrutura de uma estante no meio da
  sequência por outro tipo separa as laterais (mais peças). Com as peças existentes isso pode impedir a troca; com
  peças ilimitadas, entra no custo. A proposta diz de onde veio a vizinhança e quantos pares compartilham a lateral.
- **Rearranjo da planta:** a passagem transversal que corta uma sequência de estantes que compartilham a lateral
  pede uma lateral a mais em cada corte (e a troca de corredores pode juntar ou separar sequências); cada variação
  mostra as laterais a mais ou a menos, as peças e o custo.
- **Importação e exemplos:** coluna *Vizinhos compartilham a lateral (sim/não)* e *Por* = lateral na importação de
  tipos de estrutura; a mesma coluna na aba Estruturas da planilha do projeto e nas planilhas de exemplo (estante e
  porta-palete: sim; câmara refrigerada: não).

**Equipamentos com várias portas** (tipo de estrutura → *Módulos por equipamento*): serve para um freezer ou armário
de várias portas ou seções em que cada seção é uma estante (ex.: freezer de 3 portas, com as estantes R.01, R.02 e
R.03). Com N preenchido, o 3D trata as seções como partes de um equipamento só:
- Os módulos vizinhos do tipo, na mesma profundidade, formam um equipamento a cada N, na ordem dos códigos das
  estantes. O que sobra no fim forma um equipamento menor.
- Dentro do equipamento há uma lateral só entre as seções, mesmo sem *Vizinhos compartilham a lateral*. Entre dois
  equipamentos, cada um tem as suas laterais.
- **Código da aparência:** a seção (laterais, porta, prateleiras com `each_level`) é desenhada em cada módulo, com a
  largura dele. As peças com `"each_unit": true` (base, tampo, pés, painel de controle, grelhas) são desenhadas uma
  vez sobre o equipamento inteiro; nelas, x e w são frações da largura do equipamento. Com N preenchido, o prompt da
  IA já pede o desenho assim, e a prévia do cadastro mostra as N seções juntas.
- **Larguras diferentes:** cada seção usa a frente do próprio modelo de estrutura. Para portas de larguras diferentes,
  cadastre modelos diferentes do mesmo tipo (ex.: 60 cm e 80 cm). As peças por seção acompanham a largura de cada uma,
  e as peças do equipamento vão de uma ponta à outra.
- Só muda o desenho: capacidade, endereços, porta e simulador continuam por estante. Vazio = cada módulo é uma
  estrutura, como antes. A importação de tipos de estrutura aceita a coluna *Módulos por equipamento*.

**Recomposição das estruturas** (`services/recompose.py`): flag **Propor recomposição das estruturas** na otimização
(Por endereço e Pool, cartão Restrições → Estruturas) ou o botão em **Capacidade dos níveis**. Para cada estante com
estrutura, o otimizador (CP-SAT) compara:
- **manter**;
- **reespaçar os níveis** da própria estrutura. Cada nível com bins fica com o menor vão que ainda as guarda (bin
  mais alta + a folga gravada na estante, 5 cm por padrão). Com a altura que sobra entram níveis novos no vão da bin mais comum da estante. A base
  de cada nível respeita a espessura do nível e o passo da furação;
- **trocar a estrutura** por outra cadastrada de mesma frente, profundidade até a atual e altura até a maior do
  depósito, com os níveis dela ou reespaçada.

O que está guardado não muda de nível, e os endereços continuam valendo. Só saem níveis de cima sem endereço nem bins.

Peças, à escolha:
- **só as das estruturas existentes**: as liberadas por uma estante servem para outra;
- **ilimitadas**: o que faltar é comprado, pelo custo da peça.

Escolha lexicográfica:
1. maior ganho de bins (do tipo mais comum em cada estante);
2. menor custo das peças a comprar (sem custos: menos peças);
3. menos estantes mexidas.

O **ganho mínimo por estante** filtra mudanças pequenas. A proposta mostra o saldo das peças (hoje, na proposta,
liberadas, a comprar e o custo) e, por estante, os níveis e os vãos antes e depois, o ganho e as peças.

**Aplicar** (todas ou as marcadas) cria um passo por estante (Execuções). Cada estante apontada como feita grava:
- a estrutura da estante;
- o vão de cada nível (a capacidade é recalculada por ele; os limites manuais ficam);
- os níveis novos (reservados, sem endereço);
- a remoção dos níveis vazios de cima.

**Desfazer a última recomposição**, em Capacidade dos níveis, volta a estrutura, os vãos e os limites manuais (a capacidade é recalculada) e tira os
níveis criados.

**Proposta combinada (rearranjo + recomposição)** (`services/proposals.py`): botão **Rearranjo + recomposição** na
planta (com a escolha das peças: existentes ou ilimitadas) e **Gerar proposta combinada** no resultado da otimização
(quando a recomposição está ligada). Para cada variação da planta (a atual, passagens transversais, troca de
corredores), roda a recomposição calculada **nessa** planta: as laterais compartilhadas seguem as estantes vizinhas
da variação (uma passagem que separa estantes pede laterais a mais, que entram no saldo das peças). A tabela mostra o
trajeto por pedido, a diferença para a atual, as estantes a recompor, as bins a mais e as peças a comprar; opções que
não cabem nas peças existentes ficam marcadas e sem botão. Embaixo, a planta **antes** (atual) e **depois** (a opção
selecionada: começa pela de melhor trajeto; clicar numa linha ou no olho troca o desenho), com as estantes pintadas:
laranja = a recompor, azul = muda de lugar, lilás = as duas coisas (passe o mouse para ver a estante). Um único
**Aplicar** cria a lista de passos das duas (Execuções); para voltar, **Desfazer rearranjo** (na planta) e
**Desfazer a última recomposição**.

**Estantes travadas** (`services/bay_locks.py`, cadastro de motivos em `/lock-reasons`): em **Capacidade dos níveis →
Travar estantes** (Corredor e Estante aceitam valor, lista ou faixa), marque **Posição fixa** e/ou **Não recompor**, com
um **motivo** do cadastro *Motivos de estante travada* (criar, editar, excluir; motivo em uso não pode ser excluído).
**Salvar travas** grava exatamente o que está marcado (desmarcado = sem essa trava; nada marcado = destrava); o
formulário abre com o estado das estantes filtradas. **Destravar** tira as duas travas. A tabela dos níveis mostra o cadeado e a lista das
estantes travadas do depósito. Também na importação da estrutura das estantes: colunas *Posição fixa*, *Não recompor*
(sim/não; vazio = não mexe) e *Motivo da trava* (o motivo que não existe é cadastrado); uma linha só com as travas vale.
- **Posição fixa:** o rearranjo descarta a passagem transversal que faria a estante andar (com o motivo na tabela) e não
  troca de lugar o corredor que tem estante fixa; a proposta combinada herda. No editor da planta, a estante tem um
  cadeado e a fileira dela não se arrasta, não gira, não troca de lado e não muda de posição/corredor; **Salvar planta**
  recusa a planta em que uma estante fixa saiu do lugar (a comparação é com a planta salva). *Gerar automaticamente*,
  *Planta pela IA* e *Planta de um projeto* mantêm as fileiras com estante fixa onde estavam (com aviso: confira se a
  planta gerada não passa por cima delas). Aplicar uma proposta de rearranjo ou desfazer também recusa se uma estante
  fixa mudaria de lugar (proposta gerada antes da trava).
- **Não recompor:** a recomposição das estruturas não mexe na estante (níveis e estrutura); ela só conta como vizinha
  para as laterais compartilhadas. A proposta mostra quantas ficaram de fora por estarem travadas.

**Proposta desatualizada:** cada proposta guarda o estado da planta e da última recomposição de quando foi gerada.
Se a outra proposta for aplicada ou desfeita depois (ou a planta for editada), a tela da proposta avisa e oferece
**Gerar de novo**, com os mesmos parâmetros. A recomposição depende da planta (vizinhas das laterais); o rearranjo
depende das estruturas (laterais a mais ou a menos); a combinada, das duas.

## 6.0.10 Portas e condição de armazenagem

**Condição de armazenagem** — no tipo de estrutura (ambiente, refrigerado, congelado, controlado/seguro) e no produto
(cadastro e, no projeto de filial nova, a coluna opcional *Condição de armazenagem* da aba SKUs). O produto só vai
para estruturas com a mesma condição; ambiente = sem condição especial. A regra vale:
- **no projeto de filial nova**: o solver separa a demanda por condição (tipos de bin "virtuais" por condição) e a
  distribuição dos SKUs só usa níveis de estruturas da mesma condição. Condição sem estrutura: os SKUs ficam sem lugar,
  com aviso;
- **no Pool**: um pool por condição;
- **nas trocas da posição pela saída** (Por endereço): só entre endereços da mesma condição;
- **na recomposição**: troca só por estrutura da mesma condição.

Na planilha do projeto, a aba **Estruturas** aceita as colunas opcionais *Condição de armazenagem*, *Porta* (sem, de
giro, de correr), *Folhas*, *Abertura (°)* e *Tempo da porta (s)*. Elas vão para o tipo de estrutura. A aba **SKUs**
aceita *Condição de armazenagem*. O exemplo *Loja com câmaras refrigeradas* usa as duas.

**Portas** (tipo de estrutura): sem porta, **de giro** ou **de correr**; 1 ou 2 folhas; dobradiça à esquerda ou à
direita, vista de frente; abertura de 90° ou 180°; e o tempo para abrir e fechar. A folha mede a frente do módulo
dividida pelas folhas. A porta de giro varre, no corredor, um setor de círculo com raio = largura da folha
(`services/doors.py`, mesma convenção de frente e lado do 3D).
- **Planta desenhada**: os arcos aparecem em roxo tracejado, ou em vermelho quando a porta bate em algo. Contam
  fileira, obstáculo, parede e a referência. O painel *Situação* e o desenho avisam
  "A-03: a porta bate em a fileira B ao abrir". A porta da estrutura vizinha não conta, porque raramente abrem juntas.
- **Projeto de filial nova**: a estrutura com porta de giro só entra em zonas com corredor de pelo menos
  folha + 80 cm de passagem. Também não vira cabeceira, que fica de frente para o transversal. A proposta de
  disposição já respeita isso.
- **Propostas**: o rearranjo descarta variações em que alguma porta passaria a bater em algo. A recomposição não
  troca por estrutura com porta que bateria, conferido na planta desenhada; sem planta, avisa que não conferiu.
- **Simulador de trajeto**: soma o tempo da porta uma vez por porta em cada pedido (vários itens na mesma estante =
  uma abertura). No lote, uma vez por trajeto, dividida entre os pedidos. O cabeçalho mostra os segundos de porta por
  pedido.
- **3D**: o arco no piso e as folhas da porta, que abrem quando um separador para na estante.

## 6.0.10.1 Cercas de condição na planta e conformidade

A condição do tipo de estrutura (6.0.10) é uma categoria. As **cercas de condição** dizem a faixa que cada *local*
garante. Assim, o mesmo tipo de estrutura pode ficar em lugares com condições diferentes. O serviço fica em
`services/climate.py`.

**Cerca na planta:** na *Planta da filial*, o botão **Cerca** desenha um retângulo arrastando o mouse. Cada cerca tem:
- temperatura mínima e máxima (°C, aceita negativos);
- umidade máxima (%);
- protegido da luz;
- classes de risco permitidas (ex.: `3, 8`);
- faixa de altura opcional (a partir de / até, em cm do piso), por exemplo para separar os níveis altos de um salão quente.

**Faixa de cada endereço:** vem do centro da estante e da altura da base do nível. Ela é calculada na hora e não fica
gravada no endereço: mover a cerca ou a estante muda a faixa junto.
- Cerca dentro de outra (ex.: câmara fria dentro do salão): vale a de dentro.
- Cercas sobrepostas com faixas diferentes: o endereço fica **em conflito**.
- Endereço com bins em níveis de faixas diferentes: vale o que todos os níveis garantem juntos.
- Estados: com faixa, fora das cercas, estante fora da planta ou em conflito. O painel *Situação* da planta lista as
  estantes fora das cercas.

**Faixa exigida no produto:** temperatura mínima e máxima, umidade máxima, proteger da luz e classe de risco. Os campos
estão no cadastro e na importação de produtos, nas colunas opcionais *Temperatura mínima (°C)*, *Temperatura máxima
(°C)*, *Umidade máxima (%)*, *Proteger da luz (sim/não)* e *Classe de risco*.

Um item é **conforme** quando a faixa do local fica dentro da exigida pelo produto. Além disso, a umidade não pode
passar da máxima, o produto que pede proteção da luz precisa ficar em local protegido e a classe de risco precisa ser
permitida. Produto sem exigência é conforme em qualquer lugar. Produto com exigência num endereço sem faixa fica
**não verificado**, nunca conforme por omissão.

**Onde aparece:**
- **Conformidade** (menu *Estoque*, `/conformity`): endereços com e sem faixa, itens fora da faixa com o motivo, itens
  não verificados e itens conformes.
- **Mapa do estoque**: cor *Condição* e a faixa no tooltip. Aceita `?color=climate&highlight=ENDEREÇO`, usado pelos
  links do relatório.
- **3D**: cor *Condição*, com as cercas como volumes translúcidos (`?color=climate`).
- **Raio-X**: itens fora da faixa, endereços sem faixa e itens não verificados. Sem cercas, sugere desenhá-las.
- **Editar no mapa**: mover ou ajustar bins avisa quando um item fica fora da faixa.

**Otimizadores:** as regras só valem quando a planta tem pelo menos uma cerca. Sem cercas, nada muda.
- **Pool de bins**: cada pool é dividido por faixa. O SKU vai para uma faixa compatível, de preferência a dos endereços
  onde já está. Sem faixa compatível no escopo, fica com falta de bin e um aviso; nunca vai para fora da faixa.
- **Posição pela saída (trocas)**: só entre endereços da mesma faixa.
- **Recomposição**: descarta a opção que levaria o conteúdo de um nível para outra faixa (ex.: um nível que sai da
  cerca de altura). A tela mostra quantas opções foram descartadas.
- **Projeto de filial nova**: continua com a condição do tipo de estrutura (6.0.10), porque a filial nova ainda não tem
  cercas.

## 6.0.11 Bins abertas em cima (a carga passa da borda)

No cadastro do **tipo de bin**, a opção **Aberta em cima** (palete, bandeja, caixa sem tampa) deixa a carga passar da
altura da bin. O campo **Máximo acima da borda (cm)** limita quanto (estabilidade, segurança); vazio = até o vão do
nível. Gaveta, caixa com tampa e bin empilhada ficam com a opção desligada: a altura útil é a da bin.

A **altura útil** para os produtos (a do encaixe em grade e a do limite de volume) passa a ser a altura da bin + o que
sobe acima da borda. A bin continua com as próprias medidas para o encaixe no nível, o volume de bins e o 3D.

| Onde | Até onde a carga sobe |
|---|---|
| **Plano de ocupação** e **Raio-X da filial** | até o máximo do tipo, limitado ao vão do nível do endereço, na capacidade e no volume das bins (a ocupação); nível sem vão cadastrado: só o máximo |
| **Desenhos do resultado** (Por endereço, Pool e tela do caso) | a mesma altura do arranjo, com o vão do nível onde a bin está |
| **Por endereço** | até o máximo do tipo, limitado ao vão do nível do endereço (o topo da carga chega, no máximo, ao nível de cima, sem folga); nível sem vão cadastrado: só o máximo. Sem o máximo, para na borda (palete fechado: até o vão) |
| **Pool** | os SKUs mudam de endereço, então cada tipo usa a **menor** altura livre entre os níveis onde as bins dele estão no pool (cabe em qualquer uma); bins ilimitadas: só o máximo. O resultado avisa quais tipos usaram |
| **Projeto de filial nova** | só com o máximo informado: em cada nível, a carga sobe até ele ou até o vão menos a folga, o que for menor. Um máximo alto não tira os níveis baixos do projeto: neles cabem menos unidades por bin, e o cálculo escolhe entre menos bins com a carga mais alta e mais bins nos níveis baixos. Sem o máximo, a carga fica na altura da bin (o resultado avisa) |
| **Arranjo das unidades** (desenho da bin) | a mesma altura do conteúdo (máximo e vão do nível do endereço); sem o máximo, para na borda. A borda aparece tracejada e a carga acima dela |

Importação: as colunas opcionais *Aberta em cima (sim/não)* e *Máximo acima da borda (cm)* entram na importação de
tipos de bin e na aba **Bins** da planilha do projeto (informar só o máximo marca a bin como aberta).

## 6.0.11.1 Raio-X da filial

**Estoque → Raio-X da filial** (`/insights?branch_id=…&warehouse_id=…`): os dados, as estatísticas e os insights da filial
(ou de um armazém dela) no estado atual, calculados na hora a partir do cadastro e do saldo (nada é gravado):

- **Insights** (do mais importante para o menos, cada um com o botão para resolver): SKUs sem medidas, endereços com o
  volume dos SKUs maior que o das bins, endereços com saldo fora de bin, níveis acima da capacidade, bins paradas em endereços sem saldo (→ Pool),
  endereços com menos de 30% do volume das bins (→ Por endereço), SKUs acima do max / abaixo do min level, SKUs
  espalhados em vários endereços, curva P fora da zona de ouro (→ posição pela saída), SKUs sem giro, falta de histórico
  de pedidos ou de planta desenhada, unitização desligada com embalagens habilitadas (e o contrário), SKUs sem min/max;
- **Casos de cada insight**: *Ver os casos* abre, no próprio insight, os primeiros endereços, SKUs, níveis ou embalagens
  que ele contou, do mais grave para o menos, com o link do cadastro de cada um. Ex.: acima de 100%, cada endereço com a
  ocupação, os volumes, as bins e o que está guardado (saldo e medidas da unidade, onde costuma estar o erro). *Ver
  todos* (`/insights/cases?kind=…`) lista todos, com busca e exportação para Excel/CSV;
- **Saldo fora de bin**: o que o conteúdo registrado das bins do endereço não guarda (ex.: o que não coube num plano do
  Pool) não entra na ocupação das bins e tem um insight próprio, com o SKU, as unidades e o volume que estão fora. Num
  endereço sem conteúdo registrado, o saldo todo conta como estando nas bins;
- **Indicadores**: endereços (com saldo, vazios), bins (por tipo, paradas), ocupação das bins por volume (média,
  mediana e a distribuição por faixa — palete aberto em cima conta a carga até o máximo acima da borda, limitado ao
  vão do nível), SKUs e
  unidades, uso dos níveis pela capacidade cadastrada, caminhada média por saída (e a de uma posição ao acaso);
- **Por corredor**: endereços, % com saldo, bins, SKUs e a ocupação das bins;
- **Listas**: endereços de menor ocupação e acima de 100%, níveis acima da capacidade, SKUs mais espalhados, acima do
  max e abaixo do min;
- **Saídas** (com histórico de pedidos): linhas, curva P/Q/R, % das saídas na zona de ouro, SKUs sem giro e os mais
  procurados com onde estão, a caminhada e se estão na zona de ouro;
- **Unitização**: o modo da filial, as embalagens habilitadas nela e o que as bins guardam.

## 6.0.11.1.1 Demanda: ABC, PQR e a matriz

**Estoque → Demanda** (`/demand?branch_id=…`): as estatísticas do histórico de pedidos da filial numa tela só (nada é gravado):

- **ABC por unidades**: A = os SKUs que somam 80% das unidades que saíram, B = até 95%, C = o resto;
- **PQR por frequência**: o mesmo corte pelas linhas de pedido. É a mesma curva PQR do Relatório de SKUs, do Raio-X e
  do 3D. Nessas telas, quando a medida escolhida é unidades ou o histórico veio pela coluna Saída, a curva é a ABC;
- **Matriz ABC × PQR**: SKUs, % das unidades e % das linhas de cada cruzamento; clicar num quadro filtra a lista;
- **Concentração da demanda**: a curva acumulada das unidades e das linhas pelos SKUs;
- **Por SKU** (busca, ordenação e exportação para Excel/CSV): unidades, linhas, unidades por linha e por dia, saldo,
  cobertura do saldo em dias e reposições por mês (do min ao max level, a mesma conta do Plano de ocupação). A saída por
  dia usa a média do Plano de ocupação, com os parâmetros salvos para a filial.

O período vem das datas dos pedidos. Sem datas, a tela pede os *Dias do histórico* e, até lá, não mostra o que é por dia.
O histórico pela coluna Saída tem um número só por SKU: sai só a ABC, sem PQR nem matriz. Não há ABC por valor nem
previsão.

### Análise do item

`/demand/item?branch_id=…&sku=…` (`services/demand_item.py`), aberta pelo ícone de gráfico ao lado do SKU na Demanda e no
Plano de ocupação (com os ajustes da média usados no plano) e pela tela do produto. Mostra o comportamento do SKU na filial
em frases curtas e gráficos (semanas com a tendência, meses, dias da semana) e a **memória de cálculo** com os números do
item, inclusive da média ajustada e da confiança, com tabelas por mês, semana e dia que dão para exportar. Precisa do
histórico com a data dos pedidos. As leituras usam as unidades já com os picos limitados:

- **Tendência**: reta de mínimos quadrados pelas semanas completas (mínimo 8, e 5 dias com saída). Sobe ou desce quando a
  inclinação passa de 2 erros padrão e a diferença entre as pontas passa de 25% da média;
- **Época do ano**: só com 24 meses completos e seguidos, pois sazonalidade é o que se repete. Os anos precisam se parecer
  (correlação de 0,6 ou mais, descontada a reta de cada ano) e o mês ficar mais de 25% acima ou abaixo da média em todos.
  Com menos histórico, mostra os meses e diz quando dará para avaliar;
- **Dia da semana**: diferença de mais de 25% e de 3 erros padrão para a média dos dias em que a filial costuma ter saída;
- **Regularidade**: saída em 76% das semanas ou mais = frequente; variação da quantidade até 70% = parecida (cortes de
  Syntetos e Boylan).

## 6.0.11.2 Plano de ocupação X%

**Otimização de bins → Plano de ocupação** (`/optimization/occupancy`): o usuário informa a **ocupação desejada X%** e o
sistema calcula, para cada SKU, o **max level** que deixa as bins que ele já ocupa com X% do volume. Serve para
eliminar a ociosidade volumétrica e aumentar o lote de reposição — a filial pede menos vezes ao CD que a abastece
(menos separação lá e menos frete). As bins e os endereços não mudam; só o max level da política de estoque da filial.

- **Capacidade**: as bins de cada SKU são as do conteúdo por bin (o informado ou o presumido pela distribuição do
  saldo); em cada bin, o que cabe com enchimento máximo X% — o mesmo cálculo da otimização (medidas, rotação, peso,
  unitização da filial ou a escolhida no plano). Bin com mais de um SKU: cada um fica com a parte proporcional ao volume
  que ocupa hoje. Na bin aberta em cima, a carga sobe até o máximo acima da borda do tipo ou até o vão do nível do
  endereço, o que for menor. O arranjo físico também limita: a ocupação final pode ficar abaixo de X% com unidades rígidas;
- **Max level sugerido**: a soma das capacidades, arredondada para baixo para **embalagens inteiras** (a 1ª embalagem
  habilitada na filial — o lote que o CD envia), nunca abaixo do saldo; com **Só aumentar** (padrão), nunca abaixo do
  max level atual;
- **Cobertura máxima (dias)** (opcional; vazio = sem limite): o max level sugerido passa a ser o menor entre o espaço e a
  saída por dia × os dias informados. Com embalagens inteiras, arredonda para baixo, mas nunca a menos de uma
  embalagem. O limite cede ao saldo, ao min level e, com **Só aumentar**, ao max level atual (desmarque para reduzir).
  SKU sem saída no histórico continua calculado só pelo espaço. A tabela e a planilha dizem a regra aplicada em cada SKU;
- **Tipos de material** (Cadastros → Produtos e medidas → *Tipos de material*, `/material-types`, tabela
  `material_type_rules`): lista os tipos dos produtos da empresa, cada um com **Permitir aumentar o max level**. Com a
  opção desmarcada (ex.: obsoletos), o SKU que é desse tipo na filial do plano nunca passa do max level atual, nem quando o saldo já é maior; sem max level
  atual, fica fora do plano. Reduzir continua possível com **Só aumentar** desmarcado. Vale para todas as filiais; tipo
  novo começa permitido;
- **Impacto**: ocupação das bins com o max atual → com o novo, soma dos max levels e, com o histórico de pedidos da
  filial, **cobertura** (dias = max ÷ saída por dia) e **reposições por mês** (saída por dia × 30 ÷ lote, lote = max −
  min); o período vem das datas dos pedidos ou do campo *Dias do histórico*;
- **Média da saída por dia** (`services/demand_rate.py`): **ajustada** (padrão) ou **simples** (unidades ÷ dias). A
  ajustada usa as saídas de cada dia, guardadas na importação (`pick_histories.flow`):
  - *demanda recente*: as saídas de 60 dias antes do fim do histórico valem metade das do último dia (campo ajustável;
    vazio = todos os dias iguais);
  - *picos*: um pedido isolado acima de 5 vezes o pedido típico do SKU (mediana; campo ajustável) conta só até esse
    limite. Precisa de saída em 5 dias ou mais, e pedidos grandes em mais de 1 a cada 10 dias com saída são demanda normal;
  - *itens novos*: contam desde a primeira saída, no mínimo 14 dias. É novo o SKU com saída em 2 dias ou mais que ficou
    mais tempo parado antes da primeira saída do que em qualquer intervalo depois dela.

  **Confiança da média**, por SKU: a margem é o erro padrão da média ÷ a média, pela variação das saídas entre dias
  ou entre semanas (a maior). *Baixa*: margem acima de 50%, menos de 5 dias com saída, menos de 14 dias contados ou
  item novo na média simples; *média*: acima de 25% ou
  menos de 30 dias contados; *alta*: o resto. Também cai quando a saída das últimas 4 semanas difere
  da média além da variação normal do SKU (acima de 25%, média; acima de 50%, baixa). Só avisa, não muda o max level.

  A tabela e a planilha mostram a média simples ao lado e os ajustes de cada SKU. Histórico sem data, salvo antes desta
  versão ou copiado de um projeto fica na média simples, com aviso: reenvie o arquivo e escolha *substituir*;
- **Parâmetros por filial** (`branches.plan_params`, `services/plan_params.py`): **Salvar para a filial** guarda a
  ocupação desejada, a cobertura máxima, os dias do histórico e os três campos da média. Eles preenchem o formulário ao
  abrir a tela ou trocar de filial, e a média vale também na Demanda e na Análise do item. Gerar um plano com outros
  valores é uma simulação: não muda as outras telas, e a tela avisa. A Análise do item aberta pelo plano usa os valores
  dele. **Voltar aos padrões** apaga os salvos. *Só aumentar*, *Arredondar* e *Unitização* não são salvos;
- **Filtros**: filial, armazém, endereço, SKU, tipo de material e tipo de embalagem;
- **Ações**: **Exportar** (planilha com todos os números por SKU) e **Aplicar max levels** (nos SKUs marcados ou em
  todos) — grava na política de estoque da filial.

## 6.0.11.3 Plano de obra e movimentação (rearranjo, recomposição e combinada)

As propostas mudam a planta e as estruturas; o **plano de obra** (`services/work_plan.py`) diz o que fazer fisicamente
para executá-las, com as bins e os materiais envolvidos. Botão **Plano de obra** em cada variação do **rearranjo**, em
cada opção da **proposta combinada** e no resultado da **recomposição** (das estantes marcadas). Etapas, na ordem:

1. **Planta** — estante que muda de lugar: esvaziar, mudar de lugar e recarregar (as bins e os SKUs vão com ela);
2. **Recomposição** — esvaziar, reespaçar os níveis ou trocar a estrutura e recarregar cada bin **no mesmo nível** (o
   endereço não muda). Estante que muda de lugar **e** é recomposta vira uma etapa só (**Planta + recomposição**:
   esvazia uma vez);
3. **Ocupar níveis ganhos** — a recomposição é **simulada sem gravar** e o *Por endereço* roda nas estantes recompostas
   com o **max level** como base, outros níveis liberados e só os tipos de bin que as estantes já usam: as bins que vão para os níveis novos (de outro nível do
   próprio endereço ou bins novas). Se nenhum SKU precisa do espaço, a tela diz quantas bins de capacidade sobram e
   aponta o *Plano de ocupação* (aumentar o max level) ou o *Pool* (trazer SKUs de outros endereços);
4. **Movimentar SKUs** — com a proposta gerada a partir do resultado do otimizador: cada SKU, de qual endereço para
   qual (hoje × proposta).

Cada etapa traz endereços, bins (por tipo), unidades, SKUs e **minutos estimados**, com os tempos da tela (segundos por
bin — tirada e recolocada —, minutos por estante movida, minutos por estante recomposta, segundos por unidade movida).
Resumo com etapas, bins, unidades e horas por etapa; **Exportar** gera a planilha do plano.

## 6.0.12 Unitização: embalagens, paletes e a chave que liga/desliga

**Chave de unitização** (na maioria das filiais a unitização não é viável; por isso vem desligada). Vale o modo da
filial; a rodada pode escolher outro modo só para ela (simulação); o SKU "nunca" fica sempre em unidades soltas; e só
entram as embalagens habilitadas na filial:

| Onde | Opções | Padrão |
|---|---|---|
| **Filial** (Cadastros → Filiais) | Desligada / Só caixas / Caixas e paletes | Desligada |
| **Rodada** (Por endereço e Pool) | Conforme a filial / Desligada / Só caixas / Caixas e paletes — o modo escolhido vale só nesta rodada (simulação) | Conforme a filial |
| **Projeto de filial nova** (Demanda, ou a linha *Unitização* da aba Imóvel) | Desligada / Só caixas / Caixas e paletes | Desligada |
| **SKU** (cadastro do produto) | Conforme a filial / Nunca (sempre unidades soltas) | Conforme a filial |

Desligada: as embalagens e os paletes fechados são ignorados (tudo em unidades soltas, como antes da unitização); o
desenho das bins não mostra caixas. Só caixas: usa as embalagens, mas nunca o palete fechado.

**Por tipo de bin — Armazena em** (cadastro e importação de tipos de bin, coluna *Armazena em*):

| Valor | Como a capacidade conta |
|---|---|
| **Unidades soltas** (padrão) | o arranjo das unidades; um produto marcado *Sempre na caixa* não vai para essa bin |
| **Caixas do produto** | embalagens inteiras × unidades por embalagem (o encaixe é feito com as medidas da embalagem) |
| **Unidades ou caixas** | embalagens inteiras primeiro e, no espaço que sobra ao lado e em cima delas, **peças soltas** (o desenho mostra as duas). O resto que não cabe solto vai numa embalagem aberta, no lugar de uma inteira. Vale com o SKU em *Automático*; a embalagem que não cabe na bin fica solta |
| **Palete fechado** | embalagens por camada (lastro) × camadas, limitadas pelo vão do nível e pelo peso máximo |

**Embalagens do produto** (produto → *Embalagens do produto*, `/products/{id}/packagings`): o produto tem uma
**lista de modelos de embalagem** (Cadastros → Modelos de embalagem) — as medidas externas e a tara vêm do modelo. Em
cada item da lista: a **quantidade** de unidades que vai no modelo (ou de embalagens de dentro, em **hierarquia**:
display de 6 un. → caixa com 4 displays → master com 2 caixas = 48 un.), o peso cheia (opcional; vazio = conteúdo +
tara), a ordem, as **filiais em que está habilitada** e as **paletizações**: tipo de palete (tipo de bin com *Armazena
em = Palete fechado*), caixas por camada e camadas — o mesmo palete pode ter mais de uma (baixo e alto).

**Quantidade vazia ("?")**: sem a quantidade de dentro, a embalagem não entra na otimização nem no arranjo (o SKU fica
em unidades soltas). Ao salvar, o sistema calcula pelas medidas; quando não dá, o aviso diz o motivo (o produto sem
altura, largura e comprimento, o modelo sem medidas, a embalagem de dentro sem medidas ou a peça que não cabe no
modelo). Quando as medidas que faltavam chegam (Coleta de medidas, Medidas em lote, cadastro ou importação do produto,
cadastro do modelo), as quantidades vazias são calculadas sozinhas e o conteúdo das bins é recalculado. Em
*Embalagens dos produtos*, o filtro **Só sem quantidade** lista as que faltam, com o motivo.

**Por que em unidades soltas**: no desenho do arranjo (Ajuste do arranjo, endereço, 3D da bin), um SKU que tem
embalagem e ficou em unidades soltas mostra o motivo: o tipo de bin guarda só unidades (*Armazena em*), a unitização
da filial está desligada, o SKU está para nunca unitizar ou em *Sempre em unidades soltas*, nenhuma embalagem está
habilitada na filial, a embalagem está sem quantidade ou sem medidas, ou a embalagem não cabe na bin. O desenho usa o
modo de unitização e as embalagens habilitadas na filial do endereço (como a capacidade).

**Hierarquia no modelo (independe dos produtos):** no cadastro do modelo de embalagem, **Contém** é uma **lista** de
modelos com a quantidade de cada um, na ordem de preferência (ex.: o MASTER contém 4 CX-P **ou** 2 CX-M; a CX-P contém 6
DISPLAY). Ao aplicar o MASTER num SKU (tela, lote, importação ou planilha do projeto), vale o 1º da lista que o SKU já
tem; se não tiver nenhum, o 1º é criado nele (com a cadeia de baixo), nas mesmas filiais — não é preciso ter a caixa
antes. O botão **Calcular** da tela do modelo mostra quantos de cada modelo cabem e avisa o que não cabe (quantidade
vazia = quantas cabem; ao salvar, quantidade maior que a que cabe é recusada).

**Herança pela hierarquia** (`services/packaging.py`, `inherited`): o SKU que tem a embalagem X tem também, sem
cadastro, todo modelo que contém X (e o que contém esse modelo). Nada é gravado no SKU: mudar o *Contém* vale na hora.
- Quantidade do *Contém* (vazia = quantas cabem), peso = conteúdo + tara, paletização calculada, nas mesmas filiais da
  embalagem de dentro. Mais de um modelo de fora: o SKU herda todos, do menor para o maior.
- Entram na otimização **depois** das embalagens cadastradas, e por isso só com *Embalagens diferentes por bin*.
- O modelo cadastrado no SKU vale no lugar do herdado (mesmo sem filial habilitada).
- **Não usar neste SKU** (Embalagens do produto) deixa um modelo de fora, com o que só chega por meio dele; **Voltar a
  usar** desfaz. A tela do modelo lista em quais modelos ele vai dentro e quantos SKUs os herdam.
- O filtro por tipo de embalagem e a lista *Embalagens dos produtos* mostram só as cadastradas. No projeto de filial nova,
  o SKU com lista na aba *Embalagens dos SKUs* usa só a lista.

**Cadastro em lote (o jeito rápido):**
- **1º nível:** em **Produtos**, marque os SKUs (ou escolha "todos os filtrados") → **Aplicar embalagem**: escolha o
  modelo, as filiais habilitadas e o palete; quantidade, peso cheia e caixas por camada × camadas vazios são
  calculados pelas medidas de **cada** SKU. SKU que já tem o modelo: atualizar ou pular;
- **corrigir** (`services/packaging_fix.py`): em **Embalagens dos produtos**, filtre pelas medidas do produto, tipo de
  material, modelo ou quantidade atual, marque as embalagens (ou "todas as filtradas") → **Corrigir**: troque o modelo
  e/ou a quantidade (manter, calcular pelas medidas ou informar). A **prévia** mostra o antes e o depois de cada SKU, e só
  a confirmação grava. O peso cheia e a paletização das corrigidas, e das que as contêm (caixa → master), são refeitos;
  filiais e ordem não mudam. Ficam como estão, com o motivo: o SKU que já tem o modelo novo e o conteúdo que não cabe
  nele. *Medidas em lote* tem atalhos para esta tela e para **Aplicar embalagem**, com o mesmo filtro;
- **níveis acima:** em **Cadastros → Embalagens dos produtos** (`/packagings`), filtre pelo modelo (ex.: as caixas),
  marque as embalagens (ou "todas as filtradas") → **Aplicar nível acima**: o modelo escolhido (ex.: master) passa a
  conter a embalagem marcada de cada SKU (quantidade vazia = quantas cabem). A mesma tela remove em lote;
- **outras filiais:** na mesma tela, marque as embalagens (ou "todas as filtradas") → **Aplicar Embalagem nas
  Filiais** → escolha as filiais. Elas são habilitadas também nessas filiais, sem sair das que já estavam e sem mudar
  quantidade, peso ou paletes;
- o botão **Calcular** da embalagem de um produto preenche a quantidade, as paletizações e o **peso da embalagem
  cheia** (conteúdo + tara do modelo, pela cadeia inteira); ao salvar (ou aplicar em lote), o peso calculado fica
  gravado.

**Escolha na otimização:**
- a otimização de uma filial só usa as embalagens **habilitadas naquela filial** (e só com a unitização da filial
  ligada); a 1ª habilitada (pela ordem) é a primeira opção em toda bin; com **Embalagens diferentes por bin** marcado no
  SKU, onde ela não cabe entra a próxima habilitada (ex.: caixa no picking, master no palete); desmarcado, onde a 1ª
  não serve o SKU fica em unidades;
- no palete fechado, entre as paletizações cadastradas para **aquele** palete, a que mais guarda (dentro do vão e do
  peso); **sem paletização para o palete, o sistema calcula pelas medidas e avisa** (no resultado do Pool e do projeto,
  e na tela de embalagens do produto: *Sem paletização (calculada)*);
- *Guardar nas bins de unidades ou caixas* (Automático / Sempre em unidades soltas / Sempre na caixa) continua por SKU.

**Quantidades: cadastradas, validadas e sugeridas.** Botão *Calcular* (e ao salvar/importar): quantidade vazia = o
máximo que cabe pelas medidas (unidades ou embalagens de dentro); lastro pelo encaixe na base do palete; camadas pela
altura máxima de carga (*Máximo acima da borda* do palete ou 150 cm) e pelo peso máximo. Avisa quando o conteúdo não
cabe, quando o lastro não cabe na base ou quando a embalagem não tem medidas.

**Modelos de embalagem** (Cadastros → Modelos de embalagem): caixas-padrão com medidas externas e tara, usadas por
várias embalagens. Um modelo em uso não pode ser excluído.

- **Medidas internas (opcionais):** altura, largura e comprimento do espaço para o conteúdo. Quando informadas (as
  três, sem passar das externas), o cálculo de *quantas peças ou caixas cabem* usa esse espaço. Isso vale para a
  quantidade vazia da embalagem do produto, o *Contém* do modelo, o botão Calcular e o aviso "não cabem pelas medidas".
- Sem as internas, o cálculo usa as externas, sem descontar a parede: pode prometer mais peças do que cabem de verdade.
- A arrumação da caixa nas bins e nos paletes usa sempre as medidas externas.
- Quantidade informada vale sempre; as medidas só calculam a vazia e avisam o que não cabe.
- **Recalcular Capacidade** (botão no modelo e na lista de modelos, `/packaging-models/{id}/recalc`,
  `services/packaging_recalc.py`): a quantidade, o peso cheia e a paletização ficam gravados no SKU e não mudam sozinhos
  com as medidas. O botão salva o modelo e mostra o gravado × o que cabe hoje, em cada SKU que o usa, nas embalagens que
  o contêm (caixa → master) e no *Contém* dos modelos. Só os marcados são gravados: desmarque os de quantidade definida
  pelo fornecedor. SKU em que só o peso difere vem desmarcado (pode ser peso de balança). Com mais de uma paletização no
  mesmo palete (baixo e alto), as camadas escolhidas ficam, até o que cabe. O que não dá para calcular (produto sem
  medidas, peça que não cabe) fica como está, com o motivo.
- **Ao mudar as medidas de um modelo** (cadastro, importação de modelos ou planilha do projeto): a divisão calculada do
  saldo nas bins é refeita, e o sistema avisa quantos SKUs ficaram com quantidade ou paletização diferente da calculada
  (no cadastro, abre a conferência; nas importações, uma nota no resultado). O arranjo conferido e o max level não mudam.
- **Otimização guardada:** mudar embalagem, paletização, filiais habilitadas ou o cadastro da filial invalida o
  resultado em cache e o plano da tela: o *Aplicar* pede para otimizar de novo.

**Importações:**
- **1. Filiais**: coluna opcional *Unitização* (desligada, só caixas, caixas e paletes);
- **6.0 Modelos de embalagem** (`/imports/packaging_models`): código, nome, medidas, tara, medidas internas
  (opcionais: *Altura interna*, *Largura interna*, *Comprimento interno*, também na aba Embalagens da planilha do
  projeto) e *Contém* — um ou mais
  modelos com a quantidade (`CX-P:4, CX-M:2`; com um só, vale também a coluna *Quantidade*; vazia = quantas cabem);
- **6.1 Embalagens do produto** (`/imports/packagings`): uma linha por produto × modelo de embalagem × palete — SKU,
  Modelo de embalagem, Quantidade, Feita de (outro modelo do produto), Peso cheia, Filiais habilitadas (todas, nenhuma
  ou códigos; nova = todas), Ordem, Palete, Caixas por camada, Camadas;
- **Produtos**: as colunas *Unidades por caixa*, *Modelo de embalagem* (ou as medidas da caixa: o modelo
  "EMB-AxLxC" é criado), peso da caixa, *Palete*, *Caixas por camada*, *Camadas* gravam a embalagem daquele modelo
  (nova = habilitada em todas as filiais); também *Guardar em*, *Unitização do SKU* (conforme a filial/nunca) e
  *Embalagens diferentes por bin* (sim/não);
- **Planilha do projeto**: a aba **Embalagens** cadastra os modelos (com *Contém* e *Quantidade*); a aba nova **Embalagens dos SKUs** traz a lista de
  cada SKU (SKU, Modelo, Feita de, Quantidade, Peso cheia, Habilitada, Ordem, Palete, Caixas por camada, Camadas — uma
  linha por SKU × modelo × palete); a aba **SKUs** aceita ainda as colunas de uma embalagem, *Unitização do SKU* e
  *Embalagens diferentes por bin*; a aba **Bins** tem *Armazena em*; a aba **Imóvel** aceita a linha *Unitização*. Sem
  a lista na planilha, o projeto usa as embalagens do cadastro habilitadas na filial de referência da demanda (sem
  filial de referência, todas). Ao criar a filial pelo projeto, a lista vai para o cadastro dos produtos, habilitada
  na filial nova (as marcadas como habilitadas), e a filial nasce com a unitização do projeto.

**No 3D do projeto:** a cor das bins **Unitização** separa unidades soltas, embalagens inteiras (caixas) e palete
fechado; a chave **Caixas nos paletes** desenha as caixas empilhadas em cada palete fechado (lastro × camadas, pela
paletização cadastrada ou calculada); o clique numa bin mostra como o SKU está guardado nela (ex.: "palete fechado:
24 × MST-PAR de 96 un. — 6 por camada × 4 camadas (paletização cadastrada)").

**Projetos de exemplo:** o exemplo **Unitização: caixas, masters e paletes** (com a aba **Pedidos**: um mês de
histórico para a posição pela saída e o simulador) mostra tudo — no resultado e no 3D — bins de unidades, de caixas
(BIN-CX) e de "unidades ou caixas" (BIN-8), palete PBR e meio palete; a hierarquia fica nos modelos (MST-PAR contém 4
CX-PAR ou 4 CX-P; CX-PAR contém 4 DSP-PAR); um SKU para cada situação: master de parafusos no palete inteiro com duas paletizações
(baixo e alto; display e caixa não habilitados), lâmpada "sempre na caixa" na bandeja de caixas, rejunte em caixas na
bin "unidades ou caixas" (com o master como alternativa), lata com paletização cadastrada, argamassa no meio palete
sem paletização (calculada e avisada), lastro maior que a base (aviso), SKU que nunca usa embalagem, embalagem não
habilitada, "sempre em unidades soltas" e quantidades vazias calculadas pelas medidas. Os outros exemplos trazem a aba Embalagens (CX-P, CX-M, CX-G), *Armazena em* nas bins e a embalagem de
cerca de metade dos SKUs; os volumosos vêm no palete PBR.

**Migração:** a caixa e o palete gravados no produto pela versão anterior viram uma embalagem do produto (com o modelo
informado ou um "EMB-AxLxC" criado pelas medidas), habilitada em todas as filiais, com a paletização — automaticamente
ao iniciar.

Limitação: o palete fechado não é forçado a ter um único SKU.

## 6.1 Posição pela saída nos modos Por endereço e Pool

A posição dos SKUs pela saída também vale para as filiais existentes: é a etapa **Posição pela saída** nas telas *Por endereço* e *Pool*.

- **Histórico de saídas por filial:** envie uma planilha com a aba **Pedidos** (pedido, SKU, quantidade, data opcional) ou uma lista de SKUs com a coluna **Saída** — pela etapa *Posição pela saída*, por **Importações → 8. Histórico de pedidos** (`/imports/history`) ou pelo botão *Histórico de pedidos* da planta. Depois do envio, uma tela de **conferência** mostra o tipo, a aba e as colunas sugeridas (um `<select>` por campo) e a amostra da aba com as colunas marcadas: dá para trocar, por exemplo, "Código" por "Produto" como SKU antes de importar. Há a opção *Converter quantidades para valor absoluto*. O histórico fica salvo para a filial, só o resumo (tabela `pick_histories`), e pode ser substituído ou removido (também na tela de Importações). **Somar ou substituir:** quando a filial já tem um histórico, a tela de conferência pede a escolha a cada envio (nada é substituído sem perguntar).
  - *Somar* junta o novo período ao salvo e exige a **data** dos pedidos nos dois. Pedidos de um dia que já está no histórico não são contados de novo. No primeiro e no último dia de cada arquivo, que podem estar pela metade, vale o número do pedido: só entram os que faltam. Pedidos sem data ficam de fora, e a mensagem diz quantos.
  - Se os arquivos deixarem mais de 7 dias sem pedidos entre eles, esse intervalo não conta nos dias do histórico (saída por dia, cobertura).
  - Os **pares que saem juntos** são aproximados depois de somar: cada resumo guarda só os que saíram juntos 2 vezes ou mais (até 5.000).
  - Para corrigir um período já importado, use *Substituir* com o arquivo completo: somar mantém os dias como estavam.
- **Caminhada estimada pelo endereço:** o sistema não tem a planta de uma filial existente, então a conta é: corredores de distância até o *corredor mais perto da expedição* × *distância entre corredores* + posição da estante no corredor × *frente da estante*. As estantes 01/02 ficam na ponta da expedição; ímpares de um lado e pares do outro.
- **Zona de ouro:** vem da estrutura cadastrada na estante (início/fim em cm). Sem estrutura, vale o campo *Níveis de ouro* (ex.: 2,3). Um nível fora dela "custa" os metros informados.
- **Pool:** os SKUs mais procurados por bin escolhem primeiro e, entre bins equivalentes, ficam nos endereços mais fáceis. Os itens C não disputam esses endereços, e quem sai junto fica perto do parceiro já posicionado. O objetivo do pool (menos bins, volume…) continua mandando: a posição pela saída entra como desempate antes da proximidade de hoje. No motor exato, todos os SKUs com saída disputam os endereços, com o peso da procura de cada um, e os pares que saem juntos não entram no cálculo.
- **Por endereço:** os produtos ficam nos endereços, então o resultado sugere **trocas de endereço aos pares**. As trocas são entre endereços com um único SKU e exatamente as mesmas bins (sempre viáveis), e só quando o mais procurado ganha pelo menos 2 m. As trocas não são aplicadas automaticamente.
- **Indicadores hoje → plano/trocas:** caminhada média por saída (ponderada pela popularidade; também a de uma posição ao acaso), saídas na zona de ouro e distância entre os pares que mais saem juntos.

**Simulação de separação no resultado (hoje × proposta):** com o histórico de pedidos da filial (aba Pedidos), o resultado de *Por endereço* e *Pool* traz o cartão **Simulação de separação: hoje × proposta**: os pedidos da amostra percorridos com os SKUs **onde estão hoje** (saldo) e **onde ficam na proposta** do solver (no Pool, as bins realocadas; no Por endereço, as trocas sugeridas). Mostra caminhada total, horas de separação e caminhada média por pedido, **por dia** (com a coluna Data no histórico) e **por pedido** (os 400 de maior diferença), na rota otimizada, na serpentina ou na lista de separação. O tempo usa a velocidade e o tempo fora da zona de ouro da etapa Posição pela saída (o tempo por parada e por peça vem de **Configurações → Simulação de separação**); a distância é a mesma da posição pela saída (planta desenhada, quando houver, ou a estimada pelo endereço). Sem saldo no escopo (filial recém-criada) não há situação atual para comparar. **Em 3D:** com a planta da filial desenhada, o botão **Ver em 3D** (e o ícone em cada dia e em cada pedido) abre o Arranjo 3D da planta com **dois separadores** fazendo os mesmos pedidos — **Hoje** (vermelho), com os SKUs onde estão, e **Proposta** (verde), onde ficariam — na rota escolhida (otimizada, serpentina ou lista), um pedido ou o dia inteiro, com painel, tempos e gravação de vídeo. O cenário mostra as bins de hoje; as paradas da proposta acendem os endereços para onde os SKUs iriam. A proposta fica guardada na memória do servidor (as últimas 30 otimizações): depois de reiniciar, rode a otimização de novo para abrir o 3D.

## 7. Modelos de estrutura nos depósitos existentes

> **Termos:** *tipo de estrutura* = a família (porta-palete, estante, câmara: peças, porta, condição); *modelo de
> estrutura* = a especificação (frente, profundidade, altura, níveis e vão) que várias estantes físicas seguem; *estante*
> = a estante física do depósito (ex.: B-01), que segue um modelo. Ex.: a estante B-01 usa o modelo PP-270-110, do tipo
> porta-palete.

As estruturas cadastradas também descrevem as estantes que já existem (vínculo *estante → estrutura*):

- **Capacidade dos níveis → Aplicar modelo**: escolha as estantes (corredor/estante, aceita faixas como `01-04`) e a estrutura. O sistema grava o vínculo e a folga acima da bin, define o vão de cada nível e calcula quantas bins de cada tipo cabem por nível (ver 7.1). Opcionalmente cria os níveis que faltam e remove os limites manuais dessas estantes. A tabela mostra a estrutura de cada estante.
- **Gerar endereços em lote**: as estantes geradas podem receber uma estrutura na hora.
- **Mapa do estoque**: a estante mostra a estrutura (▤ código, com as medidas no tooltip). A largura do nível passa a ser a frente do módulo, e o vão da estrutura vale quando o nível não tem vão próprio.
- **Projeto de filial nova → Gerar cadastro da filial**: cada estante criada já fica vinculada à estrutura do plano.
- **Otimização por endereço e pool**: novo critério/objetivo **Menor custo de bins (R$)**, na heurística e no motor exato, que também pode entrar na ordem de prioridade.
- Uma estrutura em uso por alguma estante não pode ser excluída.

### 7.1 Capacidade calculada × limite manual

Com a estrutura aplicada à estante, ninguém precisa digitar a capacidade dos níveis:
- **Calculada** (`structure_service.recalc_capacities`): para cada tipo de bin inteiro com medidas, cabem
  *bins lado a lado na frente* × *bins na profundidade*, se a altura da bin + a folga cabem no vão do nível (o vão
  gravado no nível; sem ele, o da estrutura naquela posição). É a mesma conta do projeto de filial nova. Tipo que
  não cabe fica sem capacidade no nível, e a otimização não o põe ali. Compartimentos valem a bin pai × as partes.
- **Recalculada sozinha** quando muda a estrutura (medidas, vãos), o vão de um nível (na tela, na importação, quando
  a estrutura sobe para acompanhar uma bin mais alta ou na recomposição) ou um tipo de bin (novo, medidas,
  importação); também ao abrir a tela, antes de cada otimização e ao iniciar o app.
- **Limite manual:** um número digitado na tabela, definido em lote ou importado. Vale o **menor** entre ele e o
  calculado, e serve para o que o cadastro não vê (pilar, sprinkler, regra de peso). Na tabela, aparece em amarelo
  com o calculado embaixo; apagar o número volta ao calculado; um limite igual ou acima do calculado não limita e é
  descartado. O filtro *Com limite manual* lista os níveis que têm um.
- **Sem estrutura:** o número digitado é a capacidade, como antes. Um tipo sem capacidade cadastrada no nível é
  estimado pela largura dos outros tipos, mas só se a altura dele cabe no vão do nível.
- **O que não cabe não vai para o nível** (`optimization_service.level_slots`, `LevelSlot.blocked`): na estante com
  estrutura, o tipo que ficou sem capacidade; em qualquer nível com vão, o tipo mais alto que ele. Vale na otimização por
  endereço e, no Pool, para as bins trazidas, as novas e os compartimentos juntados. No Pool, num nível em que o tipo não
  tem capacidade cadastrada, só entra a bin que não é maior (por fora) que as que já estão ali.
- **Folgas:** a folga acima da bin informada ao aplicar a estrutura fica gravada na estante. Na filial gerada por um
  projeto, valem as folgas e o aproveitamento da frente do projeto, e todos os tipos que cabem (não só o do plano).
- **Remover a estrutura** da estante mantém a capacidade que valia, agora como limite manual.
- **Bancos antigos:** ao atualizar, as capacidades gravadas viram limites manuais e, nas estantes com estrutura, a
  calculada é preenchida; os limites iguais ou acima dela são descartados. Os que ficarem abaixo aparecem no filtro
  *Com limite manual*, para revisar.

Vários tipos no mesmo nível continuam somando frações (2 de 6 CX-P + 1 de 3 CX-G = 67%); a soma das larguras, mais
exata, não é usada.

### 7.2 Armazenagem direto na estrutura (sem bin)

Alguns itens ficam soltos no nível, sem bin (caixas grandes, fardos). O serviço fica em `services/direct_store.py`.

**Cadastros:**
- **Produto → Acondicionamento**:
  - *Em bin ou direto na estrutura* (padrão);
  - *Exige bin*;
  - *Só direto na estrutura (sem bin)*.

  Na importação de produtos, a coluna opcional *Acondicionamento* aceita `bin`, `estrutura` ou `qualquer`.
- **Capacidade dos níveis → Direto na estrutura**: marca o nível como sem bins. A marcação é feita por nível, não no
  tipo de estrutura.

**Pool de bins:** só o Pool planeja os níveis diretos.
- O espaço do nível faz o papel da bin: **frente útil × profundidade da estrutura × vão do nível**. O produto empilha
  até a altura do vão, sem folga abaixo dele.
- Cada SKU fica num **endereço próprio do nível, lado a lado**. Ele ocupa a **faixa** mínima da frente, em cm inteiros,
  em que a quantidade cabe. O encaixe é o mesmo das bins (rotação, caixas, enchimento máximo). A soma das faixas não
  passa da frente útil.
- Quem vai para os níveis diretos:
  - os SKUs *Só direto*;
  - os SKUs *Em bin ou direto* que já estão num nível direto. Os outros ficam em bin.
- Os *Exige bin* nunca vão para um nível direto. As bins em endereços de níveis diretos saem do pool.
- Os SKUs que já estão num nível direto e cabem ali ficam onde estão.
- O estoque de outro produto num endereço direto bloqueia a faixa que ele ocupa.
- As cercas de condição (6.0.10.1) e a condição do tipo de estrutura continuam valendo.
- **Endereço em mais de um nível** (`storage_locations.direct_levels`, gravado no mapa do estoque): a capacidade do
  endereço é a soma dos níveis que ele ocupa, enchidos na ordem em que foram escolhidos, a partir do nível dele. No outro
  nível, ele conta como mais um endereço: no espaço fixo a frente é dividida também com ele, e no livre ele usa o que
  sobra dela. O Pool mantém o SKU ali quando ele cabe na soma, mas não escolhe sozinho ocupar outro nível. Mapa, 3D,
  cadastro do endereço e *Ajuste do arranjo* mostram a parte de cada nível. O nível não pode ser excluído nem deixar de
  ser direto enquanto algum endereço o ocupar;
- O quadro **Direto na estrutura (sem bin)** mostra, por SKU, a situação de hoje, o plano, a faixa da frente e a
  situação. *Aplicar* move o saldo. Quando falta espaço, o plano fica incompleto, e *Aplicar só os completos* deixa
  esses SKUs de fora.

**Otimização por endereço:**
- O endereço de um nível direto não recebe sugestão de bins. Ele aparece com a situação **Direto na estrutura (sem
  bin)**, que não é aplicável, com o motivo "o Pool de bins planeja este nível". Há aviso quando existem SKUs *Exige
  bin* soltos nele ou bins cadastradas no nível.
- O endereço que só tem SKUs *Só direto* recebe a mesma situação, com a indicação de usar o Pool.
- O SKU *Só direto* misturado com outros sai do cálculo das bins do endereço e aparece numa observação.
- Com *Outros níveis da estante*, um nível direto não recebe bins de outros endereços.

**Recomposição:** os níveis diretos não contam bins livres no ganho. Um nível direto com produto não fica com vão nem
profundidade menores que os atuais.

**Mapa, 3D e Raio-X:**
- **Mapa**: o nível direto tem fundo âmbar e o rótulo "direto na estrutura". O endereço com produto mostra a faixa
  aproximada que ocupa, também no tooltip. O endereço vazio aparece como um marcador estreito e não conta como "sem
  dimensão".
- **3D**: cada endereço direto com produto vira um bloco *Direto na estrutura* do tamanho da faixa (o mesmo encaixe
  das unidades do Pool), com legenda e painel próprios. Com *Saldos nas bins* ligado, o saldo aparece sólido dentro do
  bloco, na cor do SKU, com a altura pelo volume. *Ver embalagens desta estante* desenha as unidades no espaço do
  endereço; quando nenhuma pode ser desenhada (não cabe no espaço ou o SKU não tem medidas), o bloco do saldo continua
  no lugar, e o painel lista os endereços com unidades sem desenho.
- **3D, saldo a conferir**: o endereço de um nível com saldo e medidas, mas sem nada para desenhar, vira um bloco laranja
  com o motivo no painel: o endereço não tem bin e o nível não está marcado como direto, ou as bins dele não têm
  medidas. A largura é estimada pelo volume. O endereço genérico (sem nível) sem bin continua sem desenho.
- **Raio-X**: alerta para SKUs *Exige bin* soltos num nível direto e para SKUs *Só direto* fora dos níveis diretos.

**Arranjo das unidades** (`direct_store.direct_card`): o espaço do endereço (frente × profundidade × vão) faz o papel da
bin, em 2D e 3D. Aparece em:
- *Ajuste do arranjo*;
- tela do endereço, no lugar do conteúdo das bins;
- 3D da filial, no painel do bloco (*Arranjo das unidades*);
- quadro *Direto na estrutura* do Pool: hoje (endereços diretos) e no endereço planejado, com a reserva tracejada
  quando o plano é maior que o saldo;
- Otimização por endereço, na coluna de hoje (o nível direto não recebe sugestão).

Com vários SKUs no mesmo endereço, cada um fica na sua **faixa da frente, lado a lado** e com a profundidade toda, para
nenhum obstruir o outro (a mesma faixa da ocupação e do Pool). Quando as faixas não cabem na frente, ela é
repartida na mesma proporção das quantidades, e o que não cabe é apontado, sem ir para trás nem para a frente de outro. A
*Lotação máxima* aumenta todos na mesma proporção enquanto as faixas cabem lado a lado e enche cada faixa.

Um endereço de nível direto com bins cadastradas continua mostrando as bins.

**Limitações:**
- O slotting (curva PQR) não reposiciona as faixas diretas.
- No mapa, a faixa é estimada por volume ÷ (profundidade × vão). A do Pool e a do 3D usam o encaixe geométrico, por
  isso os números podem diferir um pouco. No 3D, o produto que não cabe no nível continua com a faixa por volume.
- O Pool não muda a quantidade de bins dos endereços comuns: só redistribui o saldo e junta ou separa compartimentos.
  Quem aumenta ou diminui bins é a Otimização por endereço.

---

## Idiomas e unidades de medida

Seletor na barra do topo (ícone de tradução): **Português (Brasil)**, **English**, **Español**, **中文（简体）**,
**Deutsch** e **Français**. Muda tudo: telas, mensagens, ajuda dos campos, gráficos/3D, relatórios em Excel e PDF.
Na primeira visita vale o idioma do navegador; a escolha fica no cookie `nk_lang`. Datas, números e moeda seguem o
idioma (1.234,5 / 1,234.5; R$, $, €, ¥ — só o símbolo: os custos são digitados na moeda de cada um, sem câmbio).

**Unidades** (mesmo menu): *Conforme o idioma* (imperial — in, ft, lb, ft², ft/s — em inglês; métrico nos
demais), *Métrico* ou *Imperial*. O banco guarda sempre o métrico; a conversão é só na tela:
- campos de medida (marcados com `data-u="cm"`, ou pelo fim do nome: `_m`, `_cm`, `_m2`, `_kg`) aparecem
  convertidos e voltam ao métrico ao salvar — salvar sem alterar mantém o valor exato (`static/units.js`);
- textos, títulos e desenhos são convertidos no servidor (`i18n.units_in_html`) e no JavaScript (`_t`);
- relatórios: colunas com a unidade no título (“Altura (cm)”) têm os números convertidos.
- **Planilhas de importação são sempre métricas** (cm, m, kg, L), em qualquer idioma — as telas de
  importação avisam. Os títulos de colunas, abas e palavras-chave (“Não usar”, “Fixa”...) são aceitos em
  qualquer um dos 6 idiomas: um modelo baixado em inglês ou chinês volta a ser lido igual.

PDF em chinês: embute uma fonte do sistema com chinês (WenQuanYi, Noto CJK, Microsoft YaHei...; ou o arquivo
indicado em `SLOTTA_CJK_FONT`). Sem nenhuma, usa a fonte STSong-Light do reportlab, que depende do leitor de PDF.

Para desenvolvedores:
- textos ficam em português no código e são marcados com `_("Texto {x}", x=...)` (Python/telas),
  `_h(...)` (texto com HTML), `N_(...)` (constantes de módulo) e `_t('Texto {x}', {x})` (JavaScript);
- `python scripts/i18n_extract.py` atualiza `locales/messages.json`; `--check` lista o que falta traduzir em
  `locales/<idioma>.json` (formato `{"texto em português": "tradução"}`); `tests/test_i18n.py` exige todos
  traduzidos, com os mesmos `{marcadores}` e tags;
- resultados de otimização salvos guardam os textos no idioma em que foram gerados.

## Guia e onboarding

O menu **Guia** (barra do topo) tem:
- **Tour desta tela:** destaca, passo a passo, os campos e botões da tela aberta, com o que fazer e o conceito por trás. Um ponto no botão *Guia* avisa quando a tela tem um tour ainda não visto;
- **Guia passo a passo** (`/onboarding`): trilhas (explorar com um exemplo, cadastrar a operação, otimizar, posição pela saída e trajeto, planta e 3D). As etapas ficam marcadas conforme o cadastro avança, e o Painel convida para a próxima;
- **Conceitos em linguagem simples:** glossário (endereço, bin, enchimento, objetivo, desempate, curvas ABC e PQR, zonas de ouro…), com o link para o ponto da tela onde cada um aparece;
- **Reiniciar o onboarding:** marca todos os tours como não vistos.

O progresso é por usuário (ver *Acesso*). Para desenvolvedores: os tours, o glossário e as trilhas ficam em `services/onboarding.py`, e o tour no navegador em `static/onboarding.js`. Campo novo destacado num tour precisa existir na tela de exemplo do tour (`tests/test_onboarding.py`).

## Ajuda nos campos

Todo campo de toda tela tem um cartão de ajuda: ao passar o mouse (ou focar o campo com o teclado) aparecem o nome, a explicação e um **desenho** com a parte de que o campo trata em destaque — por exemplo, a cota "1º nível" na estante, a coluna da planilha no mapeamento ou o corredor na planta.

- **Ligar/desligar:** botão *Ajuda nos campos* na barra do topo (a escolha fica salva no navegador).
- **Catálogo:** `services/field_help.py` — uma regra por campo (tela, nome do campo, título, explicação e desenho). Vale a primeira regra que casa; as telas mais específicas vêm antes.
- **Desenhos e cartão:** `static/field_help.js` (SVG; funções `D.*`, com o destaque escolhido pela regra, ex.: `rack:base`).
- **Campo novo:** inclua a regra no catálogo. O teste `tests/test_field_help.py` percorre as telas e falha se algum campo ficar sem ajuda ou apontar para um desenho que não existe.

## Testes

```bash
pip install -r requirements-dev.txt
python -m pytest tests
```

Os testes usam um banco SQLite próprio, em pasta temporária (não tocam no banco do app), e entram como administrador (`tests/conftest.py`). Com `SLOTTA_TEST_DB_URL` eles rodam em um PostgreSQL (o banco indicado é **apagado** no início); a publicação roda nos dois bancos. Além das regras de negócio, eles conferem que todo texto está traduzido (`test_i18n.py`), que todo campo tem ajuda (`test_field_help.py`) e que todo seletor dos tours existe na tela (`test_onboarding.py`).

Para rodar a suíte num PostgreSQL, use `SLOTTA_TEST_DB_URL` com um banco **descartável** (o schema `public` é apagado no
início): `SLOTTA_TEST_DB_URL=postgresql://postgres@localhost/slotta_test python -m pytest tests`.

A ordem dos testes é **aleatória** (pytest-randomly) e a semente aparece no cabeçalho; para repetir a mesma ordem, use
`python -m pytest tests --randomly-seed=<semente>` (na publicação, a semente é o número da execução). Cada arquivo começa com
o banco só com o cadastro inicial, e cada teste começa sem o que o servidor guarda em memória (rodadas e cache do otimizador,
filiais fictícias, histórico de desfazer, configurações, idioma e empresa): veja `_fresh_db` e `_fresh_memory` em
`tests/conftest.py`. Um cache novo em memória deve entrar em `_reset_memory`. Por isso cada arquivo também passa sozinho:
`for f in tests/test_*.py; do python -m pytest -q "$f" || echo "FALHOU $f"; done`.

## Estrutura do Projeto

- `main.py`: entrypoint FastAPI.
- `database.py`: motor SQLite + WAL (ou PostgreSQL, com `SLOTTA_DB_URL`), sessões e migrações automáticas (tabelas e colunas novas, ajustes de dados na inicialização).
- `models/`: entidades SQLAlchemy.
- `services/`: regras de negócio (otimizadores, projeto de filial nova, planta, simulador, 3D, importações, i18n, ajuda dos campos, onboarding).
- `routers/` e `templates/`: telas (Jinja2 + Bootstrap 5) e os endpoints JSON pontuais.
- `static/`: JavaScript compartilhado (traduções, unidades, ajuda dos campos, tours, aparência 3D).
- `locales/`: catálogos de tradução; `scripts/`: extração das traduções e geração das planilhas de exemplo.
- `samples/`: planilhas de exemplo; `tests/`: testes automatizados.

## Importante: Atualizar para uma nova versão

**Troca do nome (Neokioski → Slotta):** nada precisa ser feito. Com o `neokioski.db` na pasta do app (e sem um
`slotta.db`), o app continua usando esse banco; para passar ao nome novo, renomeie o arquivo para `slotta.db` com o app
parado. As variáveis de ambiente antigas (`NEOKIOSKI_DB_URL`, `NEOKIOSKI_ADMIN_PASSWORD`, `NEOKIOSKI_CJK_FONT`) continuam
valendo; as novas são `SLOTTA_DB_URL`, `SLOTTA_ADMIN_PASSWORD` e `SLOTTA_CJK_FONT`.

**Marca:** o logo (um "S" feito com as longarinas e os montantes de uma estante, com uma bin no nível do meio) fica em
`static/brand/`: `slotta-icon.svg` (ícone e favicon), `slotta-logo.svg` (ícone + nome, para fundo claro),
`slotta-logo-light.svg` (para fundo escuro) e os PNGs de 180 e 512 px.


Substitua os arquivos do projeto e **mantenha o arquivo do banco** (`slotta.db` ou, em instalações de antes da troca do nome, `neokioski.db`). Ao iniciar, o sistema ajusta o banco sozinho: cria tabelas/colunas novas e reaplica as regras de consistência (ocupação dos endereços, endereço padrão dos produtos, níveis dedicados, vão e capacidade calculada dos níveis). Faça uma cópia de segurança do `.db` antes de prosseguir.
