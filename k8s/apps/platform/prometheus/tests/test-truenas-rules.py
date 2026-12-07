"""Validate the rendered TrueNAS dashboards and rules with the management promtool."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml


def main(rendered_path, promtool):
    promtool = str(Path(shutil.which(promtool) or promtool).resolve(strict=True))
    resources = {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(Path(rendered_path).read_text()) if item
    }
    scrape = resources["ScrapeConfig", "truenas-node"]
    assert scrape["metadata"]["namespace"] == "prom"
    assert scrape["spec"]["jobName"] == "truenas-node"
    target = scrape["spec"]["staticConfigs"]
    assert target == [{"targets": ["10.1.0.3:9100"], "labels": {"host": "truenas", "instance": "truenas"}}]
    selection = resources["Prometheus", "kube-prometheus-stack-prometheus"]["spec"]["scrapeConfigSelector"]
    assert selection.get("matchLabels", {}).items() <= scrape["metadata"]["labels"].items()
    rules = resources["PrometheusRule", "prometheus-truenas-storage"]
    assert rules["metadata"]["namespace"] == "prom"

    expressions = []
    for uid in ("truenas-storage", "truenas-performance"):
        config = resources["ConfigMap", f"grafana-dashboard-{uid}"]
        assert config["metadata"]["namespace"] == "prom"
        assert config["metadata"]["labels"]["grafana_dashboard"] == "1"
        dashboard = json.loads(config["data"][f"{uid}.json"])
        assert dashboard["uid"] == uid
        source = {"type": "prometheus", "uid": "prometheus"}
        variables = dashboard["templating"]["list"]
        prefix = "test_" + uid.replace("-", "_")

        def check_expression(name, expr):
            expr = expr.replace("$__rate_interval", "2m")
            for variable in variables:
                expr = expr.replace("$" + variable["name"], variable["allValue"])
            assert "$" not in expr, f"Unresolved dashboard variable in {expr}"
            expressions.append({"record": f"{prefix}_{name}", "expr": expr})

        for variable in variables:
            query = variable["query"]["query"]
            assert variable["datasource"] == source and query.startswith("label_values(") and query.endswith(")")
            selector, _label = query[len("label_values("):-1].rsplit(",", 1)
            check_expression("var_" + variable["name"], selector)
        for panel in dashboard["panels"]:
            assert panel["datasource"] == source
            for query in panel["targets"]:
                check_expression(f'{panel["id"]}_{query["refId"].lower()}', query["expr"])

    with tempfile.TemporaryDirectory(prefix="truenas-promtool-") as directory:
        work = Path(directory)
        (work / "rules.yaml").write_text(yaml.safe_dump(rules["spec"]))
        checks = {"groups": [{"name": "dashboard-expressions", "rules": expressions}]}
        (work / "dashboard-expressions.yaml").write_text(yaml.safe_dump(checks))
        fixture = Path(__file__).with_name("truenas-rules.test.yaml")
        shutil.copyfile(fixture, work / fixture.name)
        subprocess.run([promtool, "check", "rules", "rules.yaml", "dashboard-expressions.yaml"], cwd=work, check=True)
        subprocess.run([promtool, "test", "rules", fixture.name], cwd=work, check=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
