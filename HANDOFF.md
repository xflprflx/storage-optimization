# HANDOFF — Slotta (otimização de armazenagem)

## 1. Objetivo
Slotta é uma aplicação web em pt-BR, com mais 5 idiomas, para quem planeja depósitos/filiais. Ela modela o estoque físico: filiais, armazéns, endereços, estantes/níveis, tipos de bin, produtos e saldos. Também otimiza a armazenagem, com bins por endereço, Pool, slotting/posição pela saída, rearranjo de estantes e recomposição das estruturas, e gera planos de movimentação/obra.

O usuário final opera tudo pela UI SSR. O resultado esperado são telas completas, regras consistentes com o cadastro e desfazer onde houver edição. O README.md é o manual completo, por seção (ex.: "6.0.2.1 Editar no mapa do estoque"); consulte-o antes de mudar comportamento.

## 2. Stack e arquitetura
- Python ≥3.11 (aqui 3.13), FastAPI + Jinja2 (SSR), SQLAlchemy 2, SQLite (`slotta.db` na raiz, ignorado no git), OR-Tools, openpyxl, reportlab.
- PostgreSQL opcional: `SLOTTA_DB_URL=postgresql://…` (driver `psycopg[binary]`, no requirements). `database.IS_SQLITE` separa o que é de cada dialeto.
- Front: Bootstrap + JS inline nos templates. CDN só cdn.jsdelivr.net. Sem build.
- `main.py`: app, middlewares, inclui os `routers/*`. `database.py`: engine, `init_db()` = `create_all` + migrações manuais com `ALTER TABLE ADD COLUMN`.
  - Tabela nova: basta o modelo, que entra via `create_all`.
  - Coluna nova em tabela existente: adicione o ALTER em database.py, perto da linha 138.
- Regras de negócio em `services/*`; routers finos. Respostas HTML via `render()` / `redirect(url, msg, level)` (routers/common.py).
- i18n: `_()`/`_h()` no Jinja, `_t()` no JS (static/i18n.js), `N_`/`_` em Python (services/i18n.py). Chaves são o texto pt-BR; traduções em `locales/{en,es,fr,de,zh-CN}.json`.
- Ajuda de campo: `services/field_help.py`, regras `R(path_regex, key, título, desc, "desenho:destaque")`.
  - `key` = name do campo ou `#id`; vale a primeira regra que casa.
  - Desenhos em `static/field_help.js` (ex.: `rack:top`, `rack:gap`, `rack:levels`, `addr:all`, `stock:qty`).
  - `tests/test_field_help.py` exige regra para todo campo e que o desenho exista.
- SQL portável:
  - `nk_fold`/`nk_canon` são funções Python no SQLite e funções SQL no Postgres (`database._PG_FUNCTIONS`, extensão `unaccent`, criadas no `init_db`).
  - Use `func.aggregate_strings` (não `group_concat`) e `database.sql_total()` (não `TOTAL()`).
  - Consulta que pode falhar: `database.try_sql()`, porque no Postgres um erro aborta a transação.
- Formulários não perdem dados (`tests/test_form_roundtrip.py`):
  - Cada tela de edição é aberta e salva sem mudanças; o banco inteiro tem de ficar igual. Inclui o "Só salvar" do projeto de filial nova.
  - Os dados de teste (`rich`) preenchem todas as colunas opcionais, e um teste exige isso. Coluna nova: preencha em `rich` ou justifique em `OPTIONAL_OK`. Tela de edição nova: entra em `PAGES`.
  - Dado que não está no formulário (veio de importação ou planilha) precisa ser mantido pelo handler. Foi assim que as embalagens dos SKUs se perdiam no projeto.
- Sem N+1 nas listagens:
  - Carregue relações lidas no template com `selectinload` e vários níveis de uma vez com `level_service.get_levels`/`ensure_levels`/`usage_for` (consultas por filial/armazém, não por linha).
  - `tests/test_query_counts.py` confere que `/levels` e `/structure-kinds` fazem o mesmo número de consultas com poucas e muitas linhas; acrescente ali as telas novas de listagem.
