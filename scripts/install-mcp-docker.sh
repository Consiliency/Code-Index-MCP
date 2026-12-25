#!/bin/bash
# MCP Index Docker Installation Script
# Detects OS, installs Docker if needed, and sets up MCP Index

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Configuration
# Canonical release image: ghcr.io/consiliency/code-index-mcp, pinned by digest.
MCP_VERSION="${MCP_VERSION:-v1.6.0}"
MCP_VARIANT="${MCP_VARIANT:-v1.6.0}"
DOCKER_REGISTRY="${DOCKER_REGISTRY:-ghcr.io}"
MCP_IMAGE="${DOCKER_REGISTRY}/consiliency/code-index-mcp"

# Functions
print_banner() {
    echo -e "${BLUE}"
    echo "╔═══════════════════════════════════════════╗"
    echo "║        MCP Index Docker Installer         ║"
    echo "║   Fast, local-first code indexing tool    ║"
    echo "╚═══════════════════════════════════════════╝"
    echo -e "${NC}"
}

print_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

print_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

detect_os() {
    if [[ "$OSTYPE" == "linux-gnu"* ]]; then
        if [ -f /etc/os-release ]; then
            . /etc/os-release
            OS=$ID
            VER=$VERSION_ID
        fi
    elif [[ "$OSTYPE" == "darwin"* ]]; then
        OS="macos"
        VER=$(sw_vers -productVersion)
    elif [[ "$OSTYPE" == "msys" ]] || [[ "$OSTYPE" == "cygwin" ]]; then
        OS="windows"
        VER="unknown"
    else
        OS="unknown"
        VER="unknown"
    fi
    
    print_info "Detected OS: $OS $VER"
}

check_docker() {
    if command -v docker &> /dev/null; then
        DOCKER_VERSION=$(docker --version | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
        print_info "Docker is installed (version $DOCKER_VERSION)"
        return 0
    else
        return 1
    fi
}

install_docker() {
    print_warn "Docker is not installed"
    
    read -p "Would you like to install Docker? (y/N): " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        print_error "Docker is required for MCP Index. Please install Docker manually."
        exit 1
    fi
    
    case $OS in
        ubuntu|debian)
            print_info "Installing Docker on $OS..."
            curl -fsSL https://get.docker.com | sudo sh
            sudo usermod -aG docker $USER
            print_warn "You need to log out and back in for Docker permissions to take effect"
            ;;
        fedora|centos|rhel)
            print_info "Installing Docker on $OS..."
            sudo dnf install -y docker
            sudo systemctl start docker
            sudo systemctl enable docker
            sudo usermod -aG docker $USER
            ;;
        macos)
            print_info "Please install Docker Desktop from:"
            echo "https://www.docker.com/products/docker-desktop/"
            exit 1
            ;;
        windows)
            print_info "Please install Docker Desktop from:"
            echo "https://www.docker.com/products/docker-desktop/"
            exit 1
            ;;
        *)
            print_error "Unsupported OS for automatic Docker installation"
            print_info "Please install Docker manually from: https://docs.docker.com/get-docker/"
            exit 1
            ;;
    esac
}

choose_variant() {
    echo
    echo "Choose MCP Index variant:"
    echo "1) v1.6.0      - Versioned release image (requires publication)"
    echo "2) local-smoke - Locally built via make release-smoke-container"
    echo "3) latest      - Latest GitHub release, pinned by digest"
    echo

    read -p "Select variant [1-3] (default: 1): " -n 1 -r
    echo

    case $REPLY in
        2)
            MCP_VARIANT="local-smoke"
            print_info "Selected: local-smoke"
            ;;
        3)
            MCP_VARIANT="latest"
            print_info "Selected: latest"
            ;;
        *)
            MCP_VARIANT="v1.6.0"
            print_info "Selected: v1.6.0"
            ;;
    esac
}

