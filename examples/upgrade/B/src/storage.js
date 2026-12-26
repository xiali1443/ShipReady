export const initialOrders = [
  { id: "SR-A001", name: "蓝色记号笔", units: 3, cents: 1250 },
  { id: "SR-A002", name: "A5 记事本", units: 2, cents: 875 },
];
const key = "shipready-order-sample-v1";
export function readOrders() {
  const saved = localStorage.getItem(key);
  return saved === null ? initialOrders.map(row => ({ ...row })) : JSON.parse(saved);
}
export function writeOrders(rows) {
  localStorage.setItem(key, JSON.stringify(rows));
}
