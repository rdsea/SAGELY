# sagely/gcs: the ground control station's service (doc/20261130-plan-ground-services.md,
# section 5; doc/20261201-design-services.md, section 3.2). ./swarmctl generate
# copies this folder into the ground project, which builds it
# (docker compose up --build). By hand:
#   docker build -t sagely/gcs:0.6.0 swarm_simulation/src/ground_control_station
# J3: the spire-server command, for the SPIRE server's admin socket (gcs/spire.py).
# SPIRE builds it static (its Dockerfile: make build-static), so it runs here.
FROM ghcr.io/spiffe/spire-server:1.16.0 AS spire
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --from=spire /opt/spire/bin/spire-server /usr/local/bin/spire-server
COPY pyproject.toml /src/
COPY gcs /src/gcs
# /var/lib/gcs holds the registry's SQLite file (GCS_DB).
RUN pip install --no-cache-dir /src && rm -rf /src \
 && mkdir -p /var/lib/gcs && chown 65534:65534 /var/lib/gcs
# The operator door (8000) and the drone door (1343, behind the uplink) need no root.
USER 65534:65534
ENTRYPOINT ["python", "-m", "gcs"]
