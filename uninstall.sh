#!/usr/bin/env bash
# ═════════════════════════════════════════════════════════════════════════════
#  ZenSynora (MyClaw) — Universal Uninstall Script
#  Version: 2.1.0  (matches install.sh 2.1.0 — covers Sprints 1–12:
#                   marketplace, vector store, prompt registry, cost
#                   dashboard, plugins, hub, audit logs, tenancy)
#
#  Usage:
#    chmod +x uninstall.sh && ./uninstall.sh
#
#  Options:
#    --yes, -y              Non-interactive mode (assume yes to all prompts)
#    --docker-only          Only remove Docker resources (skip traditional cleanup)
#    --traditional-only     Only remove traditional resources (skip Docker cleanup)
#    --remove-images        Also remove Docker images (default: keep images)
#    --remove-volumes       Also remove Docker volumes and data (default: keep volumes)
#    --remove-networks      Also remove Docker networks (default: keep networks)
#    --keep-data            Preserve user data directories (~/.myclaw)
#    --keep-config          Preserve config but remove other data
#    --purge                With --yes: also delete ~/.myclaw and update backups
#                           (v0.7.0: --yes alone no longer deletes your data)
#    --dry-run              Show what would be done without doing it
#    --help, -h             Show this help message
#
#  Environment Variables:
#    ZENSYNORA_UNINSTALL_MODE=docker|traditional|all   Override cleanup scope
# ═════════════════════════════════════════════════════════════════════════════

set -euo pipefail

# ─────────────────────────────────────────────────────────────────────────────
# CLI Argument Parsing
# ─────────────────────────────────────────────────────────────────────────────
INTERACTIVE=true
DOCKER_ONLY=false
TRADITIONAL_ONLY=false
REMOVE_IMAGES=false
REMOVE_VOLUMES=false
REMOVE_NETWORKS=false
KEEP_DATA=false
KEEP_CONFIG=false
PURGE=false
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case $1 in
        -y|--yes)
            INTERACTIVE=false
            shift
            ;;
        --docker-only)
            DOCKER_ONLY=true
            shift
            ;;
        --traditional-only)
            TRADITIONAL_ONLY=true
            shift
            ;;
        --remove-images)
            REMOVE_IMAGES=true
            shift
            ;;
        --remove-volumes)
            REMOVE_VOLUMES=true
            shift
            ;;
        --remove-networks)
            REMOVE_NETWORKS=true
            shift
            ;;
        --keep-data)
            KEEP_DATA=true
            shift
            ;;
        --keep-config)
            KEEP_CONFIG=true
            shift
            ;;
        --purge)
            PURGE=true
            shift
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        -h|--help)
            echo "Usage: $0 [OPTIONS]"
            echo ""
            echo "Scope:"
            echo "  --docker-only          Only remove Docker resources"
            echo "  --traditional-only     Only remove traditional (venv/system) resources"
            echo ""
            echo "Docker Options:"
            echo "  --remove-images        Also remove Docker images"
            echo "  --remove-volumes       Also remove Docker volumes (DELETES ALL DATA)"
            echo "  --remove-networks      Also remove Docker networks"
            echo ""
            echo "Traditional Options:"
            echo "  --keep-data            Preserve ~/.myclaw data directory"
            echo "  --keep-config          Preserve config but remove other data"
            echo "  --purge                With --yes: also delete ~/.myclaw data and update backups"
            echo ""
            echo "General:"
            echo "  --yes, -y              Non-interactive mode"
            echo "  --dry-run              Show what would be done without doing it"
            echo "  --help, -h             Show this help message"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            echo "Use --help for usage information"
            exit 1
            ;;
    esac
done

# ─────────────────────────────────────────────────────────────────────────────
# Logging & Utility Functions
# ─────────────────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; DIM='\033[2m'; RESET='\033[0m'

