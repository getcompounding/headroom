#!/usr/bin/env bash
# Install Headroom's systemd --user unit from this checkout (design §7).
#
#   scripts/install-units.sh            install headroom.service and start it
#   scripts/install-units.sh --dry-run  print the rendered unit and the plan; change nothing
#
# Renders the checkout path into systemd/headroom.service and writes it to
# ${XDG_CONFIG_HOME:-~/.config}/systemd/user/. If the units of earlier versions are
# installed there (headroom-collect.timer, headroom-collect.service, headroom-web.service),
# it first disables and stops them and removes their unit files. Then it reloads the user
# manager, enables headroom.service and restarts it, so a re-run picks up new code. Safe to
# run again. Finally it prints the Claude Code statusLine snippet for the Claude Code card
# (design §4.3); it never edits Claude Code's settings itself.
set -euo pipefail
export LC_ALL=C

UNIT=headroom.service
# Units of earlier versions, and those of them that had an [Install] section.
OLD_UNITS=(headroom-collect.timer headroom-collect.service headroom-web.service)
OLD_ENABLED=(headroom-collect.timer headroom-web.service)

usage() {
    echo "usage: $0 [--dry-run]" >&2
    exit 2
}

dry_run=0
case "$#" in
    0) ;;
    1) [[ "$1" == "--dry-run" ]] || usage; dry_run=1 ;;
    *) usage ;;
esac

checkout="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"

# Unit files would need quoting or %-escaping for anything else; refuse rather than guess.
if [[ "$checkout" == *[!A-Za-z0-9._/+,@-]* ]]; then
    echo "install-units: the checkout path contains characters unit files cannot take" \
        "unescaped (spaces, %, quotes, ...); move the checkout and try again" >&2
    exit 1
fi

render() {
    local template="$checkout/systemd/$1" line
    [[ -f "$template" ]] || { echo "install-units: missing systemd/$1" >&2; exit 1; }
    while IFS= read -r line || [[ -n "$line" ]]; do
        printf '%s\n' "${line//@CHECKOUT@/$checkout}"
    done < "$template"
}

unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

# Earlier units still installed: migrate away from them.
old_present=()
old_enabled=()
for unit in "${OLD_UNITS[@]}"; do
    if [[ -e "$unit_dir/$unit" || -L "$unit_dir/$unit" ]]; then
        old_present+=("$unit")
        for enabled in "${OLD_ENABLED[@]}"; do
            if [[ "$unit" == "$enabled" ]]; then
                old_enabled+=("$unit")
            fi
        done
    fi
done

if (( dry_run )); then
    printf '### %s\n' "$UNIT"
    render "$UNIT"
    printf '\n### plan\n'
else
    render "$UNIT" > /dev/null  # Fail before changing anything if the template is missing.
    for bin in headroom-collect headroom-web headroom-statusline; do
        if [[ ! -x "$checkout/.venv/bin/$bin" ]]; then
            echo "install-units: .venv/bin/$bin not found; run 'uv sync --locked' first" >&2
            exit 1
        fi
    done
fi

# Print each step; run it unless this is a dry run.
step() {
    echo "$1"
    if (( ! dry_run )); then
        "${@:2}"
    fi
}

install_unit() {
    local tmp
    mkdir -p "$unit_dir"
    tmp="$(mktemp "$unit_dir/.$UNIT.XXXXXX")"
    render "$UNIT" > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$unit_dir/$UNIT"
}

if (( ${#old_enabled[@]} )); then
    step "migrate: disable ${old_enabled[*]}" systemctl --user disable "${old_enabled[@]}"
fi
if (( ${#old_present[@]} )); then
    step "migrate: stop ${old_present[*]}" systemctl --user stop "${old_present[@]}"
    for unit in "${old_present[@]}"; do
        step "migrate: remove $unit" rm -f "$unit_dir/$unit"
    done
fi
step "install $UNIT" install_unit
step "systemctl --user daemon-reload" systemctl --user daemon-reload
step "systemctl --user enable $UNIT" systemctl --user enable "$UNIT"
step "systemctl --user restart $UNIT" systemctl --user restart "$UNIT"

if (( dry_run )); then
    exit 0
fi

# The checkout path holds only JSON-safe characters (checked above), so no escaping needed.
cat <<SNIPPET

For the Claude Code card, add this entry to the top-level object in Claude Code's
settings, ~/.claude/settings.json (this script does not edit them). If you already have a statusLine, or you set
HEADROOM_STATE_DIR, see "Claude Code status line" in docs/install.md first.

  "statusLine": {
    "type": "command",
    "command": "$checkout/.venv/bin/headroom-statusline"
  }
SNIPPET
