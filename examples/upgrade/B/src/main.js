import { readOrders, writeOrders } from "./storage.js";
import { calculateTotal, formatMoney } from "./math.js";
import { renderPreview } from "./preview.js";
import { exportRows } from "./export.js";
let orders = readOrders();
function renderDashboard(orders) {
  document.getElementById("dashboard-total").textContent = formatMoney(calculateTotal(orders));
  document.getElementById("row-count").textContent = String(orders.length);
}
function renderRows(orders) {
  const body = document.getElementById("orders-body");
  body.replaceChildren();
  for (const order of orders) {
    const tr = document.createElement("tr");
    for (const value of [order.id, order.name, order.units, formatMoney(order.cents)]) {
      const td = document.createElement("td");
      td.textContent = String(value);
      tr.append(td);
    }
    body.append(tr);
  }
}
function renderAll() {
  renderDashboard(orders);
  renderPreview(orders);
  renderRows(orders);
}
function saveOrder() {
  const status = document.getElementById("save-status");
  const id = document.getElementById("order-id").value.trim();
  const name = document.getElementById("order-name").value.trim();
  const units = Number(document.getElementById("order-qty").value);
  const cents = Math.round(Number(document.getElementById("order-price").value) * 100);
  if (!id || !name || !Number.isSafeInteger(units) || units < 1 || !Number.isSafeInteger(cents) || cents <= 0) {
    status.textContent = "输入无效";
    return;
  }
  if (orders.some(order => order.id === id)) {
    status.textContent = "编号已存在";
    return;
  }
  orders.push({ id, name, units, cents });
  writeOrders(orders);
  renderAll();
  status.textContent = "保存成功";
}
document.getElementById("save-order").addEventListener("click", saveOrder);
document.getElementById("export-csv").addEventListener("click", () => exportRows(orders));
renderAll();