info()    { echo -e "${CYAN}  [INFO]${RESET}  $*"; }
success() { echo -e "${GREEN}  [ OK ]${RESET}  $*"; }
warn()    { echo -e "${YELLOW}  [WARN]${RESET}  $*"; }
skip()    { echo -e "${DIM}  [SKIP]  $*${RESET}"; }
error()   { echo -e "${RED}  [ERR ]${RESET}  $*" >&2; }
header()  { echo -e "\n${BOLD}── $* ──────────────────────────────────────────${RESET}"; }
dry_run() { echo -e "${DIM}  [DRY]   $*${RESET}"; }

run() {
    if [[ "$DRY_RUN" == "true" ]]; then
        dry_run "$*"
    else
        "$@"
    fi
}

prompt_yes() {
    if [[ "$INTERACTIVE" == "false" ]]; then
        return 0
    fi
    read -rp "$1 [y/N]: " response
    case "$response" in
        [yY]|[yY][eE][sS]) return 0 ;;
        *) return 1 ;;
    esac
}

# Prompts that delete the user's own data (memory, knowledge, settings,
# backups). Fixed 2026-10-13 (v0.7.0): `--yes` used to answer these with "yes"
# too, so an unattended uninstall wiped ~/.myclaw. Without a terminal they now
# need an explicit --purge.
confirm_data_removal() {
    if [[ "$INTERACTIVE" == "false" ]]; then
        [[ "$PURGE" == "true" ]]
        return
    fi
    prompt_yes "$1"
}

# ─────────────────────────────────────────────────────────────────────────────
# Environment Detection
# ─────────────────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Relative paths below (webui/, __pycache__ sweep) must refer to the project,
# not to wherever the user happened to run this script from. (Fixed 0.7.0.)
cd "$SCRIPT_DIR"
DOCKER_AVAILABLE=false
DOCKER_COMPOSE_CMD=""

if command -v docker >/dev/null 2>&1; then
    if docker info >/dev/null 2>&1; then
        DOCKER_AVAILABLE=true
    fi
fi

if [[ "$DOCKER_AVAILABLE" == "true" ]]; then
    if docker compose version >/dev/null 2>&1; then
        DOCKER_COMPOSE_CMD="docker compose"
    elif command -v docker-compose >/dev/null 2>&1; then
        DOCKER_COMPOSE_CMD="docker-compose"
    fi
fi

# Respect environment variable override
if [[ -n "${ZENSYNORA_UNINSTALL_MODE:-}" ]]; then
    case "$ZENSYNORA_UNINSTALL_MODE" in
        docker) DOCKER_ONLY=true; TRADITIONAL_ONLY=false ;;
        traditional) TRADITIONAL_ONLY=true; DOCKER_ONLY=false ;;
        all) DOCKER_ONLY=false; TRADITIONAL_ONLY=false ;;
    esac
fi

# Banner
echo -e "${BOLD}"
echo "  🦞  ZenSynora — Uninstaller"
echo "  ═══════════════════════════════════════════════════"
echo -e "  Docker available:  ${DOCKER_AVAILABLE}"
echo -e "  Docker-only:       ${DOCKER_ONLY}"
echo -e "  Traditional-only:  ${TRADITIONAL_ONLY}"
echo -e "  Dry-run:           ${DRY_RUN}"
echo -e "${RESET}"

# ═════════════════════════════════════════════════════════════════════════════
# DOCKER CLEANUP
# ═════════════════════════════════════════════════════════════════════════════

