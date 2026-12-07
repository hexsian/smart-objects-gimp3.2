#!/usr/bin/env bash
# Smart Objects + Filter Mask installer for GIMP 3.x (Linux / macOS).
#   ./install.sh              install or update
#   ./install.sh --uninstall  remove the plug-ins and the GEGL modules
# Works offline from the files next to this script. The two GEGL operations
# (smart-fx-begin.so / smart-fx-end.so) are copied if prebuilt ones exist,
# otherwise they are built with meson when it is available.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGINS=(smart-objects smart-filter-mask-guard)
OPS=(smart-fx-begin smart-fx-end)
UNINSTALL=0
[[ "${1:-}" == "--uninstall" ]] && UNINSTALL=1
[[ "${1:-}" == "-h" || "${1:-}" == "--help" ]] && { sed -n 2,7p "$0"; exit 0; }

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }

# ---- GIMP plug-in folders -------------------------------------------------
plugin_dirs=()
add_plugin_dir() {
    local d="$1"
    [[ -d "$(dirname "$d")" ]] || return 0
    plugin_dirs+=("$d")
}
for v in 3.2 3.0; do
    add_plugin_dir "$HOME/.config/GIMP/$v/plug-ins"
    add_plugin_dir "$HOME/.var/app/org.gimp.GIMP/config/GIMP/$v/plug-ins"      # Flatpak
    add_plugin_dir "$HOME/snap/gimp/current/.config/GIMP/$v/plug-ins"          # Snap
    add_plugin_dir "$HOME/Library/Application Support/GIMP/$v/plug-ins"        # macOS
done
if [[ ${#plugin_dirs[@]} -eq 0 ]]; then
    warn "no GIMP 3.x configuration folder found; using the GIMP 3.2 default."
    if [[ "$(uname)" == "Darwin" ]]; then
        plugin_dirs+=("$HOME/Library/Application Support/GIMP/3.2/plug-ins")
    else
        plugin_dirs+=("$HOME/.config/GIMP/3.2/plug-ins")
    fi
fi

# ---- GEGL module folders (user data dir, where GEGL looks for modules) -----
gegl_dirs=()
if [[ "$(uname)" == "Darwin" ]]; then
    gegl_dirs+=("$HOME/Library/Application Support/gegl-0.4/plug-ins")
else
    gegl_dirs+=("${XDG_DATA_HOME:-$HOME/.local/share}/gegl-0.4/plug-ins")
    [[ -d "$HOME/.var/app/org.gimp.GIMP" ]] && gegl_dirs+=("$HOME/.var/app/org.gimp.GIMP/data/gegl-0.4/plug-ins")
    [[ -d "$HOME/snap/gimp" ]] && gegl_dirs+=("$HOME/snap/gimp/current/.local/share/gegl-0.4/plug-ins")
fi

# ---- uninstall -------------------------------------------------------------
if [[ $UNINSTALL -eq 1 ]]; then
    for d in "${plugin_dirs[@]}"; do
        for p in "${PLUGINS[@]}"; do
            [[ -e "$d/$p" ]] && { rm -rf "$d/$p"; say "removed $d/$p"; }
        done
    done
    for g in "${gegl_dirs[@]}"; do
        for o in "${OPS[@]}"; do
            for ext in so dylib; do
                [[ -e "$g/$o.$ext" ]] && { rm -f "$g/$o.$ext"; say "removed $g/$o.$ext"; }
            done
        done
    done
    say "Done. Restart GIMP."
    exit 0
fi

# ---- install plug-ins ------------------------------------------------------
for p in "${PLUGINS[@]}"; do
    [[ -d "$HERE/$p" ]] || { warn "missing folder $p next to the installer; skipped."; continue; }
done
for d in "${plugin_dirs[@]}"; do
    mkdir -p "$d"
    for p in "${PLUGINS[@]}"; do
        [[ -d "$HERE/$p" ]] || continue
        rm -rf "$d/$p"
        mkdir -p "$d/$p"
        # copy everything except caches and native binaries
        (cd "$HERE/$p" && find . -type f ! -name '*.pyc' ! -path '*/__pycache__/*' ! -path './.git/*' -print0 \
            | while IFS= read -r -d '' f; do
                mkdir -p "$d/$p/$(dirname "$f")"
                cp -p "$f" "$d/$p/$f"
              done)
        if [[ -f "$d/$p/$p.py" ]]; then
            chmod +x "$d/$p/$p.py"
        else
            warn "$p.py not found inside $d/$p"
        fi
        say "installed $d/$p"
    done
done

# ---- GEGL operations -------------------------------------------------------
find_op() {   # prints the path of a prebuilt module, if any
    local o="$1" c
    for c in "$HERE/gegl-ops/$o.so" "$HERE/gegl-ops/build/$o.so" "$HERE/gegl-ops/$o.dylib" "$HERE/gegl-ops/build/$o.dylib"; do
        [[ -f "$c" ]] && { printf '%s' "$c"; return 0; }
    done
    return 1
}
missing=0
for o in "${OPS[@]}"; do find_op "$o" >/dev/null || missing=1; done
if [[ $missing -eq 1 ]]; then
    if command -v meson >/dev/null && command -v ninja >/dev/null && [[ -f "$HERE/gegl-ops/meson.build" ]]; then
        say "building the GEGL operations ..."
        if meson setup "$HERE/gegl-ops/build" "$HERE/gegl-ops" --wipe >/dev/null 2>&1 \
           || meson setup "$HERE/gegl-ops/build" "$HERE/gegl-ops" >/dev/null 2>&1; then
            ninja -C "$HERE/gegl-ops/build" >/dev/null || warn "build failed (need gcc, pkg-config, GEGL 0.4 development files)."
        else
            warn "meson setup failed (need gcc, pkg-config, GEGL 0.4 development files)."
        fi
    else
        warn "no prebuilt GEGL modules and no meson/ninja: Filter Mask will not work until you build gegl-ops/."
    fi
fi
for o in "${OPS[@]}"; do
    if src="$(find_op "$o")"; then
        for g in "${gegl_dirs[@]}"; do
            mkdir -p "$g"
            cp -f "$src" "$g/"
            say "installed $g/$(basename "$src")"
        done
    else
        warn "$o module not available."
    fi
done

say "Done. Restart GIMP."
