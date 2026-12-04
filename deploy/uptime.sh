#!/usr/bin/env bash
# STAALWAG uptime watch — run by autoship.sh every 5 minutes (as root), so it
# needs no setup of its own. Checks each public address the way a customer
# reaches it (real DNS + HTTPS through Caddy) and Telegrams the owner ONCE when
# one goes down and ONCE when it comes back ("back up after 25 min").
# Also warns if /etc/caddy/Caddyfile has lost our site settings (the 2026-11
# outage: an Ubuntu upgrade blanked it and nobody was told).
# No AI, no paid service: curl + Telegram only.
#
# A site counts as DOWN when it doesn't answer at all, or answers 5xx, twice in
# a row 15 s apart (so a restart or cert renewal doesn't cause a false alarm).
set -u

ENV_FILE=${UPTIME_ENV_FILE:-/etc/staalwag-licensing.env}
STATE=${UPTIME_STATE:-/var/lib/staalwag-autoship/uptime}
CADDYFILE=${UPTIME_CADDYFILE:-/etc/caddy/Caddyfile}
RETRY_WAIT=${UPTIME_RETRY_WAIT:-15}
# name|url — one per line
TARGETS=${UPTIME_TARGETS:-"staalwag.com|https://staalwag.com/appversion
hq.staalwag.com (HQ)|https://hq.staalwag.com/health
wolf.staalwag.com (WOLF desk)|https://wolf.staalwag.com/
Payments server|https://pay.178.104.88.38.sslip.io/health"}

mkdir -p "$STATE"
envval() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '"'"'"''; }

tg() {
    if [ -n "${UPTIME_TG_LOG:-}" ]; then echo "$1" >> "$UPTIME_TG_LOG"; return 0; fi  # tests
    local tok chat
    tok=$(envval UPDATES_BOT_TOKEN); chat=$(envval UPDATES_CHAT)
    if [ -z "$tok" ] || [ -z "$chat" ]; then   # no updates channel: licensing bot -> admin chat
        tok=$(envval LICENSE_BOT_TOKEN); chat=$(envval LICENSE_ADMIN_CHAT)
    fi
    [ -n "$tok" ] && [ -n "$chat" ] || { echo "[uptime] no Telegram configured: $1"; return 0; }
    curl -s -m 15 "https://api.telegram.org/bot$tok/sendMessage" \
        --data-urlencode "chat_id=$chat" --data-urlencode "text=[STAALWAG uptime] $1" \
        -d disable_web_page_preview=true >/dev/null || true
}

code_of() { curl -s -o /dev/null -m 15 -w '%{http_code}' "$1" 2>/dev/null || true; }
is_down() { [ -z "$1" ] || [ "$1" = "000" ] || [ "$1" -ge 500 ] 2>/dev/null; }
reason() { if [ -z "$1" ] || [ "$1" = "000" ]; then echo "no answer"; else echo "error $1"; fi; }
key() { echo "$1" | tr -c 'A-Za-z0-9' '_'; }
mins_since() { echo $(( ( $(date +%s) - $(cat "$1" 2>/dev/null || date +%s) ) / 60 )); }

# 1) probe everything once, retry only the ones that failed
declare -A CODE
while IFS='|' read -r name url; do
    [ -n "$name" ] && CODE[$name]=$(code_of "$url")
done <<< "$TARGETS"
need_retry=0
for name in "${!CODE[@]}"; do is_down "${CODE[$name]}" && need_retry=1; done
if [ "$need_retry" = 1 ]; then
    sleep "$RETRY_WAIT"
    while IFS='|' read -r name url; do
        [ -n "$name" ] && is_down "${CODE[$name]}" && CODE[$name]=$(code_of "$url")
    done <<< "$TARGETS"
fi

# 2) report changes only (down once, back up once)
while IFS='|' read -r name url; do
    [ -n "$name" ] || continue
    f="$STATE/$(key "$name").down"
    c=${CODE[$name]}
    if is_down "$c"; then
        if [ ! -f "$f" ]; then
            date +%s > "$f"
            tg "🔴 $name is DOWN ($(reason "$c")). Customers can't reach it. I'll message again when it's back."
        fi
    elif [ -f "$f" ]; then
        tg "🟢 $name is back up (was down about $(mins_since "$f") min)."
        rm -f "$f"
    fi
done <<< "$TARGETS"

# 3) the Caddyfile must still hold our sites
f="$STATE/caddyfile.bad"
if command -v caddy >/dev/null || [ -n "${UPTIME_CADDYFILE:-}" ]; then
    if grep -q "staalwag.com" "$CADDYFILE" 2>/dev/null; then
        [ -f "$f" ] && { tg "🟢 Web server settings (Caddyfile) are back in place."; rm -f "$f"; }
    elif [ ! -f "$f" ]; then
        date +%s > "$f"
        tg "⚠️ The web server settings (/etc/caddy/Caddyfile) are blank or missing our sites. Usually a system upgrade did it. Fix: cp /opt/wolf-desk/deploy/Caddyfile.hq /etc/caddy/Caddyfile && systemctl reload caddy"
    fi
fi
exit 0
