# HA Config Apply: add-on

Past je GitHub-gehoste Home Assistant-config toe wanneer je op een knop drukt.

## Wat het doet

De add-on luistert op knop-drukken in Home Assistant en voert dan één van deze
acties uit (er wordt niet gepolld):

- **Config toepassen** (`input_button.config_toepassen`): haalt de nieuwste
  `desired/` op en past de gewijzigde dashboards/automations toe via
  `apply_ha.py`, met verificatie achteraf. Spiegelt daarnaast
  `desired/packages/*.yaml` naar `<HA-config>/gitops_packages/` (helpers via
  GitOps) en roept `homeassistant.reload_all` aan als er iets wijzigde.
- **Config exporteren naar main** (`input_button.config_exporteren_naar_main`):
  leest de live HA-staat via `export_ha.py` en commit + pusht die **rechtstreeks
  naar `main`**.
- **Config exporteren naar branch** (`input_button.config_exporteren_naar_branch`):
  idem, maar commit naar een nieuwe `drift/<datum-tijd>`-branch en **opent een
  Pull Request**, zodat je de drift eerst kunt reviewen.

De status van de laatste actie komt in een tekstveld.

## Waarom dit veilig is

- Praat met Home Assistant via de **Supervisor-proxy**, dus **geen los HA-token**
  nodig en **Protection mode kan aan blijven** (geen root/Docker-socket).
- Er komt geen schrijftoegang tot HA van buiten je netwerk bij; export **leest**
  HA en **schrijft** naar GitHub.
- Apply maakt vooraf een snapshot (rollback). Export-naar-branch is reviewbaar
  via een PR.

> **Let op: token-rechten:** alleen *apply* volstaat met een **alleen-lezen**
> GitHub-token. De **export**-knoppen hebben een **read-write** token nodig
> (Contents: Read and write, en Pull requests: Read and write voor de PR-variant),
> gescoped op alleen deze ene repo.

## Configuratie

| Optie | Betekenis |
|-------|-----------|
| `github_repo` | `owner/repo`, bijv. `dirkjanv-prive/home-assistant-config` |
| `github_ref` | branch, meestal `main` |
| `github_token` | fine-grained PAT; **read-only** volstaat voor apply, **read-write** (Contents + Pull requests) nodig voor export |
| `button_entity` | apply-knop, bijv. `input_button.config_toepassen` |
| `export_main_button` | export-naar-main knop (leeg = uit) |
| `export_branch_button` | export-naar-branch knop (leeg = uit) |
| `status_entity` | tekstveld voor de status |
| `apply_scope` | `changed` (alleen nieuwe wijzigingen) of `all` |
| `git_name` / `git_email` | commit-identiteit voor export |
| `notify_service` | optioneel: bijv. `notify.mobile_app_xxx` of `persistent_notification.create`; krijgt het resultaat, de korte commit-sha en het aantal unmanaged items (leeg = uit, standaard uit) |

## Benodigde helpers in HA

Maak deze helpers aan (Instellingen → Apparaten & Services → Helpers):

- **Knop** "Config toepassen" → `input_button.config_toepassen`
- **Knop** "Config exporteren naar main" → `input_button.config_exporteren_naar_main`
- **Knop** "Config exporteren naar branch" → `input_button.config_exporteren_naar_branch`
- **Tekst** "Config apply status" → `input_text.config_apply_status`

Zet daarna de knop-kaarten en het statusveld op een dashboard. Voorbeeld:

```yaml
type: vertical-stack
cards:
  - type: button
    name: Config toepassen
    icon: mdi:cloud-download
    tap_action:
      action: perform-action
      perform_action: input_button.press
      target:
        entity_id: input_button.config_toepassen
  - type: entity
    entity: input_text.config_apply_status
    name: Status
```

## Installatie

1. Voeg de repository toe in HA: Instellingen → Add-ons → Add-on Store → ⋮ →
   Repositories → `https://github.com/dirkjanv-prive/ha-config-apply-addon`.
