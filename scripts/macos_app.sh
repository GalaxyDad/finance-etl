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
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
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
OUTPUT="\$("\$REPO_ROOT/ui.sh" \${ARGS[@]+"\${ARGS[@]}"} 2>&1)"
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

        PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"
        ICON_TMP="$(mktemp -d)"
        trap 'rm -rf "$ICON_TMP"' EXIT
        BASE_PNG="$ICON_TMP/base_1024.png"
        ICONSET_DIR="$ICON_TMP/AppIcon.iconset"
        mkdir -p "$ICONSET_DIR"

        "$PYTHON_BIN" - "$BASE_PNG" <<'PY'
import math
import struct
import sys
import zlib

W = H = 1024
OUT = sys.argv[1]

# Rounded square bounds (macOS icon proportions)
PAD = 96
LEFT, TOP, RIGHT, BOTTOM = PAD, PAD, W - PAD - 1, H - PAD - 1
R = 184
INNER_R = R - 8

# Three ascending emerald bars inside the slate card
BARS = [
    (256, 540, 384, 756, (5, 150, 105)),    # emerald-600
    (448, 412, 576, 756, (16, 185, 129)),   # emerald-500
    (640, 272, 768, 756, (52, 211, 153)),   # emerald-400
]
BAR_R = 26

# Subtle slate baseline under bars
BASE_Y1, BASE_Y2 = 778, 796
BASE_X1, BASE_X2 = 236, 788

# Upward trend line segments (x1, y1, x2, y2) with bright mint-white stroke
TREND_SEGS = [
    (276, 468, 492, 336),
    (492, 336, 736, 206),
]
ARROW_HEAD = [
    (736, 206, 678, 206),
    (736, 206, 718, 260),
]

def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else (hi if v > hi else v)

def sd_rounded_rect(px, py, x1, y1, x2, y2, r):
    cx = (x1 + x2) * 0.5
    cy = (y1 + y2) * 0.5
    hx = (x2 - x1) * 0.5 - r
    hy = (y2 - y1) * 0.5 - r
    dx = abs(px - cx) - hx
    dy = abs(py - cy) - hy
    ox = dx if dx > 0.0 else 0.0
    oy = dy if dy > 0.0 else 0.0
    inside = min(max(dx, dy), 0.0)
    return math.hypot(ox, oy) + inside - r

def dist_seg(px, py, x1, y1, x2, y2):
    vx, vy = x2 - x1, y2 - y1
    wx, wy = px - x1, py - y1
    c1 = vx * wx + vy * wy
    if c1 <= 0.0:
        return math.hypot(px - x1, py - y1)
    c2 = vx * vx + vy * vy
    if c2 <= c1:
        return math.hypot(px - x2, py - y2)
    b = c1 / c2
    return math.hypot(px - (x1 + b * vx), py - (y1 + b * vy))

def blend(bg, fg, alpha):
    if alpha <= 0.0:
        return bg
    if alpha >= 1.0:
        return fg
    inv = 1.0 - alpha
    return (
        int(bg[0] * inv + fg[0] * alpha + 0.5),
        int(bg[1] * inv + fg[1] * alpha + 0.5),
        int(bg[2] * inv + fg[2] * alpha + 0.5),
    )

empty_row = b"\x00" + b"\x00\x00\x00\x00" * W
rows = []

