# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py` (Nguyễn Công Tình · 2A202603373). Tài liệu mô tả
quyết định kiểm chứng được qua code và trace; không chứa prompt hay chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
   │  (CLI ghi case_received)
   ▼
Coordinator ── classify_claim(message) → chủ đề lời khai (refund / canceled / unavailable /
   │                                      payment / delivery / unknown), chỉ để chọn câu hỏi
   │ task_assigned
   ├──► order-agent    get_order, get_order_items  ──(found=false)──► insufficient_evidence
   ├──► payment-agent  get_payments                (luôn chạy khi đơn tồn tại)
   ├──► refund-agent   get_refunds                 (đơn canceled/unavailable hoặc lời khai về refund/huỷ)
   ├──► shipment-agent get_shipment                (đơn không bị huỷ, hoặc lời khai về giao hàng)
   │        handoff + decision_code + evidence_refs
   ▼
Coordinator quyết định primary_issue theo thứ tự ưu tiên (mục 3)
   ├──► policy-agent   get_policy(topic)  → policy_decided; thêm get_policy("data_sources") khi có xung đột
   ├──► order-agent    get_seller(seller_id) chỉ khi kết luận late_delivery_seller
   ▼
Verifier (không gọi tool) ── PASS hoặc DOWNGRADE_<lý do> → verification_completed
   ▼
outputs/<case_id>.json, traces/trace.jsonl (CLI ghi case_finalized), results/runs.csv

Mọi lời gọi MCP: agent → ResilientGateway (idempotency, retry 3 lần, timeout 60 s) → MCP server
(Bearer MCP_API_KEY, audit.jsonl). Hết retry → GatewayError → CLI ghi fallback insufficient_evidence.
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (case_id, referenced_order_ids, received_at, customer_message) | Phân loại lời khai bằng regex, giao việc, chọn `primary_issue` theo thứ tự ưu tiên, ghép output. **Không gọi tool.** | `task_assigned` (target, decision_code); output nháp cho verifier |
| Order/item | `order_id`; sau đó danh sách `seller_id` bị quy trách nhiệm | Kiểm đơn có tồn tại, trạng thái, item, tổng tiền hàng + phí ship, phí ship, `shipping_limit_date` muộn nhất; tra seller khi seller chịu trách nhiệm. Tool: `get_order`, `get_order_items`, `get_seller` | `ORDER_FOUND` / `ORDER_NOT_FOUND`, `SELLER_FOUND` |
| Payment | `order_id`, tổng tiền hàng + ship | Lấy các capture, tìm capture trùng (cùng `authorization_id` và cùng số tiền), thu thừa, trả nhiều phần hợp lệ. Tool: `get_payments` | `DUPLICATE_CAPTURE` / `OVERCHARGE` / `VALID_SPLIT_PAYMENT` / `CAPTURES_MATCH_ORDER` / `NO_CAPTURE` |
| Shipment | `order_id`, order record, `shipping_limit_date` muộn nhất | Xác định trễ theo **ngày lịch** (`delivered_at` so với `estimated_delivery_date`), trách nhiệm theo **thời điểm đầy đủ** (`handed_to_carrier_at` so với `shipping_limit_date`), phát hiện xung đột order ↔ shipment. Tool: `get_shipment` | `LATE_SELLER_HANDOVER` / `LATE_IN_TRANSIT` / `DELIVERED_ON_TIME` / `NOT_DELIVERED` / `SHIPMENT_NOT_FOUND` |
| Refund | `order_id`, `received_at` | Trạng thái hoàn tiền: `failed`, `pending` còn hạn (`received_at` ≤ `expected_by`) hay quá hạn. Tool: `get_refunds` | `REFUND_FAILED` / `REFUND_PENDING_WITHIN_SLA` / `REFUND_PENDING_PAST_SLA` / `NO_REFUND` |
| Policy | `topic` do coordinator chọn | Lấy luật nghiệp vụ áp dụng cho loại vấn đề; với xung đột nguồn lấy `data_sources`. Tool: `get_policy` | `policy_decided` + `handoff` với decision code (vd `REFUND_FREIGHT_FOR_LATE_DELIVERY`) |
| Verifier | Output nháp + danh sách ref đã nhận/đã dùng trong case | Kiểm invariant (mục 6), hạ cấp nếu sai. **Không gọi tool.** | `verification_completed` (`PASS` hoặc `DOWNGRADE_<lý do>`) |

