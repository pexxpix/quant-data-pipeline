# quant-data-pipeline

Pipeline tự động lấy giá cổ phiếu Việt Nam mỗi ngày, tính chỉ báo kỹ thuật, đăng lên một trang web, và kiểm định tín hiệu trên dữ liệu từ 2013.

**Trang kết quả:** https://pexxpix.github.io/quant-data-pipeline/

## Cách hoạt động

```mermaid
flowchart LR
    V[VNDirect<br/>dự phòng: SSI, TCBS] --> S[scraper.py<br/>340 phiên gần nhất]
    S --> D[(Neon Postgres)]
    D --> I[indicators.py<br/>RSI, MFI, CMF, ADX, MA, MACD]
    I --> D
    D --> C[charts.py]
    C --> P[GitHub Pages]
    V --> H[history.py<br/>lịch sử từ 2013]
    H --> D
    D --> B[backtest.py]
    B --> D
```

| Workflow | Khi nào chạy | Làm gì |
| --- | --- | --- |
| Daily Stock Scraper | Thứ 2 đến thứ 6, hẹn 17:15 (GitHub thường chạy trễ vài giờ) | Lấy giá, tính chỉ báo, đăng trang |
| Backtest | Bấm tay | Chạy test, tải lịch sử, tính lại backtest; kết quả lên trang ở lần chạy hằng ngày kế tiếp |

## Backtest: mua khi MACD cắt lên có lãi không?

**Kết luận: không tìm thấy lợi thế.** Sau phí và thuế, mua theo tín hiệu kém mức chung của danh sách mã ở cả bốn thời gian giữ.

| Thời gian giữ | Số lệnh | Tỷ lệ thắng | Lãi trung bình sau phí | So với mức chung | Khoảng tin cậy 95% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 3 phiên | 13.219 | 43,4% | −0,23% | −0,56% | −0,65% đến −0,47% |
| 5 phiên | 13.212 | 44,3% | −0,10% | −0,55% | −0,67% đến −0,44% |
| 10 phiên | 13.185 | 47,5% | +0,41% | −0,50% | −0,65% đến −0,36% |
| 20 phiên | 13.114 | 49,4% | +1,13% | −0,41% | −0,60% đến −0,21% |

Dữ liệu 131 mã, 02/01/2013 đến 25/12/2026. Chi phí một vòng mua bán khoảng 0,4%, nên phần lớn mức kém hơn đến từ phí: trước phí, tín hiệu gần như ngang mức chung.

**Cách đo**

- Tín hiệu: MACD (12, 26, 9) cắt lên đường tín hiệu, chỉ biết khi phiên đóng cửa. Bỏ 100 phiên đầu của mỗi mã.
- Mua giá mở cửa phiên sau; bán giá đóng cửa sau 3, 5, 10 hoặc 20 phiên. Bỏ lệnh nếu mở cửa ở giá trần hoặc mã không giao dịch.
- Phí 0,15% mỗi chiều, thuế 0,1% khi bán.
- Mức chung: trung bình lãi trước phí của mọi mã mua được, mua và bán cùng ngày.
- Khoảng tin cậy: lấy mẫu lại theo tháng, vì tín hiệu thường xuất hiện cùng lúc ở nhiều mã.
- Quy tắc và tiêu chí "có ích" được chốt trước khi xem kết quả, và không chỉnh lại sau đó.

**Hạn chế**

- Danh sách mã chọn theo năm 2026, thiếu các mã đã sa sút hoặc hủy niêm yết, nên lãi tuyệt đối đẹp hơn thực tế.
- Giả định khớp đúng giá mở cửa và đóng cửa, không tính trượt giá.
- Giá trần tính theo sàn hiện tại của mã và giá đóng cửa phiên trước, nên chỉ là gần đúng với mã từng chuyển sàn.

## Chạy trên máy

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

Các script cần biến môi trường `DATABASE_URL` trỏ tới Postgres: `scraper.py`, `indicators.py`, `charts.py` cho trang hằng ngày; `history.py`, `backtest.py` cho backtest. Vài test chỉ chạy khi có `TEST_DATABASE_URL`. **Không trỏ biến này vào database thật:** test xoá và tạo lại bảng.

Dự án phục vụ học tập, không phải khuyến nghị đầu tư.
