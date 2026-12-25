# MCP Index Docker Installation Script for Windows
# PowerShell script to install and configure MCP Index with Docker

param(
    [string]$Variant = "v1.6.0",
    [string]$Version = "v1.6.0"
)

# Configuration
# Canonical release image: ghcr.io/consiliency/code-index-mcp, pinned by digest.
$MCPRegistry = "ghcr.io"
$MCPImage = "$MCPRegistry/consiliency/code-index-mcp"
$ErrorActionPreference = "Stop"

# Colors
function Write-ColorOutput($ForegroundColor) {
    $fc = $host.UI.RawUI.ForegroundColor
    $host.UI.RawUI.ForegroundColor = $ForegroundColor
    if ($args) {
        Write-Output $args
    }
    $host.UI.RawUI.ForegroundColor = $fc
}

function Print-Banner {
    Write-Host ""
    Write-Host "╔═══════════════════════════════════════════╗" -ForegroundColor Blue
    Write-Host "║        MCP Index Docker Installer         ║" -ForegroundColor Blue
    Write-Host "║   Fast, local-first code indexing tool    ║" -ForegroundColor Blue
    Write-Host "╚═══════════════════════════════════════════╝" -ForegroundColor Blue
    Write-Host ""
}

function Test-Administrator {
    $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($currentUser)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-Docker {
    try {
        $dockerVersion = docker --version
        Write-Host "[INFO] Docker is installed: $dockerVersion" -ForegroundColor Green
        return $true
    }
    catch {
        return $false
    }
}

function Install-Docker {
    Write-Host "[WARN] Docker is not installed" -ForegroundColor Yellow
    
    $response = Read-Host "Would you like to install Docker Desktop? (y/N)"
    if ($response -ne 'y' -and $response -ne 'Y') {
        Write-Host "[ERROR] Docker is required for MCP Index" -ForegroundColor Red
        Write-Host "Please install Docker Desktop from: https://www.docker.com/products/docker-desktop/"
        exit 1
    }
    
    Write-Host "[INFO] Downloading Docker Desktop installer..." -ForegroundColor Green
    $installerUrl = "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe"
    $installerPath = "$env:TEMP\DockerDesktopInstaller.exe"
    
    try {
        Invoke-WebRequest -Uri $installerUrl -OutFile $installerPath
        Write-Host "[INFO] Starting Docker Desktop installation..." -ForegroundColor Green
        Start-Process -FilePath $installerPath -ArgumentList "install", "--quiet" -Wait
        
        Write-Host "[INFO] Docker Desktop installed successfully" -ForegroundColor Green
        Write-Host "[WARN] Please restart your computer to complete the installation" -ForegroundColor Yellow
        exit 0
    }
    catch {
        Write-Host "[ERROR] Failed to install Docker Desktop: $_" -ForegroundColor Red
        Write-Host "Please install manually from: https://www.docker.com/products/docker-desktop/"
        exit 1
    }
}

function Select-Variant {
    Write-Host ""
    Write-Host "Choose MCP Index variant:"
    Write-Host "1) v1.6.0      - Versioned release image (requires publication)"
    Write-Host "2) local-smoke - Locally built via make release-smoke-container"
    Write-Host "3) latest      - Latest GitHub release, pinned by digest"
    Write-Host ""

    $choice = Read-Host "Select variant [1-3] (default: 1)"

    switch ($choice) {
        "2" {
            $script:Variant = "local-smoke"
            Write-Host "[INFO] Selected: local-smoke" -ForegroundColor Green
        }
        "3" {
            $script:Variant = "latest"
            Write-Host "[INFO] Selected: latest" -ForegroundColor Green
        }
        default {
            $script:Variant = "v1.6.0"
            Write-Host "[INFO] Selected: v1.6.0" -ForegroundColor Green
        }
    }
}

function Pull-Image {
    $imageTag = "${MCPImage}:${Variant}"
    if ($Variant -eq "local-smoke") {
        $script:MCPImageRef = $imageTag
        Write-Host "[INFO] Using the locally built smoke image (dev option)." -ForegroundColor Green
        docker image inspect $imageTag *> $null
        if ($LASTEXITCODE -ne 0) {
            throw "Local smoke image not found. Run 'make release-smoke-container' first."
        }
        return
    }
    if ($Variant -eq "latest") {
        $releasePath = "latest/download"
    } elseif ($Variant -match '^v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$') {
        $releasePath = "download/$Variant"
    } else {
        throw "Select a release version, latest release, or local-smoke."
    }
    $response = Invoke-WebRequest -UseBasicParsing -TimeoutSec 30 -Uri "https://github.com/Consiliency/Code-Index-MCP/releases/$releasePath/image-reference.txt"
    $script:MCPImageRef = $response.Content.Trim()
    if ($MCPImageRef -cnotmatch '^ghcr\.io/consiliency/code-index-mcp@sha256:[0-9a-f]{64}$') {
        throw "Release image reference is missing or invalid; no tag fallback is permitted."
    }
    Write-Host "[INFO] Pulling MCP Index image: $MCPImageRef" -ForegroundColor Green
    docker pull $MCPImageRef
    if ($LASTEXITCODE -ne 0) { throw "Cannot pull the pinned release image." }
}

function Create-Launcher {
    $launcherContent = @'
@echo off
REM MCP Index Docker Launcher for Windows
SETLOCAL

SET MCP_IMAGE_REF=@MCP_IMAGE_REF@
SET WORKSPACE=%CD%
SET MCP_REGISTRY_DIR=%WORKSPACE%\.mcp-index\docker-registry
IF NOT EXIST "%MCP_REGISTRY_DIR%" MKDIR "%MCP_REGISTRY_DIR%"
IF NOT DEFINED MCP_ARTIFACT_SYNC SET MCP_ARTIFACT_SYNC=true
SET GIT_MOUNTS=
IF EXIST "%WORKSPACE%\.git" (CALL :worktree_mounts || EXIT /B 1)

IF "%1"=="setup" (
    echo Registering workspace with MCP Index...
    docker run -i --rm --workdir /workspace ^
        -v "%WORKSPACE%:/workspace" -v "%MCP_REGISTRY_DIR%:/app/.mcp" %GIT_MOUNTS% ^
        -e HOME=/app/.mcp -e MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json ^
        -e MCP_ENVIRONMENT=development ^
        -e MCP_WORKSPACE_ROOT=/workspace -e MCP_ALLOWED_ROOTS=/workspace ^
        %MCP_IMAGE_REF% index-it-mcp repository register /workspace
    EXIT /B
)

IF "%1"=="upgrade" (
    echo Refreshing pinned image. Rerun the installer to select another release.
    docker pull %MCP_IMAGE_REF%
    EXIT /B
)

REM Run MCP server with all arguments
IF "%1"=="" (
    docker run -i --rm --workdir /workspace ^
        -v "%WORKSPACE%:/workspace" -v "%MCP_REGISTRY_DIR%:/app/.mcp" %GIT_MOUNTS% ^
        -e HOME=/app/.mcp -e MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json ^
        -e MCP_ENVIRONMENT=development ^
        -e MCP_WORKSPACE_ROOT=/workspace -e MCP_ALLOWED_ROOTS=/workspace ^
        -e VOYAGE_API_KEY -e MCP_ARTIFACT_SYNC ^
        %MCP_IMAGE_REF% index-it-mcp stdio
    EXIT /B
)
docker run -i --rm ^
    --workdir /workspace ^
    -v "%WORKSPACE%:/workspace" ^
    -v "%MCP_REGISTRY_DIR%:/app/.mcp" %GIT_MOUNTS% ^
    -e HOME=/app/.mcp ^
    -e MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json ^
    -e MCP_ENVIRONMENT=development ^
    -e MCP_WORKSPACE_ROOT=/workspace ^
    -e MCP_ALLOWED_ROOTS=/workspace ^
    -e VOYAGE_API_KEY ^
    -e MCP_ARTIFACT_SYNC ^
    %MCP_IMAGE_REF% index-it-mcp %*
EXIT /B

:worktree_mounts
FOR /F "delims=" %%G IN ('git rev-parse --local-env-vars') DO SET "%%G="
SET "WORKTREE_GIT_COMMON="
SET "WORKTREE_GIT_DIR="
SET "WORKTREE_NAME="
FOR /F "delims=" %%G IN ('git -C "%WORKSPACE%" rev-parse --path-format=absolute --git-common-dir 2^>NUL') DO SET "WORKTREE_GIT_COMMON=%%G"
FOR /F "delims=" %%G IN ('git -C "%WORKSPACE%" rev-parse --path-format=absolute --git-dir 2^>NUL') DO SET "WORKTREE_GIT_DIR=%%G"
IF NOT DEFINED WORKTREE_GIT_COMMON EXIT /B 1
IF NOT DEFINED WORKTREE_GIT_DIR EXIT /B 1
FOR %%G IN ("%WORKTREE_GIT_DIR%") DO SET "WORKTREE_NAME=%%~nxG"
IF "%WORKTREE_GIT_DIR%"=="%WORKTREE_GIT_COMMON%" (
    SET GIT_MOUNTS=-v "%WORKTREE_GIT_COMMON%:/mcp-git:ro" -e MCP_GIT_COMMON_DIR=/mcp-git
) ELSE (
    IF NOT EXIST "%WORKTREE_GIT_COMMON%/worktrees/%WORKTREE_NAME%/HEAD" EXIT /B 1
    >"%MCP_REGISTRY_DIR%\worktree-pointer.git" ECHO gitdir: /mcp-git/worktrees/%WORKTREE_NAME%
    SET GIT_MOUNTS=-v "%WORKTREE_GIT_COMMON%:/mcp-git:ro" -v "%MCP_REGISTRY_DIR%\worktree-pointer.git:/workspace/.git:ro" -e MCP_GIT_COMMON_DIR=/mcp-git
)
EXIT /B 0
'@
    $launcherContent = $launcherContent.Replace('@MCP_IMAGE_REF@', $MCPImageRef)

    $launcherPath = "$env:USERPROFILE\AppData\Local\Microsoft\WindowsApps\mcp-index.bat"
    
    # Create directory if it doesn't exist
    $launcherDir = Split-Path $launcherPath -Parent
    if (-not (Test-Path $launcherDir)) {
        New-Item -ItemType Directory -Path $launcherDir -Force | Out-Null
    }
    
    # Write the launcher
    Set-Content -Path $launcherPath -Value $launcherContent -Encoding ASCII
    
    Write-Host "[INFO] Launcher installed at: $launcherPath" -ForegroundColor Green
    
    # Add to PATH if not already there
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($userPath -notlike "*$launcherDir*") {
        [Environment]::SetEnvironmentVariable("Path", "$userPath;$launcherDir", "User")
        Write-Host "[INFO] Added to PATH (restart terminal to use 'mcp-index' command)" -ForegroundColor Green
    }
}

function Create-MCPJson {
    $mcpConfig = @{
        mcpServers = @{
            "code-index" = @{
                command = "cmd.exe"
                args = @(
                    "/c", "mcp-index", "stdio"
                )
            }
        }
    } | ConvertTo-Json -Depth 10
    
    Set-Content -Path ".mcp.json" -Value $mcpConfig
    Write-Host "[INFO] Created .mcp.json for Claude Code integration" -ForegroundColor Green
}

function Show-NextSteps {
    Write-Host ""
    Write-Host "✅ MCP Index Docker installation complete!" -ForegroundColor Green
    Write-Host ""
    Write-Host "Next steps:"
    Write-Host "1. Restart your terminal"
    Write-Host "2. Test the installation:"
    Write-Host "   mcp-index --version"
    Write-Host ""
    Write-Host "3. Register and index your current directory:"
    Write-Host "   mcp-index setup"
    Write-Host "   mcp-index repository sync"
    Write-Host ""
    
    Write-Host "4. Optional: configure semantic search:"
    Write-Host "   `$env:VOYAGE_API_KEY = 'your-key-here'"
    Write-Host "   Get your key at: https://www.voyageai.com/"
    Write-Host ""

    Write-Host "5. For Claude Code integration:"
    Write-Host "   - Copy .mcp.json to your project root"
    Write-Host "   - Claude will automatically use the Docker version"
    Write-Host ""
    Write-Host "Documentation: https://github.com/Consiliency/Code-Index-MCP/blob/main/docs/DOCKER_GUIDE.md"
}

# Main installation flow
Print-Banner

# Check if running as administrator (not required but recommended)
if (-not (Test-Administrator)) {
    Write-Host "[WARN] Running without administrator privileges" -ForegroundColor Yellow
    Write-Host "Some features may require administrator access" -ForegroundColor Yellow
}

# Check Docker
if (-not (Test-Docker)) {
    Install-Docker
}

# Select variant
Select-Variant

# Pull image
Pull-Image

# Create launcher
Create-Launcher

# Create .mcp.json
Create-MCPJson

# Show next steps
Show-NextSteps
