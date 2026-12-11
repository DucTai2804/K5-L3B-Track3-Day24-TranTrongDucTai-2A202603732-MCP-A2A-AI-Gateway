# Báo cáo Day 24 · Track 3 · Trần Trọng Đức Tài · 2A202603732

Fork: https://github.com/TranTrongDucTai/K5-L3B-Track3-Day24-TranTrongDucTai-2A202603732-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `7e62303` (`2026-12-10 23:33:46 +0700`, commit `"Du doan thi nghiem"` trước lần chạy `fault=0` lúc `2026-12-10T16:34:09Z` tức `23:34:09 +0700`).

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi 503; toàn bộ 402 logical requests thành công ngay ở lần gọi đầu tiên (`attempt = 1`), không có retry và không có case nào rơi vào fallback. |
| `fault=0.05` | ~21 | 0–1 | Với `requests ≈ 402` và xác suất lỗi mỗi lần gọi `p = 0.05`, số lần retry kỳ vọng khoảng `402 * (0.05 / 0.95) ≈ 21`. Xác suất một lời gọi thất bại cả 3 lần liên tiếp (`max_attempts = 3`) là `0.05^3 = 0.000125`, nên số case có ít nhất 1 tool lỗi hết 3 lần là `~402 * 0.000125 ≈ 0.05` (gần như 0 hoặc tối đa 1 case fallback). |
| `fault=0.2` | ~96 | 2–5 | Với `p = 0.2` và `max_attempts = 3`, mỗi request có thể retry tối đa 2 lần nên số retry kỳ vọng khoảng `402 * (0.2 + 0.2^2) ≈ 96` lần. Xác suất thất bại cả 3 lần liên tiếp là `0.2^3 = 0.008`, tương ứng kỳ vọng `402 * 0.008 ≈ 3.2` tool calls hết retry (khoảng 2–5 case bị fallback hoặc hạ cấp). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- Ở `fault=0`: dự đoán khớp chính xác (`retries = 0`, `fallback_cases = 0` trên `requests = 402`).
- Ở `fault=0.05`: thực tế `retries = 20`, `fallback_cases = 0` (`failures = 0`) — rất sát dự đoán `~21` và `0–1`.
- Ở `fault=0.2`: thực tế `retries = 76` (thấp hơn dự đoán `~96` do dao động ngẫu nhiên và vì một số case dừng sớm khi `get_order` hoặc `get_shipment` thất bại), `failures = 1` (`transient = 1` ở `L3A_MOCK_039`), nhưng `fallback_cases = 0` trong `runs.csv`. Nguyên nhân `fallback_cases = 0` dù có 1 failure là do `workflow.py` dùng `gateway.try_call(...)` để chủ động bắt `GatewayError` và hạ cấp `L3A_MOCK_039` về `insufficient_evidence` (`SHIPMENT_NOT_FOUND`) kèm đầy đủ trace `task_assigned`/`handoff`, thay vì ném `GatewayError` ra `cli.py` làm tăng `fallback_cases`.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `workflow_sha`, `requests`, `server_calls`, `retries`, `failures`, `fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `e5b78ebd246e` | 402 | 402 | 0 | 0 | 0 |
| `fault=0.05` | `e5b78ebd246e` | 402 | 422 | 20 | 0 | 0 |
| `fault=0.2` | `e5b78ebd246e` | 402 | 478 | 76 | 1 | 0 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Với `max_attempts = 3`, retry che phủ hoàn toàn lỗi ở `fault=0` (`retries = 0`, `failures = 0` trên `402` requests) và `fault=0.05` (`retries = 20`, `failures = 0` trên `402` requests). Khi tăng lên `fault=0.2`, xác suất hỏng cả 3 lần liên tiếp là $0.2^3 = 0.008$, bắt đầu xuất hiện lỗi không cứu được (`failures = 1` trong `402` requests, dù `retries = 76` đã cứu được 75 lần lỗi đơn lẻ/kép).
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi lần retry gửi thêm 1 request thật tới MCP server nhưng chỉ tính 1 logical request ở client (`server_calls = requests + retries`). Cụ thể: ở `fault=0`, `server_calls - requests = 402 - 402 = 0`; ở `fault=0.05`, `server_calls - requests = 422 - 402 = 20` (bằng đúng `retries = 20`, tăng 4.98%); ở `fault=0.2`, `server_calls - requests = 478 - 402 = 76` (bằng đúng `retries = 76`, tăng 18.91%).
- **Case nào bị ảnh hưởng ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** Ở `fault=0.2`, `failures = 1` rơi vào `L3A_MOCK_039` khi `get_shipment` lỗi 503 cả 3 lần (`TOOL_TRANSIENT`). Nhờ dùng `gateway.try_call(...)`, hệ thống không rơi vào CLI fallback (`fallback_cases = 0`) mà agent chủ động hạ cấp `L3A_MOCK_039` từ kết luận giao hàng thật thành `insufficient_evidence` (`needs_investigation`, `confidence = 0.2`, hoàn `0.0 BRL`) và giữ nguyên được các `evidence_ref` đã lấy trước đó từ `order-agent`.

## 2. Naive so với resilient (`day24 simulate`)

| `scenario` | `naive` | `naive calls` | `resilient` | `resilient calls` | `retry` | `dedup` | `llm` | `detail` |
|---|---|---|---|---|---|---|---|---|
| `happy_path` | OK | 4 | OK | 4 | 0 | 0 | - | - |
| `transient_timeout` | CRASH | 2 | OK | 3 | 1 | 0 | - | `naive: TimeoutError: MCP tool get_payments timed out` |
| `server_503_twice` | CRASH | 1 | OK | 4 | 2 | 0 | - | `naive: RuntimeError: MCP tool get_order failed: 503 service unavailable` |
| `hung_call` | OK | 2 | OK | 3 | 1 | 0 | - | - |
| `full_outage` | CRASH | 2 | FALLBACK | 4 | 2 | 0 | - | `transient -> insufficient_evidence` |
| `not_found` | CRASH | 1 | FALLBACK | 1 | 0 | 0 | - | `not_found -> insufficient_evidence` |
| `bad_response` | CRASH | 2 | FALLBACK | 2 | 0 | 0 | - | `invalid_response -> insufficient_evidence` |
| `duplicate_calls` | OK | 5 | OK | 2 | 0 | 3 | - | - |
| `llm_primary_down` | CRASH | 1 | OK | 1 | 0 | 0 | `secondary` | `naive: LLMError: overloaded` |
| `llm_bad_json` | CRASH | 1 | OK | 1 | 0 | 0 | `secondary` | `naive: ValueError: no JSON object in response` |
| `llm_all_down` | CRASH | 1 | FALLBACK | 1 | 0 | 0 | `rule_fallback` | `LLM down -> rule` |

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: Ở kịch bản `duplicate_calls`, naive gọi server `5` lần cho cùng một yêu cầu; `ResilientGateway` dùng `idempotency_key(case_id, tool_name, arguments)` kết hợp cache kết quả `_results` và gộp các lời gọi song song qua `_inflight` (`inflight_joins`), giảm số lần gọi server từ `5` xuống `2` (`dedup = 3`, tiết kiệm 60% số lần gọi). Tương tự ở `server_503_twice`, naive crash ngay ở lần gọi đầu (`calls = 1`), còn `ResilientGateway._call_with_retry` phân loại `"503 service unavailable"` vào `ErrorKind.TRANSIENT` theo `TRANSIENT_MARKERS` và retry bằng `RetryPolicy` (exponential backoff + jitter, `max_attempts = 3`), giúp vượt qua 2 lần lỗi liên tiếp (`retry = 2`) và thành công ở lần thứ 3.

## 3. Phân tích 3 case

### 3.1 Một case `insufficient_evidence` (`L3A_MOCK_007`)

- **Lời khách**: `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"`
- **Luồng agent & tool**: `coordinator` giao `order-agent` (`task_assigned: LOOKUP_ORDER`). `order-agent` gọi `get_order(order_id="17730abfa8d9d28e57620c6e99043790")` và nhận `data.found = false` kèm cảnh báo với `evidence_ref = "ev_MOCK_qT6DWMpvb_x9kYlargnUxGlyjWgyUxJL"`. `order-agent` ghi `tool_result_consumed` và `handoff` (`ORDER_NOT_FOUND`).
- **Kết luận & confidence**: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.2`, `recommended_refund_brl = 0.0`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, trích dẫn chính `evidence_ref` vắng mặt ở trên. Vì không có bản ghi đơn hàng, hệ thống không đoán dữ liệu hay hoàn tiền.

### 3.2 Một case có `data_conflicts` (`L3A_MOCK_021`)

- **Lời khách**: `"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."`
- **Luồng agent & tool**:
  - `order-agent` gọi `get_order` (`ev_MOCK__Tp-iWVH65SwxKUikybt4oVlj-MdEoE1`) và `get_order_items` (`ev_MOCK_1Z6XXyN_xA5_tmAjHTF5ODkECTg9rZe0`).
  - `shipment-agent` gọi `get_shipment` (`ev_MOCK_I7EYdU87ijPeldxNaq_oF5Hp14uukm4V`) và phát hiện trường `delivered_at` giữa `order_record` và `carrier_tracking` khác nhau.
  - `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_S8SOmlBilKuTZiXMou8UBt1a61AKmGXU`) và `get_policy(topic="data_sources")` (`ev_MOCK_dUcOhDvoyKMQw6dWMxZsvqE4y7sv3cmB`), xác định `carrier_tracking` là nguồn tin cậy hơn (`PREFER_CARRIER_TRACKING`).
- **Kết luận & confidence**: Ngày giao theo `carrier_tracking` trễ hơn `estimated_delivery_date` (tính theo ngày lịch), trong khi `handed_to_carrier_at` không vượt quá `shipping_limit_date` → `primary_issue = "late_delivery_logistics"`, `responsible_parties = [{"party_type": "logistics_provider", "party_id": "carrier_loggi"}]`, `case_status = "action_required"`, hoàn tiền vận chuyển `recommended_refund_brl = 14.1` BRL, `confidence = 0.85` (hạ nhẹ từ 0.9 do có `data_conflicts`).

### 3.3 Một case bạn làm sai hoặc không chắc (`L3A_MOCK_045`)

- **Lời khách**: `"I never received order 710f37eedfb2fb87e94a613ba119a086. Refund me now."`
- **Luồng agent & tool**: `order-agent` gọi `get_order` (`ev_MOCK_enoHzhvGNPrqQQgKNk9OGmwx9yHLR5kg`) và `get_order_items` (`ev_MOCK_HhgOCFUuZoGBhKBDxx3Z1QVF7qekXs7E`); `refund-agent` gọi `get_refunds` (`ev_MOCK_3IaWsFuTDGzfyHzZZdft4OcdXj_9A99P`, không có refund); `shipment-agent` gọi `get_shipment` (`ev_MOCK_OPbzrgrjJb1mr_awKGWUt9M9qHo04t2E`); `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_n6T1ycS4nySTvheFg-AF8yilUSvFaDaZ`).
- **Kết luận & điểm chưa chắc**: Dữ liệu `shipment` cho thấy đơn đã giao vào hoặc trước `estimated_delivery_date`, nên hệ thống kết luận `primary_issue = "unsupported_claim"`, `case_status = "no_action"`, `recommended_refund_brl = 0.0`, `confidence = 0.93`. Điểm chưa chắc ở đây là trong thực tế khách báo `"never received"` có thể là giao nhầm địa chỉ hoặc mất gói hàng sau khi hãng vận chuyển đánh dấu `delivered`, nhưng trong phạm vi 9 tool của lab không có bằng chứng chữ ký người nhận hay ảnh giao hàng; ngoài ra `refund-agent` gọi `get_refunds` theo từ khoá `"never received"` dù đây là case giao hàng, nếu muốn tối ưu efficiency (L3B) thì chỉ nên gọi `get_refunds` sau khi kiểm tra `shipment` thấy chưa giao hoặc bị huỷ.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các quy tắc hoàn tiền, trùng giao dịch và xung đột nguồn được thiết kế khớp với schema tiêm thêm của khoá học, nên không phản ánh đầy đủ sự đa dạng của cổng thanh toán hoặc trạng thái hoàn tiền phức tạp ngoài thực tế (ví dụ hoàn tiền một phần, chargeback). |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại `_classify_claim` dựa trên 18 mẫu câu tiếng Anh hoạt động chính xác trên tập 100 case, nhưng sẽ dễ phân loại sai nếu gặp tin nhắn khách hàng thật có nhiều ngôn ngữ, viết tắt, sai chính tả hoặc diễn đạt mơ hồ. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 được tiêm độc lập theo xác suất cố định trên `localhost`, chưa mô phỏng được lỗi tương quan theo thời gian (outage kéo dài hàng phút) hay nghẽn mạng thật khiến circuit breaker hoặc hàng đợi thực tế cần điều chỉnh khác. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm số đo độ khớp với đáp án chuẩn và các ràng buộc cấu trúc trên 100 case mô phỏng, không đánh giá được trải nghiệm giao tiếp thực tế hay mức độ hài lòng của khách hàng như nhân viên chăm sóc khách hàng thật. |

## 5. Ghi nhận hỗ trợ

- **Công cụ AI**: Sử dụng Antigravity AI Assistant để hỗ trợ thiết lập môi trường Python 3.12 trên Windows, viết khung điều phối multi-agent trong `src/student_agent/workflow.py`, kiểm tra lint/test và tổng hợp số liệu từ `results/runs.csv`. Toàn bộ logic nghiệp vụ và quyết định thiết kế đã được đọc, chạy thử và kiểm chứng trực tiếp trên 100 case.
- **Tài liệu đã đọc**: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `CHECKPOINTS.md`, `RUBRIC.md`, `RULES.md`, `SUBMISSION.md`, `contracts/schemas/l3a-output-v2.schema.json`.
- **Trao đổi**: Làm bài cá nhân, không sao chép code hay số đo từ học viên khác.

## 6. Bonus (nếu làm)

Không thực hiện phần bonus trong lần nộp này.
