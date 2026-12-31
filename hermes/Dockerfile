# Hermes Agent + jobsearch deployment image.
#
# Pinned to the stable official Hermes Agent release tag. For byte-for-byte
# reproducible production builds, append the image digest, e.g.:
#   FROM nousresearch/hermes-agent:v1.1.2@sha256:<digest>
FROM nousresearch/hermes-agent:v1.1.2

# The official image intentionally runs as root at boot: s6-overlay's stage2
# hook remaps the internal `hermes` user to HERMES_UID/HERMES_GID, chowns
# /opt/data, and each supervised service drops privileges via s6-setuidgid.
USER root

# Ensure poppler-utils (pdftotext/pdfinfo) exists for mechanical CV QA.
# Recent official images already ship it; this is a no-op when present.
RUN if ! command -v pdftotext >/dev/null 2>&1 || ! command -v pdfinfo >/dev/null 2>&1; then \
        apt-get -o Acquire::Retries=3 update && \
        apt-get -o Acquire::Retries=3 install -y --no-install-recommends poppler-utils && \
        rm -rf /var/lib/apt/lists/*; \
    fi

# Copy jobsearch source (without local .venv) to a read-only image path that
# install.sh/sync.sh can pip-install into the isolated venv under /opt/data.
COPY jobsearch/pyproject.toml jobsearch/README.md /opt/jobsearch-src/
COPY jobsearch/src/ /opt/jobsearch-src/src/
COPY jobsearch/config/ /opt/jobsearch-src/config/
COPY jobsearch/templates/ /opt/jobsearch-src/templates/

# Bake the Hermes deployment kit (install/sync scripts, cron manifest, skills).
COPY hermes/ /opt/hermes-deploy/
RUN chmod +x /opt/hermes-deploy/install.sh /opt/hermes-deploy/sync.sh /opt/hermes-deploy/scripts/*.sh

# Leave USER root at the end: s6-overlay drops to the `hermes` user using
# HERMES_UID/HERMES_GID for supervised services and dropped commands.
USER root
