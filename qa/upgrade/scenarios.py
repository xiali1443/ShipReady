"""Independent acceptance inputs. No production module imports this file."""
from __future__ import annotations

import base64
import io
import json
import secrets
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "examples" / "upgrade"
ORACLE = json.loads((ROOT / "qa/upgrade/public_oracle.json").read_text(encoding="utf-8"))


def files(variant: str) -> dict[str, bytes]:
    folder = PUBLIC / variant
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def base64_zip(source: dict[str, bytes]) -> str:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in source.items():
            archive.writestr(name, content)
    return base64.b64encode(out.getvalue()).decode("ascii")


def step(action, target=None, **kw):
    return {"action": action, **({"target": {"test_id": target}} if target else {}), **kw}


def assertion(kind, target=None, **kw):
    return {"kind": kind, **({"target": {"test_id": target}} if target else {}), **kw}


def case_definitions(project_id: str, *, total=5500, targets=None, requirements=None):
    """Checks prepared from independent expectations, not from the app output."""
    targets = targets or {}
    t = lambda name: targets.get(name, name)
    requirements = requirements or ORACLE["requirements"]
    order = requirements["R2"]["new_order"]
    save = [step("open"), *[step("fill", t(k), value=v) for k, v in (
        ("order-id", order["id"]), ("order-name", order["name"]),
        ("order-qty", str(order["units"])), ("order-price", f"{order['unit_cents']/100:.2f}"))],
        step("click", t("save-order"))]
    base = {"project_id": project_id, "preconditions": ["独立浏览器上下文，初始合成订单"]}
    def case(title, ref, steps, assertions, source):
        return {**base, "title": title, "requirement_refs": [ref], "steps": steps,
                "assertions": assertions, "oracle_source": source}
    independent = {"kind": "independent_inputs", "source": "合成需求 R1 与独立整数分算式", "inputs": requirements["R1"]["inputs"]}
    return {
        "dashboard": case("看板总额", "R1", [step("open")], [assertion("money_cents", t("dashboard-total"), expected=total)], independent),
        "preview": case("预览总额", "R1", [step("open")], [assertion("money_cents", t("preview-total"), expected=total)], independent),
        "persistence": case("保存后刷新保留", "R2", save + [step("reload")], [
            {"kind":"persisted_text", "target":{"role":"cell","name":order["id"]}, "expected":order["id"]},
            assertion("row_count", t("row-count"), expected=3)], "R2：新增 1 行，总计 3 行；刷新后仍存在新编号。"),
        "duplicate": case("同一编号重复提交", "R2", save + [step("click", t("save-order"))], [
            assertion("repeated_submission", t("row-count"), expected=3),
            assertion("text", t("save-status"), expected=requirements["R2"]["duplicate_message"])], "R2：重复提交不新增，提示编号已存在。"),
        "csv": case("CSV 表头与独立明细", "R3", [step("open"), step("download", t("export-csv"))], [
            assertion("csv_header", expected=requirements["R3"]["header"]),
            assertion("csv_rows", expected=requirements["R3"]["rows"])], "R3：初始订单独立原始数据，不从展示总额推导。"),
        "mobile": case("窄屏不溢出", "R4", [step("open"), step("resize", value={"width": 390, "height": 844})], [
            assertion("no_overflow", expected=True), assertion("visible", t("export-csv"), expected=True)], "R4：390 px 视口不横向溢出。"),
    }


def blind_scenario():
    """Generate inputs/names only at runtime; no fixture answer is in production.

    Returns per-variant source, independent oracle and random identifiers. The
    latent defect skips quantity, but it is moved in the independently renamed
    calculation module. The exact values/names are never shared pre-run.
    """
    tag = uuid.uuid4().hex[:9]
    qty1, qty2 = 2 + secrets.randbelow(7), 2 + secrets.randbelow(7)
    cents1, cents2 = 101 + secrets.randbelow(3400), 151 + secrets.randbelow(4100)
    expected = qty1 * cents1 + qty2 * cents2
    faulty = cents1 + cents2
    ids = ["heading","dashboard-total","preview-total","order-id","order-name","order-qty","order-price","save-order","save-status","row-count","orders-table","orders-body","export-csv"]
    target_map = {name: f"{name.split('-')[0]}-{tag}-{index}" for index, name in enumerate(ids)}
    symbols = {name: f"fn_{tag}_{index}" for index, name in enumerate(["calculateTotal","formatMoney","renderDashboard","renderPreview","previewAmount","exportRows","renderRows","renderAll","saveOrder","readOrders","writeOrders"])}
    basenames = {name: f"mod-{tag}-{i}.js" for i,name in enumerate(["math.js","preview.js","main.js","storage.js","export.js"])}
    basenames.update({"orders.css":f"view-{tag}.css"})
    variants = {}
    for variant in "ABC":
        transformed = {}
        for path, content in files(variant).items():
            text = content.decode("utf-8")
            substitutions = {**symbols, **basenames, **target_map, "SR-A001":f"{tag}-1", "SR-A002":f"{tag}-2",
                             "蓝色记号笔":f"合成甲{tag}", "A5 记事本":f"合成乙{tag}",
                             "units: 3, cents: 1250":f"units: {qty1}, cents: {cents1}",
                             "units: 2, cents: 875":f"units: {qty2}, cents: {cents2}"}
            for old,new in substitutions.items(): text=text.replace(old,new)
            if path == "src/math.js":
                text = ("// QA renamed calculation module.\n" * (3+int(tag[0],16))) + text
            parts = path.split("/")
            parts[-1] = basenames.get(parts[-1],parts[-1])
            transformed["/".join(parts)] = text.encode("utf-8")
        variants[variant] = transformed
    independent = {**ORACLE["requirements"], "R1":{"inputs":[{"units":qty1,"unit_cents":cents1},{"units":qty2,"unit_cents":cents2}],"expected_cents":expected},
      "R3":{"header":ORACLE["requirements"]["R3"]["header"], "rows":[[f"{tag}-1",f"合成甲{tag}",str(qty1),f"{cents1/100:.2f}"],[f"{tag}-2",f"合成乙{tag}",str(qty2),f"{cents2/100:.2f}"]]}}
    return {"tag":tag,"variants":variants,"expected_cents":expected,"faulty_cents":faulty,"targets":target_map,
            "symbols":symbols,"requirements":independent,"calculation_path":f"src/{basenames['math.js']}"}
