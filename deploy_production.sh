#!/bin/bash
# =============================================================================
# Sutawane Classes ERP - Safe Code-Only Production Update Script
# Updates code via git pull WITHOUT touching external media, backups, logs,
# PostgreSQL data, WhatsApp auth sessions, or production .env secrets.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "============================================================"
echo "  SUTAWANE CLASSES ERP - SAFE PRODUCTION CODE UPDATE"
echo "============================================================"

# 1. Verify external storage directories exist (never inside git repo)
MEDIA_DIR="${DJANGO_MEDIA_ROOT:-/home/sutawane/media}"
BACKUPS_DIR="${DJANGO_BACKUPS_DIR:-/home/sutawane/backup_zip}"
LOGS_DIR="${DJANGO_LOGS_DIR:-/home/sutawane/logs}"

mkdir -p "$MEDIA_DIR/photos" "$MEDIA_DIR/attachments" "$BACKUPS_DIR" "$LOGS_DIR"

# 2. One-time safety copy of legacy in-repo runtime files before first pull
LEGACY_DIR=""
for item in "db.sqlite3" "media" "data/backups"; do
    if [ -e "$SCRIPT_DIR/$item" ] && [ -n "$(git ls-files -- "$item" 2>/dev/null || true)" ]; then
        if [ -z "$LEGACY_DIR" ]; then
            LEGACY_DIR="$BACKUPS_DIR/legacy_inrepo_$(date +%Y%m%d_%H%M%S)"
            mkdir -p "$LEGACY_DIR"
            echo "[Safety] Preserving legacy tracked repo files into $LEGACY_DIR ..."
        fi
        cp -a "$SCRIPT_DIR/$item" "$LEGACY_DIR/" || true
    fi
done

# 3. Refuse update if tracked code files have uncommitted local edits
if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "[ABORT] Uncommitted changes exist on tracked files in $SCRIPT_DIR."
    git status --short
    echo "Resolve or stash tracked file edits first. Never run 'git clean -fd/-fdx' on production."
    exit 1
fi

# 4. Pull code-only fast-forward updates (never touches gitignored .env/.wwebjs_auth or external dirs)
echo "1. Pulling latest code from origin main..."
git pull --ff-only origin main

# 5. Activate virtualenv if present
if [ -f "$SCRIPT_DIR/venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/venv/bin/activate"
fi

export DJANGO_ENV="${DJANGO_ENV:-production}"
export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-SUTAWANE_EDUCATION.settings.production}"

# 6. Install Python dependencies, validate config, apply migrations, and collect static assets
echo "2. Syncing Python dependencies..."
pip install -r requirements.txt

echo "3. Checking Django configuration & applying database migrations..."
python manage.py check
python manage.py migrate --noinput
python manage.py createcachetable --database default || true

echo "4. Collecting compressed WhiteNoise static assets..."
python manage.py collectstatic --noinput

echo "5. Refreshing WhatsApp Node bridge packages cleanly if needed..."
if [ -d "$SCRIPT_DIR/whatsapp_bridge" ] && command -v npm >/dev/null 2>&1; then
    (cd "$SCRIPT_DIR/whatsapp_bridge" && npm ci --omit=dev) || echo "[Warn] Skipped npm ci (verify manually if package.json changed)."
fi

echo "============================================================"
echo "  Code update completed safely!"
if command -v systemctl >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    echo "Restarting sutawane services..."
    sudo systemctl restart sutawane
    sudo systemctl restart sutawane-whatsapp || true
    echo "Services restarted."
else
    echo "Run: sudo systemctl restart sutawane sutawane-whatsapp"
fi
echo "============================================================"
