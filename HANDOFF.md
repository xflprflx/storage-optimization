# HANDOFF — Slotta (otimização de armazenagem)

## 1. Objetivo
Slotta é uma app web SSR em pt-BR, com mais 5 idiomas, para quem planeja depósitos e filiais. Ela modela o estoque físico: filiais, armazéns, endereços, estantes/níveis, tipos de bin e de estrutura, produtos e saldos. Também otimiza a armazenagem com estas ferramentas:
- bins por endereço;
- Pool de bins;
- slotting;
- rearranjo e recomposição de estruturas;
- planta, mapa e 3D;
- planos de obra e movimentação.

É multiempresa. O resultado esperado são telas completas, regras coerentes com o cadastro e nada que se perca ao salvar. O README.md é o manual por seção; consulte-o antes de mudar comportamento. Não há CLAUDE.md.

## 2. Stack e arquitetura
- **Base:** Python ≥3.11 (container: 3.13), FastAPI + Jinja2, SQLAlchemy 2, OR-Tools (CP-SAT), openpyxl, reportlab.
- **Banco:** SQLite por padrão (`slotta.db`). Postgres 16 opcional com `SLOTTA_DB_URL=postgresql://…`.
- **Front:** Bootstrap e JS inline nos templates, Three.js 0.160 via cdn.jsdelivr (importmap em `templates/site/view3d.html`), sem build.
- **Camadas:**
  - `main.py` monta os middlewares (auth, `SameOriginMiddleware` CSRF) e os `routers/*`.
  - Os routers são finos; as regras ficam em `services/*`.
  - `routers/common.py` tem `render()` e `redirect(url, msg, level)`.
- **Migrações:** `database.py:init_db()` = `create_all` + `ALTER TABLE ADD COLUMN` manuais. Tabela nova entra só pelo modelo. Coluna nova em tabela existente precisa do ALTER nos blocos de database.py; exemplos: `products.handling` e `shelf_levels.direct`.
- **Multiempresa:** `services/tenancy.py` acrescenta `company_id` em todo SELECT/UPDATE/DELETE do ORM. `text()` não é filtrado. Fora de requisição use `tenancy.use(id)`/`set_company`. Os testes rodam como a empresa 1.
- **i18n:** `_()`/`_h()` no Jinja, `_t()` no JS e `N_`/`_` no Python. A chave é o texto pt-BR, e as traduções ficam em `locales/{en,es,fr,de,zh-CN}.json`.
- **Ajuda de campo:** `services/field_help.py` `R(path_regex, key, título, desc, desenho)`. `tests/test_field_help.py` exige regra para todo input visível.
- **Variáveis de ambiente:**
  - `SLOTTA_DB_URL`, `SLOTTA_TEST_DB_URL` (banco externo dos testes, que é apagado), `SLOTTA_ADMIN_PASSWORD`, `SLOTTA_DOMAIN`, `SLOTTA_CJK_FONT`, `NK_OR_DEBUG`, `NK_OR_LOG`.
  - Secrets do Actions: `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY`.

## 3. Mapa do código (o mais relevante)
- `models/entities.py`: todos os modelos.
  - Product: `handling` = "any" | "bin" | "direct", mais faixa de condição.
  - ShelfLevel: `direct`, `height_cm`. StructureType: `vaos()`. StructureKind: `appearance`, `column_cm`, `beam_cm`.
  - Também: LocationBin, StockItem, BayStructure.
- `services/direct_store.py`: armazenagem direto na estrutura (sem bin).
  - `direct_levels`: espaço frente × profundidade × vão e endereços do nível.
  - `lane_width`: busca binária da faixa com `bin_optimizer.capacity`.
  - `plan_direct`, `blocked_widths`, `product_handling`.
  - `handling_issues`: alertas do Raio-X.
- `services/pool_service.py`: Pool.
  - `_run_pool` → `_split_direct` → `_split_by_condition` → `optimize_pool`.
  - `apply_pool` aplica também `PoolResult.direct`, com falta de espaço tratada em `complete_only`.
- `services/pool_optimizer.py`: PoolBin, SkuDemand, PoolParams e PoolResult (`.direct`, `.shortage`).
- `services/optimization_service.py`: Otimização por endereço, com `_run`, `apply` e `load_addresses`.
  - `_direct_split` gera a situação "direto" (não aplicável) e tira os níveis diretos de `bay_levels`.
