# Pacote Ubuntu

Em Ubuntu 24.04, com Python 3.12, `curl`, `tar` e `dpkg-deb`, gere primeiro
`dist/pia-update-X.Y.Z.tar.gz` com o empacotador de release. Em seguida, rode:

```sh
bash packaging/deb/build-deb.sh X.Y.Z
dpkg-deb -I dist/pia_X.Y.Z_amd64.deb
dpkg-deb -c dist/pia_X.Y.Z_amd64.deb
```

O build inclui o [uv fixado](https://github.com/astral-sh/uv/releases/tag/0.13.10).
Para um build offline, aponte `PIA_DEB_UV_ARCHIVE` para o tar oficial
`uv-x86_64-unknown-linux-gnu.tar.gz`. O script confere o mesmo SHA-256 com
ou sem cache. O artefato criado usa a semente compartilhada do release,
com o frontend compilado.

Ao iniciar pelo menu ou por `pia`, o lançador usa `$XDG_DATA_HOME/pia` se
`XDG_DATA_HOME` for absoluto. Caso contrário usa `~/.local/share/pia`. O
uv do pacote instala CPython 3.12 ali com os hashes da sua distribuição
oficial. O lançador passa o diretório do usuário e a semente de somente
leitura para o bootstrap comum. Os links `uv` e `bootstrap.py` no diretório
do usuário apontam para os arquivos instalados pelo sistema. O bootstrap
gerencia a semente, as versões e a recuperação. A instalação do pacote
pelo sistema e a remoção pelo dpkg preservam os dados dos usuários.

Os testes de empacotamento rodam com
`python3 -m unittest discover -s tests -p test_debian_packaging.py`.
Para testar também o conteúdo do `.deb`, execute no Ubuntu com
`PIA_DEB_UV_ARCHIVE` apontando para o arquivo oficial.
