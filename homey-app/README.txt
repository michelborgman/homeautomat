Homeautomat Observer (Homey Pro, Apps SDK v3)

This app observes device inventory, metadata and capability values and sends
them to a private HTTPS Python receiver. It requests the broad
homey:manager:api permission, but this implementation only calls documented
read APIs and never invokes device-control methods.

Configure the exact HTTPS endpoint ending in /api/v1/observer/events, a
dedicated sender bearer secret, and (when Homey does not trust it already) the
private HTTPS CA certificate in App Settings. TLS verification stays enabled.
Do not put the bearer secret in the endpoint URL, share it, or use an
untrusted endpoint.

The outbox and delivery status are stored in Homey app settings and are capped
at 512 KiB / 2,048 events. A full or oversized snapshot is visible as an
overflow/gap error; it is not treated as delivered. Settings storage survives
normal app/process restarts but not uninstall, reset, or loss of Homey storage.
No observer can capture changes while this app or Homey is stopped or
disconnected. Startup/reconnection snapshots restore current state and mark
unknown intervals as gaps; they do not fabricate transitions.

Development checks:

  npm test
  homey app validate
  homey app install

The last command installs locally on the selected Homey Pro and does not
publish to the App Store. Never run it against a Homey without explicit
operator authorization.
