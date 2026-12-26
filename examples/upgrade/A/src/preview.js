import { calculateTotal, formatMoney } from "./math.js";
export function previewAmount(orders) {
  return formatMoney(calculateTotal(orders));
}
export function renderPreview(orders) {
  document.getElementById("preview-total").textContent = previewAmount(orders);
}
