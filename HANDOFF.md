# HANDOFF — Slotta (otimização de armazenagem)

## 1. Objetivo
O Slotta é uma app web multiempresa, renderizada no servidor, em pt-BR e com mais 5 idiomas. É para quem planeja depósitos e filiais.

O que modela: filiais, armazéns, endereços, estantes e níveis, tipos de bin e de estrutura, produtos, embalagens e saldos.

O que otimiza: bins por endereço, Pool de bins, slotting, rearranjo/recomposição, arranjo físico dentro da bin, planta/mapa/3D, coletas em campo e planos de obra.

Resultado esperado: telas completas, regras coerentes com o cadastro e nada que se perca ao salvar. O manual por seção é o `README.md`; leia antes de mudar um comportamento. Não há CLAUDE.md.

## 2. Stack e arquitetura
- **Base:** Python ≥3.11 (o container usa 3.13), FastAPI + Jinja2, SQLAlchemy 2, OR-Tools (CP-SAT), openpyxl e reportlab.
- **Banco:** SQLite (`slotta.db`) por padrão, ou Postgres 16 via `SLOTTA_DB_URL`.
- **Front:** Bootstrap e JS inline nos templates, sem build.
  - O Three.js 0.160 vem via importmap do cdn.jsdelivr.
  - Módulos em `static/look3d.js` e `static/bin3d.js`, servidos com `?v=` na URL.
- **Camadas:**
  - `main.py` monta os middlewares (auth, CSRF `SameOriginMiddleware`) e os `routers/*`.
  - Os routers são finos; as regras ficam em `services/*`.
  - `routers/common.py` tem `render()` e `redirect()`, e também a exportação de tabelas para Excel/CSV (`?_export=`).
- **Migrações:** `database.py:init_db()` = `create_all` + `_add_missing_columns` (`ALTER TABLE ADD COLUMN` manual). Toda coluna nova em tabela existente precisa entrar lá.
- **Multiempresa:** `services/tenancy.py` filtra `company_id` em todo SELECT/UPDATE/DELETE do ORM. `text()` não é filtrado. Fora de uma requisição, use `tenancy.set_company(1)`.
- **i18n:** a chave é o texto pt-BR. `_()`/`_h()` no Jinja, `_t()` no JS, `N_`/`_` no Python. As traduções ficam em `locales/{en,es,fr,de,zh-CN}.json`.
- **Ajuda de campo:** `services/field_help.py` → `R(prefixo_regex, name ou #id, título, descrição, desenho)`. O `tests/test_field_help.py` exige regra para todo input visível.
- **Variáveis de ambiente:** `SLOTTA_DB_URL`, `SLOTTA_TEST_DB_URL`, `SLOTTA_ADMIN_PASSWORD`, `SLOTTA_DOMAIN`, `SLOTTA_CJK_FONT`, `NK_OR_DEBUG`, `NK_OR_LOG`.
- **Secrets do Actions:** `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY`.

## 3. Mapa do código (o que mais mudou nas sessões recentes)
- `models/entities.py`: todos os modelos.
  - `PackagingModel.look_model`/`appearance`;
  - `ShelfLevel.direct`/`direct_space` ("fixed"/"free");
  - `StorageLocation.arranged_sig`;
  - `StructureKind.appearance`/`column_cm`/`beam_cm`.
- `services/appearance.py`: aparência 3D.
  - Funções: `parse`, `normalize`, `look_of`, `suggest`, `library(kind)` com bin, struct e pack, `struct_look`, `bin_look`, `pack_look` e `floor_look`.
  - `enrich` monta o payload do 3D e chama `fit_bins` e `share_sides`.
  - `side_band` é a regra de lateral.
- `static/look3d.js`: `place` (z=0 é a frente/corredor, `fx` = a frente corre ao longo de X, `ff` = virada), `geometries`, `geoOf`, `material` e `partColor`.
- `templates/site/view3d.html`: o 3D da filial.
  - Funções: `rebuild`, `updateLooks` (inclui o ramo `L.look.pal` para o palete no chão), `select(i)`, o botão `#nkPacks` e `packsShow`.
  - Expõe `window.nk3dView`.
- `services/branch_layout.py`: planta e 3D.
  - Fileiras: `clean()` normaliza `rev`, `face`, `pos` e `both`; `row_bays`; `build`.
  - `positions_desc(row)`: ordem das posições no nível.
  - `layout_3d`: módulos, bins e blocos diretos (`DIRECT=-1`).
  - `level_stack` e `PALLET_H=14`.
