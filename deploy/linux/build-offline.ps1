[CmdletBinding()]
param(
    [string]$Version = "2026.11.04-linux-arm64.1",
    [string]$BackendImage = "ragflow-center-backend:2026.11.04-linux-arm64.1",
    [string]$FrontendImage = "ragflow-center-frontend:2026.11.04-linux-arm64.1",
    [string]$PostgresImage = "postgres:17-linux-arm64-20261104",
    [string]$ProductCommit = "b698dd9",
    [Parameter(Mandatory = $true)]
    [string]$DownloadAllowedHosts,
    [string]$GaussJar = "",
    [Parameter(Mandatory = $true)]
    [string]$GaussLicense
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$DistRoot = Join-Path $RepoRoot "dist"
$StageName = "ragflow-center-linux-arm64-$Version"
$Stage = Join-Path $DistRoot $StageName
$Archive = Join-Path $DistRoot "$StageName.tar.gz"
$ComposeVersion = "v2.40.3"
$ComposeSha256 = "d26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137"

if (Test-Path -LiteralPath $Stage) {
    throw "目标目录已存在，拒绝覆盖：$Stage"
}
if (Test-Path -LiteralPath $Archive) {
    throw "目标归档已存在，拒绝覆盖：$Archive"
}
if ([string]::IsNullOrWhiteSpace($GaussJar)) {
    $GaussJar = Join-Path $RepoRoot "backend\drivers\gsjdbc4-1.1.jar"
}
$GaussJar = (Resolve-Path -LiteralPath $GaussJar).Path
$GaussLicense = (Resolve-Path -LiteralPath $GaussLicense).Path

function Get-ImageIdentity([string]$Image) {
    $value = & docker image inspect $Image --format "{{.Id}}|{{.Os}}/{{.Architecture}}"
    if ($LASTEXITCODE -ne 0) {
        throw "Docker 镜像不存在：$Image"
    }
    $parts = $value -split '\|', 2
    if ($parts.Count -ne 2 -or $parts[1] -ne "linux/arm64") {
        throw "镜像平台不是 linux/arm64：$Image -> $value"
    }
    return $value
}

function Write-LfFile([string]$Path, [string[]]$Lines) {
    $content = ($Lines -join "`n") + "`n"
    [IO.File]::WriteAllText($Path, $content, [Text.UTF8Encoding]::new($false))
}

$backendIdentity = Get-ImageIdentity $BackendImage
$frontendIdentity = Get-ImageIdentity $FrontendImage
$postgresIdentity = Get-ImageIdentity $PostgresImage

New-Item -ItemType Directory -Force -Path $Stage, (Join-Path $Stage "images"), (Join-Path $Stage "scripts") | Out-Null

Copy-Item -LiteralPath (Join-Path $PSScriptRoot "compose.yaml") -Destination $Stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "install.sh") -Destination $Stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "manage.sh") -Destination $Stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "README.md") -Destination $Stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "scripts\configure.py") -Destination (Join-Path $Stage "scripts")
Copy-Item -LiteralPath $GaussJar -Destination (Join-Path $Stage "gsjdbc4-1.1.jar")
Copy-Item -LiteralPath $GaussLicense -Destination (Join-Path $Stage "gsjdbc4-license.txt")

$configExample = Get-Content -LiteralPath (Join-Path $PSScriptRoot "config.env.example") -Raw
if (-not $configExample.Contains("__OPS_DOWNLOAD_ALLOWED_HOSTS__")) {
    throw "config.env.example 缺少下载主机占位符"
}
$configExample = $configExample.Replace("__OPS_DOWNLOAD_ALLOWED_HOSTS__", $DownloadAllowedHosts).Replace("`r`n", "`n")
[IO.File]::WriteAllText((Join-Path $Stage "config.env.example"), $configExample, [Text.UTF8Encoding]::new($false))

$composeEnv = Get-Content -LiteralPath (Join-Path $PSScriptRoot "compose.env.example") -Raw
$composeEnv = $composeEnv.Replace("__RAGFLOW_BACKEND_IMAGE__", $BackendImage)
$composeEnv = $composeEnv.Replace("__RAGFLOW_FRONTEND_IMAGE__", $FrontendImage)
$composeEnv = $composeEnv.Replace("__RAGFLOW_POSTGRES_IMAGE__", $PostgresImage)
$composeEnv = $composeEnv.Replace("`r`n", "`n")
[IO.File]::WriteAllText((Join-Path $Stage "compose.env.example"), $composeEnv, [Text.UTF8Encoding]::new($false))

