#!/usr/bin/env bash
set -Eeuo pipefail

readonly repo_url="git@github.com:Sandeep123-spec/Data-Discovery.git"
readonly install_root="/opt/omes"
readonly releases_dir="${install_root}/releases"
readonly current_link="${install_root}/current"
readonly health_url="http://127.0.0.1:8080/api/health/ready"
commit="${1:-}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this deployment script as root through AWS Systems Manager." >&2
  exit 2
fi
if [[ ! "${commit}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Expected a full 40-character lowercase Git commit SHA." >&2
  exit 2
fi
if [[ ! -x /opt/omes/venv/bin/python || ! -f /etc/systemd/system/omes.service ]]; then
  echo "Bootstrap the OMES virtual environment and systemd service before deploying." >&2
  exit 2
fi

release_dir="${releases_dir}/${commit}"
previous_release=""
if [[ -L "${current_link}" ]]; then
  previous_release="$(readlink -f "${current_link}" || true)"
fi

install -d -o omes -g omes -m 0750 "${releases_dir}"
if [[ ! -d "${release_dir}/.git" ]]; then
  if [[ -e "${release_dir}" ]]; then
    echo "Release path exists but is not a Git checkout: ${release_dir}" >&2
    exit 1
  fi
  temp_dir="$(mktemp -d "${releases_dir}/.${commit}.XXXXXX")"
  chown omes:omes "${temp_dir}"
  cleanup() {
    if [[ -n "${temp_dir:-}" && -d "${temp_dir}" ]]; then
      rm -rf -- "${temp_dir}"
    fi
  }
  trap cleanup EXIT
  runuser -u omes -- git init --quiet "${temp_dir}"
  runuser -u omes -- git -C "${temp_dir}" remote add origin "${repo_url}"
  runuser -u omes -- git -C "${temp_dir}" fetch --quiet --depth 1 origin "${commit}"
  runuser -u omes -- git -C "${temp_dir}" checkout --quiet --detach FETCH_HEAD
  actual_commit="$(runuser -u omes -- git -C "${temp_dir}" rev-parse HEAD)"
  if [[ "${actual_commit}" != "${commit}" ]]; then
    echo "Fetched commit did not match requested commit." >&2
    exit 1
  fi
  mv -- "${temp_dir}" "${release_dir}"
  temp_dir=""
  trap - EXIT
else
  actual_commit="$(runuser -u omes -- git -C "${release_dir}" rev-parse HEAD)"
  if [[ "${actual_commit}" != "${commit}" ]]; then
    echo "Existing release has unexpected commit ${actual_commit}." >&2
    exit 1
  fi
fi

if [[ ! -x "${release_dir}/.venv/bin/uvicorn" ]]; then
  runuser -u omes -- /opt/omes/venv/bin/python -m venv "${release_dir}/.venv"
fi
runuser -u omes -- "${release_dir}/.venv/bin/python" -m pip install \
  --disable-pip-version-check --requirement "${release_dir}/requirements.txt"

switch_release() {
  local target="$1"
  ln -sfn -- "${target}" "${current_link}.next"
  mv -Tf -- "${current_link}.next" "${current_link}"
}

rollback() {
  echo "Deployment health check failed; restoring the previous release." >&2
  if [[ -n "${previous_release}" && -d "${previous_release}" ]]; then
    switch_release "${previous_release}"
    systemctl restart omes || true
  else
    systemctl stop omes || true
  fi
  journalctl -u omes -n 100 --no-pager >&2 || true
}

switch_release "${release_dir}"
if ! systemctl daemon-reload || ! systemctl enable omes; then
  rollback
  exit 1
fi
if ! systemctl restart omes; then
  rollback
  exit 1
fi

for attempt in $(seq 1 60); do
  if curl --fail --silent "${health_url}"; then
    echo
    echo "Deployed ${commit} successfully."
    exit 0
  fi
  sleep 2
done

rollback
exit 1