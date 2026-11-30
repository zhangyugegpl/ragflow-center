[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Version,
    [Parameter(Mandatory = $true)]
    [string]$BackendImage,
    [Parameter(Mandatory = $true)]
    [string]$FrontendImage,
    [string]$BaseRelease = "2026.11.09-linux-arm64.3",
    [string]$ProductCommit = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$DistRoot = Join-Path $RepoRoot "dist"
$StageName = "ragflow-center-upgrade-linux-arm64-$Version"
$Stage = Join-Path $DistRoot $StageName
$Archive = Join-Path $DistRoot "$StageName.tar.gz"

if (Test-Path -LiteralPath $Stage) {
    throw "目标目录已存在，拒绝覆盖：$Stage"
}
if (Test-Path -LiteralPath $Archive) {
    throw "目标归档已存在，拒绝覆盖：$Archive"
}
if ([string]::IsNullOrWhiteSpace($ProductCommit)) {
    $ProductCommit = (& git -C $RepoRoot rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "无法读取产品源码提交"
    }
}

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

function Copy-LfFile([string]$Source, [string]$Destination) {
    $content = (Get-Content -LiteralPath $Source -Raw).Replace("`r`n", "`n")
    [IO.File]::WriteAllText($Destination, $content, [Text.UTF8Encoding]::new($false))
}

$backendIdentity = Get-ImageIdentity $BackendImage
$frontendIdentity = Get-ImageIdentity $FrontendImage
New-Item -ItemType Directory -Force -Path $Stage, (Join-Path $Stage "images") | Out-Null

Copy-LfFile (Join-Path $PSScriptRoot "upgrade.sh") (Join-Path $Stage "upgrade.sh")
Copy-LfFile (Join-Path $PSScriptRoot "upgrade-README.md") (Join-Path $Stage "README.md")

$identityLines = @(
    "RAGFLOW_BACKEND_IMAGE=$BackendImage",
    "RAGFLOW_BACKEND_ID=$(($backendIdentity -split '\|', 2)[0])",
    "RAGFLOW_FRONTEND_IMAGE=$FrontendImage",
    "RAGFLOW_FRONTEND_ID=$(($frontendIdentity -split '\|', 2)[0])"
)
$rawImageTar = Join-Path $Stage "images\application-images.tar"
& docker image save --output $rawImageTar $BackendImage $FrontendImage
if ($LASTEXITCODE -ne 0) {
    throw "docker image save 失败"
}

$manifestJson = & tar.exe -xOf $rawImageTar manifest.json
if ($LASTEXITCODE -ne 0) {
    throw "无法读取 Docker 镜像归档清单"
}
$imageManifest = $manifestJson | ConvertFrom-Json
$imagesByRole = @{ BACKEND = $BackendImage; FRONTEND = $FrontendImage }
foreach ($role in "BACKEND", "FRONTEND") {
    $tag = $imagesByRole[$role]
    $entries = @($imageManifest | Where-Object { $_.RepoTags -ccontains $tag })
    if ($entries.Count -ne 1 -or $entries[0].Config -cnotmatch '^(?:blobs/sha256/)?([a-f0-9]{64})(?:\.json)?$') {
        throw "镜像归档缺少唯一的配置摘要：$tag"
    }
    $identityLines += "RAGFLOW_${role}_CONFIG_ID=sha256:$($Matches[1])"
}
Write-LfFile (Join-Path $Stage "images\image-identities.env") $identityLines

$compressedImageTar = Join-Path $Stage "images\application-images.tar.gz"
$imageInput = [IO.File]::OpenRead($rawImageTar)
try {
    $imageOutput = [IO.File]::Create($compressedImageTar)
    try {
        $gzip = [IO.Compression.GZipStream]::new(
            $imageOutput, [IO.Compression.CompressionMode]::Compress, $true)
        try { $imageInput.CopyTo($gzip) }
        finally { $gzip.Dispose() }
    }
    finally { $imageOutput.Dispose() }
}
finally { $imageInput.Dispose() }
Remove-Item -LiteralPath $rawImageTar

$releaseLines = @(
    "PACKAGE_TYPE=INCREMENTAL_UPGRADE",
    "PACKAGE_VERSION=$Version",
    "BASE_RELEASE=$BaseRelease",
    "PRODUCT_COMMIT=$ProductCommit",
    "PACKAGING_SOURCE_COMMIT=$(& git -C $RepoRoot rev-parse HEAD)",
    "ARCH=linux/arm64",
    "BACKEND_IMAGE=$BackendImage",
    "BACKEND_IMAGE_ID=$(($backendIdentity -split '\|', 2)[0])",
    "FRONTEND_IMAGE=$FrontendImage",
    "FRONTEND_IMAGE_ID=$(($frontendIdentity -split '\|', 2)[0])"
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
[IO.File]::WriteAllText(
    "$Archive.sha256",
    "$archiveHash  $(Split-Path $Archive -Leaf)`n",
    [Text.UTF8Encoding]::new($false)
)

Write-Output "package_dir=$Stage"
Write-Output "package_archive=$Archive"
Write-Output "package_sha256=$archiveHash"
