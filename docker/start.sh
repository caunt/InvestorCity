#!/bin/sh
# Container start: keep the VM's account and the API token in the VM volume, start the watchdog next to the VM, then
# hand over to dockur exactly as its own image does.
set -u
STATE="${STATE_DIR:-/storage/investorcity}"
mkdir -p "$STATE"
chmod 700 "$STATE"

random() { tr -dc 'A-Za-z0-9' < /dev/urandom | head -c "$1"; }

# keep NAME FILE DEFAULT: a value given with -e wins (and is saved), else the saved one, else DEFAULT (saved).
keep() {
  name=$1 file="$STATE/$2" default=$3
  eval "value=\${$name:-}"
  if [ -n "$value" ]; then
    printf '%s' "$value" > "$file"
  elif [ -s "$file" ]; then
    value=$(cat "$file")
  else
    value=$default
    printf '%s' "$value" > "$file"
  fi
  chmod 600 "$file"
  export "$name=$value"
}

# dockur creates the Windows account from USERNAME / PASSWORD when it installs Windows; the watchdog logs in with them.
keep USERNAME username Docker
keep PASSWORD password "$(random 20)"
new_token=""
[ -z "${API_TOKEN:-}" ] && [ ! -s "$STATE/api-token" ] && new_token=1
keep API_TOKEN api-token "$(random 32)"
[ -n "$new_token" ] && echo "InvestorCity: new API token (also in $STATE/api-token): $API_TOKEN"

(
  while :; do
    /opt/investorcity/bin/python -m investorcity
    echo "InvestorCity: the watchdog exited ($?); starting it again in 10 s."
    sleep 10
  done
) &

exec /run/entry.sh
