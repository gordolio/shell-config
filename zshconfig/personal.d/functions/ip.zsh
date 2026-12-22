# Show public and/or private IP addresses
function __ip_private {
  # macOS: try common interfaces
  if (( $+commands[ipconfig] )); then
    local iface addr
    for iface in en0 en1 en2 en3; do
      addr=$(ipconfig getifaddr "$iface" 2>/dev/null)
      if [[ -n "$addr" ]]; then
        echo "$addr"
        return
      fi
    done
  fi

  # Linux fallback
  if (( $+commands[hostname] )); then
    hostname -I 2>/dev/null | awk '{print $1}'
    return
  fi

  echo "unknown"
}

# Stable global IPv6 on the LAN: skips link-local, temporary (privacy) and deprecated addresses
function __ip_private6 {
  local out
  if (( $+commands[ifconfig] )); then
    out=$(ifconfig 2>/dev/null | command awk '
      /^[a-z]/ { iface=$1 }
      iface ~ /^en/ && /inet6 / && !/fe80/ && !/temporary/ && !/deprecated/ { print $2; exit }')
  elif (( $+commands[hostname] )); then
    out=$(hostname -I 2>/dev/null | tr ' ' '\n' | command grep ':' | command grep -v '^fe80' | head -1)
  fi
  echo "${out:-none}"
}

# Public IPv6 as seen from outside (ipinfo.io/ip is IPv4-only; this may be a rotating privacy address)
function __ip_public6 {
  local out
  out=$(curl -s -6 -m 5 https://api64.ipify.org 2>/dev/null)
  [[ "$out" == *:* ]] && echo "$out" || echo "none"
}

function ip {
  case "$1" in
    -h|--help)
      echo "Usage: ip [OPTIONS]"
      echo ""
      echo "Show public and/or private IP addresses."
      echo ""
      echo "Options:"
      echo "  -p, --public   Show only public IP (IPv4 and IPv6)"
      echo "  -l, --private  Show only private IP (IPv4 and IPv6)"
      echo "  -6, --ipv6     Show only IPv6 addresses (public and private)"
      echo "  -h, --help     Show this help message"
      echo ""
      echo "With no options, displays both public and private IPs."
      return 0
      ;;
    -p|--public)
      curl -s ipinfo.io/ip
      echo
      __ip_public6
      return
      ;;
    -l|--private)
      __ip_private
      __ip_private6
      return
      ;;
    -6|--ipv6)
      print -P "%F{cyan} \uf0ac  %F{8}Public6  %f$(__ip_public6)"
      print -P "%F{yellow} \uf015  %F{8}Private6 %f$(__ip_private6)"
      return
      ;;
  esac

  # Default: show both with formatting
  local public private public6 private6
  public=$(curl -s ipinfo.io/ip)
  private=$(__ip_private)
  public6=$(__ip_public6)
  private6=$(__ip_private6)

  print -P "%F{cyan} \uf0ac  %F{8}Public   %f$public"
  print -P "%F{yellow} \uf015  %F{8}Private  %f$private"
  print -P "%F{cyan} \uf0ac  %F{8}Public6  %f$public6"
  print -P "%F{yellow} \uf015  %F{8}Private6 %f$private6"
}
