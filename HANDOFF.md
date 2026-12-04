# HANDOFF — Slotta (otimização de armazenagem)

## 1. Objetivo
Slotta é uma aplicação web em pt-BR, com mais 5 idiomas, para quem planeja depósitos/filiais. Ela modela o estoque físico: filiais, armazéns, endereços, estantes/níveis, tipos de bin, produtos e saldos. Também otimiza a armazenagem, com bins por endereço, Pool, slotting/posição pela saída, rearranjo de estantes e recomposição das estruturas, e gera planos de movimentação/obra.

O usuário final opera tudo pela UI SSR. O resultado esperado são telas completas, regras consistentes com o cadastro e desfazer onde houver edição. O README.md é o manual completo, por seção (ex.: "6.0.2.1 Editar no mapa do estoque"); consulte-o antes de mudar comportamento.

## 2. Stack e arquitetura
- Python ≥3.11 (aqui 3.13), FastAPI + Jinja2 (SSR), SQLAlchemy 2, SQLite (`slotta.db` na raiz, ignorado no git), OR-Tools, openpyxl, reportlab.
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
- Env vars: `SLOTTA_DB_URL` (ou legado `NEOKIOSKI_DB_URL`), `SLOTTA_ADMIN_PASSWORD`, `SLOTTA_CJK_FONT`, `NK_OR_DEBUG`, `NK_OR_LOG`, `NK_PYTHON`/`NK_PORT` (start.sh).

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
- Otimização: `services/recompose.py` (recomposição + undo via RecompositionLog), `services/pool_optimizer.py`, `services/slotting.py`, `services/run_store.py` (rodadas guardadas para Aplicar), `services/work_plan.py`, `services/rearrange.py`.
- `scripts/i18n_extract.py`: extrai as chaves para `locales/messages.json`; `--check` falha se faltar tradução.
- `tests/`: pytest, 195 testes. `conftest.py` tem a fixture `client` logada como admin. `tests/test_map_edit.py` tem as fixtures `bay` e `stype`.

## 4. Comandos
- Instalar/rodar: `./start.sh` (cria .venv; porta 8000) ou `python -m uvicorn main:app --port 8000`.
- Testes: `pip install -r requirements-dev.txt && python -m pytest -q`. Leva ~2–2,5 min; no harness, use timeout ≥600 s.
- i18n: `python scripts/i18n_extract.py`, depois `python scripts/i18n_extract.py --check` (saída vazia + rc 0 = ok).
- Build/deploy: não há. App local; deploy de produção apenas discutido, nada implementado.
- Checagem de UI (Playwright pré-instalado, `NODE_PATH=$(npm root -g) node script.js`):
  - Suba um servidor com `SLOTTA_DB_URL=sqlite:///<db de teste>` na porta 8767 e redirecione os arquivos do CDN para uma cópia local via `ctx.route`.
  - Os scripts/DB usados ficavam no scratchpad da sessão, que pode ter sido apagado.

## 5. Estado atual
- Branch `claude/practical-lamport-5rykpv`, HEAD `c348d0e`, enviada ao origin. Working tree limpa (só este HANDOFF.md novo, ainda não commitado).
- Pronto, com testes passando (195) e verificado no navegador:
  - Edição visual do mapa: bins, mover, nível, lote, renomear endereço, desfazer.
  - Renomear endereço com saldo e excluir endereço com saldo, ambos com confirmação; excluir com saldo leva o saldo para Saldos sem endereço. Mover para nível cheio → erro vermelho, nada muda.
  - Renomear para outra estante soma bins do mesmo tipo (corrige o IntegrityError `uq_location_bin_type_level`).
  - Painel da estante: modelo aplicar/remover com confirmação de spill, travas, nível reservado, lote por estantes; salvar estante como novo modelo + selo "difere do modelo".
- Nada pela metade, nada quebrado conhecido.
- Não verificado: comportamento com Postgres ou outro banco (só SQLite testado); desfazer com vários usuários simultâneos editando a mesma estante.

## 6. Tarefa em andamento
Nenhuma em aberto. A última entrega foi "Salvar como novo modelo" (commit c348d0e). Próximo passo concreto: commitar este HANDOFF.md, se o usuário quiser, e aguardar o próximo pedido. Candidatos estão na seção 10.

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
- `_` não pode ser reatribuído (ex.: `_ = LocationBin`), senão quebra a tradução.
- `fmt_dec` precisa tolerar None/Undefined no Jinja (antes dava 500 no Pool ilimitado).
- Já saiu um commit com teste falhando; rode a suíte inteira antes de commitar.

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
1. Commitar o HANDOFF.md (se desejado).
2. Oferecidos e não pedidos:
   - renomear estante inteira pelo mapa, atualizando `BranchLayout` rows/bays;
   - "aplicar o modelo novo às estantes iguais".
3. Discutidos sem implementação: deploy em produção (Postgres, auth/roles, multitenancy) e chat de ajuda com IA (opção gratuita discutida). Nenhuma decisão tomada.
4. Dúvida em aberto: o desfazer em memória se perde ao reiniciar o servidor. O usuário não pediu persistência.
