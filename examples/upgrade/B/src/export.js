function csvCell(value) {
  const string = String(value);
  return /[",\r\n]/.test(string) ? '"' + string.replace(/"/g, '""') + '"' : string;
}
export function exportRows(orders) {
  const header = ["Reference", "Item", "Units", "Unit Price"];
  const lines = [header.map(csvCell).join(","), ...orders.map(row => [row.id, row.name, row.units, (row.cents / 100).toFixed(2)].map(csvCell).join(","))];
  const url = URL.createObjectURL(new Blob([lines.join("\r\n") + "\r\n"], { type: "text/csv" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "orders.csv";
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