$composeBinary = Join-Path $Stage "docker-compose"
Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/docker/compose/releases/download/$ComposeVersion/docker-compose-linux-aarch64" -OutFile $composeBinary
$composeActual = (Get-FileHash -Algorithm SHA256 -LiteralPath $composeBinary).Hash.ToLowerInvariant()
if ($composeActual -ne $ComposeSha256) {
    throw "Docker Compose 校验失败：$composeActual"
}

$identityLines = @(
    "RAGFLOW_BACKEND_IMAGE=$BackendImage",
    "RAGFLOW_BACKEND_ID=$(($backendIdentity -split '\|', 2)[0])",
    "RAGFLOW_FRONTEND_IMAGE=$FrontendImage",
    "RAGFLOW_FRONTEND_ID=$(($frontendIdentity -split '\|', 2)[0])",
    "RAGFLOW_POSTGRES_IMAGE=$PostgresImage",
    "RAGFLOW_POSTGRES_ID=$(($postgresIdentity -split '\|', 2)[0])",
    "COMPOSE_VERSION=$ComposeVersion"
)
$rawImageTar = Join-Path $Stage "images\application-images.tar"
& docker image save --output $rawImageTar $BackendImage $FrontendImage $PostgresImage
if ($LASTEXITCODE -ne 0) {
    throw "docker image save 失败"
}

$manifestJson = & tar.exe -xOf $rawImageTar manifest.json
if ($LASTEXITCODE -ne 0) {
    throw "无法读取 Docker 镜像归档清单"
}
$imageManifest = $manifestJson | ConvertFrom-Json
# Docker's classic store uses the image config digest, while containerd can use the index digest.
$imagesByRole = @{ BACKEND = $BackendImage; FRONTEND = $FrontendImage; POSTGRES = $PostgresImage }
foreach ($role in "BACKEND", "FRONTEND", "POSTGRES") {
    $tag = $imagesByRole[$role]
    $entries = @($imageManifest | Where-Object { $_.RepoTags -ccontains $tag })
    if ($entries.Count -ne 1 -or $entries[0].Config -cnotmatch '^(?:blobs/sha256/)?([a-f0-9]{64})(?:\.json)?$') {
        throw "镜像归档缺少唯一的配置摘要：$tag"
    }
    $identityLines += "RAGFLOW_${role}_CONFIG_ID=sha256:$($Matches[1])"
}
Write-LfFile (Join-Path $Stage "images\image-identities.env") $identityLines

$imageInput = [IO.File]::OpenRead($rawImageTar)
try {
    $imageOutput = [IO.File]::Create("$rawImageTar.gz")
    try {
        # install.sh decompresses directly into docker image load.
        $gzip = [IO.Compression.GZipStream]::new($imageOutput, [IO.Compression.CompressionMode]::Compress, $true)
        try { $imageInput.CopyTo($gzip) }
        finally { $gzip.Dispose() }
    }
    finally { $imageOutput.Dispose() }
}
finally { $imageInput.Dispose() }
Remove-Item -LiteralPath $rawImageTar

$releaseLines = @(
    "PACKAGE_VERSION=$Version",
    "PRODUCT_COMMIT=$ProductCommit",
    "PACKAGING_SOURCE_COMMIT=$(git -C $RepoRoot rev-parse HEAD)",
    "ARCH=linux/arm64",
    "COMPOSE_VERSION=$ComposeVersion",
    "COMPOSE_SHA256=$ComposeSha256",
    "BACKEND_IMAGE_ID=$(($backendIdentity -split '\|', 2)[0])",
    "FRONTEND_IMAGE_ID=$(($frontendIdentity -split '\|', 2)[0])",
    "POSTGRES_IMAGE_ID=$(($postgresIdentity -split '\|', 2)[0])"
)
Write-LfFile (Join-Path $Stage "RELEASE.env") $releaseLines

$checksumTargets = Get-ChildItem -LiteralPath $Stage -Recurse -File |
    Where-Object { $_.Name -ne "SHA256SUMS" } |
    Sort-Object FullName
$checksumLines = foreach ($file in $checksumTargets) {
    $relative = $file.FullName.Substring($Stage.Length + 1).Replace("\", "/")
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash.ToLowerInvariant()
    "$hash  $relative"
}
Write-LfFile (Join-Path $Stage "SHA256SUMS") $checksumLines

& tar.exe -czf $Archive -C $DistRoot $StageName
if ($LASTEXITCODE -ne 0) {
    throw "最终归档创建失败"
}
$archiveHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Archive).Hash.ToLowerInvariant()
[IO.File]::WriteAllText("$Archive.sha256", "$archiveHash  $(Split-Path $Archive -Leaf)`n", [Text.UTF8Encoding]::new($false))

Write-Output "package_dir=$Stage"
Write-Output "package_archive=$Archive"
Write-Output "package_sha256=$archiveHash"
