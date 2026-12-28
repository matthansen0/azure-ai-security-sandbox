#!/usr/bin/env sh
set -eu

subscription="${AZURE_SUBSCRIPTION_ID:?Select an azd subscription before provisioning}"
group="rg-${AZURE_ENV_NAME:?Select an azd environment before provisioning}"

exists=$(az group exists --name "$group" --subscription "$subscription" -o tsv)
case "$exists" in
  false) exit 0 ;;
  true) ;;
  *) printf 'Unable to verify whether %s exists: %s\n' "$group" "$exists" >&2; exit 1 ;;
esac

script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
parameters=$(az bicep build-params --file "$script_dir/../infra/private-storage-target.bicepparam" --stdout)
target=$(printf '%s' "$parameters" | jq -er '.parametersJson | fromjson | .parameters.environment.value | select(length > 0)')
expected=$(printf '%s' "$parameters" | jq -er '.parametersJson | fromjson | .parameters.subnet.value | select(length > 0)')
existing=$(az containerapp env list --resource-group "$group" --subscription "$subscription" \
  --query "[?name == '$target'].{subnet:properties.vnetConfiguration.infrastructureSubnetId} | [0]" -o json)
actual=$(printf '%s' "${existing:-null}" | jq -er 'if . == null then "" else (.subnet | if . == null or . == "" then "no-vnet" else . end) end')

if [ -n "$actual" ] && [ "$(printf '%s' "$actual" | tr '[:upper:]' '[:lower:]')" != "$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]')" ]; then
  printf 'Cannot provision private Blob Storage in %s: %s uses %s; expected %s.\n' \
    "$group" "$target" "$actual" "$expected" >&2
  printf 'Select a new azd environment before provisioning. The existing environment was not changed.\n' >&2
  exit 1
fi