- Env vars: `SLOTTA_DB_URL` (ou legado `NEOKIOSKI_DB_URL`), `SLOTTA_TEST_DB_URL` (testes num banco externo, que é apagado), `SLOTTA_ADMIN_PASSWORD`, `SLOTTA_CJK_FONT`, `NK_OR_DEBUG`, `NK_OR_LOG`, `NK_PYTHON`/`NK_PORT` (start.sh).

## 3. Mapa do código (o que mais mexemos)
- `models/entities.py`: todos os modelos.
  - Chave: StorageLocation, LocationBin (único `uq_location_bin_type_level` = location+bin_type+shelf_level), BinContent, StockItem, StockPolicy, ShelfLevel, LevelCapacity (calc_bins/manual_bins/max_bins).
  - Estrutura e estantes: StructureType (`vaos()`), BayStructure (estante→modelo, first_level_cm, cap_params), BayLock, LockReason.
  - Outros: UnaddressedStock (novo), RecompositionLog.
- `services/map_edit.py`: edição visual do mapa, com desfazer em memória por usuário (`_UNDO`, `UNDO_MAX=20`).
  - Foto e restauração: `snapshot`/`restore` cobrem endereços, bins, conteúdo, saldo, política padrão, níveis, capacidades, BayStructure, BayLock, `pending_ids` e `new_types`.
  - Endereço e bins: `adjust_bins`, `move_bins`, `delete_location(keep_items)`, `rename_location(confirm_stock)`.
  - Nível e lote: `update_level`, `delete_level`, `batch`.
  - Estante: `parse_bays`, `bay_info`, `bay_structure(confirm_spill)`, `bay_locks`, `add_level`, `save_as_structure`, `_bay_vaos`, `_differs`.
  - Pós-ação: `_finish()` aplica spill_overflow + fit_structure + capacity_warnings.
- `routers/map_edit.py`: rotas JSON `/layout/edit/*`.
  - Endereço/bins/nível/lote: bins, move, location/delete, location/rename, level, level/delete, batch.
  - Estante: bay (GET), bay/structure, bay/locks, bay/level, bay/save-model.
  - Desfazer: undo (GET/POST).
  - `_out()` mapeia level: danger→400, confirm→409 (`confirm:true`), resto 200.
- `templates/layout/index.html`: mapa SVG + edição.
  - `api(path, body, confirmKey)` faz o fluxo 409→`confirm()`→reenvia com a chave.
  - Painéis: `openLeaf`, `openLevel`, `openMulti`, `openBay`, `bayForms`, `openMove`.
  - Toasts `toast(msg, level)`; arrastar/laço nos handlers mousedown/mouseup.
- `routers/stock.py` + `templates/stock/pending.html`: "Saldos sem endereço" (`/stock/pending`, assign/discard).
  - Link no Painel (`routers/dashboard.py` `_count_unaddressed`, `templates/dashboard.html`) e botão em `templates/stock/list.html`.
- Níveis e estruturas:
  - `services/level_service.py`: ensure_level, bay_levels, spill_overflow, fit_structure, matching_levels.
  - `services/structure_service.py`: apply_structure, remove_structure, recalc_capacities, `_level_codes`.
  - `services/bay_locks.py`: set_locks.
  - `routers/levels.py`: tela "Capacidade dos níveis", equivalente em formulário.
- Otimização: `services/recompose.py` (recomposição + undo via RecompositionLog), `services/pool_optimizer.py`, `services/slotting.py`, `services/run_store.py` (rodadas guardadas para Aplicar), `services/work_plan.py`, `services/rearrange.py`. No rearranjo, o giro de bloco (`blocks`, `rotate_block`, `_rotate_variants`) desmonta um bloco de fileiras e o remonta no outro sentido; com "Aceitar giros que perdem estantes" (`allow_loss`) entram também os que não cabem inteiros. `lateral_delta` devolve os pares de estantes que se separam/juntam, listados no plano de obra.
- Multiempresa:
  - `services/tenancy.py`: empresa ativa (ContextVar), filtro automático, `use()` e `system()`;
  - `models/entities.py`: `TenantMixin`, `Company`, `UserCompany`;
  - `routers/companies.py`: tela Empresas (superadmin) e `/company/switch` (o seletor do menu);
  - `services/auth.py`: `companies_of`, `switch_company`, `company_admins`, `owns_account`;
  - `database.py`: `_migrate_multicompany` e `init_company` (rotinas de manutenção, empresa por empresa).
