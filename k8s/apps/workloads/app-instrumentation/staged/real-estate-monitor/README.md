# real_estate_monitor — request-only opt-in example (NOT the VFO-74 canary)

Verified read-only on llm01 (2026-12-04): source
`/home/victor/real-estate-monitor`, HEAD
`53112456470f0b4a6abc0464aba1e8cb0712e89e` with uncommitted user edits;
dependencies `beautifulsoup4/httpx/playwright/pyyaml`; dashboard is a stdlib
`http.server` (`real_estate_monitor.web`), alerts go to Telegram. There is no
LLM call and no tool-execution path in this application, so it cannot satisfy
the agent-tool-execution acceptance of VFO-74. Per `ansible/llm01.md` the
dashboard is currently disabled/stopped and the restored source is outside
Ansible management.

Nothing here is applied. Enable only if the app is reactivated and its source
ownership is decided. Rollback: remove the drop-in, `systemctl --user
daemon-reload && systemctl --user restart real-estate-monitor-web`.

## Files

- `override.conf.example` — systemd user drop-in (merge into
  `~/.config/systemd/user/real-estate-monitor-web.service.d/`).
- `otel.env.example` — non-secret environment; the OTLP auth header (if any)
  must come from a secret source, never this file.

The application itself needs a small opt-in patch (wrap the request handler
with `app_telemetry.http_server_span` + `request_metrics`, and the scrapers'
outbound calls with `traced_urlopen`). That patch is intentionally not
included: it must be authored against the application's real source once that
source is under version management, not against the uncommitted working tree.
