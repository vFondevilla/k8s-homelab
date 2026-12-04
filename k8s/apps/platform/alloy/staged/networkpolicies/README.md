# Staged NetworkPolicy compatibility patches for the VFO-69 collectors

Additive policies only, composed against the label conventions used by the
observability-ingress (PR39) staged policies. They are **not** applied by this
draft and are gated on live verification that a namespace-level default-deny
exists (or is being introduced) in the `alloy` namespace; without a
default-deny these allows are no-ops, and applying a default-deny here would
also affect the active `alloy` and `alloy-otlp-gateway` releases, which is a
separate reviewed change.

`networkpolicy-collectors.yaml` covers the new `alloy-logs` (DaemonSet) and
`alloy-events` (Deployment) pod labels:

- ingress: Prometheus self-scrape of the Alloy metrics port (12345) from the
  `prom` namespace, matching PR39's `app.kubernetes.io/name: prometheus`
  selector convention;
- egress: kube-dns and the Loki native push port (3100) in the `loki`
  namespace, matching PR39's backend policy conventions.

Kubernetes API egress (pod discovery, event watch) targets host-network API
endpoints and is not expressible as a namespaced pod-selector policy; it is
intentionally not restricted here.
