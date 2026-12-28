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

legacy=$(az containerapp env list --resource-group "$group" --subscription "$subscription" \
  --query "[?starts_with(name, 'cae-') && not_null(properties.vnetConfiguration.infrastructureSubnetId, '') == ''].name" -o tsv)
if [ -n "$legacy" ]; then
  printf 'Cannot provision private Blob Storage in %s: Container Apps environment %s has no VNet integration.\n' \
    "$group" "$legacy" >&2
  printf 'Select a new azd environment before provisioning. The existing environment was not changed.\n' >&2
  exit 1
fi
