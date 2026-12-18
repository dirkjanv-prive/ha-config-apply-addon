# Changelog

## 0.4.0

- Knop-events gaan via een wachtrij naar een enkele worker; globaal slot zodat
  apply en export nooit tegelijk draaien. De websocket blijft tijdens lange runs
  gelezen (inclusief pings en reconnect). Dubbele drukken worden genegeerd met
  status "Bezig, druk genegeerd".
- Rollback sluit aan op de config-repo: `--rollback-on-mismatch` bij apply en
  `--rollback-last` als terugval (alleen met run-log van deze run); tolerant voor
  oudere scripts. `/data/last_sha` blijft bij falen ongewijzigd.
- Nieuwe optionele optie `notify_service`; meldt resultaat, korte sha en aantal
  unmanaged items (`--report-unmanaged`, `UNMANAGED_COUNT=N`; `UNMANAGED:`-regels
  worden nog herkend).
- GitHub-token niet meer in de git remote-URL: `GIT_ASKPASS`-helper en
  `GIT_TERMINAL_PROMPT=0`; token wordt uit logs gefilterd.
- Backups in `/data/repo/backups`: de 5 nieuwste per item blijven staan.
- Dockerfile: `websocket-client==1.8.0` en `pyyaml==6.0.2` vastgepind; `run.sh`
  met `set -euo pipefail`.
- Fix: de Authorization-headers in de REST-aanroepen zijn nu `Bearer <token>`.
- Tests (pytest), ruff, GitHub Actions en Dependabot toegevoegd.
- Export naar main is bewust ongewijzigd.
