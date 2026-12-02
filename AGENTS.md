# biomero

BIOMERO core: the Python library (`biomero/`, notably `slurm_client.py`) that
runs bioimage-analysis workflows on Slurm/HPC clusters with durable, event-sourced
workflow state. It does not own OMERO connections or the web UI.

## Read first

1. [`CONTRIBUTING.md`](CONTRIBUTING.md): setup, test, docs and CI commands, and
   the component specifics every contributor needs.
2. Shared rules for all component repositories:
   <https://github.com/NL-BioImaging/NL-BIOMERO/blob/master/.agents/skills/nl-biomero-engineering/SKILL.md>
3. Independent PR review procedure:
   <https://github.com/NL-BioImaging/NL-BIOMERO/blob/master/.agents/skills/nl-biomero-review/SKILL.md>
4. This repository's development rules (ownership and boundaries, config
   precedence, testing, documentation, release notes):
   [`.agents/skills/biomero-dev/SKILL.md`](.agents/skills/biomero-dev/SKILL.md)
   and the `references/` it routes to.

## Layout

- `biomero/`: the library (Slurm client, event sourcing, projections, constants).
- `resources/`: sample `slurm-config.ini`.
- `tests/unit/`, `tests/integration/`, `tests/replay/`: pytest suites.
- `docs/`: Sphinx documentation (`docs/requirements.txt` lists its dependencies).
- `pyproject.toml`: dependencies and the `test` and `full` extras.
- `.github/workflows/`: tests, docs build and package release.

## Agent notes

- Commands to install, test, lint and build the docs are in `CONTRIBUTING.md`.
- Lint locally like CI (advisory): `flake8 biomero tests --count --exit-zero --max-complexity=10 --max-line-length=127 --statistics`

## Related repositories

NL-BIOMERO (deployment stack), biomero-scripts, BIOMERO.importer, OMERO.biomero,
BIOMERO.shallower, biomero-schema, BIOMERO.ZarrViewer, all under
<https://github.com/NL-BioImaging>. Each has its own `AGENTS.md`.