- `scripts/i18n_extract.py`: extrai as chaves para `locales/messages.json`; `--check` falha se faltar tradução.
- `tests/`: pytest, 208 testes. `conftest.py` tem a fixture `client` logada como admin, e os testes rodam como a empresa 1. `tests/test_map_edit.py` tem as fixtures `bay` e `stype`.

## 4. Comandos
- Instalar/rodar: `./start.sh` (cria .venv; porta 8000) ou `python -m uvicorn main:app --port 8000`.
- Testes: `pip install -r requirements-dev.txt && python -m pytest -q`. Leva ~2–2,5 min; no harness, use timeout ≥600 s.
- Testes no Postgres: `SLOTTA_TEST_DB_URL="postgresql://postgres@/slotta_test?host=/tmp&port=5433" python -m pytest -q`.
  - No container: Postgres 16 já instalado. `initdb` precisa de pasta acessível ao usuário postgres (ex.: `/var/tmp/pgslotta`):
    `su postgres -c "/usr/lib/postgresql/16/bin/initdb -D /var/tmp/pgslotta -U postgres -A trust && /usr/lib/postgresql/16/bin/pg_ctl -D /var/tmp/pgslotta -o '-p 5433 -k /tmp' -l /var/tmp/pgslotta/log start"`, depois `createdb`.
- i18n: `python scripts/i18n_extract.py`, depois `python scripts/i18n_extract.py --check` (saída vazia + rc 0 = ok).
- Docker: `cp .env.example .env` e `docker compose up -d --build` (app + Postgres 16; app em 127.0.0.1:8000). Deploy na Hostinger em discussão: o usuário vai trazer o padrão de outro projeto dele.
  - Produção: VPS própria na Hostinger, sem nenhuma ligação com o neokioski. O usuário pediu explicitamente para NÃO mexer no repositório neokioski.
    - GitHub Actions (push na `develop`; a `main` é preservada) → GHCR → scp para `~/slotta` → `deploy/deploy.sh`.
    - `docker-compose.prod.yml`: app + Postgres + nginx (80/443) + certbot.
    - `deploy.sh` faz `.env`, certificado, site https (só depois do certificado), cron de backup e health check.
    - Sem domínio próprio por enquanto: `SLOTTA_DOMAIN` vazio usa `<ip>.sslip.io` (ou o `srvNNN.hstgr.cloud` da Hostinger).
    - Testado numa VPS simulada: falha de certificado (mensagem clara), sucesso, login https com cookie secure, app parado → 502 com o nginx de pé, nginx recriado, redeploy, cron.
  - Neste container: `dockerd` precisa ser iniciado à mão, e o `deb.debian.org` é bloqueado. Para testar, use um Dockerfile de teste com CA/proxy, `--network host` e sem o `apt-get` da fonte CJK.
- Checagem de UI (Playwright pré-instalado, `NODE_PATH=$(npm root -g) node script.js`):
  - Suba um servidor com `SLOTTA_DB_URL=sqlite:///<db de teste>` na porta 8767 e redirecione os arquivos do CDN para uma cópia local via `ctx.route`.
  - Os scripts/DB usados ficavam no scratchpad da sessão, que pode ter sido apagado.

