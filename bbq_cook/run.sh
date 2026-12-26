#!/usr/bin/env bashio
# shellcheck shell=bash
# BBQ Cook app entry point. Options (/data/options.json), the Supervisor token and the
# MQTT service are read by the app itself; this only logs and hands over to Python.
bashio::log.info "Starting BBQ Cook $(python3 -c 'import bbq; print(bbq.__version__)') (ingress port 8099, data in /data)"
if ! bashio::services.available "mqtt"; then
    bashio::log.notice "No MQTT broker (Mosquitto) found: BBQ Cook runs, but won't create Home Assistant entities."
fi
exec python3 -m bbq --host 0.0.0.0 --port 8099 --data /data
