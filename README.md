# <img src="https://raw.githubusercontent.com/NL-BioImaging/OMERO.biomero/refs/tags/v1.2.1/webapp/src/img/biomero-logo.svg" alt="BIOMERO" height="28" style="height:28px; width:auto; vertical-align:middle;"> BIOMERO — BioImage Analysis in OMERO
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0) [![Project Status: Active](https://www.repostatus.org/badges/latest/active.svg)](https://www.repostatus.org/#active) [![DOI](https://zenodo.org/badge/638954891.svg)](https://zenodo.org/badge/latestdoi/638954891) [![PyPI - Version](https://img.shields.io/pypi/v/biomero)](https://pypi.org/project/biomero/) [![PyPI - Python Versions](https://img.shields.io/pypi/pyversions/biomero)](https://pypi.org/project/biomero/) ![Slurm](https://img.shields.io/badge/Slurm-21.08%20%E2%80%93%2025.05-blue.svg) ![OMERO](https://img.shields.io/badge/OMERO-5.6.8-blue.svg) [![fair-software.eu](https://img.shields.io/badge/fair--software.eu-%E2%97%8F%20%20%E2%97%8F%20%20%E2%97%8F%20%20%E2%97%8F%20%20%E2%97%8F-green)](https://fair-software.eu) [![OpenSSF Best Practices](https://bestpractices.coreinfrastructure.org/projects/7530/badge)](https://bestpractices.coreinfrastructure.org/projects/7530) [![Sphinx build](https://github.com/NL-BioImaging/biomero/actions/workflows/sphinx.yml/badge.svg?branch=main)](https://github.com/NL-BioImaging/biomero/actions/workflows/sphinx.yml) [![pages-build-deployment](https://github.com/NL-BioImaging/biomero/actions/workflows/pages/pages-build-deployment/badge.svg)](https://github.com/NL-BioImaging/biomero/actions/workflows/pages/pages-build-deployment) [![python-package build](https://github.com/NL-BioImaging/biomero/actions/workflows/python-package.yml/badge.svg)](https://github.com/NL-BioImaging/biomero/actions/workflows/python-package.yml) [![python-publish build](https://github.com/NL-BioImaging/biomero/actions/workflows/python-publish.yml/badge.svg)](https://github.com/NL-BioImaging/biomero/actions/workflows/python-publish.yml) [![Coverage Status](https://coveralls.io/repos/github/NL-BioImaging/biomero/badge.svg?branch=main)](https://coveralls.io/github/NL-BioImaging/biomero?branch=main)

> 🚀 **This package is part of <img src="https://raw.githubusercontent.com/NL-BioImaging/OMERO.biomero/refs/tags/v1.2.1/webapp/src/img/biomero-logo.svg" alt="BIOMERO" height="16" style="height:16px; width:auto; vertical-align:middle;"> BIOMERO 2.0** — For complete deployment and FAIR infrastructure setup, start with the [**NL-BIOMERO Documentation**](https://nl-bioimaging.github.io/NL-BIOMERO/) 📖

The **BIOMERO** framework, for **B**io**I**mage analysis in **OMERO**, allows you to run (FAIR) bioimage analysis workflows directly from OMERO on a high-performance compute (HPC) cluster, remotely through SSH.

This repository holds the BIOMERO Python library, `biomero` (also known as **BIOMERO.analyzer**). It is the analysis engine of the <img src="https://raw.githubusercontent.com/NL-BioImaging/OMERO.biomero/refs/tags/v1.2.1/webapp/src/img/biomero-logo.svg" alt="BIOMERO" height="16" style="height:16px; width:auto; vertical-align:middle;"> BIOMERO 2.0 stack: it connects an OMERO processor to a Slurm cluster over SSH and runs containerized (FAIR) workflows with durable, event-sourced workflow tracking. The other components of the stack are:

- **[BIOMERO.scripts](https://github.com/NL-BioImaging/biomero-scripts)**: OMERO scripts that use this library to run workflows from OMERO
- **[BIOMERO.importer](https://github.com/NL-BioImaging/BIOMERO.importer)**: automated data import service
- **[BIOMERO.shallower](https://github.com/NL-BioImaging/BIOMERO.shallower)**: shared local and remote shallow-Zarr result normalization
- **[OMERO.biomero](https://github.com/NL-BioImaging/OMERO.biomero)**: modern web interface plugin for OMERO.web
- **[NL-BIOMERO](https://github.com/NL-BioImaging/NL-BIOMERO)**: the containerized deployment stack and its [documentation](https://nl-bioimaging.github.io/NL-BIOMERO/) (start reading here)

Every workflow run is uniquely identifiable and tracked in a database, and its results are accessible directly in OMERO.

What BIOMERO 2.0 adds to the 1.x scripts-only setup:

| Feature | BIOMERO 1.x | BIOMERO 2.0 |
|---------|------------|-------------|
| Workflow Tracking | Logs only | Full database events |
| Interface | Scripts only | Modern web plugin + scripts |
| Progress Monitoring | Manual | Live dashboards |
| Job History | None | Complete execution history |
| Analytics | None | Integrated Metabase |

![OMERO-Figure1_Overview_v5](https://github.com/NL-BioImaging/biomero/assets/68958516/ff437ed2-d4b7-48b4-a7e3-12f1dbf00981)

For the design and FAIR features of BIOMERO 2.0, see the paper [“BIOMERO 2.0: end-to-end FAIR infrastructure for bioimaging data import, analysis, and provenance”](https://doi.org/10.1111/jmi.70114). Documentation of this library: <https://nl-bioimaging.github.io/biomero/>. Prebuilt BIOMERO processor container: <https://hub.docker.com/r/cellularimagingcf/biomero>.

> ⚠️ **Warning:** Default settings are intended for short/medium jobs (Slurm jobs time out after **45 minutes**). For long workflows, review the time limit and the inline or detached execution choice first: see [Long-running workflows](https://nl-bioimaging.github.io/biomero/installation.html#long-running-workflows).

## Quickstart

To try this library locally with Docker, deploy the released NL-BIOMERO stack together with a local Slurm cluster:

1. Deploy NL-BIOMERO from its [latest release](https://github.com/NL-BioImaging/NL-BIOMERO/releases/latest), not from `master`. Follow the Quickstart in the [NL-BIOMERO README](https://github.com/NL-BioImaging/NL-BIOMERO#quickstart) to start OMERO.web with OMERO.biomero.
2. Set up a local Slurm cluster with SSH access, as the NL-BIOMERO Quickstart describes: [NL-BIOMERO-Local-Slurm](https://github.com/NL-BioImaging/NL-BIOMERO-Local-Slurm) (or the GPU-enabled variant [NL-BIOMERO-Local-Slurm-GPU](https://github.com/Cellular-Imaging-Amsterdam-UMC/NL-BIOMERO-Local-Slurm-GPU)), including the SSH alias from OMERO to Slurm.
3. Import some images through the OMERO.biomero web importer: open OMERO.web at <http://localhost:4080/omero_biomero/biomero/>, go to **Import > Import Images**, browse to your data and start the import, then follow it under **Import > Monitor**. The BIOMERO.importer service imports the data into OMERO. (Alternatively, upload with OMERO.insight to `localhost:4063`.)
4. Initialize the Slurm environment: run the OMERO script `biomero` > `admin` > `SLURM Init environment...` and wait; downloading the workflow images takes at least 10 minutes.
5. Run a workflow, for example `cellpose`, in the OMERO.biomero **Analyze** tab:
    - Open **Analyze > Image Workflows**, select `Cellpose` and add the image(s) or dataset to segment.
    - Set the parameters, for example the nuclei channel (`0` is grey, so use `1`, `2` or `3` for RGB) and uncheck `use gpu` when your Slurm has no GPU (the local Slurm of step 2 has none).
    - Select an output dataset, for example `hello_world`, and run.
    - Follow the run under **Analyze > Status**; when it is done, refresh the OMERO `Explore` tab to find the `hello_world` dataset with the mask image.

   Prefer the OMERO scripts? Select your image or dataset and run `biomero` > `__workflows` > `SLURM Run Workflow...`, choose `cellpose` and, under `Select how to import your results`, change `Import into NEW Dataset` to `hello_world`.

The [OMERO.biomero user guide](https://nl-bioimaging.github.io/NL-BIOMERO/latest/user/getting-started.html) describes the import and analysis steps in full.

## Install the library

```bash
python3 -m pip install biomero          # core library
python3 -m pip install biomero[full]    # with the BIOMERO.scripts requirements
python3 -m pip install 'git+https://github.com/NL-BioImaging/biomero[full]'  # latest development version
```

The `[full]` extra needs `zeroc-ice` and `omero-py`, which require system libraries; for OMERO integration you may need to install them separately or use conda. For a custom (non-NL-BIOMERO) setup you also need a Slurm cluster with SSH access, an OMERO processor and the BIOMERO scripts: see [Installation and setup](https://nl-bioimaging.github.io/biomero/installation.html) (requirements, SSH, `slurm-config.ini`, `init_slurm`).

## Documentation

The [documentation](https://nl-bioimaging.github.io/biomero/) holds the details that used to live in this README:

- [Installation and setup](https://nl-bioimaging.github.io/biomero/installation.html): pip extras, optional remote shallowing, Slurm and OMERO requirements, connecting OMERO to Slurm, containers, SSH, the `SlurmClient` class
- [Workflows and Slurm jobs](https://nl-bioimaging.github.io/biomero/workflows.html): `slurm-config.ini`, time limits, adding existing and custom workflows, `descriptor.json`, job scripts, batching, GPU, data transfer
- [OMERO workflow scripts](https://nl-bioimaging.github.io/biomero/scripts.html) and the [web interface](https://nl-bioimaging.github.io/biomero/web-interface.html)
- [Configuration](https://nl-bioimaging.github.io/biomero/slurm-configuration.html) and [configuration reference](https://nl-bioimaging.github.io/biomero/configuration-reference.html)
- [Tutorials](https://nl-bioimaging.github.io/biomero/tutorial_link.html): connecting to a local or cloud Slurm and adding your FAIR workflows
- Developer guides: [event sourcing and views](https://nl-bioimaging.github.io/biomero/developer/eventsourcing.html), [testing and logging](https://nl-bioimaging.github.io/biomero/developer/testing-and-logging.html)

## How to cite

If you use BIOMERO, please cite the paper:

> Luik, T. T., Rosas-Bertolini, R., Reits, E. A. J., Hoebe, R. A., & Krawczyk, P. M. (2024). BIOMERO: A scalable and extensible image analysis framework. *Patterns, 5*(8), 101024. <https://doi.org/10.1016/j.patter.2024.101024>

To cite a specific software version, use the version DOI listed on Zenodo; the concept DOI that always resolves to the latest version is [10.5281/zenodo.8108214](https://doi.org/10.5281/zenodo.8108214). For when to cite the BIOMERO 2.0 paper as well, BibTeX and software metadata, see [Citing BIOMERO](https://nl-bioimaging.github.io/biomero/citing.html).

## Maintenance and support

BIOMERO is actively maintained by the Cellular Imaging core facility at Amsterdam UMC, as part of [NL-BioImaging](https://github.com/NL-BioImaging). Ask questions on the [image.sc forum](https://forum.image.sc/) (tag `biomero`) or open a [GitHub issue](https://github.com/NL-BioImaging/biomero/issues); see the [support policy](https://github.com/NL-BioImaging/.github/blob/main/SUPPORT.md).

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/NL-BioImaging/biomero/blob/main/CONTRIBUTING.md) for how to report issues, set up a development environment and open a pull request.

## License

Apache-2.0, see [LICENSE](https://github.com/NL-BioImaging/biomero/blob/main/LICENSE).