- `services/bin_optimizer.py`: `capacity`, `optimize_address`, `STATUS_LABELS` (inclui "direto"), `APPLICABLE` e `Params` (`allow_other_levels`…).
- `services/recompose.py`: recomposição.
  - `_bays` monta `direct`/`hold` por estante.
  - `_respace(..., hold)` e `_evaluate(..., direct)`: nível direto com saldo não perde vão nem profundidade.
- `services/climate.py`: cercas de condição na planta (`conformity`), PR #28.
- `services/layout_service.py`: dados do mapa do estoque.
  - `leaf_json` traz `lane` (faixa estimada por volume) e o marcador estreito do endereço direto vazio; `level_json` traz `direct`.
  - O desenho fica em `templates/layout/index.html`.
- `services/branch_layout.py`:
  - `layout_3d` desenha os blocos "Direto na estrutura" (tipo `DIRECT = -1`);
  - `shelf_info` devolve `direct`;
  - `level_stack`.
- `services/appearance.py`: aparência 3D, com `parse`, `_repair`, `normalize`, `side_band` (regra de lateral), `prompt` e a biblioteca `_rack` etc.
  - JS: `templates/site/view3d.html` (`sideOf`, `bandOf`, `frontMap`, `levelFit`, `updateLooks`) e `static/look3d.js` (`place`).
- `services/branch_insights.py`: Raio-X (`build`, `_insights`).
- `routers/optimization.py`: telas da otimização.
  - Página do Pool: `templates/optimization/page.html`, com o card `id="direct"` antes do bloco `freed_addr`.
  - `templates/optimization/pool.html` não é usado.
  - Também ficam aqui `STATUS_CLS` e `POOL_STATUS`.
- Cadastros relacionados:
  - `routers/products.py`: `HANDLING`, `_pack_fields`.
  - `services/product_importer.py`: `HANDLING_WORDS`, coluna Acondicionamento.
  - `routers/levels.py` + `templates/levels/index.html`: checkbox `direct_<id>` e hidden `direct_on_<id>`.
- `scripts/i18n_extract.py`: gera `locales/messages.json`; com `--check` falha se faltar tradução.
- `tests/`: 285 testes.
  - `tests/test_direct_store.py`: fixture `_site`, com uma estante 100×50, 4 níveis de 45 cm e o nível 2 direto.
  - `tests/test_appearance.py`, `tests/test_multicompany.py`.
- Deploy:
  - `.github/workflows/deploy.yml`: push na `develop` → testes + `--check` → imagem GHCR → scp → `deploy/deploy.sh`.
  - `docker-compose.prod.yml`.

## 4. Comandos
- **Rodar:** `./start.sh`, ou `.venv/bin/uvicorn main:app --port 8000`.
- **Testes SQLite:** `.venv/bin/python -m pytest -q -p no:warnings` (~4–5 min; use timeout ≥600 s).
- **Testes Postgres (container):**
  - Subir o banco: `su postgres -c "/usr/lib/postgresql/16/bin/pg_ctl -D /var/tmp/pgslotta -o '-p 5433 -k /tmp' -l /var/tmp/pgslotta/log -w start"`.
  - Rodar: `SLOTTA_TEST_DB_URL="postgresql://postgres@/slotta_test?host=/tmp&port=5433" .venv/bin/python -m pytest -q`.
  - Se a pasta não existir: `initdb -D /var/tmp/pgslotta -U postgres -A trust` e `createdb slotta_test`.
- **i18n:** `.venv/bin/python scripts/i18n_extract.py`, depois `... --check`. Saída vazia significa ok.
- **Deploy:** automático no push/merge na `develop`, publica em https://189-12-102-239.sslip.io. Não verifiquei se o deploy dos merges #29/#30 concluiu.
- **Checagem de UI com Playwright:**
  - Servidor: `SLOTTA_ADMIN_PASSWORD=… SLOTTA_DB_URL=sqlite:///<db> .venv/bin/uvicorn main:app --port 8079`.
  - Script: `NODE_PATH=$(npm root -g) node x.js`.
  - O jsdelivr é bloqueado na rede do container. Sirva Bootstrap, ícones e Three a partir de cópias locais via `ctx.route`. O Three vem de `npm pack three@0.160.0` (o registry.npmjs.org é liberado).
  - O 3D expõe `window.nk3dView` (camera, controls, data) para posicionar a câmera.

