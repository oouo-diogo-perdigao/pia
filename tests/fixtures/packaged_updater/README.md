# Fixtures locais do updater empacotado 0.1.988

Material de teste, sem tag/release real. Origem: os três pacotes e manifestos de
`time1-techlead-0008/dist`, feature `58792763b6d7126e719269bac33ce94b1618b618`.
O builder verifica os hashes dos três pacotes contra latest.json e SHA256SUMS;
não altera o dist original. Somente biblioteca padrão/Python 3.12 é necessária
para gerar e conferir o material.

| Caso | Versão | Alterações sobre o tar 0.1.988 |
| --- | --- | --- |
| valid | 0.1.989 | release.json e marcador qa-fixture.json; código, lock e bundle intactos |
| bad-hash | 0.1.990 | mesmas alterações de versão; manifesto declara hash deliberadamente divergente |
| fail-before-ready | 0.1.991 | marcador/versão e exceção explícita antes de qualquer import do launcher; restante do código preservado |

Os manifestos contêm somente assets.update. São fixtures do worker, **não**
manifestos completos para publicar instaladores. As URLs têm o formato oficial
exigido pelo código, mas **não existem como releases de teste**. Não as abra ou
acesse. O leitor de arquivos locais descrito abaixo é obrigatório.

## Gerar e verificar

Na raiz do clone dedicado, com Python 3.12 (substitua `python` pelo caminho do
interpretador quando necessário):

```powershell
python tests/fixtures/packaged_updater/qa_updater.py build --source-dist "C:\Users\diogo\OpenBot\Shared\clones\time1-techlead-0008\dist" --bundle "C:\Users\diogo\OpenBot\Shared\clones\time1-devbackend\cache\qa8"
```

O destino precisa ser novo. Ele contém o tar base, três candidatas/manifestos,
bootstrap original, inventário de hashes/diferenças e cópia autossuficiente do
harness. Escolha caminhos curtos no Windows; os exemplos usam cache/qa8.

```powershell
python "C:\Users\diogo\OpenBot\Shared\clones\time1-devbackend\cache\qa8\qa_updater.py" verify --bundle "C:\Users\diogo\OpenBot\Shared\clones\time1-devbackend\cache\qa8"
```

## Prova local de preparação, sem GUI ou perfil do sistema

```powershell
python "C:\Users\diogo\OpenBot\Shared\clones\time1-devbackend\cache\qa8\qa_updater.py" selfcheck --bundle "C:\Users\diogo\OpenBot\Shared\clones\time1-devbackend\cache\qa8"
```

O harness cria runs automaticamente quando ausente, inclusive após extrair o
ZIP portátil. Cada execução cria novas pastas em runs, preservando as anteriores. A base e seu
estado de ativação são **fixtures sintéticas**. O ambiente contém um Python 3.12
real criado com venv, sem pip nem dependências do projeto, marcado explicitamente
como runtime mínimo de teste. Isso permite conferir reuso, integridade, extração,
metadados e pendência **sem afirmar que o uv sync ou a PIA completa funcionaram**.

O caso valid importa o src/updater.py extraído do pacote e chama seu start_worker
real: aguarda os 30 segundos de produção e observa o subprocesso real
`bootstrap.py --check`. Os outros dois casos chamam essa mesma CLI real
diretamente. Não há dublê de relógio, Popen, bootstrap, worker, hash ou extração.

O único adaptador é sitecustomize/qa_transport no PYTHONPATH dos filhos de teste.
Ele atua somente sobre o bootstrap registrado, inalterado, com --check e uma
capacidade JSON restrita às pastas do bundle. Substitui build_opener **dentro
desse processo Python**, lendo apenas os dois arquivos locais mapeados; URL não
mapeada é recusada sem fallback de rede. A produção ainda executa trusted_url,
checked_manifest, limites, SHA-256 e extração. A capacidade inválida encerra o
worker antes de rede. Não há proxy, interceptação de tráfego do host, DNS, exceção
TLS, alteração de credenciais ou instalação global de sitecustomize.

Evidências evidence-*.json e transport.jsonl registram PID do worker, tempo,
arquivos usados, hashes, estado e sentinelas. Esperado:

