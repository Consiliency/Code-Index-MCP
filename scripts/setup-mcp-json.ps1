# MCP.json Setup Script for Windows - Automatically configures MCP for your environment

param(
    [switch]$Interactive
)

# Color functions
function Write-Info { Write-Host "[INFO]" -ForegroundColor Blue -NoNewline; Write-Host " $args" }
function Write-Success { Write-Host "[SUCCESS]" -ForegroundColor Green -NoNewline; Write-Host " $args" }
function Write-Warn { Write-Host "[WARN]" -ForegroundColor Yellow -NoNewline; Write-Host " $args" }
function Write-Error { Write-Host "[ERROR]" -ForegroundColor Red -NoNewline; Write-Host " $args" }

# Detect environment
function Get-Environment {
    # Check if we're in a dev container
    if (Test-Path "/.dockerenv" -ErrorAction SilentlyContinue) {
        return "devcontainer"
    }
    
    # Check for Codespaces or Remote Containers
    if ($env:CODESPACES -or $env:REMOTE_CONTAINERS) {
        return "devcontainer"
    }
    
    # Check if Docker is available
    try {
        $dockerVersion = docker --version 2>$null
        if ($dockerVersion) {
            # Test if Docker is actually running
            docker ps 2>&1 | Out-Null
            if ($LASTEXITCODE -eq 0) {
                return "docker"
            } else {
                Write-Warn "Docker is installed but not running. Please start Docker Desktop."
            }
        }
    } catch {
        # Docker not available
    }
    
    # Check if we're in WSL
    if (Test-Path "/proc/version" -ErrorAction SilentlyContinue) {
        $version = Get-Content "/proc/version" -ErrorAction SilentlyContinue
        if ($version -match "microsoft") {
            if (Get-Command docker.exe -ErrorAction SilentlyContinue) {
                return "wsl-docker"
            } else {
                return "wsl"
            }
        }
    }
    
    # Windows with Docker Desktop
    if ($env:OS -eq "Windows_NT") {
        try {
            docker --version | Out-Null
            if ($LASTEXITCODE -eq 0) {
                return "docker"
            }
        } catch {}
    }
    
    # Default to native
    return "native"
}

# Check for API key
function Test-ApiKey {
    if ($env:VOYAGE_API_KEY) {
        Write-Success "Voyage AI API key detected"
        return $true
    }
    
    if (Test-Path ".env") {
        $envContent = Get-Content ".env" -ErrorAction SilentlyContinue
        if ($envContent -match "VOYAGE_API_KEY") {
            Write-Info "Voyage AI API key found in .env file"
            return $true
        }
    }
    
    Write-Info "No Voyage AI API key found"
    return $false
}

# Copy .mcp.json aside, and never over an earlier copy: that may be the user's only one
function Backup-McpJson {
    $backup = ".mcp.json.backup"
    $n = 1
    $current = (Get-FileHash ".mcp.json").Hash
    while (Test-Path $backup) {
        if ((Get-FileHash $backup).Hash -eq $current) {
            Write-Info "$backup already holds the existing .mcp.json"
            return
        }
        $backup = ".mcp.json.backup.$n"
        $n++
    }
    Write-Info "Backing up existing .mcp.json to $backup"
    Copy-Item ".mcp.json" $backup
}

# Replace .mcp.json with a template
function Install-Template($name) {
    $templatePath = ".mcp.json.templates/$name"
    if (-not (Test-Path $templatePath)) {
        Write-Error "Template not found: $templatePath"
        exit 1
    }
    if (Test-Path ".mcp.json") {
        Backup-McpJson
    }
    Copy-Item $templatePath ".mcp.json" -Force
}

# Main setup function
function Set-McpJson {
    Write-Info "Detecting your environment..."
    
    $env = Get-Environment
    Write-Info "Detected environment: $env"
    
    # Map environment to template
    switch ($env) {
        "devcontainer" {
            $template = "native.json"
            Write-Info "Using native Python execution (already in container)"
        }
        "docker" {
            if (Test-ApiKey) {
                $template = "docker-standard.json"
                Write-Info "Using Docker (keyword search; passes on your Voyage key)"
            } else {
                $template = "docker-minimal.json"
                Write-Info "Using Docker minimal version (no API key)"
            }
        }
        "wsl-docker" {
            $template = "wsl-docker.json"
            Write-Info "Using Docker via WSL integration"
        }
        { $_ -in "wsl", "native" } {
            $template = "native.json"
            Write-Info "Using native Python execution"
        }
        default {
            $template = "auto-detect.json"
            Write-Warn "Unknown environment, using auto-detection"
        }
    }
    
    Install-Template $template
    Write-Success "Created .mcp.json for $env environment"
    
    # Show next steps
    Write-Host ""
    Write-Info "Next steps:"
    
    switch ($env) {
        { $_ -in "docker", "wsl-docker" } {
            Write-Host "1. Ensure Docker Desktop is running"
            Write-Host "2. The template uses the published image and has no registered repository yet,"
            Write-Host "   so searches return index_unavailable. For a ready-to-use Docker setup, run"
            Write-Host "   scripts/install-mcp-docker.ps1 in your project instead."
            Write-Host "3. Open your project in Claude Code"
        }
        { $_ -in "devcontainer", "native", "wsl" } {
            Write-Host "1. Install dependencies (if not already done):"
            Write-Host "   pip install -e ."
            Write-Host "2. Open your project in Claude Code"
        }
    }
    
    Write-Host ""
    Write-Host "This sets up keyword search. For semantic search, use native Python, set"
    Write-Host "`$env:SEMANTIC_SEARCH_ENABLED='true' and follow 'Enable Semantic Search' in README.md."
}

# Interactive mode
function Start-InteractiveSetup {
    Write-Host "MCP.json Configuration Setup"
    Write-Host "============================"
    Write-Host ""
    Write-Host "Available configurations:"
    Write-Host "1. Auto-detect (recommended)"
    Write-Host "2. Docker - Minimal (no API key needed)"
    Write-Host "3. Docker - Standard (passes on a Voyage key)"
    Write-Host "5. Native Python (also for dev containers)"
    Write-Host "6. WSL with Docker"
    Write-Host ""
    
    $choice = Read-Host "Select configuration (1, 2, 3, 5 or 6) [1]"
    if ([string]::IsNullOrEmpty($choice)) { $choice = "1" }
    
    switch ($choice) {
        "1" { Set-McpJson }
        "2" { Install-Template "docker-minimal.json" }
        "3" { Install-Template "docker-standard.json" }
        "4" {
            Write-Error "The sidecar cannot build or search an index. In a dev container, use 5."
            exit 1
        }
        "5" { Install-Template "native.json" }
        "6" { Install-Template "wsl-docker.json" }
        default { 
            Write-Error "Invalid choice"
            exit 1
        }
    }
    
    Write-Success "Configuration complete!"
}

# Main execution
if ($Interactive) {
    Start-InteractiveSetup
} else {
    Set-McpJson
}
