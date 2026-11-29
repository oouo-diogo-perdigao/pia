# Instalador Windows da PIA

No ambiente de build Windows, use Python 3.12 e Inno Setup 6.3 ou posterior. Coloque o pacote de atualização gerado pelo fluxo de release em `dist/pia-update-<versão>.tar.gz`.

```powershell
./packaging/windows/build-exe.ps1 1.2.3
```

O comando gera `dist/PIA-Setup-1.2.3.exe`. Use `-InnoCompiler` para indicar um `ISCC.exe` fora dos diretórios padrão. O build valida os SHA-256 de uv, FFmpeg, ffprobe e SoX antes de empacotar as ferramentas em `tools/`.

Ao atualizar o FFmpeg em `native-tools.json`, fixe um build de fim de mês com o SHA-256 publicado. Os builds mensais ficam disponíveis por dois anos. [Política de retenção do FFmpeg-Builds](https://github.com/FFmpeg-Builds/FFmpeg-Builds#release-retention-policy)

O instalador por usuário usa `%LOCALAPPDATA%\Programs\PIA`. Os atalhos chamam `PIA.exe`, que prepara Python 3.12 na primeira abertura e executa o bootstrap comum com `--home` e `--seed`. A primeira abertura precisa de acesso à rede para preparar o Python e as dependências. Em caso de falha, consulte `logs/windows-launcher.log` e os logs do bootstrap.

O pacote inclui uma semente de instalação separada dos slots ativos. Isso permite que o bootstrap prepare a instalação mesmo após a remoção de slots antigos. As opções de início automático apontam para os lançadores estáveis no Windows e no Ubuntu. O perfil em Documentos permanece sob o controle da PIA.
