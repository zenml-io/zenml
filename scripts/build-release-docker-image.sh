#!/usr/bin/env bash
# Builds one of the images published with every ZenML release or nightly from
# docker/base.Dockerfile and pushes all of its tags to Docker Hub.
#
# The image installs ZenML from PyPI, so the version must already be published
# there. The caller must be logged in to Docker Hub with push rights.
#
# Tags:
#   client:  <version>-py<X.Y>, plus <version> for the default Python version
#   server:  <version>
#   For final X.Y.Z releases the floating tags move too: py<X.Y> and latest
#   (latest only on the default Python version for the client image).
#   Nightly: <version>-py<X.Y>-nightly and py<X.Y>-nightly for the client,
#   <version>-nightly for the server.

set -euo pipefail

DOCKER_NAMESPACE="${DOCKER_NAMESPACE:-zenmldocker}"
# Python version whose client image also gets the plain `<version>` and
# `latest` tags, and the only one the server image is built for.
DEFAULT_PYTHON_VERSION="3.11"

usage() {
  cat <<'USAGE'
Usage:
  scripts/build-release-docker-image.sh \
    --target <client|server> \
    --python-version <X.Y> \
    --version <version> \
    [--nightly]
USAGE
}

TARGET=""
PYTHON_VERSION=""
VERSION=""
NIGHTLY="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target)
      TARGET="${2:-}"; shift 2;;
    --python-version)
      PYTHON_VERSION="${2:-}"; shift 2;;
    --version)
      VERSION="${2:-}"; shift 2;;
    --nightly)
      NIGHTLY="true"; shift;;
    -h|--help)
      usage; exit 0;;
    *)
      echo "Error: Unknown argument: $1" >&2
      usage; exit 1;;
  esac
done

if [[ -z "${TARGET}" || -z "${PYTHON_VERSION}" || -z "${VERSION}" ]]; then
  echo "Error: --target, --python-version and --version are required." >&2
  usage
  exit 1
fi

case "${TARGET}" in
  client) REPOSITORY="${DOCKER_NAMESPACE}/zenml";;
  server) REPOSITORY="${DOCKER_NAMESPACE}/zenml-server";;
  *)
    echo "Error: --target must be 'client' or 'server', got '${TARGET}'." >&2
    exit 1;;
esac

is_final_release="false"
if [[ "${VERSION}" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
  is_final_release="true"
fi

tags=()
if [[ "${NIGHTLY}" == "true" ]]; then
  if [[ "${TARGET}" == "client" ]]; then
    tags+=("${VERSION}-py${PYTHON_VERSION}-nightly" "py${PYTHON_VERSION}-nightly")
  else
    tags+=("${VERSION}-nightly")
  fi
elif [[ "${TARGET}" == "client" ]]; then
  tags+=("${VERSION}-py${PYTHON_VERSION}")
  if [[ "${PYTHON_VERSION}" == "${DEFAULT_PYTHON_VERSION}" ]]; then
    tags+=("${VERSION}")
  fi
  if [[ "${is_final_release}" == "true" ]]; then
    tags+=("py${PYTHON_VERSION}")
    if [[ "${PYTHON_VERSION}" == "${DEFAULT_PYTHON_VERSION}" ]]; then
      tags+=("latest")
    fi
  fi
else
  tags+=("${VERSION}")
  if [[ "${is_final_release}" == "true" ]]; then
    tags+=("latest")
  fi
fi

build_args=(
  --platform linux/amd64
  --build-arg "ZENML_VERSION=${VERSION}"
  --build-arg "PYTHON_VERSION=${PYTHON_VERSION}"
  --target "${TARGET}"
  -f docker/base.Dockerfile
)
if [[ "${NIGHTLY}" == "true" ]]; then
  build_args+=(--build-arg "ZENML_NIGHTLY=true")
fi
for tag in "${tags[@]}"; do
  build_args+=(-t "${REPOSITORY}:${tag}")
done

echo "Building ${REPOSITORY} with tags: ${tags[*]}"
docker build "${build_args[@]}" .

for tag in "${tags[@]}"; do
  docker push "${REPOSITORY}:${tag}"
done