- `templates/layout/plan.html`: editor da planta 2D (`window.nkPlan.select('row', i)`; campos `#pRev`, `#pFace` e `#pPos`).
- `services/packing.py`: `arrange()`, `ItemArrangement` (`look`, `mix`, `loose`) e `as_json`.
- `routers/packing.py`: arranjo de uma bin.
  - `_item` (caixas × soltas) e `bin_arrangement`.
  - `pack_looks`, que liga a aparência pelo nome da embalagem = código do `PackagingModel`.
  - `/packing/3d`, `/packing/data` e `POST /packing/many` (`MANY_BINS=400`, `MANY_BOXES=30000`).
- `static/bin3d.js`: `lookMeshes` (instancing das caixas). Usado também por `templates/packing/view3d.html`.
- `services/arrange_walk.py`: tela "Ajuste do arranjo", inclusive os níveis diretos (`_direct_item`).
- `services/direct_store.py`: armazenagem direto na estrutura.
  - `DLevel` (`free`, `n_locs`, `slot`), `direct_levels`, `plan_direct` e `lane_width`.
  - Desenho do arranjo: `direct_card`/`direct_cards` (endereço de hoje) e `plan_view` (plano do Pool), usados no Ajuste do arranjo, na tela do endereço, no Pool, na Otimização por endereço e no 3D (`branch_layout._direct_needs`).
- `services/climate.py`: cercas de condição. Só valem quando a planta tem cerca (`cl.active`). O aviso de filial sem cerca foi o PR #77.
- `services/structure_service.py`: `apply_structure`.
  - Os níveis existentes ocupam os da estrutura; só os que faltam são criados.
  - `_drop_surplus` remove níveis vazios criados a mais.
- Embalagens: `services/packaging.py` (`check`, `qty_problem`) e `routers/packaging_models.py` (`_validate`, `_save`, `_model_data`). Telas: `templates/packaging_models/form.html` e `templates/_look.html` (macros `look_section`/`look_scripts`).
- Medidas: `services/standard_measures.py` + `routers/standard_measures.py` (medidas padrão, com apelido e coluna Usos); `routers/bulk.py` para medidas em lote e coletas.
- `scripts/i18n_extract.py`: gera `locales/messages.json`; com `--check` falha se faltar tradução.
- Execução do plano passo a passo (o Aplicar não grava mais direto):
  - `services/plan_steps.py`: monta os passos simulando o Aplicar completo (`_simulate`, com rollback).
  - `services/plan_exec.py`: confere, grava, desfaz, reserva e encerra. `routers/executions.py` + `templates/executions/`.
  - `tests/plan_helper.py`: `finish(client, r)` aponta todos os passos; use depois de um Aplicar nos testes.
- `tests/`: 67 arquivos e 381 testes. Os mais recentes são `test_pack_look.py`, `test_position_order.py` e `test_floor_pallet.py`.
- `.github/workflows/deploy.yml`: merge/push na `develop` → testes + i18n `--check` → imagem GHCR → `deploy/deploy.sh` na VPS.

## 4. Comandos
- **Rodar:** `./start.sh` ou `.venv/bin/uvicorn main:app --port 8000`.
- **Suíte:** `.venv/bin/python -m pytest -q -p no:warnings`. Leva 6–7 min; use timeout de 600000 ms ou rode em background.
- **i18n:**
  - Extrair com `.venv/bin/python scripts/i18n_extract.py`, depois rodar com `--check` (saída vazia = ok).
  - As strings novas são as chaves de `messages.json` que faltam em `locales/en.json`.
  - Traduzir com um script python que tenha um dict `{pt: [en, es, fr, de, zh-CN]}` e grave com `json.dump(dict(sorted(d.items())), f, ensure_ascii=False, indent=0)` + "\n".
- **Deploy:** automático no merge na `develop`. A `main` não é usada.
- **Checagem de UI com Playwright:**
  - Servidor: `(SLOTTA_ADMIN_PASSWORD=<senha> SLOTTA_DB_URL=sqlite:///<db> .venv/bin/uvicorn main:app --port 8079 > log 2>&1 &)`; parar com `pkill -f 'uvicorn main:app --port 8079'`.
  - Script: `NODE_PATH=$(npm root -g) node x.js`.
  - O jsdelivr é bloqueado no container: sirva Bootstrap, ícones e three@0.160.0 de cópias locais via `ctx.route`. O pacote vem de `npm pack`.
  - Os bancos e scripts de UI ficavam no scratchpad da sessão anterior e não existem mais. Recrie o banco com `init_db()` e dados via ORM.