Quyền gọi tool được ép bằng cấu trúc code: mỗi hàm agent chỉ gọi `inv.fetch(...)` với tool của miền
mình; coordinator và verifier không có lời gọi gateway nào.

## 3. Giao tiếp giữa các agent

- **Envelope**: mọi agent dùng chung một `Investigation(case_id, trace, gateway)`. Coordinator truyền
  tham số tối thiểu (order_id, tổng tiền, mốc thời gian), agent trả về một dict kết quả có `ref`
  (evidence_ref) và một `finding/code`. Correlation duy nhất là `case_id`: mọi lời gọi gateway và mọi
  trace event đều mang `case_id` của case đang xử lý; sau case, CLI gọi `gateway.forget_case`.
- **Điều kiện handoff / thứ tự quyết định** của coordinator:
  1. Không có order hoặc `get_order` trả `found=false` → `insufficient_evidence` (dừng, chỉ trích ref
     của `get_order`).
  2. Refund `failed` → `refund_failed`; refund `pending` còn hạn → `refund_pending` (`no_action`);
     `pending` quá hạn → `needs_investigation`.
  3. Đơn `canceled` / `unavailable` mà có capture → `canceled_order_paid` / `unavailable_order_paid`.
  4. Capture trùng → `duplicate_charge`; tổng capture > tiền hàng + ship → `payment_mismatch`.
  5. Shipment đã giao và trễ → `late_delivery_seller` hoặc `late_delivery_logistics`.
  6. Nhiều capture có tổng đúng bằng tiền hàng + ship và lời khai về thanh toán → `valid_split_payment`.
  7. Evidence có và nói ngược lời khai (giao đúng hạn, capture khớp) → `unsupported_claim`.
  8. Còn lại → `insufficient_evidence` / `needs_investigation`, confidence 0,3.
- **Timeout và vòng lặp**: luồng là một DAG cố định, mỗi agent được giao tối đa một lần cho mỗi task
  (seller lookup và policy là task riêng), không có vòng lặp hỏi lại. Timeout và retry nằm ở
  `ResilientGateway` (60 s mỗi lời gọi, tối đa 3 lần), agent không tự retry.
- **Trace**: chỉ ghi `task_assigned`, `tool_result_consumed`, `handoff`, `policy_decided`,
  `verification_completed` với decision code; không ghi lời khách, prompt hay dữ liệu cá nhân.

## 4. Evidence lifecycle

1. `EvidenceGateway.call` kiểm envelope `day24-mcp-evidence-v1` bằng JSON Schema; response sai
   contract → `ValueError` → `ErrorKind.INVALID_RESPONSE`, không dùng dữ liệu đó.
2. `Investigation.fetch` lưu evidence vào `received[evidence_ref]`, thêm ref vào `consumed` và emit
   `tool_result_consumed` (actor = agent gọi, `tool_name`, `evidence_refs=[ref]`) ngay khi agent dùng
   kết quả.
3. Coordinator chỉ trích dẫn ref **hỗ trợ kết luận**: ví dụ `payment_mismatch` trích order, items,
   payments, policy `payments`; không trích shipment. Ref của entity `found=false` vẫn được trích làm
   bằng chứng vắng mặt.