if [[ "$TRADITIONAL_ONLY" == "false" ]]; then
    header "Docker Resource Cleanup"

    # Gather state
    DOCKER_CONTAINERS=""
    DOCKER_IMAGES=""
    DOCKER_VOLUMES=""
    DOCKER_NETWORKS=""

    if [[ "$DOCKER_AVAILABLE" == "true" ]]; then
        DOCKER_CONTAINERS=$(docker ps -a --filter "name=zensynora" --format '{{.Names}}' 2>/dev/null || true)
        DOCKER_IMAGES=$(docker images --filter "reference=zensynora*" --format '{{.Repository}}:{{.Tag}}' 2>/dev/null || true)
        DOCKER_VOLUMES=$(docker volume ls --filter "name=zensynora" --format '{{.Name}}' 2>/dev/null || true)
        DOCKER_NETWORKS=$(docker network ls --filter "name=zensynora-net" --format '{{.Name}}' 2>/dev/null || true)
    fi

    HAS_DOCKER_RESOURCES=false
    [[ -n "$DOCKER_CONTAINERS" ]] && HAS_DOCKER_RESOURCES=true
    [[ -n "$DOCKER_IMAGES" ]] && HAS_DOCKER_RESOURCES=true
    [[ -n "$DOCKER_VOLUMES" ]] && HAS_DOCKER_RESOURCES=true
    [[ -n "$DOCKER_NETWORKS" ]] && HAS_DOCKER_RESOURCES=true

    if [[ "$HAS_DOCKER_RESOURCES" == "false" ]]; then
        skip "No ZenSynora Docker resources found."
    else
        # ── 1. Stop & Remove Containers ───────────────────────────────────────
        if [[ -n "$DOCKER_CONTAINERS" ]]; then
            header "1. Stopping & removing containers"
            echo "$DOCKER_CONTAINERS" | while read -r container; do
                if [[ -n "$container" ]]; then
                    info "Stopping container: $container"
                    run docker stop "$container" >/dev/null 2>&1 || true
                    info "Removing container: $container"
                    run docker rm "$container" >/dev/null 2>&1 || true
                fi
            done
            success "Containers removed."
        fi

        # ── 2. Remove Images ──────────────────────────────────────────────────
        if [[ "$REMOVE_IMAGES" == "true" && -n "$DOCKER_IMAGES" ]]; then
            header "2. Removing Docker images"
            if prompt_yes "  Remove ZenSynora Docker images? This will require re-downloading on reinstall."; then
                echo "$DOCKER_IMAGES" | while read -r image; do
                    if [[ -n "$image" ]]; then
                        info "Removing image: $image"
                        run docker rmi "$image" >/dev/null 2>&1 || warn "Could not remove image: $image"
                    fi
                done
                success "Images removed."
            fi
        elif [[ -n "$DOCKER_IMAGES" ]]; then
            skip "Docker images kept (use --remove-images to delete them)"
        fi

        # ── 3. Remove Volumes ─────────────────────────────────────────────────
        if [[ "$REMOVE_VOLUMES" == "true" && -n "$DOCKER_VOLUMES" ]]; then
            header "3. Removing Docker volumes"
            warn "⚠️  This will DELETE ALL persistent data (config, memory DB, knowledge base)!"
            if prompt_yes "  Permanently delete ZenSynora Docker volumes?"; then
                echo "$DOCKER_VOLUMES" | while read -r volume; do
                    if [[ -n "$volume" ]]; then
                        info "Removing volume: $volume"
                        run docker volume rm "$volume" >/dev/null 2>&1 || warn "Could not remove volume: $volume"
                    fi
                done
                success "Volumes removed."
            fi
        elif [[ -n "$DOCKER_VOLUMES" ]]; then
            skip "Docker volumes kept (use --remove-volumes to delete them)"
        fi

        # ── 4. Remove Networks ────────────────────────────────────────────────
        if [[ "$REMOVE_NETWORKS" == "true" && -n "$DOCKER_NETWORKS" ]]; then
            header "4. Removing Docker networks"
            if prompt_yes "  Remove ZenSynora Docker network?"; then
                echo "$DOCKER_NETWORKS" | while read -r net; do
                    if [[ -n "$net" ]]; then
                        info "Removing network: $net"
                        run docker network rm "$net" >/dev/null 2>&1 || warn "Could not remove network: $net"
                    fi
                done
                success "Networks removed."
            fi
        elif [[ -n "$DOCKER_NETWORKS" ]]; then
            skip "Docker networks kept (use --remove-networks to delete them)"
        fi

        # ── 5. Compose Down (catch-all) ───────────────────────────────────────
        if [[ -n "$DOCKER_COMPOSE_CMD" && -f "$SCRIPT_DIR/docker-compose.yml" ]]; then
            header "5. Docker Compose cleanup"
            info "Running compose down to ensure clean state..."
            if [[ "$DRY_RUN" == "false" ]]; then
                $DOCKER_COMPOSE_CMD -f "$SCRIPT_DIR/docker-compose.yml" down --remove-orphans >/dev/null 2>&1 || true
            else
                dry_run "$DOCKER_COMPOSE_CMD -f $SCRIPT_DIR/docker-compose.yml down --remove-orphans"
            fi
            success "Compose resources cleaned up."
        fi
    fi
