"""用系统 OCR 将窗口截图转换为带像素外框的文本。"""
from __future__ import annotations

import csv
import io
import shutil
import subprocess

from ..common.process_spawn import spawn_run
from .screen_observation import ObservationError, TextRegion
from .screen_region_digest import PixelBuffer

# 屏幕观察在工作线程执行。限制单次子进程等待，避免故障引擎长期占用观察工位。
_TESSERACT_TIMEOUT_SECONDS = 20
# 语言包查询只读本机 OCR 数据目录，超时后结束查询并回报失败。
_TESSERACT_LANG_CHECK_TIMEOUT_SECONDS = 3
_TESSERACT_LANGUAGES = ("chi_sim", "chi_tra", "eng")
_TESSERACT_INSTALL_HINT = "请安装 tesseract-ocr、tesseract-ocr-chi-sim、tesseract-ocr-chi-tra 和 tesseract-ocr-eng，再调用 observe_window。"


def _run_tesseract(
    command: list[str], *, timeout: int, image: bytes | None = None,
) -> str:
    # 用 stdin/stdout 传输截图与结果，避免在本机保存窗口像素。
    try:
        result = spawn_run(
            command,
            input=image,
            stdin=subprocess.DEVNULL if image is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ObservationError(
            "ocr_failed", f"Tesseract 超过 {timeout} 秒未返回，子进程已终止。请检查本机 OCR 引擎后重试。",
            {"ocr_reason": "tesseract_timeout", "timeout_seconds": timeout},
        ) from exc
    except OSError as exc:
        raise ObservationError(
            "ocr_failed", "无法启动 Tesseract。" + _TESSERACT_INSTALL_HINT,
            {"ocr_reason": "tesseract_start_failed", "error_type": type(exc).__name__, "errno": exc.errno},
        ) from exc
    if result.returncode != 0:
        raise ObservationError(
            "ocr_failed", f"Tesseract 返回退出码 {result.returncode}。" + _TESSERACT_INSTALL_HINT,
            {"ocr_reason": "tesseract_failed", "exit_code": result.returncode},
        )
    return result.stdout.decode("utf-8")


def _parse_tesseract_regions(tsv: str) -> list[TextRegion]:
    # TSV 第 5 层是单词。按 Tesseract 的页/块/段/行分组，保留行标签及单词外框的并集。
    lines: dict[tuple[str, str, str, str], list[tuple[str, int, int, int, int]]] = {}
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["level"] != "5" or not row["text"] or not row["text"].strip():
            continue
        x, y, w, h = (int(row[field]) for field in ("left", "top", "width", "height"))
        if w <= 0 or h <= 0:
            continue
        key = (row["page_num"], row["block_num"], row["par_num"], row["line_num"])
        lines.setdefault(key, []).append((row["text"].strip(), x, y, x + w, y + h))
    regions: list[TextRegion] = []
    for words in lines.values():
        left = min(word[1] for word in words)
        top = min(word[2] for word in words)
        right = max(word[3] for word in words)
        bottom = max(word[4] for word in words)
        regions.append(TextRegion(" ".join(word[0] for word in words), (left, top, right - left, bottom - top)))
    return regions


def linux_tesseract_ocr(buffer: PixelBuffer) -> list[TextRegion]:
    """调用 Linux 宿主的离线 Tesseract，保留截图坐标，不增加 Python ABI 依赖。"""
    executable = shutil.which("tesseract")
    if executable is None:
        raise ObservationError(
            "ocr_failed", "在 PATH 中找不到 Tesseract。" + _TESSERACT_INSTALL_HINT,
            {"ocr_reason": "tesseract_missing"},
        )
    installed = _run_tesseract(
        [executable, "--list-langs"], timeout=_TESSERACT_LANG_CHECK_TIMEOUT_SECONDS,
    ).splitlines()[1:]
    missing = [language for language in _TESSERACT_LANGUAGES if language not in installed]
    if missing:
        raise ObservationError(
            "ocr_failed", f"Tesseract 缺少语言包 {', '.join(missing)}。" + _TESSERACT_INSTALL_HINT,
            {"ocr_reason": "tesseract_languages_missing", "missing_languages": missing},
        )
    ppm = f"P6\n{buffer.width} {buffer.height}\n255\n".encode("ascii") + buffer.rgb
    tsv = _run_tesseract(
        [executable, "stdin", "stdout", "--psm", "11", "-l", "+".join(_TESSERACT_LANGUAGES), "tsv"],
        timeout=_TESSERACT_TIMEOUT_SECONDS, image=ppm,
    )
    return _parse_tesseract_regions(tsv)


def macos_vision_ocr(buffer: PixelBuffer) -> list[TextRegion]:
    try:
        import objc
        import Vision
        from PIL import Image
    except ImportError as exc:
        raise ObservationError(
            "ocr_failed", "无法加载 macOS Vision 或 Pillow。请在当前解释器环境重新安装 my-agent。",
            {"ocr_reason": "vision_import_failed", "error_type": type(exc).__name__},
        ) from exc
    png_bytes = io.BytesIO()
    Image.frombytes("RGB", (buffer.width, buffer.height), buffer.rgb).save(png_bytes, format="PNG")
    # 观察在可复用的工作线程执行，Vision 的临时对象随本次识别释放。
    with objc.autorelease_pool():
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(png_bytes.getvalue(), None)
        ok, error = handler.performRequests_error_([request], None)
        if not ok:
            raise ObservationError(
                "ocr_failed", "macOS Vision 拒绝识别截图。请核对系统 Vision 可用后重新观察窗口。",
                {"ocr_reason": "vision_request_failed", "vision_error_code": int(error.code()) if error is not None else None},
            )
        regions: list[TextRegion] = []
        for observation in request.results() or ():
            candidates = observation.topCandidates_(1)
            if not candidates:
                continue
            text = str(candidates[0].string() or "").strip()
            if not text:
                continue
            bbox = observation.boundingBox()
            x = round(float(bbox.origin.x) * buffer.width)
            y = round((1.0 - float(bbox.origin.y) - float(bbox.size.height)) * buffer.height)
            w = max(1, round(float(bbox.size.width) * buffer.width))
            h = max(1, round(float(bbox.size.height) * buffer.height))
            regions.append(TextRegion(text, (x, y, w, h)))
    return regions
