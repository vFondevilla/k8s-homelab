#!/usr/bin/env python3
"""Source checks for the TrueNAS monitoring artifacts defined in TRUENAS-MONITORING.md.

1. truenas-rules.yaml: structural contract (alerts, for-durations, severity,
   annotations, freshness gates, thresholds, metric whitelist).
2. Rules fixture: a small PromQL subset evaluator runs every rule expression
   against missing, stale, fresh-low, fresh-unhealthy and healthy scenarios.
   Storage alerts must stay silent on stale samples (the three-minute
   freshness gate) and fire on fresh ones.
3. Dashboards: JSON validity, uid, datasource wiring, every target expression
   and variable definition parses, $__rate_interval usage on native counters,
   no zero-fill of gaps, and the freshness gate on capacity panels.
4. Registration: kustomization.yaml lists the rule, both dashboard ConfigMaps
   and the truenas ScrapeConfig, and every referenced file exists. The
   scrapeconfig-truenas.yaml resource itself is owned by the sibling
   NAS-app/scrape thread; its absence is reported as an integration
   dependency, not a failure of this component's registration.
"""
import json
import math
import re
import sys
from pathlib import Path

import yaml

COMP = Path(__file__).resolve().parent.parent
OVERLAY = COMP / "overlays/management"
RULES_PATH = OVERLAY / "truenas-rules.yaml"
STORAGE_PATH = OVERLAY / "dashboards" / "truenas-storage.json"
PERFORMANCE_PATH = OVERLAY / "dashboards" / "truenas-performance.json"
KUSTOMIZATION_PATH = OVERLAY / "kustomization.yaml"

JOB = "truenas-node"
FRESH_GATE = (
    'truenas_zfs_collection_success{job="truenas-node"} == 1'
    ' and (time() - truenas_zfs_last_success_timestamp_seconds{job="truenas-node"} < 180)'
)

TRUENAS_METRICS = {
    "truenas_pool_size_bytes",
    "truenas_pool_allocated_bytes",
    "truenas_pool_free_bytes",
    "truenas_pool_healthy",
    "truenas_dataset_available_bytes",
    "truenas_dataset_used_bytes",
    "truenas_dataset_used_by_snapshots_bytes",
    "truenas_dataset_quota_bytes",
    "truenas_dataset_refquota_bytes",
    "truenas_vdev_errors",
    "truenas_pool_scan_progress_ratio",
    "truenas_zfs_collection_success",
    "truenas_zfs_last_success_timestamp_seconds",
}
NODE_METRICS = {
    "up",
    "node_cpu_seconds_total",
    "node_load1",
    "node_load5",
    "node_load15",
    "node_boot_time_seconds",
    "node_memory_MemAvailable_bytes",
    "node_zfs_arc_size",
    "node_zfs_arc_hits",
    "node_zfs_arc_misses",
    "node_disk_read_bytes_total",
    "node_disk_written_bytes_total",
    "node_disk_reads_completed_total",
    "node_disk_writes_completed_total",
    "node_disk_read_time_seconds_total",
    "node_disk_write_time_seconds_total",
    "node_disk_io_time_seconds_total",
    "node_disk_io_time_weighted_seconds_total",
    "node_network_receive_bytes_total",
    "node_network_transmit_bytes_total",
    "node_network_receive_errs_total",
    "node_network_transmit_errs_total",
    "node_network_receive_drop_total",
    "node_network_transmit_drop_total",
    "node_hwmon_temp_celsius",
}

# --------------------------------------------------------------------------
# Minimal PromQL subset: parser and single-instant evaluator.
# Covers exactly what the rules and dashboards use: selectors with matchers,
# time()/absent()/rate()/increase()/aggregations, arithmetic, comparison
# filters, and/or/unless with optional on()/ignoring() matching. Range
# selectors parse but do not evaluate (single-instant fixtures have no
# history). Default vector matching excludes __name__, matching the engine.
# --------------------------------------------------------------------------


class ParseError(Exception):
    pass


class Unsupported(Exception):
    pass


