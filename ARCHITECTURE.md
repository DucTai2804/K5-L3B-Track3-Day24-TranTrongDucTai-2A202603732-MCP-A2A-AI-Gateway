# Architecture Record · Day 24 · Track 3

## 1. System overview

Hệ thống điều tra khiếu nại theo mô hình **Coordinator – Specialists – Verifier** qua **MCP Evidence Gateway**:

```text
inputs/<case_id>.json
        │
        ▼
  [Coordinator] ──(task_assigned)──► [Order/Item] ──► get_order, get_order_items
        │                                 │ (handoff)
        ├──(task_assigned)──► [Refund]    ├──► get_refunds
        ├──(task_assigned)──► [Payment]   ├──► get_payments
        ├──(task_assigned)──► [Shipment]  ├──► get_shipment
        └──(task_assigned)──► [Policy]    └──► get_policy(topic)
                                               │
                                               ▼
                                      ResilientGateway (idempotency, retry, timeout)
                                               │
                                               ▼
                                      MCP Evidence Server (mock-server)
        │
        ▼ (ghép draft output + evidence_refs)
   [Verifier] ──(kiểm tra invariant, hạ cấp nếu vi phạm)──► verification_completed
        │
        ▼
outputs/<case_id>.json + traces/trace.jsonl + results/runs.csv
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (`case_id`, `referenced_order_ids`, `customer_message`, `received_at`) | Phân loại sơ bộ lời khiếu nại (`_classify_claim`), điều phối agent theo luồng nghiệp vụ, tổng hợp kết quả nháp | `task_assigned` tới từng specialist; nhận `handoff`; xuất draft cho Verifier |
| Order/Item | `case_id`, `order_id` | Gọi `get_order` và `get_order_items`; kiểm tra đơn có tồn tại không (`found`), lấy `order_status`, danh sách `items`, `price`, `freight_value`, `shipping_limit_date`, `seller_id` | `ORDER_FOUND`, `ORDER_FOUND_NO_ITEMS`, `ORDER_NOT_FOUND`, `NO_ORDER_ID`, hoặc `ORDER_TOOL_ERROR_*` |
| Refund | `case_id`, `order_id` | Gọi `get_refunds` khi đơn `canceled`/`unavailable` hoặc lời khách nhắc tới hoàn tiền / chưa nhận được hàng; xác định trạng thái `pending` / `failed` | `REFUND_FOUND`, `NO_REFUND_RECORD`, hoặc `REFUND_TOOL_ERROR` |
| Payment | `case_id`, `order_id`, `items` | Gọi `get_payments`; lọc giao dịch `captured`, phát hiện `duplicate_charge` (cùng `authorization_id` và `payment_value`), `payment_mismatch` (tổng thu > tiền hàng + ship), hoặc `valid_split_payment` | `PAYMENTS_FOUND`, `NO_PAYMENTS`, hoặc `PAYMENT_TOOL_ERROR` |
| Shipment | `case_id`, `order_id`, `order_data` | Gọi `get_shipment`; kiểm tra ngày giao thực tế (`delivered_at`) so với ngày dự kiến (`estimated_delivery_date`), mốc bàn giao (`handed_to_carrier_at`), phát hiện xung đột với `order_record` | `SHIPMENT_FOUND`, `SHIPMENT_NOT_FOUND`, hoặc `SHIPMENT_TOOL_ERROR` |
| Policy | `case_id`, danh sách `topic` | Gọi `get_policy(topic)` cho đúng miền (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`) để xác nhận luật áp dụng | `policy_decided` (`POLICY_<TOPIC>`) và `handoff` (`POLICY_CONSULTED`) |
| Verifier | Draft output + `CaseContext` | Không gọi MCP tool; kiểm tra toàn bộ invariant (evidence provenance, entity scope, tổng tiền hoàn, trạng thái/hành động, bounds confidence), hạ cấp nếu không đạt | `verification_completed` (`PASS` hoặc `DOWNGRADED_*`) |

Quyền gọi tool được tách chặt theo miền: chỉ specialist phụ trách miền nào mới được gọi tool của miền đó; Coordinator và Verifier không gọi MCP tool trực tiếp.

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation**: Mọi bước dùng chung `CaseContext` gắn với `case_id` duy nhất của case đang xử lý; `ResilientGateway` đưa `case_id` vào `idempotency_key(case_id, tool, args)` nên không bao giờ rò rỉ dữ liệu giữa các case.
- **Điều kiện handoff**:
  1. Coordinator gửi `task_assigned` (`actor="coordinator"`, `target=<agent>`, `decision_code=<ACTION>`).
  2. Specialist gọi MCP qua `gateway.try_call(...)`, ghi `tool_result_consumed` với `evidence_refs=[ref]` ngay khi dùng dữ liệu.
  3. Specialist trả dữ liệu có cấu trúc về Coordinator kèm `handoff` (`actor=<agent>`, `target="coordinator"`, `decision_code=<RESULT_CODE>`).
