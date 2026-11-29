# Contrato do bootstrap gerenciado

`bootstrap.py` é autossuficiente (somente biblioteca padrão) e deve ser instalado
fora de `releases/`, como `APP_HOME/bootstrap.py`. Os instaladores fornecem uv e
Python 3.12 gerenciado antes da primeira chamada. A versão vem exclusivamente de
`release.json` na raiz da semente/payload.

```text
<python-gerenciado> <APP_HOME>/bootstrap.py --home <APP_HOME> --seed <SEMENTE>
```

A semente deve permanecer separada dos slots: por exemplo `/usr/share/pia` no
Debian ou uma pasta estável do instalador Windows. Um slot pré-carregado em
`releases/<versão>` sem venv é suportado: a cópia da semente é validada, o slot
incompleto é preservado em staging, e o ambiente é preparado no caminho final.
Uma semente mais antiga nunca substitui current/pending mais recente.

O uv fica em `APP_HOME/uv.exe` (Windows), `APP_HOME/uv` (Linux), ou em `tools/`
dentro de APP_HOME. O instalador pode definir `UV_PYTHON_INSTALL_DIR` e
`UV_CACHE_DIR`; essas variáveis, PATH, `PIA_INSTALLED_LAUNCHER` e as demais
variáveis do instalador são preservadas. Sem sobrescritas, Python usa
`APP_HOME/runtime/python` e uv usa `APP_HOME/cache/uv`.

Os ambientes prontos ficam em `APP_HOME/environments/<hash-dos-descritores>`,
fora dos slots removíveis. A primeira instalação e mudanças em pyproject.toml ou
uv.lock executam `uv sync --frozen --no-dev --extra podcast --no-editable --python
3.12 --managed-python`. Com descritores idênticos, a candidata liga seu `.venv`
ao ambiente pronto e não chama sync nem uv. O ambiente é construído no caminho
definitivo e nunca é movido. O processo usa o cwd da candidata, que precede o
site-packages na importação: reaproveitar dependências não importa o código da
versão anterior. Testes executam um módulo da candidata diante de um módulo antigo
no ambiente compartilhado.

Slots já preparados no formato inicial do C1, com `.venv` físico dentro do slot,
também são reutilizados sem sync, após verificar descritores e recusar egg-links
ou .pth editáveis/referenciando slots. Esses venvs não são relocados: a limpeza
conserva o slot proprietário enquanto current/previous/pending usa seu ambiente,
mesmo se ele for mais antigo que as duas versões de código. Assim, shebangs e
rollback permanecem válidos. Novos ambientes são sempre criados no diretório
neutro. A âncora legada deixa de ser protegida quando não tem mais referências.

O cache do uv é compartilhado. `cache/` e `logs/` de cada slot são links para APP_HOME:
symlinks no Linux e junctions nativas sem elevação no Windows. O perfil e o cofre
continuam resolvidos por `user_paths` e keyring.

O processo normal é `<slot>/.venv/{Scripts/python.exe,bin/python} -u -m
src.launcher --foreground`, com cwd do slot. O bootstrap define
`PIA_INSTALL_HOME=APP_HOME`. `src.updater.managed_home` exige que o módulo esteja
em `APP_HOME/releases/<versão>` com release.json correspondente e bootstrap
estável presente; um clone com `.git` continua em desenvolvimento.

O bootstrap não usa o retorno do Popen nem uma espera fixa para confirmar início.
Ele gera nonce, arquivo de prontidão e verifica nonce/versão/PID. O launcher só
escreve o sinal depois do bind HTTP real e de executar um callback no event loop
Qt. Falha de importação, saída precoce ou ausência do sinal em 180 segundos causa
encerramento do candidato e uma única tentativa da versão anterior.

`state.json` registra current/previous/pending, releases com caminho relativo,
SHA-256 e hash dos descritores, last_check, last_error, failed_versions e diário de
activation. Escritas usam arquivo temporário, fsync e replace atômico sob lock do
sistema. Uma promoção interrompida é revertida no próximo início; uma candidata
inválida não é oferecida novamente. Estado ausente/corrompido recupera apenas
slots com marcador de preparação e ativação confirmada. Estado corrompido é
preservado em logs para diagnóstico.

Há locks distintos para worker, lançamento e estado. O lock do perfil é
consultado antes de qualquer promoção. Um segundo clique durante o handshake é
ignorado; o launcher normal mantém a exclusividade do perfil durante a sessão.
A limpeza conserva current, previous e pending e não atua enquanto um worker
está preparando candidato. Só slots marcados são removidos, sem seguir os links
de armazenamento compartilhado.

Após a prontidão, uma thread leve agenda um processo independente do bootstrap
com `--home APP_HOME --check`. A primeira verificação ocorre após 30 segundos;
as seguintes, a cada 6 horas, inclusive após erro. O worker continua uma
preparação já iniciada quando a janela/processo Desktop encerra. Ele só registra
pending e nunca ativa ou reinicia a sessão. `PIA_NO_AUTO_UPDATE=1` desabilita a
verificação; não impede a primeira instalação local.

Downloads são restritos ao repositório oficial e aos hosts HTTPS de redireção do
GitHub, com timeout, limite de bytes e hash antes de extração. O arquivo deve
corresponder à tag, versão e nome exatos do manifesto. Extração aceita apenas
arquivos/diretórios internos, limita tamanho/quantidade e rejeita travessia,
links, entradas especiais, duplicatas e nomes reservados. Falhas preservam
current e uma candidata válida anterior. Logs do updater têm somente etapa e
códigos fixos; saída bruta do uv é suprimida para não registrar URLs privadas.

Os testes usam semente e tar sintéticos, rede, relógio e subprocessos simulados.
Não instalam dependências da PIA, não abrem Qt, não acessam GitHub/Drive nem
alteram o perfil do dono. O teste Windows exercita junctions reais em diretórios
temporários. Validação nativa Ubuntu e abertura de instaladores ficam na
integração/QA de plataforma.
