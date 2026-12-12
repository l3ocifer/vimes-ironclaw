# The fork's historical source tree is retained for upstream comparisons.
# Neither specialist carries a Reborn code patch. Use the same verified
# official amd64 build instead of compiling the stale vendored workspace.
FROM debian:bookworm-slim AS release
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl
WORKDIR /tmp/ironclaw
COPY homelab/image/fetch-release.sh homelab/image/release.sha256 ./
RUN sh fetch-release.sh

FROM debian:bookworm-slim
LABEL org.opencontainers.image.version="1.4.1" \
      xyz.leopaska.harness.revision="b011eb3932a0e1ab8bbe833893599ca9ae4925c5"

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl wget tini \
      libssl3 \
      python3 python3-pip \
      jq ripgrep git unzip \
      postgresql-client sqlite3 \
      gnupg lsb-release \
      # Security tooling Vimes uses for audit work
      openssl gnupg2 \
      tcpdump nmap-common \
 && rm -rf /var/lib/apt/lists/*

ARG KUBECTL_VERSION=v1.34.0
RUN curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
      -o /usr/local/bin/kubectl \
 && chmod +x /usr/local/bin/kubectl

# Bitwarden CLI (`bw`) — credential lookups against the cluster's
# Vaultwarden (https://warden.leopaska.xyz). Vimes runs read-only:
# `bw get item` / `bw list items` for audit and rotation checks; never
# `bw edit`. Persistent Vimes creds arrive via SealedSecrets → envFrom.
ARG BW_VERSION=2026.4.1
RUN ARCH="$(dpkg --print-architecture)" \
 && case "$ARCH" in \
      amd64) BW_ARCH=linux ;; \
      arm64) BW_ARCH=linux-arm64 ;; \
      *) echo "unsupported arch: $ARCH" >&2; exit 1 ;; \
    esac \
 && curl -fsSL "https://github.com/bitwarden/clients/releases/download/cli-v${BW_VERSION}/bw-oss-${BW_ARCH}-${BW_VERSION}.zip" \
        -o /tmp/bw.zip \
 && unzip -q /tmp/bw.zip -d /usr/local/bin \
 && chmod +x /usr/local/bin/bw \
 && rm -f /tmp/bw.zip

# trivy — container vulnerability scanner (Vimes uses it nightly)
RUN curl -sSfL https://aquasecurity.github.io/trivy-repo/deb/public.key \
      | gpg --dearmor -o /usr/share/keyrings/trivy.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/trivy.gpg] https://aquasecurity.github.io/trivy-repo/deb bookworm main" \
      > /etc/apt/sources.list.d/trivy.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends trivy \
 && rm -rf /var/lib/apt/lists/*

# kubescape — k8s posture
# Pinned direct download: install.sh needs an unauthenticated GitHub API call
# to resolve "latest", which gets rate-limited from CI runners and exits 1.
RUN curl -sSfL -o /usr/local/bin/kubescape \
      https://github.com/kubescape/kubescape/releases/download/v4.0.12/kubescape_4.0.12_linux_amd64 \
 && chmod +x /usr/local/bin/kubescape

# gh CLI
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

COPY --from=release /release/ironclaw /release/ironclaw-reborn-entrypoint /usr/local/bin/
COPY --from=release /release/profiles/ /opt/ironclaw/reborn/

# Upstream defaults IRONCLAW_REBORN_SERVE_HOST to loopback, which is right
# for `docker run` and wrong for a Pod: kubelet's probes and the Service
# both reach the container over the pod IP.
ENV HOME=/home/ironclaw \
    IRONCLAW_REBORN_LOG=info \
    IRONCLAW_REBORN_SERVE_HOST=0.0.0.0 \
    IRONCLAW_REBORN_SERVE_PORT=3000

RUN useradd -m -d /home/ironclaw -u 1000 -s /bin/bash ironclaw \
 && mkdir -p /data /workspace /etc/ironclaw/persona \
 && chown -R ironclaw:ironclaw /home/ironclaw /data /workspace /etc/ironclaw \
 && chmod +x /usr/local/bin/ironclaw-reborn-entrypoint

USER ironclaw
WORKDIR /workspace

# Exercise CLI compatibility without a live database, credentials or inference.
RUN ironclaw --version | grep -F '1.4.1' \
 && smoke="$(mktemp -d)" \
 && IRONCLAW_REBORN_HOME="$smoke" IRONCLAW_REBORN_PROFILE=hosted-single-tenant \
    ironclaw-reborn-entrypoint serve --host 0.0.0.0 --port 3000 --help >/dev/null \
 && test -s "$smoke/config.toml" && rm -rf "$smoke"

EXPOSE 3000 9100

# Reborn serves /api/health (and binds it before Postgres-backed runtime
# assembly finishes, so this goes healthy while migrations still run).
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD curl -fsS http://localhost:3000/api/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "ironclaw-reborn-entrypoint"]
# `--bind` was a v1 legacy flag and no longer exists. The entrypoint execs
# `ironclaw "$@"`, so these are the serve args; passing them explicitly keeps
# the bind address visible here rather than only in the image ENV above.
CMD ["serve", "--host", "0.0.0.0", "--port", "3000"]
