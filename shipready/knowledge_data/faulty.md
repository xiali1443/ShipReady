# Local fixture acceptance requirements

## REQ-100: Load the Dispatch Desk dashboard
The initial view must show the order list and its two example records: Blue Marker and A5 Notebook.
Check the actual visible rows after navigation, not just the presence of navigation chrome.
打开页面、工作台、订单列表、示例记录。

## REQ-101: Save and retain a record after refresh
When a user submits a valid new order, show the submitted record in the list.
Refreshing the page must retain that record and its submitted values.
A success message alone is not evidence of persistence.
保存、新增、提交、刷新、持久化。

## REQ-102: Search the current records
Search results must match the entered query against searchable order fields.
A query that matches no record must display an empty state rather than a fixed result.
搜索、筛选、不匹配、空状态。

## REQ-103: Export meaningful CSV
An order CSV download must contain the columns Reference, Item, Units and Unit Price, with data from the current orders.
Check parsed content against the records, not only the file name or download event.
下载、导出、文件内容、表格数据。

## REQ-104: Calculate the displayed order total
The displayed amount must sum quantity multiplied by unit price for each order.
The initial Blue Marker (3 × ¥12.50) and A5 Notebook (2 × ¥8.75) should total ¥55.00.
金额、单价、数量、计算。

## REQ-105: Keep the mobile work area usable
At a 390 pixel wide viewport, main controls remain visible and interactable.
Important text and actions must not require horizontal page scrolling.
手机、移动端、按钮、可点击、横向滚动、溢出。

## REQ-106: Prevent duplicate records on repeat submission
Repeating the same submission must not add duplicate records for the same order identifier.
Check the resulting record count rather than relying on toast notifications.
重复提交、幂等、订单号、记录数。
