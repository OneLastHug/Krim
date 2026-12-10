FROM mcr.microsoft.com/devcontainers/python:1-3.12-bookworm

# Remove stale Yarn apt repo bundled in the base image (expired GPG key 62D54FD4003F6525)
# so Dev Container features running `apt-get update` succeed cleanly.
RUN rm -f /etc/apt/sources.list.d/yarn.list /etc/apt/sources.list.d/yarn.sources
