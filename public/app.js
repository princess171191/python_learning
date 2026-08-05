import { put } from "https://esm.sh/@vercel/blob@2.4.0";

const LIMITS = Object.freeze({
  maxImages: 100,
  maxImageBytes: 10 * 1024 * 1024,
  maxTotalBytes: 80 * 1024 * 1024,
  maxPixels: 40_000_000,
});

const state = {
  sessionId: createSessionId(),
  items: [],
  processing: false,
  draggedId: null,
  operationController: null,
  result: null,
  toastTimer: null,
};

const elements = {
  dropZone: document.querySelector("#drop-zone"),
  chooseFilesButton: document.querySelector("#choose-files-button"),
  fileInput: document.querySelector("#file-input"),
  imagePanel: document.querySelector("#image-panel"),
  imageList: document.querySelector("#image-list"),
  imageSummary: document.querySelector("#image-summary"),
  addMoreButton: document.querySelector("#add-more-button"),
  clearAllButton: document.querySelector("#clear-all-button"),
  settingsForm: document.querySelector("#settings-form"),
  createButton: document.querySelector("#create-pdf-button"),
  mobileAction: document.querySelector("#mobile-action"),
  mobileCreateButton: document.querySelector("#mobile-create-button"),
  formError: document.querySelector("#form-error"),
  progressCard: document.querySelector("#progress-card"),
  progressMessage: document.querySelector("#progress-message"),
  progressSteps: [...document.querySelectorAll("#progress-steps li")],
  cancelButton: document.querySelector("#cancel-button"),
  successCard: document.querySelector("#success-card"),
  successFilename: document.querySelector("#success-filename"),
  successMeta: document.querySelector("#success-meta"),
  cleanupMessage: document.querySelector("#cleanup-message"),
  downloadButton: document.querySelector("#download-button"),
  newPdfButton: document.querySelector("#new-pdf-button"),
  outputFilename: document.querySelector("#output-filename"),
  toast: document.querySelector("#toast"),
  globalLive: document.querySelector("#global-live"),
};

class ApiError extends Error {
  constructor(message, code = "REQUEST_FAILED", status = 0) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

function createSessionId() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID().replaceAll("-", "");
  }
  const bytes = new Uint8Array(24);
  globalThis.crypto.getRandomValues(bytes);
  return [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
}

