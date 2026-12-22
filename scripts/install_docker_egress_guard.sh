#!/bin/sh
set -eu

TABLE=apiscope_egress
UNIT=/etc/systemd/system/apiscope-egress-guard.service
INSTALLED=/usr/local/sbin/apiscope-egress-guard
CONFIG=/etc/apiscope/egress-guard.env

fail() { echo "$*" >&2; exit 1; }
require_root() { [ "$(id -u)" -eq 0 ] || fail "Run with sudo."; }
valid_bridge() {
  case "$1" in
    ""|*[!A-Za-z0-9_.-]*) return 1 ;;
    *) [ "${#1}" -le 15 ] ;;
  esac
}
valid_ip_chars() {
  case "$1" in
    "") return 0 ;;
    *[!0-9A-Fa-f:.]*) return 1 ;;
    *) return 0 ;;
  esac
}
read_setting() {
  case "$1" in
    APISCOPE_DNS_IPV4) value=${APISCOPE_DNS_IPV4:-} ;;
    APISCOPE_DNS_IPV6) value=${APISCOPE_DNS_IPV6:-} ;;
    APISCOPE_VM_PUBLIC_IPV4) value=${APISCOPE_VM_PUBLIC_IPV4:-} ;;
    APISCOPE_VM_PUBLIC_IPV6) value=${APISCOPE_VM_PUBLIC_IPV6:-} ;;
    *) fail "Unsupported setting name." ;;
  esac
}

install_service() {
  require_root
  command -v nft >/dev/null 2>&1 || fail "nftables is required."
  bridge=${APISCOPE_DOCKER_BRIDGE:-apiscope0}
  valid_bridge "$bridge" || fail "APISCOPE_DOCKER_BRIDGE must be a Linux interface name (1–15 safe characters)."
  for variable in APISCOPE_DNS_IPV4 APISCOPE_DNS_IPV6 APISCOPE_VM_PUBLIC_IPV4 APISCOPE_VM_PUBLIC_IPV6; do
    read_setting "$variable"
    valid_ip_chars "$value" || fail "$variable contains unsupported characters."
  done

  install -d -m 0755 /etc/apiscope
  umask 077
  trap 'rm -f "${config_tmp:-}" "${installed_tmp:-}" "${unit_tmp:-}"' EXIT HUP INT TERM
  config_tmp=$(mktemp /etc/apiscope/egress-guard.env.XXXXXX)
  {
    printf 'APISCOPE_DOCKER_BRIDGE=%s\n' "$bridge"
    for variable in APISCOPE_DNS_IPV4 APISCOPE_DNS_IPV6 APISCOPE_VM_PUBLIC_IPV4 APISCOPE_VM_PUBLIC_IPV6; do
      read_setting "$variable"
      printf '%s=%s\n' "$variable" "$value"
    done
  } > "$config_tmp"
  chmod 0600 "$config_tmp"
  mv -f "$config_tmp" "$CONFIG"
  installed_tmp=$(mktemp /usr/local/sbin/apiscope-egress-guard.XXXXXX)
  install -m 0755 "$0" "$installed_tmp"
  mv -f "$installed_tmp" "$INSTALLED"
  unit_tmp=$(mktemp /etc/systemd/system/apiscope-egress-guard.service.XXXXXX)
  cat > "$unit_tmp" <<'UNIT_FILE'
[Unit]
Description=ApiScope container egress and host-service guard
DefaultDependencies=no
Wants=network-pre.target
After=network-pre.target
Before=docker.service

[Service]
Type=oneshot
EnvironmentFile=/etc/apiscope/egress-guard.env
ExecStart=/usr/local/sbin/apiscope-egress-guard --apply
ExecStop=/usr/sbin/nft delete table inet apiscope_egress
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
UNIT_FILE
  chmod 0644 "$unit_tmp"
  mv -f "$unit_tmp" "$UNIT"
  systemctl daemon-reload
  systemctl enable apiscope-egress-guard.service
  systemctl start apiscope-egress-guard.service
  "$INSTALLED" --apply
}

