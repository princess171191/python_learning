# JPG to PDF Converter

Ứng dụng web chuyển tối đa 20 ảnh JPG/JPEG thành một file PDF, hỗ trợ sắp xếp, xoay ảnh, A4/Letter/tự động, lề, contain/cover, chất lượng và màu nền.

Backend dùng FastAPI trên Vercel Python Functions. Ảnh không đi qua request body của FastAPI: trình duyệt nhận client token giới hạn rồi upload trực tiếp lên **Private Vercel Blob**. FastAPI chỉ nhận pathname và metadata, tải ảnh về `/tmp`, tạo PDF, upload PDF riêng tư, rồi cấp URL tải xuống ký ngắn hạn. Các file trong `public/` được Vercel phục vụ như static assets qua CDN; những route static tương ứng trong `app.py` chỉ để chạy thuận tiện bằng Uvicorn local.

## 1. Kiến trúc

```text
Browser
  ├─ POST /api/upload-token ──> FastAPI tạo pathname ngẫu nhiên + client token 5 phút
  ├─ PUT ảnh trực tiếp ───────> Private Vercel Blob
  ├─ POST /api/convert ───────> FastAPI nhận pathname + cài đặt
  │                              ├─ HEAD kiểm tra MIME/dung lượng
  │                              ├─ stream Blob -> /tmp
  │                              ├─ Pillow: verify, EXIF, xoay, RGB, contain/cover
  │                              ├─ img2pdf: ghép đúng thứ tự
  │                              ├─ upload PDF -> Private Blob
  │                              └─ tạo signed GET URL 10 phút
  ├─ GET signed URL ──────────> tải PDF trực tiếp từ Private Blob
  └─ POST /api/cleanup ───────> xóa PDF sau khi tải thành công
```

### Vì sao có phần signed URL dùng `httpx`?

Package Python `vercel` hiện cung cấp các thao tác Blob công khai như `head_async`, `download_file_async`, `upload_file_async` và `delete_async`. Phần signed-token/presign mới hiện được công khai trong SDK JavaScript, chưa có helper tương ứng trong public API Python. Vì vậy source gọi đúng Blob control endpoint `/signed-token` bằng `httpx`, sau đó áp dụng đúng HMAC contract của Vercel để tạo URL GET ngắn hạn. Không có method SDK giả.

### Dữ liệu tạm

- Ảnh đầu vào: Private Blob, pathname ngẫu nhiên theo session; xóa trong `finally` sau mọi lần gọi `/api/convert`, kể cả thất bại.
- File xử lý local: chỉ nằm trong `/tmp` qua `TemporaryDirectory`; tự xóa khi request kết thúc.
- PDF đầu ra: Private Blob; xóa sau khi trình duyệt tải thành công hoặc khi người dùng tạo phiên mới.
- Khi tab đóng trước khi chuyển đổi, frontend dùng `sendBeacon` để cleanup best-effort.

## 2. Cây thư mục

```text
jpg-to-pdf-vercel/
├── app.py
├── requirements.txt
├── vercel.json
├── pyproject.toml
├── .python-version
├── .env.example
├── .gitignore
├── README.md
├── public/
│   ├── index.html
│   ├── styles.css
│   ├── app.js
│   └── favicon.svg
├── src/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── converter.py
│   ├── image_utils.py
│   ├── blob_service.py
│   ├── security.py
│   └── exceptions.py
└── tests/
    ├── conftest.py
    ├── test_converter.py
    └── test_validation.py
```

## 3. Yêu cầu môi trường

- Python 3.12.
- Node.js chỉ cần để cài Vercel CLI; frontend không có npm build. Với Private Blob, dùng Vercel CLI 50.20.0 trở lên.
- Một Vercel project đã kết nối Vercel Blob.
- Trình duyệt hiện đại hỗ trợ ES modules, Fetch, Blob và AbortController.

Frontend import bản cố định `@vercel/blob@2.4.0` qua ESM CDN để upload trực tiếp mà không cần npm build. Đây là SDK lưu trữ, không phải framework UI. CSP chỉ cho phép script từ same-origin và `https://esm.sh`.

## 4. Chạy local

### Windows PowerShell