function createItemId() {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const digits = unitIndex === 0 ? 0 : value >= 10 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[unitIndex]}`;
}

function announce(message) {
  elements.globalLive.textContent = "";
  window.setTimeout(() => {
    elements.globalLive.textContent = message;
  }, 20);
}

function showToast(message) {
  window.clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.classList.add("is-visible");
  state.toastTimer = window.setTimeout(() => {
    elements.toast.classList.remove("is-visible");
  }, 3200);
}

function currentTotalBytes() {
  return state.items.reduce((sum, item) => sum + item.file.size, 0);
}

function isJpegFilename(name) {
  return /\.(jpe?g)$/i.test(name);
}

async function hasJpegMagic(file) {
  const bytes = new Uint8Array(await file.slice(0, 3).arrayBuffer());
  return bytes.length === 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff;
}

function loadImageDimensions(objectUrl) {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.decoding = "async";
    image.onload = () => {
      const width = image.naturalWidth;
      const height = image.naturalHeight;
      if (!width || !height) {
        reject(new Error("Không thể đọc kích thước ảnh."));
        return;
      }
      resolve({ width, height });
    };
    image.onerror = () => reject(new Error("Ảnh bị hỏng hoặc không thể hiển thị."));
    image.src = objectUrl;
  });
}

function fileFingerprint(file) {
  return `${file.name}\u0000${file.size}\u0000${file.lastModified}`;
}

async function addFiles(fileList) {
  if (state.processing) return;
  elements.formError.textContent = "";

  const incoming = [...fileList];
  const existingFingerprints = new Set(state.items.map((item) => item.fingerprint));
  let remainingBytes = LIMITS.maxTotalBytes - currentTotalBytes();
  let addedCount = 0;
  const errors = [];

  for (const file of incoming) {
    if (state.items.length >= LIMITS.maxImages) {
      errors.push(`Chỉ được chọn tối đa ${LIMITS.maxImages} ảnh.`);
      break;
    }

    const fingerprint = fileFingerprint(file);
    if (existingFingerprints.has(fingerprint)) {
      errors.push(`${file.name}: ảnh này đã có trong danh sách.`);
      continue;
    }
    if (!isJpegFilename(file.name)) {
      errors.push(`${file.name}: chỉ chấp nhận đuôi .jpg hoặc .jpeg.`);
      continue;
    }
    if (file.size <= 0) {
      errors.push(`${file.name}: file trống.`);
      continue;
    }
    if (file.size > LIMITS.maxImageBytes) {
      errors.push(`${file.name}: vượt quá 10 MB.`);
      continue;
    }
    if (file.size > remainingBytes) {
      errors.push(`${file.name}: tổng dung lượng sẽ vượt quá 80 MB.`);
      continue;
    }

    let magicOk = false;
    try {
      magicOk = await hasJpegMagic(file);
    } catch {
      magicOk = false;
    }
    if (!magicOk) {
      errors.push(`${file.name}: nội dung file không phải JPEG hợp lệ.`);
      continue;
    }

    const objectUrl = URL.createObjectURL(file);
    try {
      const { width, height } = await loadImageDimensions(objectUrl);
      if (width * height > LIMITS.maxPixels) {
        errors.push(`${file.name}: vượt quá 40 megapixel.`);
        URL.revokeObjectURL(objectUrl);
        continue;
      }
      state.items.push({
        id: createItemId(),
        fingerprint,
        file,
        objectUrl,
        width,
        height,
        rotation: 0,
        pathname: null,
        status: "ready",
        progress: 0,
        error: "",
      });
      existingFingerprints.add(fingerprint);
      remainingBytes -= file.size;
      addedCount += 1;
    } catch (error) {
      URL.revokeObjectURL(objectUrl);
      errors.push(`${file.name}: ${error.message}`);
    }
  }

  elements.fileInput.value = "";
  render();

  if (addedCount) {
    const message = `Đã thêm ${addedCount} ảnh.`;
    showToast(message);
    announce(message);
  }
  if (errors.length) {
    const uniqueErrors = [...new Set(errors)];
    elements.formError.textContent = uniqueErrors.join(" ");
    announce(uniqueErrors.join(" "));
  }
}

function createIconButton(label, symbol, onClick, { danger = false, disabled = false } = {}) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `icon-button${danger ? " danger" : ""}`;
  button.setAttribute("aria-label", label);
  button.title = label;
  button.textContent = symbol;
  button.disabled = disabled;
  button.addEventListener("click", onClick);
  return button;
}

function statusLabel(item) {
  switch (item.status) {
    case "checking": return "Đang kiểm tra";
    case "uploading": return `Đang upload ${Math.round(item.progress)}%`;
    case "uploaded": return "Đã upload";
    case "processed": return "Đã đưa vào PDF";
    case "retry": return "Cần upload lại khi thử tiếp";
    case "error": return "Có lỗi";
    default: return "Sẵn sàng";
  }
}

function renderImageList() {
  elements.imageList.replaceChildren();

  state.items.forEach((item, index) => {
    const li = document.createElement("li");
    li.className = "image-item";
    li.dataset.itemId = item.id;
    li.draggable = !state.processing;

    li.addEventListener("dragstart", (event) => {
      if (state.processing) {
        event.preventDefault();
        return;
      }
      state.draggedId = item.id;
      li.classList.add("is-dragging");
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", item.id);
    });
    li.addEventListener("dragend", () => {
      state.draggedId = null;
      document.querySelectorAll(".image-item").forEach((node) => {
        node.classList.remove("is-dragging", "is-drop-target");
      });
    });
    li.addEventListener("dragover", (event) => {
      if (!state.draggedId || state.draggedId === item.id) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      li.classList.add("is-drop-target");
    });
    li.addEventListener("dragleave", () => li.classList.remove("is-drop-target"));
    li.addEventListener("drop", (event) => {
      event.preventDefault();
      li.classList.remove("is-drop-target");
      const draggedId = event.dataTransfer.getData("text/plain") || state.draggedId;
      moveItemTo(draggedId, item.id);
    });

    const pageNumber = document.createElement("div");
    pageNumber.className = "page-number";
    pageNumber.textContent = String(index + 1);
    pageNumber.setAttribute("aria-label", `Trang ${index + 1}`);

    const thumbnailWrap = document.createElement("div");
    thumbnailWrap.className = "thumbnail-wrap";
    const image = document.createElement("img");
    image.src = item.objectUrl;
    image.alt = `Ảnh xem trước của ${item.file.name}`;
    image.style.transform = `rotate(${item.rotation}deg)`;
    thumbnailWrap.append(image);

    const info = document.createElement("div");
    info.className = "file-info";
    const name = document.createElement("p");
    name.className = "file-name";
    name.textContent = item.file.name;
    name.title = item.file.name;
    const meta = document.createElement("p");
    meta.className = "file-meta";
    meta.textContent = `${formatBytes(item.file.size)} · ${item.width} × ${item.height}px · Xoay ${item.rotation}°`;
    const status = document.createElement("p");
    status.className = "file-status";
    if (item.status === "error") status.classList.add("status-error");
    if (["uploaded", "processed"].includes(item.status)) status.classList.add("status-success");
    status.textContent = statusLabel(item);
    info.append(name, meta, status);

    if (["uploading", "uploaded"].includes(item.status)) {
      const progress = document.createElement("div");
      progress.className = "upload-progress";
      progress.setAttribute("role", "progressbar");
      progress.setAttribute("aria-label", `Tiến trình upload ${item.file.name}`);
      progress.setAttribute("aria-valuemin", "0");
      progress.setAttribute("aria-valuemax", "100");
      progress.setAttribute("aria-valuenow", String(Math.round(item.progress)));
      const progressBar = document.createElement("div");
      progressBar.className = "upload-progress-bar";
      progressBar.style.width = `${Math.max(0, Math.min(100, item.progress))}%`;
      progress.append(progressBar);
      info.append(progress);
    }

    if (item.error) {
      const itemError = document.createElement("p");
      itemError.className = "item-error";
      itemError.textContent = item.error;
      info.append(itemError);
    }

    const actions = document.createElement("div");
    actions.className = "item-actions";
    const controlsDisabled = state.processing;
    actions.append(
      createIconButton("Đưa ảnh lên một trang", "↑", () => moveItem(index, index - 1), {
        disabled: controlsDisabled || index === 0,
      }),
      createIconButton("Đưa ảnh xuống một trang", "↓", () => moveItem(index, index + 1), {
        disabled: controlsDisabled || index === state.items.length - 1,
      }),
      createIconButton("Xoay trái 90 độ", "↶", () => rotateItem(item.id, -90), {
        disabled: controlsDisabled,
      }),
      createIconButton("Xoay phải 90 độ", "↷", () => rotateItem(item.id, 90), {
        disabled: controlsDisabled,
      }),
      createIconButton("Xóa ảnh", "×", () => removeItem(item.id), {
        danger: true,
        disabled: controlsDisabled,
      }),
    );

    li.append(pageNumber, thumbnailWrap, info, actions);
    elements.imageList.append(li);
  });
}

function render() {
  const hasItems = state.items.length > 0;
  elements.imagePanel.classList.toggle("is-hidden", !hasItems);
  elements.imageSummary.textContent = `${state.items.length} ảnh · ${formatBytes(currentTotalBytes())}`;
  elements.createButton.disabled = !hasItems || state.processing;
  elements.mobileCreateButton.disabled = !hasItems || state.processing;
  elements.mobileAction.classList.toggle("is-hidden", !hasItems || Boolean(state.result));
  elements.addMoreButton.disabled = state.processing;
  elements.clearAllButton.disabled = state.processing;
  elements.chooseFilesButton.disabled = state.processing;
  renderImageList();
}

function moveItem(fromIndex, toIndex) {
  if (state.processing || toIndex < 0 || toIndex >= state.items.length || fromIndex === toIndex) return;
  const [item] = state.items.splice(fromIndex, 1);
  state.items.splice(toIndex, 0, item);
  render();
  announce(`${item.file.name} hiện ở trang ${toIndex + 1}.`);
}

function moveItemTo(draggedId, targetId) {
  if (state.processing || !draggedId || draggedId === targetId) return;
  const fromIndex = state.items.findIndex((item) => item.id === draggedId);
  const targetIndex = state.items.findIndex((item) => item.id === targetId);
  if (fromIndex < 0 || targetIndex < 0) return;
  const [item] = state.items.splice(fromIndex, 1);
  const adjustedTarget = fromIndex < targetIndex ? targetIndex - 1 : targetIndex;
  state.items.splice(adjustedTarget, 0, item);
  render();
  announce(`${item.file.name} hiện ở trang ${adjustedTarget + 1}.`);
}

function rotateItem(id, delta) {
  if (state.processing) return;
  const item = state.items.find((entry) => entry.id === id);
  if (!item) return;
  item.rotation = (item.rotation + delta + 360) % 360;
  render();
  announce(`${item.file.name} đã xoay ${item.rotation} độ.`);
}

async function removeItem(id) {
  if (state.processing) return;
  const index = state.items.findIndex((item) => item.id === id);
  if (index < 0) return;
  const [item] = state.items.splice(index, 1);
  URL.revokeObjectURL(item.objectUrl);
  if (item.pathname) {
    await cleanupPathnames([item.pathname], { silent: true });
  }
  render();
  announce(`Đã xóa ${item.file.name}.`);
}

async function clearAll() {
  if (!state.items.length || state.processing) return;
  const confirmed = window.confirm("Bạn có chắc muốn xóa toàn bộ ảnh khỏi danh sách?");
  if (!confirmed) return;
  const paths = state.items.map((item) => item.pathname).filter(Boolean);
  state.items.forEach((item) => URL.revokeObjectURL(item.objectUrl));
  state.items = [];
  await cleanupPathnames(paths, { silent: true });
  render();
  announce("Đã xóa toàn bộ ảnh.");
}

function selectedValue(name) {
  return elements.settingsForm.elements[name].value;
}

function sanitizePdfFilename(value) {
  const base = String(value || "converted-images.pdf")
    .normalize("NFKC")
    .replace(/[<>:"/\\|?*\u0000-\u001f\u007f]+/g, "_")
    .replace(/\.{2,}/g, ".")
    .replace(/^[\s._]+|[\s._]+$/g, "") || "converted-images";
  const withExtension = base.toLowerCase().endsWith(".pdf") ? base : `${base}.pdf`;
  const stem = withExtension.slice(0, -4).replace(/[\s._]+$/g, "") || "converted-images";
  return `${stem.slice(0, 116)}.pdf`;
}

function buildConvertPayload() {
  const outputFilename = sanitizePdfFilename(elements.outputFilename.value);
  elements.outputFilename.value = outputFilename;
  return {
    session_id: state.sessionId,
    output_filename: outputFilename,
    page_size: selectedValue("page_size"),
    orientation: selectedValue("orientation"),
    margin_mm: Number(selectedValue("margin_mm")),
    fit_mode: selectedValue("fit_mode"),
    quality: Number(selectedValue("quality")),
    background: selectedValue("background"),
    images: state.items.map((item, index) => ({
      pathname: item.pathname,
      original_name: item.file.name,
      rotation: item.rotation,
      order: index + 1,
    })),
  };
}

async function fetchJson(url, options = {}, timeoutMs = 30_000) {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(new DOMException("Timeout", "AbortError")), timeoutMs);
  const externalSignal = options.signal;
  const onExternalAbort = () => controller.abort(externalSignal.reason);
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort(externalSignal.reason);
    else externalSignal.addEventListener("abort", onExternalAbort, { once: true });
  }

  try {
    const response = await fetch(url, {
      ...options,
      signal: controller.signal,
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers ?? {}),
      },
    });
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    if (!response.ok) {
      throw new ApiError(
        data?.message || `Yêu cầu thất bại với mã HTTP ${response.status}.`,
        data?.error_code || "REQUEST_FAILED",
        response.status,
      );
    }
    return data;
  } catch (error) {
    if (error?.name === "AbortError") {
      throw new ApiError("Yêu cầu đã bị hủy hoặc hết thời gian chờ.", "REQUEST_ABORTED", 0);
    }
    if (error instanceof ApiError) throw error;
    throw new ApiError("Không thể kết nối đến máy chủ. Hãy kiểm tra mạng và thử lại.", "NETWORK_ERROR", 0);
  } finally {
    window.clearTimeout(timeoutId);
    externalSignal?.removeEventListener("abort", onExternalAbort);
  }
}

async function requestUploadToken(item, signal) {
  return fetchJson(
    "/api/upload-token",
    {
      method: "POST",
      signal,
      body: JSON.stringify({
        session_id: state.sessionId,
        original_name: item.file.name,
        size: item.file.size,
        content_type: "image/jpeg",
      }),
    },
    20_000,
  );
}

async function uploadItem(item, signal) {
  if (item.pathname && item.status !== "uploaded") {
    await cleanupPathnames([item.pathname], { silent: true });
    item.pathname = null;
  }

  item.status = "checking";
  item.error = "";
  item.progress = 0;
  render();

  if (!(await hasJpegMagic(item.file))) {
    throw new ApiError(`${item.file.name} không phải JPEG hợp lệ.`, "INVALID_IMAGE", 415);
  }

  const tokenData = await requestUploadToken(item, signal);
  item.status = "uploading";
  item.pathname = tokenData.pathname;
  render();

  try {
    const uploaded = await put(tokenData.pathname, item.file, {
      access: "private",
      token: tokenData.client_token,
      contentType: "image/jpeg",
      multipart: item.file.size > 4 * 1024 * 1024,
      abortSignal: signal,
      onUploadProgress: ({ percentage }) => {
        item.progress = Number.isFinite(percentage) ? percentage : item.progress;
        item.status = "uploading";
        render();
      },
    });
    item.pathname = uploaded.pathname || tokenData.pathname;
    item.progress = 100;
    item.status = "uploaded";
    render();
  } catch (error) {
    item.status = "error";
    item.error = error?.message || "Không thể upload ảnh.";
    render();
    throw error;
  }
}

function setProgressStep(step, message) {
  const order = ["verify", "upload", "convert", "download", "done"];
  const activeIndex = order.indexOf(step);
  elements.progressSteps.forEach((node) => {
    const index = order.indexOf(node.dataset.step);
    node.classList.toggle("is-complete", index < activeIndex);
    node.classList.toggle("is-active", index === activeIndex);
  });
  elements.progressMessage.textContent = message;
  announce(message);
}

function setProcessing(processing) {
  state.processing = processing;
  elements.settingsForm.querySelectorAll("input, select, button").forEach((control) => {
    control.disabled = processing;
  });
  elements.cancelButton.disabled = !processing;
  render();
}

function resetUploadedStateForRetry() {
  state.items.forEach((item) => {
    item.pathname = null;
    item.progress = 0;
    item.status = "retry";
  });
}

async function createPdf() {
  if (state.processing || !state.items.length) return;

  elements.formError.textContent = "";
  elements.successCard.classList.add("is-hidden");
  elements.cleanupMessage.textContent = "";
  elements.progressCard.classList.remove("is-hidden");
  state.operationController = new AbortController();
  let convertStarted = false;

  setProcessing(true);
  try {
    setProgressStep("verify", "Đang kiểm tra định dạng, dung lượng và kích thước ảnh...");
    for (const item of state.items) {
      if (!(await hasJpegMagic(item.file))) {
        item.status = "error";
        item.error = "Nội dung file không phải JPEG hợp lệ.";
        throw new ApiError(`Ảnh ${item.file.name} không hợp lệ.`, "INVALID_IMAGE", 415);
      }
      if (item.width * item.height > LIMITS.maxPixels) {
        throw new ApiError(`Ảnh ${item.file.name} vượt quá 40 megapixel.`, "IMAGE_TOO_MANY_PIXELS", 413);
      }
    }

    setProgressStep("upload", "Đang upload ảnh trực tiếp lên Vercel Blob...");
    for (let index = 0; index < state.items.length; index += 1) {
      const item = state.items[index];
      if (!item.pathname || item.status !== "uploaded") {
        elements.progressMessage.textContent = `Đang upload ảnh ${index + 1}/${state.items.length}: ${item.file.name}`;
        await uploadItem(item, state.operationController.signal);
      }
    }

    setProgressStep("convert", "Đang tạo PDF theo thứ tự và cài đặt đã chọn...");
    convertStarted = true;
    const result = await fetchJson(
      "/api/convert",
      {
        method: "POST",
        signal: state.operationController.signal,
        body: JSON.stringify(buildConvertPayload()),
      },
      65_000,
    );

    state.items.forEach((item) => {
      item.pathname = null;
      item.status = "processed";
      item.progress = 100;
    });

    setProgressStep("download", "Đang chuẩn bị đường dẫn tải xuống riêng tư...");
    state.result = { ...result, cleaned: false, downloaded: false };
    elements.successFilename.textContent = result.filename;
    elements.successMeta.textContent = `${result.page_count} trang · ${formatBytes(result.file_size)}`;
    elements.downloadButton.disabled = false;
    elements.downloadButton.textContent = "Tải PDF";

    setProgressStep("done", "Hoàn tất. PDF đã sẵn sàng để tải xuống.");
    elements.progressCard.classList.add("is-hidden");
    elements.successCard.classList.remove("is-hidden");
    elements.successCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
    showToast("PDF đã được tạo thành công.");
  } catch (error) {
    if (convertStarted) {
      resetUploadedStateForRetry();
    } else if (error?.code === "REQUEST_ABORTED") {
      const uploadedPaths = state.items.map((item) => item.pathname).filter(Boolean);
      await cleanupPathnames(uploadedPaths, { silent: true });
      resetUploadedStateForRetry();
    }

    const message = error instanceof ApiError
      ? error.message
      : error?.message || "Không thể tạo PDF. Vui lòng thử lại.";
    elements.formError.textContent = message;
    elements.progressCard.classList.add("is-hidden");
    announce(message);
    showToast(message);
  } finally {
    state.operationController = null;
    setProcessing(false);
  }
}

async function cleanupPathnames(pathnames, { silent = false } = {}) {
  const uniquePaths = [...new Set(pathnames.filter(Boolean))];
  if (!uniquePaths.length) return true;
  try {
    await fetchJson(
      "/api/cleanup",
      {
        method: "POST",
        body: JSON.stringify({ session_id: state.sessionId, pathnames: uniquePaths }),
      },
      20_000,
    );
    return true;
  } catch (error) {
    if (!silent) {
      showToast(error.message || "Không thể xóa file tạm.");
    }
    return false;
  }
}

async function downloadResult() {
  if (!state.result || state.result.cleaned || state.processing) return;
  elements.downloadButton.disabled = true;
  elements.downloadButton.textContent = "Đang tải...";
  elements.cleanupMessage.textContent = "";

  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), 120_000);
  try {
    const response = await fetch(state.result.download_url, {
      method: "GET",
      signal: controller.signal,
      cache: "no-store",
    });
    if (!response.ok) {
      throw new ApiError(`Không thể tải PDF (HTTP ${response.status}).`, "DOWNLOAD_FAILED", response.status);
    }
    const pdfBlob = await response.blob();
    if (!pdfBlob.size) {
      throw new ApiError("File PDF tải về bị trống.", "EMPTY_DOWNLOAD", 500);
    }

    const objectUrl = URL.createObjectURL(pdfBlob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = state.result.filename;
    anchor.rel = "noopener";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 30_000);

    state.result.downloaded = true;
    const cleaned = await cleanupPathnames([state.result.output_pathname], { silent: true });
    if (cleaned) {
      state.result.cleaned = true;
      elements.cleanupMessage.textContent = "File tạm đã được xóa khỏi máy chủ.";
      elements.downloadButton.textContent = "Đã tải PDF";
      elements.downloadButton.disabled = true;
    } else {
      elements.cleanupMessage.textContent = "PDF đã tải xong, nhưng chưa thể xóa file tạm. Bạn vẫn có thể dùng file vừa tải.";
      elements.downloadButton.textContent = "Tải lại PDF";
      elements.downloadButton.disabled = false;
    }
    announce("PDF đã được tải xuống.");
  } catch (error) {
    elements.cleanupMessage.textContent = error?.message || "Không thể tải PDF. Vui lòng thử lại.";
    elements.downloadButton.textContent = "Thử tải lại";
    elements.downloadButton.disabled = false;
  } finally {
    window.clearTimeout(timeoutId);
  }
}

async function resetApplication() {
  if (state.processing) return;
  if (state.result && !state.result.cleaned) {
    await cleanupPathnames([state.result.output_pathname], { silent: true });
  }
  const uploadedPaths = state.items.map((item) => item.pathname).filter(Boolean);
  await cleanupPathnames(uploadedPaths, { silent: true });
  state.items.forEach((item) => URL.revokeObjectURL(item.objectUrl));
  state.items = [];
  state.result = null;
  state.sessionId = createSessionId();
  elements.outputFilename.value = "converted-images.pdf";
  elements.formError.textContent = "";
  elements.cleanupMessage.textContent = "";
  elements.successCard.classList.add("is-hidden");
  elements.progressCard.classList.add("is-hidden");
  render();
  elements.dropZone.focus();
}

function openFilePicker() {
  if (!state.processing) elements.fileInput.click();
}

function bindEvents() {
  elements.chooseFilesButton.addEventListener("click", (event) => {
    event.stopPropagation();
    openFilePicker();
  });
  elements.addMoreButton.addEventListener("click", openFilePicker);
  elements.dropZone.addEventListener("click", (event) => {
    if (event.target === elements.chooseFilesButton) return;
    openFilePicker();
  });
  elements.dropZone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openFilePicker();
    }
  });
  elements.fileInput.addEventListener("change", () => addFiles(elements.fileInput.files));

  for (const eventName of ["dragenter", "dragover"]) {
    elements.dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      if (!state.processing) elements.dropZone.classList.add("is-dragover");
    });
  }
  for (const eventName of ["dragleave", "drop"]) {
    elements.dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      elements.dropZone.classList.remove("is-dragover");
    });
  }
  elements.dropZone.addEventListener("drop", (event) => {
    if (!state.processing) addFiles(event.dataTransfer.files);
  });

  elements.clearAllButton.addEventListener("click", clearAll);
  elements.settingsForm.addEventListener("submit", (event) => {
    event.preventDefault();
    createPdf();
  });
  elements.mobileCreateButton.addEventListener("click", createPdf);
  elements.cancelButton.addEventListener("click", () => {
    state.operationController?.abort(new DOMException("Canceled by user", "AbortError"));
  });
  elements.downloadButton.addEventListener("click", downloadResult);
  elements.newPdfButton.addEventListener("click", resetApplication);
  elements.outputFilename.addEventListener("blur", () => {
    elements.outputFilename.value = sanitizePdfFilename(elements.outputFilename.value);
  });

  window.addEventListener("pagehide", () => {
    const paths = state.items.map((item) => item.pathname).filter(Boolean);
    if (state.result && !state.result.cleaned) paths.push(state.result.output_pathname);
    if (!paths.length) return;
    const body = new Blob(
      [JSON.stringify({ session_id: state.sessionId, pathnames: [...new Set(paths)] })],
      { type: "application/json" },
    );
    navigator.sendBeacon?.("/api/cleanup", body);
  });
}

bindEvents();
render();