## 5. Estado atual
- **Branch:** `claude/exciting-goldberg-1jbtgb`, recriada a partir de `origin/develop`, que já tem o merge do #80. A única mudança não commitada é este HANDOFF.md.
- **Pronto, mergeado e confirmado pelo usuário ("mergeado, funcionou")**, PRs 31–80, sem o 48 e o 76:
  - Coletas: medidas em lote e coleta de medidas endereço a endereço.
  - Medidas padrão: entidade própria, com apelido, aplicação aos SKUs escolhidos e coluna Usos.
  - Exportar Excel/CSV.
  - 3D da filial existente:
    - saldos nas bins e excedente;
    - destaque acima de 100%;
    - camadas e aparência por cadastro;
    - posições no nível (#79).
  - Arranjo dentro da bin:
    - orientações combinadas e caixas + peças soltas;
    - lotação máxima;
    - bin aberta em cima até o vão;
    - refazer em lote;
    - tela Ajuste do arranjo, com 3D e níveis diretos.
  - Embalagens:
    - modelos com hierarquia;
    - motivo da falta de quantidade;
    - filtro por tipo de embalagem;
    - aparência 3D no arranjo e, sob demanda, na planta (#78).
  - Direto na estrutura: espaço fixo ou livre por nível (#73–#75).
  - Outros: permissão por filial por usuário (#68), "Copiar JSON" nos cadastros (#69), aviso de filial sem cerca (#77) e palete no chão (#80).
- **Não verificado:** o desenho com dados reais do usuário da ordem das posições (#79) e do palete com o código colado (#80). Só conferi com dados de teste; o usuário disse que funcionou.
- **Instável (antigo):** `tests/test_proposals.py::test_combined_proposal_applies_plan_and_recomposition` às vezes falha na suíte completa por tempo do solver; passa sozinho. Não falhou nas últimas rodadas.

## 6. Tarefa em andamento
Nenhuma. O #80 foi mergeado e confirmado. Antes de um trabalho novo, siga o fluxo da seção 9.

## 7. Decisões
- **Aparência das embalagens:**
  - No arranjo de uma bin, o desenho usa instancing (um InstancedMesh por peça).
  - Na planta, é sob demanda e por estante (`#nkPacks` → `/packing/many`), com limite de caixas. Desenhar a filial toda seria pesado demais: cerca de 0,8 ms e 1,5 KB por bin, ~26 caixas por bin.
  - A embalagem do produto liga ao modelo pelo nome = código do modelo. Sem modelo, ou no automático, a aparência sai pelo nome (`_PACK_WORDS`); se nada combina, é caixa de papelão.
- **Ordem das posições (#79):** o usuário pediu as duas opções.
  - `pos` "" = segue a numeração das estantes (`rev`).
  - "l"/"r" = fixo, visto do corredor. Trocar o lado do corredor mantém a regra, e `rev` não afeta.
  - Só muda o desenho; os endereços não mudam.
- **Palete no chão (#80):**
  - O modelo 3D explícito do tipo (biblioteca ou código) desenha o palete na base de cada nível, com altura `PALLET_H`.
  - No automático ou simples, continua o palete de madeira padrão.
  - Os níveis dos endereços ocupam os da estrutura de baixo para cima, qualquer que seja o código.
- **Direto na estrutura:**
  - Espaço fixo = frente ÷ endereços do nível (nichos com divisória); livre = cada SKU usa a faixa de que precisa.
  - É escolhido por nível, não no tipo de estrutura.
- **Bin aberta em cima:**
  - Sem "máximo acima da borda", a carga para na borda.
  - Com ele, vai até esse máximo ou até o vão do nível.
  - Palete fechado vai até o vão.
  - Nada de folga escondida: o usuário rejeitou "números mágicos". Conta só o vão do nível menos a espessura da base da bin.
- **Cercas:** o otimizador respeita a faixa só se a planta tem cerca; sem cerca, aparece o aviso (#77). As cercas ficam na planta, não no tipo de estrutura.
- **Execuções:** o Aplicar só cria a lista de passos; o cadastro muda a cada passo apontado (pedido do usuário).
  - O resultado de todos os passos feitos é igual ao do Aplicar direto (`tests/test_plan_exec.py` compara os dois).
  - A planta muda por corredor completo. Filial fictícia e Plano de ocupação continuam imediatos.
- **Pool:** não muda a quantidade de bins por endereço; quem faz isso é a Otimização por endereço.

## 8. Armadilhas
- `templates/optimization/pool.html` é código morto; a página do Pool é `optimization/page.html`.
- Códigos de cadastro (BinType, PackagingModel, Branch…) são únicos e o banco de teste é compartilhado na suíte.
  - Use um prefixo próprio por teste.
  - Um helper chamado por 2 testes precisa de prefixo parametrizado (já deu `UNIQUE constraint failed: packaging_models.company_id, packaging_models.code`).
- `ProductPackaging` não tem medidas próprias: elas vêm do `PackagingModel` (`TypeError: 'height' is an invalid keyword argument`).
- `tests/test_form_roundtrip.py::test_fixture_fills_every_optional_column` cobra toda coluna opcional nova.
  - Preencha o campo no fixture `rich`, ou justifique em `OPTIONAL_OK`.
  - `arranged_sig` já está lá: falhava com o arquivo rodando sozinho.
- No editor da planta, `window.nkPlan.select(kind, i)` recebe 2 argumentos, não um objeto.
- Copiar um `.db` SQLite sem os arquivos `-wal`/`-shm` perde dados recentes.
- No Playwright, o 1º botão de alguns forms é o de excluir (`form="del…"`); use o seletor pelo texto. Na tela de níveis: `button:has-text("Salvar alterações")`.
- O uvicorn de checagem roda sem `--reload`: reinicie depois de editar Python.
- `dict(db.execute(select(a, b)))` quebra; use `.all()`.
- Nunca use `git checkout origin/develop -- .`.
- O `i18n_extract` reescreve `locales/messages.json` inteiro, e um diff grande nele é normal. Ao trocar um texto, remova a chave antiga dos locales se ela não estiver mais em `messages.json`.
- Mapeamento do 3D: X da planta → x do three; Y da planta → z. Não é espelhado; "esquerda visto do corredor" segue `positions_desc`.

## 9. Preferências do usuário
- Responder em pt-BR, curto e direto.
- Em "como", "é possível", "concorda?", "me explique" ou "não implemente ainda": explicar e perguntar antes de implementar.
- **NÃO mexer no repositório neokioski.**
- A `main` fica preservada; o deploy é pelo merge na `develop`.
- Fluxo git, a cada tarefa:
  1. Confirme que o PR anterior foi mergeado: `gh api repos/xflprflx/storage-optimization/pulls/<n> --jq .merged`.
  2. Recrie a branch: `git fetch -q origin develop && git checkout -q -B claude/exciting-goldberg-1jbtgb origin/develop`.
  3. Commite e dê push: `git push -q --force-with-lease -u origin claude/exciting-goldberg-1jbtgb`.
  4. Abra o PR na `develop`: `gh api repos/xflprflx/storage-optimization/pulls -f title=… -f head=claude/exciting-goldberg-1jbtgb -f base=develop -F body=@arquivo --jq .html_url`.
  - O usuário já disse que quer o PR na `develop` a cada entrega.
  - O corpo do PR é em pt-BR, com "## O que muda" e "## Testes". Termina com "🤖 Generated with [Claude Code](https://claude.com/claude-code)" e o link da sessão.
- Commits em pt-BR, com o rodapé de coautoria e sessão fornecido pelo harness.
- Antes de commitar:
  - suíte verde;
  - i18n completo nas 5 línguas;
  - regra de field_help para todo input novo;
  - conferência no navegador quando mexer em tela/3D.
- Sem "números mágicos": nada de folgas ou constantes escondidas que surpreendam o usuário.
- Testes com valores exatos; nada de asserções frouxas com `or`.
- Não quebrar o que funciona.
- Não publicar o IP nem o host da VPS, o usuário root ou o e-mail do usuário em nenhum lugar (inclusive em PR e neste arquivo).
- O usuário costuma mandar prints e o JSON do "Copiar JSON" das telas. Reproduza com esses dados num teste antes de corrigir.

## 10. Pendências (prioridade)
1. **README:** não documenta a ordem das posições no nível (#79), as embalagens na planta (botão "Ver embalagens desta estante", #78) nem o modelo 3D do palete no chão (#80). Confira também as seções de #68–#77; nada verificado além de uma busca por termos.
2. Se o usuário reaplicar a estrutura no palete no chão e ainda vir nível a mais: `_drop_surplus` só remove nível vazio (sem endereço/bin), não direto e com observação automática "Estrutura <código>" ou vazia. Investigue as observações desse nível.
3. Estabilizar `test_combined_proposal_applies_plan_and_recomposition` (tempo/semente do solver).
4. Oferecido e não pedido: campo "Armazenagem: com bins / direto" no tipo de estrutura, e slotting das faixas diretas.
5. Pendências antigas, não reconferidas:
   - renomear uma estante inteira pelo mapa;
   - excluir empresa;
   - restringir Configurações a administradores;
   - tirar `_UNDO`, `run_store` e `calc_jobs` (cálculo em segundo plano) da memória se houver várias réplicas.
