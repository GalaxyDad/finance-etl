#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SUBCOMMAND="${1:-}"
if [ -z "$SUBCOMMAND" ]; then
    echo "Usage: ./scripts/macos_app.sh <install|uninstall|status> [--dest <dir>]" >&2
    exit 2
fi
shift

DEST_DIR="$HOME/Applications"
while [ $# -gt 0 ]; do
    case "$1" in
        --dest)
            DEST_DIR="${2:?--dest requires a directory path}"
            shift 2
            ;;
        -h|--help)
            echo "Usage: ./scripts/macos_app.sh <install|uninstall|status> [--dest <dir>]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

BUNDLE_NAME="Finance ETL.app"
BUNDLE_PATH="$DEST_DIR/$BUNDLE_NAME"

case "$SUBCOMMAND" in
    install)
        mkdir -p "$BUNDLE_PATH/Contents/MacOS" "$BUNDLE_PATH/Contents/Resources"

        cat > "$BUNDLE_PATH/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>Finance ETL</string>
    <key>CFBundleDisplayName</key>
    <string>Finance ETL</string>
    <key>CFBundleIdentifier</key>
    <string>local.finance-etl.ui</string>
    <key>CFBundleVersion</key>
    <string>1.0.0</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0.0</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleExecutable</key>
    <string>finance-etl-launcher</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
PLIST

        LAUNCHER_PATH="$BUNDLE_PATH/Contents/MacOS/finance-etl-launcher"
        cat > "$LAUNCHER_PATH" <<LAUNCHER
#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
REPO_ROOT="$REPO_ROOT"

ARGS=()
if [ "\${FINANCE_ETL_NO_OPEN:-0}" = "1" ]; then
    ARGS+=(--no-open)
fi
if [ -n "\${FINANCE_ETL_REPO_ROOT:-}" ]; then
    ARGS+=(--repo-root "\$FINANCE_ETL_REPO_ROOT")
fi
if [ -n "\${FINANCE_ETL_IDLE_TIMEOUT:-}" ]; then
    ARGS+=(--idle-timeout "\$FINANCE_ETL_IDLE_TIMEOUT")
fi

set +e
OUTPUT="\$("\$REPO_ROOT/ui.sh" "\${ARGS[@]}" 2>&1)"
STATUS=\$?
set -e

if [ "\$STATUS" -ne 0 ]; then
    if [ "\${FINANCE_ETL_HEADLESS:-0}" != "1" ] && [ -x /usr/bin/osascript ]; then
        /usr/bin/osascript - "\$OUTPUT" <<'OSA' >/dev/null 2>&1 || true
on run argv
    display alert "Finance ETL" message (item 1 of argv) as critical
end run
OSA
    fi
    echo "\$OUTPUT" >&2
    exit "\$STATUS"
fi
LAUNCHER
        chmod 755 "$LAUNCHER_PATH"
        echo "Installed $BUNDLE_PATH"
        ;;

    uninstall)
        STOP_ARGS=(--stop)
        if [ -n "${FINANCE_ETL_REPO_ROOT:-}" ]; then
            STOP_ARGS+=(--repo-root "$FINANCE_ETL_REPO_ROOT")
        fi
        "$REPO_ROOT/ui.sh" "${STOP_ARGS[@]}" || true

        case "$BUNDLE_PATH" in
            */"Finance ETL.app")
                ;;
            *)
                echo "Refusing to remove unexpected bundle path: $BUNDLE_PATH" >&2
                exit 1
                ;;
        esac

        if [ -L "$BUNDLE_PATH" ]; then
            echo "Refusing to remove symlinked bundle path: $BUNDLE_PATH" >&2
            exit 1
        fi

        if [ -d "$BUNDLE_PATH" ]; then
            rm -rf "$BUNDLE_PATH"
            echo "Removed $BUNDLE_PATH"
        else
            echo "$BUNDLE_PATH is not installed."
        fi
        ;;

    status)
        if [ -d "$BUNDLE_PATH" ]; then
            echo "App bundle installed: $BUNDLE_PATH"
        else
            echo "App bundle not installed: $BUNDLE_PATH"
        fi
        STATUS_ARGS=(--status)
        if [ -n "${FINANCE_ETL_REPO_ROOT:-}" ]; then
            STATUS_ARGS+=(--repo-root "$FINANCE_ETL_REPO_ROOT")
        fi
        "$REPO_ROOT/ui.sh" "${STATUS_ARGS[@]}" || true
        ;;

    *)
        echo "Unknown subcommand: $SUBCOMMAND (expected install, uninstall, or status)" >&2
        exit 2
        ;;
esac