pull_image() {
    if [ "$MCP_VARIANT" = "local-smoke" ]; then
        MCP_IMAGE_REF="${MCP_IMAGE}:local-smoke"
        print_info "Using the locally built smoke image (dev option)."
        if ! docker image inspect "${MCP_IMAGE}:local-smoke" >/dev/null 2>&1; then
            print_error "Local smoke image not found. Run 'make release-smoke-container' first."
            exit 1
        fi
        return
    fi
    if [ "$MCP_VARIANT" = "latest" ]; then
        release_path="latest/download"
    elif [[ "$MCP_VARIANT" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$ ]]; then
        release_path="download/${MCP_VARIANT}"
    else
        print_error "Select a release version, latest release, or local-smoke."
        return 1
    fi
    MCP_IMAGE_REF=$(curl -fsSL --max-time 30 "https://github.com/Consiliency/Code-Index-MCP/releases/${release_path}/image-reference.txt")
    if [[ ! "$MCP_IMAGE_REF" =~ ^ghcr\.io/consiliency/code-index-mcp@sha256:[0-9a-f]{64}$ ]]; then
        print_error "Release image reference is missing or invalid; no tag fallback is permitted."
        return 1
    fi
    print_info "Pulling MCP Index image: ${MCP_IMAGE_REF}"
    docker pull "$MCP_IMAGE_REF"
}

create_launcher() {
    LAUNCHER_PATH="/usr/local/bin/mcp-index"
    
    print_info "Creating launcher script..."
    
    # Create the launcher script
    cat > /tmp/mcp-index << 'EOF'
#!/bin/bash
# MCP Index Docker Launcher

# Default settings
MCP_IMAGE_REF='@MCP_IMAGE_REF@'
WORKSPACE="${WORKSPACE:-$(pwd)}"
MCP_REGISTRY_DIR="${MCP_REGISTRY_DIR:-$WORKSPACE/.mcp-index/docker-registry}"
mkdir -p "$MCP_REGISTRY_DIR"
GIT_MOUNTS=()
if [ -d "$WORKSPACE/.git" ]; then
    git_common=$(while IFS= read -r git_variable; do unset "$git_variable"; done < <(git rev-parse --local-env-vars); git -C "$WORKSPACE" rev-parse --path-format=absolute --git-common-dir)
    GIT_MOUNTS=(-v "$git_common:/mcp-git:ro" -e MCP_GIT_COMMON_DIR=/mcp-git)
elif [ -f "$WORKSPACE/.git" ]; then
    git_common=$(while IFS= read -r git_variable; do unset "$git_variable"; done < <(git rev-parse --local-env-vars); git -C "$WORKSPACE" rev-parse --path-format=absolute --git-common-dir)
    git_dir=$(while IFS= read -r git_variable; do unset "$git_variable"; done < <(git rev-parse --local-env-vars); git -C "$WORKSPACE" rev-parse --path-format=absolute --git-dir)
    pointer="$MCP_REGISTRY_DIR/worktree-pointer.git"
    temporary_pointer=$(mktemp "$MCP_REGISTRY_DIR/worktree-pointer.XXXXXX")
    worktree_name="${git_dir##*/}"
    if [ "$git_dir" != "$git_common/worktrees/$worktree_name" ]; then
        echo "Unsupported Git worktree metadata layout" >&2
        exit 1
    fi
    printf 'gitdir: /mcp-git/worktrees/%s\n' "$worktree_name" > "$temporary_pointer"
    mv "$temporary_pointer" "$pointer"
    GIT_MOUNTS=(-v "$git_common:/mcp-git:ro" -v "$pointer:/workspace/.git:ro" -e MCP_GIT_COMMON_DIR=/mcp-git)
fi

# Handle commands
case "$1" in
    setup)
        echo "Registering workspace with MCP Index..."
        docker run -i --rm \
            --user "$(id -u):$(id -g)" \
            --workdir /workspace \
            -v "$WORKSPACE:/workspace" \
            -v "$MCP_REGISTRY_DIR:/app/.mcp" \
            "${GIT_MOUNTS[@]}" \
            -e HOME=/app/.mcp \
            -e MCP_ENVIRONMENT=development \
            -e MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json \
            -e MCP_WORKSPACE_ROOT=/workspace \
            -e MCP_ALLOWED_ROOTS=/workspace \
            "$MCP_IMAGE_REF" index-it-mcp repository register /workspace
        ;;
    upgrade)
        echo "Refreshing the pinned image. Rerun the installer to select another release."
        docker pull "$MCP_IMAGE_REF"
        ;;
    *)
        # Run MCP server with all arguments passed through
        docker run -i --rm \
            --user "$(id -u):$(id -g)" \
            --workdir /workspace \
            -v "$WORKSPACE:/workspace" \
            -v "$MCP_REGISTRY_DIR:/app/.mcp" \
            "${GIT_MOUNTS[@]}" \
            -e HOME=/app/.mcp \
            -e MCP_ENVIRONMENT=development \
            -e MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json \
            -e MCP_WORKSPACE_ROOT=/workspace \
            -e MCP_ALLOWED_ROOTS=/workspace \
            -e VOYAGE_API_KEY="${VOYAGE_API_KEY:-}" \
            -e MCP_ARTIFACT_SYNC="${MCP_ARTIFACT_SYNC:-true}" \
            "$MCP_IMAGE_REF" index-it-mcp "${@:-stdio}"
        ;;
