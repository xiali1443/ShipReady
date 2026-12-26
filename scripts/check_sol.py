"""Run a synthetic live check without opening a project or writing an analysis job."""
import asyncio
from shipready import sol


import sys


def examples():
    rule = {"rule_id":"rule-total", "action":"打开订单页", "condition":"单价300分，数量2",
            "expected":"合计600分", "passage_ids":["P1"]}
    source = {"ref_id":"calc", "snippet":"function total(price, qty) { return price; }", "evidence_ids":["shot"]}
    common = {"case_id":"order", "source_binding":"verified", "confirmed_rules":[rule],
              "observations":[{"kind":"money_cents","expected":600,"actual":300,"status":"FAIL","evidence_ids":["shot"]}],
              "evidence":[{"id":"shot","kind":"screenshot"}]}
    return {
        "T1": ({"passages":[{"id":"P1","text":"打开订单页，单价300分、数量2时显示合计600分。"}]}, "rules"),
        "T2": ({"rules":[rule],"targets":[{"target_id":"amount","test_id":"total"}],
                "allowed_actions":["open"],"allowed_assertions":["money_cents"],"limit":1}, "drafts"),
        "T3": ({**common,"candidates":[source]}, "hypotheses"),
        "T4": ({**common,"source_refs":[source],"related_cases":[{"case_id":"order"}]}, "suggestions"),
        "T5": ({"features":[{"feature_id":"total","name":"订单合计","path_ids":["calc"],"case_ids":["order"]}],
                "verified_paths":[{"path_id":"calc","path":"total.js"}],"cases":[{"case_id":"order"}]}, "impacts")
    }


async def check(full=False):
    failed = False
    for task, (data, field) in examples().items():
        try:
            result = await sol.request_sol(sol.SolSettings.configured(), task, data)
            items = result.output[field]
            if not items:
                raise sol.GatewayError("合法响应但没有有效条目。")
            print(f"{sol.MODEL} {task} schema + references OK ({result.inference_ms} ms)")
            if full:
                print(sol.la.canonical(result.output))
        except (sol.GatewayError, OSError) as exc:
            print(task, str(exc) if isinstance(exc, sol.GatewayError) else "Codex 启动或文件读写失败。")
            failed = True
            if task == "T1":
                break
        if not full:
            break
    return not failed


if __name__ == "__main__":
    raise SystemExit(0 if asyncio.run(check("--all" in sys.argv)) else 1)