2. Installeer **HA Config Apply**.
3. Vul bij Configuratie de opties in (vooral `github_token`).
4. Start de add-on.

## Een alleen-lezen GitHub-token maken

GitHub → Settings → Developer settings → **Fine-grained tokens** → Generate:
- **Resource owner**: jouw account
- **Repository access**: Only select repositories → `home-assistant-config`
- **Permissions** → Repository permissions → **Contents: Read-only**

Plak het token in de add-on-optie `github_token`.

## Helpers via GitOps (packages)

Vanaf v0.3.0 kunnen ook **helpers** (input_*, template-sensoren/-lichten,
groepen, light-groepen, ...) via de repo beheerd worden. Zet een package-YAML in
`desired/packages/<naam>.yaml`; de apply-knop spiegelt die naar
`<HA-config>/gitops_packages/`.

Eenmalige setup (naast het updaten van de add-on):

1. De add-on heeft nu `homeassistant_config:rw` nodig; bevestig de toegang bij
   de update.
2. Voeg in `configuration.yaml` toe (samenvoegen als je al `homeassistant:` hebt):

   ```yaml
   homeassistant:
     packages: !include_dir_named gitops_packages
   ```

**Reload vs restart:** `homeassistant.reload_all` activeert de meeste helpers
zonder herstart. Een `light:`-platform-groep wordt pas na een volledige
HA-herstart opgepikt.

## Robuustheid (vanaf v0.4.0)

- **Wachtrij en slot:** knop-drukken komen in een wachtrij en worden door precies
  een worker verwerkt. Apply en export draaien nooit tegelijk. De verbinding met
  HA blijft tijdens een lange run gewoon bediend. Drukt je nogmaals op dezelfde
  knop terwijl die actie loopt of al in de wachtrij staat, dan wordt de druk
  genegeerd en toont de status "Bezig, druk genegeerd". Een andere actie wordt
  achter het lopende werk in de wachtrij gezet.
- **Automatische rollback:** de add-on leest `apply_ha.py --help` en gebruikt wat
  het script biedt. Met `--rollback-on-mismatch` verifieert en herstelt het script
  zelf; de add-on herstelt dan niet nog eens. Zonder die vlag roept de add-on na
  een mislukte verify `--rollback-last` aan, maar alleen als deze run echt
  wijzigingen verwerkte (anders zou een oud run-log worden teruggedraaid). Na een
  halverwege gecrashte apply wordt bewust niet teruggedraaid. De status vermeldt
  of de rollback is uitgevoerd, niet beschikbaar was, overgeslagen of mislukte.
  In al die gevallen wordt `/data/last_sha` **niet** bijgewerkt.
- **Notificaties en unmanaged:** na een geslaagde apply draait de add-on
  `apply_ha.py --report-unmanaged` (alleen lezen) en leest de regel
  `UNMANAGED_COUNT=N`. Oudere scripts met `UNMANAGED:`-regels worden nog herkend.
  Met `notify_service` ingesteld volgt naast het statusveld ook een melding met
  resultaat, korte sha en dat aantal.- **Token-hygiene:** het GitHub-token staat niet meer in de remote-URL en dus niet
  in /data/repo/.git/config. Git krijgt het via een tijdelijk GIT_ASKPASS-script
  (mode 700) dat het token uit de omgeving leest; GIT_TERMINAL_PROMPT=0 staat
  aan. Een oude URL met token wordt bij de volgende run opgeschoond. Het token
  wordt uit logs en foutmeldingen gefilterd.
- **Backups:** na elke run blijven in /data/repo/backups de 5 nieuwste per
  itemnaam over. Bestanden of mappen met de vorm <naam>-<jjjjmmdd>-<uumm...>
  worden gegroepeerd; alles wat daar niet op past blijft ongemoeid.
- **Export naar main** is ongewijzigd: een bewuste handmatige actie.

## Ontwikkelen

pip install -r requirements-dev.txt, dan uff check . en pytest.
