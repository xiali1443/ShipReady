export function calculateTotal(orders) {
  return orders.reduce((sum, order) => sum + order.units * order.cents, 0);
}
export function formatMoney(cents) {
  return "¥" + (cents / 100).toFixed(2);
}
