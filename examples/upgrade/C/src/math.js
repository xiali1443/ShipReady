export function calculateTotal(orders) {
  // Use integer cents and each order quantity.
  return orders.reduce((sum, order) => sum + order.units * order.cents, 0);
}
export function formatMoney(cents) {
  return "¥" + (cents / 100).toFixed(2);
}
