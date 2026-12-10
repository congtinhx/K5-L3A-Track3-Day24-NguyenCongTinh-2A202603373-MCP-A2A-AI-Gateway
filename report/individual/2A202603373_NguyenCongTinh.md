# Báo cáo Day 24 · Track 3 · Nguyễn Công Tình · 2A202603373

Fork: https://github.com/congtinhx/K5-L3A-Track3-Day24-NguyenCongTinh-2A202603373-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `2d463cd` ("Du doan thi nghiem", 2026-12-10 19:35:44 +07:00), trước lần chạy `fault=0` đầu tiên lúc 2026-12-10T12:38:07Z (19:38:07 +07:00) trong `results/runs.csv`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi nên mọi lời gọi thành công ngay lần đầu; lần chạy `dev` cho thấy 480 `requests` = 480 `server_calls`. |
| `fault=0.05` | khoảng 25 (20–35) | 0 | Mỗi lần gọi lỗi với xác suất 0,05, kỳ vọng số lần retry ≈ 480 × (0,05 + 0,05²) ≈ 25. Một request chỉ thất bại hẳn khi cả 3 lần thử đều lỗi: 0,05³ ≈ 0,000125, × 480 ≈ 0,06 request, nên gần như chắc chắn 0 fallback. |
| `fault=0.2` | khoảng 110 (90–130) | khoảng 3–4 (1–7) | Retry kỳ vọng ≈ 480 × (0,2 + 0,2²) ≈ 115. Xác suất một request hết 3 lần thử là 0,2³ = 0,008, × ~480 ≈ 3,8 request hỏng; mỗi request hỏng làm `gateway.call` raise `GatewayError` nên cả case rơi về fallback `insufficient_evidence`. Case fallback dừng sớm nên `requests` sẽ thấp hơn 480 một chút. |

Dự đoán thêm: ở mọi điều kiện `server_calls` = `requests` + `retries` (lần thử cuối của request hỏng
cũng được đếm là một server call), và `cache_hits` = 0 vì workflow không gọi lại cùng
`(case_id, tool, args)` trong một case.

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: dự đoán **đúng** (0 retry, 0 fallback; 480 `requests` = 480 `server_calls`).
- `fault=0.05`: `retries` = 21 nằm trong khoảng dự đoán 20–35, nhưng `fallback_cases` = 1 (case
  `L3A_MOCK_091`) chứ không phải 0. Dự đoán **sai** ở fallback. Cơ chế: một request chỉ thất bại khi
  cả 3 lần thử đều trúng lỗi, xác suất 0,05³ = 0,000125 mỗi request; với ~480 request, xác suất có ít
  nhất một request hỏng là 1 − (1 − 0,000125)^480 ≈ 6 %. Mình đã coi kỳ vọng 0,06 là "chắc chắn 0",
  nhưng đây là sự kiện hiếm chứ không phải bất khả; lần chạy này rơi vào 6 % đó. `ResilientGateway`
  không có gì sai: retry đúng 3 lần, phân loại `transient`, rồi CLI chuyển case về fallback.
- `fault=0.2`: `retries` = 96, nằm trong khoảng dự đoán 90–130 nhưng dưới kỳ vọng 115; `fallback_cases`
  = 2, nằm trong khoảng 1–7 nhưng thấp hơn kỳ vọng 3,8. Cả hai sai lệch là dao động ngẫu nhiên của một
  lần chạy (độ lệch chuẩn của số lần lỗi ở 574 lần gọi với p = 0,2 là √(574·0,2·0,8) ≈ 9,6).
- Dự đoán phụ **đúng**: `server_calls` = `requests` + `retries` ở cả 3 điều kiện (480 = 480 + 0;
  499 = 478 + 21; 574 = 478 + 96) và `cache_hits` = 0.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `3a4271763bb6` | 480 | 480 | 0 | 0 | 0 |
