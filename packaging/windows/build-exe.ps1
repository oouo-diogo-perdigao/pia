param(
    [Parameter(Mandatory, Position = 0)]
    [ValidatePattern('\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\z')]
    [string]$Version,
    [string]$InnoCompiler
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$dist = Join-Path $repo 'dist'
$payload = Join-Path $dist "pia-update-$Version.tar.gz"
if (!(Test-Path -LiteralPath $payload -PathType Leaf)) {
    throw "Pacote de atualização não encontrado: $payload"
}

if (!$InnoCompiler) {
    $command = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    $candidates = @($command.Source)
    foreach ($programs in @(${env:ProgramFiles(x86)}, $env:ProgramFiles, (Join-Path $env:LOCALAPPDATA 'Programs'))) {
        if ($programs) {
            $candidates += Join-Path $programs 'Inno Setup 6/ISCC.exe'
            $candidates += Join-Path $programs 'Inno Setup 7/ISCC.exe'
        }
    }
    $InnoCompiler = $candidates | Where-Object {
        $_ -and (Test-Path -LiteralPath $_ -PathType Leaf)
    } | Select-Object -First 1
}
if (!$InnoCompiler -or !(Test-Path -LiteralPath $InnoCompiler -PathType Leaf)) {
    throw 'Inno Setup Compiler não encontrado. Informe -InnoCompiler com o caminho de ISCC.exe.'
}

$csc = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (!(Test-Path -LiteralPath $csc -PathType Leaf)) { throw 'Compilador .NET Framework do Windows não encontrado.' }
$python = (Get-Command python.exe -ErrorAction Stop).Source
$cache = (New-Item -ItemType Directory -Path (Join-Path $dist 'windows-downloads') -Force).FullName
$stage = (New-Item -ItemType Directory -Path (Join-Path $dist ('windows-' + [guid]::NewGuid().ToString('N')))).FullName

function Get-VerifiedDownload($Name, $Url, $Sha256) {
    $cached = Join-Path $cache $Name
    if ((Test-Path -LiteralPath $cached -PathType Leaf) -and (Get-FileHash -LiteralPath $cached).Hash -eq $Sha256) {
        return $cached
    }
    $download = Join-Path $stage $Name
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $download
    if ((Get-FileHash -LiteralPath $download).Hash -ne $Sha256) {
        throw "SHA-256 divergente para $Name."
    }
    Copy-Item -LiteralPath $download -Destination $cached -Force
    return $cached
}

try {
    $seed = Join-Path $stage 'seed'
    & $python (Join-Path $PSScriptRoot 'prepare_payload.py') $payload $seed $Version
    if ($LASTEXITCODE) { throw 'Falha ao preparar o pacote de atualização.' }
    Set-Content -LiteralPath (Join-Path $stage 'seed.version') -Value $Version -Encoding ASCII

    $tools = New-Item -ItemType Directory -Path (Join-Path $stage 'tools')
    $notices = New-Item -ItemType Directory -Path (Join-Path $tools.FullName 'notices')
    $toolManifest = Join-Path $PSScriptRoot 'native-tools.json'
    $dependencies = Get-Content -LiteralPath $toolManifest -Raw | ConvertFrom-Json
    foreach ($entry in $dependencies.PSObject.Properties) {
        $tool = $entry.Value
        $zipName = ([uri]$tool.url).Segments[-1]
        $archive = Get-VerifiedDownload $zipName $tool.url $tool.sha256
        $expanded = Join-Path $stage ('expanded-' + $entry.Name)
        Expand-Archive -LiteralPath $archive -DestinationPath $expanded
        $toolRoot = Join-Path $expanded $tool.directory
        $toolOutput = if ($entry.Name -eq 'uv') { $tools.FullName } else { Join-Path $tools.FullName $entry.Name }
        $toolPatterns = @($tool.required)
        if ($tool.support) { $toolPatterns += $tool.support }
        foreach ($file in $toolPatterns) {
            $folder = Split-Path -Parent $file
            $source = if ($folder) { Join-Path $toolRoot $folder } else { $toolRoot }
            $toolFiles = @(Get-ChildItem -LiteralPath $source -Filter (Split-Path -Leaf $file) -File)
            if (!$toolFiles.Count) {
                throw "Ferramenta $($entry.Name) incompleta: $file"
            }
            $destination = if ($folder) { Join-Path $toolOutput $folder } else { $toolOutput }
            $null = New-Item -ItemType Directory -Path $destination -Force
            Copy-Item -LiteralPath $toolFiles.FullName -Destination $destination
        }
        foreach ($notice in $tool.notices) {
            Copy-Item -LiteralPath (Get-VerifiedDownload $notice.name $notice.url $notice.sha256) -Destination $notices.FullName
        }
    }
    Copy-Item -LiteralPath $toolManifest -Destination $tools.FullName

    $launcher = Join-Path $stage 'PIA.exe'
    $icon = Join-Path $seed 'src/images/pia.ico'
    & $csc /nologo /target:winexe /platform:x64 /codepage:65001 /optimize+ /r:System.Windows.Forms.dll "/win32icon:$icon" "/out:$launcher" (Join-Path $PSScriptRoot 'Launcher.cs')
    if ($LASTEXITCODE) { throw 'Falha ao compilar o lançador Windows.' }

    & $InnoCompiler /Qp "/DVersion=$Version" "/DStage=$stage" "/O$dist" (Join-Path $PSScriptRoot 'pia.iss')
    if ($LASTEXITCODE) { throw 'Falha ao compilar o instalador Windows.' }
    $installer = Join-Path $dist "PIA-Setup-$Version.exe"
    if (!(Test-Path -LiteralPath $installer -PathType Leaf)) { throw 'Instalador não gerado.' }
    Write-Output $installer
}
finally {
    # O diretório temporário foi criado por este build, abaixo de dist.
    $resolved = (Resolve-Path -LiteralPath $stage).Path
    if ((Split-Path -Parent $resolved) -eq (Resolve-Path -LiteralPath $dist).Path) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