```powershell
cd jpg-to-pdf-vercel
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
npm install -g vercel
vercel login
vercel link
vercel env pull .env.local
vercel dev
```

Mở `http://localhost:3000`.

Nếu PowerShell chặn activate:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.venv\Scripts\Activate.ps1
```

### Windows Command Prompt

```bat
cd jpg-to-pdf-vercel
py -3.12 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
npm install -g vercel
vercel login
vercel link
vercel env pull .env.local
vercel dev
```

### macOS/Linux

```bash
cd jpg-to-pdf-vercel
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
npm install -g vercel
vercel login
vercel link
vercel env pull .env.local
vercel dev
```

### Chạy bằng Uvicorn

Uvicorn cũng phục vụ frontend và API từ cùng origin. Khi deploy, Vercel ưu tiên các file `public/index.html`, `public/styles.css`, `public/app.js` và `public/favicon.svg` ở lớp static CDN; khi chạy Uvicorn, `app.py` phục vụ các URL tương ứng:

```bash
uvicorn app:app --reload
```

Mở `http://127.0.0.1:8000`.

Uvicorn vẫn cần biến `BLOB_READ_WRITE_TOKEN`; hãy đặt biến môi trường hoặc nạp giá trị từ `.env.local` bằng terminal/IDE. Source không tự đọc file `.env` để tránh thêm dependency không cần thiết.

Kiểm tra health:

```bash
curl http://127.0.0.1:8000/api/health
```

Kết quả:

```json
{"status":"ok"}
```

## 5. Tạo và kết nối Vercel Blob

1. Đăng nhập Vercel và mở project.
2. Vào **Storage**.
3. Chọn **Create Database/Store** rồi chọn **Blob**.
4. Tạo store mới.
5. Chọn **Private** nếu giao diện cho phép chọn access lúc tạo store.
6. Kết nối store với đúng project và đúng environment: Development, Preview, Production.
7. Kiểm tra project có các biến được Vercel cấp, đặc biệt:
   - `BLOB_READ_WRITE_TOKEN`
   - `BLOB_STORE_ID` nếu Vercel cung cấp cho cấu hình OIDC/store-scoped.
8. Không copy token vào source, README, screenshot hoặc GitHub.
9. Redeploy sau khi kết nối hoặc thay đổi environment variables.

### OIDC và token hiện hành

Private Blob hiện hỗ trợ OIDC trên Vercel Functions. Tuy nhiên, public API của package Python `vercel` 0.8.x đang dùng tham số `token` cho các Blob operation, còn cơ chế client-token HMAC phía browser cần read/write secret. Vì source này bắt buộc dùng Python SDK và client token giới hạn, cấu hình triển khai dùng `BLOB_READ_WRITE_TOKEN` (hoặc token tương thích do Vercel cấp cho store).

Không đặt `VERCEL_OIDC_TOKEN` vào GitHub hoặc tự tạo giá trị giả. Nếu project của bạn chỉ có OIDC mà không có `BLOB_READ_WRITE_TOKEN`, hãy tạo/kết nối credential read-write cho store trong Vercel Dashboard trước khi deploy source này. Read/write token chỉ tồn tại trong environment của Function và không được trả về trình duyệt; frontend chỉ nhận token con giới hạn một pathname, JPEG, 10 MB và 5 phút.

Local:

```bash
vercel env pull .env.local
```

Không commit `.env.local`; `.gitignore` đã chặn toàn bộ `.env*` ngoại trừ `.env.example` trống.

## 6. Deploy bằng GitHub và Vercel

### Tạo repository GitHub

1. Vào GitHub, chọn **New repository**.
2. Đặt tên, ví dụ `jpg-to-pdf-vercel`.
3. Không thêm README hoặc `.gitignore` mới nếu thư mục này đã có sẵn.
4. Trong terminal tại thư mục project:

```bash
git init
git add .
git commit -m "Initial JPG to PDF converter"
git branch -M main
git remote add origin https://github.com/YOUR_ACCOUNT/jpg-to-pdf-vercel.git
git push -u origin main
```

### Import vào Vercel

