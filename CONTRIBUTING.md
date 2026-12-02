# Contributing to BIOMERO

Thanks for helping! The process, code style and licence terms shared by all
NL-BIOMERO repositories are in the
[NL-BIOMERO contributing guide](https://github.com/NL-BioImaging/NL-BIOMERO/blob/master/CONTRIBUTING.md);
this page adds what is specific to the BIOMERO core library.

## TL;DR

- Open or pick an issue first; one pull request per piece of functionality,
  with `Closes #<n>` in the description.
- Add or update tests with every fix and feature; CI must pass, and coverage
  should go up, not down.
- Follow the code style in the shared guide; AI agents can apply it for you.
- Every pull request gets an independent review, then a maintainer approves
  and merges it.
- AI agents are welcome and encouraged; you are accountable for what you
  submit.
- Releases are cut by maintainers; the GitHub release tag is the version.
- Your contribution is licensed under the licence of the repository you
  contribute to (here Apache-2.0, see [LICENSE](LICENSE)); there is no CLA.

## How BIOMERO fits together

This repository is the BIOMERO core: a Python library (`biomero/`, notably
`slurm_client.py`) that runs bioimage-analysis workflows on Slurm clusters. It
does not own OMERO connections or the web UI. The library is used by
[biomero-scripts](https://github.com/NL-BioImaging/biomero-scripts) (OMERO
scripts) and [OMERO.biomero](https://github.com/NL-BioImaging/OMERO.biomero)
(OMERO.web plugin). Workflow state is event sourced: workflows, tasks and jobs
are stored as events and replayed into aggregates and SQL projections. The
[developer documentation](https://nl-bioimaging.github.io/biomero/) explains
the design in detail.

## Development setup

You need Python 3.11 or newer. Create a virtual environment and install the
library in editable mode with the test dependencies:

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
python -m pip install --editable ".[test]"
```

## Tests

```bash
python -m pytest tests/unit/ --cov=biomero --cov-report=xml   # what CI runs
python -m pytest tests/unit/test_slurm_client.py -q           # one file
```

New tests follow the existing fixtures in `tests/unit/` (see
`tests/unit/test_slurm_client.py`). Integration tests under `tests/integration/`
need extra services and are optional locally.

## Documentation

The documentation is Sphinx, in `docs/`:

```bash
python -m pip install -r docs/requirements.txt
python -m sphinx -b html docs docs/_build/html
```

Update the documentation in the same pull request as the change it describes.

## What CI checks

Every pull request runs, on Linux and Windows:

- the unit tests (Python 3.11 and 3.13), and the Sphinx documentation build;
- flake8: a blocking check for syntax errors, plus an advisory full-tree run;
- the change in test coverage, reported by Coveralls.

Open pull requests also add flake8 annotations on the files you changed
([#143](https://github.com/NL-BioImaging/biomero/pull/143)) and a check of the
citation metadata ([#144](https://github.com/NL-BioImaging/biomero/pull/144)).

## Specifics of this library

- **Configuration order**: code default, then `slurm-config.ini`, then an
  environment variable. Settings are resolved in one place,
  `_get_config_value()`; do not read the environment elsewhere. A new setting
  also goes into the sample `resources/slurm-config.ini` and the docs.
- **Event-store compatibility**: events stored by earlier releases must keep
  replaying. Add new events rather than changing existing ones, never rename or
  remove event classes or their attributes, and give new parameters defaults.
  `tests/replay/` replays recorded histories of past releases.
- **Releases**: maintainers publish them with a GitHub release; biomero-scripts
  and OMERO.biomero release alongside and depend on the published package, so a
  change to a contract they use (events, constants, public signatures) needs
  coordination.

## Licence

BIOMERO core is licensed under the [Apache License 2.0](LICENSE).