## 5. Estado atual
- **Branch:** `claude/exciting-goldberg-1jbtgb`, em 1295c89, igual ao `origin`. Fora este HANDOFF.md, nada a commitar. O PR #30 já foi mergeado (merge 3522dba na `develop`), então, para trabalho novo, reinicie a branch (seção 9).
- **Pronto e verificado** (suítes SQLite verdes; Postgres na seção 8):
  - #28: cercas de condição. Faixa por endereço, conformidade, e os otimizadores respeitam a faixa.
  - #29: armazenagem direto na estrutura.
    - Produto ganhou o campo Acondicionamento; o nível ganhou "Direto na estrutura".
    - O Pool planeja faixas lado a lado (um endereço por SKU, empilhando até o vão) e aplica.
    - A recomposição preserva o vão do nível direto com saldo.
    - Mapa, 3D e Raio-X mostram e avisam.
  - #30: a Otimização por endereço ignora níveis diretos e itens "só direto".
  - #30: o 3D de modelo colado não espreme as divisórias de nicho; colar código de estrutura sem `each_level` gera aviso; o prompt da IA foi reforçado.
  - Também conferi no navegador: card do Pool, mapa, tooltip e o 3D do nicho (capturas feitas aqui).
- **Não verificado:**
  - o deploy em produção depois de #29/#30;
  - o JSON de nicho corrigido que passei ao usuário, com prateleira em cima por nível (só a variante com tampo fixo foi renderizada);
  - o 3D dos blocos diretos foi conferido pelo JSON, não por captura.
- **Quebrado/instável:** `tests/test_proposals.py::test_combined_proposal_applies_plan_and_recomposition` falha às vezes na suíte completa (tempo do solver), mais no Postgres; passa sozinho. Já falhava antes do #29.

## 6. Tarefa em andamento
Nenhuma. A última entrega foi o #30, já mergeado. Antes de qualquer novo trabalho, reinicie a branch a partir da `develop`.

## 7. Decisões
- **Direto na estrutura:**
  - Decisões do usuário:
    - SKUs no mesmo nível, em endereços diferentes, lado a lado;
    - empilham até o vão, sem folga abaixo do vão.
  - O espaço do nível (frente útil × profundidade da estrutura × vão) faz o papel da bin. A faixa é a menor largura inteira em cm em que a quantidade cabe, com o mesmo `capacity` e o enchimento máximo do Pool.
  - Quem vai para os níveis diretos:
    - "any" fica em bin, salvo se já estiver num nível direto;
    - "bin" nunca vai para um nível direto;
    - "direct" vai só para níveis diretos.
  - Estoque de outro produto num endereço direto bloqueia a faixa dele.
  - O slotting (ABC) não reposiciona faixas diretas; só o Pool planeja.
  - No mapa e no 3D, a faixa é estimada pelo volume ÷ (prof. × vão) e pode diferir da faixa do Pool, que usa o encaixe.
- **Nível direto é marcado por nível** (Capacidade dos níveis). Ofereci um campo "Armazenagem" no tipo de estrutura; o usuário preferiu trabalhar por nível e pedirá depois se precisar. Não implemente sem pedido.
- **Cercas de condição na planta**, e não um campo no tipo de estrutura: o usuário disse que o mesmo tipo pode ter faixas diferentes. Ele também quis a altura considerada.
- **Regra de lateral no 3D:** peça fixa na faixa de 15% de um lado que é alta (h ≥ 0,5) ou encostada na borda (x ≤ 0,02 ou x+w ≥ 0,98). Descartado: "só encostada na borda", que mudaria a porta da câmara fria. A mesma regra está em `appearance.side_band` e `sideOf`.
- **Modelo colado fixo** (sem `each_level`) não é reencaixado nos níveis cadastrados; só gera aviso. Descartado: reencaixe automático, mágico demais.
- **Pool não muda a quantidade de bins por endereço** (só redistribui o saldo e junta/separa compartimentos). Quem aumenta ou diminui bins é a Otimização por endereço. Informado ao usuário.