apply_rules() {
  require_root
  command -v nft >/dev/null 2>&1 || fail "nftables is required."
  if [ -r "$CONFIG" ]; then . "$CONFIG"; fi
  bridge=${APISCOPE_DOCKER_BRIDGE:-apiscope0}
  valid_bridge "$bridge" || fail "APISCOPE_DOCKER_BRIDGE must be a Linux interface name (1–15 safe characters)."
  for variable in APISCOPE_DNS_IPV4 APISCOPE_DNS_IPV6 APISCOPE_VM_PUBLIC_IPV4 APISCOPE_VM_PUBLIC_IPV6; do
    read_setting "$variable"
    valid_ip_chars "$value" || fail "$variable contains unsupported characters."
  done

  rules=$(mktemp /run/apiscope-egress.XXXXXX)
  trap 'rm -f "$rules"' EXIT HUP INT TERM
  if nft list table inet "$TABLE" >/dev/null 2>&1; then
    printf 'delete table inet %s\n' "$TABLE" > "$rules"
  fi
  cat >> "$rules" <<RULES
table inet $TABLE {
  chain input_guard {
    type filter hook input priority -10; policy accept;
    iifname "$bridge" ct state established,related accept
    iifname "$bridge" ip daddr 168.63.129.16 counter drop
RULES
  if [ -n "${APISCOPE_DNS_IPV4:-}" ]; then
    printf '    iifname "%s" ip daddr %s udp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV4" >> "$rules"
    printf '    iifname "%s" ip daddr %s tcp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV4" >> "$rules"
  fi
  if [ -n "${APISCOPE_DNS_IPV6:-}" ]; then
    printf '    iifname "%s" ip6 daddr %s udp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV6" >> "$rules"
    printf '    iifname "%s" ip6 daddr %s tcp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV6" >> "$rules"
  fi
  cat >> "$rules" <<RULES
    iifname "$bridge" counter drop
  }
  chain forward_guard {
    type filter hook forward priority -10; policy accept;
    iifname "$bridge" ct state established,related accept
    iifname "$bridge" ip daddr 168.63.129.16 counter drop
RULES
  if [ -n "${APISCOPE_DNS_IPV4:-}" ]; then
    printf '    iifname "%s" ip daddr %s udp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV4" >> "$rules"
    printf '    iifname "%s" ip daddr %s tcp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV4" >> "$rules"
  fi
  if [ -n "${APISCOPE_DNS_IPV6:-}" ]; then
    printf '    iifname "%s" ip6 daddr %s udp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV6" >> "$rules"
    printf '    iifname "%s" ip6 daddr %s tcp dport 53 accept\n' "$bridge" "$APISCOPE_DNS_IPV6" >> "$rules"
  fi
  cat >> "$rules" <<RULES
    iifname "$bridge" ip daddr {
      0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8,
      168.63.129.16/32, 169.254.0.0/16, 172.16.0.0/12,
      192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16,
      198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24,
      224.0.0.0/4, 240.0.0.0/4
    } counter drop
    iifname "$bridge" ip6 daddr {
      ::/128, ::1/128, ::ffff:0:0/96, 64:ff9b:1::/48, 100::/64,
      2001::/23, 2001:db8::/32, 2002::/16, fc00::/7, fe80::/10,
      ff00::/8
    } counter drop
RULES
  if [ -n "${APISCOPE_VM_PUBLIC_IPV4:-}" ]; then
    printf '    iifname "%s" ip daddr %s counter drop\n' "$bridge" "$APISCOPE_VM_PUBLIC_IPV4" >> "$rules"
  fi
  if [ -n "${APISCOPE_VM_PUBLIC_IPV6:-}" ]; then
    printf '    iifname "%s" ip6 daddr %s counter drop\n' "$bridge" "$APISCOPE_VM_PUBLIC_IPV6" >> "$rules"
  fi
  printf '    iifname "%s" counter accept\n' "$bridge" >> "$rules"
  printf '  }\n}\n' >> "$rules"
  nft -c -f "$rules" || fail "nftables validation failed; active rules were not changed."
  nft -f "$rules"
  echo "Installed validated $TABLE rules for Docker bridge $bridge."
}

case "${1:-install}" in
  install) install_service ;;
  --apply) apply_rules ;;
  *) fail "Usage: $0 [install|--apply]" ;;
esac