1. Đăng nhập Vercel.
2. Chọn **Add New → Project**.
3. Import repository GitHub vừa tạo.
4. Để Vercel tự nhận diện Python/FastAPI. Nếu cần chọn preset, chọn **Other**; không chọn React, Next.js hoặc framework frontend.
5. Root Directory phải là thư mục chứa `app.py`.
6. Không thêm Build Command frontend.
7. Python version lấy từ `.python-version` và `requires-python`: 3.12.
8. Tạo/kết nối Blob Store như mục trên.
9. Xác nhận `BLOB_READ_WRITE_TOKEN` có trong Production và Preview/Development cần dùng.
10. Chọn **Deploy**.

Source không dùng cấu hình `builds`/`routes` cũ. FastAPI được Python runtime nhận diện tự động; `vercel.json` chỉ đặt `maxDuration` và cache header cho các file static. Không đặt `memory` trong `vercel.json`; khi cần thay đổi bộ nhớ Function, chỉnh trong Vercel Dashboard theo plan/runtime hiện tại.

### Kiểm tra sau deploy

Mở:

```text
https://YOUR-PROJECT.vercel.app/api/health
```

Phải nhận:

```json
{"status":"ok"}
```

Sau đó thử:

1. Chọn một ảnh JPG nhỏ.
2. Quan sát trạng thái upload.
3. Tạo PDF.
4. Tải PDF.
5. Xác nhận thông báo: `File tạm đã được xóa khỏi máy chủ.`

### Xem Function Logs

- Vercel Dashboard → project → **Logs** hoặc **Functions**.
- Lọc route `/api/upload-token`, `/api/convert`, `/api/cleanup`.
- Source chỉ log loại lỗi và số object cleanup, không log nội dung ảnh, token hoặc biến môi trường.

### Redeploy sau khi sửa code

```bash
git add .
git commit -m "Fix PDF converter"
git push
```

Vercel tự tạo deployment mới từ branch đã kết nối. Có thể vào tab **Deployments** và chọn **Redeploy** nếu cần chạy lại cùng commit.

## 7. Chạy kiểm thử

Cài dependency dev:

```bash
pip install -e ".[dev]"
pytest
```

Hoặc:

```bash
pip install -r requirements.txt
pip install pytest pypdf
pytest -q
```

Test bao phủ:

- Một và nhiều JPG.
- A4 dọc/ngang, Letter, trang tự động khác kích thước.
- EXIF orientation.
- Ảnh dọc/ngang, CMYK.
- Lề 0 và 10 mm.
- Contain và cover.
- Xoay 90/180/270 độ.
- File giả JPG, JPEG hỏng.
- Pixel limit.
- Quá 20 ảnh, danh sách rỗng.
- Tên PDF nguy hiểm.
- Path traversal, URL ngoài, pathname khác session.

Kiểm tra syntax thủ công:

```bash
python -m compileall app.py src tests
node --check public/app.js
```

## 8. API

### `GET /api/health`

```json
{"status":"ok"}
```

### `POST /api/upload-token`

Request:

```json
{
  "session_id": "f42c6d7d15d6482ea8ae4aa1a377da70",
  "original_name": "photo.jpg",
  "size": 1024000,
  "content_type": "image/jpeg"
}
```

Response chứa pathname ngẫu nhiên và client token 5 phút. Token không thể ghi sang pathname khác, không overwrite, chỉ `image/jpeg`, tối đa 10 MB.

### `POST /api/convert`

```json
{
  "session_id": "f42c6d7d15d6482ea8ae4aa1a377da70",
  "output_filename": "converted-images.pdf",
  "page_size": "a4",
  "orientation": "auto",
  "margin_mm": 10,
  "fit_mode": "contain",
  "quality": 82,
  "background": "white",
  "images": [
    {
      "pathname": "uploads/f42c6d7d15d6482ea8ae4aa1a377da70/2b7f7ac6c3b84a929b9527df7867871b.jpg",
      "original_name": "photo.jpg",
      "rotation": 0,
      "order": 1
    }
  ]
}
```

Backend không nhận URL Internet. Pathname phải đúng dạng `uploads/{session_id}/{uuid}.jpg`.

### `POST /api/cleanup`

```json
{
  "session_id": "f42c6d7d15d6482ea8ae4aa1a377da70",
  "pathnames": [
    "outputs/f42c6d7d15d6482ea8ae4aa1a377da70/45f5dc6e95fc4c8b8be7654c4c924829.pdf"
  ]
}
```