| `fault=0.05` | `3a4271763bb6` | 478 | 499 | 21 | 1 (transient) | 1 |
| `fault=0.2` | `3a4271763bb6` | 478 | 574 | 96 | 2 (transient) | 2 |
| `final` (fault 0, lần được chấm) | `3a4271763bb6` | 480 | 480 | 0 | 0 | 0 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, 21 lần retry che được 21/22 lời gọi lỗi
  (chỉ 1 `failure`), 99/100 case vẫn có kết luận. Ở `fault=0.2`, 96 retry che được 96/98 lời gọi lỗi
  và 98/100 case. Retry 3 lần che gần hết lỗi đến `fault=0.2`, nhưng không che được 100 %: tỉ lệ
  request hỏng tăng theo p³ (0,000125 ở 0,05 → 0,008 ở 0,2, gấp 64 lần), nên fallback bắt đầu xuất
  hiện rải rác từ `fault=0.05` (1 case ở lần chạy này) và tăng ở `fault=0.2` (2 case).
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời
  gọi logic của agent, `server_calls` đếm mọi lần thử thật tới server; mỗi lần retry là thêm một server
  call cho cùng một request. Chênh lệch đúng bằng `retries`: +21 ở `fault=0.05` (499 so với 478,
  +4,4 %) và +96 ở `fault=0.2` (574 so với 478, +20 %). Ở `fault=0`, hai số bằng nhau (480). `requests`
  giảm từ 480 xuống 478 ở cả hai điều kiện có lỗi vì case bị fallback dừng giữa chừng, không gọi các
  tool còn lại.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? `L3A_MOCK_058`
  và `L3A_MOCK_074`, cả hai do `get_refunds` lỗi 503 cả 3 lần. Ở lần chạy `fault=0` (và `final`), 058
  là `unavailable_order_paid` hoàn 98,90 BRL và 074 là `canceled_order_paid` hoàn 185,22 BRL; khi
  fallback, cả hai thành `insufficient_evidence` / `needs_investigation`, confidence 0,2, hoàn 0 BRL,
  không trích evidence nào. Kết luận không sai theo hướng nguy hiểm (không bịa tiền hoàn) nhưng khách
  bị chậm xử lý và hai case này mất điểm. Vì vậy bài nộp dùng lần chạy `final` với `fault=0`
  (0 fallback).

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `server_503_twice`: naive CRASH sau 1 lời gọi (`RuntimeError: ... 503 service unavailable`).
  Resilient OK sau 4 lời gọi với 2 retry: `classify()` thấy marker `503` / `unavailable` /
  `try again` trong `TRANSIENT_MARKERS` nên xếp lỗi là `ErrorKind.TRANSIENT`, `_call_with_retry` chờ
  theo `RetryPolicy.delay` (exponential backoff 0,5 s → 1 s, jitter ±25 %) rồi gọi lại, tối đa
  `max_attempts = 3`.
- `duplicate_calls`: naive gọi server 5 lần cho cùng một request (mỗi lần sinh một `evidence_ref`
  mới trong audit); resilient chỉ gọi 2 lần, 3 lần còn lại được gộp (`dedup` = 3) nhờ
  `idempotency_key(case_id, tool, args)`: kết quả thành công được cache trong `_results`, lời gọi
  đồng thời cùng khoá chờ chung một future trong `_inflight`.
- `full_outage`: resilient không crash mà FALLBACK `insufficient_evidence` sau 4 lời gọi, đúng
  như hai case `L3A_MOCK_058` / `L3A_MOCK_074` ở `fault=0.2`.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**`L3A_MOCK_007`** (lần chạy `final`, `fault=0`). Khách nói: "I paid for order 17730abf... and never
heard back". Coordinator xếp lời khai vào chủ đề `unknown` (không khớp regex nào) và giao
`LOOKUP_ORDER` cho order-agent. `get_order` trả `found=false` (ref
`ev_MOCK_wbQU5x_e6WI8TjyFLhIEXQneAslyrNg5`, có warning "entity not found in source system"). Đây là
**bằng chứng của sự vắng mặt**: hệ thống không có đơn này, nên không thể kiểm thanh toán, giao hàng
hay hoàn tiền. Kết luận `insufficient_evidence`, `needs_investigation`, confidence 0,2, hoàn 0 BRL,
hành động `REQUEST_PROOF_OF_PURCHASE` + `ESCALATE_TO_MANUAL_REVIEW`, trích dẫn đúng 1 ref đó. Không
phải `unsupported_claim` vì không có evidence nào **nói ngược** lời khách; chỉ là không có evidence.
Verifier: `PASS` (confidence 0,2 ≤ 0,4, không có tiền hoàn). 9/100 case có cùng mẫu này.

### 3.2 Một case có `data_conflicts`

**`L3A_MOCK_021`** (lần chạy `final`). Khách nói đơn be8e8221... "arrived 22 days late". Các agent:
order-agent (`get_order`, `get_order_items`), payment-agent (`get_payments`), shipment-agent
(`get_shipment`), policy-agent (`get_policy` `data_sources` và `late_delivery`); 6 lời gọi MCP.

- Xung đột: order record ghi `order_delivered_customer_date` = 2018-01-08 17:35:24, carrier tracking
  ghi `delivered_at` = 2018-01-09 19:35:24 (lệch 1 ngày 2 giờ). Shipment-agent báo xung đột ở field
  `delivered_at`; policy `data_sources` nói carrier tracking (shipment) là nguồn tin cậy, nên output
  ghi `data_conflicts = [{field: delivered_at, sources: [order, shipment], selected_source: shipment,
  resolution_code: CARRIER_TRACKING_AUTHORITATIVE}]`.
- Trễ: ngày giao 2018-01-09 so với ngày hẹn 2017-12-18 → trễ 22 ngày lịch (khớp lời khách; theo
  order record sẽ là 21 ngày, nhưng cả hai nguồn đều cho kết luận "trễ").
- Trách nhiệm: `handed_to_carrier_at` 2017-11-29 18:59:01 sớm hơn `shipping_limit_date`
  2017-12-04 03:31:44, nên seller bàn giao đúng hạn → `late_delivery_logistics`, bên chịu trách nhiệm
  `logistics_provider` `carrier_loggi`.
