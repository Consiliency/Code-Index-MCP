#!/bin/bash
# MCP.json Setup Script - Automatically configures MCP for your environment

set -e

# Colors for output
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# Print functions
print_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Detect environment
detect_environment() {
    # Check if we're in a dev container
    if [ -f /.dockerenv ] || [ -n "$CODESPACES" ] || [ -n "$REMOTE_CONTAINERS" ]; then
        echo "devcontainer"
        return
    fi
    
    # Check if Docker is available
    if command -v docker >/dev/null 2>&1; then
        # Check if we can actually use Docker
        if docker ps >/dev/null 2>&1; then
            echo "docker"
            return
        else
            print_warn "Docker is installed but not accessible. May need sudo or Docker Desktop running."
        fi
    fi
    
    # Check if we're in WSL
    if grep -qi microsoft /proc/version 2>/dev/null; then
        if command -v docker.exe >/dev/null 2>&1; then
            echo "wsl-docker"
        else
            echo "wsl"
        fi
        return
    fi
    
    # Default to native
    echo "native"
}

# Check for API key
check_api_key() {
    if [ -n "$VOYAGE_API_KEY" ]; then
        print_success "Voyage AI API key detected"
        return 0
    elif [ -f .env ] && grep -q "VOYAGE_API_KEY" .env; then
        print_info "Voyage AI API key found in .env file"
        return 0
    else
        print_info "No Voyage AI API key found"
        return 1
    fi
}

# Copy .mcp.json aside, and never over an earlier copy: that may be the user's only one
backup_mcp_json() {
    local backup=.mcp.json.backup n=1
    while [ -e "$backup" ]; do
        if cmp -s .mcp.json "$backup"; then
            print_info "$backup already holds the existing .mcp.json"
            return
        fi
        backup=".mcp.json.backup.$n"
        n=$((n + 1))
    done
    print_info "Backing up existing .mcp.json to $backup"
    cp .mcp.json "$backup"
}

# Replace .mcp.json with a template
install_template() {
    if [ ! -f ".mcp.json.templates/$1" ]; then
        print_error "Template not found: .mcp.json.templates/$1"
        exit 1
    fi
    if [ -f .mcp.json ]; then
        backup_mcp_json
    fi
    cp ".mcp.json.templates/$1" .mcp.json
}

# Main setup function
setup_mcp_json() {
    print_info "Detecting your environment..."
    
    ENV=$(detect_environment)
    print_info "Detected environment: $ENV"
    
    # Map environment to template
    case $ENV in
        devcontainer)
            TEMPLATE="native.json"
            print_info "Using native Python execution (already in container)"
            ;;
        docker)
            if check_api_key; then
                TEMPLATE="docker-standard.json"
                print_info "Using Docker (keyword search; passes on your Voyage key)"
            else
                TEMPLATE="docker-minimal.json"
                print_info "Using Docker minimal version (no API key)"
            fi
            ;;
        wsl-docker)
            TEMPLATE="wsl-docker.json"
            print_info "Using Docker via WSL integration"
            ;;
        wsl|native)
            TEMPLATE="native.json"
            print_info "Using native Python execution"
            ;;
        *)
            TEMPLATE="auto-detect.json"
            print_warn "Unknown environment, using auto-detection"
            ;;
    esac
    
    install_template "$TEMPLATE"
    print_success "Created .mcp.json for $ENV environment"
    
    # Show next steps
    echo
    print_info "Next steps:"
    
    case $ENV in
        docker|wsl-docker)
            echo "1. Ensure Docker Desktop is running"
            echo "2. The template uses the published image and has no registered repository yet,"
            echo "   so searches return index_unavailable. For a ready-to-use Docker setup, run"
            echo "   scripts/install-mcp-docker.sh in your project instead."
            echo "3. Open your project in Claude Code"
            ;;
        devcontainer|native|wsl)
            echo "1. Install dependencies (if not already done):"
            echo "   pip install -e ."
            echo "2. Open your project in Claude Code"
            ;;
    esac
    
    echo
    echo "This sets up keyword search. For semantic search, use native Python, export"
    echo "SEMANTIC_SEARCH_ENABLED=true and follow \"Enable Semantic Search\" in README.md."
}

# Interactive mode
interactive_setup() {
    echo "MCP.json Configuration Setup"
    echo "============================"
    echo
    echo "Available configurations:"
    echo "1. Auto-detect (recommended)"
    echo "2. Docker - Minimal (no API key needed)"
    echo "3. Docker - Standard (passes on a Voyage key)"
    echo "5. Native Python (also for dev containers)"
    echo "6. WSL with Docker"
    echo
    
    read -p "Select configuration (1, 2, 3, 5 or 6) [1]: " choice
    choice=${choice:-1}
    
    case $choice in
        1) setup_mcp_json ;;
        2) install_template docker-minimal.json ;;
        3) install_template docker-standard.json ;;
        4) print_error "The sidecar cannot build or search an index. In a dev container, use 5."; exit 1 ;;
        5) install_template native.json ;;
        6) install_template wsl-docker.json ;;
        *) print_error "Invalid choice"; exit 1 ;;
    esac
    
    print_success "Configuration complete!"
}

# Main execution
if [ "$1" = "--interactive" ] || [ "$1" = "-i" ]; then
    interactive_setup
else
    setup_mcp_json
fi
