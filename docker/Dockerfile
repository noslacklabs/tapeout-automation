# syntax=docker/dockerfile:1
# ChipAuto with the open toolchain and one open PDK, ready to run. Build from the repository root:
#   docker build -f docker/Dockerfile -t chipauto:ihp-sg13g2 .
#   docker build -f docker/Dockerfile --build-arg PDK=sky130A -t chipauto:sky130a .
#   docker build -f docker/Dockerfile --build-arg PDK=gf180mcuD -t chipauto:gf180mcud .
# Behind a TLS-intercepting proxy, pass its CA bundle as a build secret:
#   docker build --secret id=ca_bundle,src=/path/to/ca.crt --build-arg HTTPS_PROXY ... -f docker/Dockerfile .
# Base images are pinned by digest; tools by nix/flake.lock; Python packages by hash; the PDK by commit and digest.
# .dockerignore is an allow list: only what is named there can reach any stage.

FROM nixos/nix:2.34.6@sha256:e2fe74e96e965653c7b8f16ac64d1e56581c63c84d7fa07fb0692fd055cd06b0 AS tools
# Builds run as root without a daemon; the build env derivations are trivial, so no sandbox or build users are needed.
RUN printf 'experimental-features = nix-command flakes\nsandbox = false\nbuild-users-group =\n' >> /etc/nix/nix.conf
COPY nix /src/nix
COPY scripts/setup-open-toolchain.sh /src/scripts/setup-open-toolchain.sh
COPY tools/chipauto /src/tools/chipauto
RUN --mount=type=secret,id=ca_bundle,required=false \
    if [ -s /run/secrets/ca_bundle ]; then \
      export SSL_CERT_FILE=/run/secrets/ca_bundle NIX_SSL_CERT_FILE=/run/secrets/ca_bundle; \
    fi; \
    /src/scripts/setup-open-toolchain.sh /opt/chipauto none
# Keep only the packages the flow can load or run (1.5 of 3.4 GB); see the script for the rule.
COPY docker/runtime_store.py /src/docker/runtime_store.py
RUN READELF="$(nix build --no-link --print-out-paths path:/src/nix#build-tools)/bin/readelf" \
    && /opt/chipauto/tools/bin/python3 /src/docker/runtime_store.py --out /out --readelf "$READELF" \
         --tools /opt/chipauto/tools --lib /opt/chipauto/runtime-libs --also /opt/chipauto/venv

FROM tools AS pdk
ARG PDK=ihp-sg13g2
RUN --mount=type=secret,id=ca_bundle,required=false \
    if [ -s /run/secrets/ca_bundle ]; then \
      export SSL_CERT_FILE=/run/secrets/ca_bundle NIX_SSL_CERT_FILE=/run/secrets/ca_bundle; \
    fi; \
    /src/scripts/setup-open-toolchain.sh /opt/chipauto "$PDK" \
    && rm -rf /opt/chipauto/pdks/*/.git   # without it ChipAuto checks the PDK against its pinned digest

FROM debian:trixie-slim@sha256:110eb7328fd5fe79e6ffe98b9049db1d444f645f6978f5b3575aefdf998d4dea
ARG PDK=ihp-sg13g2
LABEL org.opencontainers.image.source="https://github.com/noslacklabs/tapeout-automation" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.description="RTL to a checked layout with ChipAuto, LibreLane 3.0.19 and the $PDK PDK"
COPY --from=tools /out/nix/store /nix/store
COPY --from=tools /opt/chipauto /opt/chipauto
COPY --from=pdk /opt/chipauto/pdks /opt/chipauto/pdks
COPY --from=pdk /opt/chipauto/toolchain.toml /opt/chipauto/env.sh /opt/chipauto/
# HOME is writable for any user, so "docker run --user" works and your files keep your owner.
ENV PATH=/opt/chipauto/venv/bin:/opt/chipauto/tools/bin:/usr/local/bin:/usr/bin:/bin \
    CHIPAUTO_TOOLCHAIN=/opt/chipauto/toolchain.toml \
    CHIPAUTO_HOME=/opt/chipauto \
    CHIPAUTO_PDK=$PDK \
    SSL_CERT_FILE=/opt/chipauto/tools/etc/ssl/certs/ca-bundle.crt \
    HOME=/tmp
RUN chipauto doctor --pdk "$PDK" > /dev/null
WORKDIR /work
CMD ["chipauto", "--help"]