esac
EOF
    sed -i.bak "s|@MCP_IMAGE_REF@|$MCP_IMAGE_REF|g" /tmp/mcp-index
    
    # Install the launcher
    if [ -w /usr/local/bin ]; then
        mv /tmp/mcp-index /usr/local/bin/mcp-index
        chmod +x /usr/local/bin/mcp-index
    else
        sudo mv /tmp/mcp-index /usr/local/bin/mcp-index
        sudo chmod +x /usr/local/bin/mcp-index
    fi
    
    print_info "Launcher installed at: /usr/local/bin/mcp-index"
}

setup_mcp_json() {
    print_info "Creating .mcp.json template..."
    
    cat > .mcp.json << EOF
{
  "mcpServers": {
    "code-index": {
      "command": "mcp-index",
      "args": ["stdio"]
    }
  }
}
EOF
    
    print_info "Created .mcp.json for Claude Code integration"
}

print_next_steps() {
    echo
    echo -e "${GREEN}✅ MCP Index Docker installation complete!${NC}"
    echo
    echo "Next steps:"
    echo "1. Test the installation:"
    echo "   mcp-index --version"
    echo
    echo "2. Register and index your current directory:"
    echo "   mcp-index setup"
    echo "   mcp-index repository sync"
    echo
    
    echo "3. Optional: configure semantic search:"
    echo "   export VOYAGE_API_KEY='your-key-here'"
    echo "   Get your key at: https://www.voyageai.com/"
    echo

    echo "4. For Claude Code integration:"
    echo "   - Copy .mcp.json to your project root"
    echo "   - Claude will automatically use the Docker version"
    echo
    echo "Documentation: https://github.com/Consiliency/Code-Index-MCP/blob/main/docs/DOCKER_GUIDE.md"
}

# Main installation flow
main() {
    print_banner
    detect_os
    
    # Check if Docker is installed
    if ! check_docker; then
        install_docker
    fi
    
    # Choose variant
    choose_variant
    
    # Pull the image
    pull_image
    
    # Create launcher script
    create_launcher
    
    # Create .mcp.json template
    setup_mcp_json

    # Activate committed git hooks
    if [ -d ".git" ] && [ -d "mcp-index-kit/hooks" ]; then
        git config core.hooksPath mcp-index-kit/hooks
        print_info "Git hooks activated (core.hooksPath = mcp-index-kit/hooks)"
    fi

    # Print next steps
    print_next_steps
}

# Run main function
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
