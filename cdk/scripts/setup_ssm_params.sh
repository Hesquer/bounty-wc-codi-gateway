#!/usr/bin/env bash
# Interactive helper to populate AWS SSM Parameter Store SecureString secrets
# for the CoDi payment gateway without ever committing secrets to git.

set -euo pipefail

REGION="${AWS_REGION:-${CDK_DEFAULT_REGION:-us-east-1}}"
PREFIX="${SSM_PARAM_PREFIX:-/codi-gateway}"
PREFIX="/${PREFIX#/}"
PREFIX="${PREFIX%/}"
if [[ -z "${PREFIX}" ]]; then
  PREFIX="/codi-gateway"
fi

if ! command -v aws >/dev/null 2>&1; then
  echo "Error: aws CLI is not installed or not in PATH." >&2
  exit 1
fi

generate_token() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c "import secrets; print(secrets.token_hex(32))"
  else
    echo "Error: neither openssl nor python3 is available to generate random secrets." >&2
    exit 1
  fi
}

read_secret_value() {
  local env_var="$1"
  local prompt_label="$2"
  local allow_generate="$3"
  local current="${!env_var:-}"

  if [[ -n "${current}" ]]; then
    printf 'Using %s from environment.\n' "${env_var}" >&2
    printf '%s' "${current}"
    return 0
  fi

  local input=""
  if [[ "${allow_generate}" == "true" ]]; then
    read -r -s -p "Enter ${prompt_label} (leave empty to auto-generate): " input
    echo >&2
    if [[ -z "${input}" ]]; then
      input="$(generate_token)"
      printf 'Auto-generated random value for %s.\n' "${env_var}" >&2
    fi
  else
    while [[ -z "${input}" ]]; do
      read -r -s -p "Enter ${prompt_label}: " input
      echo >&2
      if [[ -z "${input}" ]]; then
        echo "${env_var} cannot be empty." >&2
      fi
    done
  fi

  printf '%s' "${input}"
}

put_ssm_secure_string() {
  local name="$1"
  local value="$2"
  aws ssm put-parameter \
    --region "${REGION}" \
    --name "${name}" \
    --type "SecureString" \
    --value "${value}" \
    --overwrite >/dev/null
  echo "Stored SecureString parameter: ${name} (region: ${REGION})"
}

echo "Configuring CoDi Gateway secrets in SSM Parameter Store (prefix: ${PREFIX}, region: ${REGION})"

PEY_API_KEY_VAL="$(read_secret_value PEY_API_KEY "PEY_API_KEY (from Pey dashboard)" "false")"
PEY_WEBHOOK_SECRET_VAL="$(read_secret_value PEY_WEBHOOK_SECRET "PEY_WEBHOOK_SECRET (whsec_... from Pey webhook settings)" "false")"
if [[ "${PEY_WEBHOOK_SECRET_VAL}" != whsec_* ]]; then
  echo "Warning: PEY_WEBHOOK_SECRET does not start with 'whsec_'. Proceeding anyway." >&2
fi
GATEWAY_API_TOKEN_VAL="$(read_secret_value GATEWAY_API_TOKEN "GATEWAY_API_TOKEN (shared WooCommerce -> Gateway token)" "true")"
CALLBACK_HMAC_SECRET_VAL="$(read_secret_value CALLBACK_HMAC_SECRET "CALLBACK_HMAC_SECRET (shared Gateway -> WooCommerce HMAC secret)" "true")"

put_ssm_secure_string "${PREFIX}/pey-api-key" "${PEY_API_KEY_VAL}"
put_ssm_secure_string "${PREFIX}/pey-webhook-secret" "${PEY_WEBHOOK_SECRET_VAL}"
put_ssm_secure_string "${PREFIX}/gateway-api-token" "${GATEWAY_API_TOKEN_VAL}"
put_ssm_secure_string "${PREFIX}/callback-hmac-secret" "${CALLBACK_HMAC_SECRET_VAL}"

echo
echo "Done. All 4 SSM SecureString parameters are configured under ${PREFIX}/."
echo "To inspect a stored value later without exposing it in shell history:"
echo "  aws ssm get-parameter --region ${REGION} --name ${PREFIX}/gateway-api-token --with-decryption --query Parameter.Value --output text"