TOKEN_RE = re.compile(
    r"""
      (?P<SPACE>\s+)
    | (?P<DURATION>\d+(?:ms|s|m|h|d|w|y))
    | (?P<NUMBER>\d+(?:\.\d+)?)
    | (?P<IDENT>[a-zA-Z_:][a-zA-Z0-9_:]*)
    | (?P<STRING>"(?:[^"\\]|\\.)*")
    | (?P<OP>==|!=|<=|>=|=~|!~|=|<|>|\+|-|\*|/|%|\^|\(|\)|\{|\}|\[|\]|,)
    """,
    re.X,
)

CALL_FUNCS = {"time", "absent", "rate", "increase", "avg", "sum", "min", "max", "count", "label_values"}
COMPARISONS = {"==", "!=", "<", ">", "<=", ">="}
ARITHMETIC = {"+", "-", "*", "/", "%", "^"}
SET_OPS = {"and", "unless", "or"}
METADATA_LABELS = {"__name__", "__type__", "__unit__"}


def tokenize(text):
    tokens = []
    pos = 0
    while pos < len(text):
        m = TOKEN_RE.match(text, pos)
        if not m:
            raise ParseError(f"cannot tokenize {text[pos:pos + 20]!r} at offset {pos}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "SPACE":
            continue
        tokens.append((kind, m.group()))
    return tokens


def unquote(s):
    return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")


class Parser:
    def __init__(self, text):
        self.text = text
        self.tokens = tokenize(text)
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def next(self):
        tok = self.peek()
        if tok[0] is None:
            raise ParseError("unexpected end of expression")
        self.pos += 1
        return tok

    def at_ident(self, word):
        kind, value = self.peek()
        return kind == "IDENT" and value == word

    def expect_op(self, op):
        kind, value = self.next()
        if kind != "OP" or value != op:
            raise ParseError(f"expected {op!r}, got {value!r}")

    def parse(self):
        node = self.p_or()
        if self.pos != len(self.tokens):
            raise ParseError(f"trailing tokens from {self.tokens[self.pos]!r}")
        return node

    def p_or(self):
        left = self.p_set()
        while self.at_ident("or"):
            self.next()
            matching = self.p_matching()
            left = ("bin", "or", left, self.p_set(), matching)
        return left

    def p_set(self):
        left = self.p_comparison()
        while any(self.at_ident(word) for word in ("and", "unless")):
            op = self.next()[1]
            matching = self.p_matching()
            left = ("bin", op, left, self.p_comparison(), matching)
        return left

    def p_comparison(self):
        left = self.p_additive()
        while self.peek()[0] == "OP" and self.peek()[1] in COMPARISONS:
            op = self.next()[1]
            left = ("bin", op, left, self.p_additive(), None)
        return left

    def p_additive(self):
        left = self.p_multiplicative()
        while self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
            op = self.next()[1]
            left = ("bin", op, left, self.p_multiplicative(), None)
        return left

    def p_multiplicative(self):
        left = self.p_power()
        while self.peek()[0] == "OP" and self.peek()[1] in ("*", "/", "%"):
            op = self.next()[1]
            left = ("bin", op, left, self.p_power(), None)
        return left

    def p_power(self):
        left = self.p_unary()
        while self.peek()[0] == "OP" and self.peek()[1] == "^":
            self.next()
            left = ("bin", "^", left, self.p_power(), None)
        return left

    def p_unary(self):
        if self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
            op = self.next()[1]
            return ("unary", op, self.p_unary())
        return self.p_primary()

    def p_matching(self):
        if self.at_ident("on") or self.at_ident("ignoring"):
            kind = self.next()[1]
            self.expect_op("(")
            names = []
            while True:
                names.append(self.next()[1] if self.peek()[0] == "IDENT" else None)
                if names[-1] is None:
                    raise ParseError("expected label name in matching clause")
                if self.peek()[0] == "OP" and self.peek()[1] == ",":
                    self.next()
                    continue
                break
            self.expect_op(")")
            return (kind, frozenset(names))
        if self.peek()[0] == "IDENT" and self.peek()[1] in ("group_left", "group_right", "by", "without"):
            raise ParseError(f"{self.peek()[1]!r} matching/aggregation modifiers are not used here")
        return None

    def p_primary(self):
        kind, value = self.peek()
        if kind == "OP" and value == "(":
            self.next()
            node = self.p_or()
            self.expect_op(")")
            return node
        if kind == "NUMBER":
            self.next()
            return ("num", float(value))
        if kind == "STRING":
            self.next()
            return ("str", unquote(value))
        if kind != "IDENT":
            raise ParseError(f"unexpected token {value!r}")
        self.next()
        if value in CALL_FUNCS:
            self.expect_op("(")
            args = []
            if not (self.peek()[0] == "OP" and self.peek()[1] == ")"):
                args.append(self.p_or())
                while self.peek()[0] == "OP" and self.peek()[1] == ",":
                    self.next()
                    args.append(self.p_or())
            self.expect_op(")")
            return ("call", value, args)
        matchers = []
        if self.peek()[0] == "OP" and self.peek()[1] == "{":
            self.next()
            while not (self.peek()[0] == "OP" and self.peek()[1] == "}"):
                name = self.next()
                if name[0] != "IDENT":
                    raise ParseError("expected matcher label name")
                mop = self.next()
                if mop[0] != "OP" or mop[1] not in ("=", "==", "!=", "=~", "!~"):
                    raise ParseError(f"bad matcher operator {mop[1]!r}")
                mval = self.next()
                if mval[0] != "STRING":
                    raise ParseError("matcher value must be a string")
                matchers.append(("=" if mop[1] == "==" else mop[1], name[1], unquote(mval[1])))
                if self.peek()[0] == "OP" and self.peek()[1] == ",":
                    self.next()
            self.expect_op("}")
        rng = None
        if self.peek()[0] == "OP" and self.peek()[1] == "[":
            self.next()
            dur = self.next()
            if dur[0] != "DURATION":
                raise ParseError("range selector expects a duration")
            rng = dur[1]
            self.expect_op("]")
        return ("sel", value, tuple(matchers), rng)


def substitute_variables(expr, variables):
    def repl(m):
        name = m.group(0)
        if name in variables:
            return variables[name]
        raise ParseError(f"unknown variable {name} in {expr!r}")

    return re.sub(r"\$[a-zA-Z_][a-zA-Z0-9_]*", repl, expr)


DASHBOARD_VARIABLES = {
    "$__rate_interval": "5m",
    "$pool": ".+",
    "$dataset": ".+",
    "$device": ".+",
    "$interface": ".+",
}


def parse_expr(expr, variables=None):
    text = substitute_variables(expr, variables) if variables else expr
    return Parser(text).parse()


def metric_names(node):
    if node[0] == "sel" and node[1] is not None:
        return {node[1]}
    if node[0] in ("bin",):
        return metric_names(node[2]) | metric_names(node[3])
    if node[0] == "unary":
        return metric_names(node[2])
    if node[0] == "call":
        out = set()
        for arg in node[2]:
            out |= metric_names(arg)
        return out
    return set()


def scalar_op(op, a, b):
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        if b == 0:
            if a > 0:
                return math.inf
            if a < 0:
                return -math.inf
            return math.nan
        return a / b
    if op == "%":
        if b == 0:
            return math.nan
        return math.fmod(a, b)
    if op == "^":
        return a ** b
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    if op == "<":
        return a < b
    if op == ">":
        return a > b
    if op == "<=":
        return a <= b
    if op == ">=":
        return a >= b
    raise Unsupported(f"operator {op!r}")


def match_key(labels, matching, name_dropped):
    if matching is None:
        return tuple(sorted((k, v) for k, v in labels.items() if k not in METADATA_LABELS))
    kind, names = matching
    if kind == "on":
        return tuple(sorted((k, labels.get(k, "")) for k in names))
    return tuple(sorted((k, v) for k, v in labels.items() if k not in names and k not in METADATA_LABELS))


def evaluate(node, store, now):
    """Return ('scalar', float) or ('vector', [(labels, value), ...])."""
    kind = node[0]
    if kind == "num":
        return ("scalar", node[1])
    if kind == "str":
        raise Unsupported("string literals are only valid as label_values arguments")
    if kind == "sel":
        _, name, matchers, rng = node
        if rng is not None:
            raise Unsupported("range selectors need sample history")
        out = []
        for labels, value in store:
            if name is not None and labels.get("__name__") != name:
                continue
            ok = True
            for mop, lname, mvalue in matchers:
                lval = labels.get(lname, "")
                if mop == "=" and lval != mvalue:
                    ok = False
                elif mop == "!=" and lval == mvalue:
                    ok = False
                elif mop == "=~" and re.fullmatch(mvalue, lval) is None:
                    ok = False
                elif mop == "!~" and re.fullmatch(mvalue, lval) is not None:
                    ok = False
            if ok:
                out.append((labels, value))
        return ("vector", out)
    if kind == "unary":
        val = evaluate(node[2], store, now)
        if val[0] == "scalar":
            return ("scalar", -val[1] if node[1] == "-" else val[1])
        sign = -1.0 if node[1] == "-" else 1.0
        return ("vector", [(labels, sign * v) for labels, v in val[1]])
    if kind == "call":
        fname = node[1]
        args = node[2]
        if fname == "time":
            if args:
                raise Unsupported("time() takes no arguments")
            return ("scalar", float(now))
        if fname == "absent":
            if len(args) != 1 or args[0][0] != "sel":
                raise Unsupported("absent() expects one vector selector")
            val = evaluate(args[0], store, now)
            if val[1]:
                return ("vector", [])
            labels = {
                lname: lvalue
                for mop, lname, lvalue in args[0][2]
                if mop == "=" and lname not in METADATA_LABELS
            }
            return ("vector", [(labels, 1.0)])
        if fname in ("rate", "increase"):
            raise Unsupported(f"{fname}() needs sample history; rule fixtures are single-instant")
        if fname == "label_values":
            raise Unsupported("label_values() is a Grafana variable function")
        if fname in ("avg", "sum", "min", "max", "count"):
            if len(args) != 1:
                raise Unsupported(f"{fname}() expects one argument")
            val = evaluate(args[0], store, now)
            if not val[1]:
                return ("vector", [])
            values = [v for _, v in val[1]]
            if fname == "avg":
                result = sum(values) / len(values)
            elif fname == "sum":
                result = sum(values)
            elif fname == "min":
                result = min(values)
            elif fname == "max":
                result = max(values)
            else:
                result = float(len(values))
            return ("vector", [({}, result)])
        raise Unsupported(f"function {fname!r}")
    if kind == "bin":
        _, op, lhs, rhs, matching = node
        lv = evaluate(lhs, store, now)
        rv = evaluate(rhs, store, now)
        if lv[0] == "scalar" and rv[0] == "scalar":
            return ("scalar", scalar_op(op, lv[1], rv[1]))
        if op in SET_OPS:
            if lv[0] != "vector" or rv[0] != "vector":
                raise Unsupported("set operators need two vectors")
            lhs_v, rhs_v = lv[1], rv[1]
            if op == "or":
                if not lhs_v:
                    return ("vector", rhs_v)
                if not rhs_v:
                    return ("vector", lhs_v)
                lhs_keys = {match_key(labels, matching, False) for labels, _ in lhs_v}
                extra = [(labels, v) for labels, v in rhs_v
                         if match_key(labels, matching, False) not in lhs_keys]
                return ("vector", lhs_v + extra)
            if not lhs_v or not rhs_v:
                return ("vector", [])
            rhs_keys = {match_key(labels, matching, False) for labels, _ in rhs_v}
            if op == "and":
                return ("vector", [(labels, v) for labels, v in lhs_v
                                   if match_key(labels, matching, False) in rhs_keys])
            return ("vector", [(labels, v) for labels, v in lhs_v
                               if match_key(labels, matching, False) not in rhs_keys])
        if lv[0] == "scalar":
            vec, scalar = rv[1], lv[1]
            reverse = True
        elif rv[0] == "scalar":
            vec, scalar = lv[1], rv[1]
            reverse = False
        else:
            vec, scalar = None, None
        if vec is not None:
            out = []
            for labels, value in vec:
                a, b = (scalar, value) if reverse else (value, scalar)
                if op in COMPARISONS:
                    if scalar_op(op, a, b):
                        out.append((labels, value))
                else:
                    dropped = {k: v for k, v in labels.items() if k != "__name__"}
                    out.append((dropped, scalar_op(op, a, b)))
            return ("vector", out)
        lhs_v, rhs_v = lv[1], rv[1]
        if not lhs_v or not rhs_v:
            return ("vector", [])
        rhs_index = {}
        for labels, value in rhs_v:
            key = match_key(labels, matching, False)
            if key in rhs_index:
                raise Unsupported("duplicate series on the matching side; many-to-many is not modeled")
            rhs_index[key] = value
        out = []
        for labels, value in lhs_v:
            key = match_key(labels, matching, False)
            if key not in rhs_index:
                continue
            rvalue = rhs_index[key]
            if op in COMPARISONS:
                if scalar_op(op, value, rvalue):
                    out.append((labels, value))
            else:
                dropped = {k: v for k, v in labels.items() if k != "__name__"}
                out.append((dropped, scalar_op(op, value, rvalue)))
        return ("vector", out)
    raise Unsupported(f"node {kind!r}")


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

FAILURES = []


def check(name, fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - report every failure, then summarize
        FAILURES.append((name, exc))
        print(f"FAIL {name}: {exc}")
    else:
        print(f"ok   {name}")


def load_rules():
    doc = yaml.safe_load(RULES_PATH.read_text())
    assert doc["apiVersion"] == "monitoring.coreos.com/v1", doc.get("apiVersion")
    assert doc["kind"] == "PrometheusRule"
    assert doc["metadata"]["name"] == "prometheus-truenas-storage"
    assert doc["metadata"]["namespace"] == "prom"
    groups = doc["spec"]["groups"]
    assert len(groups) == 1 and groups[0]["name"] == "management-prometheus-truenas"
    return {rule["alert"]: rule for rule in groups[0]["rules"]}


EXPECTED_ALERTS = {
    "TrueNASNodeExporterDown": "3m",
    "TrueNASZfsSamplerStale": "3m",
    "TrueNASZfsPoolUnhealthy": "2m",
    "TrueNASZfsPoolLowPhysicalFree": "15m",
    "TrueNASZfsCsiDatasetLowAvailable": "15m",
}


def flat(expr):
    return " ".join(expr.split())


def check_rules_contract():
    rules = load_rules()
    assert set(rules) == set(EXPECTED_ALERTS), f"alert set mismatch: {sorted(rules)}"
    for name, duration in EXPECTED_ALERTS.items():
        rule = rules[name]
        assert rule["for"] == duration, f"{name}: for={rule['for']!r}, expected {duration!r}"
        assert rule["labels"] == {"severity": "warning"}, f"{name}: labels {rule['labels']!r}"
        annotations = rule["annotations"]
        assert annotations.get("summary"), f"{name}: missing summary"
        assert annotations.get("description"), f"{name}: missing description"
        expr = flat(rule["expr"])
        assert f'job="{JOB}"' in expr, f"{name}: expression does not pin job={JOB}"
        unknown = metric_names(parse_expr(expr)) - TRUENAS_METRICS - {"up"}
        assert not unknown, f"{name}: unknown metrics {sorted(unknown)}"
    gated = ("TrueNASZfsPoolUnhealthy", "TrueNASZfsPoolLowPhysicalFree", "TrueNASZfsCsiDatasetLowAvailable")
    for name in gated:
        expr = flat(rules[name]["expr"])
        assert FRESH_GATE in expr, f"{name}: missing three-minute freshness gate"
        assert "and on(job, instance, host)" in expr, f"{name}: gate is not scoped to the scrape labels"
    free = flat(rules["TrueNASZfsPoolLowPhysicalFree"]["expr"])
    assert "truenas_pool_free_bytes" in free and "truenas_pool_size_bytes" in free and "< 0.15" in free
    avail = flat(rules["TrueNASZfsCsiDatasetLowAvailable"]["expr"])
    assert "< 32 * 1024 * 1024 * 1024" in avail, "CSI alert must use the 32 GiB threshold"
    assert 'dataset=~"flash/democratic-csi/(control-plane|workload)/(iscsi|nfs)"' in avail, \
        "CSI alert must scope to the monitored parents under flash"


NOW = 1_764_700_000
BASE = {"job": JOB, "instance": "truenas", "host": "truenas"}
GIB = 1024 ** 3
FLASH_SIZE = 3_985_729_650_688


def series(name, value, **extra):
    labels = dict(BASE)
    labels.update(extra)
    labels["__name__"] = name
    return (labels, float(value))


def scenario_store(case):
    store = []
    if case == "missing":
        return store
    up = 1.0
    success = 1.0
    age = 30.0
    healthy = {"flash": 1.0, "SSD": 1.0, "main_pool": 1.0}
    free_ratio = {"flash": 0.87, "SSD": 0.65, "main_pool": 0.58}
    available = {
        "flash": 1_600 * GIB,
        "SSD": 290 * GIB,
        "main_pool": 19_000 * GIB,
        "flash/democratic-csi/control-plane/iscsi": 1_400 * GIB,
        "flash/democratic-csi/control-plane/nfs": 1_400 * GIB,
        "flash/democratic-csi/workload/iscsi": 1_400 * GIB,
        "flash/democratic-csi/workload/nfs": 1_400 * GIB,
    }
    if case == "stale":
        up = 1.0
        success = 0.0
        age = 600.0
        healthy = {"flash": 0.0, "SSD": 1.0, "main_pool": 1.0}
        free_ratio = {"flash": 0.10, "SSD": 0.65, "main_pool": 0.58}
        available = dict(available)
        available["flash/democratic-csi/control-plane/iscsi"] = 10 * GIB
    elif case == "fresh_low":
        free_ratio = dict(free_ratio)
        free_ratio["flash"] = 0.10
        available = dict(available)
        available["flash/democratic-csi/control-plane/iscsi"] = 20 * GIB
        available["flash/democratic-csi/workload/nfs"] = 40 * GIB
    elif case == "fresh_unhealthy":
        healthy = dict(healthy)
        healthy["main_pool"] = 0.0
    store.append(series("up", up))
    store.append(series("truenas_zfs_collection_success", success))
    store.append(series("truenas_zfs_last_success_timestamp_seconds", NOW - age))
    for pool, state in healthy.items():
        store.append(series("truenas_pool_healthy", state, pool=pool))
    for pool, ratio in free_ratio.items():
        size = FLASH_SIZE if pool == "flash" else 400 * GIB
        store.append(series("truenas_pool_size_bytes", size, pool=pool))
        store.append(series("truenas_pool_free_bytes", size * ratio, pool=pool))
        store.append(series("truenas_pool_allocated_bytes", size * (1 - ratio), pool=pool))
    for dataset, value in available.items():
        pool = dataset.split("/")[0]
        store.append(series("truenas_dataset_available_bytes", value, pool=pool, dataset=dataset))
    return store


def fired(rule, case):
    rules = load_rules()
    store = scenario_store(case)
    kind, value = evaluate(parse_expr(rules[rule]["expr"]), store, NOW)
    assert kind == "vector", f"{rule}: expression did not evaluate to a vector"
    return value


SCENARIOS = {
    "missing": {
        "TrueNASNodeExporterDown": {frozenset({("job", JOB)})},
        "TrueNASZfsSamplerStale": set(),
        "TrueNASZfsPoolUnhealthy": set(),
        "TrueNASZfsPoolLowPhysicalFree": set(),
        "TrueNASZfsCsiDatasetLowAvailable": set(),
    },
    "stale": {
        "TrueNASNodeExporterDown": set(),
        "TrueNASZfsSamplerStale": {frozenset(BASE.items())},
        "TrueNASZfsPoolUnhealthy": set(),
        "TrueNASZfsPoolLowPhysicalFree": set(),
        "TrueNASZfsCsiDatasetLowAvailable": set(),
    },
    "fresh_low": {
        "TrueNASNodeExporterDown": set(),
        "TrueNASZfsSamplerStale": set(),
        "TrueNASZfsPoolUnhealthy": set(),
        "TrueNASZfsPoolLowPhysicalFree": {
            # Arithmetic division drops __name__, so the fired series carries pool only.
            frozenset({**BASE, "pool": "flash"}.items()),
        },
        # Comparison filters keep __name__ on the surviving series.
        "TrueNASZfsCsiDatasetLowAvailable": {
            frozenset({**BASE, "__name__": "truenas_dataset_available_bytes",
                       "pool": "flash",
                       "dataset": "flash/democratic-csi/control-plane/iscsi"}.items()),
        },
    },
    "fresh_unhealthy": {
        "TrueNASNodeExporterDown": set(),
        "TrueNASZfsSamplerStale": set(),
        "TrueNASZfsPoolUnhealthy": {
            frozenset({**BASE, "__name__": "truenas_pool_healthy",
                       "pool": "main_pool"}.items()),
        },
        "TrueNASZfsPoolLowPhysicalFree": set(),
        "TrueNASZfsCsiDatasetLowAvailable": set(),
    },
    "healthy": {name: set() for name in EXPECTED_ALERTS},
}


def check_scenario(case):
    expected = SCENARIOS[case]
    for alert in EXPECTED_ALERTS:
        got = {frozenset(labels.items()) for labels, _ in fired(alert, case)}
        assert got == expected[alert], \
            f"scenario {case!r}, {alert}: fired {sorted(map(str, got))}, expected {sorted(map(str, expected[alert]))}"


def walk_panels(panels):
    for panel in panels:
        yield panel
        yield from walk_panels(panel.get("panels") or [])


def dashboard_targets(dash):
    for panel in walk_panels(dash["panels"]):
        for target in panel.get("targets") or []:
            yield panel, target


def check_dashboard(path, uid, allowed_metrics, require_gate=False, gate_exempt=()):
    dash = json.loads(path.read_text())
    assert dash["uid"] == uid, f"{path.name}: uid {dash['uid']!r}"
    assert dash.get("editable") is False
    assert dash.get("schemaVersion") == 40
    assert dash["templating"]["list"], f"{path.name}: no template variables"
    for var in dash["templating"]["list"]:
        parse_expr(var["definition"], DASHBOARD_VARIABLES)
    seen_metrics = set()
    for panel, target in dashboard_targets(dash):
        expr = target["expr"]
        assert expr.strip(), f"{path.name} panel {panel['id']}: empty expression"
        assert panel.get("datasource") == {"type": "prometheus", "uid": "prometheus"}, \
            f"{path.name} panel {panel['id']}: datasource is not prometheus/prometheus"
        node = parse_expr(expr, DASHBOARD_VARIABLES)
        seen_metrics |= metric_names(node)
        if "rate(" in expr:
            assert "[$__rate_interval]" in expr, \
                f"{path.name} panel {panel['id']}: rate() must use $__rate_interval"
        assert "vector(0)" not in expr, f"{path.name} panel {panel['id']}: gaps must not be zero-filled"
        if require_gate and panel["id"] not in gate_exempt:
            assert FRESH_GATE in expr, \
                f"{path.name} panel {panel['id']}: capacity/health panel is not gated on sample freshness"
    unknown = seen_metrics - allowed_metrics
    assert not unknown, f"{path.name}: unknown metrics {sorted(unknown)}"
    return dash


def check_storage_dashboard():
    dash = check_dashboard(STORAGE_PATH, "truenas-storage", TRUENAS_METRICS | {"up"},
                           require_gate=True, gate_exempt={2, 3, 4})
    headline = dash["panels"][0]
    assert headline["type"] == "stat", "the opening panel must be the headline stat"
    assert "truenas_dataset_available_bytes" in headline["targets"][0]["expr"], \
        "the opening panel must answer how much a dataset can still write"
    assert headline["fieldConfig"]["defaults"]["unit"] == "bytes"
    titles = {p["title"]: p for p in dash["panels"]}
    assert titles["Pool physical free"]["fieldConfig"]["defaults"]["unit"] == "bytes"
    assert "truenas_pool_free_bytes" in titles["Pool physical free"]["targets"][0]["expr"]
    quota = titles["Finite dataset quotas"]["targets"]
    assert len(quota) == 2 and all("> 0" in t["expr"] for t in quota), \
        "only finite (positive) quotas may be plotted"
    health = titles["Pool health"]
    assert "truenas_pool_healthy" in health["targets"][0]["expr"]
    progress = titles["Active scrub/resilver progress"]
    assert progress["fieldConfig"]["defaults"]["unit"] == "percentunit"
    assert "truenas_pool_scan_progress_ratio" in progress["targets"][0]["expr"]


def check_performance_dashboard():
    dash = check_dashboard(PERFORMANCE_PATH, "truenas-performance",
                           NODE_METRICS | TRUENAS_METRICS | {"up"})
    titles = {p["title"]: p for p in dash["panels"]}
    latency = titles["Mean disk latency"]["targets"]
    by_ref = {t["refId"]: t["expr"] for t in latency}
    assert "node_disk_read_time_seconds_total" in by_ref["A"] \
        and "node_disk_reads_completed_total" in by_ref["A"] and "/" in by_ref["A"], \
        "mean read latency must divide read time by completed reads"
    assert "node_disk_write_time_seconds_total" in by_ref["B"] \
        and "node_disk_writes_completed_total" in by_ref["B"] and "/" in by_ref["B"], \
        "mean write latency must divide write time by completed writes"
    assert "node_disk_io_time_weighted_seconds_total" in titles["Average queue depth"]["targets"][0]["expr"]
    assert "node_disk_io_time_seconds_total" in titles["Disk busy time"]["targets"][0]["expr"]
    arc = titles["ZFS ARC hit ratio"]["targets"][0]["expr"]
    assert "node_zfs_arc_hits" in arc and "node_zfs_arc_misses" in arc
    assert titles["Uptime"]["fieldConfig"]["defaults"]["unit"] == "s"
    net_titles = ("Interface RX/TX", "Interface errors", "Interface drops")
    assert all(t in titles for t in net_titles)
    iface_vars = {v["name"] for v in dash["templating"]["list"]}
    assert {"device", "interface"} <= iface_vars, "disk and interface filters are required"
    for title in net_titles:
        for target in titles[title]["targets"]:
            assert 'device=~"$interface"' in target["expr"], \
                f"{title}: must be scoped by the interface filter"


def check_registration():
    kustomization = yaml.safe_load(KUSTOMIZATION_PATH.read_text())
    resources = kustomization["resources"]
    for required in ("../../base", "scrapeconfig-truenas.yaml", "truenas-rules.yaml"):
        assert required in resources, f"kustomization resources missing {required}"
    generators = {g["name"]: g for g in kustomization["configMapGenerator"]}
    for name, filename, uid in (
        ("grafana-dashboard-truenas-storage", "dashboards/truenas-storage.json", "truenas-storage"),
        ("grafana-dashboard-truenas-performance", "dashboards/truenas-performance.json", "truenas-performance"),
    ):
        gen = generators.get(name)
        assert gen is not None, f"missing ConfigMap generator {name}"
        assert gen["namespace"] == "prom"
        assert gen["files"] == [filename], gen["files"]
        options = gen["options"]
        assert options["disableNameSuffixHash"] is True
        assert options["labels"]["grafana_dashboard"] == "1"
        assert json.loads((OVERLAY / filename).read_text())["uid"] == uid
    for resource in resources:
        if resource.startswith(".."):
            continue
        if resource == "scrapeconfig-truenas.yaml" and not (OVERLAY / resource).exists():
            print("NOTE scrapeconfig-truenas.yaml is registered but not yet committed; "
                  "the sibling NAS-app/scrape thread owns it and the overlay cannot render until it lands")
            continue
        assert (OVERLAY / resource).exists(), f"registered resource {resource} does not exist"
    for gen in kustomization["configMapGenerator"]:
        for filename in gen["files"]:
            assert (OVERLAY / filename).exists(), f"ConfigMap file {filename} does not exist"


def main():
    check("rules contract", check_rules_contract)
    for case in SCENARIOS:
        check(f"rules fixture: {case}", lambda case=case: check_scenario(case))
    check("storage dashboard", check_storage_dashboard)
    check("performance dashboard", check_performance_dashboard)
    check("kustomization registration", check_registration)
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) failed")
        return 1
    print("\nPASS: TrueNAS rules, dashboards and registration")
    return 0


if __name__ == "__main__":
    sys.exit(main())