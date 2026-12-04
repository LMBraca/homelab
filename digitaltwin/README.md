# Home Assistant (folder `digitaltwin/`)

Only Home Assistant runs from this compose project now. The Digital Twin API/viewer,
Zigbee2MQTT and Mosquitto were removed on 2026-12-04, along with the simulated
`sim_*` helper entities and template lights/lock/sensors (the old compose file is
`docker-compose.yml.bak-20261204-cleanup`).

| Service | Port | URL |
|---|---|---|
| Home Assistant | 8123 | http://100.87.156.88:8123 |

```
cd /opt/homelab/digitaltwin
docker compose ps
docker restart homeassistant    # after config changes
docker logs homeassistant --tail=100
```