## 8. Armadilhas
- `templates/optimization/pool.html` é código morto; a página do Pool é `optimization/page.html`. Perdi tempo editando o arquivo errado.
- `dict(db.execute(select(a, b)))` dá `TypeError: 'ChunkedIteratorResult' object is not subscriptable`; use `.all()`.
- Nunca use `git checkout origin/develop -- .`, que sobrescreve a árvore inteira; já aconteceu.
- Testes que criam BinType/StructureType (código único global) precisam de teardown (fixture autouse, ex.: `_drop_bin_types` em test_direct_store).
- Teste que depende de paginação quebra quando a suíte cria mais registros: `test_multicompany` agora busca `/products?q=VAZAMARCA`.
- Instável: `test_combined_proposal_applies_plan_and_recomposition` (seção 5); rode-o sozinho para confirmar.
- PR mergeado enquanto ainda se commitava na branch: o commit do 3D de nicho (784e34d) ficou de fora do #29 e foi recolhido no #30 via cherry-pick. Antes de push/PR, confira com `gh api repos/xflprflx/storage-optimization/pulls/<n> --jq .merged`.
- No servidor de checagem, uvicorn sem `--reload`: reinicie depois de editar Python.
- `Params` da otimização por endereço usa `allow_other_levels`, não `other_levels`.
- Ao gerar texto em heredoc para editar JS com `\/` e `\n` literais, confira o escape: uma substituição já falhou por isso.
- Nos testes, o enchimento máximo do Pool vem do parâmetro. Na tela foi 22 cm para 20 un. (enchimento < 100%), e não é bug.

## 9. Minhas preferências (do usuário)
- Responder em pt-BR, curto e direto. Quando ele pergunta "como"/"é possível", explicar e perguntar antes de implementar.
- **NÃO mexer no repositório neokioski** ("NÃO! NÃO É PRA MEXER NO NEOKIOSKI! Vou fazer tudo separado").
- O deploy dispara pelo push na `develop`; a `main` fica preservada ("não vou mexer na main pra preservá-la").
- Fluxo git:
  - desenvolva na `claude/exciting-goldberg-1jbtgb`; os PRs vão para a `develop`;
  - depois do merge: `git fetch origin develop && git checkout -B claude/exciting-goldberg-1jbtgb origin/develop` e `git push --force-with-lease -u origin claude/exciting-goldberg-1jbtgb`.
- Abrir PR só quando ele pedir ("faça o PR"), com `gh api repos/xflprflx/storage-optimization/pulls -f title=… -f head=claude/exciting-goldberg-1jbtgb -f base=develop -F body=@arquivo`.
  - O corpo do PR fica em pt-BR, com seções e testes, e termina com a linha "🤖 Generated with [Claude Code](https://claude.com/claude-code)" e o link da sessão.
- Commits em pt-BR, com o rodapé de coautoria/sessão que o harness fornecer. O stop hook exige commit e push antes de encerrar o turno.
- Antes de commitar:
  - suíte verde;
  - i18n extraído e traduzido nas 5 línguas;
  - locales gravados com `json.dump(dict(sorted(d.items())), f, ensure_ascii=False, indent=0)` + "\n";
  - todo input novo com regra no field_help.
- Performance importa: meça com `bench.py` (Pool ≈0,13 s e recomposição ≈0,40 s em 960 endereços). O script ficava no scratchpad e pode ter sumido.
- Não quebrar o que funciona: mudanças "sem afetar tudo que já funciona".

## 10. Pendências (prioridade)
1. **README:** não documenta as cercas de condição (#28), a armazenagem direto na estrutura (#29/#30) nem a caminhada livre no 3D (#27). Acrescente seções perto de "6.0.10 Portas e condição de armazenagem" e "7.1 Capacidade calculada × limite manual". O usuário costuma exigir o README atualizado.
2. Conferir o deploy de #29/#30 em https://189-12-102-239.sslip.io: aba Actions do repo, ou `gh api repos/xflprflx/storage-optimization/actions/runs?branch=develop&per_page=3`.
3. O usuário estava ajustando o tipo "Nicho Aéreo" (NIA-0.325X0.414-2: 41,4×32,5×227 cm, 2 níveis de 27,5, 1º nível a 165, coluna 2 cm) com um código 3D colado. Passei um JSON com `each_level` (prateleira embaixo e em cima, 10 divisórias, fundo). Se ele voltar com problema no 3D, reproduza com esse tipo.
4. Estabilizar `test_combined_proposal_applies_plan_and_recomposition` (tempo/semente do solver).
5. Oferecidos e não pedidos:
   - campo "Armazenagem: com bins / direto" no tipo de estrutura;
   - slotting das faixas diretas;
   - folga abaixo do vão.
6. Pendências antigas, não reconferidas nesta sessão:
   - o usuário precisa fechar e apagar o PR/branch criados por engano no neokioski (sem acesso daqui);
   - renomear estante inteira pelo mapa;
   - excluir empresa;
   - restringir Configurações a administradores;
   - tirar `_UNDO` e `run_store` da memória se houver várias réplicas.
