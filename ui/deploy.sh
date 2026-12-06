#!/bin/sh
set -eu

cd "$(dirname "$0")"

RG="video-annotator-robot"
APP="video-annotator-ui"

az containerapp up \
  --name "$APP" \
  --resource-group "$RG" \
  --source .