- valid: current=0.1.988, pending=0.1.989; o scheduler não ativa a candidata.
- bad-hash: last_error=sha256-mismatch, sem pending nem slot 0.1.990.
- fail-before-ready: pending=0.1.991; o bootstrap inicia **apenas esse launcher
  de falha** em um processo Python real. A exceção ocorre antes de imports da
  aplicação/prontidão. Não há abertura de Qt, áudio, cofre ou perfil do sistema.
- Cache, log e perfil sintéticos permanecem intactos. Todos os filhos iniciados
  pelo selfcheck terminam. Os dados e logs de teste são preservados.

Esse selfcheck **não comprova promoção bem-sucedida, rollback gráfico, sessão
empacotada em uso, login/autostart ou instalação nativa**. O ciclo completo
continua dependente do laboratório autorizado e de dependências completas.

## Uso posterior no convidado descartável do QA

Não executar esta seção na sessão do dono nem no host compartilhado. Copiar o
bundle para o convidado autorizado. Instalar/inicializar 0.1.988 com runtime e
wheels completos em APP_HOME **dentro de bundle/runs**. No Windows o destino de
teste pode ser escolhido no instalador; no Ubuntu usar o XDG_DATA_HOME do
convidado para manter a camada atualizável nesse local. Usar um snapshot/base
limpa por caso. Fechar a PIA antes de iniciar pelo harness, para que os filhos
herdem exclusivamente o transporte local de teste. Manter o convidado sem rede
externa, com fontes de dependências locais, conforme o laboratório.

Para transporte entre máquinas, usar o ZIP portátil fornecido: ele não inclui
runs nem venvs vinculados ao interpretador do host. Os arquivos em proof guardam
evidência da preparação local, não um ambiente instalado para reutilizar.
Recriar os diretórios de execução no convidado; não executar os venvs do host.

```powershell
python qa_updater.py register --bundle BUNDLE --home APP_HOME --disposable-guest
python qa_updater.py desktop --bundle BUNDLE --home APP_HOME --case valid --disposable-guest
```

`register` exige current=0.1.988, slot preparado e marcador de ativação real;
recusa os runtimes mínimos/ativações sintéticas do selfcheck. `desktop` inicia
o bootstrap empacotado intacto e deixa o worker da própria sessão ler as
fixtures após 30 segundos. O harness é apenas o ponto de injeção de transporte;
o atalho/EXE e /usr/bin/pia nativos continuam a exigir validação separada de QA.

No caso valid, conferir continuidade da sessão/current e pending; encerrar pelo
tray e reabrir com o mesmo comando desktop para promover. Nos casos bad-hash e
fail-before-ready, restaurar a base limpa, selecionar o caso e repetir. O segundo
deve rejeitar o hash; o último deve tentar a candidata e voltar automaticamente
à versão anterior quando reaberto. Conferir estado, logs, prontidão e sentinelas
do convidado. Este procedimento gráfico foi fornecido, não executado no host.

Nunca definir o PYTHONPATH/sitecustomize do harness globalmente, copiar o
adaptador para uma instalação normal ou remover a validação de origem/hash.

## Reutilização na base 0.2.0

O gerador lê a versão do manifesto e do release.json da nova origem. Para uma
base diferente de 0.1.988, exige `--source-feature SHA_COMPLETO` e um **novo**
destino. Em 0.2.0 ele gera valid=0.2.1, fail-before-ready=0.2.2 e bad-hash=0.2.1
em pasta separada. O transporte, registro e verificações usam as versões do
inventário, sem fixar a base antiga. O conjunto 0.1.988 já gerado continua com
suas três versões originais e não é regravado.

```text
python qa_updater.py build --source-dist NOVO_DIST --source-feature NOVO_SHA --bundle NOVO_BUNDLE
```

O novo dist deve trazer os cinco arquivos reconstruídos e consistentes. Os
descritores pyproject.toml e uv.lock são copiados byte a byte do pacote escolhido:
o harness não resolve dependências, troca wheels, altera lock Windows/Linux nem
atesta disponibilidade de wheels. As validações reais dos locks e das duas
plataformas permanecem com build/QA. O bootstrap/scheduler precisa manter o mesmo
contrato e hashes da feature aqui revisada; alteração desses módulos exige
revisão explícita dos hashes do harness, nunca desabilitar a checagem.