for y in range(H):
    if y < TOP - 2 or y > BOTTOM + 2:
        rows.append(empty_row)
        continue

    t_y = clamp((y - TOP) / (BOTTOM - TOP))
    # Vertical slate gradient (#0f172a -> #1e293b)
    base_r = int(15 + (30 - 15) * t_y)
    base_g = int(23 + (41 - 23) * t_y)
    base_b = int(42 + (59 - 42) * t_y)

    # Precompute solid interior pixel if no corner/shape is hit
    in_corner_band = (y < TOP + R + 4) or (y > BOTTOM - R - 4)
    in_bar_band = (268 <= y <= 760)
    in_base_band = (BASE_Y1 - 2 <= y <= BASE_Y2 + 2)
    in_trend_band = (190 <= y <= 486)

    row = bytearray(1 + W * 4)
    # Filter byte 0 = None
    for x in range(LEFT - 2, RIGHT + 3):
        # Fast-path interior slate pixel
        if (
            not in_corner_band
            and (LEFT + 12 <= x <= RIGHT - 12)
            and not in_bar_band
            and not in_base_band
            and not in_trend_band
        ):
            off = 1 + x * 4
            row[off] = base_r
            row[off + 1] = base_g
            row[off + 2] = base_b
            row[off + 3] = 255
            continue

        d_outer = sd_rounded_rect(x, y, LEFT, TOP, RIGHT, BOTTOM, R)
        if d_outer > 1.0:
            continue
        alpha_outer = clamp(0.5 - d_outer)

        # Subtle emerald top-left ambient glow
        gx = (x - LEFT) / (RIGHT - LEFT)
        gy = (y - TOP) / (BOTTOM - TOP)
        glow = max(0.0, 1.0 - math.hypot(gx * 1.15, gy * 1.15)) * 0.22
        col = blend((base_r, base_g, base_b), (16, 185, 129), glow)

        # Subtle inner rim highlight
        if -10.0 < d_outer < -1.0:
            rim_a = clamp(1.0 - abs(d_outer + 3.5) / 3.5) * 0.35
            col = blend(col, (110, 231, 183), rim_a)

        # Baseline
        if in_base_band and BASE_X1 - 2 <= x <= BASE_X2 + 2:
            d_base = sd_rounded_rect(x, y, BASE_X1, BASE_Y1, BASE_X2, BASE_Y2, 8)
            if d_base < 1.0:
                col = blend(col, (148, 163, 184), clamp(0.5 - d_base) * 0.45)

        # Ascending emerald bars
        if in_bar_band:
            for bx1, by1, bx2, by2, bcol in BARS:
                if bx1 - 2 <= x <= bx2 + 2 and by1 - 2 <= y <= by2 + 2:
                    d_bar = sd_rounded_rect(x, y, bx1, by1, bx2, by2, BAR_R)
                    if d_bar < 1.0:
                        col = blend(col, bcol, clamp(0.5 - d_bar))

        # Crisp upward trend line & arrowhead
        if in_trend_band and 250 <= x <= 760:
            d_min = 99.0
            for sx1, sy1, sx2, sy2 in TREND_SEGS + ARROW_HEAD:
                d = dist_seg(x, y, sx1, sy1, sx2, sy2)
                if d < d_min:
                    d_min = d
            if d_min < 13.5:
                col = blend(col, (236, 253, 245), clamp(12.5 - d_min))

        off = 1 + x * 4
        row[off] = col[0]
        row[off + 1] = col[1]
        row[off + 2] = col[2]
        row[off + 3] = int(alpha_outer * 255 + 0.5)

    rows.append(bytes(row))

raw_data = b"".join(rows)

def png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

ihdr = struct.pack("!IIBBBBB", W, H, 8, 6, 0, 0, 0)
idat = zlib.compress(raw_data, level=6)
png_bytes = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr) + png_chunk(b"IDAT", idat) + png_chunk(b"IEND", b"")

with open(OUT, "wb") as f:
    f.write(png_bytes)
PY

        /usr/bin/sips -z 16 16     "$BASE_PNG" --out "$ICONSET_DIR/icon_16x16.png"      >/dev/null
        /usr/bin/sips -z 32 32     "$BASE_PNG" --out "$ICONSET_DIR/icon_16x16@2x.png"   >/dev/null
        /usr/bin/sips -z 32 32     "$BASE_PNG" --out "$ICONSET_DIR/icon_32x32.png"      >/dev/null
        /usr/bin/sips -z 64 64     "$BASE_PNG" --out "$ICONSET_DIR/icon_32x32@2x.png"   >/dev/null
        /usr/bin/sips -z 128 128   "$BASE_PNG" --out "$ICONSET_DIR/icon_128x128.png"    >/dev/null
        /usr/bin/sips -z 256 256   "$BASE_PNG" --out "$ICONSET_DIR/icon_128x128@2x.png" >/dev/null
        /usr/bin/sips -z 256 256   "$BASE_PNG" --out "$ICONSET_DIR/icon_256x256.png"    >/dev/null
        /usr/bin/sips -z 512 512   "$BASE_PNG" --out "$ICONSET_DIR/icon_256x256@2x.png" >/dev/null
        /usr/bin/sips -z 512 512   "$BASE_PNG" --out "$ICONSET_DIR/icon_512x512.png"    >/dev/null
        cp "$BASE_PNG" "$ICONSET_DIR/icon_512x512@2x.png"

        /usr/bin/iconutil -c icns "$ICONSET_DIR" -o "$BUNDLE_PATH/Contents/Resources/AppIcon.icns"
        touch "$BUNDLE_PATH"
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