- **Tránh vòng lặp & timeout**: Luồng thực thi là DAG xác định (Order → Refund/Payment/Shipment → Policy → Verifier), không có chu trình gọi ngược; mỗi lời gọi MCP chịu `call_timeout = 60.0s` và tối đa `max_attempts = 3` ở `ResilientGateway`. Trace chỉ ghi `event_type`, `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs` — tuyệt đối không ghi prompt hay chuỗi suy luận.

## 4. Evidence lifecycle

1. Mọi phản hồi MCP được `mcp_gateway.py` kiểm tra theo `contracts/schemas/mcp-evidence-response-v1.schema.json`.
2. `CaseContext.consume()` lưu `evidence_ref` vào `ctx.evidence_refs` và `ctx.consumed_refs`, đồng thời emit `tool_result_consumed` lên `TraceWriter`.
3. Các entity ID (`order_id`, `item_id`, `seller_id`, `payment_reference`, `shipment_id`) chỉ được thêm vào `ctx.valid_entities` khi thực sự xuất hiện trong `data` trả về từ MCP.
4. Khi `solve_case` kết thúc, `cli.py` gọi `gateway.forget_case(case_id)` để xoá cache in-memory của case, đảm bảo không tái sử dụng evidence chéo case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`) + jitter `0.25`, `call_timeout=60s` (`resilience.py`) | Dùng `try_call`: agent tự hạ cấp về `insufficient_evidence` / `needs_investigation` (`confidence=0.2`, refund `0.0`); nếu dùng `call` và hết retry thì `GatewayError(transient)` rơi vào `fallback.py` | `verification_completed` (`PASS` cho hạ cấp chủ động hoặc `FALLBACK_TOOL_TRANSIENT` nếu CLI fallback) |
| Not found | Không: cache âm theo idempotency key; nếu server trả `data.found=false` thì xem là bằng chứng vắng mặt | Hạ cấp về `insufficient_evidence` và trích dẫn chính `evidence_ref` có `found=false` | `handoff` (`ORDER_NOT_FOUND` / `SHIPMENT_NOT_FOUND`), `verification_completed` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu hỏng | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (bài này dùng rules-only, không phụ thuộc LLM) | Không trace prompt; chỉ dùng rule xác định |
| Source conflict | Không (dữ liệu hợp lệ nhưng lệch giữa `order_record` và `carrier_tracking`) | Policy Agent gọi `get_policy(topic="data_sources")`, ưu tiên `carrier_tracking` (`shipment`) và ghi vào `data_conflicts` | `policy_decided` (`POLICY_DATA_SOURCES`) |
| Invalid specialist result | Không | Verifier phát hiện sai lệch (tổng refund lệch, `no_action` có tiền hoàn, `action_required` thiếu hành động) và hạ cấp/chuẩn hoá lại | `verification_completed` (`DOWNGRADED_*`) |

## 6. Verification invariants

Trước khi finalize, `_verify_output()` kiểm tra 7 invariant:
1. **Evidence ownership & linkage**: mọi `evidence_ref` trong output phải nằm trong `ctx.consumed_refs` (đã emit `tool_result_consumed` trong chính case này).
2. **Entity scope**: `affected_entities` được giao với `ctx.valid_entities` để không lọt ID tự suy diễn.
3. **Money totals**: `recommended_refund_brl == round(sum(line.amount_brl for line in refund_lines), 2)`.
4. **No-action consistency**: `case_status == "no_action"` bắt buộc `recommended_refund_brl == 0` và `refund_lines == []`.
5. **Action consistency**: `case_status == "action_required"` bắt buộc có ít nhất 1 phần tử trong `resolution_actions`.
6. **Insufficient-evidence consistency**: `primary_issue == "insufficient_evidence"` bắt buộc `case_status == "needs_investigation"`, `confidence <= 0.25`, refund `0.0`.
7. **Confidence bounds**: `0.0 <= confidence <= 1.0`.

## 7. Reproducibility

- **Chế độ suy luận**: Rules-only (`LLM_PROVIDER=` để trống trong `.env`), không có tính ngẫu nhiên trong quyết định nghiệp vụ; `ResilientGateway` dùng jitter mặc định cho backoff.
- **Môi trường & phụ thuộc**: Python 3.12.10, cài editable từ `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Thứ tự chạy tái lập**:
  1. `day24 build-world --olist data/olist`
  2. `day24 mock-server` (terminal riêng, mặc định `127.0.0.1:8001/mcp`, `fault-rate=0`)
  3. `day24 run --note "final"`
  4. `day24 validate`
  5. `day24 package`
  6. `day24 verify --mssv 2A202603732`
- **Giới hạn tài nguyên**: Chạy tuần tự 100 case trên CPU local; mỗi lần chạy không lỗi mất ~5–15 giây, với `--fault-rate 0.2` mất ~1–2 phút do exponential backoff khi retry. Không ghi API key hay token vào repo.