fi

# ═════════════════════════════════════════════════════════════════════════════
# TRADITIONAL CLEANUP
# ═════════════════════════════════════════════════════════════════════════════

if [[ "$DOCKER_ONLY" == "false" ]]; then
    header "Traditional Resource Cleanup"

    # ── 1. STOP ALL PROCESSES ────────────────────────────────────────────────
    header "1. Stopping active processes"

    # Stop systemd if exists
    if command -v systemctl >/dev/null 2>&1; then
        if systemctl is-active --quiet myclaw 2>/dev/null; then
            info "Stopping systemd service..."
            run sudo systemctl stop myclaw && run sudo systemctl disable myclaw
        fi
        if systemctl is-active --quiet zensynora 2>/dev/null; then
            info "Stopping systemd service (zensynora)..."
            run sudo systemctl stop zensynora && run sudo systemctl disable zensynora
        fi
    fi

    # Kill ZenSynora CLI processes only. The old pattern "python.*cli\.py"
    # also matched unrelated programs of other projects. (Fixed 0.7.0.)
    ZS_PATTERN="myclaw\.cli|zensynora (agent|gateway|webui|mcp-server)|${SCRIPT_DIR}/cli\.py"
    if pgrep -f "$ZS_PATTERN" >/dev/null 2>&1; then
        info "Terminating ZenSynora CLI processes..."
        run pkill -f "$ZS_PATTERN" || true
    fi

    # Kill Uvicorn (Web UI backend)
    if pgrep -f "uvicorn.*myclaw\.web\.api:app" >/dev/null 2>&1; then
        info "Terminating Web UI backend (uvicorn)..."
        run pkill -f "uvicorn.*myclaw\.web\.api:app" || true
    fi

    # Kill Node (Web UI frontend dev server)
    if pgrep -f "node.*${SCRIPT_DIR}/webui" >/dev/null 2>&1; then
        info "Terminating Web UI frontend (node)..."
        run pkill -f "node.*${SCRIPT_DIR}/webui" || true
    fi

    success "Processes stopped."

    # ── 1.5 MANAGED RELEASES (installed/updated by update.sh) ────────────────
    BASE_DIR="$(dirname "$SCRIPT_DIR")"
    if [[ "$(basename "$BASE_DIR")" == "releases" ]]; then BASE_DIR="$(dirname "$BASE_DIR")"; fi
    if [[ -d "$BASE_DIR/releases" ]]; then
        header "1.5 Managed releases & update backups"
        info "Found $BASE_DIR/releases (older versions) and $BASE_DIR/backups (settings backups)."
        if [[ "$KEEP_DATA" == "false" && "$KEEP_CONFIG" == "false" ]] \
            && confirm_data_removal "  Remove old releases and update logs (releases can contain configuration and data)?"; then
            CURRENT_RELEASE="$(cd -P "$SCRIPT_DIR" && pwd)"
            for d in "$BASE_DIR/releases"/*; do
                [[ -d "$d" ]] || continue
                [[ "$(cd -P "$d" && pwd)" == "$CURRENT_RELEASE" ]] && continue
                run rm -rf "$d"
            done
            run rm -rf "$BASE_DIR/logs" "$BASE_DIR/updater-state.json"
            success "Old releases and update logs removed."
        fi
        if [[ "$KEEP_DATA" == "false" && "$KEEP_CONFIG" == "false" && -d "$BASE_DIR/backups" ]] \
            && confirm_data_removal "  Remove update backups (copies of your settings)?"; then
            run rm -rf "$BASE_DIR/backups"
            success "Update backups removed."
        fi
    fi

    # ── 2. VIRTUAL ENVIRONMENT ───────────────────────────────────────────────
    header "2. Removing virtual environment"
    # Use the script directory, not the CWD: running from ~ must never remove ~/venv.
    VENV_DIR="$SCRIPT_DIR/venv"
    if [[ -d "$VENV_DIR" ]]; then
        run rm -rf "$VENV_DIR"
        success "venv removed."
    else
        skip "No venv directory found."
    fi

    # ── 3. USER DATA CLEANUP ─────────────────────────────────────────────────
    header "3. Cleaning user data"
    MYCLAW_DIR="$HOME/.myclaw"

    if [[ -d "$MYCLAW_DIR" ]]; then
        if [[ "$KEEP_DATA" == "true" ]]; then
            info "Keeping user data as requested (--keep-data)."
        elif [[ "$KEEP_CONFIG" == "true" ]]; then
            info "Removing data but keeping config..."
            run rm -rf "$MYCLAW_DIR/workspace" \
                       "$MYCLAW_DIR/knowledge" \
                       "$MYCLAW_DIR/memory.db" \
                       "$MYCLAW_DIR/task_logs" \
                       "$MYCLAW_DIR/mcp" \
                       "$MYCLAW_DIR/TOOLBOX" \
                       "$MYCLAW_DIR/backups" \
                       "$MYCLAW_DIR/skills" \
                       "$MYCLAW_DIR/benchmarks" \
                       "$MYCLAW_DIR/newtech" \
                       "$MYCLAW_DIR/semantic_cache" \
                       "$MYCLAW_DIR/sandbox" \
                       "$MYCLAW_DIR/audit" \
                       "$MYCLAW_DIR/medic" \
                       "$MYCLAW_DIR/logs"
            # ── Sprint 3-9 additions ──────────────────────────────────────
            # New persistent artifacts that didn't exist before the recent
            # sprints. The cost-tracking DB is data, not config; same for
            # the per-user memory shards (memory_<user>.db). The plugins
            # install dir holds downloaded artifacts — re-fetchable.
            run rm -f  "$MYCLAW_DIR/cost_tracking.db"      # Sprint 3 cost tracker
            run rm -f  "$MYCLAW_DIR/vectors.db"            # Sprint 4 default vector store
            run rm -f  "$MYCLAW_DIR/prompts.jsonl"         # Sprint 3 prompt registry
            run rm -f  "$MYCLAW_DIR/knowledge_gaps.jsonl"  # Sprint 1+ KB gap log
            run rm -f  "$MYCLAW_DIR/scheduler_jobs.jsonl"  # Sprint X scheduler
            run rm -f  "$MYCLAW_DIR/"memory_*.db           # Sprint 11: per-tenant memory shards
            run rm -rf "$MYCLAW_DIR/plugins"               # Sprint 9 marketplace install dir
            run rm -rf "$MYCLAW_DIR/hub"                   # Sprint 9 local hub registry
            # v0.7.1: chat channels, jobs, per-user knowledge indexes, usage meter
            run rm -f  "$MYCLAW_DIR/chat.db" "$MYCLAW_DIR/jobs.db" "$MYCLAW_DIR/metering.db"
            run rm -f  "$MYCLAW_DIR/"knowledge_*.db
            run rm -f  "$MYCLAW_DIR/"knowledge-usage.db*      # 2026-10-27: knowledge usage log
            success "Data cleared, config preserved."
        else
            if confirm_data_removal "  Remove all MyClaw data in $MYCLAW_DIR?"; then
                run rm -rf "$MYCLAW_DIR"
                success "Data directory cleared."
            else
                skip "User data kept."
            fi
        fi
    else
        skip "No ~/.myclaw directory found."
    fi

    # ── 3.4 Backups made from the Web UI / `zensynora backup` (v0.7.1) ───────
    # They live outside ~/.myclaw (default ~/.myclaw-backups) so that removing
    # the data folder never deletes them; they are only removed on request.
    BACKUP_DIR="$HOME/.myclaw-backups"
    if [[ -d "$BACKUP_DIR" ]]; then
        header "3.4 Backups"
        if [[ "$KEEP_DATA" == "false" ]] && confirm_data_removal "  Also delete your backups in $BACKUP_DIR?"; then
            run rm -rf "$BACKUP_DIR"
            success "Backups removed."
        else
            skip "Backups kept in $BACKUP_DIR"
        fi
    fi

    # ── 3.5 Scheduler persistence cleanup ────────────────────────────────────
    SCHEDULER_PERSIST="$MYCLAW_DIR/scheduler_jobs.jsonl"
    if [[ "$KEEP_DATA" == "false" && -f "$SCHEDULER_PERSIST" ]] \
        && confirm_data_removal "  Remove scheduler persistence ($SCHEDULER_PERSIST)?"; then
        header "3.5 Scheduler persistence"
        run rm -f "$SCHEDULER_PERSIST"
        success "Scheduler persistence file removed."
    fi

    # ── 3.6 Marketplace install artifacts (Sprint 9) ─────────────────────────
    # Downloaded plugin payloads under ~/.myclaw/plugins/installed/. Safe
    # to remove on uninstall; reinstall will re-fetch from the configured
    # source (OpenClaw / GitHub releases / local hub).
    if [[ -d "$MYCLAW_DIR/plugins" ]]; then
        header "3.6 Plugin marketplace artifacts"
        if [[ "$KEEP_DATA" == "false" ]] && confirm_data_removal "  Remove downloaded plugin artifacts ($MYCLAW_DIR/plugins)?"; then
            run rm -rf "$MYCLAW_DIR/plugins"
            success "Plugin install directory removed."
        else
            skip "Plugin artifacts kept."
        fi
    fi

    # ── 3.7 Per-tenant memory shards (Sprint 11) ─────────────────────────────
    # Multi-tenancy creates one memory_<user>.db per UserContext; the
    # original memory.db cleanup above only catches the legacy single-user
    # path. Glob explicitly so we don't miss them.
    if compgen -G "$MYCLAW_DIR/memory_*.db" > /dev/null; then
        header "3.7 Per-tenant memory shards"
        if [[ "$KEEP_DATA" == "false" ]] && confirm_data_removal "  Remove all per-tenant memory_*.db shards?"; then
            run rm -f "$MYCLAW_DIR"/memory_*.db
            success "Per-tenant memory shards removed."
        else
            skip "Per-tenant memory shards kept."
        fi
    fi

    # ── 3.8 Cost-tracking DB (Sprint 3) ──────────────────────────────────────
    if [[ -f "$MYCLAW_DIR/cost_tracking.db" ]]; then
        header "3.8 Cost-tracking database"
        if [[ "$KEEP_DATA" == "false" ]] && confirm_data_removal "  Remove cost_tracking.db (Sprint 3 dashboard data)?"; then
            run rm -f "$MYCLAW_DIR/cost_tracking.db"
            success "Cost-tracking DB removed."
        fi
    fi

    # ── 3.9 Vector store + prompt registry (Sprints 3, 4) ────────────────────
    for f in vectors.db prompts.jsonl knowledge_gaps.jsonl; do
        if [[ "$KEEP_DATA" == "false" && -f "$MYCLAW_DIR/$f" ]] \
            && confirm_data_removal "  Remove $MYCLAW_DIR/$f?"; then
            run rm -f "$MYCLAW_DIR/$f"
            info "Removed $f"
        fi
    done

    # ── 4. WEB UI ARTIFACTS ──────────────────────────────────────────────────
    header "4. Cleaning Web UI artifacts"
    if [[ -d "webui" ]]; then
        if prompt_yes "  Remove node_modules and builds in webui/?"; then
            run rm -rf "webui/node_modules" "webui/dist"
            success "Web UI artifacts removed."
        fi
    else
        skip "No webui/ directory found."
    fi

    # ZenSynora's own Node.js 22 (install.sh / the updater put it in the
    # program folder when no usable node/npm was found — 2026-10-21). Only
    # these folders are removed; a system Node.js is never touched.
    ZS_BASE="${ZENSYNORA_HOME:-$HOME/.local/share/zensynora}"
    if [[ "$(basename "$(dirname "$SCRIPT_DIR")")" == "releases" ]]; then
        ZS_BASE="$(dirname "$(dirname "$SCRIPT_DIR")")"
    fi
    shopt -s nullglob
    ZS_NODE=("$ZS_BASE"/node-v*-*)
    shopt -u nullglob
    if [[ -L "$ZS_BASE/node" || -n "${ZS_NODE[*]-}" ]]; then
        info "Found ZenSynora's own Node.js in $ZS_BASE."
        if prompt_yes "  Remove it? (Only ZenSynora uses it; a system Node.js stays.)"; then
            run rm -rf "$ZS_BASE/node" ${ZS_NODE[@]+"${ZS_NODE[@]}"}
            success "ZenSynora's Node.js removed."
        fi
    fi

    # ── 5. SYSTEM CLEANUP ────────────────────────────────────────────────────
    header "5. System cleanup"

    # Remove systemd service files
    for svc in myclaw zensynora; do
        SERVICE_FILE="/etc/systemd/system/${svc}.service"
        if [[ -f "$SERVICE_FILE" ]]; then
            info "Removing systemd service: $svc"
            run sudo rm -f "$SERVICE_FILE"
            run sudo systemctl daemon-reload >/dev/null 2>&1 || true
            success "Service $svc removed."
        fi
    done

    # Clear Python caches
    info "Clearing Python cache files..."
    run find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
    run find . -type f -name "*.pyc" -delete 2>/dev/null || true
    run find . -type f -name "*.pyo" -delete 2>/dev/null || true
    success "Python caches cleared."

    # ── 6. LOCAL DATA BIND MOUNT (if created by install.sh) ──────────────────
    if [[ -d "$SCRIPT_DIR/data" ]]; then
        header "6. Local data bind mount"
        if [[ "$KEEP_DATA" == "false" ]] && confirm_data_removal "  Remove local data directory ($SCRIPT_DIR/data)?"; then
            run rm -rf "$SCRIPT_DIR/data"
            success "Local data directory removed."
        fi
    fi
fi

# ── DONE ─────────────────────────────────────────────────────────────────────
# ── Program files of a managed install (~/.local/share/zensynora) ───────────
# Added 0.7.0: installs made by install-online.sh / update.sh live in one base
# folder (source -> releases/<version>). Offer to remove it completely; this
# runs last because this script itself lives inside that folder.
if [[ "$DOCKER_ONLY" == "false" && "$DRY_RUN" == "false" ]]; then
    MANAGED_BASE="$(dirname "$SCRIPT_DIR")"
    [[ "$(basename "$MANAGED_BASE")" == "releases" ]] && MANAGED_BASE="$(dirname "$MANAGED_BASE")"
    if [[ -d "$MANAGED_BASE/releases" || -L "$MANAGED_BASE/source" ]]; then
        header "Program files"
        if [[ "$KEEP_DATA" == "false" && "$KEEP_CONFIG" == "false" ]] \
            && confirm_data_removal "  Delete the ZenSynora program folder $MANAGED_BASE (code, venvs, update backups)?"; then
            cd /
            rm -rf -- "$MANAGED_BASE"
            success "Removed $MANAGED_BASE"
        else
            skip "Program files kept in $MANAGED_BASE"
        fi
    fi
fi

header "⚠️  ZenSynora Uninstallation Complete"

if [[ "$DRY_RUN" == "true" ]]; then
    info "This was a dry run. No actual changes were made."
fi

if [[ "$DOCKER_AVAILABLE" == "true" && "$REMOVE_VOLUMES" == "false" && "$TRADITIONAL_ONLY" == "false" ]]; then
    echo ""
    info "Docker volumes were preserved. To completely erase all data:"
    echo "  ./uninstall.sh --remove-volumes"
fi

if [[ "$KEEP_DATA" == "true" && "$DOCKER_ONLY" == "false" ]]; then
    echo ""
    info "User data was preserved in ~/.myclaw"
fi