4. `evidence_refs` của output là tập con của `consumed` (verifier kiểm). Ref không bao giờ được tạo,
   sửa hay dùng lại giữa các case: `Investigation` được tạo mới cho mỗi case, cache idempotency có
   `case_id` trong khoá và bị xoá bằng `forget_case`.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict (order ≠ shipment ở `delivered_at`, `handed_to_carrier_at`, `estimated_delivery_date`) | Không | Policy-agent gọi `get_policy("data_sources")`; dùng carrier tracking (shipment) để kết luận, ghi `data_conflicts` với `selected_source="shipment"`; confidence hạ từ 0,9 xuống 0,85 | `policy_decided`, `CARRIER_TRACKING_AUTHORITATIVE` |
| Invalid specialist result (tổng refund lệch, ref lạ, refund > tiền đã capture, `no_action` có tiền hoàn...) | Không | Verifier hạ cấp: `insufficient_evidence` / `needs_investigation`, confidence 0,2, xoá refund, chỉ giữ ref thật, hành động `ESCALATE_TO_MANUAL_REVIEW` | `verification_completed`, `DOWNGRADE_<lý do>` |

Workflow dùng `gateway.call` (không phải `try_call`): khi một nguồn bắt buộc không trả lời sau 3 lần
thử, cả case rơi về fallback của CLI thay vì kết luận dựa trên dữ liệu thiếu. Không dùng LLM: lời khai
chỉ dùng để chọn câu hỏi, bộ luật regex đủ cho bộ case sinh từ mẫu câu.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

Verifier (`verifier()` trong `workflow.py`) kiểm trước khi trả output:

1. **Money totals**: tổng `refund_lines[].amount_brl` = `recommended_refund_brl` (sai số ≤ 0,005).
2. **Evidence ownership**: mọi ref trong `evidence_refs` có trong `received` của chính case này.
3. **Claim linkage**: mọi ref được trích dẫn đã có `tool_result_consumed` (`consumed`).
4. **Responsibility/action consistency**: `no_action` thì không hoàn tiền; `action_required` thì có
   ít nhất một hành động.
5. **Confidence bounds**: `confidence` ∈ [0, 1]; `insufficient_evidence` thì confidence ≤ 0,4 và
   không hoàn tiền.
6. **Không hoàn quá tiền đã thu**: `recommended_refund_brl` ≤ tổng capture `captured` từ evidence
   payment của case.
7. **Kết luận có evidence**: mọi kết luận khác `insufficient_evidence` phải có ít nhất một ref.
8. **Schema và entity scope**: CLI kiểm output theo `l3a-output-v2`; entity chỉ lấy từ evidence
   (order_id của case, item/seller từ `get_order_items`, payment_reference từ `get_payments`,
   shipment_id từ `get_shipment`), server từ chối entity ngoài phạm vi case.

Vi phạm bất kỳ → hạ cấp (không "sửa cho đẹp"), decision code `DOWNGRADE_<lỗi đầu tiên>`.

## 7. Reproducibility

- Python 3.11.18, cài bằng `pip install -e ".[dev]"` theo ràng buộc phiên bản trong `pyproject.toml`
  (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema>=4.25,<5`).
- Không dùng LLM (`LLM_PROVIDER` trống), không có random seed trong workflow: cùng dữ liệu cho cùng
  kết luận. Lỗi tiêm của server (`--fault-rate`) là ngẫu nhiên nên `retries` / `fallback_cases`
  thay đổi giữa các lần chạy.
- Concurrency: các case chạy tuần tự, trong một case các agent gọi tool tuần tự (1 lời gọi đang chạy
  tại một thời điểm); khoảng 4–7 lời gọi MCP mỗi case, 480 lời gọi cho 100 case.
- Lệnh: `day24 mock-server [--fault-rate F]`, `day24 run --note "<điều kiện>"`, `day24 validate`,
  `day24 package`, `day24 verify --mssv 2A202603373`.
- Dữ liệu: `day26-cases-v2.zip` (SHA-256 kiểm trong script) + Olist Kaggle, `world.json` kiểm mã băm
  khi build. Không ghi API key vào repo (`.env` bị `.gitignore` chặn).
