# Grubhub pickup observer

The optional Grubhub calendar reader uses the shared local
`~/Projects/camoufox-rest` service. The service is installed separately
from this repository. The patch here reproduces the December 30 change
against the original local 0.1.3 files and includes the service tests.

Check the service's `/health` first. When `pickupObserver` is true, the
capability is already installed. On older servers the menu still works
and the calendar reason is `observer_unavailable`.

For a matching installation that lacks this capability, run from the
restaurant project. Check that the dry run fits before applying.

```bash
service=~/Projects/camoufox-rest
patchfile="$PWD/tools/camoufox-rest/grubhub-pickup.patch"
patch --dry-run --fuzz=0 -d "$service" -p1 < "$patchfile"
patch --fuzz=0 -d "$service" -p1 < "$patchfile"
(cd "$service" && ~/.local/opt/camoufox-venv/bin/python -m unittest discover -s tests -v)
```

Follow that project's browser validation and restart instructions.
Only restart idle service instances. Verify the observer on the normal
and headed services before running the campaign.

The client opts in on the verified restaurant navigation with the
expected store ID. Only the latest matching main-frame timepicker POST
can supply pickup times. The local HTTP response includes a status,
identity, order mode and dated pickup intervals. It excludes customer
locations, cookies, delivery times and arbitrary response content.
The service never issues a second request to Grubhub. Each tab and
navigation has its own observation.