## 5. Estado atual
- Branch `claude/exciting-goldberg-1jbtgb`. Os PRs xflprflx/storage-optimization#1 (Postgres, Docker e deploy) e xflprflx/storage-optimization#2 (segurança) já foram mesclados na `develop`, e o site está no ar em https://189-12-102-239.sslip.io.
- Última entrega: **multiempresa** (opção B: uma instalação, várias empresas isoladas). Commitada na branch; ainda falta o PR para a `develop`.
- Verificado:
  - 208 testes passando no SQLite e no Postgres 16, incluindo `tests/test_multicompany.py`. Esse teste abre 24 telas como a outra empresa e confere que o marcador da empresa 1 não aparece; cobre também ids de outra empresa, o mesmo SKU nas duas, configurações por empresa, o seletor e o administrador de empresa sem acesso à conta de quem está em várias.
  - Migração de um banco da versão anterior (criado com o código do commit cae3cb7), no SQLite e no Postgres:
    - os dados ficam na "Minha empresa" e os usuários ganham acesso a ela;
    - a unicidade passa a ser por empresa (o mesmo código numa 2ª empresa entra, o repetido na mesma empresa é recusado);
    - o `foreign_key_check` do SQLite fica limpo;
    - rodar duas vezes não muda nada.
- Antes (PRs #1 e #2): Postgres equivalente ao SQLite (telas idênticas, modelo CP-SAT idêntico com `PYTHONHASHSEED` fixo), Docker testado com compose e Postgres.
- Não verificado: concorrência real com vários usuários no Postgres; desfazer com vários usuários simultâneos editando a mesma estante.

## 6. Tarefa em andamento
Nenhuma em aberto. Próximos passos possíveis na seção 10.

## 7. Decisões
- **Confirmação servidor-side**: a ação que precisa de "tem certeza?" (saldo, spill) devolve level `"confirm"`/409 sem gravar nada; o JS pergunta e reenvia com a flag.
  - Flags: `keep_items`, `confirm_stock`, `confirm_spill`.
  - O cliente só faz `confirm()` próprio em ações destrutivas sem regra no servidor.
- **Erros = vermelho**: level `danger`/400. O cliente também usa `danger` em movimentos impossíveis detectados no JS.
- **Desfazer = foto completa da(s) estante(s)**, restaurada com os mesmos ids. É em memória (some ao reiniciar o servidor); preferido a um log em banco por simplicidade.
  - O desfazer é recusado (`ValueError` → danger) se a pendência de "Saldos sem endereço" já foi endereçada ou descartada, para não duplicar saldo.
  - Modelos criados por `save_as_structure` saem no desfazer só se nenhuma estante os usa.
- **Excluir endereço com saldo** preserva o saldo em `unaddressed_stock` (tela `/stock/pending`, endereçar parcial ou total, ou descartar), em vez de bloquear. Pedido do usuário.
- **Renomear com saldo** é permitido com confirmação; só o código muda, e saldo, bins e conteúdo continuam no endereço.
- **Ajustar estante nunca altera nem cria modelo**: as diferenças ficam no ShelfLevel/LevelCapacity/BayStructure da estante. Criar modelo só via "Salvar como novo modelo", que exige estante com modelo, porque frente e profundidade vêm do modelo de origem.
- **Mover bins**: o destino é conferido depois de `_finish`; se o spill tirou bins do destino → `db.rollback()` + danger. Descartado: deixar o excedente "sumir" para outro nível em silêncio.
- **Escopo do painel da estante**: renomear estante inteira e recomposição pelo mapa ficaram fora.
  - Renomear estante mexeria na planta (`BranchLayout.data.rows[].bays`); foi oferecido e ainda não pedido.
  - A recomposição já tem tela e desfazer próprios.
- **Desempenho do otimizador**: o refactor manteve resultado idêntico.
  - Itens: heaps no Pool, `heapq.merge`, `LevelLedger.fork`, run_store.
  - Validação: planos e protos do modelo OR comparados em 30–60 cenários contra versões antigas.

- **Postgres opcional, sem mudar o SQLite**: no SQLite o SQL continua o mesmo de antes (`TOTAL`, `INSERT OR IGNORE`, `lastrowid`), para não mudar fingerprints de rodadas nem exigir SQLite ≥3.35. O banco Postgres nasce vazio pelo `create_all`; as migrações legadas não fazem nada nele.

- **Multiempresa (05/12/2026)**, opção B: uma instalação e um banco, com `company_id` em todas as tabelas de dados.
  - O filtro é automático e "falha fechada": o listener `do_orm_execute` (`services/tenancy.py`) reescreve cada SELECT, inclusive subconsultas, EXISTS e contagens com `select_from`, e o UPDATE/DELETE, com `company_id = empresa ativa` na tabela base do FROM. Sem empresa ativa, a consulta dá `NoCompanyError`.
  - Descartado: o `with_loader_criteria` sozinho. Ele não filtra `select(func.count()).select_from(Model)` nem subconsultas (testado), e havia ~30 desses no código.
  - Joins não recebem filtro, porque entram pela chave estrangeira de uma linha já filtrada (ids nunca cruzam empresas).
  - Inserções pegam a empresa ativa pelo default da coluna (`tenancy.for_insert`).
  - Unicidade por empresa: índices únicos `uq_<tabela>_company_<col>`. `app_settings` tem PK (company_id, key). `users.username` continua único no sistema todo.
  - A empresa ativa fica na sessão de login (`user_sessions.company_id`). O AuthMiddleware põe a empresa no ContextVar, e as threads de jobs copiam o contexto.
  - Papéis: `users.is_superadmin` cria empresas e acessa todas. `user_companies.is_admin` é o administrador daquela empresa. A coluna antiga `users.is_admin` ficou só para a migração.
  - Por empresa também: o cache das configurações (`app_settings._caches`), o desfazer do mapa (chave usuário@empresa) e a impressão digital das rodadas (SQL textual com `WHERE company_id`).
  - O administrador de empresa não troca senha, nome ou situação de quem acessa outras empresas; senão, trocando a senha, entraria nelas.
  - Migração automática no `init_db` (`_migrate_multicompany`):
    - ADD COLUMN com DEFAULT da 1ª empresa (no Postgres o DEFAULT é retirado depois);
    - remove a unicidade antiga;
    - no SQLite, reconstrói `structure_kinds`, `lock_reasons` e `app_settings` com as chaves estrangeiras desligadas.

- **Segurança (revisão de 05/12/2026)**:
  - CSRF: `SameOriginMiddleware` (main.py) recusa POST/PUT/PATCH/DELETE com Origin/Referer de outro host (403); sem os dois cabeçalhos, a requisição passa. O `SameSite=lax` sozinho não bastava no `sslip.io`, que é um domínio compartilhado.
  - XSS: os SVGs marcados `|safe` precisam escapar todo texto de cadastro com `html.escape` (packing.svg_mini e site_planner.floor_svg corrigidos; branch_layout já escapava). Para JSON dentro de `<script>`, troque `<` por `\u003c`.
  - nginx de produção: HSTS, X-Frame-Options, nosniff, Referrer-Policy e `server_tokens off`.
  - pip-audit sem vulnerabilidades conhecidas.

## 8. Armadilhas
- `@router.get` decora a próxima função: inserir um helper entre o decorator e a rota gerou `FastAPIError: Invalid args for response field! ... Session`.
- `LocationBin` tem unicidade (location, tipo, nível): ao mover/juntar linhas, some quantidades em vez de só trocar `shelf_level_id`. Foi a origem do erro `UNIQUE constraint failed: index 'uq_location_bin_type_level'` em rename_location.
- O SQLite mantém o lock de escrita depois de um rollback de savepoint; chame `db.rollback()` (já feito em fill_after_recompose).
- Nos testes:
  - Fixtures que criam BinType/StructureType (códigos únicos globais) precisam de teardown, senão dá UNIQUE em `bin_types.code` em testes seguintes.
  - Limpe também `map_edit._UNDO`.
  - Depois de `db.expire_all()`, use ids guardados em variáveis, não `obj.id` (`ObjectDeletedError`).
  - `_bins()` do test_map_edit ordena tuplas e quebra com `None` misturado a int; use `_rows_of`.
- JS do mapa:
  - O retângulo de área/capacidade interceptava cliques; use `pointer-events="none"` nos elementos decorativos.
  - Use `.nk-bayhd` com pointer-events só em `body.nk-editing`.
  - Shift+mousedown sem fonte inicia o laço; o nome da estante é excluído explicitamente.
  - Os toasts no canto inferior esquerdo podem cobrir os nomes das estantes; em scripts Playwright, remova-os antes de clicar.
- Fechamento tardio: closure em compreensão capturou `t` errado no ranking 4 do Pool; corrigido com a função `most_cap(t)`.
- Texto de cadastro em SVG/HTML montado em Python (saída `|safe`): sempre `html.escape`. `tests/test_security.py` cobre os casos conhecidos.
- `_` não pode ser reatribuído (ex.: `_ = LocationBin`), senão quebra a tradução.
- `fmt_dec` precisa tolerar None/Undefined no Jinja (antes dava 500 no Pool ilimitado).
- Já saiu um commit com teste falhando; rode a suíte inteira antes de commitar.
- O modelo CP-SAT muda entre processos por causa da ordem de `set` (hash aleatório). Para comparar modelos, fixe `PYTHONHASHSEED`.
- Multiempresa:
  - Script, rotina de inicialização ou teste que usa o banco fora de uma requisição precisa de `tenancy.use(id)` ou `tenancy.system()`. Os testes rodam como a empresa 1 (`conftest.py`).
  - SQL com `text()` não é filtrado.
  - Consulta sem ORDER BY pode mudar de ordem no Postgres com o filtro: a recomposição escolhia entre modelos equivalentes pela ordem das linhas (corrigido com `order_by(StructureType.id)`). Teste com `PYTHONHASHSEED` 1 e 7.
  - `CreateIndex(if_not_exists=True)` em vez de `checkfirst`: o SQLite não reflete índices de expressão (`coalesce`).
- Postgres: `LIKE` diferencia maiúsculas e minúsculas (as buscas usam `nk_fold`, então estão cobertas), e `+` entre textos não funciona como no SQLite.

## 9. Preferências do usuário
- Responder sempre em pt-BR. Quando ele diz "não implemente", apenas responder/explicar.
- Antes de cada commit:
  - `python -m pytest -q` verde;
  - `i18n_extract.py` + `--check` vazio, com todas as 5 línguas traduzidas;
  - locales gravados com `json.dumps(d, ensure_ascii=False, indent=0, sort_keys=True)+"\n"`;
  - todo input novo com regra em field_help;
  - README atualizado.
- Commit e push na branch após cada funcionalidade (`git push -u origin claude/practical-lamport-5rykpv`). Nunca abrir PR sem pedido. Mensagens de commit em pt-BR, com o rodapé de coautoria/sessão exigido pelo harness.
- Erros de ação impossível devem aparecer em vermelho; ações com impacto pedem confirmação, sem bloquear quando dá para preservar (ex.: saldo sem endereço).
- Quer feedback visual e menos rolagem (ex.: plantas atual/proposta sempre visíveis, propostas em carrossel).
- Performance é crítica: reclamou fortemente da lentidão do Pool e do Aplicar. Qualquer otimização deve provar resultado idêntico.
- Explicações curtas e diretas sobre esforço e viabilidade.

## 10. Pendências (prioridade)
1. Deploy: feito. Cada push na `develop` publica em https://189-12-102-239.sslip.io; a `main` fica preservada. Ao publicar a multiempresa, o banco de produção migra sozinho para "Minha empresa".
2. Neokioski: o PR xflprflx/neokioski#38 e a branch `claude/exciting-goldberg-1jbtgb` de lá foram criados por engano. Fechar o PR e apagar a branch cabe ao usuário (a tentativa daqui foi bloqueada). Não mexer no neokioski.
3. Oferecidos e não pedidos:
   - renomear estante inteira pelo mapa, atualizando `BranchLayout` rows/bays;
   - "aplicar o modelo novo às estantes iguais".
4. Multiempresa implementada nesta branch, falta o PR para a `develop`. Discutido sem implementação: chat de ajuda com IA (opção gratuita discutida). Possíveis complementos:
   - excluir empresa (hoje só desativa);
   - restringir Configurações aos administradores (hoje qualquer usuário da empresa altera);
   - criar usuário novo direto na tela Empresas.
5. Vários processos ou réplicas exigem tirar o desfazer do mapa (`_UNDO`) e as rodadas guardadas (`run_store`) da memória.
6. Dúvida em aberto: o desfazer em memória se perde ao reiniciar o servidor. O usuário não pediu persistência.