- Tiền: policy `late_delivery` → hoàn toàn bộ `freight_value` = 14,10 BRL, `entity_id` = order_id.
- Evidence trích dẫn: 5 ref (order, items, shipment, 2 policy). Ref `get_payments` đã được dùng để
  kiểm nhưng không trích vì không hỗ trợ kết luận trễ. Confidence 0,85 (hạ từ 0,9 vì có xung đột
  nguồn). Verifier: `PASS`. 6/100 case có `data_conflicts` (021, 022, 046, 063, 092, 094), đều ở
  `delivered_at`.

### 3.3 Một case bạn làm sai hoặc không chắc

**`L3A_MOCK_008`** (`payment_mismatch`). Khách nói bị trừ nhiều hơn giá đơn. Evidence: item
price 52,00 + freight 15,21 = 67,21 BRL; `get_payments` có một capture `pay_efd6cc95f045e1b0` =
86,27 BRL. Policy `payments` ("overcharge: refund the difference") → hoàn 86,27 − 67,21 = 19,06 BRL.
Loại vấn đề và số tiền mình khá chắc (confidence 0,9). Phần **không chắc**:

1. `refund_lines[].entity_id`: mình dùng `payment_reference` của capture thu thừa (khi chỉ có một
   capture), còn policy `refund` ghi `refund_line_entity: order_id` cho đơn huỷ/hết hàng. Policy
   `payments` không nói entity nào, nên scorer có thể chờ `order_id`.
2. `responsible_parties`: mình gán `payment_provider` cho thu thừa, nhưng cũng có thể là `platform`
   (sàn tính sai tổng tiền) — evidence không cho biết lỗi nằm ở đâu.

Cách sửa: hỏi coach/đọc thêm policy để chốt quy ước entity cho thu thừa; nếu policy không nói, ghi
`party_type = unknown` thay vì đoán, và hạ confidence xuống khoảng 0,75 để phản ánh phần không chắc
này. Tương tự, `L3A_MOCK_022` có 2 seller cùng bàn giao muộn (cả hai item có hạn
2017-04-26 21:01:54, bàn giao 2017-05-04 11:36:47); mình quy trách nhiệm cho cả hai seller, nhưng
không có evidence tách phần lỗi của từng seller.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Refund, capture trùng, thu thừa và xung đột nguồn là dữ liệu sinh, rất "sạch" (vd mọi capture trùng có đúng cùng `authorization_id` và số tiền, mọi refund `pending` đều còn hạn SLA). Bộ luật của mình đạt phân bố đều 9–10 case cho mỗi loại trên dữ liệu này, nhưng điều đó không chứng minh nó đúng với dữ liệu thanh toán thật có capture một phần, đảo ngược, chargeback. |
| Lời khai sinh từ khoảng 15 mẫu câu tiếng Anh, nên regex `classify_claim` bắt được 100/100 case. Với tin nhắn thật (tiếng Bồ Đào Nha/Việt, mơ hồ, nhiều vấn đề trong một tin), regex sẽ xếp nhầm chủ đề; vì shipment-agent chỉ được gọi khi chủ đề là `delivery` hoặc đơn chưa huỷ, một lời khai bị xếp nhầm có thể bỏ sót evidence cần thiết. Cần LLM qua `llm_gateway.py` có rule fallback. |
| Lỗi là 503 độc lập, đều theo xác suất cho mọi tool và không có độ trễ thật, nên con số "retry che được 96/98 lỗi ở fault=0.2" chỉ đúng với lỗi ngẫu nhiên độc lập. Lỗi thật thường theo đợt (cả một dịch vụ sập vài phút): khi đó 3 lần retry với backoff tổng ~1,5 s sẽ cùng thất bại và số fallback cao hơn nhiều so với p³. Mỗi lần chạy chỉ có 1 mẫu nên 1 fallback ở fault=0.05 không đủ để ước lượng tỉ lệ. |
| Scorer so với đáp án do người ra đề quy ước (vd entity của dòng hoàn tiền, bên chịu trách nhiệm cho thu thừa); điểm cao nghĩa là khớp quy ước đó, không có nghĩa là nhân viên CSKH thật sẽ đồng ý. Những chỗ mình không chắc (mục 3.3) có thể mất điểm dù lập luận có cơ sở, và ngược lại. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **AI**: Claude (Anthropic, Claude Opus) chạy trong ứng dụng Claude trên máy mình, hỗ trợ: tải dữ
  liệu Olist từ Kaggle qua Chrome, cài môi trường, đọc dữ liệu qua MCP để thiết kế luật, viết
  `src/student_agent/workflow.py`, điền `ARCHITECTURE.md`, chạy các lần `day24 run` và soạn nháp báo
  cáo này. Mình đã đọc lại code và đối chiếu số liệu với `results/runs.csv`; mình chịu trách nhiệm
  giải thích mọi dòng trong `workflow.py`.
- **Tài liệu**: README.md, docs/GUIDE.md, docs/mock-server.md, docs/resilience.md, RULES.md,
  RUBRIC.md, schema `contracts/schemas/l3a-output-v2.schema.json`.
- **Người đã trao đổi**: không có.

## 6. Bonus (nếu làm)

Không làm bài bonus.
