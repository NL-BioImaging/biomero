# BIOMERO web interface

The OMERO.biomero web plugin for OMERO.web.

In addition to the BIOMERO.scripts, <img src="https://raw.githubusercontent.com/NL-BioImaging/OMERO.biomero/refs/tags/v1.2.1/webapp/src/img/biomero-logo.svg" alt="BIOMERO" height="16" style="height:16px; width:auto; vertical-align:middle;"> BIOMERO 2.0 introduces a modern web-based user interface through the [OMERO.biomero](https://github.com/NL-BioImaging/OMERO.biomero) web plugin. This plugin provides a more intuitive and user-friendly way to interact with BIOMERO workflows directly from the OMERO.web interface.

## Features

The OMERO.biomero plugin offers:

- **Interactive Workflow Management**: Browse and launch available workflows with a modern web interface
- **Real-time Progress Tracking**: Monitor job progress with live updates and detailed status information
- **Workflow History**: View past workflow executions with full tracking and metadata
- **Enhanced Parameter Configuration**: Configure workflow parameters through an intuitive form interface
- **Data Import/Export**: Streamlined data transfer to and from the HPC cluster
- **Dashboard Overview**: Get an overview of all your workflows and their status at a glance
- **Integrated File Browser**: Browse and import data with built-in file management capabilities
- **Metabase Analytics**: View workflow analytics and performance metrics through integrated dashboards

## Installation

### Recommended: Use NL-BIOMERO Stack

**For most users, we strongly recommend using the pre-built NL-BIOMERO deployment stack** which includes OMERO.biomero and all required dependencies pre-configured:

- **NL-BIOMERO deployment repo**: https://github.com/NL-BioImaging/NL-BIOMERO
- **Pre-built containers**: Available at [cellularimagingcf](https://hub.docker.com/u/cellularimagingcf)
- **Full documentation**: https://nl-bioimaging.github.io/NL-BIOMERO/

The NL-BIOMERO stack provides Docker Compose configurations that automatically set up:
- OMERO.web with OMERO.biomero plugin
- PostgreSQL databases (OMERO + BIOMERO tracking)
- Metabase analytics dashboard
- BIOMERO.importer service for the importer part
- All necessary configuration and networking

### Manual Installation (Advanced)

If you need a custom setup, OMERO.biomero can be installed manually, but requires several components:

#### Prerequisites

OMERO.biomero requires:
- **PostgreSQL database**: For eventsourcing and workflow tracking (`database-biomero` service)
- **Metabase instance**: For analytics dashboards and reporting
- **BIOMERO.importer**: For automated data import capabilities (optional - can be disabled)

#### Installation Steps

1. **Install the plugin in OMERO.web**:
```bash
pip install omero-biomero
```

2. **Configure OMERO.web**:
```bash
omero config append omero.web.apps '"omero_biomero"'
```

3. **Set up databases**: Configure both OMERO database and a new BIOMERO tracking database (because it is recommended to keep sub applications like BIOMERO separated from the main OMERO tables)

4. **Configure environment variables on the BIOMERO server**:
```bash
# Required
export INGEST_TRACKING_DB_URL=postgresql+psycopg2://user:pass@host:5432/biomero_db
export METABASE_SITE_URL=http://your-metabase:3000
export METABASE_SECRET_KEY=your-secret-key

# Optional - disable components
export IMPORTER_ENABLED=false  # Disables BIOMERO.importer requirement
export ANALYZER_ENABLED=true   # Enable workflow analysis features
```

For an optional custom processed folder, set `PROCESSED_DATA_FOLDER` on the
importer container (default: `.processed`). If `BIOMERO_SHALLOW_ZARR=true`, also
set the same value on `biomeroworker` for new canonical Zarr copies. No worker
setting is needed when shallow-Zarr is disabled. See the
[configuration reference](configuration-reference.rst) for forwarding and
existing-data behavior.

5. **Set up Metabase dashboards**: Configure dashboard IDs for imports and workflows tracking

For detailed installation instructions, see the [NL-BIOMERO sysadmin documentation](https://nl-bioimaging.github.io/NL-BIOMERO/master/sysadmin/) and [here](https://nl-bioimaging.github.io/NL-BIOMERO/master/developer/containers/metabase.html)

## Usage

1. **Access the Interface**: Navigate to the "BIOMERO" tab in OMERO.web after selecting your images or datasets
2. **Choose a Workflow**: Browse available workflows and select the one that fits your analysis needs  
3. **Configure Parameters**: Set workflow parameters through the intuitive web forms
4. **Launch Job**: Submit your job to the HPC cluster with a single click
5. **Monitor Progress**: Track your job status in real-time through the dashboard
6. **Retrieve Results**: Import results back into OMERO when the workflow completes

## Optional Components

### BIOMERO.importer
The BIOMERO.importer service enables automated file system monitoring and import. This component can be disabled by setting `IMPORTER_ENABLED=false` if not needed, which removes the requirement for the BIOMERO.importer service.

### Metabase Analytics
Integrated Metabase dashboards provide insights into workflow performance, import statistics, and system usage. Configure dashboard IDs via:
- `METABASE_IMPORTS_DB_PAGE_DASHBOARD_ID`
- `METABASE_WORKFLOWS_DB_PAGE_DASHBOARD_ID`

We have a Metabase instance available at the [NL-BIOMERO](https://github.com/NL-BioImaging/NL-BIOMERO/tree/master/metabase/metabase.db) repository with nice dashboards 2 and 6. 

Be sure to change the passwords and embedding tokens!

See more documentation on this Metabase [here](https://nl-bioimaging.github.io/NL-BIOMERO/master/developer/containers/metabase.html).

## Database Integration

The web plugin integrates with BIOMERO's eventsourcing database to provide:

- Persistent workflow tracking across sessions
- Detailed execution logs and metadata
- Job progress visualization
- Historical workflow analysis
- FAIR metadata linking results to source data and parameters

## Comparison with BIOMERO.scripts

While the traditional [BIOMERO.scripts](scripts.md) remain available and fully supported, the web interface offers several advantages:

| Feature | BIOMERO.scripts | OMERO.biomero Plugin |
|---------|----------------|---------------------|
| **User Interface** | OMERO script dialog | Modern web interface |
| **Progress Tracking** | Manual scripts calls needed | Real-time updates |
| **Workflow History** | Only in the logs | Full database tracking |
| **Parameter Configuration** | Basic script forms | Rich web forms |
| **Job Management** | Single job focus | Dashboard overview |
| **Batching** | Supported via script | Not supported (yet) |
| **Analytics** | None | Metabase dashboards |

For new users, we recommend starting with the NL-BIOMERO stack for the complete experience. Advanced users who need custom scripting capabilities can continue using the traditional BIOMERO.scripts alongside the web interface.
