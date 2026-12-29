#!/usr/bin/env bash
# scripts/smart_check.sh — Parse SMART attributes and emit Prometheus textfile
# Cron: 0 5 * * 1 (weekly, Monday 05:00)
# Requires: sudo apt install smartmontools
set -euo pipefail

DEVICE="${1:-/dev/sda}"
TEXTFILE_DIR="${TEXTFILE_DIR:-/var/lib/node-exporter/textfile}"
OUTPUT="${TEXTFILE_DIR}/smartmon.prom"

if ! command -v smartctl &>/dev/null; then
    echo "smartctl not found. Install: sudo apt install smartmontools" >&2
    exit 1
fi

SMART_OUTPUT=$(sudo smartctl -A "$DEVICE" 2>/dev/null || true)

parse_attr() {
    local attr_name="$1"
    echo "$SMART_OUTPUT" | awk -v name="$attr_name" '$2 == name {print $10}' | head -1
}

REALLOCATED=$(parse_attr "Reallocated_Sector_Ct")
WEAR_LEVEL=$(parse_attr "Wear_Leveling_Count")
POWER_ON_HOURS=$(parse_attr "Power_On_Hours")
TEMP=$(parse_attr "Temperature_Celsius")

if [ -z "$REALLOCATED" ]; then
    REALLOCATED=$(parse_attr "Reallocated_Sector_Count")
fi
if [ -z "$WEAR_LEVEL" ]; then
    WEAR_LEVEL=$(parse_attr "Media_Wearout_Indicator")
fi

# A value that could not be read is left out: a zero would read as a healthy disk.
emit() {
    local value="$1" type="$2" help="$3"
    local name="${type#\# TYPE }"
    name="${name% gauge}"
    [ -n "$value" ] || return 0
    printf '# HELP %s %s\n%s\n%s{device="%s"} %s\n' "$name" "$help" "$type" "$name" "$DEVICE" "$value"
}

{
    emit "$REALLOCATED" "# TYPE smartmon_reallocated_sectors gauge" "Number of reallocated sectors"
    emit "$WEAR_LEVEL" "# TYPE smartmon_wear_leveling gauge" "Wear leveling count (lower = more worn)"
    emit "$POWER_ON_HOURS" "# TYPE smartmon_power_on_hours gauge" "Total power-on hours"
    emit "$TEMP" "# TYPE smartmon_temperature_celsius gauge" "Drive temperature"
} > "$OUTPUT"

if [ -z "$REALLOCATED" ]; then
    echo "[$(date -Iseconds)] no reallocated-sector count from $DEVICE; the disk was NOT checked" >&2
    exit 1
fi

echo "[$(date -Iseconds)] SMART metrics written to $OUTPUT"
