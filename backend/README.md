# Fakebook backend

The backend serves the static frontend, lists public exercise metadata, and runs
private Python exercises. Run state is independent of its connection: the browser
can receive output through a WebSocket or ordinary HTTPS polling. Starting a run,
submitting input, and stopping it always use HTTPS.

From this directory:

```sh
uv sync
uv run fakebook-backend
```

Then open <http://miltoncross.localhost:8000/> or
<http://school-test.localhost:8000/>. The hostname selects the school, and
`/<exercise-id>` opens an exercise directly.

Configuration uses environment variables beginning with `FAKEBOOK_`. See
`.env.example` for the available local settings.
`FAKEBOOK_SCHOOL_DOMAINS` lists accepted parent domains; production should set
it to `bytelets.org`.

Runs remain available through brief network disconnections. By default, an
uncontacted run stops after 10 minutes, every run stops after one hour, and
completed output remains available for 10 minutes. Configure these with
`FAKEBOOK_DISCONNECT_SECONDS`, `FAKEBOOK_MAX_RUN_SECONDS`, and
`FAKEBOOK_COMPLETED_RETENTION_SECONDS`. Sessions live in the single Uvicorn
process; restarting the service ends active runs.
