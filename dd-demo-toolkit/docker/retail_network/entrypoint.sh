#!/bin/sh
# Give every simulated device its own address on the retail-netsim network, then
# serve all the walks. snmpsim picks a device's walk by SNMP community, which is
# the device hostname (see roster.Device.community).
set -eu

IFACE=$(ip -o -4 route show to default | awk '{print $5; exit}')
IFACE=${IFACE:-eth0}

ENDPOINTS=""
while read -r addr; do
  [ -n "$addr" ] || continue
  ip addr add "$addr/16" dev "$IFACE" 2>/dev/null || true
  ENDPOINTS="$ENDPOINTS --agent-udpv4-endpoint=$addr:161"
done < /netsim/endpoints.txt
echo "netsim: $(wc -l < /netsim/endpoints.txt) device addresses on $IFACE"

mkdir -p /tmp/snmpsim && chown snmpsim:snmpsim /tmp/snmpsim
# shellcheck disable=SC2086
exec snmpsim-command-responder \
  --data-dir=/netsim/data \
  --variation-modules-dir=/netsim/variation \
  --cache-dir=/tmp/snmpsim \
  --process-user=snmpsim --process-group=snmpsim \
  $ENDPOINTS
