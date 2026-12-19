# syntax=docker/dockerfile:1
# chipflow with the open toolchain (LibreLane 3.0.19 on IHP SG13G2). Build from the repository root:
#   docker build -f docker/Dockerfile -t chipflow-open .
#   docker run --rm -v "$PWD:/work" chipflow-open chipflow build projects/counter-ihp/chip.toml
# Behind a TLS-intercepting proxy, pass its CA bundle as a build secret:
#   docker build --secret id=ca_bundle,src=/path/to/ca.crt --build-arg HTTPS_PROXY ... -f docker/Dockerfile .
# The base image is pinned by digest; tools by nix/flake.lock; Python packages by hash; the PDK by commit.
FROM nixos/nix:2.34.6@sha256:e2fe74e96e965653c7b8f16ac64d1e56581c63c84d7fa07fb0692fd055cd06b0

# Builds run as root without a daemon; the build env derivations are trivial, so no sandbox is needed.
RUN printf 'experimental-features = nix-command flakes\nsandbox = false\n' >> /etc/nix/nix.conf

COPY nix /src/nix
COPY scripts/setup-open-toolchain.sh /src/scripts/setup-open-toolchain.sh
COPY tools/chipflow /src/tools/chipflow

RUN --mount=type=secret,id=ca_bundle,required=false \
    if [ -s /run/secrets/ca_bundle ]; then \
      export SSL_CERT_FILE=/run/secrets/ca_bundle NIX_SSL_CERT_FILE=/run/secrets/ca_bundle; \
    fi; \
    /src/scripts/setup-open-toolchain.sh /opt/chipflow \
    && nix-collect-garbage >/dev/null \
    && rm -rf /root/.cache

ENV PATH=/opt/chipflow/venv/bin:/opt/chipflow/tools/bin:/root/.nix-profile/bin:/nix/var/nix/profiles/default/bin:/usr/bin:/bin \
    CHIPFLOW_TOOLCHAIN=/opt/chipflow/librelane-ihp.toml \
    SSL_CERT_FILE=/opt/chipflow/tools/etc/ssl/certs/ca-bundle.crt
WORKDIR /work
CMD ["chipflow", "--help"]
