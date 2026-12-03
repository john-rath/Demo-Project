# KnitWell network simulation (retail vertical, compose profile retail-network).
# snmpsim serves one walk per simulated store / data-center device, each on its
# own IP, for the datadog-agent-netsim container to poll into Network Device
# Monitoring. Walks are generated at build time against the SNMP profiles that
# ship in the Datadog Agent image, so every OID the agent's native profile polls
# has an answer.
FROM gcr.io/datadoghq/agent:latest AS agent

FROM python:3.12-slim
# snmpsim 1.2.2 imports pysmi but doesn't declare it. iproute2 adds the per-device
# IP aliases at startup.
RUN apt-get update \
 && apt-get install -y --no-install-recommends iproute2 \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir snmpsim==1.2.2 pysmi==2.0.0 pyyaml==6.0.2 \
 && useradd -r -s /usr/sbin/nologin snmpsim

WORKDIR /netsim
COPY --from=agent /etc/datadog-agent/conf.d/snmp.d/default_profiles /netsim/profiles
COPY profiles.py roster.py walkgen.py entrypoint.sh ./
COPY variation/ ./variation/
RUN python walkgen.py check --profiles /netsim/profiles \
 && python walkgen.py walks --profiles /netsim/profiles --out /netsim/data \
 && python walkgen.py endpoints > /netsim/endpoints.txt

ENTRYPOINT ["/bin/sh", "/netsim/entrypoint.sh"]
