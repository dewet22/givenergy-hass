# givenergy-hass

Home Assistant custom integration (not an addon) for GivEnergy inverters. Depends on
givenergy-modbus as its core library.

## Purpose
- Exposes inverter state and controls as Home Assistant entities
- Polls the inverter directly over local Modbus TCP (no cloud required)
- Integration domain: `givenergy_local` — governs all entity/config IDs

## Structure
- `custom_components/givenergy_local/` — all integration code
- `coordinator.py` — DataUpdateCoordinator; centralises all Modbus polling via
  `client.refresh()` + `client.load_config()` (full refresh every N ticks)
- `sensor.py`, `number.py`, `select.py`, `switch.py`, `time.py` — entity platforms
- `config_flow.py` — UI setup (IP, port, scan interval)
- `dashboard.py` — `generate_dashboard` service (deprecated; scheduled for removal); produces a Lovelace YAML file
- `www/` — bundled frontend assets (e.g. `ge-cell-heatmap.js`) served at `/local/`

## Key Notes
- Depends on givenergy-modbus — mind breaking changes in that library
- Home Assistant custom integration conventions apply (config flow, entity registry, etc.)
- Requires HA 2026.10+ (hacs.json), Python 3.14.2+
- Changes to entity names/IDs are breaking for existing HA installations
- Be conservative with polling frequency — querying too often disrupts cloud metrics
  (device address 0x11 is the EMS; its interaction with the GivEnergy cloud is a known
  sensitivity)
- Passive mode was removed in v1.3.37 (#253) — all entries poll actively; a legacy
  `passive` key in entry data is deliberately inert. Concurrent active clients at
  30-second intervals are well within what the hardware handles.

## Entity gating patterns
Two conditional-creation patterns exist in `async_setup_entry`; follow them when adding
entities that only apply to certain plant topologies:

```python
# EMS-only entities (time slots, SoC targets, Flexi EMS switch)
if coordinator.data.ems is not None:
    ...

# AC-coupled-only entities (AC charge/discharge limits)
caps = coordinator.data.capabilities
if caps is not None and caps.is_ac_coupled and not caps.is_three_phase:
    ...
```

## Working conventions

### Imports
- `EntityCategory` must be imported from `homeassistant.const`, and `DeviceInfo` from
  `homeassistant.helpers.device_registry` — **not** `homeassistant.helpers.entity`,
  whose re-exports trigger a mypy `attr-defined` error.

### Dependency pin
The givenergy-modbus version constraint lives in **two files that must stay in sync**:
- `custom_components/givenergy_local/manifest.json` (`requirements`)
- `pyproject.toml` (`dependencies`)

After editing either, run `uv sync --refresh-package givenergy-modbus` to regenerate
`uv.lock`. The `--refresh` flag avoids stale-cache "only <=X available" errors.

### mypy baseline
The integration is **mypy-clean (0 errors)** under strict mode, enforced by the `mypy`
job in `validate.yml` and a prek `uv run mypy` local hook. Keep it clean — fix type
errors at the source rather than adding `# type: ignore`. The one justified ignore is
`http.py`'s `HomeAssistantView` import, which HA doesn't re-export from any public path.

### Repo boundaries
This repo has its own dedicated agent. The sister repos **givenergy-modbus** and
**givenergy-cli** each have their own agents too. If a task requires a change in a sister
repo, do not reach into that repo directly. Instead, **file a GitHub issue on the sister
repo** specifying the API boundary the integration will depend on. Use these headings in
the body: **What the integration needs** (the symbols/behaviours, described by outcome —
not implementation-prescriptive), **Must not regress** (existing behaviour the integration
already relies on), **Deferred / out of scope**, and **Evidence** (link the originating
hass issue plus any captures/probe data). Cross-link the hass-side issue both ways. Park
the hass-side change and wait for the sister repo's pre-release before wiring it up here.

Public-text rules apply: these issues are public OSS, so draft the body and get sign-off
before filing, and redact real serial numbers / network details from captures.

## Release track

- **`main`** — the only release line. Each release exact-pins a givenergy-modbus
  version (`==X.Y.Z`); the current pin is in `pyproject.toml`. Pre-releases use
  `rcN`/`aN`/`bN` suffixes.

The **`v1.0`** maintenance line (1.0.x, pinned to givenergy-modbus 2.0.x) was retired
in August 2026, its last release being v1.0.4 in May. Its tags and releases stay
published, so existing installs are unaffected — there is simply no branch to cut
further 1.0.x patches from, and the dependency bumper no longer routes to one.

Releases are **tag-driven**: push an annotated `v*` tag and `release.yml` builds and
publishes the HACS zip. The tag message becomes the release blurb. A lightweight
(non-annotated) tag will fail the workflow. Pushing tags and merging PRs requires
explicit user confirmation — do not do either without it.

## PR workflow
- Every PR gets a local adversarial review before merge: run the `adversarial-review`
  skill against the branch (the skill chooses the reviewer and strength, and judges
  against `.review-bar.md`), and work through every finding — fix it or rebut it with
  evidence — until it comes back clear.
  That is the review; do not wait on the Codex bot's in-PR review (it is unreliable and
  no longer the gate).
- If a bot reviewer (Codex, CodeRabbit) does leave inline comments, use the
  `/address-review` skill to work through them (reply to each thread and resolve) rather
  than ad-hoc `gh api` calls.
- For any text posted in public under the user's name (issue comments, tag messages, PR
  bodies), show a draft and wait for explicit sign-off before posting or creating the
  artefact.
- Documentation-only changes (README, comments, no code/test impact) can be
  straight-merged without a PR.

## Testing
- `uv run pytest` — uses pytest-homeassistant-custom-component
- `uv run mypy custom_components` — strict mode; must stay clean (0 errors), gated in CI and prek
- Run `uv run ruff check --fix && uv run ruff format` before committing