Endpoint cũng nhận input pathname cùng session để xóa ảnh khi người dùng bỏ ảnh khỏi danh sách trước khi convert.

## 9. Các lỗi thường gặp

### `BLOB_READ_WRITE_TOKEN chưa được cấu hình`

Nguyên nhân: Blob Store chưa kết nối project/environment hoặc deployment cũ chưa nhận biến mới.

Cách sửa:

1. Storage → Blob Store → Connect Project.
2. Kiểm tra Production/Preview/Development.
3. Redeploy.
4. Local: chạy `vercel env pull .env.local` và nạp biến vào terminal/IDE.

### `/api/health` trả 404

- Kiểm tra Root Directory có `app.py`.
- Không chọn preset frontend sai.
- Kiểm tra Vercel build log có nhận Python runtime.
- Không dùng cấu hình `builds`/`routes` cũ ghi đè zero-config routing.

### Giao diện hiện nhưng upload không chạy

- Mở DevTools → Console và Network.
- Kiểm tra CSP hoặc mạng công ty có chặn `https://esm.sh`.
- Kiểm tra `/api/upload-token` có trả 200.
- Kiểm tra Blob Store là store đúng project.
- Không truyền `addRandomSuffix`, `allowOverwrite` hoặc `cacheControlMaxAge` vào `client/put()`; source đã đặt các ràng buộc này trong client token phía server theo contract SDK.
- Nếu môi trường cần self-host dependency, tải đúng ESM build của `@vercel/blob@2.4.0` vào `public` và đổi import đầu file `public/app.js`; không đổi API usage.

### `403` hoặc `Access denied` từ Blob

- Token thuộc store khác.
- Store chưa được cấp cho environment hiện tại.
- Preview deployment không có environment variable.
- Token đã bị rotate nhưng deployment chưa redeploy.

### `Không thể tạo URL tải xuống riêng tư`

- Blob API hoặc package contract đã thay đổi sau bản source này.
- Kiểm tra Function Logs và cập nhật `vercel` cùng `@vercel/blob` đồng bộ.
- Không chuyển output sang public chỉ để “sửa nhanh” nếu PDF có dữ liệu cá nhân.

### `413` dù ảnh dưới 10 MB

Có thể:

- Tổng ảnh vượt 80 MB.
- Ảnh vượt 40 megapixel dù file nén nhỏ.
- Danh sách vượt 20 ảnh.

### Function timeout

- Giảm số ảnh hoặc độ phân giải.
- Dùng chất lượng 65/82.
- Tăng `maxDuration` nếu plan Vercel cho phép.
- Không tăng `PDF_RENDER_DPI` tùy tiện; giá trị hiện tại là 150 DPI để cân bằng chất lượng, RAM và thời gian.

### PDF bị cắt ảnh

Chọn **Vừa trong trang**. Chế độ **Phủ đầy trang** chủ động crop từ tâm để lấp đầy vùng nội dung.

### PDF lớn

- Chọn chất lượng 65 hoặc 82.
- Dùng A4/Letter thay vì trang tự động cho ảnh có độ phân giải rất lớn.
- Không thêm ảnh trùng.

## 10. Bảo mật đã áp dụng

- Same-origin API; không mở CORS.
- CSP, `nosniff`, chống iframe và hạn chế permissions.
- Client token giới hạn pathname, MIME, kích thước, TTL và không overwrite.
- UUID cho Blob pathname; không dùng tên gốc làm key.
- Pydantic `extra="forbid"`.
- MIME từ Blob metadata và magic/format bằng Pillow.
- `Image.verify()`, load lại ảnh và kiểm tra 40 MP.
- `ImageOps.exif_transpose()` trước user rotation.
- Chặn URL ngoài, slash bất thường, `..`, backslash và pathname khác session.
- Sanitize tên PDF ở frontend và backend.
- Không render tên file bằng `innerHTML`; dùng `textContent`/DOM node.
- Không log ảnh, token hoặc environment variables.
- File local chỉ trong `/tmp` và `TemporaryDirectory`.
- Input Blob được xóa trong `finally`.
